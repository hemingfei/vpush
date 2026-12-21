"""DB 层单元测试：迁移、唯一性与事务一致性。"""
import logging
import sqlite3
import threading
from datetime import datetime
from pathlib import Path

import pytest

from app import db as db_module
from app.db import DB


def test_news_migration_seeds_builtin_sources_and_feeds(tmp_path):
    db = DB(str(tmp_path / "news.db"))
    sources = db._rows("SELECT slug, default_selected FROM news_sources ORDER BY id")
    feeds = db._rows("SELECT url FROM news_feeds ORDER BY id")
    assert [row["slug"] for row in sources] == ["bloomberg", "caixin", "ft", "morganstanley"]
    assert {row["slug"] for row in sources if row["default_selected"] == 1} == {"caixin"}
    assert len(feeds) == 5


def test_paused_source_stays_selected_when_picker_omits_it(tmp_path):
    db = DB(str(tmp_path / "paused-keep.db"))
    uid = db.add_user("reader", "hash")
    bloomberg = db._rows("SELECT id FROM news_sources WHERE slug = 'bloomberg'")[0]["id"]
    caixin = db._rows("SELECT id FROM news_sources WHERE slug = 'caixin'")[0]["id"]
    db.update_news_source(bloomberg, enabled=False)
    db.set_user_news_sources(uid, [bloomberg, caixin])
    db.set_setting("news_select_new_sources_v1", "1")
    db.update_user_atomic(uid, {}, news_source_ids=[caixin])
    assert set(db.list_user_news_source_ids(uid)) == {bloomberg, caixin}
    db.update_news_source(bloomberg, enabled=True)
    db.update_user_atomic(uid, {}, news_source_ids=[caixin])
    assert set(db.list_user_news_source_ids(uid)) == {caixin}


def test_new_internal_sources_select_everyone_immediately(tmp_path):
    db = DB(str(tmp_path / "new-sources.db"))
    early = db.add_user("early", "hash")
    source_id = db.get_or_create_internal_news_source("财新 · 金融", "心裁", "xincai-source-si35")
    assert source_id not in db.list_user_news_source_ids(early)
    assert db.backfill_new_news_sources(datetime(2026, 9, 24, 2, 5)) == 1
    assert source_id in db.list_user_news_source_ids(early)
    later = db.add_user("later", "hash")
    assert source_id in db.list_user_news_source_ids(later)
    newer = db.get_or_create_internal_news_source("财新 · 观点", "心裁", "xincai-source-view")
    assert newer in db.list_user_news_source_ids(early)
    assert newer in db.list_user_news_source_ids(later)
    assert db.backfill_new_news_sources(datetime(2026, 9, 24, 9, 0)) == 0


def test_new_user_gets_only_builtin_news_sources(tmp_path):
    db = DB(str(tmp_path / "news-user.db"))
    uid = db.add_user("reader", "hash")
    ids = db.list_user_news_source_ids(uid)
    assert len(ids) == 1
    assert db._rows("SELECT slug FROM news_sources WHERE id = ?", (ids[0],))[0]["slug"] == "caixin"
    db._execute(
        "INSERT INTO news_sources (slug, name) VALUES ('custom-test', 'Custom Test')"
    )
    uid2 = db.add_user("reader2", "hash")
    assert len(db.list_user_news_source_ids(uid2)) == 1


def test_news_default_backfill_runs_once(tmp_path):
    path = tmp_path / "news-once.db"
    db = DB(str(path))
    uid = db.add_user("reader", "hash")
    db._execute("DELETE FROM user_news_sources WHERE user_id = ?", (uid,))
    db.close()
    reopened = DB(str(path))
    assert reopened.list_user_news_source_ids(uid) == []


def test_existing_users_get_caixin_without_dropping_other_sources(tmp_path):
    path = tmp_path / "caixin-default.db"
    db = DB(str(path))
    uid = db.add_user("reader", "hash")
    caixin_id = db._rows("SELECT id FROM news_sources WHERE slug = 'caixin'")[0]["id"]
    bloomberg_id = db._rows("SELECT id FROM news_sources WHERE slug = 'bloomberg'")[0]["id"]
    db.set_user_news_sources(uid, [bloomberg_id])
    db._execute("DELETE FROM settings WHERE key = 'news_default_caixin_v1'")
    db.close()
    reopened = DB(str(path))
    ids = reopened.list_user_news_source_ids(uid)
    assert caixin_id in ids
    assert bloomberg_id in ids
    reopened.set_user_news_sources(uid, [bloomberg_id])
    reopened.close()
    again = DB(str(path))
    assert again.list_user_news_source_ids(uid) == [bloomberg_id]


def test_legacy_database_gets_news_anchor_and_default_relations(tmp_path):
    path = tmp_path / "legacy-news.db"
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT NOT NULL UNIQUE,
            password_hash TEXT NOT NULL,
            is_admin INTEGER NOT NULL DEFAULT 0,
            wechat_openid TEXT NOT NULL DEFAULT '',
            telegram_chat_id TEXT NOT NULL DEFAULT '',
            telegram_bot_token TEXT NOT NULL DEFAULT '',
            feishu_open_id TEXT NOT NULL DEFAULT '',
            feishu_chat_id TEXT NOT NULL DEFAULT '',
            wecom_webhook TEXT NOT NULL DEFAULT '',
            wecom_webhook_hash TEXT NOT NULL DEFAULT '',
            bark_key TEXT NOT NULL DEFAULT '',
            bark_key_hash TEXT NOT NULL DEFAULT '',
            notify_enabled INTEGER NOT NULL DEFAULT 1,
            daily_report INTEGER NOT NULL DEFAULT 0,
            translate_twitter INTEGER NOT NULL DEFAULT 1,
            push_channels TEXT NOT NULL DEFAULT '',
            dnd_start TEXT NOT NULL DEFAULT '',
            dnd_end TEXT NOT NULL DEFAULT '',
            dnd_allow_favorite INTEGER NOT NULL DEFAULT 0,
            token_version INTEGER NOT NULL DEFAULT 0,
            last_login_at TEXT,
            created_at TEXT NOT NULL DEFAULT (datetime('now'))
        );
        CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        INSERT INTO users (username, password_hash) VALUES ('old-reader', 'hash');
        """
    )
    conn.commit()
    conn.close()

    db = DB(str(path))
    user = db.get_user_by_username("old-reader")
    assert "news_last_seen_at" in {row["name"] for row in db._rows("PRAGMA table_info(users)")}
    assert len(db.list_user_news_source_ids(user["id"])) == 1




def test_transfer_subscriptions_merges_news_sources_and_seen_anchor(tmp_path):
    db = DB(str(tmp_path / "transfer-news.db"))
    source_uid = db.add_user("source-news", "hash")
    target_uid = db.add_user("target-news", "hash")
    source_ids = [row["id"] for row in db._rows(
        "SELECT id FROM news_sources WHERE archived_at IS NULL ORDER BY id"
    )]
    db.set_user_news_sources(source_uid, source_ids[:2])
    db.set_user_news_sources(target_uid, source_ids[1:3])
    db._execute("UPDATE users SET news_last_seen_at = ? WHERE id = ?", ("2026-09-01T11:00:00+00:00", source_uid))
    db._execute("UPDATE users SET news_last_seen_at = ? WHERE id = ?", ("2026-09-01T10:00:00+00:00", target_uid))

    db.transfer_subscriptions(source_uid, target_uid)

    assert db.list_user_news_source_ids(source_uid, include_archived=True) == []
    assert db.list_user_news_source_ids(target_uid) == source_ids[:3]
    assert db.get_user(target_uid)["news_last_seen_at"] == "2026-09-01T11:00:00+00:00"


def test_delete_user_removes_news_source_relations(tmp_path):
    db = DB(str(tmp_path / "delete-news.db"))
    uid = db.add_user("delete-news", "hash")
    db.delete_user(uid)
    assert db._rows("SELECT * FROM user_news_sources WHERE user_id = ?", (uid,)) == []


def test_set_settings_atomic_writes_multiple_values(tmp_path):
    db = DB(str(tmp_path / "settings.db"))
    db.set_settings_atomic({"ima_one": "value-one", "ima_two": "value-two"})
    assert db.get_setting("ima_one") == "value-one"
    assert db.get_setting("ima_two") == "value-two"



def test_set_settings_atomic_rolls_back_all_values_on_sql_error(tmp_path):
    db = DB(str(tmp_path / "settings-rollback.db"))
    db.set_setting("ima_one", "old-one")
    db.set_setting("ima_two", "old-two")
    real_connection = db._conn

    class FailingConnection:
        def __init__(self, connection):
            self.connection = connection
            self.setting_writes = 0

        def execute(self, sql, params=()):
            if sql.startswith("INSERT INTO settings"):
                self.setting_writes += 1
                if self.setting_writes == 2:
                    raise sqlite3.OperationalError("controlled settings failure")
            return self.connection.execute(sql, params)

        def commit(self):
            return self.connection.commit()

        def rollback(self):
            return self.connection.rollback()

    failing = FailingConnection(real_connection)
    db._conn = failing
    try:
        with pytest.raises(sqlite3.OperationalError, match="controlled settings failure"):
            db.set_settings_atomic({"ima_one": "new-one", "ima_two": "new-two"})
    finally:
        db._conn = real_connection

    assert db.get_setting("ima_one") == "old-one"
    assert db.get_setting("ima_two") == "old-two"


def test_db_migrates_secondary_column(tmp_path):
    db = DB(str(tmp_path / "t.db"))
    cols = {r["name"] for r in db._rows("PRAGMA table_info(kols)")}
    assert "secondary" in cols


def test_add_kol_with_secondary(tmp_path):
    db = DB(str(tmp_path / "t.db"))
    kid = db.add_kol("xueqiu", "测试", "999", priority=False, secondary=True)
    kol = db.get_kol(kid)
    assert kol["secondary"] == 1
    assert kol["priority"] == 0


def test_update_kol_secondary_and_mutex(tmp_path):
    db = DB(str(tmp_path / "t.db"))
    kid = db.add_kol("xueqiu", "测试", "999", priority=True)
    # 设 secondary 必须自动清 priority（互斥）
    db.update_kol(kid, secondary=True)
    kol = db.get_kol(kid)
    assert kol["secondary"] == 1 and kol["priority"] == 0
    # 设 priority 必须自动清 secondary
    db.update_kol(kid, priority=True)
    kol = db.get_kol(kid)
    assert kol["priority"] == 1 and kol["secondary"] == 0


def test_set_kols_flag_priority_secondary_mutex(tmp_path):
    db = DB(str(tmp_path / "t.db"))
    kids = [db.add_kol("xueqiu", f"批量{i}", f"bf{i}", priority=True) for i in range(2)]
    db.set_kols_flag(kids, "secondary", True)
    for kid in kids:
        kol = db.get_kol(kid)
        assert kol["secondary"] == 1 and kol["priority"] == 0
    db.set_kols_flag(kids, "priority", True)
    for kid in kids:
        kol = db.get_kol(kid)
        assert kol["priority"] == 1 and kol["secondary"] == 0
    db.set_kols_flag(kids, "priority", False)
    for kid in kids:
        kol = db.get_kol(kid)
        assert kol["priority"] == 0 and kol["secondary"] == 0


def test_add_kol_priority_wins_over_secondary(tmp_path):
    db = DB(str(tmp_path / "t.db"))
    kid = db.add_kol("xueqiu", "测试", "999", priority=True, secondary=True)
    kol = db.get_kol(kid)
    assert kol["priority"] == 1
    assert kol["secondary"] == 0


def test_db_migrates_subscription_secondary_column(tmp_path):
    db = DB(str(tmp_path / "t.db"))
    cols = {r["name"] for r in db._rows("PRAGMA table_info(subscriptions)")}
    assert "secondary" in cols


def test_db_migrates_subscription_hide_images_column(tmp_path):
    path = tmp_path / "legacy.db"
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE subscriptions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            kol_id INTEGER NOT NULL,
            type TEXT NOT NULL DEFAULT 'post',
            favorite INTEGER NOT NULL DEFAULT 0,
            secondary INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL DEFAULT (datetime('now')),
            UNIQUE (user_id, kol_id)
        );
        """
    )
    conn.close()

    db = DB(str(path))
    columns = {r["name"]: r for r in db._rows("PRAGMA table_info(subscriptions)")}
    assert columns["hide_images"]["notnull"] == 1
    assert columns["hide_images"]["dflt_value"] == "0"


def test_set_subscription_secondary(tmp_path):
    db = DB(str(tmp_path / "t.db"))
    uid = db.add_user("u", "h", telegram_chat_id="111")
    kid = db.add_kol("xueqiu", "A", "1")
    db.add_subscription(uid, kid)
    assert db.set_subscription_secondary(uid, kid, True)
    assert kid in db.subscribed_secondary_ids(uid)
    db.set_subscription_secondary(uid, kid, False)
    assert kid not in db.subscribed_secondary_ids(uid)


def test_subscribers_of_kol_includes_secondary(tmp_path):
    db = DB(str(tmp_path / "t.db"))
    uid = db.add_user("u", "h", telegram_chat_id="111")
    kid = db.add_kol("xueqiu", "A", "1")
    db.add_subscription(uid, kid)
    db.set_subscription_secondary(uid, kid, True)
    subs = db.subscribers_of_kol(kid)
    assert subs and subs[0]["secondary"] == 1


def test_list_subscriptions_returns_personal_secondary(tmp_path):
    """list_subscriptions 的 secondary 必须是订阅关系（个人）的，而非 kols 全局列。

    kols 表也有 secondary（全局次要）列，SELECT k.* 与其同名冲突时
    dict(row) 会取到全局值导致个人状态丢失（刷新后铃铛复位）。
    """
    db = DB(str(tmp_path / "t.db"))
    uid = db.add_user("u", "h", telegram_chat_id="111")
    kid = db.add_kol("xueqiu", "A", "1")  # kols.secondary = 0
    db.add_subscription(uid, kid)
    db.set_subscription_secondary(uid, kid, True)  # subscriptions.secondary = 1
    subs = db.list_subscriptions(uid)
    assert subs and subs[0]["secondary"] == 1


def test_subscription_hide_images_defaults_toggles_and_is_user_scoped(tmp_path):
    db = DB(str(tmp_path / "t.db"))
    first_uid = db.add_user("first", "h", telegram_chat_id="111")
    second_uid = db.add_user("second", "h", telegram_chat_id="222")
    kid = db.add_kol("xueqiu", "A", "hide-images")
    db.add_subscription(first_uid, kid)
    db.add_subscription(second_uid, kid)

    assert db.get_subscription(first_uid, kid)["hide_images"] == 0
    assert db.list_subscriptions(first_uid)[0]["hide_images"] == 0
    assert {
        row["id"]: row["hide_images"] for row in db.subscribers_of_kol(kid)
    } == {first_uid: 0, second_uid: 0}

    assert db.set_subscription_hide_images(first_uid, kid, True)
    assert db.get_subscription(first_uid, kid)["hide_images"] == 1
    assert db.get_subscription(second_uid, kid)["hide_images"] == 0
    assert db.list_subscriptions(first_uid)[0]["hide_images"] == 1
    assert {
        row["id"]: row["hide_images"] for row in db.subscribers_of_kol(kid)
    } == {first_uid: 1, second_uid: 0}

    assert db.set_subscription_hide_images(first_uid, kid, False)
    assert db.get_subscription(first_uid, kid)["hide_images"] == 0
    assert not db.set_subscription_hide_images(first_uid, kid + 999, True)


def test_post_tag_state_distinguishes_pending_from_no_match(tmp_path):
    db = DB(str(tmp_path / "t.db"))
    kid = db.add_kol("xueqiu", "测试", "tag-state")
    pending_id = db.insert_post("xueqiu", kid, "pending", "t", "c", "u", "")
    no_match_id = db.insert_post(
        "xueqiu", kid, "no-match", "t", "c", "u", "", tags=[]
    )
    assert pending_id is not None and no_match_id is not None
    pending_row = db.get_post(pending_id)
    no_match_row = db.get_post(no_match_id)
    assert pending_row is not None and no_match_row is not None

    assert pending_row["tags"] == ""
    assert no_match_row["tags"] == "[]"
    assert [p["external_id"] for p in db.list_posts(untagged_only=True)] == ["pending"]
    assert db.tag_stats() == {
        "total": 2,
        "processed": 1,
        "tagged": 0,
        "pending": 1,
    }


def test_duplicate_kol_migration_merges_subscription_flags(tmp_path):
    path = tmp_path / "legacy.db"
    db = DB(str(path))
    uid = db.add_user("merge", "h")
    other_uid = db.add_user("merge-other", "h")
    keep_id = db.add_kol("xueqiu", "A", "same")
    db.add_subscription(uid, keep_id, type="post")
    db.add_subscription(other_uid, keep_id, type="post")
    db.close()

    conn = sqlite3.connect(path)
    conn.execute("DROP INDEX uq_kols_platform_external")
    sub_columns = {
        row[1] for row in conn.execute("PRAGMA table_info(subscriptions)").fetchall()
    }
    if "hide_images" not in sub_columns:
        conn.execute(
            "ALTER TABLE subscriptions "
            "ADD COLUMN hide_images INTEGER NOT NULL DEFAULT 0"
        )
    conn.execute(
        "UPDATE subscriptions SET hide_images = 1 "
        "WHERE user_id = ? AND kol_id = ?",
        (other_uid, keep_id),
    )
    duplicate_id = conn.execute(
        "INSERT INTO kols (platform, name, external_id) VALUES ('xueqiu', 'B', 'same')"
    ).lastrowid
    conn.executemany(
        "INSERT INTO subscriptions "
        "(user_id, kol_id, type, favorite, secondary, hide_images) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        [
            (uid, duplicate_id, "reply", 1, 1, 1),
            (other_uid, duplicate_id, "post", 0, 0, 0),
        ],
    )
    conn.commit()
    conn.close()

    migrated = DB(str(path))
    rows = migrated.list_subscriptions(uid)
    assert len(rows) == 1
    assert rows[0]["subscribe_type"] == "both"
    assert rows[0]["favorite"] == 1
    assert rows[0]["secondary"] == 1
    assert rows[0]["hide_images"] == 1
    assert migrated.list_subscriptions(other_uid)[0]["hide_images"] == 1


def test_transfer_subscriptions_ors_hide_images_and_secondary(tmp_path):
    db = DB(str(tmp_path / "t.db"))
    columns = {r["name"] for r in db._rows("PRAGMA table_info(subscriptions)")}
    if "hide_images" not in columns:
        db._execute(
            "ALTER TABLE subscriptions "
            "ADD COLUMN hide_images INTEGER NOT NULL DEFAULT 0"
        )
    source_uid = db.add_user("source", "h")
    target_uid = db.add_user("target", "h")
    source_hidden = db.add_kol("xueqiu", "A", "source-hidden")
    target_hidden = db.add_kol("xueqiu", "B", "target-hidden")
    source_only = db.add_kol("xueqiu", "C", "source-only")
    for kid in (source_hidden, target_hidden):
        db.add_subscription(target_uid, kid)
    for kid in (source_hidden, target_hidden, source_only):
        db.add_subscription(source_uid, kid)
    db._execute(
        "UPDATE subscriptions SET hide_images = 1, secondary = 1 "
        "WHERE user_id = ? AND kol_id IN (?, ?)",
        (source_uid, source_hidden, source_only),
    )
    db._execute(
        "UPDATE subscriptions SET hide_images = 1, secondary = 1 "
        "WHERE user_id = ? AND kol_id = ?",
        (target_uid, target_hidden),
    )

    db.transfer_subscriptions(source_uid, target_uid)

    transferred = {
        row["kol_id"]: (row["hide_images"], row["secondary"])
        for row in db._rows(
            "SELECT kol_id, hide_images, secondary FROM subscriptions "
            "WHERE user_id = ?",
            (target_uid,),
        )
    }
    assert transferred == {
        source_hidden: (1, 1),
        target_hidden: (1, 1),
        source_only: (1, 1),
    }
    assert db.list_subscriptions(source_uid) == []


def test_kol_and_pending_request_unique_indexes(tmp_path):
    db = DB(str(tmp_path / "t.db"))
    uid = db.add_user("unique", "h")
    db.add_kol("xueqiu", "A", "same")
    with pytest.raises(ValueError):
        db.add_kol("xueqiu", "B", "same")
    cid = db.add_category("宏观")
    db.add_kol_request("weibo", "same", uid, category_id=cid)
    with pytest.raises(ValueError):
        db.add_kol_request("weibo", "same", uid, category_id=cid)

    indexes = {r["name"] for r in db._rows("PRAGMA index_list(kols)")}
    assert "uq_kols_platform_external" in indexes
    request_indexes = {r["name"] for r in db._rows("PRAGMA index_list(kol_requests)")}
    assert "uq_kol_requests_pending" in request_indexes


def test_delete_kol_rolls_back_on_failure(tmp_path):
    db = DB(str(tmp_path / "t.db"))
    uid = db.add_user("rollback", "h")
    kid = db.add_kol("xueqiu", "A", "rollback")
    db.add_subscription(uid, kid)
    post_id = db.insert_post("xueqiu", kid, "p1", "t", "c", "u", "")
    db.add_push_log(post_id, "telegram", "success", user_id=uid)
    db._execute(
        "CREATE TRIGGER fail_post_delete BEFORE DELETE ON posts "
        "BEGIN SELECT RAISE(ABORT, 'stop'); END"
    )

    with pytest.raises(sqlite3.IntegrityError):
        db.delete_kol(kid)

    assert db.get_kol(kid) is not None
    assert db.list_subscriptions(uid)
    assert db.list_push_logs(user_id=uid)


def test_delete_user_rolls_back_on_failure(tmp_path):
    db = DB(str(tmp_path / "t.db"))
    uid = db.add_user("rollback", "h")
    kid = db.add_kol("xueqiu", "A", "rollback-user")
    db.add_subscription(uid, kid)
    db._execute(
        "CREATE TRIGGER fail_user_delete BEFORE DELETE ON users "
        "BEGIN SELECT RAISE(ABORT, 'stop'); END"
    )

    with pytest.raises(sqlite3.IntegrityError):
        db.delete_user(uid)

    assert db.get_user(uid) is not None
    assert db.list_subscriptions(uid)


def test_update_post_tags_empty_list_marks_post_processed(tmp_path):
    db = DB(str(tmp_path / "t.db"))
    kid = db.add_kol("xueqiu", "测试", "tag-update")
    post_id = db.insert_post("xueqiu", kid, "p1", "t", "c", "u", "")
    assert post_id is not None

    db.update_post_tags(post_id, [])

    row = db.get_post(post_id)
    assert row is not None
    assert row["tags"] == "[]"
    assert db.tag_stats()["pending"] == 0


def test_post_tag_merge_and_append_atomic_under_concurrency(tmp_path):
    """B5: 标签读-改-写全程持 _lock——多个打标线程并发命中同一帖不互相丢标签。"""
    import threading

    db = DB(str(tmp_path / "t.db"))
    kid = db.add_kol("xueqiu", "并发", "tags-atomic")
    post_id = db.insert_post("xueqiu", kid, "p1", "t", "c", "u", "")

    def merge_worker(base):
        for i in range(4):
            db.merge_post_view_tags(post_id, [f"v-{base}-{i}"])

    threads = [threading.Thread(target=merge_worker, args=(b,)) for b in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    tags = db.get_post_tags(post_id)
    # 12 个互不相同标签（< POST_TAGS_MAX）一个不丢；线程顺序不保证，按集合比对
    assert len(tags) == 12
    assert set(tags) == {f"v-{b}-{i}" for b in range(3) for i in range(4)}

    def append_worker(base):
        assert db.append_post_tag(post_id, f"a-{base}") is True

    threads = [threading.Thread(target=append_worker, args=(b,)) for b in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    tags = db.get_post_tags(post_id)
    assert len(tags) == 15  # 12 + 3 恰好到 POST_TAGS_MAX，无丢失
    assert {"a-0", "a-1", "a-2"} <= set(tags)


def test_insert_post_ignore_does_not_leave_open_txn(tmp_path):
    """IGNORE 命中唯一约束后不能留下悬空事务（否则下一个 BEGIN 报 nested transaction）。"""
    db = DB(str(tmp_path / "t.db"))
    kid = db.add_kol("xueqiu", "A", "txn-ignore")
    assert db.insert_post("xueqiu", kid, "p1", "t", "c", "u", "") is not None
    assert db.insert_post("xueqiu", kid, "p1", "t", "c", "u", "") is None  # IGNORE 命中
    assert db.insert_post("xueqiu", kid, "p2", "t", "c", "u", "") is not None
    # 悬空事务会在这里抛 sqlite3.OperationalError: cannot start a transaction within a transaction
    db._conn.execute("BEGIN")
    db._conn.execute("SELECT 1")
    db._conn.commit()


def test_insert_post_stores_simplified_keeps_src(tmp_path):
    db = DB(str(tmp_path / "t.db"))
    kid = db.add_kol("weibo", "繁体号", "tw1")
    pid = db.insert_post(
        "weibo",
        kid,
        "p1",
        "臺灣經濟",
        "這個帳號發了繁體",
        "u",
        "",
        title_src="臺灣經濟",
        content_src="這個帳號發了繁體",
    )
    row = db.get_post(pid)
    assert row["title"] == "台湾经济"
    assert row["content"] == "这个账号发了繁体"
    assert row["title_src"] == "臺灣經濟"
    assert row["content_src"] == "這個帳號發了繁體"

    db.set_post_translation(pid, "發佈更新", "這是譯文繁體", "Published", "This is traditional")
    row = db.get_post(pid)
    assert row["title"] == "发布更新"
    assert row["content"] == "这是译文繁体"
    assert row["title_src"] == "Published"
    assert row["content_src"] == "This is traditional"

    from app.fetchers.base import Post

    live = Post(
        platform="weibo",
        kol_id=kid,
        kol_name="繁体号",
        external_id="p2",
        title="臺灣經濟",
        content="這個帳號發了繁體",
        url="u2",
        published_at="",
        title_src="臺灣經濟",
        content_src="這個帳號發了繁體",
    )
    assert db.insert_posts_batch([live])[0]
    assert live.title == "台湾经济"
    assert live.content == "这个账号发了繁体"
    assert live.title_src == "臺灣經濟"
    assert live.content_src == "這個帳號發了繁體"


def test_register_codes_migrate_batch_columns(tmp_path):
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE register_codes (
            code TEXT PRIMARY KEY,
            note TEXT NOT NULL DEFAULT '',
            used_by INTEGER,
            used_at TEXT,
            created_at TEXT NOT NULL DEFAULT (datetime('now'))
        );
        """
    )
    conn.execute(
        "INSERT INTO register_codes (code, note) VALUES ('OLDCODE1', '朋友'), ('OLDCODE2', '内部')"
    )
    conn.commit()
    conn.close()

    db = DB(str(path))
    cols = {r["name"] for r in db._rows("PRAGMA table_info(register_codes)")}
    assert {"batch_id", "expires_at", "revoked_at", "created_by"} <= cols
    rows = db.list_register_codes()
    assert len(rows) == 2
    assert all(r["batch_id"] for r in rows)
    assert rows[0]["batch_id"] != rows[1]["batch_id"]
    assert all(r["expires_at"] in (None, "") for r in rows)
    assert all(r["revoked_at"] in (None, "") for r in rows)
    db.close()


def test_add_and_list_register_code_batch_fields(tmp_path):
    db = DB(str(tmp_path / "t.db"))
    admin_id = db.add_user("admin01", "h", is_admin=True)
    db.add_register_code(
        "ABCD2345",
        note="朋友",
        batch_id="batch01",
        expires_at="2030-01-01 00:00:00",
        created_by=admin_id,
    )
    db.add_register_code("EFGH6789", note="朋友", batch_id="batch01")
    rows = [r for r in db.list_register_codes() if r["batch_id"] == "batch01"]
    assert {r["code"] for r in rows} == {"ABCD2345", "EFGH6789"}
    one = next(r for r in rows if r["code"] == "ABCD2345")
    assert one["created_by_name"] == "admin01"
    assert one["expires_at"] == "2030-01-01 00:00:00"
    db.close()


def test_register_with_code_rejects_revoked_and_expired(tmp_path):
    db = DB(str(tmp_path / "t.db"))
    db.add_register_code("AVAIL001")
    uid = db.register_with_code("AVAIL001", "user01", "hash")
    assert uid > 0
    with pytest.raises(ValueError, match="无效或已被使用"):
        db.register_with_code("AVAIL001", "user02", "hash")

    db.add_register_code("REVOKED1")
    assert db.revoke_register_code("REVOKED1")
    with pytest.raises(ValueError, match="已作废"):
        db.register_with_code("REVOKED1", "user03", "hash")

    db.add_register_code("EXPIRED1")
    db._execute(
        "UPDATE register_codes SET expires_at = datetime('now', '-1 day') WHERE code = 'EXPIRED1'"
    )
    with pytest.raises(ValueError, match="已过期"):
        db.register_with_code("EXPIRED1", "user04", "hash")
    assert db.get_user_by_username_ci("user03") is None
    assert db.get_user_by_username_ci("user04") is None
    db.close()


def test_revoke_and_update_register_code_note(tmp_path):
    db = DB(str(tmp_path / "t.db"))
    db.add_register_code("NOTE0001", note="朋友", batch_id="b1")
    db.add_register_code("NOTE0002", note="朋友", batch_id="b1")
    db.register_with_code("NOTE0001", "used01", "hash")
    assert db.revoke_register_code("NOTE0001") is False
    assert db.revoke_register_code("NOTE0002") is True
    row = db.get_register_code("NOTE0002")
    assert row["revoked_at"]
    assert db.revoke_unused_in_batch("b1") == 0
    db.add_register_code("NOTE0003", note="x", batch_id="b2")
    db.add_register_code("NOTE0004", note="x", batch_id="b2")
    db.register_with_code("NOTE0003", "used02", "hash")
    assert db.revoke_unused_in_batch("b2") == 1
    assert db.get_register_code("NOTE0003")["revoked_at"] in (None, "")
    assert db.get_register_code("NOTE0004")["revoked_at"]
    db.update_register_code_note("NOTE0003", "给张三")
    assert db.get_register_code("NOTE0003")["note"] == "给张三"
    db.close()


def _ima_row(group_id, media_id, *, name=None, tags=None, **kwargs):
    row = {
        "group_id": group_id,
        "media_id": media_id,
        "day": "0826",
        "valid_day": "0826",
        "name": name or media_id,
        "group_name": group_id,
        "name_folded": (name or media_id).casefold(),
        "metadata_folded": group_id.casefold(),
        "abstract": "abstract",
        "abstract_folded": "abstract",
        "abstract_zh": "",
        "abstract_src_hash": "hash",
        "cover_url": "",
        "tags_json": "[]",
        "size": 0,
        "chars": 8,
        "has_pdf": 1,
        "has_txt": 0,
        "pdf_path": f"{media_id}.pdf",
        "txt_path": "",
        "downloaded_at": "2026-08-26T00:00:00+00:00",
        "tags": tags or [],
    }
    row.update(kwargs)
    return row


def _index_row(
    group_id, media_id, day, *, name="研报.pdf", tags=None, abstract="", abstract_zh=""
):
    tags = tags or []
    return {
        "group_id": group_id,
        "media_id": media_id,
        "day": day,
        "valid_day": int(str(day).isdigit() and len(str(day)) == 4),
        "name": name,
        "group_name": group_id,
        "name_folded": name.casefold(),
        "metadata_folded": f"{group_id} {' '.join(tags)}".casefold(),
        "abstract": abstract,
        "abstract_folded": abstract.casefold(),
        "abstract_zh": abstract_zh,
        "abstract_src_hash": "",
        "cover_url": "",
        "tags": tags,
        "size": 0,
        "chars": 0,
        "has_pdf": 0,
        "has_txt": 0,
        "pdf_path": "",
        "txt_path": "",
        "downloaded_at": "",
    }


def _write_sqlite_script(path, script: str) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(script)
    conn.commit()
    conn.close()


def _ima_index_key_columns(db, name):
    return [
        (row["name"], int(row["desc"]))
        for row in db._rows(f"PRAGMA index_xinfo({name})")
        if row["key"]
    ]


_IMA_LEGACY_TAGS_AND_META = """
CREATE TABLE ima_document_tags (
    group_id TEXT NOT NULL,
    media_id TEXT NOT NULL,
    tag TEXT NOT NULL,
    PRIMARY KEY (group_id, media_id, tag)
);
INSERT INTO ima_document_tags (group_id, media_id, tag)
VALUES ('legacy-group', 'legacy-media', 'legacy-tag');
CREATE TABLE ima_document_index_meta (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    version INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'fallback',
    fingerprint TEXT NOT NULL DEFAULT '',
    rebuilt_at TEXT NOT NULL DEFAULT '',
    duration_ms INTEGER NOT NULL DEFAULT 0,
    document_count INTEGER NOT NULL DEFAULT 0,
    error TEXT NOT NULL DEFAULT ''
);
INSERT INTO ima_document_index_meta (id, fingerprint) VALUES (1, 'legacy-fp');
"""


def test_ima_document_index_schema_and_migration(tmp_path):
    db = DB(str(tmp_path / "ima-index.db"))
    tables = {
        row["name"]
        for row in db._rows(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        )
    }
    assert {
        "ima_document_index",
        "ima_document_tags",
        "ima_document_index_meta",
    } <= tables
    assert {
        "idx_ima_doc_latest",
        "idx_ima_doc_group_latest",
        "idx_ima_doc_tag_group",
        "idx_ima_doc_group_tag",
    } <= {
        row["name"]
        for table in (
            "ima_document_index",
            "ima_document_tags",
        )
        for row in db._rows(f"PRAGMA index_list({table})")
    }
    columns = {row["name"]: row for row in db._rows("PRAGMA table_info(ima_document_index)")}
    assert {
        "group_id",
        "media_id",
        "day",
        "valid_day",
        "sort_date",
        "name",
        "group_name",
        "name_folded",
        "metadata_folded",
        "abstract",
        "abstract_folded",
        "abstract_zh",
        "abstract_src_hash",
        "cover_url",
        "tags_json",
        "size",
        "chars",
        "has_pdf",
        "has_txt",
        "pdf_path",
        "txt_path",
        "downloaded_at",
    } <= columns.keys()
    assert [row["name"] for row in db._rows("PRAGMA table_info(ima_document_index)")] == [
        "group_id",
        "media_id",
        "day",
        "valid_day",
        "sort_date",
        "name",
        "group_name",
        "name_folded",
        "metadata_folded",
        "abstract",
        "abstract_folded",
        "abstract_zh",
        "abstract_src_hash",
        "cover_url",
        "tags_json",
        "size",
        "chars",
        "has_pdf",
        "has_txt",
        "pdf_path",
        "txt_path",
        "downloaded_at",
    ]
    assert columns["day"]["dflt_value"] == "'unknown'"
    assert columns["valid_day"]["type"] == "INTEGER"
    assert columns["sort_date"]["type"] == "TEXT"
    assert columns["sort_date"]["dflt_value"] == "''"
    assert columns["group_id"]["pk"] == 1
    assert columns["media_id"]["pk"] == 2
    tags_info = db._rows("PRAGMA table_info(ima_document_tags)")
    assert [row["name"] for row in tags_info] == ["group_id", "media_id", "tag"]
    assert [int(row["pk"]) for row in tags_info] == [1, 2, 3]
    meta_columns = {
        row["name"]: row
        for row in db._rows("PRAGMA table_info(ima_document_index_meta)")
    }
    assert meta_columns["version"]["dflt_value"] == "1"
    assert meta_columns["id"]["type"] == "INTEGER"
    assert meta_columns["id"]["pk"] == 1

    def index_columns(name):
        return [
            row["name"]
            for row in db._rows(f"PRAGMA index_info({name})")
        ]

    assert index_columns("idx_ima_doc_latest") == [
        "sort_date",
        "name",
        "group_id",
        "media_id",
    ]
    assert index_columns("idx_ima_doc_group_latest") == [
        "group_id",
        "sort_date",
        "name",
        "media_id",
    ]
    assert index_columns("idx_ima_doc_tag_group") == ["tag", "group_id"]
    assert index_columns("idx_ima_doc_group_tag") == ["group_id", "tag"]
    assert {
        "idx_ima_doc_latest",
        "idx_ima_doc_group_latest",
        "idx_ima_doc_tag_group",
        "idx_ima_doc_group_tag",
    } <= {
        row["name"]
        for table in (
            "ima_document_index",
            "ima_document_tags",
        )
        for row in db._rows(f"PRAGMA index_list({table})")
    }
    assert _ima_index_key_columns(db, "idx_ima_doc_latest") == [
        ("sort_date", 1),
        ("name", 1),
        ("group_id", 0),
        ("media_id", 0),
    ]
    assert _ima_index_key_columns(db, "idx_ima_doc_group_latest") == [
        ("group_id", 0),
        ("sort_date", 1),
        ("name", 1),
        ("media_id", 0),
    ]
    assert _ima_index_key_columns(db, "idx_ima_doc_tag_group") == [
        ("tag", 0),
        ("group_id", 0),
    ]
    assert _ima_index_key_columns(db, "idx_ima_doc_group_tag") == [
        ("group_id", 0),
        ("tag", 0),
    ]
    assert db.ima_document_index_meta()["status"] == "fallback"
    assert db.ima_document_index_meta()["version"] == 1
    assert isinstance(db.ima_document_index_meta()["duration_ms"], int)
    db._execute("DELETE FROM ima_document_index_meta")
    fallback = db.ima_document_index_meta()
    assert fallback["status"] == "fallback"
    assert fallback["version"] == 1
    assert isinstance(fallback["document_count"], int)
    db.reopen()
    assert db.ima_document_index_meta()["status"] == "fallback"


def test_ima_document_index_migrates_missing_valid_day(tmp_path):
    path = tmp_path / "ima-missing-valid-day.db"
    _write_sqlite_script(
        path,
        """
        CREATE TABLE ima_document_index (
            group_id TEXT NOT NULL,
            media_id TEXT NOT NULL,
            day TEXT NOT NULL DEFAULT '',
            name TEXT NOT NULL DEFAULT '',
            group_name TEXT NOT NULL DEFAULT '',
            name_folded TEXT NOT NULL DEFAULT '',
            metadata_folded TEXT NOT NULL DEFAULT '',
            abstract TEXT NOT NULL DEFAULT '',
            abstract_folded TEXT NOT NULL DEFAULT '',
            abstract_zh TEXT NOT NULL DEFAULT '',
            abstract_src_hash TEXT NOT NULL DEFAULT '',
            cover_url TEXT NOT NULL DEFAULT '',
            tags_json TEXT NOT NULL DEFAULT '[]',
            size INTEGER NOT NULL DEFAULT 0,
            chars INTEGER NOT NULL DEFAULT 0,
            has_pdf INTEGER NOT NULL DEFAULT 0,
            has_txt INTEGER NOT NULL DEFAULT 0,
            pdf_path TEXT NOT NULL DEFAULT '',
            txt_path TEXT NOT NULL DEFAULT '',
            downloaded_at TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (group_id, media_id)
        );
        INSERT INTO ima_document_index
            (group_id, media_id, day, name, group_name)
        VALUES ('legacy-group', 'legacy-media', '0826', '旧研报', '旧库');
        """
        + _IMA_LEGACY_TAGS_AND_META,
    )

    db = DB(str(path))
    doc_info = {
        row["name"]: row for row in db._rows("PRAGMA table_info(ima_document_index)")
    }
    assert [row["name"] for row in db._rows("PRAGMA table_info(ima_document_index)")] == [
        "group_id",
        "media_id",
        "day",
        "valid_day",
        "sort_date",
        "name",
        "group_name",
        "name_folded",
        "metadata_folded",
        "abstract",
        "abstract_folded",
        "abstract_zh",
        "abstract_src_hash",
        "cover_url",
        "tags_json",
        "size",
        "chars",
        "has_pdf",
        "has_txt",
        "pdf_path",
        "txt_path",
        "downloaded_at",
    ]
    assert doc_info["valid_day"]["type"] == "INTEGER"
    assert doc_info["valid_day"]["dflt_value"] == "0"
    assert doc_info["sort_date"]["type"] == "TEXT"
    assert doc_info["sort_date"]["dflt_value"] == "''"
    assert doc_info["day"]["dflt_value"] == "'unknown'"
    assert db._rows(
        "SELECT group_id, media_id, day, valid_day, name, group_name "
        "FROM ima_document_index"
    ) == [{
        "group_id": "legacy-group",
        "media_id": "legacy-media",
        "day": "0826",
        "valid_day": 1,
        "name": "旧研报",
        "group_name": "旧库",
    }]


def test_ima_document_index_migrates_missing_multiple_columns(tmp_path):
    path = tmp_path / "ima-missing-many.db"
    _write_sqlite_script(
        path,
        """
        CREATE TABLE ima_document_index (
            group_id TEXT,
            media_id TEXT,
            day TEXT,
            name TEXT
        );
        INSERT INTO ima_document_index (group_id, media_id, day, name)
        VALUES ('legacy-group', 'legacy-media', '0826', '残缺研报');
        INSERT INTO ima_document_index (group_id, media_id, day, name)
        VALUES ('legacy-group', 'legacy-media', '0830', '重复应丢');
        """
        + _IMA_LEGACY_TAGS_AND_META,
    )

    db = DB(str(path))
    rows = db._rows(
        "SELECT group_id, media_id, day, valid_day, name, tags_json, size "
        "FROM ima_document_index"
    )
    assert rows == [{
        "group_id": "legacy-group",
        "media_id": "legacy-media",
        "day": "0826",
        "valid_day": 1,
        "name": "残缺研报",
        "tags_json": "[]",
        "size": 0,
    }]
    columns = {
        row["name"]: row for row in db._rows("PRAGMA table_info(ima_document_index)")
    }
    assert columns["abstract"]["dflt_value"] == "''"
    assert columns["has_pdf"]["type"] == "INTEGER"


def test_ima_document_index_repairs_wrong_tag_and_meta_constraints(tmp_path):
    path = tmp_path / "ima-bad-constraints.db"
    _write_sqlite_script(
        path,
        """
        CREATE TABLE ima_document_index (
            group_id TEXT NOT NULL,
            media_id TEXT NOT NULL,
            day TEXT NOT NULL DEFAULT 'unknown',
            valid_day INTEGER NOT NULL DEFAULT 0,
            name TEXT NOT NULL DEFAULT '',
            group_name TEXT NOT NULL DEFAULT '',
            name_folded TEXT NOT NULL DEFAULT '',
            metadata_folded TEXT NOT NULL DEFAULT '',
            abstract TEXT NOT NULL DEFAULT '',
            abstract_folded TEXT NOT NULL DEFAULT '',
            abstract_zh TEXT NOT NULL DEFAULT '',
            abstract_src_hash TEXT NOT NULL DEFAULT '',
            cover_url TEXT NOT NULL DEFAULT '',
            tags_json TEXT NOT NULL DEFAULT '[]',
            size INTEGER NOT NULL DEFAULT 0,
            chars INTEGER NOT NULL DEFAULT 0,
            has_pdf INTEGER NOT NULL DEFAULT 0,
            has_txt INTEGER NOT NULL DEFAULT 0,
            pdf_path TEXT NOT NULL DEFAULT '',
            txt_path TEXT NOT NULL DEFAULT '',
            downloaded_at TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (group_id, media_id)
        );
        INSERT INTO ima_document_index (group_id, media_id, day, valid_day, name)
        VALUES ('legacy-group', 'legacy-media', '0826', 1, '约束修复');
        CREATE TABLE ima_document_tags (
            group_id TEXT NOT NULL,
            media_id TEXT NOT NULL,
            tag TEXT NOT NULL,
            PRIMARY KEY (group_id, media_id)
        );
        INSERT INTO ima_document_tags (group_id, media_id, tag)
        VALUES ('legacy-group', 'legacy-media', 'legacy-tag');
        CREATE TABLE ima_document_index_meta (
            id TEXT,
            version TEXT,
            status TEXT,
            fingerprint TEXT,
            rebuilt_at TEXT,
            duration_ms TEXT,
            document_count TEXT,
            error TEXT,
            CHECK (id > 0)
        );
        INSERT INTO ima_document_index_meta
            (id, version, status, fingerprint, rebuilt_at, duration_ms, document_count, error)
        VALUES ('1', '0', 'ready', 'legacy-fingerprint', 'old', '7', '1', '');
        """,
    )

    db = DB(str(path))
    tags_info = db._rows("PRAGMA table_info(ima_document_tags)")
    assert [row["name"] for row in tags_info] == ["group_id", "media_id", "tag"]
    assert [int(row["pk"]) for row in tags_info] == [1, 2, 3]
    assert db._rows("SELECT group_id, media_id, tag FROM ima_document_tags") == [
        {"group_id": "legacy-group", "media_id": "legacy-media", "tag": "legacy-tag"}
    ]
    meta_info = {
        row["name"]: row for row in db._rows("PRAGMA table_info(ima_document_index_meta)")
    }
    assert meta_info["id"]["type"] == "INTEGER"
    assert meta_info["version"]["dflt_value"] == "1"
    meta_sql = db._rows(
        "SELECT sql FROM sqlite_master WHERE name = 'ima_document_index_meta'"
    )[0]["sql"]
    assert "CHECK (id = 1)" in meta_sql
    assert db._rows(
        "SELECT id, version, status, fingerprint, duration_ms, document_count "
        "FROM ima_document_index_meta"
    ) == [{
        "id": 1,
        "version": 1,
        "status": "ready",
        "fingerprint": "legacy-fingerprint",
        "duration_ms": 7,
        "document_count": 1,
    }]


def test_ima_document_index_collapses_multirow_meta(tmp_path):
    path = tmp_path / "ima-multirow-meta.db"
    _write_sqlite_script(
        path,
        """
        CREATE TABLE ima_document_index (
            group_id TEXT NOT NULL,
            media_id TEXT NOT NULL,
            day TEXT NOT NULL DEFAULT 'unknown',
            valid_day INTEGER NOT NULL DEFAULT 0,
            name TEXT NOT NULL DEFAULT '',
            group_name TEXT NOT NULL DEFAULT '',
            name_folded TEXT NOT NULL DEFAULT '',
            metadata_folded TEXT NOT NULL DEFAULT '',
            abstract TEXT NOT NULL DEFAULT '',
            abstract_folded TEXT NOT NULL DEFAULT '',
            abstract_zh TEXT NOT NULL DEFAULT '',
            abstract_src_hash TEXT NOT NULL DEFAULT '',
            cover_url TEXT NOT NULL DEFAULT '',
            tags_json TEXT NOT NULL DEFAULT '[]',
            size INTEGER NOT NULL DEFAULT 0,
            chars INTEGER NOT NULL DEFAULT 0,
            has_pdf INTEGER NOT NULL DEFAULT 0,
            has_txt INTEGER NOT NULL DEFAULT 0,
            pdf_path TEXT NOT NULL DEFAULT '',
            txt_path TEXT NOT NULL DEFAULT '',
            downloaded_at TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (group_id, media_id)
        );
        CREATE TABLE ima_document_tags (
            group_id TEXT NOT NULL,
            media_id TEXT NOT NULL,
            tag TEXT NOT NULL,
            PRIMARY KEY (group_id, media_id, tag)
        );
        CREATE TABLE ima_document_index_meta (
            id TEXT,
            version TEXT,
            status TEXT,
            fingerprint TEXT,
            rebuilt_at TEXT,
            duration_ms TEXT,
            document_count TEXT,
            error TEXT
        );
        INSERT INTO ima_document_index_meta
            (id, version, status, fingerprint, rebuilt_at, duration_ms, document_count, error)
        VALUES ('2', '0', 'failed', 'other', 'other', '8', '9', 'other');
        INSERT INTO ima_document_index_meta
            (id, version, status, fingerprint, rebuilt_at, duration_ms, document_count, error)
        VALUES ('1', '0', 'ready', 'keep-id-1', 'old', '7', '1', '');
        """,
    )

    db = DB(str(path))
    assert db._rows("SELECT id, fingerprint FROM ima_document_index_meta") == [
        {"id": 1, "fingerprint": "keep-id-1"}
    ]


def test_ima_document_index_index_column_order_and_desc(tmp_path):
    db = DB(str(tmp_path / "ima-index-xinfo.db"))
    assert _ima_index_key_columns(db, "idx_ima_doc_latest") == [
        ("sort_date", 1),
        ("name", 1),
        ("group_id", 0),
        ("media_id", 0),
    ]
    assert _ima_index_key_columns(db, "idx_ima_doc_group_latest") == [
        ("group_id", 0),
        ("sort_date", 1),
        ("name", 1),
        ("media_id", 0),
    ]
    assert _ima_index_key_columns(db, "idx_ima_doc_tag_group") == [
        ("tag", 0),
        ("group_id", 0),
    ]
    assert _ima_index_key_columns(db, "idx_ima_doc_group_tag") == [
        ("group_id", 0),
        ("tag", 0),
    ]


def test_ima_document_index_migration_rolls_back_on_failure(tmp_path, monkeypatch):
    path = tmp_path / "ima-rollback.db"
    _write_sqlite_script(
        path,
        """
        CREATE TABLE ima_document_index (
            group_id TEXT,
            media_id TEXT,
            day TEXT
        );
        INSERT INTO ima_document_index (group_id, media_id, day)
        VALUES ('legacy-group', 'legacy-media', '0826');
        """
        + _IMA_LEGACY_TAGS_AND_META,
    )

    def boom(_sql):
        raise RuntimeError("injected migration failure")

    monkeypatch.setattr(db_module, "_ima_create_table_sql", boom)
    with pytest.raises(RuntimeError, match="injected migration failure"):
        DB(str(path))

    raw = sqlite3.connect(path)
    tables = {
        row[0]
        for row in raw.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        )
    }
    assert "ima_document_index" in tables
    assert "ima_document_index_legacy" not in tables
    assert "ima_document_index_meta_legacy" not in tables
    assert list(raw.execute(
        "SELECT group_id, media_id, day FROM ima_document_index"
    )) == [("legacy-group", "legacy-media", "0826")]
    assert list(raw.execute(
        "SELECT fingerprint FROM ima_document_index_meta"
    )) == [("legacy-fp",)]
    raw.close()


def test_ima_document_group_replace_is_scoped_and_atomic(tmp_path):
    db = DB(str(tmp_path / "ima-group.db"))
    db.replace_ima_document_index(
        [_ima_row("one", "old"), _ima_row("two", "keep")], "before", 10
    )
    db.replace_ima_document_group("one", [_ima_row("one", "new", tags=["new-tag"])])
    assert db._rows("SELECT media_id FROM ima_document_index WHERE group_id = 'one'") == [
        {"media_id": "new"}
    ]
    assert db._rows("SELECT media_id FROM ima_document_index WHERE group_id = 'two'") == [
        {"media_id": "keep"}
    ]
    assert db._rows("SELECT tag FROM ima_document_tags WHERE group_id = 'one'") == [
        {"tag": "new-tag"}
    ]
    db.replace_ima_document_group(
        "one",
        [
            _ima_row("one", "valid", name="valid", day="0826"),
            _ima_row("one", "unknown", name="unknown", day="unknown"),
        ],
    )
    assert db._rows(
        "SELECT day FROM ima_document_index WHERE group_id = 'one' "
        "ORDER BY valid_day DESC, day DESC, name DESC"
    ) == [{"day": "0826"}, {"day": "unknown"}]

    db._execute(
        "CREATE TRIGGER ima_fail_group BEFORE INSERT ON ima_document_index "
        "WHEN NEW.media_id = 'bad' BEGIN SELECT RAISE(ABORT, 'controlled failure'); END"
    )
    with pytest.raises(sqlite3.IntegrityError, match="controlled failure"):
        db.replace_ima_document_group(
            "one", [_ima_row("one", "replacement"), _ima_row("one", "bad")]
        )
    assert db._rows("SELECT media_id FROM ima_document_index WHERE group_id = 'one'") == [
        {"media_id": "unknown"},
        {"media_id": "valid"},
    ]
    assert db._rows("SELECT media_id FROM ima_document_index WHERE group_id = 'two'") == [
        {"media_id": "keep"}
    ]


def test_ima_document_index_replace_and_batch_upsert(tmp_path):
    db = DB(str(tmp_path / "ima-batch.db"))
    first = _ima_row("one", "one", tags=["old"])
    db.replace_ima_document_index([first], "fp-1", 12)
    meta = db.ima_document_index_meta()
    assert meta["status"] == "ready"
    assert meta["version"] == 1
    assert meta["fingerprint"] == "fp-1"
    assert meta["duration_ms"] == 12
    assert meta["document_count"] == 1

    changed = _ima_row("one", "one", name="changed", tags=["new", "second"])
    added = _ima_row("two", "two", tags=["new"])
    assert db.update_ima_document_batch([changed, added], "fp-2") == 2
    assert db._rows(
        "SELECT name FROM ima_document_index WHERE group_id = 'one' AND media_id = 'one'"
    )[0]["name"] == "changed"
    assert db._rows("SELECT tag FROM ima_document_tags WHERE group_id = 'one'") == [
        {"tag": "new"},
        {"tag": "second"},
    ]
    assert db.update_ima_document_batch([], "ignored") == 0
    assert db.ima_document_index_meta()["fingerprint"] == "fp-2"

    db._execute(
        "CREATE TRIGGER ima_fail_batch BEFORE INSERT ON ima_document_index "
        "WHEN NEW.media_id = 'bad' BEGIN SELECT RAISE(ABORT, 'batch failure'); END"
    )
    with pytest.raises(sqlite3.IntegrityError, match="batch failure"):
        db.update_ima_document_batch(
            [_ima_row("one", "one", name="rollback", tags=["rollback"]),
             _ima_row("two", "bad", tags=["bad"])],
            "should-not-persist",
        )
    assert db._rows(
        "SELECT name FROM ima_document_index WHERE group_id = 'one' AND media_id = 'one'"
    )[0]["name"] == "changed"
    assert db._rows("SELECT tag FROM ima_document_tags WHERE group_id = 'one'") == [
        {"tag": "new"},
        {"tag": "second"},
    ]
    assert db.ima_document_index_meta()["fingerprint"] == "fp-2"

    assert db.update_ima_document_batch(
        [_ima_row("three", "same", name="first", tags=["first"]),
         _ima_row("three", "same", name="last", tags=["last"])],
        "fp-3",
    ) == 1
    assert db._rows(
        "SELECT name FROM ima_document_index WHERE group_id = 'three' AND media_id = 'same'"
    ) == [{"name": "last"}]
    assert db._rows("SELECT tag FROM ima_document_tags WHERE group_id = 'three'") == [
        {"tag": "last"}
    ]


def test_ima_document_index_meta_status_and_rollback(tmp_path):
    db = DB(str(tmp_path / "ima-meta.db"))
    db.replace_ima_document_index([_ima_row("one", "old")], "stable", 3)
    db.mark_ima_document_index("rebuilding")
    assert db.ima_document_index_meta()["status"] == "rebuilding"
    with pytest.raises(ValueError, match="invalid"):
        db.mark_ima_document_index("invalid")

    db._execute(
        "CREATE TRIGGER ima_fail_all BEFORE INSERT ON ima_document_index "
        "WHEN NEW.media_id = 'bad' BEGIN SELECT RAISE(ABORT, 'controlled failure'); END"
    )
    with pytest.raises(sqlite3.IntegrityError, match="controlled failure"):
        db.replace_ima_document_index(
            [_ima_row("one", "new"), _ima_row("one", "bad")], "broken", 99
        )
    assert db._rows("SELECT media_id FROM ima_document_index") == [{"media_id": "old"}]
    meta = db.ima_document_index_meta()
    assert meta["status"] == "rebuilding"
    assert meta["fingerprint"] == "stable"
    assert meta["document_count"] == 1


def test_ima_document_index_search_ranking_and_literal_wildcards(tmp_path):
    db = DB(str(tmp_path / "search.sqlite"))
    db.replace_ima_document_index(
        [
            _index_row("semi", "title", "0828", name="全球 AI 展望.pdf"),
            _index_row("semi", "tag", "0829", tags=["AI"]),
            _index_row("semi", "body", "0830", abstract="AI 算力继续增长"),
            _index_row("semi", "literal", "0827", name="100%_覆盖.pdf"),
            _index_row("semi", "unknown", "unknown", name="无日期.pdf"),
            _index_row("other", "hidden", "0831", name="全球 AI 展望.pdf"),
        ],
        "fp",
        1,
    )

    page = db.ima_document_page(["semi"], query="ai", limit=50, offset=0)
    assert [item["media_id"] for item in page["items"][:3]] == ["title", "tag", "body"]
    assert page["document_count"] == 3
    assert page["days"] == []
    assert page["tag_counts"] == {}
    assert db.ima_document_page(["semi"], query="a", limit=50, offset=0)["items"][0][
        "media_id"
    ] == "body"
    assert db.ima_document_page(["semi"], query="a")["document_count"] == 5
    assert page["items"][0]["tags"] == []
    assert page["items"][1]["tags"] == ["AI"]
    assert isinstance(page["items"][0]["has_pdf"], bool)
    assert db.ima_document_page(["semi"], query="100%_", limit=50, offset=0)["items"][0][
        "media_id"
    ] == "literal"
    assert db.ima_document_page(["semi"], query="AI", limit=50, offset=0)[
        "document_count"
    ] == 3
    latest = db.ima_document_page(["semi"], limit=50, offset=0)
    assert latest["items"][-1]["media_id"] == "unknown"
    assert latest["items"][0]["media_id"] == "body"
    assert latest["group_counts"]["semi"] == 5
    assert "other" not in latest["group_counts"]
    all_groups = db.ima_document_page(["semi", "other"], limit=50, offset=0)
    assert all_groups["days"] == []
    assert all_groups["tag_counts"]["AI"] == 1
    assert all_groups["tags"] == ["AI"]
    assert latest["has_more"] is False
    assert latest["offset"] == 0
    assert latest["day"] == ""

    paged = db.ima_document_page(["semi"], limit=2, offset=0)
    assert [item["media_id"] for item in paged["items"]] == ["body", "tag"]
    assert paged["has_more"] is True
    assert paged["document_count"] == 5
    next_page = db.ima_document_page(["semi"], limit=2, offset=2)
    assert [item["media_id"] for item in next_page["items"]] == ["title", "literal"]
    assert next_page["has_more"] is True

    tagged = db.ima_document_page(["semi"], tag="AI")
    assert [item["media_id"] for item in tagged["items"]] == ["tag"]
    assert tagged["tag_counts"] == {"AI": 1}
    assert tagged["tags"] == ["AI"]

    dated = db.ima_document_page(["semi"], day="0828")
    assert [item["media_id"] for item in dated["items"]] == ["title"]
    assert dated["day"] == "0828"

    # 首屏瘦身：facets=False 时列表不变，分面留空（由 facets_only 请求随后补）
    brief = db.ima_document_page(["semi"], limit=50, offset=0, facets=False)
    assert [item["media_id"] for item in brief["items"]] == [
        item["media_id"] for item in latest["items"]
    ]
    assert brief["tag_counts"] == {}
    assert brief["tags"] == []
    assert brief["days"] == []
    assert brief["document_count"] == 0
    assert brief["group_counts"] == {}
    assert brief["has_more"] is False
    assert brief["offset"] == 0
    assert dated["days"] == ["0828"]

    assert db.ima_document_page(["semi"], group="other")["items"] == []
    assert db.ima_document_page([], query="ai")["document_count"] == 0


def test_ima_document_query_matches_chinese_compiled_fields(tmp_path):
    """中文编译产物（abstract_zh / LLM thesis）必须能搜到，且只认 status='ok'。"""
    db = DB(str(tmp_path / "zh-search.sqlite"))
    db.replace_ima_document_index(
        [
            _index_row("semi", "abstract", "0830", abstract_zh="算力资本开支回升"),
            _index_row("semi", "thesis", "0831"),
            _index_row("semi", "failed", "0832"),
        ],
        "fp",
        1,
    )
    db.save_report_extraction(
        "semi", "thesis", thesis="算力资本开支回升带动盈利上修"
    )
    db.save_report_extraction(
        "semi", "failed", thesis="算力资本开支回升待确认", status="failed"
    )

    page = db.ima_document_page(["semi"], query="算力资本开支", limit=50, offset=0)
    assert sorted(item["media_id"] for item in page["items"]) == ["abstract", "thesis"]
    assert page["document_count"] == 2
    assert db.ima_document_match_count(["semi"], query="算力资本开支") == 2
    assert db.ima_document_match_count(["semi"], query="盈利上修") == 1


def test_ima_document_page_has_stable_cross_group_tie_order(tmp_path):
    db = DB(str(tmp_path / "stable-page-order.sqlite"))
    db.replace_ima_document_index(
        [
            _index_row("b", "b2", "0901", name="同名.pdf", tags=["tie"]),
            _index_row("a", "a2", "0901", name="同名.pdf", tags=["tie"]),
            _index_row("b", "b1", "0901", name="同名.pdf", tags=["tie"]),
            _index_row("a", "a1", "0901", name="同名.pdf", tags=["tie"]),
        ],
        "fp",
        1,
    )

    for kwargs in ({}, {"tag": "tie"}, {"query": "同名"}):
        first = db.ima_document_page(
            ["b", "a"], limit=2, offset=0, facets=False, **kwargs
        )
        second = db.ima_document_page(
            ["b", "a"], limit=2, offset=2, facets=False, **kwargs
        )
        assert first == db.ima_document_page(
            ["b", "a"], limit=2, offset=0, facets=False, **kwargs
        )
        assert second == db.ima_document_page(
            ["b", "a"], limit=2, offset=2, facets=False, **kwargs
        )
        assert first["has_more"] is True
        assert second["has_more"] is False
        assert [
            (item["group_id"], item["media_id"])
            for item in first["items"] + second["items"]
        ] == [("a", "a1"), ("a", "a2"), ("b", "b1"), ("b", "b2")]


def _legacy_ima_page_items(
    db, groups, *, query="", day="", tag="", rating="", ticker="", limit=50, offset=0
):
    """旧实现副本：常量 match_rank 打头的全局排序，作为等价性基准。"""
    where_sql, where_params, rank_sql, pattern, rank_n = db._ima_page_filters(
        groups, query, day, tag, rating, ticker
    )
    params = ([pattern] * rank_n + list(where_params)) if pattern else list(where_params)
    rows = db._read_only_rows(
        f"SELECT d.*, {rank_sql} AS match_rank FROM ima_document_index d "
        f"WHERE {where_sql} "
        "ORDER BY match_rank DESC, (d.sort_date = '') ASC, d.sort_date DESC, d.name DESC, "
        "d.group_id ASC, d.media_id ASC LIMIT ? OFFSET ?",
        (*params, limit + 1, offset),
    )
    return [(row["group_id"], row["media_id"]) for row in rows[:limit]], len(rows) > limit


def _seed_page_perf_db(tmp_path):
    """足够多的行，让优化器选择索引有序切片而不是全扫+排序。"""
    db = DB(str(tmp_path / "page-perf.sqlite"))
    rows = []
    for group, total in (("semi", 60), ("other", 60)):
        for index in range(total):
            day = f"{index % 28 + 1:02d}{(index % 12) + 1:02d}"
            rows.append(
                _index_row(
                    group,
                    f"m{index:02d}",
                    day,
                    name=f"{group}-{index:02d}.pdf",
                    tags=["AI"] if index % 3 == 0 else [],
                    abstract="AI 算力继续增长" if index % 5 == 0 else "",
                )
            )
    rows.append(_index_row("semi", "no-date", "unknown", name="无日期.pdf"))
    rows.append(_index_row("macro", "macro-0", "0901", name="宏观.pdf"))
    db.replace_ima_document_index(rows, "fp", 1)
    db.save_report_extraction(
        "semi",
        "m00",
        rating="买入",
        tickers=[{"code": "002428", "name": "云南锗业"}],
        status="ok",
    )
    return db


def test_ima_document_page_single_group_uses_group_index_for_small_authorized_slice(
    tmp_path, monkeypatch
):
    db = DB(str(tmp_path / "single-group-page-perf.sqlite"))
    rows = [
        _index_row(
            "requested",
            f"requested-{index:02d}",
            f"09{index + 1:02d}",
            name=f"requested-{index:02d}.pdf",
        )
        for index in range(3)
    ]
    rows.extend(
        _index_row(
            "unrelated",
            f"unrelated-{index:03d}",
            f"08{index % 30 + 1:02d}",
            name=f"unrelated-{index:03d}.pdf",
        )
        for index in range(300)
    )
    db.replace_ima_document_index(rows, "fp", 1)

    captured: list[tuple[str, list]] = []
    original = db._read_only_rows

    def spy(sql, params=()):
        if "FROM ima_document_index" in sql and "LIMIT" in sql:
            captured.append((sql, list(params)))
        return original(sql, params)

    monkeypatch.setattr(db, "_read_only_rows", spy)
    page = db.ima_document_page(
        ["requested"], limit=2, offset=0, facets=False
    )

    assert [item["group_id"] for item in page["items"]] == [
        "requested",
        "requested",
    ]
    assert len(captured) == 1
    sql, params = captured[0]
    assert "INDEXED BY idx_ima_doc_group_latest" in sql
    assert "WHERE d.group_id IN (?)" in sql
    assert "ORDER BY d.sort_date DESC, d.name DESC, d.media_id ASC" in sql
    plan = [
        row["detail"]
        for row in db._rows("EXPLAIN QUERY PLAN " + sql, params)
    ]
    assert any("idx_ima_doc_group_latest" in detail for detail in plan), plan
    assert not any("TEMP B-TREE FOR ORDER BY" in detail for detail in plan), plan


def test_ima_document_page_plan_uses_latest_index_without_temp_sort(
    tmp_path, monkeypatch
):
    db = _seed_page_perf_db(tmp_path)
    captured: list[tuple[str, list]] = []
    original = db._read_only_rows

    def spy(sql, params=()):
        if "FROM ima_document_index" in sql and "LIMIT" in sql:
            captured.append((sql, list(params)))
        return original(sql, params)

    monkeypatch.setattr(db, "_read_only_rows", spy)
    db.ima_document_page(
        ["semi", "other"], limit=50, offset=0, facets=False
    )
    assert len(captured) == 1
    sql, params = captured[0]
    plan = [row["detail"] for row in db._rows("EXPLAIN QUERY PLAN " + sql, params)]
    assert any("idx_ima_doc_latest" in detail for detail in plan), plan
    assert not any("TEMP B-TREE FOR ORDER BY" in detail for detail in plan), plan


def test_ima_document_page_matches_legacy_order(tmp_path):
    """新查询与旧实现（常量 match_rank 全局排序）在筛选/分页矩阵下结果一致。"""
    db = _seed_page_perf_db(tmp_path)
    cases = [
        {},
        {"limit": 3},
        {"limit": 3, "offset": 2},
        {"limit": 2, "offset": 121},
        {"limit": 2, "offset": 200},
        {"day": "0901"},
        {"tag": "AI"},
        {"query": "算力"},
        {"query": "ai"},
        {"query": "semi-0"},
        {"rating": "买入"},
        {"ticker": "002428"},
        {"ticker": "云南锗业"},
    ]
    for groups in (["semi"], ["semi", "other"], ["semi", "other", "macro"]):
        for kwargs in cases:
            expected, expected_more = _legacy_ima_page_items(db, groups, **kwargs)
            page = db.ima_document_page(groups, **kwargs)
            actual = [(item["group_id"], item["media_id"]) for item in page["items"]]
            label = f"groups={groups} kwargs={kwargs}"
            assert actual == expected, label
            assert page["has_more"] is expected_more, label
            assert [item["media_id"] for item in page["items"]] == [
                media_id for _group, media_id in expected
            ], label


def test_warm_ima_document_page_runs_one_page_query(tmp_path, monkeypatch):
    db = _seed_page_perf_db(tmp_path)
    seen: list[str] = []
    original = db._read_only_rows

    def spy(sql, params=()):
        seen.append(sql)
        return original(sql, params)

    monkeypatch.setattr(db, "_read_only_rows", spy)
    assert db.warm_ima_document_page(limit=50) == 3
    assert sum(
        "INDEXED BY idx_ima_doc_latest" in sql and "LIMIT" in sql
        for sql in seen
    ) == 1


def test_warm_ima_document_page_empty_db_is_noop(tmp_path):
    db = DB(str(tmp_path / "empty-warm.sqlite"))
    assert db.warm_ima_document_page() == 0


@pytest.mark.parametrize(
    ("failure_stage", "error_text"),
    [
        ("group-enumeration", "group enumeration failed"),
        ("page-query", "page query failed"),
    ],
)
def test_warm_ima_document_page_logs_and_degrades_on_failure(
    tmp_path, monkeypatch, caplog, failure_stage, error_text
):
    db = DB(str(tmp_path / f"warm-{failure_stage}.sqlite"))

    def fail(*args, **kwargs):
        raise RuntimeError(error_text)

    if failure_stage == "group-enumeration":
        monkeypatch.setattr(db, "_read_only_rows", fail)
    else:
        db.replace_ima_document_index(
            [_index_row("group-1", "media-1", "2026-09-06")], "fp", 1
        )
        monkeypatch.setattr(db, "ima_document_page", fail)

    with caplog.at_level(logging.WARNING, logger="app.db"):
        assert db.warm_ima_document_page() == 0

    warnings = [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.WARNING
        and record.getMessage().startswith("[ima-page-warmup]")
    ]
    assert len(warnings) == 1
    assert error_text in warnings[0]


def test_ima_document_catalog_stats_and_detail_ambiguity(tmp_path):
    db = DB(str(tmp_path / "catalog.sqlite"))
    db.replace_ima_document_index(
        [
            _index_row("semi", "shared", "0829", name="后发.pdf", tags=["AI"]),
            _index_row("semi", "older", "0828", name="先发.pdf"),
            _index_row("semi", "same-day", "0829", name="最后.pdf"),
            _index_row("semi", "unknown", "unknown", name="未知.pdf"),
            _index_row("macro", "shared", "0830", name="宏观.pdf"),
        ],
        "fp",
        2,
    )
    stats = db.ima_document_catalog_stats(["semi", "macro", "empty"])
    assert stats["semi"]["document_count"] == 4
    assert stats["semi"]["latest_day"] == "0829"
    assert stats["semi"]["latest_title"] == "最后.pdf"
    assert stats["semi"]["latest_media_id"] == "same-day"
    assert stats["macro"]["latest_media_id"] == "shared"
    assert "empty" not in stats
    assert db.ima_document_index_count() == 5

    found = db.ima_document_from_index("shared", ["semi", "macro"], "semi")
    assert found["group_id"] == "semi"
    assert found["name"] == "后发.pdf"
    assert found["tags"] == ["AI"]
    assert found["has_pdf"] is False
    assert db.ima_document_from_index("shared", ["semi", "macro"]) is None
    assert db.ima_document_from_index("shared", ["semi"])["group_id"] == "semi"
    assert db.ima_document_from_index("missing", ["semi"]) is None


def test_ima_catalog_latest_query_uses_group_latest_index_without_temp_sort(
    tmp_path, monkeypatch
):
    db = DB(str(tmp_path / "catalog-plan.sqlite"))
    db.replace_ima_document_index(
        [_index_row("semi", "one", "0829", name="研报.pdf")], "fp", 1
    )
    original = db._read_only_rows
    captured = []

    def capture(sql, params=()):
        captured.append((sql, params))
        return original(sql, params)

    monkeypatch.setattr(db, "_read_only_rows", capture)
    assert db.ima_document_catalog_stats(["semi"])["semi"]["document_count"] == 1

    assert len(captured) == 1
    sql, params = captured[0]
    assert "WITH counts" in sql
    assert "latest.group_id = counts.group_id" in sql
    assert "ORDER BY latest.sort_date DESC, latest.name DESC LIMIT 1" in sql
    plan = db._rows("EXPLAIN QUERY PLAN " + sql, params)
    details = "\n".join(str(row["detail"]) for row in plan)
    assert "idx_ima_doc_group_latest" in details
    assert "TEMP B-TREE" not in details


def test_replace_database_waits_for_active_readers(tmp_path, monkeypatch):
    path = tmp_path / "live.sqlite"
    candidate_path = tmp_path / "candidate.sqlite"
    db = DB(str(path))
    db.set_setting("marker", "old")
    candidate = DB(str(candidate_path))
    candidate.set_setting("marker", "new")
    candidate.close()
    read_active = threading.Event()
    release_read = threading.Event()
    replace_started = threading.Event()
    replace_done = threading.Event()
    errors = []
    original_connect = sqlite3.connect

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

    monkeypatch.setattr(sqlite3, "connect", connect)

    def read():
        try:
            db._read_only_rows("SELECT test_block_read()")
        except BaseException as exc:
            errors.append(exc)

    def replace():
        try:
            replace_started.set()
            db.replace_database(candidate_path)
        except BaseException as exc:
            errors.append(exc)
        finally:
            replace_done.set()

    reader = threading.Thread(target=read)
    replacer = threading.Thread(target=replace)
    started = []
    try:
        reader.start()
        started.append(reader)
        assert read_active.wait(1)
        replacer.start()
        started.append(replacer)
        assert replace_started.wait(1)
        assert not replace_done.wait(0.1), "replace completed while read connection was active"
    finally:
        release_read.set()
        for thread in started:
            thread.join(2)
    assert all(not thread.is_alive() for thread in started)
    assert errors == []
    assert db.get_setting("marker") == "new"


def test_replace_database_failure_wakes_waiting_readers(tmp_path, monkeypatch):
    db = DB(str(tmp_path / "replace-failure.sqlite"))
    db.set_setting("marker", "old")
    candidate = tmp_path / "candidate.sqlite"
    candidate.write_bytes(b"unused")
    copy_started = threading.Event()
    release_copy = threading.Event()
    reader_done = threading.Event()
    replace_errors = []
    reader_errors = []

    def fail_copy(_source, target):
        Path(target).write_bytes(b"partial copy")
        copy_started.set()
        if not release_copy.wait(2):
            raise TimeoutError("copy release timed out")
        raise OSError("copy failed")

    def replace():
        try:
            db.replace_database(candidate)
        except BaseException as exc:
            replace_errors.append(exc)

    def read():
        try:
            db.get_setting("ima_waiting_reader")
        except BaseException as exc:
            reader_errors.append(exc)
        finally:
            reader_done.set()

    monkeypatch.setattr(db_module.shutil, "copy2", fail_copy)
    replacer = threading.Thread(target=replace)
    reader = threading.Thread(target=read)
    started = []
    try:
        replacer.start()
        started.append(replacer)
        assert copy_started.wait(1)
        reader.start()
        started.append(reader)
        assert not reader_done.wait(0.1), "reader bypassed pending replace"
    finally:
        release_copy.set()
        for thread in started:
            thread.join(2)
    assert all(not thread.is_alive() for thread in started)
    assert len(replace_errors) == 1
    assert isinstance(replace_errors[0], OSError)
    assert reader_errors == []
    assert reader_done.is_set()
    assert db.get_setting("marker") == "old"
    # replace-failure.sqlite.lock 是 DB init 的跨进程锁载体（_init_lock），合法存在
    assert {path.name for path in tmp_path.iterdir()} == {
        "candidate.sqlite",
        "replace-failure.sqlite",
        "replace-failure.sqlite.lock",
    }


def test_touch_last_login_ignores_database_locked(tmp_path, monkeypatch):
    db = DB(str(tmp_path / "login-lock.sqlite"))
    user_id = db.add_user("locked", "hash")

    def boom(*_args, **_kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(db, "_execute", boom)
    db.touch_last_login(user_id)


def test_ima_read_models_do_not_wait_for_python_db_lock(tmp_path):
    db = DB(str(tmp_path / "ima-readonly.sqlite"))
    db.replace_ima_document_index(
        [_index_row("semi", "one", "0829", name="研报.pdf")], "fp", 1
    )
    locked = threading.Event()
    release = threading.Event()
    results = {}
    errors = []

    def hold_lock():
        try:
            with db._lock:
                locked.set()
                release.wait(2)
        except BaseException as exc:
            errors.append(exc)

    def read_models():
        try:
            results["page"] = db.ima_document_page(["semi"])["document_count"]
            results["catalog"] = db.ima_document_catalog_stats(["semi"])["semi"][
                "document_count"
            ]
            results["meta"] = db.ima_document_index_meta()["fingerprint"]
            results["count"] = db.ima_document_index_count()
        except BaseException as exc:
            errors.append(exc)

    holder = threading.Thread(target=hold_lock)
    reader = threading.Thread(target=read_models)
    started = []
    try:
        holder.start()
        started.append(holder)
        assert locked.wait(1)
        reader.start()
        started.append(reader)
        reader.join(0.5)
        assert not reader.is_alive(), "IMA reads waited for DB._lock"
    finally:
        release.set()
        for thread in started:
            thread.join(2)
    assert all(not thread.is_alive() for thread in started)
    assert errors == []
    assert results == {"page": 1, "catalog": 1, "meta": "fp", "count": 1}


def test_ima_request_reads_do_not_wait_for_python_db_lock(tmp_path):
    db = DB(str(tmp_path / "ima-request-readonly.sqlite"))
    user_id = db.add_user("reader", "hash")
    db.set_setting("ima_pure_uid", "ima-user")
    db.set_ima_kb_acl("semi", [user_id])
    locked = threading.Event()
    release = threading.Event()
    results = {}
    errors = []

    def hold_lock():
        try:
            with db._lock:
                locked.set()
                release.wait(2)
        except BaseException as exc:
            errors.append(exc)

    def read_request_data():
        try:
            results["user"] = db.get_authenticated_user(user_id)["username"]
            results["setting"] = db.get_setting("ima_pure_uid")
            results["groups"] = db.ima_kb_group_ids_for_user(user_id)
        except BaseException as exc:
            errors.append(exc)

    holder = threading.Thread(target=hold_lock)
    reader = threading.Thread(target=read_request_data)
    started = []
    try:
        holder.start()
        started.append(holder)
        assert locked.wait(1)
        reader.start()
        started.append(reader)
        reader.join(0.5)
        assert not reader.is_alive(), "IMA request reads waited for DB._lock"
    finally:
        release.set()
        for thread in started:
            thread.join(2)
    assert all(not thread.is_alive() for thread in started)
    assert errors == []
    assert results == {
        "user": "reader",
        "setting": "ima-user",
        "groups": ["semi"],
    }


def test_ima_read_models_still_work_with_memory_database():
    db = DB(":memory:")
    db.replace_ima_document_index(
        [_index_row("semi", "one", "0829", name="研报.pdf")], "fp", 1
    )

    assert db.ima_document_page(["semi"])["document_count"] == 1
    assert db.ima_document_catalog_stats(["semi"])["semi"]["document_count"] == 1
    assert db.ima_document_index_meta()["fingerprint"] == "fp"
    assert db.ima_document_index_count() == 1


def test_default_tag_rules_cover_market_topics():
    from app.db import DEFAULT_TAG_RULES
    from app.tagging import TAG_VOCABULARY_MAX

    names = {r["tag"] for r in DEFAULT_TAG_RULES}
    for name in ("宏观", "科技", "美股", "港股", "黄金", "大宗", "医药", "加密", "理念", "调仓"):
        assert name in names
    assert len(DEFAULT_TAG_RULES) <= TAG_VOCABULARY_MAX
    assert all(r.get("keywords") for r in DEFAULT_TAG_RULES)


def test_merge_default_stock_aliases_seeds_and_purges(tmp_path):
    from app.db import DB

    db = DB(str(tmp_path / "alias.db"))
    db.set_stock_aliases(
        [
            {"alias": "宁德", "stock": "宁德时代"},
            {"alias": "涂改液", "stock": "五粮液"},
        ]
    )
    result = db.merge_default_stock_aliases()
    aliases = {a["alias"]: a["stock"] for a in db.get_stock_aliases()}
    assert aliases["涂改液"] == "五粮液"
    assert aliases["宁王"] == "宁德时代"
    assert aliases["药茅"] == "恒瑞医药"
    assert "宁德" not in aliases
    assert any(a["alias"] == "宁德" for a in result["purged"])
    assert {a["alias"] for a in result["seeded"]} == {"宁王", "药茅"}
    db.close()


def test_merge_default_tag_vocabulary_adds_missing_keeps_custom(tmp_path):
    from app.db import DB, DEFAULT_TAG_RULES

    db = DB(str(tmp_path / "t.db"))
    db.set_tag_vocabulary([{"tag": "宏观", "keywords": ["只留央行"]}])
    added = db.merge_default_tag_vocabulary()
    assert added >= 1
    tags = {r["tag"]: r["keywords"] for r in db.get_tag_vocabulary()}
    assert tags["宏观"] == ["只留央行"]
    for rule in DEFAULT_TAG_RULES:
        assert rule["tag"] in tags
    db.close()


def test_news_source_archive_preserves_user_relation(tmp_path):
    db = DB(str(tmp_path / "archive.db"))
    uid = db.add_user("reader", "hash")
    source_id = db.add_news_source("路透市场")
    db.set_user_news_sources(uid, [source_id])
    db.set_news_source_archived(source_id, True)
    assert source_id in db.list_user_news_source_ids(uid, include_archived=True)
    assert source_id not in db.list_user_news_source_ids(uid)
    db.set_news_source_archived(source_id, False)
    assert source_id in db.list_user_news_source_ids(uid)


def test_news_source_hard_delete_cascades_related_rows(tmp_path):
    db = DB(str(tmp_path / "delete.db"))
    uid = db.add_user("reader", "hash")
    source_id = db.add_news_source("待删媒体")
    feed_id = db.add_news_feed(
        source_id, "主源", "https://feed.example/rss", "https://feed.example/rss"
    )
    db.set_user_news_sources(uid, [source_id])
    db.upsert_news_article({
        "source_id": source_id, "feed_id": feed_id, "external_id": "guid-1",
        "title": "First", "url": "https://example.com/1", "author": "A",
        "summary": "S", "content_html": "<p>One</p>", "images": [],
        "published_at": "2026-09-01T00:00:00+00:00",
        "fetched_at": "2026-09-01T00:01:00+00:00", "content_hash": "h1",
    })
    db.set_news_source_archived(source_id, True)
    assert db.delete_news_source(source_id)["id"] == source_id
    assert db.delete_news_source(source_id) is None
    assert db.get_news_source(source_id) is None
    assert db.list_news_feeds(source_id, include_archived=True) == []
    assert db.list_user_news_source_ids(uid) == []
    assert db.count_news_articles_for_source(source_id) == 0
    db.close()


def test_news_feed_hard_delete_cascades_articles(tmp_path):
    db = DB(str(tmp_path / "feed-delete.db"))
    source_id = db.add_news_source("双 Feed 媒体")
    feed_a = db.add_news_feed(source_id, "主源", "https://a.example/rss", "https://a.example/rss")
    feed_b = db.add_news_feed(source_id, "副源", "https://b.example/rss", "https://b.example/rss")
    article = {
        "source_id": source_id, "external_id": "guid-1",
        "title": "T", "url": "https://example.com/1", "author": "A",
        "summary": "S", "content_html": "", "images": [],
        "published_at": "2026-09-01T00:00:00+00:00",
        "fetched_at": "2026-09-01T00:01:00+00:00", "content_hash": "h1",
    }
    db.upsert_news_article({**article, "feed_id": feed_a})
    keep_id = db.upsert_news_article({**article, "feed_id": feed_b, "external_id": "guid-2"})
    assert db.delete_news_feed(feed_a)["id"] == feed_a
    assert db.delete_news_feed(feed_a) is None
    assert db.get_news_feed(feed_a) is None
    assert db.get_news_feed(feed_b) is not None
    assert db.count_news_articles_for_source(source_id) == 1
    assert db.get_news_article(keep_id) is not None
    db.close()


def _news_article_row(source_id, feed_id, external_id, published_at):
    return {
        "source_id": source_id, "feed_id": feed_id, "external_id": external_id,
        "title": f"T-{external_id}", "url": f"https://example.com/{external_id}",
        "author": "A", "summary": "S", "content_html": "<p>body</p>", "images": [],
        "published_at": published_at, "fetched_at": published_at, "content_hash": external_id,
    }


def test_news_batch_upsert_is_atomic(tmp_path):
    db = DB(str(tmp_path / "batch.db"))
    source_id = db.add_news_source("批量源")
    feed_id = db.add_news_feed(source_id, "主源", "https://feed.example/rss", "https://feed.example/rss")
    batch = [
        _news_article_row(source_id, feed_id, "g1", "2026-09-01T00:00:01+00:00"),
        _news_article_row(source_id, feed_id, "g2", "2026-09-01T00:00:02+00:00"),
    ]
    assert db.upsert_news_articles_batch(batch) == 2
    assert db.upsert_news_articles_batch([]) == 0
    batch[1]["title"] = "T-g2-updated"
    db.upsert_news_articles_batch(batch)
    assert db.count_news_articles_for_source(source_id) == 2
    rows = db.list_admin_news_articles(source_id=source_id, limit=10)
    assert {r["title"] for r in rows} == {"T-g1", "T-g2-updated"}
    db.close()


def test_news_next_article_follows_reading_order(tmp_path):
    db = DB(str(tmp_path / "next.db"))
    uid = db.add_user("reader", "hash")
    source_id = db.add_news_source("顺序源")
    db.set_user_news_sources(uid, [source_id])
    feed_id = db.add_news_feed(source_id, "主源", "https://feed.example/rss", "https://feed.example/rss")
    first = db.upsert_news_article(_news_article_row(source_id, feed_id, "g1", "2026-09-01T00:00:01+00:00"))
    second = db.upsert_news_article(_news_article_row(source_id, feed_id, "g2", "2026-09-01T00:00:02+00:00"))
    assert db.get_next_news_article(db.get_news_article(second), uid) == first
    assert db.get_next_news_article(db.get_news_article(first), uid) is None
    db.delete_news_article(first)
    assert db.get_news_article(first) is None
    assert db.get_next_news_article(db.get_news_article(second), uid) is None
    db.close()


def test_news_adjacent_stays_in_subscribed_enabled_sources(tmp_path):
    db = DB(str(tmp_path / "adjacent-sub.db"))
    uid = db.add_user("reader", "hash")
    mine = db.add_news_source("已订")
    other = db.add_news_source("未订")
    paused = db.add_news_source("已订停用")
    feed_mine = db.add_news_feed(mine, "主源", "https://mine.example/rss", "https://mine.example/rss")
    feed_other = db.add_news_feed(other, "主源", "https://other.example/rss", "https://other.example/rss")
    feed_paused = db.add_news_feed(paused, "主源", "https://paused.example/rss", "https://paused.example/rss")
    older = db.upsert_news_article(_news_article_row(mine, feed_mine, "mine-old", "2026-09-01T00:00:01+00:00"))
    current = db.upsert_news_article(_news_article_row(mine, feed_mine, "mine-now", "2026-09-01T00:00:02+00:00"))
    skipped_other = db.upsert_news_article(_news_article_row(other, feed_other, "other", "2026-09-01T00:00:03+00:00"))
    skipped_paused = db.upsert_news_article(_news_article_row(paused, feed_paused, "paused", "2026-09-01T00:00:04+00:00"))
    newer = db.upsert_news_article(_news_article_row(mine, feed_mine, "mine-new", "2026-09-01T00:00:05+00:00"))
    # hmf 全局混排口径：相邻导航不按用户订阅圈过滤（其他源也参与阅读顺序），
    # 但跳过停用源——prev 方向上一条是 other 源的 00:00:03，停用源 00:00:04 被跳过
    db.update_news_source(paused, enabled=False)
    article = db.get_news_article(current)
    assert db.get_next_news_article(article, uid) == older
    assert db.get_prev_news_article(article, uid) == skipped_other
    assert skipped_paused not in (older, skipped_other)
    db.close()


def test_news_keyword_notify_helpers(tmp_path):
    from app.news_notify import article_keyword_hit, format_digest

    db = DB(str(tmp_path / "kwnotify.db"))
    uid = db.add_user("reader", "hash")
    db._execute(
        "UPDATE users SET notify_enabled = 1, keywords_match_news = 1, "
        "keywords_match_news_since = ? WHERE id = ?",
        ("2026-09-01T00:00:00+00:00", uid),
    )
    assert [u["id"] for u in db.list_news_keyword_users()] == [uid]
    source_id = db.add_news_source("关键词源")
    feed_id = db.add_news_feed(source_id, "主源", "https://feed.example/rss", "https://feed.example/rss")
    art = db.upsert_news_article(_news_article_row(source_id, feed_id, "g1", "2026-09-01T01:00:00+00:00"))
    recent = db.list_recent_news_articles("2026-09-01T00:00:00+00:00")
    assert [r["id"] for r in recent] == [art]
    assert db.filter_unnotified_news_articles(uid, recent) == recent
    assert article_keyword_hit(["t-g1", "不存在词"], recent[0]) == ["t-g1"]
    text = format_digest(recent, extra=1)
    assert "命中关键词" in text and "还有 1 条" in text
    db.mark_news_keyword_notified(uid, recent)
    assert db.filter_unnotified_news_articles(uid, recent) == []
    db.close()


def test_news_topic_classify_and_filter(tmp_path):
    from app.news import classify_news_topics

    db = DB(str(tmp_path / "topics.db"))
    uid = db.add_user("reader", "hash")
    source_id = db.add_news_source("主题源")
    feed_id = db.add_news_feed(source_id, "主源", "https://feed.example/rss", "https://feed.example/rss")
    macro = db.upsert_news_article({
        **_news_article_row(source_id, feed_id, "m1", "2026-09-01T00:00:01+00:00"),
        "title": "央行宣布降准，LPR 下调",
        "topics": classify_news_topics("央行宣布降准，LPR 下调"),
    })
    tech = db.upsert_news_article({
        **_news_article_row(source_id, feed_id, "t1", "2026-09-01T00:00:02+00:00"),
        "title": "OpenAI 发布新大模型",
        "topics": classify_news_topics("OpenAI 发布新大模型"),
    })
    plain = db.upsert_news_article({
        **_news_article_row(source_id, feed_id, "p1", "2026-09-01T00:00:03+00:00"),
    })
    assert db.get_news_article(macro)["topics"] == ["宏观"]
    assert db.get_news_article(tech)["topics"] == ["科技"]
    assert db.get_news_article(plain)["topics"] == []

    db.set_user_news_sources(uid, [source_id])
    items = db.list_news_articles(uid, source_id=None, q="", limit=10, offset=0, topic="宏观")
    assert [i["id"] for i in items] == [macro]
    assert items[0]["topics"] == ["宏观"]
    assert len(db.list_news_articles(uid, source_id=None, q="", limit=10, offset=0)) == 3

    # 存量回填：只处理空 topics 的行，已有标签不覆盖；无关键词行保持空
    db._execute("UPDATE news_articles SET topics = '[]' WHERE id = ?", (macro,))
    assert db.backfill_news_topics(classify_news_topics) == 1
    assert db.get_news_article(macro)["topics"] == ["宏观"]
    assert db.get_news_article(tech)["topics"] == ["科技"]
    assert db.get_news_article(plain)["topics"] == []
    db.close()


def test_news_batch_upsert_persists_topics(tmp_path):
    db = DB(str(tmp_path / "batch-topics.db"))
    source_id = db.add_news_source("批量主题源")
    feed_id = db.add_news_feed(source_id, "主源", "https://feed.example/rss", "https://feed.example/rss")
    db.upsert_news_articles_batch([
        _news_article_row(source_id, feed_id, "k1", "2026-09-01T00:00:01+00:00"),
        {**_news_article_row(source_id, feed_id, "k2", "2026-09-01T00:00:02+00:00"), "topics": ["科技"]},
    ])
    rows = {r["external_id"]: r["id"] for r in db._rows("SELECT id, external_id FROM news_articles")}
    assert db.get_news_article(rows["k1"])["topics"] == []
    assert db.get_news_article(rows["k2"])["topics"] == ["科技"]
    db.close()


def test_news_builtin_source_hard_delete_survives_reopen(tmp_path):
    db = DB(str(tmp_path / "builtin.db"))
    builtin = db._rows(
        "SELECT id, slug FROM news_sources WHERE built_in = 1 ORDER BY id LIMIT 1"
    )[0]
    db.delete_news_source(builtin["id"])
    db.reopen()  # 触发 _migrate_news：已删除的内置源不得复活
    assert db.get_news_source(builtin["id"]) is None
    assert not db._rows(
        "SELECT id FROM news_sources WHERE slug = ?", (builtin["slug"],)
    )
    # 其余内置源不受影响
    assert db._rows("SELECT id FROM news_sources WHERE built_in = 1")
    db.close()


def test_news_article_upsert_updates_without_duplicate(tmp_path):
    db = DB(str(tmp_path / "article.db"))
    source_id = db.add_news_source("测试媒体")
    feed_id = db.add_news_feed(source_id, "主源", "https://feed.example/rss", "https://feed.example/rss")
    article = {
        "source_id": source_id, "feed_id": feed_id, "external_id": "guid-1",
        "title": "First", "url": "https://example.com/1", "author": "A",
        "summary": "S", "content_html": "<p>One</p>", "images": [],
        "published_at": "2026-09-01T00:00:00+00:00",
        "fetched_at": "2026-09-01T00:01:00+00:00", "content_hash": "h1",
    }
    first = db.upsert_news_article(article)
    article.update(title="Updated", content_hash="h2")
    second = db.upsert_news_article(article)
    assert first == second
    assert db.get_news_article(first)["title"] == "Updated"


def test_news_seen_anchor_only_moves_forward(tmp_path):
    db = DB(str(tmp_path / "seen.db"))
    uid = db.add_user("reader", "hash")
    assert db.advance_news_seen(uid, "2026-09-01T10:00:00+00:00")
    assert not db.advance_news_seen(uid, "2026-09-01T09:00:00+00:00")
    assert db.get_user(uid)["news_last_seen_at"] == "2026-09-01T10:00:00+00:00"


def test_news_article_reads_migrate_and_are_user_scoped(tmp_path):
    db = DB(str(tmp_path / "article-reads.db"))
    first = db.add_user("first", "hash")
    second = db.add_user("second", "hash")
    source = db.add_news_source("已读测试源")
    feed = db.add_news_feed(source, "主源", "https://feed.example/read", "https://feed.example/read")
    article = db.upsert_news_article(
        _news_article_row(source, feed, "read-1", "2026-09-20T10:00:00+00:00")
    )
    db.set_user_news_sources(first, [source])
    db.set_user_news_sources(second, [source])

    assert db.mark_news_article_read(first, article)
    assert db.unread_news_count(first) == 0
    assert db.unread_news_count(second) == 1
    assert db.list_news_articles(first, source_id=None, q="", limit=10, offset=0)[0]["is_read"] is True
    assert db.list_news_articles(second, source_id=None, q="", limit=10, offset=0)[0]["is_read"] is False
    assert db.list_news_articles(first, source_id=None, q="", limit=10, offset=0, unread=True) == []
    db.close()


def test_news_source_browse_does_not_duplicate_for_multiple_subscribers(tmp_path):
    db = DB(str(tmp_path / "source-browse-dup.db"))
    first = db.add_user("first", "hash")
    second = db.add_user("second", "hash")
    source = db.add_news_source("多订阅读源")
    feed = db.add_news_feed(source, "主源", "https://feed.example/dup", "https://feed.example/dup")
    older = db.upsert_news_article(
        _news_article_row(source, feed, "dup-1", "2026-09-20T10:00:00+00:00")
    )
    newer = db.upsert_news_article(
        _news_article_row(source, feed, "dup-2", "2026-09-20T11:00:00+00:00")
    )
    db.set_user_news_sources(first, [source])
    db.set_user_news_sources(second, [source])

    items = db.list_news_articles(first, source_id=source, q="", limit=10, offset=0)
    assert [item["id"] for item in items] == [newer, older]
    assert db.count_news_articles(first, source_id=source, q="") == 2

    assert db.mark_news_article_read(first, newer)
    unread = db.list_news_articles(
        first, source_id=source, q="", limit=10, offset=0, unread=True
    )
    assert [item["id"] for item in unread] == [older]
    assert db.count_news_articles(first, source_id=source, q="", unread=True) == 1
    db.close()


def test_news_article_reads_follow_merge_and_delete(tmp_path):
    db = DB(str(tmp_path / "article-read-lifecycle.db"))
    source_user = db.add_user("source", "hash")
    target_user = db.add_user("target", "hash")
    source = db.add_news_source("生命周期源")
    feed = db.add_news_feed(source, "主源", "https://feed.example/lifecycle", "https://feed.example/lifecycle")
    article = db.upsert_news_article(
        _news_article_row(source, feed, "lifecycle-1", "2026-09-20T10:00:00+00:00")
    )
    db.mark_news_article_read(source_user, article)

    db.transfer_subscriptions(source_user, target_user)
    assert db._rows(
        "SELECT 1 FROM news_article_reads WHERE user_id = ? AND article_id = ?",
        (target_user, article),
    )

    db.delete_user(source_user)
    assert not db._rows("SELECT 1 FROM news_article_reads WHERE user_id = ?", (source_user,))
    db.delete_news_article(article)
    assert not db._rows("SELECT 1 FROM news_article_reads WHERE article_id = ?", (article,))
    db.close()


def test_restore_news_seen_is_compare_and_swap(tmp_path):
    db = DB(str(tmp_path / "restore-seen.db"))
    uid = db.add_user("reader", "hash")
    t1 = "2026-09-20T10:00:00+00:00"
    t2 = "2026-09-20T11:00:00+00:00"
    assert db.advance_news_seen(uid, t2)
    assert db.restore_news_seen(uid, t2, t1) is True
    assert db.get_user(uid)["news_last_seen_at"] == t1
    assert db.restore_news_seen(uid, t2, t1) is False
    assert db.get_user(uid)["news_last_seen_at"] == t1
    assert db.advance_news_seen(uid, t2)
    assert db.restore_news_seen(uid, t2, None) is True
    raw = db._rows("SELECT news_last_seen_at FROM users WHERE id = ?", (uid,))[0]
    assert raw["news_last_seen_at"] is None
    db.close()


def test_news_feed_url_change_resets_conditional_state(tmp_path):
    db = DB(str(tmp_path / "feed-reset.db"))
    source_id = db.add_news_source("测试媒体")
    feed_id = db.add_news_feed(source_id, "主源", "https://feed.example/rss", "https://feed.example/rss")
    db._execute(
        "UPDATE news_feeds SET etag = ?, last_modified = ?, last_attempt_at = ?, "
        "last_success_at = ?, last_error_code = 'network_error', last_error_detail = 'bad', "
        "consecutive_failures = 3 WHERE id = ?",
        ('"v1"', "Mon, 01 Sep 2026 00:00:00 GMT", "2026-09-01T00:00:00+00:00",
         "2026-09-01T00:00:00+00:00", feed_id),
    )
    db.update_news_feed(
        feed_id, url="https://feed.example/new", normalized_url="https://feed.example/new"
    )
    feed = db.get_news_feed(feed_id)
    assert feed["etag"] == feed["last_modified"] == ""
    assert feed["last_attempt_at"] is None and feed["last_success_at"] is None
    assert feed["last_error_code"] == feed["last_error_detail"] == ""
    assert feed["consecutive_failures"] == 0


def test_disabled_source_hides_articles_from_user(tmp_path):
    db = DB(str(tmp_path / "disabled.db"))
    uid = db.add_user("reader", "hash")
    source_id = db.add_news_source("测试媒体")
    feed_id = db.add_news_feed(source_id, "主源", "https://feed.example/rss", "https://feed.example/rss")
    article_id = db.upsert_news_article({
        "source_id": source_id, "feed_id": feed_id, "external_id": "disabled-1",
        "title": "Cached", "url": "https://example.com/1", "author": "",
        "summary": "", "content_html": "<p>Cached</p>", "images": [],
        "published_at": "2026-09-01T00:00:00+00:00",
        "fetched_at": "2026-09-01T00:01:00+00:00", "content_hash": "cached",
    })
    # hmf 全局混排口径：停用=暂停采集，历史文章保留在流中；未读按水位线+单篇记录计算
    db.update_news_source(source_id, enabled=False)
    rows = db.list_news_articles(uid, source_id=None, q="", limit=30, offset=0)
    assert [row["id"] for row in rows] == [article_id]
    assert db.get_news_article(article_id, user_id=uid) is None  # 详情仍限启用源（与 API 404 一致）
    assert db.unread_news_count(uid) == 1


def test_archived_source_hides_article_from_user_detail(tmp_path):
    db = DB(str(tmp_path / "archived-detail.db"))
    uid = db.add_user("reader", "hash")
    source_id = db.add_news_source("测试媒体")
    feed_id = db.add_news_feed(source_id, "主源", "https://feed.example/rss", "https://feed.example/rss")
    db.set_user_news_sources(uid, [source_id])
    article_id = db.upsert_news_article({
        "source_id": source_id, "feed_id": feed_id, "external_id": "archived-1",
        "title": "Archived", "url": "https://example.com/1", "author": "",
        "summary": "", "content_html": "<p>Archived</p>", "images": [],
        "published_at": "2026-09-01T00:00:00+00:00",
        "fetched_at": "2026-09-01T00:01:00+00:00", "content_hash": "archived",
    })
    db.set_news_source_archived(source_id, True)
    assert db.get_news_article(article_id, user_id=uid) is None




def test_news_cleanup_removes_only_articles_older_than_retention(tmp_path):
    from datetime import UTC, datetime, timedelta

    db = DB(str(tmp_path / "cleanup.db"))
    source_id = db.add_news_source("测试媒体")
    feed_id = db.add_news_feed(source_id, "主源", "https://feed.example/rss", "https://feed.example/rss")
    old = (datetime.now(UTC) - timedelta(days=31)).isoformat()
    new = datetime.now(UTC).isoformat()
    for external_id, published_at in (("old", old), ("new", new)):
        db.upsert_news_article({
            "source_id": source_id, "feed_id": feed_id, "external_id": external_id,
            "title": external_id, "url": "https://example.com/" + external_id, "author": "",
            "summary": "", "content_html": "", "images": [],
            "published_at": published_at, "fetched_at": published_at,
            "content_hash": external_id,
        })
    assert db.delete_news_articles_older_than(30) == 1
    assert [r["external_id"] for r in db._rows("SELECT external_id FROM news_articles")] == ["new"]


def test_news_source_status_is_paused_when_all_feeds_are_disabled(tmp_path):
    db = DB(str(tmp_path / "source-status.db"))
    uid = db.add_user("reader", "hash")
    source_id = db.list_user_news_source_ids(uid)[0]
    feed_ids = [feed["id"] for feed in db.list_news_feeds(source_id)]
    db._execute(
        f"UPDATE news_feeds SET enabled = 0 WHERE id IN ({','.join('?' * len(feed_ids))})",
        feed_ids,
    )
    status = next(item for item in db.news_source_statuses() if item["id"] == source_id)
    assert status["code"] == "paused"


def test_update_user_atomic_replaces_news_sources_and_preserves_empty_selection(tmp_path):
    db = DB(str(tmp_path / "atomic-news.db"))
    uid = db.add_user("reader", "hash")
    source_ids = db.list_user_news_source_ids(uid)
    db.update_user_atomic(uid, {}, news_source_ids=source_ids[:1])
    assert db.list_user_news_source_ids(uid) == source_ids[:1]
    db.update_user_atomic(uid, {}, news_source_ids=[])
    assert db.list_user_news_source_ids(uid) == []
    with pytest.raises(ValueError, match="来源不存在"):
        db.update_user_atomic(uid, {}, news_source_ids=[999999])
    assert db.list_user_news_source_ids(uid) == []


def test_feed_orders_by_published_at_not_insert_id(tmp_path):
    """首见入库的旧帖（大V置顶/解除隐藏后回灌）拿到最大 id，动态页与 KOL 页必须按发布时间沉底。"""
    from app.fetchers.base import Post

    db = DB(str(tmp_path / "feed-order.db"))
    uid = db.add_user("reader", "hash")
    kid = db.add_kol("xueqiu", "调研爱好者", "3576712780")
    db.add_subscription(uid, kid)
    # 先插新帖再插旧帖：模拟旧帖后入库、id 反超新帖
    db.insert_posts_batch(
        [
            Post(platform="xueqiu", kol_id=kid, kol_name="调研爱好者", external_id="aug",
                 title="8月新帖", content="c", url="u", published_at="2026-08-31 14:35"),
            Post(platform="xueqiu", kol_id=kid, kol_name="调研爱好者", external_id="july",
                 title="7月旧帖", content="c", url="u", published_at="2026-07-30 20:39"),
        ]
    )
    feed = db.list_feed_posts([kid], user_id=uid)
    assert [r["external_id"] for r in feed] == ["aug", "july"]
    assert [r["external_id"] for r in db.list_posts(kol_id=kid, order_published=True)] == [
        "aug",
        "july",
    ]
    # 打标回填的 below_id 游标依赖 id 序，保持不变
    assert [r["external_id"] for r in db.list_posts(kol_id=kid)] == ["july", "aug"]
    assert feed[0]["kol_external_id"] == "3576712780"
    assert db.list_posts(kol_id=kid)[0]["kol_external_id"] == "3576712780"


def test_feed_since_id_ignores_backfilled_old_posts(tmp_path):
    """回灌旧帖 id 虽大，新帖检测（since_id）只认近 48h 内发布的帖。"""
    from datetime import datetime, timedelta

    from app.fetchers.base import CN_TZ, Post

    db = DB(str(tmp_path / "since-id.db"))
    uid = db.add_user("reader", "hash")
    kid = db.add_kol("xueqiu", "调研爱好者", "3576712780")
    db.add_subscription(uid, kid)
    now = datetime.now(CN_TZ)

    def at(**kw):
        return (now + timedelta(**kw)).strftime("%Y-%m-%d %H:%M")

    db.insert_posts_batch(
        [
            Post(platform="xueqiu", kol_id=kid, kol_name="K", external_id="fresh1",
                 title="t", content="c", url="u", published_at=at(hours=-1)),
        ]
    )
    # 回灌旧帖后入库、id 反超，再跟一条真新帖
    db.insert_posts_batch(
        [
            Post(platform="xueqiu", kol_id=kid, kol_name="K", external_id="backfill",
                 title="旧帖回灌", content="c", url="u", published_at=at(days=-90)),
            Post(platform="xueqiu", kol_id=kid, kol_name="K", external_id="fresh2",
                 title="t2", content="c", url="u", published_at=at(minutes=-10)),
        ]
    )
    rows = db.list_feed_posts([kid], user_id=uid, since_id=1)
    assert [r["external_id"] for r in rows] == ["fresh2"]


def test_daily_posts_window_is_beijing_published_time(tmp_path):
    """每日精选按北京时间发布时间取帖：昨日深夜帖与回灌旧帖不进今日窗口。"""
    from datetime import datetime, timedelta

    from app.fetchers.base import CN_TZ, Post

    db = DB(str(tmp_path / "daily-window.db"))
    kid = db.add_kol("xueqiu", "K", "3576712780")
    midnight = datetime.now(CN_TZ).replace(hour=0, minute=0, second=0, microsecond=0)

    def at(**kw):
        return (midnight + timedelta(**kw)).strftime("%Y-%m-%d %H:%M")

    # 插入顺序与发布时间刻意错开，同时验证排序不依赖 id
    db.insert_posts_batch(
        [
            Post(platform="xueqiu", kol_id=kid, kol_name="K", external_id="today_10am",
                 title="t", content="c", url="u", published_at=at(hours=10)),
            Post(platform="xueqiu", kol_id=kid, kol_name="K", external_id="today_0030",
                 title="t", content="c", url="u", published_at=at(minutes=30)),
            Post(platform="xueqiu", kol_id=kid, kol_name="K", external_id="yesterday_2358",
                 title="t", content="c", url="u", published_at=at(minutes=-2)),
            Post(platform="xueqiu", kol_id=kid, kol_name="K", external_id="backfill_old",
                 title="t", content="c", url="u", published_at=at(days=-90)),
        ]
    )
    daily = db.list_daily_posts([kid], at(), 15)
    assert [r["external_id"] for r in daily] == ["today_10am", "today_0030"]


def test_report_extraction_tables_and_roundtrip(tmp_path):
    """研报结构化抽取：建表、pending 去重、保存/读取（含标的）。"""
    from app.fetchers.base import Post

    db = DB(str(tmp_path / "report-extract.db"))
    kid = db.add_kol("xueqiu", "K", "1")
    db.insert_posts_batch(
        [
            Post(platform="xueqiu", kol_id=kid, kol_name="K", external_id="p1",
                 title="t", content="c", url="u", published_at="2026-09-01 10:00")
        ]
    )
    # ima 文档行：直接造（研报库不依赖 kol）
    db._conn.execute(
        "INSERT INTO ima_document_index (group_id, media_id, name, has_txt, txt_path, sort_date) "
        "VALUES ('cicc-research', 'm1', '磷化铟产业研究', 1, 'cicc-research/行业/0907/a_1.pdf', '2026-09-07')"
    )
    db._conn.commit()

    pending = db.pending_report_extractions(limit=10)
    assert [(r["group_id"], r["media_id"]) for r in pending] == [("cicc-research", "m1")]

    db.save_report_extraction(
        "cicc-research", "m1", txt_hash="abc123", report_kind="行业",
        rating="维持", target_price="25.00元", thesis="AI 算力驱动需求高增。",
        tickers=[{"code": "002428", "name": "云南锗业", "stance": "推荐"}],
        model="gemini-3.8-flash-high", status="ok",
    )
    # 已有抽取行 → 不再进 pending
    assert db.pending_report_extractions(limit=10) == []

    got = db.report_extractions_for_keys([("cicc-research", "m1")])
    ex = got[("cicc-research", "m1")]
    assert ex["rating"] == "维持" and ex["target_price"] == "25.00元"
    assert ex["tickers"] == [{"code": "002428", "name": "云南锗业", "stance": "推荐"}]

    attached = db.attach_report_extractions(
        [{"group_id": "cicc-research", "media_id": "m1", "name": "磷化铟产业研究"}]
    )
    assert attached[0]["extraction"]["rating"] == "维持"
    assert db.attach_report_extractions([{"group_id": "x", "media_id": "y"}]) == [
        {"group_id": "x", "media_id": "y"}
    ]


def test_report_extraction_pending_and_reset_respect_recent_cutoff(tmp_path):
    db = DB(str(tmp_path / "report-window.db"))
    for media_id, sort_date in (("recent", "2026-09-08"), ("old", "2026-09-05")):
        db._execute(
            "INSERT INTO ima_document_index "
            "(group_id, media_id, name, has_txt, txt_path, sort_date) "
            "VALUES ('research', ?, 'Report', 1, ?, ?)",
            (media_id, f"{media_id}.txt", sort_date),
        )

    pending = db.pending_report_extractions(
        limit=10, group_ids=["research"], min_sort_date="2026-09-06"
    )
    assert [row["media_id"] for row in pending] == ["recent"]

    db.save_report_extraction("research", "recent", status="empty")
    db.save_report_extraction("research", "old", status="empty")
    assert db.reset_report_extractions(
        ("empty",), group_ids=["research"], min_sort_date="2026-09-06"
    ) == 1
    remaining = db.report_extractions_for_keys(
        [("research", "recent"), ("research", "old")]
    )
    assert ("research", "recent") not in remaining
    assert remaining[("research", "old")]["status"] == "empty"


def test_report_extraction_rating_ticker_filters(tmp_path):
    """研报库列表筛选：评级精确匹配、标的代码/名称匹配。"""
    db = DB(str(tmp_path / "report-filter.db"))
    for group_id, media_id, rating, tickers in (
        ("cicc-research", "m1", "上调", [{"code": "002428", "name": "云南锗业"}]),
        ("cicc-research", "m2", "维持", [{"code": "600206", "name": "有研新材"}]),
    ):
        db._conn.execute(
            "INSERT INTO ima_document_index (group_id, media_id, name, sort_date) VALUES (?, ?, 't', '2026-09-07')",
            (group_id, media_id),
        )
        db._conn.commit()
        db.save_report_extraction(group_id, media_id, rating=rating, tickers=tickers, status="ok")
    db._conn.commit()
    page = db.ima_document_page(["cicc-research"], rating="上调")
    assert [i["media_id"] for i in page["items"]] == ["m1"]
    assert db.ima_document_match_count(["cicc-research"], rating="上调") == 1
    assert [i["media_id"] for i in db.ima_document_page(["cicc-research"], ticker="002428")["items"]] == ["m1"]
    assert [i["media_id"] for i in db.ima_document_page(["cicc-research"], ticker="云南锗业")["items"]] == ["m1"]
    assert db.ima_document_page(["cicc-research"], ticker="600206")["items"][0]["media_id"] == "m2"


def test_report_rating_english_to_zh(tmp_path):
    """卖方英文评级入库/展示换成中文投资评级。"""
    from app.llm import clean_report_extraction, report_rating_zh

    assert report_rating_zh("Overweight") == "增持"
    assert report_rating_zh("OUTPERFORM") == "跑赢大市"
    assert report_rating_zh("Equal-weight") == "标配"
    assert report_rating_zh("Market Perform") == "与大市同步"
    assert report_rating_zh("Buy") == "买入"
    assert report_rating_zh("增持") == "增持"
    assert clean_report_extraction({"rating": "Overweight"}, {})["rating"] == "增持"

    db = DB(str(tmp_path / "rating-zh.db"))
    db._conn.execute(
        "INSERT INTO ima_document_index (group_id, media_id, name, sort_date) VALUES ('g', 'm', 't', '2026-09-12')"
    )
    db._conn.commit()
    db.save_report_extraction("g", "m", rating="Overweight", status="ok")
    items = [{"group_id": "g", "media_id": "m"}]
    db.attach_report_extractions(items)
    assert items[0]["extraction"]["rating"] == "增持"


def test_report_extraction_parse_and_ticker_whitelist():
    """抽取解析：剥围栏/容错截取；标的按词表白名单丢幻觉。"""
    from types import SimpleNamespace

    from app.llm import (
        _parse_report_extraction,
        clean_report_extraction,
        extract_report_structure,
    )

    fenced = "```json\n{\"rating\":\"维持\",\"target_price\":\"25.00元\",\"thesis\":\"逻辑。\",\"tickers\":[{\"code\":\"002428.SZ\",\"name\":\"云南锗业\",\"stance\":\"推荐\"},{\"code\":\"999999\",\"name\":\"不存在的股票\",\"stance\":\"推荐\"}]}\n```"
    data = _parse_report_extraction(fenced)
    universe = {"002428": "云南锗业"}
    cleaned = clean_report_extraction(data, universe)
    assert cleaned["rating"] == "维持" and cleaned["status"] == "ok"
    # 002428 归一化通过白名单；999999 不在词表 → 丢弃
    assert cleaned["tickers"] == [{"code": "002428", "name": "云南锗业", "stance": "推荐"}]
    with pytest.raises(ValueError):
        _parse_report_extraction("抱歉，我无法输出")
    # 空字段 → empty 态
    assert clean_report_extraction({}, universe)["status"] == "empty"
    # 文本过短直接 empty，不调 LLM
    cfg = SimpleNamespace(api_key="k", api_base="https://gw.example/v1", model="m")
    assert extract_report_structure("太短", cfg, universe=universe)["status"] == "empty"


def test_report_extraction_keeps_valid_global_tickers():
    """英文研报常见的美股/港股代码不应被 A 股六位数字规则丢弃。"""
    from app.llm import clean_report_extraction

    cleaned = clean_report_extraction(
        {
            "thesis": "AI infrastructure demand remains strong.",
            "tickers": [
                {"code": "NVDA", "name": "NVIDIA", "stance": "beneficiary"},
                {"code": "700.HK", "name": "Tencent", "stance": "positive"},
                {"code": "002428.SZ", "name": "云南锗业", "stance": "推荐"},
                {"code": "SH600000", "name": "浦发银行", "stance": "中性"},
                {"code": "600000.SS", "name": "浦发银行", "stance": "中性"},
                {"code": "600000.HK", "name": "Example HK", "stance": "positive"},
                {"code": "999999", "name": "Unknown", "stance": "positive"},
                {"code": "DROP TABLE", "name": "Invalid", "stance": "positive"},
                {"code": "DROP600000TABLE", "name": "Invalid", "stance": "positive"},
            ],
        },
        {"002428": "云南锗业", "600000": "浦发银行"},
    )

    assert cleaned["tickers"] == [
        {"code": "NVDA", "name": "NVIDIA", "stance": "beneficiary"},
        {"code": "700.HK", "name": "Tencent", "stance": "positive"},
        {"code": "002428", "name": "云南锗业", "stance": "推荐"},
        {"code": "600000", "name": "浦发银行", "stance": "中性"},
        {"code": "600000.HK", "name": "Example HK", "stance": "positive"},
    ]
    suspicious = clean_report_extraction(
        {"tickers": [{"code": "DROP600000TABLE", "name": "Invalid"}]},
        {"600000": "浦发银行"},
    )
    assert suspicious["tickers"] == []


def test_report_extraction_prompt_supports_english_and_global_tickers():
    import json
    from types import SimpleNamespace

    import httpx

    from app.llm import extract_report_structure

    captured = {}

    def handler(request):
        captured["prompt"] = json.loads(request.read())["messages"][0]["content"]
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": '{"rating":"","target_price":"","thesis":"AI demand is strong.","report_kind":"industry","tickers":[]}'
                        }
                    }
                ]
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    config = SimpleNamespace(api_key="key", api_base="https://example.com/v1", model="model")
    extract_report_structure("English semiconductor report. " * 20, config, client=client)

    assert "英文" in captured["prompt"]
    assert "美股" in captured["prompt"]
    assert "港股" in captured["prompt"]


def test_report_extraction_uses_title_when_pdf_text_is_too_short():
    import json
    from types import SimpleNamespace

    import httpx

    from app.llm import extract_report_structure

    captured = {}

    def handler(request):
        captured["prompt"] = json.loads(request.read())["messages"][0]["content"]
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": '{"rating":"","target_price":"","thesis":"","report_kind":"公司","tickers":[]}'
                        }
                    }
                ]
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    config = SimpleNamespace(api_key="key", api_base="https://example.com/v1", model="model")
    title = "Goldman Sachs-Recruit Holdings (6098.T): AI transformation, Buy"
    result = extract_report_structure(
        "AHRHXHo4pVeWaY7NaO8OnPnNtRtNkPpPwPkPnNqN6MpOqRuOoMvMvPrMnP",
        config,
        client=client,
        title=title,
    )

    assert title in captured["prompt"]
    assert result["rating"] == "买入"  # 标题里的 Buy 经中文评级归一
    assert result["status"] == "ok"


def test_report_extraction_round_robin_quota(tmp_path):
    """按库轮转：每库最多 per_group 篇、组内新→旧，存量不被单库垄断。"""
    db = DB(str(tmp_path / "rr.db"))
    groups = {"g1": ["09-01", "09-02", "09-03"], "g2": ["09-05"], "g3": ["08-20", "08-25"]}
    for gid, dates in groups.items():
        for i, sd in enumerate(dates):
            db._conn.execute(
                "INSERT INTO ima_document_index (group_id, media_id, name, has_txt, txt_path, sort_date) "
                "VALUES (?, ?, ?, 1, 'x', ?)",
                (gid, f"m{gid}{i}", "研报", f"2026-{sd}"),
            )
    db._conn.commit()
    rows = db.pending_report_extractions(limit=80, group_ids=list(groups), per_group=2)
    by_group = {}
    for r in rows:
        by_group.setdefault(r["group_id"], []).append(r["sort_date"])
    # 每库 ≤2，组内新→旧
    assert by_group["g1"] == ["2026-09-03", "2026-09-02"]
    assert by_group["g2"] == ["2026-09-05"]
    assert by_group["g3"] == ["2026-08-25", "2026-08-20"]
    # 无 per_group：退化为全局新→旧（g2 的 09-05 唯一最新在前）
    rows = db.pending_report_extractions(limit=80, group_ids=list(groups))
    assert rows[0]["group_id"] == "g2"
    # min_sort_date 窗口仍然生效
    rows = db.pending_report_extractions(limit=80, group_ids=list(groups), min_sort_date="2026-09-01", per_group=2)
    assert all(r["sort_date"] >= "2026-09-01" for r in rows)


def test_ticker_digest_timeline_and_staleness(tmp_path):
    """标的聚合：名称解析成代码、时间线按可读库过滤并新→旧、源签名变了才算 stale。"""
    db = DB(str(tmp_path / "ticker-digest.db"))
    rows = (
        ("g1", "r1", "2026-09-10", [{"code": "NVDA", "name": "英伟达"}], "Buy"),
        ("g2", "r2", "2026-09-12", [{"code": "NVDA", "name": "英伟达"}], "中性"),
        ("g2", "r3", "2026-09-12", [{"code": "00700", "name": "腾讯控股"}], "增持"),
    )
    for group_id, media_id, sort_date, tickers, rating in rows:
        db._conn.execute(
            "INSERT INTO ima_document_index (group_id, media_id, name, sort_date, day) "
            "VALUES (?, ?, ?, ?, ?)",
            (group_id, media_id, f"{media_id} 标题", sort_date, sort_date),
        )
        db._conn.commit()
        db.save_report_extraction(
            group_id,
            media_id,
            rating=rating,
            target_price="185",
            thesis=f"{media_id} 要点",
            tickers=tickers,
            status="ok",
        )

    assert db.ima_ticker_code("英伟达") == "NVDA"
    assert db.ima_ticker_code("600519") == "600519"
    assert db.ima_ticker_code("NVDA") == "NVDA"
    timeline = db.ima_ticker_reports("英伟达", ["g1", "g2"])
    assert [row["media_id"] for row in timeline] == ["r2", "r1"]
    assert timeline[0]["name"] == "r2 标题"
    assert timeline[0]["thesis"] == "r2 要点"
    # 可读库过滤：g1 不可读时只剩 r1
    assert [row["media_id"] for row in db.ima_ticker_reports("NVDA", ["g1"])] == ["r1"]
    assert db.ima_ticker_reports("", ["g1", "g2"]) == []

    candidates = {row["code"]: row for row in db.ima_digest_candidates(min_reports=1)}
    assert candidates["NVDA"]["source_signature"] == "2:2026-09-12"
    assert candidates["NVDA"]["stale"] is True  # 还没编过
    db.save_ima_digest(
        "NVDA",
        name="英伟达",
        signature="2:2026-09-12",
        source_count=2,
        digest='{"consensus": "共识"}',
        model="test-model",
    )
    candidates = {row["code"]: row for row in db.ima_digest_candidates(min_reports=1)}
    assert candidates["NVDA"]["stale"] is False
    assert candidates["00700"]["stale"] is True

    # 新增一篇研报 → 签名变化 → 重新待编译
    db._conn.execute(
        "INSERT INTO ima_document_index (group_id, media_id, name, sort_date, day) "
        "VALUES ('g1', 'r4', '新报告', '2026-09-15', '2026-09-15')"
    )
    db._conn.commit()
    db.save_report_extraction(
        "g1",
        "r4",
        rating="买入",
        thesis="新要点",
        tickers=[{"code": "NVDA", "name": "英伟达"}],
        status="ok",
    )
    candidates = {row["code"]: row for row in db.ima_digest_candidates(min_reports=1)}
    assert candidates["NVDA"]["stale"] is True
    assert candidates["NVDA"]["source_signature"] == "3:2026-09-15"
    assert db.ima_ticker_digest("NVDA")["model"] == "test-model"


def test_compile_ticker_digest_normalizes_and_stores(tmp_path):
    """聚合编译：prompt 带中文评级与要点、围栏 JSON 可解析、失败落 failed 不空转。"""
    import json
    from types import SimpleNamespace

    import httpx

    from app.ima_digest import compile_and_store, digest_view

    db = DB(str(tmp_path / "digest-compile.db"))
    for media_id, sort_date, rating, thesis in (
        ("r1", "2026-09-10", "Buy", "AI 需求强劲"),
        ("r2", "2026-09-12", "中性", "估值偏高"),
    ):
        db._conn.execute(
            "INSERT INTO ima_document_index (group_id, media_id, name, sort_date, day) "
            "VALUES ('g', ?, ?, ?, ?)",
            (media_id, f"{media_id} 标题", sort_date, sort_date),
        )
        db._conn.commit()
        db.save_report_extraction(
            "g",
            media_id,
            rating=rating,
            thesis=thesis,
            tickers=[{"code": "NVDA", "name": "英伟达"}],
            status="ok",
        )

    captured: dict = {}

    def handler(request):
        captured["prompt"] = json.loads(request.read())["messages"][0]["content"]
        body = (
            "```json\n"
            '{"consensus":"需求强、估值贵并存","evolution":[{"date":"2026-09-12","point":"目标价上调"}],'
            '"divergence":"分歧在毛利率"}\n```'
        )
        return httpx.Response(200, json={"choices": [{"message": {"content": body}}]})

    llm = SimpleNamespace(api_key="k", api_base="https://example.com/v1", model="model-x")
    stored = compile_and_store(
        db,
        "NVDA",
        llm,
        name="英伟达",
        signature="2:2026-09-12",
        source_count=2,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    assert stored["status"] == "ok"
    assert "AI 需求强劲" in captured["prompt"]
    assert "英伟达" in captured["prompt"]
    assert "买入" in captured["prompt"]  # 评级中文化后再进 prompt
    view = digest_view(db.ima_ticker_digest("NVDA"))
    assert view["consensus"] == "需求强、估值贵并存"
    assert view["evolution"][0]["point"] == "目标价上调"
    assert view["divergence"] == "分歧在毛利率"
    assert view["model"] == "model-x" and view["source_count"] == 2

    def bad_handler(request):
        return httpx.Response(200, json={"choices": [{"message": {"content": "没有 JSON"}}]})

    with pytest.raises(ValueError):
        compile_and_store(
            db,
            "NVDA",
            llm,
            name="英伟达",
            signature="2:2026-09-12",
            source_count=2,
            client=httpx.Client(transport=httpx.MockTransport(bad_handler)),
        )
    assert db.ima_ticker_digest("NVDA")["status"].startswith("failed")

def test_feed_per_kol_pages_match_full_scan(tmp_path):
    db = DB(tmp_path / "feed-pages.db")
    uid = db.add_user("reader", "hash")
    ids = [db.add_kol("xueqiu", str(i), str(i), secondary=i == 2) for i in range(4)]
    for kid in ids:
        db.add_subscription(uid, kid)
        for n in range(12):
            db._execute(
                """INSERT INTO posts(kol_id, platform, external_id, title, content, url,
                                     published_at, fetched_at, hidden, blocked)
                   VALUES (?, 'xueqiu', ?, 't', 'c', 'u', ?, 'now', ?, ?)""",
                (kid, f"{kid}-{n}", f"2026-08-01 12:{n // 2:02}", n == 11, n == 10),
            )
    db.set_subscription_favorite(uid, ids[1], True)
    readable = ids[:3]
    for filters in ({}, {"favorite": True}, {"include_secondary": True},
                    {"exclude_platforms": ["twitter", "weibo"]},
                    {"exclude_platforms": ["xueqiu"]}):
        # 大 limit 走完整查询，逐页对照相同发布时间下的 id 顺序。
        expected = db.list_feed_posts(readable, user_id=uid, limit=10000, **filters)
        assert all(row["kol_id"] in readable for row in expected)
        for offset in range(0, len(expected) + 1, 3):
            page = db.list_feed_posts(readable, user_id=uid, limit=3, offset=offset, **filters)
            assert page == expected[offset:offset + 3]
    assert db.list_feed_posts(readable, user_id=uid, kol_id=ids[3]) == []
