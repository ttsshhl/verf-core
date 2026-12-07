import json
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy.orm import Session

from app import builder
from app.builder import BuildError
from app.models import Deployment, DeployStatus, Project, ProjectKind


def run_deploy(db: Session, project: Project, deployment: Deployment) -> None:
    """Git-based deploy path — triggered by the GitHub webhook.

    Called from a FastAPI BackgroundTask so the webhook responds to GitHub
    immediately (GitHub expects a fast response and retries/queues otherwise).
    """
    def get_source(log, set_status) -> str:
        set_status(DeployStatus.cloning)
        log(f"→ Клонирую {project.repo_url} ({project.branch})")
        token = project.owner.github_token if project.owner else None
        sha = builder.clone_or_pull(project.slug, project.repo_url, project.branch, token=token)
        log(f"→ Коммит {sha[:8]}")
        return sha

    _run_pipeline(db, project, deployment, get_source)


def run_deploy_from_upload(db: Session, project: Project, deployment: Deployment, archive_path: Path) -> None:
    """CLI / cabinet-ZIP deploy path — no git involved at all.

    Called from a FastAPI BackgroundTask the same way run_deploy is, so the
    HTTP request that accepted the upload can return immediately and the
    caller (CLI or cabinet) polls GET /me/deployments/{id} for progress.
    """
    def get_source(log, set_status) -> str:
        set_status(DeployStatus.cloning)  # reusing the same status name — conceptually "fetching source"
        log("→ Распаковываю загруженный архив")
        sha = builder.replace_from_archive(project.slug, archive_path)
        log(f"→ Версия: {sha}")
        return sha

    try:
        _run_pipeline(db, project, deployment, get_source)
    finally:
        archive_path.unlink(missing_ok=True)  # temp upload — clean up regardless of outcome


DB_SUFFIXES = (".db", ".sqlite", ".sqlite3")
_SKIP_DIRS = {".git", "node_modules", "__pycache__", "venv", ".venv"}


def storage_hints(src: Path, kind: str) -> list[str]:
    """Log lines explaining where data survives a deploy. Everything a
    container writes outside /data (DATA_DIR) is lost on every redeploy, and
    that is by far the most common reason a customer's bot "forgets" its
    users — so say it in the deploy log, and flag database files shipped
    inside the project (they are restored from the repo on each deploy)."""
    if kind == "static":
        return []
    lines = ["💾 Данные, которые должны пережить деплой, сохраняй в папку /data (путь в переменной DATA_DIR). Файлы вне /data стираются при каждом деплое."]
    found = []
    try:
        for path in src.rglob("*"):
            if len(found) >= 3:
                break
            if path.is_file() and path.suffix.lower() in DB_SUFFIXES and not (set(path.relative_to(src).parts) & _SKIP_DIRS):
                found.append(str(path.relative_to(src)))
    except OSError:
        pass
    for name in found:
        lines.append(
            f"⚠️ В проекте лежит файл базы {name}: он не сохранится между деплоями и при каждом деплое "
            f"вернётся в состояние из репозитория. Укажи путь через DATA_DIR "
            f"(Python: os.path.join(os.getenv(\"DATA_DIR\", \".\"), \"{Path(name).name}\")) и убери файл из репозитория."
        )
    return lines


def _run_pipeline(db: Session, project: Project, deployment: Deployment, get_source) -> None:
    """Shared build+run steps once the source code is on disk in
    builder.project_dir(project.slug) — `get_source` is the only part that
    differs between the git and upload entry points above.
    """
    def log(line: str) -> None:
        deployment.log = (deployment.log or "") + line + "\n"
        db.commit()

    def set_status(status: DeployStatus) -> None:
        deployment.status = status
        db.commit()

    try:
        sha = get_source(log, set_status)
        deployment.commit_sha = sha

        profile = builder.detect_profile(project.slug)
        log(f"→ Тип проекта: {profile.kind}")
        builder.ensure_dockerfile(project.slug, profile)
        for line in storage_hints(builder.project_dir(project.slug), profile.kind):
            log(line)

        set_status(DeployStatus.building)
        log("→ Собираю образ...")
        from app import deployer  # imported here so tests can run pipeline logic up to this point without docker installed
        image_tag = deployer.build_image(project.slug, deployment.id)
        deployment.image_tag = image_tag
        log(f"→ Образ собран: {image_tag}")

        set_status(DeployStatus.starting)
        env = json.loads(project.env_json or "{}")

        from app.config import PLAN_MEM_LIMITS, PLAN_CPU_QUOTAS, DEFAULT_MEM_LIMIT, DEFAULT_CPU_QUOTA
        owner_plan = project.owner.plan if project.owner else "free"
        mem_limit = PLAN_MEM_LIMITS.get(owner_plan, DEFAULT_MEM_LIMIT)
        cpu_quota = PLAN_CPU_QUOTAS.get(owner_plan, DEFAULT_CPU_QUOTA)

        container_id = deployer.run_container(
            project.slug, image_tag, profile.internal_port, env,
            mem_limit=mem_limit, cpu_quota=cpu_quota, custom_domain=project.custom_domain,
        )
        deployment.container_id = container_id
        deployment.port = profile.internal_port
        log(f"→ Контейнер запущен: {container_id[:12]} (тариф «{owner_plan}»: {mem_limit} RAM)")

        from app import config as _cfg, diagnose
        stable, exit_code, tail = deployer.wait_for_stable(project.slug, _cfg.STARTUP_CHECK_SECONDS)
        if not stable:
            log(f"✗ Контейнер упал сразу после запуска (код выхода {exit_code}). Последние строки лога:")
            for line in tail.splitlines()[-15:]:
                log(f"    {line}")
            hint = diagnose.hint_for(tail)
            if hint:
                log(f"💡 {hint}")
            log("→ Исправьте причину и задеплойте проект заново. Контейнер остановлен, чтобы не перезапускаться по кругу.")
            deployer.stop_crashing(project.slug)
            set_status(DeployStatus.failed)
        elif project.kind == ProjectKind.bot:
            # Long-polling bots (the vast majority of Telegram bots) make
            # outbound requests to Telegram and never open any listening
            # socket at all — there's nothing for a port check to find,
            # even for a perfectly working bot. Checking anyway would
            # false-fail every such bot; "stayed up for a few seconds" is
            # the strongest signal available for them.
            log("→ Бот не упал после запуска ✓ (порт для long-polling ботов не проверяется)")
            set_status(DeployStatus.running)
        else:
            log(f"→ Проверяю, что приложение отвечает на порту {profile.internal_port}…")
            if deployer.wait_for_container_port(project.slug, profile.internal_port):
                log("✓ Приложение отвечает")
                if project.custom_domain:
                    log(f"→ Домен: {project.custom_domain} (и https://{project.slug}.{{DOMAIN}})")
                else:
                    log(f"🟢 Живой: https://{project.slug}.{{DOMAIN}}")
                set_status(DeployStatus.running)
            else:
                log(
                    f"✗ Приложение не отвечает на порту {profile.internal_port} — контейнер запущен, "
                    f"но никто не слушает на этом порту. Проверь: правильный ли порт в EXPOSE "
                    f"(если свой Dockerfile) или в переменной PORT (если приложение читает порт "
                    f"из окружения) — платформа маршрутизирует трафик именно на {profile.internal_port}."
                )
                set_status(DeployStatus.failed)

    except BuildError as exc:
        log(f"✗ Ошибка сборки: {exc}")
        set_status(DeployStatus.failed)
    except Exception as exc:  # deployer.DeployError and anything unexpected
        log(f"✗ Ошибка деплоя: {exc}")
        set_status(DeployStatus.failed)
    finally:
        deployment.finished_at = datetime.now(timezone.utc)
        db.commit()


class RestartError(Exception):
    """User-facing reason a restart could not even be attempted."""


_BUSY = (DeployStatus.pending, DeployStatus.cloning, DeployStatus.building, DeployStatus.starting)


def restart_project(db: Session, project: Project) -> dict:
    """Recreates the project's container from its last built image with the
    project's *current* env vars, domain and plan limits — no rebuild, no
    data loss (the /data volume is kept).

    Works for projects in any state: running, crashed, auto-stopped or whose
    last deploy was marked failed — exactly the cases where editing env vars
    alone does not start anything. Returns {"ok", "status", "message", "log"}.
    """
    from app import config as _cfg, deployer, diagnose
    from app.config import PLAN_MEM_LIMITS, PLAN_CPU_QUOTAS, DEFAULT_MEM_LIMIT, DEFAULT_CPU_QUOTA

    deployments = sorted(project.deployments, key=lambda d: d.created_at or datetime.min, reverse=True)
    if deployments and deployments[0].status in _BUSY:
        raise RestartError("Сейчас идёт деплой — дождись его завершения")
    built = next((d for d in deployments if d.image_tag), None)
    if built is None:
        raise RestartError("Проект ещё ни разу не собирался — сначала задеплой его")

    owner_plan = project.owner.plan if project.owner else "free"
    env = json.loads(project.env_json or "{}")
    try:
        container_id = deployer.run_container(
            project.slug, built.image_tag, built.port or 8000, env,
            mem_limit=PLAN_MEM_LIMITS.get(owner_plan, DEFAULT_MEM_LIMIT),
            cpu_quota=PLAN_CPU_QUOTAS.get(owner_plan, DEFAULT_CPU_QUOTA),
            custom_domain=project.custom_domain,
        )
    except deployer.DeployError as exc:
        raise RestartError(str(exc))

    built.container_id = container_id
    stable, exit_code, tail = deployer.wait_for_stable(project.slug, _cfg.STARTUP_CHECK_SECONDS)
    stamp = datetime.now(timezone.utc).strftime("%H:%M:%S")
    if stable:
        built.status = DeployStatus.running
        built.log = (built.log or "") + f"→ [{stamp}] Перезапущен с актуальными переменными ✓\n"
        db.commit()
        return {"ok": True, "status": "running", "message": "Проект перезапущен", "log": ""}

    hint = diagnose.hint_for(tail)
    lines = [f"✗ [{stamp}] Перезапуск: контейнер упал сразу (код выхода {exit_code}). Последние строки лога:"]
    lines += [f"    {line}" for line in tail.splitlines()[-15:]]
    if hint:
        lines.append(f"💡 {hint}")
    deployer.stop_crashing(project.slug)
    built.status = DeployStatus.failed
    built.log = (built.log or "") + "\n".join(lines) + "\n"
    db.commit()
    return {"ok": False, "status": "failed", "message": hint or "Контейнер упал сразу после запуска — смотри логи", "log": tail[-1500:]}
