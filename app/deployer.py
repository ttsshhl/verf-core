"""Docker build + run layer.

Requires a Docker daemon (unix:///var/run/docker.sock by default — the
`docker` package picks this up automatically via docker.from_env()).
Not exercised by the test suite in an environment without Docker; the
webhook/builder logic above it is fully covered instead, and this module
is kept thin so the untestable part is as small as possible.
"""
import os
import socket
import time

from app.builder import project_dir
from app.config import (
    DOCKER_NETWORK,
    DOMAIN_SUFFIX,
    TRAEFIK_ENTRYPOINT,
    TRAEFIK_CERTRESOLVER,
    DEFAULT_MEM_LIMIT,
    DEFAULT_CPU_QUOTA,
    TELEGRAM_API_PINNED_IP,
)


class DeployError(Exception):
    pass


def _client():
    import docker  # imported lazily so the rest of the app works without the docker package/daemon present

    try:
        return docker.from_env()
    except Exception as exc:  # pragma: no cover - environment dependent
        raise DeployError(f"Не удалось подключиться к Docker: {exc}")


def ensure_network() -> None:
    client = _client()
    existing = [n for n in client.networks.list() if n.name == DOCKER_NETWORK]
    if not existing:
        client.networks.create(DOCKER_NETWORK, driver="bridge")


def build_image(slug: str, deployment_id: str) -> str:
    client = _client()
    image_tag = f"verf/{slug}:{deployment_id}"
    root = project_dir(slug)
    try:
        _, log_stream = client.images.build(path=str(root), tag=image_tag, rm=True)
        for chunk in log_stream:
            # chunk is a dict like {"stream": "..."} — caller can persist this if desired
            pass
    except Exception as exc:  # docker.errors.BuildError, APIError, etc.
        raise DeployError(f"Сборка образа не удалась: {exc}")
    return image_tag


def _labels(slug: str, internal_port: int, custom_domain: str | None = None) -> dict:
    router = f"verf-{slug}"
    host_rule = f"Host(`{slug}.{DOMAIN_SUFFIX}`)"
    labels = {
        "traefik.enable": "true",
        f"traefik.http.routers.{router}.rule": host_rule,
        f"traefik.http.routers.{router}.entrypoints": TRAEFIK_ENTRYPOINT,
        f"traefik.http.routers.{router}.tls.certresolver": TRAEFIK_CERTRESOLVER,
        # Request a *wildcard* cert (*.verfdeploy.ru) instead of one scoped to
        # this exact subdomain. Traefik caches ACME certs by domain set, so
        # the first-ever project deploy pays the ~5-15min reg.ru DNS-01
        # propagation wait ONCE — every subsequent project (any slug) reuses
        # the same cached wildcard cert instantly instead of repeating it.
        f"traefik.http.routers.{router}.tls.domains[0].main": f"*.{DOMAIN_SUFFIX}",
        f"traefik.http.routers.{router}.tls.domains[0].sans": DOMAIN_SUFFIX,
        # Explicit service (port) — needed once a second router (custom
        # domain, below) has to reference this same backend by name; Traefik's
        # implicit single-service auto-detection isn't reliably referenceable
        # across multiple routers on one container.
        f"traefik.http.services.{router}.loadbalancer.server.port": str(internal_port),
    }

    if custom_domain:
        # A user's own domain needs its own router + its own certificate —
        # DNS-01 (the "le" resolver above) is only possible for domains we
        # control DNS for (verfdeploy.ru, via reg.ru's API). For a domain a
        # user owns, we have no registrar access, so this router uses
        # HTTP-01 instead (the "http" resolver, configured separately in
        # docker-compose) — it self-verifies ownership implicitly: the
        # challenge can only succeed if the domain's DNS genuinely points
        # here, so there's no separate "verify ownership" step to build.
        custom_router = f"{router}-custom"
        labels.update({
            f"traefik.http.routers.{custom_router}.rule": f"Host(`{custom_domain}`)",
            f"traefik.http.routers.{custom_router}.entrypoints": TRAEFIK_ENTRYPOINT,
            f"traefik.http.routers.{custom_router}.tls.certresolver": "http",
            f"traefik.http.routers.{custom_router}.service": router,
        })

    return labels


DATA_MOUNT = "/data"


def data_volume_name(slug: str) -> str:
    """Per-project named Docker volume that survives redeploys / container
    recreation. Mounted at /data inside the user's container."""
    return f"verf-data-{slug}"


# Files an app creates/changes at runtime that are almost certainly *its data*
# (database files, JSON/CSV "databases", pickles). Beginners — and AI-generated
# bots — write them next to the code instead of into /data, so a plain redeploy
# would silently wipe their users. On every replace we carry them over from the
# old container into the new one, so persistence needs no knowledge of /data.
CARRY_SUFFIXES = (".db", ".sqlite", ".sqlite3", ".db-wal", ".db-shm", ".db-journal",
                  ".json", ".csv", ".pkl", ".pickle")
CARRY_SKIP = ("/site-packages/", "/dist-packages/", "/node_modules/", "/.cache/", "/.npm/",
              "/tmp/", "/proc/", "/sys/", "/usr/", "/var/", "/etc/")
CARRY_MAX_BYTES = 200 * 1024 * 1024


def runtime_data_paths(old) -> list[str]:
    """Paths of data-like files added/modified in `old`'s writable layer."""
    paths = []
    for entry in old.diff() or []:
        if entry.get("Kind") not in (0, 1):  # 0 = changed, 1 = added, 2 = deleted
            continue
        path = entry.get("Path") or ""
        if not path.lower().endswith(CARRY_SUFFIXES):
            continue
        if path.startswith(DATA_MOUNT + "/") or any(part in path for part in CARRY_SKIP):
            continue
        paths.append(path)
    return paths


def carry_over_data(old, new) -> list[str]:
    """Copies runtime data files from `old` (stopped) into `new` (created, not
    started yet). Best-effort per file: a failure here must never block a
    deploy. Returns the paths that were copied."""
    copied, total = [], 0
    try:
        paths = runtime_data_paths(old)
    except Exception:
        return copied
    for path in paths:
        try:
            chunks, stat = old.get_archive(path)
            size = int((stat or {}).get("size") or 0)
            if total + size > CARRY_MAX_BYTES:
                continue
            new.put_archive(os.path.dirname(path) or "/", b"".join(chunks))
            total += size
            copied.append(path)
        except Exception:
            continue
    return copied


def run_container(
    slug: str, image_tag: str, internal_port: int, env: dict | None = None,
    mem_limit: str = DEFAULT_MEM_LIMIT, cpu_quota: int = DEFAULT_CPU_QUOTA,
    custom_domain: str | None = None,
):
    """Start the project's container, replacing any previous one for this slug.

    When there is a previous container, the new one is created first (so a bad
    config fails with the old one untouched), the old one is stopped
    gracefully, its runtime data files (databases, JSON/CSV) are carried over
    into the new one, and then the new one starts — no data loss for apps that
    write next to their code instead of into /data.

    `mem_limit`/`cpu_quota` are resolved by the caller from the project
    owner's plan (app.config.PLAN_MEM_LIMITS / PLAN_CPU_QUOTAS) — this
    function just applies whatever it's given, defaulting to the free tier
    for callers that don't resolve a plan (e.g. admin-created projects).

    `custom_domain`, if set, adds a second Traefik router (HTTP-01 cert)
    routing the user's own domain to this same container alongside the
    normal {slug}.DOMAIN_SUFFIX subdomain.
    """
    client = _client()
    ensure_network()

    container_name = f"verf-{slug}"
    old = None
    try:
        old = client.containers.get(container_name)
    except Exception:
        pass  # no previous deployment — fine

    kwargs = dict(
        name=container_name,
        network=DOCKER_NETWORK,
        environment={"DATA_DIR": DATA_MOUNT, **(env or {})},
        volumes={data_volume_name(slug): {"bind": DATA_MOUNT, "mode": "rw"}},
        labels=_labels(slug, internal_port, custom_domain),
        mem_limit=mem_limit,
        memswap_limit=mem_limit,  # no swap for user containers: one greedy bot must not push the whole host into swap thrash
        cpu_period=100_000,
        cpu_quota=cpu_quota,
        restart_policy={"Name": "unless-stopped"},
        extra_hosts=({"api.telegram.org": TELEGRAM_API_PINNED_IP} if TELEGRAM_API_PINNED_IP else None),
    )

    if old is None:
        try:
            return client.containers.run(image_tag, detach=True, **kwargs).id
        except Exception as exc:
            raise DeployError(f"Запуск контейнера не удался: {exc}")

    # Replacing a running project: create the new container first (a bad
    # image/config fails here with the old one untouched), then stop the old
    # one gracefully so its databases are flushed, carry the data files over,
    # and only then start the new one.
    old.rename(f"{container_name}-old")
    try:
        new = client.containers.create(image_tag, **kwargs)
    except Exception as exc:
        old.rename(container_name)  # roll back the rename so old keeps serving traffic
        raise DeployError(f"Запуск контейнера не удался: {exc}")

    try:
        old.stop(timeout=10)
    except Exception:
        pass
    carry_over_data(old, new)
    try:
        new.start()
    except Exception as exc:
        try:
            new.remove(force=True)
            old.rename(container_name)
            old.start()  # bring the previous version back
        except Exception:
            pass
        raise DeployError(f"Запуск контейнера не удался: {exc}")

    try:
        old.remove()
    except Exception:
        pass
    return new.id


def wait_for_container_port(slug: str, port: int, timeout: float = 15.0) -> bool:
    """Best-effort TCP check that something is actually listening on the
    port we're about to route traffic to.

    A real incident is what this fixes: a project with its own Dockerfile
    whose app listened on 3000, while Traefik's service label pointed at
    8080 (the old blind default) — the deployment showed "running" the
    whole time even though the site was Bad Gateway from the very first
    second, discovered only when someone happened to visit it.

    Connects by the container's own Docker-network hostname
    ("verf-{slug}") — verf-core sits on the same verf-net network as every
    project container, the same way Traefik itself reaches them, so no
    extra network access is needed for this check.
    """
    host = f"verf-{slug}"
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((host, port), timeout=1.5):
                return True
        except OSError:
            time.sleep(0.5)
    return False


def container_log_tail(slug: str, lines: int = 20) -> str:
    """Last log lines of a project's container ('' if it can't be read)."""
    try:
        c = _client().containers.get(f"verf-{slug}")
        return c.logs(tail=lines).decode("utf-8", errors="replace").strip()
    except Exception:
        return ""


def wait_for_stable(slug: str, seconds: float = 15.0) -> tuple[bool, int | None, str]:
    """Watches a freshly started container for a few seconds. A project that
    dies on startup (missing token, bad import…) would otherwise be reported
    as "running" while Docker restarts it forever.

    Returns (stable, exit_code, last_log_lines)."""
    try:
        c = _client().containers.get(f"verf-{slug}")
    except Exception:
        return True, None, ""   # can't inspect — don't fail the deploy on our own uncertainty
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        c.reload()
        state = c.attrs.get("State", {})
        if c.status in ("exited", "dead", "restarting") or c.attrs.get("RestartCount", 0) > 0:
            return False, state.get("ExitCode"), container_log_tail(slug)
        time.sleep(1)
    return True, None, ""


def stop_crashing(slug: str) -> bool:
    """Stops a container even when it is mid restart-loop (pause_container only
    handles "running" ones). Reversible: redeploy or `docker start`."""
    try:
        c = _client().containers.get(f"verf-{slug}")
    except Exception:
        return False
    if c.status in ("running", "restarting"):
        c.stop(timeout=10)
        return True
    return False


def pause_container(slug: str) -> bool:
    """Stops (without removing) a project's container — used when a
    free-trial account expires. Unlike stop_and_remove (project deletion),
    this is reversible: the exact same container, image and state can be
    started again instantly via resume_container() the moment the user
    upgrades, with no redeploy needed. Returns True if a container was
    actually found and stopped, False if there was nothing to pause
    (already stopped, or never successfully deployed).
    """
    client = _client()
    try:
        c = client.containers.get(f"verf-{slug}")
    except Exception:
        return False
    if c.status != "running":
        return False
    c.stop(timeout=10)
    return True


def update_limits(slug: str, mem_limit: str, cpu_quota: int) -> bool:
    """Applies new memory/CPU limits to an already-running container in place
    (docker update) — used right after a plan upgrade so the user sees the
    benefit immediately instead of waiting for their next deploy.
    Returns False if the container doesn't exist."""
    client = _client()
    try:
        c = client.containers.get(f"verf-{slug}")
    except Exception:
        return False
    c.update(mem_limit=mem_limit, memswap_limit=mem_limit, cpu_period=100_000, cpu_quota=cpu_quota)
    return True


def resume_container(slug: str) -> bool:
    """Starts a previously paused container back up — the upgrade-path
    counterpart to pause_container(). Returns True if it was actually
    paused and got started, False if there was nothing to resume."""
    client = _client()
    try:
        c = client.containers.get(f"verf-{slug}")
    except Exception:
        return False
    if c.status == "running":
        return False
    c.start()
    return True


def stop_and_remove(slug: str) -> None:
    client = _client()
    container_name = f"verf-{slug}"
    try:
        c = client.containers.get(container_name)
        c.stop(timeout=10)
        c.remove()
    except Exception:
        pass  # already gone — deleting a project should be idempotent
    # The project is being deleted for good: drop its persistent data too, so a
    # different user who later picks the same slug never sees the old files.
    try:
        client.volumes.get(data_volume_name(slug)).remove(force=True)
    except Exception:
        pass


def get_container_logs(slug: str, tail: int = 200) -> str:
    """Recent stdout/stderr from the project's running container — powers
    the cabinet's log viewer, so users can see crashes/errors themselves
    instead of needing someone with server SSH access to run `docker logs`.
    """
    client = _client()
    try:
        container = client.containers.get(f"verf-{slug}")
    except Exception:
        raise DeployError("Контейнер не найден — возможно, ещё не было ни одного успешного деплоя")

    try:
        raw = container.logs(tail=tail, timestamps=False)
    except Exception as exc:
        raise DeployError(f"Не удалось получить логи: {exc}")
    return raw.decode("utf-8", errors="replace")


class DataTooLarge(DeployError):
    pass


class _IterReader:
    """File-like adapter over an iterator of byte chunks (docker get_archive
    streams a tar), so tarfile can read it in streaming mode."""

    def __init__(self, chunks):
        self._it = iter(chunks)
        self._buf = b""

    def read(self, n: int = -1) -> bytes:
        if n is None or n < 0:
            out = [self._buf]
            out.extend(self._it)
            self._buf = b""
            return b"".join(out)
        while len(self._buf) < n:
            try:
                self._buf += next(self._it)
            except StopIteration:
                break
        out, self._buf = self._buf[:n], self._buf[n:]
        return out


def export_data_zip(slug: str, dest, max_bytes: int) -> int:
    """Pack the project's data into a ZIP at `dest` so the owner can download
    their bot's database / files from the cabinet. Reads straight out of the
    project's container (running or stopped). Two sources:

    * the persistent /data folder  -> `data/...` in the ZIP
    * data-like files the app wrote next to its code (databases, JSON/CSV —
      the same ones carry_over_data() preserves across redeploys; most beginner
      bots keep their DB there, not in /data)  -> `app-files/<path>`

    Returns the number of files written. Raises DataTooLarge if the
    uncompressed size exceeds `max_bytes`, DeployError if nothing can be read.
    """
    import logging
    import shutil
    import tarfile
    import zipfile

    log = logging.getLogger("verf.deployer")
    client = _client()
    try:
        container = client.containers.get(f"verf-{slug}")
    except Exception:
        raise DeployError("Контейнер проекта не найден — возможно, ещё не было ни одного успешного деплоя")

    files = 0
    total = 0

    def _add_tar(zf, stream, prefix, strip_first):
        nonlocal files, total
        with tarfile.open(fileobj=_IterReader(stream), mode="r|") as tar:
            for member in tar:
                parts = [p for p in member.name.split("/") if p not in ("", ".")]
                if strip_first:
                    parts = parts[1:]
                if not parts or ".." in parts:
                    continue
                rel = prefix + "/".join(parts)
                if member.isdir():
                    zf.writestr(rel + "/", b"")
                    continue
                if not member.isfile():
                    continue  # symlinks / devices are not exported
                total += member.size
                if total > max_bytes:
                    raise DataTooLarge(f"Данные больше {max_bytes // (1024 * 1024)} МБ — слишком много для скачивания из кабинета")
                src = tar.extractfile(member)
                if src is None:
                    continue
                with zf.open(rel, "w") as out:
                    shutil.copyfileobj(src, out)
                files += 1

    try:
        with zipfile.ZipFile(dest, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            # 1) the persistent volume
            try:
                stream, _stat = container.get_archive(DATA_MOUNT)
            except Exception as exc:
                log.warning("get_archive(/data) failed for %s: %r", slug, exc)
                stream = None
                data_error = exc
            if stream is not None:
                _add_tar(zf, stream, "data/", strip_first=True)

            # 2) data-like files written next to the code
            try:
                extra = runtime_data_paths(container)
            except Exception as exc:
                log.warning("diff failed for %s: %r", slug, exc)
                extra = []
            for path in extra:
                try:
                    chunks, _st = container.get_archive(path)
                except Exception as exc:
                    log.warning("get_archive(%s) failed for %s: %r", path, slug, exc)
                    continue
                # a single-file tar: member name is the basename
                _add_tar(zf, chunks, "app-files/" + os.path.dirname(path).lstrip("/") + "/", strip_first=False)
    except DeployError:
        raise
    except Exception as exc:
        raise DeployError(f"Не удалось собрать архив: {exc}")

    if files == 0 and stream is None:
        try:
            from docker.errors import NotFound
        except Exception:  # pragma: no cover
            NotFound = ()
        if NotFound and isinstance(data_error, NotFound):
            raise DeployError(
                "В контейнере проекта нет папки /data — он запущен по старой схеме. "
                "Нажми «↻ перезапустить» (или задеплой заново) и попробуй снова"
            )
        raise DeployError(f"Не удалось прочитать /data из контейнера: {str(data_error)[:200]}")
    return files
