import io
import tarfile

import pytest

from app import deployer


class FakeOld:
    def __init__(self, diff, files=None, fail_get=()):
        self._diff, self.files, self.fail_get = diff, files or {}, set(fail_get)
        self.events = []

    def diff(self): return self._diff
    def rename(self, name): self.events.append(("rename", name))
    def stop(self, timeout=10): self.events.append(("stop",))
    def start(self): self.events.append(("start",))
    def remove(self, force=False): self.events.append(("remove",))

    def get_archive(self, path):
        if path in self.fail_get:
            raise RuntimeError("boom")
        data = self.files.get(path, b"x")
        return iter([data]), {"size": len(data)}


class FakeNew:
    id = "new-id"
    def __init__(self): self.puts, self.events = [], []
    def put_archive(self, dest, data): self.puts.append((dest, data)); return True
    def start(self): self.events.append("start")
    def remove(self, force=False): self.events.append("remove")


def _setup(monkeypatch, old, new=None, create_fails=False, start_fails=False):
    new = new or FakeNew()
    if start_fails:
        new.start = lambda: (_ for _ in ()).throw(RuntimeError("cannot start"))

    class Containers:
        def get(self, name): return old
        def create(self, image, **kw):
            if create_fails:
                raise RuntimeError("bad image")
            self.kw = kw
            return new
        def run(self, *a, **k): raise AssertionError("run() must not be used when replacing")

    class Client:
        containers = Containers()

    monkeypatch.setattr(deployer, "_client", lambda: Client())
    monkeypatch.setattr(deployer, "ensure_network", lambda: None)
    return new


def test_only_data_like_files_are_carried(monkeypatch):
    old = FakeOld([
        {"Path": "/app/bot.db", "Kind": 1},
        {"Path": "/app/users.JSON", "Kind": 0},
        {"Path": "/app/bot.db-wal", "Kind": 1},
        {"Path": "/app/main.py", "Kind": 0},                      # code: not carried
        {"Path": "/app/old.db", "Kind": 2},                        # deleted: not carried
        {"Path": "/app/node_modules/x/package.json", "Kind": 1},   # dependency: skipped
        {"Path": "/usr/local/lib/python3.12/site-packages/a.json", "Kind": 1},
        {"Path": "/data/keep.db", "Kind": 1},                      # already persistent
    ])
    assert deployer.runtime_data_paths(old) == ["/app/bot.db", "/app/users.JSON", "/app/bot.db-wal"]


def test_replace_stops_old_copies_data_then_starts_new(monkeypatch):
    old = FakeOld([{"Path": "/app/bot.db", "Kind": 1}, {"Path": "/app/data/users.json", "Kind": 1}])
    new = _setup(monkeypatch, old)
    cid = deployer.run_container("my-bot", "img:2", 8080, {})
    assert cid == "new-id"
    assert [d for d, _ in new.puts] == ["/app", "/app/data"]
    # order: old stopped before new started, old removed at the end
    assert ("stop",) in old.events and old.events[-1] == ("remove",)
    assert new.events == ["start"]


def test_failed_copy_never_blocks_deploy(monkeypatch):
    old = FakeOld([{"Path": "/app/a.db", "Kind": 1}, {"Path": "/app/b.db", "Kind": 1}], fail_get={"/app/a.db"})
    new = _setup(monkeypatch, old)
    deployer.run_container("my-bot", "img:2", 8080, {})
    assert [d for d, _ in new.puts] == ["/app"]   # b.db copied, a.db skipped
    assert new.events == ["start"]


def test_diff_failure_never_blocks_deploy(monkeypatch):
    old = FakeOld([])
    old.diff = lambda: (_ for _ in ()).throw(RuntimeError("daemon hiccup"))
    new = _setup(monkeypatch, old)
    assert deployer.run_container("my-bot", "img:2", 8080, {}) == "new-id"
    assert new.puts == []


def test_oversized_total_is_skipped(monkeypatch):
    monkeypatch.setattr(deployer, "CARRY_MAX_BYTES", 10)
    old = FakeOld([{"Path": "/app/big.db", "Kind": 1}], files={"/app/big.db": b"x" * 50})
    new = _setup(monkeypatch, old)
    deployer.run_container("my-bot", "img:2", 8080, {})
    assert new.puts == []


def test_create_failure_rolls_back_old_untouched(monkeypatch):
    old = FakeOld([{"Path": "/app/bot.db", "Kind": 1}])
    _setup(monkeypatch, old, create_fails=True)
    with pytest.raises(deployer.DeployError):
        deployer.run_container("my-bot", "img:2", 8080, {})
    assert old.events == [("rename", "verf-my-bot-old"), ("rename", "verf-my-bot")]  # never stopped


def test_start_failure_restores_previous_version(monkeypatch):
    old = FakeOld([{"Path": "/app/bot.db", "Kind": 1}])
    _setup(monkeypatch, old, start_fails=True)
    with pytest.raises(deployer.DeployError):
        deployer.run_container("my-bot", "img:2", 8080, {})
    assert ("start",) in old.events and ("rename", "verf-my-bot") in old.events
    assert ("remove",) not in old.events
