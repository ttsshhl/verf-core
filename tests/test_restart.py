import json

import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def client(tmp_path, monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app import builder, auth as auth_module
    from app.db import Base, get_db
    from app.main import app

    monkeypatch.setattr(builder, "WORKSPACE_DIR", tmp_path / "workspace")
    monkeypatch.setattr(auth_module, "JWT_SECRET", "test-secret-for-e2e")
    engine = create_engine(f"sqlite:///{tmp_path / 'test.db'}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    def override_get_db():
        db = Session()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    monkeypatch.setattr("app.main.init_db", lambda: None)
    try:
        with TestClient(app) as c:
            c.SessionLocal = Session
            yield c
    finally:
        app.dependency_overrides.clear()


def _h(token):
    return {"Authorization": f"Bearer {token}"}


def _register(client, email="r@example.com"):
    r = client.post("/auth/register", json={"email": email, "password": "Correct-Horse1!"})
    assert r.status_code == 200, r.text
    return r.json()["access_token"]


def _project_with_deployment(client, token, slug="rbot", status="failed", image="verf/rbot:1"):
    from app.models import Deployment, DeployStatus, Project
    client.post("/me/projects", headers=_h(token), json={"slug": slug, "kind": "bot"})
    db = client.SessionLocal()
    project = db.query(Project).filter_by(slug=slug).first()
    if image is not None or status:
        db.add(Deployment(project_id=project.id, status=DeployStatus(status), image_tag=image, port=8000, log=""))
    db.commit()
    db.close()


def _status(client, slug):
    from app.models import Deployment, Project
    db = client.SessionLocal()
    d = db.query(Deployment).join(Project).filter(Project.slug == slug).first()
    st = d.status.value
    log = d.log
    db.close()
    return st, log


def test_restart_recreates_container_with_current_env_and_marks_running(client, monkeypatch):
    from app import deployer
    token = _register(client)
    _project_with_deployment(client, token, status="failed")
    client.put("/me/projects/rbot/env", headers=_h(token), json={"env": {"BOT_TOKEN": "new"}})
    captured = {}

    def fake_run(slug, image, port, env, mem_limit=None, cpu_quota=None, custom_domain=None):
        captured.update(slug=slug, image=image, env=env)
        return "cid"

    monkeypatch.setattr(deployer, "run_container", fake_run)
    r = client.post("/me/projects/rbot/restart", headers=_h(token))
    assert r.status_code == 200, r.text
    assert r.json()["ok"] is True
    assert captured == {"slug": "rbot", "image": "verf/rbot:1", "env": {"BOT_TOKEN": "new"}}
    st, log = _status(client, "rbot")
    assert st == "running" and "Перезапущен" in log


def test_restart_that_crashes_again_reports_hint_and_stops_container(client, monkeypatch):
    from app import deployer
    token = _register(client)
    _project_with_deployment(client, token, status="running")
    stopped = []
    monkeypatch.setattr(deployer, "run_container", lambda *a, **k: "cid")
    monkeypatch.setattr(deployer, "wait_for_stable",
                        lambda slug, seconds=15.0: (False, 1, "aiogram.exceptions.TelegramUnauthorizedError: Unauthorized"))
    monkeypatch.setattr(deployer, "stop_crashing", lambda slug: stopped.append(slug) or True)
    r = client.post("/me/projects/rbot/restart", headers=_h(token))
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is False and body["status"] == "failed"
    assert "Unauthorized" in body["log"]
    assert stopped == ["rbot"]
    assert _status(client, "rbot")[0] == "failed"


def test_restart_never_built_project_is_rejected(client):
    token = _register(client)
    client.post("/me/projects", headers=_h(token), json={"slug": "fresh", "kind": "bot"})
    r = client.post("/me/projects/fresh/restart", headers=_h(token))
    assert r.status_code == 409
    assert "не собирался" in r.json()["detail"]


def test_restart_during_active_deploy_is_rejected(client):
    token = _register(client)
    _project_with_deployment(client, token, status="building", image=None)
    r = client.post("/me/projects/rbot/restart", headers=_h(token))
    assert r.status_code == 409
    assert "деплой" in r.json()["detail"]


def test_restart_requires_ownership_and_auth(client):
    t1 = _register(client, "a@example.com")
    t2 = _register(client, "b@example.com")
    _project_with_deployment(client, t1)
    assert client.post("/me/projects/rbot/restart", headers=_h(t2)).status_code == 404
    assert client.post("/me/projects/rbot/restart").status_code in (401, 403)
