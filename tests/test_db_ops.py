import json
import sqlite3
from contextlib import closing

import pytest

from scripts.db_ops import main


def test_ops(tmp_path):
    path = tmp_path / "dav.db"
    out = tmp_path / "posts.jsonl"
    base = ["--db", str(path)]
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
        CREATE TABLE kols(id, name);
        INSERT INTO kols VALUES(7,'测试');
        CREATE TABLE posts(id,kol_id,published_at,fetched_at);
        INSERT INTO posts VALUES (1,7,'2026-01-02 00:00:00',''),
        (2,7,'','2026-01-01 16:00:00'),(3,8,'2026-01-02 12:00:00',''),
        (4,7,'2026-01-02T16:00:00Z','');
        CREATE TABLE ai_analysis_logs(id INTEGER PRIMARY KEY, created_at, status, completed_at);
        INSERT INTO ai_analysis_logs VALUES(1,'2026-01-01 15:59:59','failed','done'),
        (2,'2026-01-01 16:00:00','success','done'),(3,'2025-01-01','running',NULL);
        """)
        main(base + ["stats"])
        export = base + [
            "export",
            "--start",
            "2026-01-02",
            "--end",
            "2026-01-02",
            "--kol-id",
            "7",
            "--out",
            str(out),
        ]
        main(export)
        assert [
            json.loads(line)["id"] for line in out.read_text("utf8").splitlines()
        ] == [1, 2]
        with pytest.raises(FileExistsError):
            main(export)
        prune = base + [
            "prune",
            "--table",
            "ai_analysis_logs",
            "--before",
            "2026-01-02",
        ]
        main(prune)
        assert db.execute("SELECT count(*) FROM ai_analysis_logs").fetchone()[0] == 3
        main(prune + ["--apply"])
        assert db.execute("SELECT id FROM ai_analysis_logs ORDER BY id").fetchall() == [
            (2,),
            (3,),
        ]


def test_prompt_cleanup_backup_and_gzip(tmp_path, capsys):
    import gzip

    src = tmp_path / "source.db"
    snapshot = tmp_path / "snapshot.db"
    base = ["--db", str(src)]
    with closing(sqlite3.connect(src)) as db:
        db.executescript("""
        CREATE TABLE ai_analysis_logs(id INTEGER PRIMARY KEY, created_at TEXT,
            status TEXT, completed_at TEXT, prompt_text TEXT);
        INSERT INTO ai_analysis_logs VALUES(1,'2025-01-01','failed','done','内容'),
            (2,'2025-01-01','running',NULL,'keep');
        CREATE TABLE kols(id, name);
        CREATE TABLE posts(id,kol_id,fetched_at TEXT,content TEXT);
        INSERT INTO posts VALUES(1,7,'2025-01-31 16:01:00','正文');
        """)
        main(base + ["breakdown"])
        assert "2025-02 posts 1" in capsys.readouterr().out
        cmd = base + [
            "prune",
            "--table",
            "ai_analysis_logs",
            "--before",
            "2025-02-01",
            "--prompts-only",
            "--apply",
            "--backup",
        ]
        with pytest.raises(FileExistsError):
            main(cmd + [str(src)])
        main(cmd + [str(snapshot)])
        query = "SELECT prompt_text FROM ai_analysis_logs ORDER BY id"
        with closing(sqlite3.connect(snapshot)) as old:
            assert old.execute(query).fetchall() == [("内容",), ("keep",)]
        assert db.execute(query).fetchall() == [(None,), ("keep",)]
        out = tmp_path / "posts.jsonl.gz"
        main(base + ["export", "--out", str(out)])
        with gzip.open(out, "rt", encoding="utf8") as data:
            assert json.loads(data.readline())["content"] == "正文"
