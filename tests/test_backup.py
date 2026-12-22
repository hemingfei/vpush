"""管理员备份：在线快照、假 WebDAV、下载/恢复 API。"""
from __future__ import annotations

import os
import sqlite3
import tempfile
import threading
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

import httpx
import pytest
from fastapi.testclient import TestClient

from app.db import DB
from app.main import create_app

_reg_code_seq = 0


@pytest.fixture(autouse=True)
def _ui_only_env(monkeypatch):
    """测试实例必须关闭后台任务（避免抢生产 Telegram 机器人）；经 monkeypatch
    设置，测完自动还原——裸 os.environ 会泄漏到同进程后续测试，把
    create_app 的调度器接线（on_mx_config_changed 等）整体关掉。"""
    monkeypatch.setenv("DAV_UI_ONLY", "1")


def make_client(name="test.db"):
    tmp = tempfile.mkdtemp()
    app = create_app(config=None, db_path=Path(tmp) / name)
    return TestClient(app)


def register(client, username="testadmin", password="secret1234"):
    global _reg_code_seq
    _reg_code_seq += 1
    code = f"BKP{_reg_code_seq:04d}"
    client.app.state.db.add_register_code(code)
    resp = client.post(
        "/api/auth/register",
        json={"username": username, "password": password, "code": code},
    )
    assert resp.status_code == 200, resp.text
    return resp


def auth_headers(client, username="testadmin", password="secret1234"):
    data = register(client, username, password).json()
    client.app.state.db.update_user(data["user"]["id"], is_admin=True)
    return {"Authorization": f"Bearer {data['token']}"}


def user_headers(client, username, password="pass123456"):
    token = register(client, username, password).json()["token"]
    return {"Authorization": f"Bearer {token}"}


def _quick_check(path: Path) -> str:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return conn.execute("PRAGMA quick_check").fetchone()[0]
    finally:
        conn.close()


class FakeDAV:
    """内存 WebDAV：PROPFIND/MKCOL/PUT/GET/DELETE。"""

    def __init__(self, user="u", password="p"):
        self.user = user
        self.password = password
        self.fs: dict[str, bytes] = {}
        self.dirs = {"/vpush-backups"}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        import base64

        expected = "Basic " + base64.b64encode(f"{self.user}:{self.password}".encode()).decode()
        if request.headers.get("authorization") != expected:
            return httpx.Response(401)
        path = urlparse(str(request.url)).path.rstrip("/") or "/"
        name = path.rsplit("/", 1)[-1]
        if request.method == "PROPFIND":
            if path not in self.dirs:
                return httpx.Response(404)
            hrefs = [path + "/"] + [f"{path}/{fn}" for fn in self.fs]
            body = '<?xml version="1.0"?><D:multistatus xmlns:D="DAV:">'
            body += "".join(f"<D:response><D:href>{h}</D:href></D:response>" for h in hrefs)
            body += "</D:multistatus>"
            return httpx.Response(207, text=body)
        if request.method == "MKCOL":
            self.dirs.add(path)
            return httpx.Response(201)
        if request.method == "PUT":
            self.fs[name] = request.content
            return httpx.Response(201)
        if request.method == "GET":
            if name not in self.fs:
                return httpx.Response(404)
            return httpx.Response(200, content=self.fs[name])
        if request.method == "DELETE":
            self.fs.pop(name, None)
            return httpx.Response(204)
        return httpx.Response(405)


def test_join_webdav_strips_duplicate_slashes():
    from app.backup import join_webdav

    assert join_webdav("https://a.com/", "/vpush-backups", "dav-1.db") == (
        "https://a.com/vpush-backups/dav-1.db"
    )
    assert join_webdav("https://a.com/dav/", "vpush-backups/") == (
        "https://a.com/dav/vpush-backups"
    )


def test_snapshot_encrypts_when_credential_key(tmp_path):
    from cryptography.fernet import Fernet

    from app.backup import BACKUP_MAGIC, decrypt_backup_bytes, snapshot

    key = Fernet.generate_key().decode()
    db = DB(tmp_path / "dav.db", credential_key=key)
    db.set_setting("probe", "1")
    path = snapshot(db)
    raw = path.read_bytes()
    assert raw.startswith(BACKUP_MAGIC)
    plain = tmp_path / "plain.db"
    plain.write_bytes(decrypt_backup_bytes(raw, key))
    assert _quick_check(plain) == "ok"
    db.close()


def test_snapshot_quick_check_ok_and_keeps_three(tmp_path):
    from app.backup import snapshot

    db = DB(tmp_path / "dav.db")
    db.set_setting("probe", "1")
    paths = [snapshot(db) for _ in range(4)]
    assert all(p.name.startswith("dav-") and p.suffix == ".db" for p in paths)
    remaining = sorted((tmp_path / "backups").glob("dav-*.db"))
    assert len(remaining) == 3
    assert _quick_check(remaining[-1]) == "ok"


def _write_mtime(path: Path, epoch: int, data: bytes = b"x") -> Path:
    path.write_bytes(data)
    os.utime(path, (epoch, epoch))
    return path


def test_prune_keeps_newest_by_mtime_across_naming(tmp_path):
    """keep 按 mtime：lex 更靠后的 dav-before-* 不能挤掉更新的日备/部署备。"""
    from app.backup import _prune_local

    folder = tmp_path / "backups"
    folder.mkdir()
    stale = _write_mtime(folder / "dav-before-report-v4-20260910-092108.db", 1)
    _write_mtime(folder / "dav-before-report-v4-20260910-092108.db-shm", 1, b"s")
    _write_mtime(folder / "dav.db.20260912-215700", 2)
    deploy = _write_mtime(folder / "dav.db.20260914-220418", 3)
    daily = _write_mtime(folder / "dav-20260915-030001.db", 4)
    (folder / "backup.log").write_text("keep")
    _prune_local(folder, keep=2)
    names = sorted(p.name for p in folder.iterdir())
    assert names == ["backup.log", daily.name, deploy.name]
    assert not stale.exists()
    assert not (folder / "dav-before-report-v4-20260910-092108.db-shm").exists()


def test_scripts_backup_prune_covers_deploy_naming(tmp_path):
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "vpush_backup_script",
        Path(__file__).resolve().parents[1] / "scripts" / "backup.py",
    )
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    folder = tmp_path / "backups"
    folder.mkdir()
    _write_mtime(folder / "dav-before-report-v4.db", 1)
    newest = _write_mtime(folder / "dav.db.20260914-220418", 9)
    mod.prune(folder, 1)
    assert sorted(p.name for p in folder.iterdir()) == [newest.name]


def test_webdav_put_latest_and_keep(tmp_path):
    from app.backup import WebDAV

    fake = FakeDAV()
    client = httpx.Client(transport=httpx.MockTransport(fake))
    dav = WebDAV("https://dav.test", "u", "p", "/vpush-backups", client=client)
    dav.test_connection()
    dav.put("dav-20260801-030000.db", b"one")
    dav.put("dav-20260802-030000.db", b"two")
    dav.put("dav-20260803-030000.db", b"three")
    dav.prune(2)
    assert sorted(fake.fs) == ["dav-20260802-030000.db", "dav-20260803-030000.db"]
    assert dav.latest_name() == "dav-20260803-030000.db"
    assert dav.get("dav-20260803-030000.db") == b"three"


def test_is_due_retries_same_day_until_success(tmp_path):
    from app.backup import is_due

    db = DB(tmp_path / "dav.db")
    now = datetime.now().replace(year=2026, month=8, day=15, hour=4, minute=0, second=0, microsecond=0)
    assert is_due(db, now=now) is False  # 未配置
    db.set_setting("backup_webdav_url", "https://dav.example/webdav")
    db.set_setting("backup_webdav_password", "secret")
    db.set_setting("backup_webdav_hour", "3")
    assert is_due(db, now=now.replace(hour=2)) is False
    assert is_due(db, now=now) is True
    db.set_setting("backup_last_error", "上次失败")
    assert is_due(db, now=now) is True
    db.set_setting("backup_last_ok_at", "2026-08-15T03:01:00")
    assert is_due(db, now=now) is False


def test_download_returns_quick_check_ok_file():
    from app.backup import MSG_BUSY, _op_lock

    client = make_client()
    headers = auth_headers(client)
    resp = client.get("/api/admin/backup/download", headers=headers)
    assert resp.status_code == 200, resp.text
    assert "dav-" in resp.headers.get("content-disposition", "")
    tmp = Path(tempfile.mkdtemp()) / "got.db"
    tmp.write_bytes(resp.content)
    assert _quick_check(tmp) == "ok"

    _op_lock.acquire()
    try:
        busy = client.get("/api/admin/backup/download", headers=headers)
        assert busy.status_code == 409
        assert busy.json()["detail"] == MSG_BUSY
    finally:
        _op_lock.release()


def test_unconfigured_webdav_test_and_restore():
    from app.backup import MSG_NOT_CONFIGURED

    client = make_client()
    headers = auth_headers(client)
    test = client.post("/api/admin/backup/webdav/test", headers=headers, json={})
    assert test.status_code == 400
    assert test.json()["detail"] == MSG_NOT_CONFIGURED
    restore = client.post("/api/admin/backup/restore/webdav", headers=headers)
    assert restore.status_code == 400
    assert restore.json()["detail"] == MSG_NOT_CONFIGURED


def test_corrupt_restore_does_not_clobber_users():
    from app.backup import MSG_BAD_UPLOAD, MSG_CORRUPT

    client = make_client()
    headers = auth_headers(client)
    db = client.app.state.db
    before = len(db.list_users())
    resp = client.post(
        "/api/admin/backup/restore/upload",
        headers=headers,
        files={"file": ("broken.db", b"not a sqlite database", "application/octet-stream")},
    )
    assert resp.status_code == 400
    assert resp.json()["detail"] == MSG_CORRUPT
    assert len(db.list_users()) == before

    bad_ext = client.post(
        "/api/admin/backup/restore/upload",
        headers=headers,
        files={"file": ("notes.txt", b"hello", "text/plain")},
    )
    assert bad_ext.status_code == 400
    assert bad_ext.json()["detail"] == MSG_BAD_UPLOAD


def test_restore_upload_valid_db_replaces_and_rollback_on_reopen_fail(monkeypatch):
    from app.backup import MSG_ROLLBACK, restore_from_bytes, snapshot

    client = make_client()
    headers = auth_headers(client)
    db = client.app.state.db
    snap = snapshot(db)
    db.add_register_code("KEEPME01")
    assert db.get_register_code("KEEPME01")

    restore = client.post(
        "/api/admin/backup/restore/upload",
        headers=headers,
        files={"file": (snap.name, snap.read_bytes(), "application/octet-stream")},
    )
    assert restore.status_code == 200, restore.text
    assert db.get_register_code("KEEPME01") is None

    db.add_register_code("STAY01")
    orig = db.replace_database

    def boom(candidate):
        orig(candidate)
        raise RuntimeError("reopen ping fail")

    monkeypatch.setattr(db, "replace_database", boom)
    with pytest.raises(Exception) as exc:
        restore_from_bytes(db, snap.read_bytes())
    assert MSG_ROLLBACK in str(exc.value)
    assert db.get_register_code("STAY01") is not None


def test_restore_rollback_waits_for_active_readonly_reader(tmp_path, monkeypatch):
    from app.backup import MSG_ROLLBACK, BackupError, restore_from_bytes

    db = DB(tmp_path / "live.sqlite")
    db.set_setting("marker", "old")
    replacement = DB(tmp_path / "replacement.sqlite")
    replacement.set_setting("marker", "new")
    replacement.close()
    replacement_data = Path(replacement.path).read_bytes()
    replacement_done = threading.Event()
    read_active = threading.Event()
    release_read = threading.Event()
    restore_done = threading.Event()
    reader_values = []
    reader_errors = []
    restore_errors = []
    original_connect = sqlite3.connect
    original_replace = db.replace_database
    replace_calls = 0

    def block_read():
        read_active.set()
        if not release_read.wait(2):
            raise TimeoutError("reader release timed out")
        return 1

    def connect(*args, **kwargs):
        conn = original_connect(*args, **kwargs)
        if kwargs.get("uri") and "mode=ro" in str(args[0]):
            conn.create_function("test_block_read", 0, block_read)
        return conn

    def replace_then_fail_once(candidate):
        nonlocal replace_calls
        replace_calls += 1
        original_replace(candidate)
        if replace_calls == 1:
            replacement_done.set()
            if not read_active.wait(2):
                raise TimeoutError("reader did not become active")
            raise RuntimeError("post-replace validation failed")

    def read():
        try:
            if not replacement_done.wait(2):
                raise TimeoutError("replacement did not complete")
            rows = db._read_only_rows(
                "SELECT value, test_block_read() FROM settings WHERE key = 'marker'"
            )
            reader_values.append(rows[0]["value"])
        except BaseException as exc:
            reader_errors.append(exc)

    def restore():
        try:
            restore_from_bytes(db, replacement_data)
        except BaseException as exc:
            restore_errors.append(exc)
        finally:
            restore_done.set()

    monkeypatch.setattr(sqlite3, "connect", connect)
    monkeypatch.setattr(db, "replace_database", replace_then_fail_once)
    reader = threading.Thread(target=read)
    restorer = threading.Thread(target=restore)
    started = []
    try:
        reader.start()
        started.append(reader)
        restorer.start()
        started.append(restorer)
        assert read_active.wait(2)
        assert not restore_done.wait(0.1), "rollback completed while reader was active"
    finally:
        release_read.set()
        for thread in started:
            thread.join(2)
    assert all(not thread.is_alive() for thread in started)
    assert reader_errors == []
    assert reader_values == ["new"]
    assert len(restore_errors) == 1
    assert isinstance(restore_errors[0], BackupError)
    assert restore_errors[0].message == MSG_ROLLBACK
    assert replace_calls == 2
    assert db.get_setting("marker") == "old"


def test_scheduled_upload_and_restore_webdav(monkeypatch):
    from app import backup as backup_mod

    store: dict[str, bytes] = {}

    class MemDAV:
        def __init__(self, cfg):
            self.cfg = cfg

        def test_connection(self):
            return None

        def put(self, name, data):
            store[name] = data

        def prune(self, keep):
            names = sorted(n for n in store if n.startswith("dav-") and n.endswith(".db"))
            for name in names[:-keep]:
                del store[name]

        def latest_name(self):
            names = sorted(n for n in store if n.startswith("dav-") and n.endswith(".db"))
            if not names:
                raise backup_mod.BackupError(backup_mod.MSG_NO_REMOTE)
            return names[-1]

        def get(self, name):
            return store[name]

        def close(self):
            return None

    monkeypatch.setattr(backup_mod, "webdav_client", MemDAV)

    client = make_client()
    headers = auth_headers(client)
    db = client.app.state.db
    saved = client.put(
        "/api/admin/backup/webdav",
        headers=headers,
        json={
            "url": "https://dav.example/webdav",
            "username": "u",
            "password": "secret",
            "path": "/vpush-backups",
            "hour": 0,
            "keep": 2,
        },
    )
    assert saved.status_code == 200, saved.text
    body = saved.json()
    assert "password" not in body
    assert body["password_set"] is True
    assert body["url"] == "https://dav.example/webdav"

    got = client.get("/api/admin/backup", headers=headers).json()
    assert got["password_set"] is True
    assert "password" not in got

    db.add_register_code("BEFORE01")
    assert backup_mod.run_scheduled(db) is True
    assert len(store) == 1
    remote_name = next(iter(store))
    assert db.get_setting("backup_last_remote_name") == remote_name
    assert (db.get_setting("backup_last_ok_at") or "").startswith(datetime.now().strftime("%Y-%m-%d"))

    # keep=2：第三份之后只留 2
    db.set_setting("backup_last_ok_at", "2000-01-01T00:00:00")
    assert backup_mod.run_scheduled(db) is True
    db.set_setting("backup_last_ok_at", "2000-01-01T00:00:00")
    assert backup_mod.run_scheduled(db) is True
    assert len(store) == 2

    db.add_register_code("AFTER01")
    restored = client.post("/api/admin/backup/restore/webdav", headers=headers)
    assert restored.status_code == 200, restored.text
    assert db.get_register_code("AFTER01") is None
    assert db.get_register_code("BEFORE01") is not None


def test_non_admin_backup_routes_403():
    client = make_client()
    headers = user_headers(client, "normaluser")
    assert client.get("/api/admin/backup", headers=headers).status_code == 403
    assert client.put("/api/admin/backup/webdav", headers=headers, json={}).status_code == 403
    assert client.post("/api/admin/backup/webdav/test", headers=headers, json={}).status_code == 403
    assert client.get("/api/admin/backup/download", headers=headers).status_code == 403
    assert client.post("/api/admin/backup/restore/webdav", headers=headers).status_code == 403
    assert client.post(
        "/api/admin/backup/restore/upload",
        headers=headers,
        files={"file": ("x.db", b"abc", "application/octet-stream")},
    ).status_code == 403


def test_database_admin_ops(monkeypatch):
    import gzip

    from app import backup

    client = make_client()
    admin = auth_headers(client)
    user = user_headers(client, "regular")
    base = "/api/admin/database"
    for method, suffix in [
        ("GET", ""),
        ("GET", "/distribution"),
        ("POST", "/cleanup"),
        ("POST", "/export"),
    ]:
        assert (
            client.request(
                method,
                base + suffix,
                headers=user,
                json={"table": "error_logs", "before": "2025-01-01"},
            ).status_code
            == 403
        )
    db = client.app.state.db
    db._conn.execute(
        "INSERT INTO error_logs(level,message,created_at) VALUES('ERROR','hello','2024-01-01')"
    )
    db._conn.commit()
    assert client.get(base, headers=admin).json()["logical"] > 0
    assert client.get(base + "/distribution", headers=admin).json()["months"]
    assert (
        gzip.decompress(client.post(base + "/export", headers=admin, json={}).content)
        == b""
    )

    def clean(**kwargs):
        return client.post(
            base + "/cleanup",
            headers=admin,
            json={"table": "error_logs", "before": "2025-01-01", **kwargs},
        )

    assert clean(table="posts").status_code == 422
    plan = clean().json()
    assert plan["count"] == 1
    assert clean(apply=True, expected={}).status_code == 409
    with monkeypatch.context() as patch:

        def fail(_db):
            raise backup.BackupError("failed")

        patch.setattr(backup, "snapshot", fail)
        assert clean(apply=True, expected=plan).status_code >= 400
    assert clean().json() == plan
    assert clean(apply=True, expected=plan).json()["changed"] == 1
    assert clean().json()["count"] == 0

    # 第二批失败后，第一批已提交，页面必须说明实际进度和备份。
    db._conn.executemany(
        "INSERT INTO error_logs(level,message,created_at) VALUES('ERROR',?,'2024-01-01')",
        [(str(i),) for i in range(1001)],
    )
    db._conn.execute(
        "CREATE TRIGGER fail_last BEFORE DELETE ON error_logs WHEN OLD.message='1000' "
        "BEGIN SELECT RAISE(ABORT, 'interrupted'); END"
    )
    db._conn.commit()
    failed = clean(apply=True, expected=clean().json())
    assert failed.status_code == 503
    assert "已提交 1000 条" in failed.json()["detail"]
    assert "备份文件" in failed.json()["detail"]
    assert clean().json()["count"] == 1
