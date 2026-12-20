import asyncio
import json
import re
import secrets
import time
import uuid
from pathlib import Path
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

from fastapi import FastAPI, Depends, HTTPException, Request, BackgroundTasks, Header, UploadFile, File
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import RedirectResponse, FileResponse
from starlette.background import BackgroundTask
from sqlalchemy.orm import Session

import app.config as app_config
from app import auth, billing, github as gh, notifications, alerts, trial
from app.config import (
    ADMIN_API_KEY, DOMAIN_SUFFIX, PLAN_PROJECT_LIMITS, GITHUB_CONNECT_NONCE_TTL_SECONDS,
    MAX_UPLOAD_SIZE_MB, MAX_DATA_DOWNLOAD_MB, WORKSPACE_DIR,
)
from app.db import get_db, init_db
from app.models import Project, Deployment, DeployStatus, User, Subscription, SubscriptionStatus
from app.pipeline import run_deploy, run_deploy_from_upload
from app.schemas import (
    ProjectCreate, ProjectOut, DeploymentOut,
    UserCreate, UserLogin, UserOut, TokenOut, PasswordForgot, PasswordReset, SubscribeRequest, SubscriptionOut, GithubRepoOut,
    DomainRequest, EnvUpdateRequest,
)
from app.webhook import verify_signature, extract_push_info


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    from app import config as _cfg
    from app.sync_payments import sync_loop
    from app.monitor import monitor_loop
    tasks = []
    if _cfg.PAYMENT_SYNC_INTERVAL > 0:
        tasks.append(asyncio.create_task(sync_loop(_cfg.PAYMENT_SYNC_INTERVAL)))
    if _cfg.SUBSCRIPTION_CHECK_INTERVAL > 0:
        from app.subscriptions import expiry_loop
        tasks.append(asyncio.create_task(expiry_loop(_cfg.SUBSCRIPTION_CHECK_INTERVAL)))
    if _cfg.MONITOR_INTERVAL > 0:
        tasks.append(asyncio.create_task(monitor_loop(_cfg.MONITOR_INTERVAL)))
    try:
        yield
    finally:
        for t in tasks:
            t.cancel()


app = FastAPI(title="VERF core", version="0.1.0", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[f"https://{DOMAIN_SUFFIX}", f"https://cabinet.{DOMAIN_SUFFIX}", f"https://www.{DOMAIN_SUFFIX}"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Single-use nonces for starting the GitHub OAuth "connect" flow. A browser
# full-page navigation can't carry an Authorization header, so the cabinet
# first fetches a nonce via a normal authenticated request, then navigates
# to /auth/github/start?nonce=... — keeping the user's JWT out of the URL
# (and therefore out of server access logs). In-memory is fine for MVP:
# short TTL, single verf-core process.
_GITHUB_CONNECT_NONCES: dict[str, tuple[str, float]] = {}


def require_admin(x_api_key: str | None = Header(default=None)):
    if not ADMIN_API_KEY:
        return  # local dev — no admin key configured
    if x_api_key != ADMIN_API_KEY:
        raise HTTPException(status_code=401, detail="Неверный или отсутствующий X-API-Key")


def get_current_user(
    authorization: str | None = Header(default=None), db: Session = Depends(get_db)
) -> User:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Требуется авторизация: заголовок Authorization: Bearer <token>")
    token = authorization.removeprefix("Bearer ")
    try:
        user_id = auth.decode_access_token(token)
    except auth.InvalidToken as exc:
        raise HTTPException(status_code=401, detail=f"Недействительный токен: {exc}")
    user = db.query(User).filter_by(id=user_id).first()
    if not user:
        raise HTTPException(status_code=401, detail="Пользователь не найден")
    return user


@app.get("/health")
def health():
    return {"status": "ok"}


# Cached lookup of the server's own current public IP — used to show users
# accurate DNS instructions (apex-domain A record) without hardcoding an IP
# anywhere in the frontend, which would go stale the next time the server's
# IP changes (has happened multiple times already due to upstream blocking).
_server_ip_cache = {"ip": None, "fetched_at": 0.0}
_SERVER_IP_CACHE_TTL = 3600  # seconds


@app.get("/server-info")
def server_info():
    now = time.time()
    if not _server_ip_cache["ip"] or now - _server_ip_cache["fetched_at"] > _SERVER_IP_CACHE_TTL:
        try:
            import requests
            resp = requests.get("https://api.ipify.org?format=json", timeout=5)
            _server_ip_cache["ip"] = resp.json()["ip"]
            _server_ip_cache["fetched_at"] = now
        except Exception:
            pass  # keep the last known-good value (or None if we've never succeeded)
    return {"ip": _server_ip_cache["ip"], "domain_suffix": DOMAIN_SUFFIX}


# ---------- Auth ----------

@app.post("/auth/register", response_model=TokenOut)
def register(payload: UserCreate, background_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    if db.query(User).filter_by(email=payload.email).first():
        raise HTTPException(status_code=409, detail="Пользователь с такой почтой уже зарегистрирован")
    user = User(email=payload.email, password_hash=auth.hash_password(payload.password))
    db.add(user)
    db.commit()
    db.refresh(user)
    background_tasks.add_task(_send_email_best_effort, notifications.send_welcome_email, user.email)
    background_tasks.add_task(_send_alert_best_effort, alerts.new_user_registered, user.email)
    return TokenOut(access_token=auth.create_access_token(user.id))


@app.post("/auth/login", response_model=TokenOut)
def login(payload: UserLogin, db: Session = Depends(get_db)):
    user = db.query(User).filter_by(email=payload.email).first()
    if not user or not auth.verify_password(payload.password, user.password_hash):
        raise HTTPException(status_code=401, detail="Неверная почта или пароль")
    return TokenOut(access_token=auth.create_access_token(user.id))


_RESET_REQUESTS: dict[str, list[float]] = {}
_RESET_MAX_PER_HOUR = 3


@app.post("/auth/forgot")
def forgot_password(payload: PasswordForgot, background_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    """Always answers the same way, whether or not the address is registered —
    otherwise this endpoint would reveal who has an account."""
    from app import config as _cfg
    email = payload.email.strip()
    now = time.time()
    recent = [t for t in _RESET_REQUESTS.get(email.lower(), []) if now - t < 3600]
    if len(recent) < _RESET_MAX_PER_HOUR:
        _RESET_REQUESTS[email.lower()] = recent + [now]
        user = db.query(User).filter_by(email=email).first()
        if user:
            token = auth.create_password_reset_token(user.id, user.password_hash, _cfg.PASSWORD_RESET_TTL_MINUTES)
            link = f"https://cabinet.{DOMAIN_SUFFIX}/?reset={token}"
            background_tasks.add_task(
                _send_email_best_effort, notifications.send_password_reset_email,
                user.email, link, _cfg.PASSWORD_RESET_TTL_MINUTES,
            )
    return {"ok": True}


@app.post("/auth/reset", response_model=TokenOut)
def reset_password(payload: PasswordReset, db: Session = Depends(get_db)):
    bad_link = HTTPException(status_code=400, detail="Ссылка недействительна или устарела — запроси новую")
    try:
        user_id, fingerprint = auth.decode_password_reset_token(payload.token)
    except auth.InvalidToken:
        raise bad_link
    user = db.query(User).filter_by(id=user_id).first()
    if not user or not auth.password_matches_fingerprint(user.password_hash, fingerprint):
        raise bad_link  # unknown user, or the password was already changed with this link
    user.password_hash = auth.hash_password(payload.password)
    db.commit()
    return TokenOut(access_token=auth.create_access_token(user.id))


@app.get("/me", response_model=UserOut)
def me(user: User = Depends(get_current_user)):
    return user


# ---------- GitHub OAuth (connect account, list repos) ----------

@app.post("/auth/github/prepare-connect")
def prepare_github_connect(user: User = Depends(get_current_user)):
    nonce = secrets.token_urlsafe(24)
    _GITHUB_CONNECT_NONCES[nonce] = (user.id, time.time() + GITHUB_CONNECT_NONCE_TTL_SECONDS)
    return {"nonce": nonce}


@app.get("/auth/github/start")
def start_github_connect(nonce: str):
    entry = _GITHUB_CONNECT_NONCES.pop(nonce, None)
    if not entry or entry[1] < time.time():
        raise HTTPException(status_code=400, detail="Ссылка для подключения GitHub устарела — начни заново")
    user_id, _ = entry
    try:
        state = auth.create_github_connect_state(user_id)
        url = gh.authorize_url(state)
    except gh.GithubError as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    return RedirectResponse(url)


@app.get("/auth/github/callback")
def github_connect_callback(code: str, state: str, db: Session = Depends(get_db)):
    try:
        user_id = auth.decode_github_connect_state(state)
    except auth.InvalidToken:
        raise HTTPException(status_code=400, detail="Недействительное состояние OAuth — начни подключение заново")

    user = db.query(User).filter_by(id=user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="Пользователь не найден")

    try:
        token = gh.exchange_code(code)
        username = gh.fetch_username(token)
    except gh.GithubError as exc:
        raise HTTPException(status_code=502, detail=str(exc))

    user.github_token = token
    user.github_username = username
    db.commit()

    return RedirectResponse(f"https://cabinet.{DOMAIN_SUFFIX}?github=connected")


@app.delete("/me/github")
def disconnect_github(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    user.github_token = None
    user.github_username = None
    db.commit()
    return {"disconnected": True}


@app.get("/me/github/repos", response_model=list[GithubRepoOut])
def list_my_github_repos(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    if not user.github_token:
        raise HTTPException(status_code=400, detail="GitHub не подключён — сначала подключи аккаунт")
    try:
        repos = gh.list_repos(user.github_token)
    except gh.GithubAuthError:
        # The token was revoked (or the OAuth app removed) on GitHub's side. Forget it, so the
        # cabinet offers "Подключить GitHub" again instead of failing on every load.
        user.github_token = None
        user.github_username = None
        db.commit()
        raise HTTPException(
            status_code=409,
            detail="Доступ к GitHub истёк или был отозван. Подключите GitHub заново.",
        )
    except gh.GithubError as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    return [
        GithubRepoOut(
            name=r["name"], full_name=r["full_name"],
            default_branch=r.get("default_branch", "main"), private=r.get("private", False),
        )
        for r in repos
    ]


# ---------- Personal cabinet: self-service projects ----------

def _require_active_trial_or_paid(user: User) -> None:
    if trial.is_trial_expired(user.plan, user.created_at):
        raise HTTPException(
            status_code=402,
            detail=(
                f"Пробный период Free-тарифа ({app_config.FREE_TRIAL_DAYS} дней) закончился — "
                f"оформи Pro или Business в /billing/subscribe, чтобы продолжить деплоить."
            ),
        )


@app.post("/me/projects", response_model=ProjectOut)
def create_my_project(
    payload: ProjectCreate, background_tasks: BackgroundTasks,
    user: User = Depends(get_current_user), db: Session = Depends(get_db),
):
    _require_active_trial_or_paid(user)
    if db.query(Project).filter_by(slug=payload.slug).first():
        raise HTTPException(status_code=409, detail="Проект с таким slug уже существует")

    limit = PLAN_PROJECT_LIMITS.get(user.plan, PLAN_PROJECT_LIMITS["free"])
    if limit is not None:
        current_count = db.query(Project).filter_by(owner_id=user.id).count()
        if current_count >= limit:
            raise HTTPException(
                status_code=402,
                detail=f"Лимит тарифа «{user.plan}» — {limit} проект(ов). Оформи более высокий тариф в /billing/subscribe.",
            )

    repo_url = payload.repo_url
    if payload.repo_full_name:
        repo_url = f"https://github.com/{payload.repo_full_name}.git"

    project = Project(
        owner_id=user.id, slug=payload.slug, repo_url=repo_url, branch=payload.branch,
        kind=payload.kind, env_json=json.dumps(payload.env),
    )
    db.add(project)
    db.commit()
    db.refresh(project)

    # Best-effort: if the project came from the GitHub picker and the user has
    # a connected account, create the push webhook for them automatically.
    # Failure here is never fatal to project creation — the user can still
    # fall back to configuring the webhook by hand with the secret below.
    if payload.repo_full_name and user.github_token:
        payload_url = f"https://api.{DOMAIN_SUFFIX}/webhook/github/{project.slug}"
        if gh.create_webhook(user.github_token, payload.repo_full_name, payload_url, project.webhook_secret):
            project.webhook_auto_configured = True
            db.commit()

    # A project from a Git repo used to wait for the first push before anything was
    # deployed — beginners saw an empty "404" site and assumed the platform was broken.
    # Start the first deploy right away (ZIP projects deploy via the upload that follows).
    if repo_url and app_config.AUTO_DEPLOY_ON_CREATE:
        _start_git_deploy(db, project, background_tasks)

    return _to_project_out(project)


_ACTIVE_DEPLOY_STATUSES = (DeployStatus.pending, DeployStatus.cloning, DeployStatus.building, DeployStatus.starting)


def _start_git_deploy(db: Session, project: Project, background_tasks: BackgroundTasks) -> Deployment:
    deployment = Deployment(project_id=project.id, status=DeployStatus.pending)
    db.add(deployment)
    db.commit()
    db.refresh(deployment)
    background_tasks.add_task(run_deploy, db, project, deployment)
    return deployment


@app.post("/me/projects/{slug}/deploy-git", response_model=DeploymentOut)
def deploy_my_project_from_git(
    slug: str, background_tasks: BackgroundTasks,
    user: User = Depends(get_current_user), db: Session = Depends(get_db),
):
    """Deploys the latest commit of the project's branch on demand — for the first deploy,
    for projects added by URL (no push webhook), and for "deploy again" without a new push."""
    project = db.query(Project).filter_by(slug=slug, owner_id=user.id).first()
    if not project:
        raise HTTPException(status_code=404, detail="Проект не найден или принадлежит другому пользователю")
    if not project.repo_url:
        raise HTTPException(status_code=400, detail="У проекта нет репозитория — загрузите ZIP-архив")
    _require_active_trial_or_paid(user)

    recent = datetime.now(timezone.utc) - timedelta(minutes=15)
    for d in project.deployments:
        created = d.created_at.replace(tzinfo=timezone.utc) if d.created_at and d.created_at.tzinfo is None else d.created_at
        if d.status in _ACTIVE_DEPLOY_STATUSES and created and created > recent:
            raise HTTPException(status_code=409, detail="Деплой уже идёт — дождитесь его завершения")
    return _to_deployment_out(_start_git_deploy(db, project, background_tasks))


@app.get("/me/projects", response_model=list[ProjectOut])
def list_my_projects(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return [_to_project_out(p) for p in db.query(Project).filter_by(owner_id=user.id).all()]


@app.get("/me/projects/{slug}/deployments", response_model=list[DeploymentOut])
def list_my_deployments(slug: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    project = db.query(Project).filter_by(slug=slug, owner_id=user.id).first()
    if not project:
        raise HTTPException(status_code=404, detail="Проект не найден или принадлежит другому пользователю")
    return [_to_deployment_out(d) for d in project.deployments]


@app.post("/me/projects/{slug}/deploy", response_model=DeploymentOut)
async def deploy_from_archive(
    slug: str, background_tasks: BackgroundTasks,
    archive: UploadFile = File(...),
    user: User = Depends(get_current_user), db: Session = Depends(get_db),
):
    """Deploy path for the CLI (`verf deploy`) and the cabinet's drag-drop
    upload — no git involved. Accepts a ZIP of the project, saves it to a
    temp path, and runs the same build+run pipeline as the GitHub webhook
    (just entering through builder.replace_from_archive instead of a clone).
    """
    project = db.query(Project).filter_by(slug=slug, owner_id=user.id).first()
    if not project:
        raise HTTPException(status_code=404, detail="Проект не найден или принадлежит другому пользователю")
    _require_active_trial_or_paid(user)

    if not archive.filename or not archive.filename.lower().endswith(".zip"):
        raise HTTPException(status_code=400, detail="Ожидается ZIP-архив")

    max_bytes = MAX_UPLOAD_SIZE_MB * 1024 * 1024
    body = await archive.read(max_bytes + 1)
    if len(body) > max_bytes:
        raise HTTPException(status_code=413, detail=f"Архив больше {MAX_UPLOAD_SIZE_MB} МБ")
    if len(body) == 0:
        raise HTTPException(status_code=400, detail="Пустой файл")

    upload_dir = WORKSPACE_DIR / ".uploads"
    upload_dir.mkdir(parents=True, exist_ok=True)
    saved_path = upload_dir / f"{project.slug}-{uuid.uuid4().hex[:12]}.zip"
    saved_path.write_bytes(body)

    deployment = Deployment(project_id=project.id, status=DeployStatus.pending)
    db.add(deployment)
    db.commit()
    db.refresh(deployment)

    background_tasks.add_task(run_deploy_from_upload, db, project, deployment, saved_path)

    return _to_deployment_out(deployment)


@app.get("/me/deployments/{deployment_id}", response_model=DeploymentOut)
def get_my_deployment(deployment_id: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Lets the CLI poll a single deployment's status/log until it's terminal
    (running/failed), without fetching the whole project's history each time."""
    deployment = db.query(Deployment).filter_by(id=deployment_id).first()
    if not deployment or not deployment.project or deployment.project.owner_id != user.id:
        raise HTTPException(status_code=404, detail="Деплой не найден")
    return _to_deployment_out(deployment)


@app.get("/me/projects/{slug}/data/download")
def download_project_data(slug: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """ZIP of the project's persistent /data folder (bot database, files) so
    owners can take a copy of what their project has accumulated. A live
    SQLite file may be mid-write — the cabinet says to stop the bot first for
    a guaranteed-consistent copy."""
    import os
    import tempfile

    project = db.query(Project).filter_by(slug=slug, owner_id=user.id).first()
    if not project:
        raise HTTPException(status_code=404, detail="Проект не найден или принадлежит другому пользователю")

    from app import deployer

    export_dir = WORKSPACE_DIR / ".exports"
    export_dir.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f"{project.slug}-", suffix=".zip", dir=export_dir)
    os.close(fd)

    def _cleanup():
        try:
            os.unlink(tmp_name)
        except OSError:
            pass

    try:
        files = deployer.export_data_zip(project.slug, tmp_name, MAX_DATA_DOWNLOAD_MB * 1024 * 1024)
    except deployer.DataTooLarge as exc:
        _cleanup()
        raise HTTPException(status_code=413, detail=str(exc))
    except deployer.DeployError as exc:
        _cleanup()
        raise HTTPException(status_code=404, detail=str(exc))
    except Exception:
        _cleanup()
        raise
    if files == 0:
        _cleanup()
        raise HTTPException(status_code=404, detail="Пока нечего скачивать: в /data пусто, и рядом с кодом бот не сохранил файлов баз данных (.db, .sqlite, .json, .csv)")

    return FileResponse(
        tmp_name, media_type="application/zip", filename=f"{project.slug}-data.zip",
        background=BackgroundTask(_cleanup),
    )


@app.get("/me/projects/{slug}/logs")
def get_project_logs(
    slug: str, lines: int = 200, user: User = Depends(get_current_user), db: Session = Depends(get_db)
):
    """Live stdout/stderr from the project's running container — separate
    from deployment build logs, which only cover the build/start sequence
    and stop once the container is up. This is what a crashed bot's
    traceback actually shows up in.
    """
    project = db.query(Project).filter_by(slug=slug, owner_id=user.id).first()
    if not project:
        raise HTTPException(status_code=404, detail="Проект не найден или принадлежит другому пользователю")

    from app import deployer
    try:
        logs = deployer.get_container_logs(project.slug, tail=min(max(lines, 1), 1000))
    except deployer.DeployError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    return {"logs": logs}


@app.post("/me/projects/{slug}/domain", response_model=ProjectOut)
def set_custom_domain(
    slug: str, payload: DomainRequest, user: User = Depends(get_current_user), db: Session = Depends(get_db)
):
    project = db.query(Project).filter_by(slug=slug, owner_id=user.id).first()
    if not project:
        raise HTTPException(status_code=404, detail="Проект не найден или принадлежит другому пользователю")

    domain = _validate_domain(payload.domain)

    existing = db.query(Project).filter(Project.custom_domain == domain, Project.id != project.id).first()
    if existing:
        raise HTTPException(status_code=409, detail="Этот домен уже привязан к другому проекту")

    project.custom_domain = domain
    db.commit()
    _redeploy_running_container(db, project)
    db.refresh(project)
    return _to_project_out(project)


@app.delete("/me/projects/{slug}/domain", response_model=ProjectOut)
def remove_custom_domain(slug: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    project = db.query(Project).filter_by(slug=slug, owner_id=user.id).first()
    if not project:
        raise HTTPException(status_code=404, detail="Проект не найден или принадлежит другому пользователю")

    project.custom_domain = None
    db.commit()
    _redeploy_running_container(db, project)
    db.refresh(project)
    return _to_project_out(project)


@app.post("/me/projects/{slug}/domain/retry-cert", response_model=ProjectOut)
def retry_custom_domain_cert(slug: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Traefik only attempts the ACME challenge for a new custom-domain
    router once, right when it first appears — if the domain's DNS hadn't
    propagated yet at that exact moment (a very common race with a fresh
    domain), it doesn't spontaneously retry again on its own for a long
    time. Recreating just this project's container (same image, same
    everything) gives Traefik's Docker provider a fresh event to notice
    and try the certificate again — scoped to this one project, without
    restarting Traefik itself or touching anyone else's routing.
    """
    project = db.query(Project).filter_by(slug=slug, owner_id=user.id).first()
    if not project:
        raise HTTPException(status_code=404, detail="Проект не найден или принадлежит другому пользователю")
    if not project.custom_domain:
        raise HTTPException(status_code=400, detail="У проекта не привязан домен")

    _redeploy_running_container(db, project)
    return _to_project_out(project)


@app.put("/me/projects/{slug}/env", response_model=ProjectOut)
def update_env(
    slug: str, payload: EnvUpdateRequest, user: User = Depends(get_current_user), db: Session = Depends(get_db)
):
    project = db.query(Project).filter_by(slug=slug, owner_id=user.id).first()
    if not project:
        raise HTTPException(status_code=404, detail="Проект не найден или принадлежит другому пользователю")

    project.env_json = json.dumps(payload.env)
    db.commit()
    _redeploy_running_container(db, project)
    db.refresh(project)
    return _to_project_out(project)


def _redeploy_running_container(db: Session, project: Project) -> None:
    """Best-effort: if the project has a currently-running deployment,
    recreate its container right away with the project's current settings
    (env vars, custom domain, plan-based resource limits) so a change takes
    effect immediately instead of waiting for the next push. If Docker isn't
    reachable or anything else goes wrong, the change is still saved in the
    database — it'll simply apply on the next real deploy.
    """
    latest_running = (
        db.query(Deployment)
        .filter_by(project_id=project.id, status=DeployStatus.running)
        .order_by(Deployment.created_at.desc())
        .first()
    )
    if not latest_running or not latest_running.image_tag:
        return

    from app import deployer
    from app.config import PLAN_MEM_LIMITS, PLAN_CPU_QUOTAS, DEFAULT_MEM_LIMIT, DEFAULT_CPU_QUOTA
    owner_plan = project.owner.plan if project.owner else "free"
    mem_limit = PLAN_MEM_LIMITS.get(owner_plan, DEFAULT_MEM_LIMIT)
    cpu_quota = PLAN_CPU_QUOTAS.get(owner_plan, DEFAULT_CPU_QUOTA)
    env = json.loads(project.env_json or "{}")

    try:
        deployer.run_container(
            project.slug, latest_running.image_tag, latest_running.port, env,
            mem_limit=mem_limit, cpu_quota=cpu_quota, custom_domain=project.custom_domain,
        )
    except deployer.DeployError:
        pass  # best-effort — the change is saved regardless, will apply on next real deploy


@app.post("/me/projects/{slug}/restart")
def restart_my_project(slug: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Restart without rebuilding — applies edited env vars, and revives a
    crashed / auto-stopped project once its cause has been fixed."""
    project = db.query(Project).filter_by(slug=slug, owner_id=user.id).first()
    if not project:
        raise HTTPException(status_code=404, detail="Проект не найден или принадлежит другому пользователю")
    _require_active_trial_or_paid(user)
    from app import pipeline
    try:
        return pipeline.restart_project(db, project)
    except pipeline.RestartError as exc:
        raise HTTPException(status_code=409, detail=str(exc))


@app.delete("/me/projects/{slug}")
def delete_my_project(slug: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    project = db.query(Project).filter_by(slug=slug, owner_id=user.id).first()
    if not project:
        raise HTTPException(status_code=404, detail="Проект не найден или принадлежит другому пользователю")
    from app import deployer
    deployer.stop_and_remove(project.slug)
    db.delete(project)
    db.commit()
    return {"deleted": slug}


# ---------- Billing ----------

@app.post("/billing/subscribe", response_model=SubscriptionOut)
def subscribe(payload: SubscribeRequest, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    from app.config import PLAN_PRICES_RUB
    if payload.plan not in PLAN_PRICES_RUB:
        raise HTTPException(status_code=400, detail="Тариф должен быть 'pro' или 'business'")
    if payload.provider not in ("yookassa", "sbp", "cryptomus"):
        raise HTTPException(status_code=400, detail="provider должен быть 'yookassa', 'sbp' или 'cryptomus'")

    # "sbp" is still the ЮKassa gateway underneath (same account, same webhook) —
    # it only pre-selects SBP as the payment method instead of card. Stored as
    # "yookassa" so /webhook/yookassa's provider filter still matches it.
    gateway = "cryptomus" if payload.provider == "cryptomus" else "yookassa"

    subscription = Subscription(
        user_id=user.id, plan=payload.plan, status=SubscriptionStatus.pending,
        provider=gateway, amount_rub=PLAN_PRICES_RUB[payload.plan],
    )
    db.add(subscription)
    db.commit()
    db.refresh(subscription)

    try:
        if payload.provider == "yookassa":
            payment = billing.create_payment(payload.plan, subscription.id)
            confirmation_url = payment.get("confirmation", {}).get("confirmation_url")
            external_id = payment["id"]
        elif payload.provider == "sbp":
            payment = billing.create_payment(payload.plan, subscription.id, payment_method_type="sbp")
            confirmation_url = payment.get("confirmation", {}).get("confirmation_url")
            external_id = payment["id"]
        else:
            payment = billing.create_crypto_payment(payload.plan, subscription.id)
            confirmation_url = payment.get("url")
            external_id = payment["uuid"]
    except billing.BillingError as exc:
        db.delete(subscription)
        db.commit()
        raise HTTPException(status_code=502, detail=str(exc))

    subscription.external_payment_id = external_id
    db.commit()

    return SubscriptionOut(
        id=subscription.id, plan=subscription.plan, status=subscription.status,
        amount_rub=subscription.amount_rub, confirmation_url=confirmation_url,
    )


@app.post("/billing/sync")
def billing_sync(background_tasks: BackgroundTasks, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Safety net for a missed ЮKassa webhook: checks the caller's pending
    payments against ЮKassa's API and activates the plan if they were paid."""
    from app.sync_payments import sync_pending, pending_count
    activated = sync_pending(db, background_tasks, user_id=user.id)
    db.refresh(user)
    return {"activated": activated, "pending": pending_count(db, user.id), "plan": user.plan}


def _iso(dt):
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.isoformat()


@app.get("/billing/payments")
def billing_payments(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Payment history plus the date the current plan runs until."""
    subs = db.query(Subscription).filter_by(user_id=user.id).order_by(Subscription.created_at.desc()).limit(50).all()
    now = datetime.now(timezone.utc)
    active_until = None
    items = []
    for s in subs:
        exp = s.expires_at.replace(tzinfo=timezone.utc) if s.expires_at and s.expires_at.tzinfo is None else s.expires_at
        status = s.status.value if hasattr(s.status, "value") else str(s.status)
        if status == "active" and exp and exp < now:
            status = "expired"
        if status == "active" and exp and (active_until is None or exp > active_until):
            active_until = exp
        items.append({
            "id": s.id, "plan": s.plan, "status": status, "provider": s.provider,
            "amount_rub": s.amount_rub, "created_at": _iso(s.created_at),
            "activated_at": _iso(s.activated_at), "expires_at": _iso(s.expires_at),
        })
    return {"plan": user.plan, "active_until": _iso(active_until), "payments": items}


@app.post("/webhook/yookassa")
async def yookassa_webhook(request: Request, background_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    body = await request.json()
    payment_id = body.get("object", {}).get("id")
    if not payment_id:
        raise HTTPException(status_code=400, detail="В теле вебхука нет object.id")

    # Never trust the webhook body for the actual status — ask ЮKassa directly.
    try:
        payment = billing.fetch_payment(payment_id)
    except billing.BillingError as exc:
        raise HTTPException(status_code=502, detail=str(exc))

    subscription = db.query(Subscription).filter_by(
        external_payment_id=payment_id, provider="yookassa"
    ).first()
    if not subscription:
        return {"ignored": "unknown payment_id"}

    if payment.get("status") == "succeeded" and subscription.status != SubscriptionStatus.active:
        _activate_subscription(db, subscription, background_tasks)
    elif payment.get("status") == "canceled":
        _cancel_subscription(db, subscription, background_tasks)

    return {"status": "ok"}


@app.post("/webhook/cryptomus")
async def cryptomus_webhook(request: Request, background_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    body = await request.json()

    if not billing.verify_cryptomus_signature(body):
        raise HTTPException(status_code=401, detail="Неверная подпись вебхука Cryptomus")

    payment_uuid = body.get("uuid")
    status = body.get("status")  # "paid", "paid_over", "wrong_amount", "cancel", "fail" — see Cryptomus docs
    if not payment_uuid:
        raise HTTPException(status_code=400, detail="В теле вебхука нет uuid")

    subscription = db.query(Subscription).filter_by(
        external_payment_id=payment_uuid, provider="cryptomus"
    ).first()
    if not subscription:
        return {"ignored": "unknown payment_id"}

    if status in ("paid", "paid_over") and subscription.status != SubscriptionStatus.active:
        _activate_subscription(db, subscription, background_tasks)
    elif status in ("cancel", "fail"):
        _cancel_subscription(db, subscription, background_tasks)

    return {"status": "ok"}


def _cancel_subscription(db: Session, subscription: Subscription, background_tasks: BackgroundTasks) -> None:
    """A payment that failed or was cancelled. Emails the customer once —
    only on the pending -> canceled transition, so a repeated webhook stays quiet."""
    was_pending = subscription.status == SubscriptionStatus.pending
    subscription.status = SubscriptionStatus.canceled
    db.commit()
    if was_pending:
        background_tasks.add_task(
            _send_email_best_effort, notifications.send_payment_canceled_email,
            subscription.user.email, subscription.plan,
        )


def _activate_subscription(db: Session, subscription: Subscription, background_tasks: BackgroundTasks) -> None:
    from app.subscriptions import aware
    now = datetime.now(timezone.utc)
    # Renewing early adds a month on top of the days that are left (same plan),
    # instead of throwing the remaining days away.
    base = now
    for other in db.query(Subscription).filter(
        Subscription.user_id == subscription.user_id, Subscription.id != subscription.id,
        Subscription.plan == subscription.plan, Subscription.status == SubscriptionStatus.active,
    ).all():
        if other.expires_at and aware(other.expires_at) > base:
            base = aware(other.expires_at)
    subscription.status = SubscriptionStatus.active
    subscription.activated_at = now
    subscription.expires_at = base + timedelta(days=30)
    subscription.reminded_at = None
    subscription.user.plan = subscription.plan
    db.commit()
    background_tasks.add_task(
        _send_email_best_effort,
        notifications.send_payment_confirmation_email,
        subscription.user.email, subscription.plan, subscription.amount_rub, subscription.expires_at,
    )
    background_tasks.add_task(
        _send_alert_best_effort, alerts.payment_received,
        subscription.user.email, subscription.plan, subscription.amount_rub,
    )
    # Resolved synchronously (db is still valid here) — the background task
    # itself must not touch `db`, since FastAPI closes it right after the
    # response is sent, before background tasks run.
    project_slugs = [p.slug for p in subscription.user.projects]
    background_tasks.add_task(_resume_paused_projects_best_effort, project_slugs)
    background_tasks.add_task(_apply_plan_limits_best_effort, project_slugs, subscription.plan)


def _apply_plan_limits_best_effort(project_slugs: list[str], plan: str) -> None:
    """After an upgrade, raise the limits of the user's running containers
    right away (no redeploy needed). Best-effort — a failure here must never
    break the payment flow."""
    from app import deployer
    from app.config import PLAN_MEM_LIMITS, PLAN_CPU_QUOTAS, DEFAULT_MEM_LIMIT, DEFAULT_CPU_QUOTA
    mem = PLAN_MEM_LIMITS.get(plan, DEFAULT_MEM_LIMIT)
    cpu = PLAN_CPU_QUOTAS.get(plan, DEFAULT_CPU_QUOTA)
    for slug in project_slugs:
        try:
            deployer.update_limits(slug, mem, cpu)
        except Exception as exc:
            print(f"[plan] не удалось обновить лимиты {slug}: {exc}")


def _pause_projects_best_effort(project_slugs: list[str]) -> None:
    """Stops (doesn't delete) the given projects' containers — used when a plan
    lapses and the user is over the Free quota. Reversible: paying resumes them."""
    from app import deployer
    for slug in project_slugs:
        try:
            deployer.pause_container(slug)
        except Exception as exc:
            print(f"[plan] не удалось остановить {slug}: {exc}")


def _resume_paused_projects_best_effort(project_slugs: list[str]) -> None:
    """Best-effort — if a project was paused by the trial-expiry sweep,
    upgrading should bring it back online immediately rather than leaving
    the user to wonder why they paid but their site is still down."""
    from app import deployer
    for slug in project_slugs:
        try:
            deployer.resume_container(slug)
        except Exception as exc:
            print(f"[trial] не удалось возобновить {slug}: {exc}")


def _send_email_best_effort(send_fn, *args) -> None:
    """Runs an email-sending function and swallows the error — used from
    BackgroundTasks so a broken SMTP config never surfaces as a failed
    registration or payment. The failure is still logged (visible via
    `docker logs`) so it's diagnosable without being fatal to the request
    that triggered it — this is a courtesy notification, not part of the
    transaction it's attached to.
    """
    try:
        send_fn(*args)
    except notifications.EmailNotConfigured as exc:
        print(f"[email] отправка пропущена: {exc}")
    except notifications.EmailError as exc:
        print(f"[email] отправка не удалась: {exc}")
        # A configured-but-failing mailer means customers silently get no
        # receipts — tell the admin instead of letting it rot unnoticed.
        _send_alert_best_effort(alerts.send_admin_alert, f"✉️ Не удалось отправить письмо клиенту: {exc}")
    except Exception as exc:
        print(f"[email] неожиданная ошибка при отправке: {exc}")


def _send_alert_best_effort(send_fn, *args) -> None:
    """Same best-effort convention as _send_email_best_effort, for admin
    Telegram alerts — a missing/misconfigured alerts bot must never affect
    the request that triggered the alert."""
    try:
        send_fn(*args)
    except alerts.AlertError as exc:
        print(f"[alert] отправка не удалась: {exc}")
    except Exception as exc:
        print(f"[alert] неожиданная ошибка при отправке: {exc}")


# ---------- Admin (existing, unchanged behaviour) ----------

@app.post("/admin/sweep-expired-trials", dependencies=[Depends(require_admin)])
def sweep_expired_trials(db: Session = Depends(get_db)):
    """Pauses (not deletes) every running container belonging to a
    free-plan user whose trial period is over. Reversible — the moment
    the user upgrades, the exact same container starts back up via
    deployer.resume_container(), no redeploy needed.

    Meant to be called once a day from a host-level cron job (see
    scripts/verf-sweep-trials.sh in the repo), the same pattern as
    scripts/verf-monitor.sh — not something the app schedules itself,
    since FastAPI has no built-in cron.
    """
    from app import deployer

    paused_projects = []
    users = db.query(User).filter_by(plan="free").all()
    for user in users:
        if not trial.is_trial_expired(user.plan, user.created_at):
            continue
        for project in user.projects:
            if deployer.pause_container(project.slug):
                paused_projects.append(project.slug)

    return {"checked_users": len(users), "paused_projects": paused_projects}


@app.post("/projects", response_model=ProjectOut, dependencies=[Depends(require_admin)])
def create_project(payload: ProjectCreate, db: Session = Depends(get_db)):
    if db.query(Project).filter_by(slug=payload.slug).first():
        raise HTTPException(status_code=409, detail="Проект с таким slug уже существует")

    repo_url = payload.repo_url or f"https://github.com/{payload.repo_full_name}.git"

    project = Project(
        slug=payload.slug,
        repo_url=repo_url,
        branch=payload.branch,
        kind=payload.kind,
        env_json=json.dumps(payload.env),
    )
    db.add(project)
    db.commit()
    db.refresh(project)
    return _to_project_out(project)


@app.get("/projects", response_model=list[ProjectOut], dependencies=[Depends(require_admin)])
def list_projects(db: Session = Depends(get_db)):
    return [_to_project_out(p) for p in db.query(Project).all()]


@app.delete("/projects/{slug}", dependencies=[Depends(require_admin)])
def delete_project(slug: str, db: Session = Depends(get_db)):
    project = db.query(Project).filter_by(slug=slug).first()
    if not project:
        raise HTTPException(status_code=404, detail="Проект не найден")
    from app import deployer
    deployer.stop_and_remove(project.slug)
    db.delete(project)
    db.commit()
    return {"deleted": slug}


@app.get("/projects/{slug}/deployments", response_model=list[DeploymentOut], dependencies=[Depends(require_admin)])
def list_deployments(slug: str, db: Session = Depends(get_db)):
    project = db.query(Project).filter_by(slug=slug).first()
    if not project:
        raise HTTPException(status_code=404, detail="Проект не найден")
    return [_to_deployment_out(d) for d in project.deployments]


@app.post("/webhook/github/{slug}")
async def github_webhook(
    slug: str,
    request: Request,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    x_hub_signature_256: str | None = Header(default=None),
    x_github_event: str | None = Header(default=None),
):
    project = db.query(Project).filter_by(slug=slug).first()
    if not project:
        raise HTTPException(status_code=404, detail="Проект не найден")

    body = await request.body()
    if not verify_signature(body, project.webhook_secret, x_hub_signature_256):
        raise HTTPException(status_code=401, detail="Неверная подпись вебхука")

    if x_github_event == "ping":
        return {"pong": True}

    if project.owner is not None:
        _require_active_trial_or_paid(project.owner)

    if x_github_event != "push":
        return {"ignored": x_github_event}

    payload = json.loads(body or b"{}")
    branch, commit_sha = extract_push_info(payload)
    if branch != project.branch:
        return {"ignored": f"push to {branch}, watching {project.branch}"}

    deployment = Deployment(project_id=project.id, commit_sha=commit_sha, status=DeployStatus.pending)
    db.add(deployment)
    db.commit()
    db.refresh(deployment)

    # Respond to GitHub immediately; the actual build/deploy runs after the response.
    background_tasks.add_task(run_deploy, db, project, deployment)

    return {"deployment_id": deployment.id, "status": deployment.status}


_DOMAIN_RE = re.compile(r"^(?=.{1,253}$)(?:[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?\.)+[a-zA-Z]{2,}$")


def _validate_domain(raw: str) -> str:
    domain = raw.strip().lower().rstrip(".")
    if domain == DOMAIN_SUFFIX or domain.endswith(f".{DOMAIN_SUFFIX}"):
        raise HTTPException(
            status_code=400,
            detail=f"Нельзя привязать поддомен {DOMAIN_SUFFIX} этим способом — он уже твой по умолчанию",
        )
    if not _DOMAIN_RE.match(domain):
        raise HTTPException(status_code=400, detail="Похоже, это не настоящий домен — например, example.com")
    return domain


def _to_project_out(p: Project) -> ProjectOut:
    return ProjectOut(
        id=p.id, slug=p.slug, repo_url=p.repo_url, branch=p.branch, kind=p.kind,
        webhook_secret=p.webhook_secret, webhook_auto_configured=p.webhook_auto_configured,
        custom_domain=p.custom_domain,
        url=f"https://{p.slug}.{DOMAIN_SUFFIX}",
        custom_domain_url=f"https://{p.custom_domain}" if p.custom_domain else None,
        env=json.loads(p.env_json or "{}"),
    )


def _to_deployment_out(d: Deployment) -> DeploymentOut:
    return DeploymentOut(
        id=d.id, project_id=d.project_id, commit_sha=d.commit_sha, status=d.status,
        log=d.log, port=d.port,
        created_at=d.created_at.isoformat(), finished_at=d.finished_at.isoformat() if d.finished_at else None,
    )
