"""SQLite 持久化：KOL、帖子（去重）、推送日志。"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

from .logging_setup import redact_secrets
from .zh_simp import to_simplified

_UNSET = object()
# 北京时区（与 fetchers.base / mx_view_analysis 同款定义，避免跨模块导入环）
CN_TZ = timezone(timedelta(hours=8))
BIND_TRY_LIMIT = 8
BIND_TRY_WINDOW = 600
BIND_ISSUE_LIMIT = 3
BIND_ISSUE_WINDOW = 600

# ---- 用户级推送凭据的 at-rest 加密 ----
# 存储格式：enc1:<Fernet 密文>。无前缀即存量明文（读取时原样返回），
# 配置了凭据密钥后由 _migrate 一次性加密收编，幂等。
SECRET_PREFIX = "enc1:"
# users 表中以密文落库的凭证列；feed_token 刻意除外（本身随 RSS URL 公开）
SECRET_COLUMNS = ("telegram_bot_token", "wecom_webhook", "bark_key", "llm_api_key")
# 需要维护明文哈希列做唯一性查找的凭证（Fernet 非确定性，密文不能当查询条件）
SECRET_HASH_COLUMNS = {
    "wecom_webhook": "wecom_webhook_hash",
    "bark_key": "bark_key_hash",
    "telegram_bot_token": "telegram_bot_token_hash",
}

# ---- 有序 schema 迁移 ----
# 新增表结构/索引/数据回填时，往 SCHEMA_MIGRATIONS 追加 (版本号, 名称, 语句或语句元组)。
# 版本号用日期风格（如 2026090601）且严格递增；runner 按 PRAGMA user_version 只执行一次，
# 每个迁移独立提交，失败回滚该迁移并中止启动。历史遗留的「缺列即补」幂等逻辑保留在
# _migrate() 中，两者并存：一次性/破坏性变更进这里，幂等兜底留在 _migrate()。
SCHEMA_MIGRATIONS: list[tuple[int, str, str | tuple[str, ...]]] = [
    (
        2026090601,
        "ima_document_index downloaded_at 索引",
        (
            "CREATE INDEX IF NOT EXISTS idx_ima_doc_downloaded "
            "ON ima_document_index(downloaded_at)"
        ),
    ),
    (
        2026091101,
        "posts published_at 索引（图片补缓存候选窗口查询消除全表排序）",
        "CREATE INDEX IF NOT EXISTS idx_posts_published_at ON posts(published_at)",
    ),
    (
        2026091801,
        "大V预估盈亏行情缓存表 kol_price_cache",
        "CREATE TABLE IF NOT EXISTS kol_price_cache (\n"
        "    code TEXT NOT NULL,\n"
        "    at TEXT NOT NULL DEFAULT '',\n"
        "    price REAL NOT NULL,\n"
        "    actual_at TEXT NOT NULL DEFAULT '',\n"
        "    fetched_at TEXT NOT NULL DEFAULT (datetime('now')),\n"
        "    fetched_ts REAL NOT NULL DEFAULT 0,\n"
        "    PRIMARY KEY (code, at)\n"
        ")",
    ),
    (
        2026092001,
        "大V消息操作标注表 mx_action_marks",
        (
            "CREATE TABLE IF NOT EXISTS mx_action_marks (\n"
            "    id INTEGER PRIMARY KEY AUTOINCREMENT,\n"
            "    post_id INTEGER NOT NULL,\n"
            "    user_id INTEGER NOT NULL,\n"
            "    target_name TEXT NOT NULL,\n"
            "    action TEXT NOT NULL,\n"
            "    created_at TEXT NOT NULL DEFAULT (datetime('now')),\n"
            "    updated_at TEXT NOT NULL DEFAULT (datetime('now')),\n"
            "    UNIQUE(post_id, user_id, target_name)\n"
            ")",
            "CREATE INDEX IF NOT EXISTS idx_mx_action_marks_post ON mx_action_marks(post_id)",
        ),
    ),
    (
        2026092002,
        "操作标注一帖多标：唯一键放宽为 (post_id, user_id, target_name)",
        (
            # 一条消息可同时是「甲股清仓 + 乙股清仓」：唯一键收窄到「同一人对
            # 同一帖同一标的只有一个当前判断」，跨标的并存。旧库 (post_id,
            # user_id) 唯一约束以隐式自动索引存在（不可 DROP），整表重建换键：
            # 旧表连同其索引随 RENAME/DROP 走，新表按新约束建
            "ALTER TABLE mx_action_marks RENAME TO mx_action_marks_old",
            "CREATE TABLE mx_action_marks (\n"
            "    id INTEGER PRIMARY KEY AUTOINCREMENT,\n"
            "    post_id INTEGER NOT NULL,\n"
            "    user_id INTEGER NOT NULL,\n"
            "    target_name TEXT NOT NULL,\n"
            "    action TEXT NOT NULL,\n"
            "    created_at TEXT NOT NULL DEFAULT (datetime('now')),\n"
            "    updated_at TEXT NOT NULL DEFAULT (datetime('now')),\n"
            "    UNIQUE(post_id, user_id, target_name)\n"
            ")",
            "INSERT INTO mx_action_marks (id, post_id, user_id, target_name, action, created_at, updated_at) "
            "SELECT id, post_id, user_id, target_name, action, created_at, updated_at FROM mx_action_marks_old",
            "DROP TABLE mx_action_marks_old",
            "CREATE INDEX IF NOT EXISTS idx_mx_action_marks_post ON mx_action_marks(post_id)",
        ),
    ),
    (
        2026111401,
        "MX 云网关三表：设备配对/设备密钥 + 上行幂等窗 + 生命周期事件",
        (
            # 采集器（本地扩展）上行接云（spec #14 / ADR-0001）：
            # - mx_pairing_codes：8 位一次性配对码（只存哈希，用后即焚）
            # - mx_devices：配对成功下发的设备密钥（哈希存储），可吊销
            # - mx_ingest_seq：(account, seq) 24h 幂等窗，扩展断线重连补传防重
            # - mx_ingest_events：lifecycle 生命周期事件（启动/attach/断连/重登）
            #   可查询，服务排障与断采缺口核对（user story 18/19）
            (
                "CREATE TABLE IF NOT EXISTS mx_pairing_codes (\n"
                "    id INTEGER PRIMARY KEY AUTOINCREMENT,\n"
                "    code_hash TEXT NOT NULL UNIQUE,\n"
                "    created_at TEXT NOT NULL DEFAULT (datetime('now')),\n"
                "    expires_at REAL NOT NULL,\n"
                "    used_at TEXT\n"
                ")"
            ),
            (
                "CREATE TABLE IF NOT EXISTS mx_devices (\n"
                "    id INTEGER PRIMARY KEY AUTOINCREMENT,\n"
                "    name TEXT NOT NULL DEFAULT '',\n"
                "    key_hash TEXT NOT NULL UNIQUE,\n"
                "    revoked INTEGER NOT NULL DEFAULT 0,\n"
                "    created_at TEXT NOT NULL DEFAULT (datetime('now')),\n"
                "    last_seen_at TEXT\n"
                ")"
            ),
            (
                "CREATE TABLE IF NOT EXISTS mx_ingest_seq (\n"
                "    account TEXT NOT NULL,\n"
                "    seq INTEGER NOT NULL,\n"
                "    seen_at REAL NOT NULL,\n"
                "    PRIMARY KEY (account, seq)\n"
                ")"
            ),
            (
                "CREATE TABLE IF NOT EXISTS mx_ingest_events (\n"
                "    id INTEGER PRIMARY KEY AUTOINCREMENT,\n"
                "    device_id INTEGER NOT NULL DEFAULT 0,\n"
                "    account TEXT NOT NULL DEFAULT '',\n"
                "    event TEXT NOT NULL,\n"
                "    detail TEXT NOT NULL DEFAULT '',\n"
                "    created_at TEXT NOT NULL DEFAULT (datetime('now'))\n"
                ")"
            ),
            (
                "CREATE INDEX IF NOT EXISTS idx_mx_ingest_events_created "
                "ON mx_ingest_events(created_at)"
            ),
        ),
    ),
    (
        2026111601,
        "MX 房间分组：组 + 组成员（多房间合并观看/推送/研判，spec 2026-11-16）",
        (
            # 房间分组是读取端叠加层：房间数据（kols/posts/mx_opinions）不动，
            # 组成员用 kol_id 而非 external_id——rid 会随平台重映射漂移（2026-11-15
            # 重映射事故），kol_id 是本地稳定主键，天然抗重映射。
            # - mx_room_groups：组（名称唯一；enabled=0 组在各读取端整体隐身）
            # - mx_room_group_members：组成员（组×大V，同一大V可属多组；不做
            #   UNIQUE 约束进 kols——删大V不级联，读取端 JOIN enabled=1 自然滤掉）
            (
                "CREATE TABLE IF NOT EXISTS mx_room_groups (\n"
                "    id INTEGER PRIMARY KEY AUTOINCREMENT,\n"
                "    name TEXT NOT NULL UNIQUE,\n"
                "    enabled INTEGER NOT NULL DEFAULT 1,\n"
                "    push_mode TEXT NOT NULL DEFAULT 'merged',\n"
                "    created_at TEXT NOT NULL DEFAULT (datetime('now'))\n"
                ")"
            ),
            (
                "CREATE TABLE IF NOT EXISTS mx_room_group_members (\n"
                "    group_id INTEGER NOT NULL,\n"
                "    kol_id INTEGER NOT NULL,\n"
                "    PRIMARY KEY (group_id, kol_id)\n"
                ")"
            ),
            (
                "CREATE INDEX IF NOT EXISTS idx_mx_room_group_members_kol "
                "ON mx_room_group_members(kol_id)"
            ),
        ),
    ),
]

_SLOW_QUERY_SECONDS = 0.2


def _log_slow_query(sql: str, started: float) -> None:
    """超过阈值的查询打 warning（只记 SQL 不记参数，参数可能含 Cookie/token）。"""
    elapsed = time.monotonic() - started
    if elapsed < _SLOW_QUERY_SECONDS:
        return
    trimmed = " ".join(str(sql).split())[:200]
    logging.getLogger(__name__).warning("slow query %.0fms: %s", elapsed * 1000, trimmed)


def _secret_hash(plain: str) -> str:
    """明文凭据的唯一性指纹（sha256）；空值返回空串不参与查找。"""
    plain = (plain or "").strip()
    return hashlib.sha256(plain.encode()).hexdigest() if plain else ""


@contextmanager
def _init_lock(path: str):
    """跨进程互斥锁：串行化对同一库文件的首次建库/迁移（init 临界区）。

    多进程同启（CI xdist worker 各自 import app.main 的模块级 create_app、
    健康检查脚本与主进程并发）会对同一个全新空库并发跑建表 executescript
    与迁移，SQLite 的表级写锁互踩报 database is locked / no such table。
    库文件旁的 .lock 文件做锁载体：flock（POSIX）/ msvcrt.locking（Windows）
    阻塞等待，进程退出内核自动释放，不残留死锁。已初始化的库重复打开同样
    走这里——迁移极快，串行开销可忽略。":memory:" 无文件路径，跳过。
    """
    if path == ":memory:":
        yield
        return
    lock_path = Path(path).with_name(Path(path).name + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path.touch(exist_ok=True)
    fd = os.open(str(lock_path), os.O_RDWR)
    try:
        if os.name == "nt":
            import msvcrt

            while True:
                try:
                    msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
                    break
                except OSError:
                    # LK_LOCK 只等 ~10 秒且不保证重试次数；失败即循环重试
                    time.sleep(0.05)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


# ---- 大V 关键词屏蔽 ----
def parse_block_keywords(raw: str | None) -> list[str]:
    """解析 kols.block_keywords（JSON 数组文本），去空去重保序。"""
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    seen, out = set(), []
    for kw in data:
        if not isinstance(kw, str):
            continue
        kw = kw.strip()
        if kw and kw.lower() not in seen:
            seen.add(kw.lower())
            out.append(kw)
    return out


def block_hit_keyword(keywords: list[str], *texts: str) -> str:
    """返回命中的第一个关键词（大小写不敏感），未命中返回空串。"""
    if not keywords:
        return ""
    haystack = "\n".join(t for t in texts if t).lower()
    if not haystack:
        return ""
    for kw in keywords:
        if kw.lower() in haystack:
            return kw
    return ""


def _bind_code_digest(code: str) -> str:
    """绑定码只存大写规范化后的哈希，库里不留明文。"""
    return _secret_hash((code or "").strip().upper())


def decrypt_stored_secret(value: str | None, credential_key: str) -> str:
    """解出 enc1: 前缀的列值；无前缀视为存量明文原样返回。

    解不开（密钥缺失/换环境）返回空串并只告警一次——表现为该渠道需要
    重新绑定，而不是把密文当配置发出去。
    """
    value = (value or "").strip()
    if not value.startswith(SECRET_PREFIX):
        return value
    from .feishu_personal import decrypt_secret

    try:
        return decrypt_secret(credential_key, value[len(SECRET_PREFIX):])
    except Exception:
        global _decrypt_warned
        if not _decrypt_warned:
            _decrypt_warned = True
            logging.getLogger(__name__).warning(
                "推送凭据解密失败（FEISHU_CREDENTIAL_KEY 未配置或已更换？），"
                "受影响渠道需重新绑定"
            )
        return ""


_decrypt_warned = False


def user_plain_secret(user: dict, field: str, db=None) -> str:
    """从 user 行取凭证明文；enc1: 前缀值借 db.credential_key 解密。"""
    value = (user.get(field) or "").strip()
    if value.startswith(SECRET_PREFIX):
        return decrypt_stored_secret(value, getattr(db, "credential_key", "") if db else "")
    return value


def _merge_sub_types(a: str, b: str) -> str:
    """两个订阅类型合并（并集语义）：post + reply = both。"""
    types = {a or "post", b or "post"}
    if "both" in types or {"post", "reply"} <= types:
        return "both"
    return next(iter(types))


def _to_int(value) -> int:
    """COUNT/SUM 等聚合结果转 int，None/非数字兜底为 0。"""
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


# 布尔字段的显式真值集合：字符串 "false"/"0"/"" 不应被 Python 的 truthy 误判为真
_TRUE_VALUES = {"1", "true", "yes", "on"}


def _to_bool(value) -> int:
    """把任意输入归一化为 0/1：字符串按显式真值集合判断，其余按布尔语义。"""
    if isinstance(value, str):
        return 1 if value.strip().lower() in _TRUE_VALUES else 0
    return 1 if value else 0


def _user_has_channel_sql(alias: str = "") -> str:
    """用户已绑定任一推送渠道（含飞书个人机器人 active + chat_id）。"""
    p = f"{alias}." if alias else ""
    uid = f"{alias}.id" if alias else "id"
    return (
        f"({p}telegram_chat_id != '' OR {p}feishu_open_id != '' OR {p}feishu_chat_id != '' "
        f"OR {p}wecom_webhook != '' OR {p}bark_key != '' "
        f"OR EXISTS (SELECT 1 FROM feishu_personal_bots b "
        f"WHERE b.user_id = {uid} AND b.status = 'active' AND b.chat_id != '') "
        f"OR EXISTS (SELECT 1 FROM webpush_subscriptions w WHERE w.user_id = {uid}))"
    )


INACTIVE_AFTER_KEY = "inactive_after_days"
INACTIVE_PURGE_KEY = "inactive_purge_after_days"
INACTIVE_LAST_PURGE_KEY = "inactive_users_last_purge_at"
INACTIVE_CUSTOMIZED_KEY = "inactive_policy_customized"
INACTIVE_AFTER_DEFAULT = 90
INACTIVE_PURGE_DEFAULT = 30


def _parse_inactive_days(value, default: int) -> int:
    try:
        n = int(value)
    except (TypeError, ValueError):
        return default
    if n < 0 or n > 3650:
        return default
    return n


def days_until_purge(created_at: str | None, n: int, m: int) -> int | None:
    """距离 created_at + N + M 的剩余整天数；非活跃且 M>0 时由调用方使用。"""
    if n <= 0 or m <= 0 or not created_at:
        return None
    created = datetime.strptime(
        str(created_at)[:19].replace("T", " "), "%Y-%m-%d %H:%M:%S"
    ).replace(tzinfo=UTC)
    sec = (created + timedelta(days=n + m) - datetime.now(UTC)).total_seconds()
    return max(0, int(sec // 86400))


# V平台 KOL 的 Webhook 配置列：只通过专用管理端点读写，
# 通用查询（get_kol/list_kols 等）一律剥离，避免 token/密钥随接口外泄
_WEBHOOK_COLUMNS = ("webhook_enabled", "webhook_token", "webhook_secret")


def _strip_webhook_fields(row: dict) -> dict:
    for col in _WEBHOOK_COLUMNS:
        row.pop(col, None)
    return row


def _normalize_post_images(rows: list[dict], db=None) -> list[dict]:
    """posts 行的 images 是 JSON 文本，API 场景统一解析为数组。"""
    from . import imgbed

    for row in rows:
        raw = row.get("images")
        if isinstance(raw, list):
            images = raw
        elif isinstance(raw, str) and raw:
            try:
                parsed = json.loads(raw)
                images = parsed if isinstance(parsed, list) else []
            except (TypeError, ValueError):
                images = []
        else:
            images = []
        row["images"] = imgbed.rewrite_urls(db, images) if db is not None else images
    return rows


def post_tag_like_pattern(tag: str) -> str:
    """posts.tags（JSON 数组文本）的元素边界 LIKE 模式（%"标签"%）。

    避免「宏观」误中「宏观经济」；标签含引号/反斜杠时 json.dumps 保证转义一致。
    """
    escaped = json.dumps(str(tag), ensure_ascii=False)[1:-1]
    escaped = escaped.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f'%"{escaped}"%'


def _normalize_post_tags(rows: list[dict]) -> list[dict]:
    """posts 行的 tags 是 JSON 数组文本（LLM 打标结果），统一解析为列表。"""
    for row in rows:
        raw = row.get("tags")
        if isinstance(raw, list):
            continue
        if isinstance(raw, str) and raw:
            try:
                parsed = json.loads(raw)
                row["tags"] = parsed if isinstance(parsed, list) else []
            except (TypeError, ValueError):
                row["tags"] = []
        else:
            row["tags"] = []
    return rows


def _sanitize_post_detail(rows: list[dict]) -> list[dict]:
    """列表接口丢掉星球 detail.raw（完整 API 载荷），只留 files/comments。"""
    for row in rows:
        raw = row.get("detail")
        if not raw:
            continue
        try:
            detail = json.loads(raw) if isinstance(raw, str) else raw
        except (TypeError, ValueError):
            continue
        if isinstance(detail, dict) and "raw" in detail:
            detail = {k: v for k, v in detail.items() if k != "raw"}
            row["detail"] = detail
        elif isinstance(detail, dict):
            row["detail"] = detail
    return rows


def _detail_json(detail) -> str:
    if not detail:
        return ""
    if isinstance(detail, dict) and "raw" in detail:
        detail = {k: v for k, v in detail.items() if k != "raw"}
    return json.dumps(detail, ensure_ascii=False)


# 贴文规则打标的默认词表（标签 + 关键词，管理员可在后台改，存 settings 表 tag_vocabulary）。
# 关键词做子串匹配：任一命中即给该标签；英文关键词打标时统一小写比较，故此处可混用大小写。
DEFAULT_TAG_RULES = [
    {"tag": "宏观", "keywords": ["央行", "降息", "加息", "GDP", "通胀", "CPI", "PPI", "利率", "美联储", "货币政策", "汇率", "国债", "衰退", "滞胀"]},
    {"tag": "大盘", "keywords": ["A股", "沪指", "上证", "深成指", "创业板指", "大盘", "指数", "两市", "涨停", "跌停", "成交量"]},
    {"tag": "板块", "keywords": ["板块", "概念股", "半导体", "新能源", "光伏", "锂电", "白酒", "券商", "地产", "汽车", "光模块", "军工"]},
    {"tag": "个股", "keywords": ["个股", "股价", "买入", "卖出", "目标价", "重仓", "持仓", "业绩", "市盈率", "PE"]},
    {"tag": "科技", "keywords": ["AI", "人工智能", "芯片", "大模型", "OpenAI", "英伟达", "NVIDIA", "算力", "机器人", "半导体设备", "GPU", "DeepSeek"]},
    {"tag": "政策", "keywords": ["政策", "监管", "证监会", "国务院", "发改委", "央行行长", "降准", "专项债", "限购", "补贴", "关税", "两会"]},
    {"tag": "财报", "keywords": ["财报", "季报", "年报", "营收", "净利润", "EPS", "毛利率", "分红", "回购", "指引"]},
    {"tag": "公告", "keywords": ["公告", "停牌", "复牌", "减持", "增持", "重组", "要约收购", "重大合同", "诉讼", "立案"]},
    {"tag": "资讯", "keywords": ["消息", "传闻", "报道", "据悉", "知情人士", "来源", "表示", "称", "透露"]},
    {"tag": "美股", "keywords": ["美股", "纳斯达克", "纳指", "标普", "道指", "标普500", "美债", "非农"]},
    {"tag": "港股", "keywords": ["港股", "恒指", "恒生", "南向", "北向资金", "港交所"]},
    {"tag": "黄金", "keywords": ["黄金", "金价", "伦敦金", "黄金ETF", "黄金期货"]},
    {"tag": "大宗", "keywords": ["原油", "布伦特", "铜价", "铁矿", "期货", "有色"]},
    {"tag": "医药", "keywords": ["医药", "创新药", "CXO", "集采", "医保", "生物医药"]},
    {"tag": "加密", "keywords": ["比特币", "以太坊", "BTC", "ETH", "加密货币", "稳定币"]},
    {"tag": "理念", "keywords": ["价值投资", "护城河", "能力圈", "安全边际", "巴菲特", "芒格", "长期持有"]},
    {"tag": "调仓", "keywords": ["调仓", "换仓", "组合调仓", "再平衡"]},
]
TAG_VOCABULARY_KEY = "tag_vocabulary"

# MX 实时消息 LLM 打标（app/mx_llm_tagging.py）：自动配置与批参数存 settings 表。
MX_LLM_TAG_AUTO_CONFIG_KEY = "mx_llm_tag_auto_config"
MX_LLM_TAG_BATCH_SIZE_KEY = "mx_llm_tag_batch_size"
# LLM 发现的新黑话候选（kind=general 才入库），人工审核通过后并入 stock_aliases
STOCK_ALIAS_CANDIDATES_KEY = "stock_alias_candidates"
STOCK_ALIAS_CANDIDATES_MAX = 200

# 操作类型词表（LLM 打标的第三类标签，管理端可改）
ACTION_TAG_VOCABULARY_KEY = "action_tag_vocabulary"
DEFAULT_ACTION_TAGS = ["建仓", "加仓", "低吸", "减仓", "高抛", "清仓", "做T", "观察"]
# 帖子标签总数上限（话题+股票+操作），与规则打标的话题≤3+股票≤6 体系对齐
POST_TAGS_MAX = 15
# 其中股票标签最多 6 个（LLM 打标与规则打标同口径）
POST_STOCK_TAGS_MAX = 6

# 常用股票名表：纯文字提及（无 $标记$）时按名称子串匹配打股票标签。
# 管理员可在后台增删；$股票名(代码)$ 标记会自动识别、无需在此登记。
DEFAULT_STOCK_NAMES = [
    "贵州茅台", "宁德时代", "比亚迪", "中芯国际", "英伟达", "台积电", "三星",
    "SK海力士", "长鑫", "中船特气", "神火", "云铝", "中际旭创", "药明康德",
    "恒瑞医药", "招商银行", "中国平安", "茅台", "腾讯", "阿里", "小米",
    "华为", "赛力斯", "理想", "蔚来", "小鹏", "隆基", "通威", "阳光电源",
    "京东方", "立讯精密", "海康威视", "紫光国微", "兆易创新", "寒武纪",
    "五粮液",
]
STOCK_NAMES_KEY = "stock_names"
# 管理员从常用股票名里删掉的名字；每日维护 / $标记$ 解析不再写回。
STOCK_NAMES_EXCLUDED_KEY = "stock_names_excluded"

# 常见黑话种子：启动时合并进别名表，不经过 LLM。正式名必须已在股票名表中。
DEFAULT_STOCK_ALIASES = [
    {"alias": "宁王", "stock": "宁德时代"},
    {"alias": "药茅", "stock": "恒瑞医药"},
]

# 黑话别名表：种子词表 + $戏称(代码)$ 解析（settings 键 stock_aliases）。
# [{"alias": "宁王", "stock": "宁德时代"}, ...]；打标时命中别名输出正式名。
STOCK_ALIASES_KEY = "stock_aliases"
# 最近一次标签维护结果（管理端展示用）
TAG_MAINTAIN_LAST_KEY = "tag_maintain_last"

IMA_DOCUMENT_INDEX_COLUMNS = (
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
)

# 允许空索引以降级到 manifest/state；写入时只接受这些状态。
IMA_DOCUMENT_INDEX_STATUSES = {"ready", "rebuilding", "fallback", "failed"}

IMA_DOCUMENT_INDEX_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS ima_document_index (
    group_id TEXT NOT NULL,
    media_id TEXT NOT NULL,
    day TEXT NOT NULL DEFAULT 'unknown',
    valid_day INTEGER NOT NULL DEFAULT 0,
    sort_date TEXT NOT NULL DEFAULT '',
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
"""
IMA_DOCUMENT_TAGS_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS ima_document_tags (
    group_id TEXT NOT NULL,
    media_id TEXT NOT NULL,
    tag TEXT NOT NULL,
    PRIMARY KEY (group_id, media_id, tag)
);
"""
REPORT_EXTRACTIONS_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS report_extractions (
    group_id TEXT NOT NULL,
    media_id TEXT NOT NULL,
    txt_hash TEXT NOT NULL DEFAULT '',
    report_kind TEXT NOT NULL DEFAULT '',
    rating TEXT NOT NULL DEFAULT '',
    target_price TEXT NOT NULL DEFAULT '',
    thesis TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'ok',
    extracted_at TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (group_id, media_id)
);
"""
REPORT_EXTRACTION_TICKERS_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS report_extraction_tickers (
    group_id TEXT NOT NULL,
    media_id TEXT NOT NULL,
    code TEXT NOT NULL,
    name TEXT NOT NULL DEFAULT '',
    stance TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (group_id, media_id, code)
);
"""
IMA_TICKER_DIGEST_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS ima_ticker_digests (
    kind TEXT NOT NULL DEFAULT 'ticker',
    code TEXT NOT NULL,
    name TEXT NOT NULL DEFAULT '',
    signature TEXT NOT NULL DEFAULT '',
    source_count INTEGER NOT NULL DEFAULT 0,
    digest TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending',
    updated_at TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (kind, code)
);
"""
IMA_DOCUMENT_INDEX_META_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS ima_document_index_meta (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    version INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'fallback',
    fingerprint TEXT NOT NULL DEFAULT '',
    rebuilt_at TEXT NOT NULL DEFAULT '',
    duration_ms INTEGER NOT NULL DEFAULT 0,
    document_count INTEGER NOT NULL DEFAULT 0,
    error TEXT NOT NULL DEFAULT ''
);
"""

# PRAGMA table_info: name, declared type, notnull, dflt_value, pk ordinal.
_IMA_DOC_COLUMN_SPEC = (
    ("group_id", "TEXT", 1, None, 1),
    ("media_id", "TEXT", 1, None, 2),
    ("day", "TEXT", 1, "'unknown'", 0),
    ("valid_day", "INTEGER", 1, "0", 0),
    ("sort_date", "TEXT", 1, "''", 0),
    ("name", "TEXT", 1, "''", 0),
    ("group_name", "TEXT", 1, "''", 0),
    ("name_folded", "TEXT", 1, "''", 0),
    ("metadata_folded", "TEXT", 1, "''", 0),
    ("abstract", "TEXT", 1, "''", 0),
    ("abstract_folded", "TEXT", 1, "''", 0),
    ("abstract_zh", "TEXT", 1, "''", 0),
    ("abstract_src_hash", "TEXT", 1, "''", 0),
    ("cover_url", "TEXT", 1, "''", 0),
    ("tags_json", "TEXT", 1, "'[]'", 0),
    ("size", "INTEGER", 1, "0", 0),
    ("chars", "INTEGER", 1, "0", 0),
    ("has_pdf", "INTEGER", 1, "0", 0),
    ("has_txt", "INTEGER", 1, "0", 0),
    ("pdf_path", "TEXT", 1, "''", 0),
    ("txt_path", "TEXT", 1, "''", 0),
    ("downloaded_at", "TEXT", 1, "''", 0),
)
_IMA_TAG_COLUMN_SPEC = (
    ("group_id", "TEXT", 1, None, 1),
    ("media_id", "TEXT", 1, None, 2),
    ("tag", "TEXT", 1, None, 3),
)
_IMA_META_COLUMN_SPEC = (
    ("id", "INTEGER", 0, None, 1),
    ("version", "INTEGER", 1, "1", 0),
    ("status", "TEXT", 1, "'fallback'", 0),
    ("fingerprint", "TEXT", 1, "''", 0),
    ("rebuilt_at", "TEXT", 1, "''", 0),
    ("duration_ms", "INTEGER", 1, "0", 0),
    ("document_count", "INTEGER", 1, "0", 0),
    ("error", "TEXT", 1, "''", 0),
)
_IMA_DOC_INT_COLUMNS = frozenset({"size", "chars", "has_pdf", "has_txt"})
_IMA_INDEX_SPECS = (
    (
        "idx_ima_doc_latest",
        "ima_document_index(sort_date DESC, name DESC, group_id ASC, media_id ASC)",
        (("sort_date", 1), ("name", 1), ("group_id", 0), ("media_id", 0)),
    ),
    (
        "idx_ima_doc_group_latest",
        "ima_document_index(group_id, sort_date DESC, name DESC, media_id ASC)",
        (("group_id", 0), ("sort_date", 1), ("name", 1), ("media_id", 0)),
    ),
    (
        "idx_ima_doc_tag_group",
        "ima_document_tags(tag, group_id)",
        (("tag", 0), ("group_id", 0)),
    ),
    (
        "idx_ima_doc_group_tag",
        "ima_document_tags(group_id, tag)",
        (("group_id", 0), ("tag", 0)),
    ),
)


def _ima_pragma_matches(rows, expected) -> bool:
    if len(rows) != len(expected):
        return False
    for row, (name, column_type, notnull, default, pk) in zip(rows, expected):
        if (
            row["name"] != name
            or str(row["type"] or "").upper() != column_type
            or int(row["notnull"]) != notnull
            or row["dflt_value"] != default
            or int(row["pk"]) != pk
        ):
            return False
    return True


def _ima_meta_has_id_check(sql: str) -> bool:
    compact = "".join((sql or "").upper().split())
    token = "CHECK(ID="
    start = 0
    while True:
        pos = compact.find(token, start)
        if pos < 0:
            return False
        rest = compact[pos + len(token):]
        if rest.startswith("1)"):
            return True
        start = pos + 1


def _ima_create_table_sql(if_not_exists_sql: str) -> str:
    return if_not_exists_sql.replace("CREATE TABLE IF NOT EXISTS ", "CREATE TABLE ", 1)


def _ima_doc_select_expr(column: str, old_columns: set[str]) -> str:
    if column == "group_id":
        return (
            "COALESCE(NULLIF(CAST(group_id AS TEXT), ''), 'legacy')"
            if "group_id" in old_columns
            else "'legacy'"
        )
    if column == "media_id":
        return (
            "COALESCE(NULLIF(CAST(media_id AS TEXT), ''), "
            "'legacy:' || CAST(rowid AS TEXT))"
            if "media_id" in old_columns
            else "'legacy:' || CAST(rowid AS TEXT)"
        )
    if column == "day":
        return (
            "COALESCE(NULLIF(TRIM(day), ''), 'unknown')"
            if "day" in old_columns
            else "'unknown'"
        )
    if column == "valid_day":
        if "valid_day" in old_columns:
            return (
                "CASE WHEN CAST(valid_day AS INTEGER) != 0 THEN 1 ELSE 0 END"
            )
        if "day" in old_columns:
            return (
                "CASE WHEN TRIM(day) GLOB '[0-9][0-9][0-9][0-9]' "
                "THEN 1 ELSE 0 END"
            )
        return "0"
    if column == "tags_json":
        return (
            "COALESCE(CAST(tags_json AS TEXT), '[]')"
            if "tags_json" in old_columns
            else "'[]'"
        )
    if column in old_columns:
        if column in _IMA_DOC_INT_COLUMNS:
            return f"COALESCE(CAST({column} AS INTEGER), 0)"
        return f"COALESCE(CAST({column} AS TEXT), '')"
    return "0" if column in _IMA_DOC_INT_COLUMNS else "''"


def _ima_tag_select_expr(column: str, old_columns: set[str]) -> str:
    if column == "group_id":
        return (
            "COALESCE(NULLIF(CAST(group_id AS TEXT), ''), 'legacy')"
            if "group_id" in old_columns
            else "'legacy'"
        )
    if column == "media_id":
        return (
            "COALESCE(NULLIF(CAST(media_id AS TEXT), ''), "
            "'legacy:' || CAST(rowid AS TEXT))"
            if "media_id" in old_columns
            else "'legacy:' || CAST(rowid AS TEXT)"
        )
    return "COALESCE(CAST(tag AS TEXT), '')" if "tag" in old_columns else "''"


def _ima_meta_select_expr(column: str, old_columns: set[str]) -> str:
    if column == "id":
        return "1"
    if column == "version":
        return (
            "CASE WHEN COALESCE(CAST(version AS INTEGER), 0) = 0 "
            "THEN 1 ELSE CAST(version AS INTEGER) END"
            if "version" in old_columns
            else "1"
        )
    if column in {"duration_ms", "document_count"}:
        return (
            f"COALESCE(CAST({column} AS INTEGER), 0)"
            if column in old_columns
            else "0"
        )
    if column == "status":
        return (
            "COALESCE(NULLIF(CAST(status AS TEXT), ''), 'fallback')"
            if "status" in old_columns
            else "'fallback'"
        )
    if column in old_columns:
        return f"COALESCE(CAST({column} AS TEXT), '')"
    return "''"


def _like_pattern(value: str) -> str:
    folded = str(value or "").strip().casefold()
    escaped = folded.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _ima_query_usable(value: str) -> bool:
    """单字母 ASCII 几乎匹配全库，LIKE 摘要会把整站锁死；中文单字仍可搜。"""
    text = str(value or "").strip()
    if not text:
        return False
    if any(ord(char) > 127 for char in text):
        return True
    return len(text) >= 2


def _ima_authorized_groups(readable_group_ids, group: str = "") -> list[str]:
    allowed = [str(item) for item in readable_group_ids if str(item)]
    requested = str(group or "").strip()
    if requested:
        return [item for item in allowed if item == requested]
    return allowed


def _ima_public_document(row: dict) -> dict:
    try:
        tags = json.loads(str(row.get("tags_json") or "[]"))
    except (TypeError, ValueError):
        tags = []
    if not isinstance(tags, list):
        tags = []
    return {
        "group_id": row["group_id"],
        "media_id": row["media_id"],
        "day": row["day"],
        "sort_date": str(row.get("sort_date") or ""),
        "name": row["name"],
        "group_name": row.get("group_name") or "",
        "abstract": row.get("abstract") or "",
        "abstract_zh": row.get("abstract_zh") or "",
        "abstract_src_hash": row.get("abstract_src_hash") or "",
        "cover_url": row.get("cover_url") or "",
        "tags": [str(tag) for tag in tags if str(tag)],
        "size": _to_int(row.get("size")),
        "chars": _to_int(row.get("chars")),
        "has_pdf": bool(row.get("has_pdf")),
        "has_txt": bool(row.get("has_txt")),
        "pdf_path": str(row.get("pdf_path") or ""),
        "txt_path": str(row.get("txt_path") or ""),
        "downloaded_at": str(row.get("downloaded_at") or ""),
    }


def _ima_empty_page(day: str, offset: int) -> dict:
    return {
        "items": [],
        "days": [],
        "tags": [],
        "tag_counts": {},
        "document_count": 0,
        "day": day,
        "has_more": False,
        "offset": offset,
        "group_counts": {},
    }


SCHEMA = """
CREATE TABLE IF NOT EXISTS categories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS kols (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    platform TEXT NOT NULL,
    name TEXT NOT NULL,
    external_id TEXT NOT NULL,
    avatar_url TEXT NOT NULL DEFAULT '',
    avatar_source TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1,
    is_private INTEGER NOT NULL DEFAULT 0,
    original_only INTEGER NOT NULL DEFAULT 0,
    news_selected INTEGER NOT NULL DEFAULT 0,
    research_selected INTEGER NOT NULL DEFAULT 0,
    category_id INTEGER,
    priority INTEGER NOT NULL DEFAULT 0,
    extra_data TEXT NOT NULL DEFAULT '',
    block_keywords TEXT NOT NULL DEFAULT '',
    webhook_enabled INTEGER NOT NULL DEFAULT 0,
    webhook_token TEXT NOT NULL DEFAULT '',
    webhook_secret TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS kol_acl (
    kol_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    PRIMARY KEY (kol_id, user_id)
);
CREATE TABLE IF NOT EXISTS kol_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    platform TEXT NOT NULL,
    name TEXT NOT NULL DEFAULT '',
    external_id TEXT NOT NULL,
    user_id INTEGER NOT NULL,
    category_id INTEGER,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    handled_at TEXT
);
CREATE TABLE IF NOT EXISTS posts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    platform TEXT NOT NULL,
    kol_id INTEGER NOT NULL,
    external_id TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL DEFAULT '',
    title_src TEXT NOT NULL DEFAULT '',
    content_src TEXT NOT NULL DEFAULT '',
    post_type TEXT NOT NULL DEFAULT '',
    images TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL DEFAULT '',
    published_at TEXT NOT NULL DEFAULT '',
    fetched_at TEXT NOT NULL DEFAULT (datetime('now')),
    blocked INTEGER NOT NULL DEFAULT 0,
    block_hit TEXT NOT NULL DEFAULT '',
    hidden INTEGER NOT NULL DEFAULT 0,
    UNIQUE (platform, external_id)
);
CREATE TABLE IF NOT EXISTS push_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    post_id INTEGER NOT NULL,
    channel TEXT NOT NULL,
    status TEXT NOT NULL,
    error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    user_id INTEGER
);
CREATE TABLE IF NOT EXISTS error_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    level TEXT NOT NULL,
    logger TEXT NOT NULL DEFAULT '',
    message TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS daily_report_deliveries (
    user_id INTEGER NOT NULL,
    report_date TEXT NOT NULL,
    channel TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (user_id, report_date, channel)
);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE,
    password_hash TEXT NOT NULL,
    is_admin INTEGER NOT NULL DEFAULT 0,
    wechat_openid TEXT NOT NULL DEFAULT '',
    telegram_chat_id TEXT NOT NULL DEFAULT '',
    telegram_bot_token TEXT NOT NULL DEFAULT '',
    telegram_bot_token_hash TEXT NOT NULL DEFAULT '',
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
    news_last_seen_at TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS subscriptions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    kol_id INTEGER NOT NULL,
    type TEXT NOT NULL DEFAULT 'post',
    favorite INTEGER NOT NULL DEFAULT 0,
    hide_images INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (user_id, kol_id)
);
CREATE TABLE IF NOT EXISTS news_sources (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    slug TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL COLLATE NOCASE UNIQUE,
    enabled INTEGER NOT NULL DEFAULT 1,
    built_in INTEGER NOT NULL DEFAULT 0,
    default_selected INTEGER NOT NULL DEFAULT 0,
    group_name TEXT NOT NULL DEFAULT '',
    archived_at TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS news_feeds (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id INTEGER NOT NULL REFERENCES news_sources(id),
    name TEXT NOT NULL COLLATE NOCASE,
    url TEXT NOT NULL,
    normalized_url TEXT NOT NULL UNIQUE,
    enabled INTEGER NOT NULL DEFAULT 1,
    etag TEXT NOT NULL DEFAULT '',
    last_modified TEXT NOT NULL DEFAULT '',
    last_attempt_at TEXT,
    last_success_at TEXT,
    last_error_code TEXT NOT NULL DEFAULT '',
    last_error_detail TEXT NOT NULL DEFAULT '',
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    archived_at TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (source_id, name)
);
CREATE TABLE IF NOT EXISTS user_news_sources (
    user_id INTEGER NOT NULL REFERENCES users(id),
    source_id INTEGER NOT NULL REFERENCES news_sources(id),
    selected_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (user_id, source_id)
);
CREATE TABLE IF NOT EXISTS news_articles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id INTEGER NOT NULL REFERENCES news_sources(id),
    feed_id INTEGER NOT NULL REFERENCES news_feeds(id),
    external_id TEXT NOT NULL,
    title TEXT NOT NULL,
    url TEXT NOT NULL,
    author TEXT NOT NULL DEFAULT '',
    summary TEXT NOT NULL DEFAULT '',
    content_html TEXT NOT NULL DEFAULT '',
    images TEXT NOT NULL DEFAULT '[]',
    topics TEXT NOT NULL DEFAULT '[]',
    published_at TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    UNIQUE (source_id, external_id)
);
CREATE INDEX IF NOT EXISTS idx_news_articles_time ON news_articles(published_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_news_articles_source_time ON news_articles(source_id, published_at DESC, id DESC);
CREATE TABLE IF NOT EXISTS news_article_reads (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    article_id INTEGER NOT NULL REFERENCES news_articles(id) ON DELETE CASCADE,
    read_at TEXT NOT NULL,
    PRIMARY KEY (user_id, article_id)
);
CREATE INDEX IF NOT EXISTS idx_news_article_reads_article
ON news_article_reads(article_id);
CREATE INDEX IF NOT EXISTS idx_news_feeds_due ON news_feeds(enabled, archived_at, last_attempt_at);

CREATE TABLE IF NOT EXISTS bind_codes (
    code TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS register_codes (
    code TEXT PRIMARY KEY,
    note TEXT NOT NULL DEFAULT '',
    used_by INTEGER,
    used_at TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    batch_id TEXT NOT NULL DEFAULT '',
    expires_at TEXT,
    revoked_at TEXT,
    created_by INTEGER
);
CREATE TABLE IF NOT EXISTS admin_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER,
    action TEXT NOT NULL,
    target TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS source_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    platform TEXT NOT NULL,
    status TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    ok_count INTEGER NOT NULL DEFAULT 0,
    fail_count INTEGER NOT NULL DEFAULT 0
);

-- 雪球组合快照：quote（实时净值/涨跌）、holdings（当前持仓）、nav（净值序列）
-- 抓取端定时写入（TTL 内不重复请求），API 端只读，页面展示不依赖雪球在线
CREATE TABLE IF NOT EXISTS cube_snapshots (
    kol_id INTEGER NOT NULL,
    kind TEXT NOT NULL,
    payload TEXT NOT NULL,
    fetched_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (kol_id, kind)
);

-- 飞书个人机器人（扫码自动创建的应用，纯推送、共享回退）
CREATE TABLE IF NOT EXISTS feishu_personal_bots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER UNIQUE NOT NULL,
    app_id TEXT UNIQUE NOT NULL,
    app_secret_ciphertext TEXT NOT NULL,
    open_id TEXT NOT NULL DEFAULT '',
    chat_id TEXT NOT NULL DEFAULT '',
    tenant_brand TEXT NOT NULL DEFAULT 'feishu',
    status TEXT NOT NULL,
    last_error TEXT NOT NULL DEFAULT '',
    verified_at TEXT,
    last_success_at TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_fpb_status ON feishu_personal_bots(status);
-- 飞书个人机器人扫码注册会话（同一用户同时只有一个未结束会话）
CREATE TABLE IF NOT EXISTS feishu_registration_sessions (
    session_id TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    device_code_ciphertext TEXT NOT NULL,
    registration_base_url TEXT NOT NULL,
    verification_uri TEXT NOT NULL,
    candidate_app_id TEXT NOT NULL DEFAULT '',
    candidate_app_secret_ciphertext TEXT NOT NULL DEFAULT '',
    candidate_tenant_brand TEXT NOT NULL DEFAULT 'feishu',
    expected_open_id TEXT NOT NULL DEFAULT '',
    bind_code_hash TEXT NOT NULL DEFAULT '',
    bind_code_expires_at INTEGER,
    session_expires_at INTEGER NOT NULL,
    poll_interval INTEGER NOT NULL,
    status TEXT NOT NULL,
    last_error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_frs_user ON feishu_registration_sessions(user_id, status);
CREATE INDEX IF NOT EXISTS idx_frs_status ON feishu_registration_sessions(status);

-- 飞书云文档：共享 OAuth 凭据、一次性授权会话和可软删除的文档来源。
CREATE TABLE IF NOT EXISTS feishu_document_oauth (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    access_token_ciphertext TEXT NOT NULL,
    refresh_token_ciphertext TEXT NOT NULL,
    expires_at INTEGER NOT NULL,
    refresh_expires_at INTEGER NOT NULL DEFAULT 0,
    scopes TEXT NOT NULL DEFAULT '',
    open_id TEXT NOT NULL DEFAULT '',
    tenant_key TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS feishu_document_oauth_sessions (
    state_hash TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    code_verifier_ciphertext TEXT NOT NULL DEFAULT '',
    consumed_at INTEGER,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_fdos_expires ON feishu_document_oauth_sessions(expires_at);
CREATE TABLE IF NOT EXISTS feishu_document_sources (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_key_hash TEXT UNIQUE NOT NULL,
    host TEXT NOT NULL,
    source_type TEXT NOT NULL,
    source_token TEXT NOT NULL,
    canonical_url TEXT NOT NULL,
    group_id TEXT UNIQUE NOT NULL,
    media_id TEXT UNIQUE NOT NULL,
    document_id TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    revision_id TEXT NOT NULL DEFAULT '',
    content_hash TEXT NOT NULL DEFAULT '',
    timeline_path TEXT NOT NULL DEFAULT '',
    txt_path TEXT NOT NULL DEFAULT '',
    asset_root TEXT NOT NULL DEFAULT '',
    entry_count INTEGER NOT NULL DEFAULT 0,
    published_record_json TEXT NOT NULL DEFAULT '',
    published_state_json TEXT NOT NULL DEFAULT '',
    display_mode TEXT NOT NULL DEFAULT 'timeline',
    enabled INTEGER NOT NULL DEFAULT 1,
    sync_status TEXT NOT NULL DEFAULT 'pending',
    last_checked_at TEXT NOT NULL DEFAULT '',
    last_success_at TEXT NOT NULL DEFAULT '',
    last_error TEXT NOT NULL DEFAULT '',
    deleted_at TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_fds_active ON feishu_document_sources(enabled, deleted_at);

CREATE TABLE IF NOT EXISTS webpush_subscriptions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    endpoint TEXT NOT NULL UNIQUE,
    p256dh TEXT NOT NULL,
    auth TEXT NOT NULL,
    user_agent TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_webpush_user ON webpush_subscriptions(user_id);

CREATE TABLE IF NOT EXISTS android_devices (
    installation_id TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL,
    token TEXT NOT NULL,
    provider TEXT NOT NULL,
    device_model TEXT NOT NULL DEFAULT '',
    app_version TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_android_devices_user ON android_devices(user_id);

CREATE TABLE IF NOT EXISTS proxy_pools (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL DEFAULT 'static',
    extract_url TEXT NOT NULL DEFAULT '',
    protocol TEXT NOT NULL DEFAULT 'http',
    expire_seconds INTEGER NOT NULL DEFAULT 0,
    refresh_interval_seconds INTEGER NOT NULL DEFAULT 0,
    enabled INTEGER NOT NULL DEFAULT 1,
    last_extract_at INTEGER,
    last_error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS proxies (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pool_id INTEGER NOT NULL,
    protocol TEXT NOT NULL,
    host TEXT NOT NULL,
    port INTEGER NOT NULL,
    username TEXT NOT NULL DEFAULT '',
    password TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT 'manual',
    status TEXT NOT NULL DEFAULT 'unknown',
    fail_count INTEGER NOT NULL DEFAULT 0,
    last_ok_at INTEGER,
    last_fail_at INTEGER,
    last_error TEXT NOT NULL DEFAULT '',
    expires_at INTEGER,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (pool_id, protocol, host, port, username)
);
CREATE INDEX IF NOT EXISTS idx_proxies_pool ON proxies(pool_id);
CREATE INDEX IF NOT EXISTS idx_proxies_expires ON proxies(expires_at);

-- 性能索引：帖子/日志/订阅按数据量增长后的高频查询
CREATE INDEX IF NOT EXISTS idx_posts_kol_id ON posts(kol_id);
CREATE INDEX IF NOT EXISTS idx_posts_fetched_at ON posts(fetched_at);
CREATE INDEX IF NOT EXISTS idx_posts_published_at ON posts(published_at);
CREATE INDEX IF NOT EXISTS idx_posts_kol_id_id ON posts(kol_id, id DESC);
CREATE INDEX IF NOT EXISTS idx_posts_platform_id ON posts(platform, id DESC);
CREATE INDEX IF NOT EXISTS idx_posts_kol_published ON posts(kol_id, published_at);
CREATE INDEX IF NOT EXISTS idx_push_logs_created_at ON push_logs(created_at);
CREATE INDEX IF NOT EXISTS idx_push_logs_post_id ON push_logs(post_id);
CREATE INDEX IF NOT EXISTS idx_kol_acl_user ON kol_acl(user_id);
CREATE TABLE IF NOT EXISTS ima_kb_acl (
    group_id TEXT NOT NULL,
    user_id INTEGER NOT NULL,
    PRIMARY KEY (group_id, user_id)
);
CREATE TABLE IF NOT EXISTS ima_kb_subscriptions (
    user_id INTEGER NOT NULL,
    group_id TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    PRIMARY KEY (user_id, group_id)
);
CREATE INDEX IF NOT EXISTS idx_ima_kb_acl_user ON ima_kb_acl(user_id);
CREATE INDEX IF NOT EXISTS idx_ima_kb_sub_group ON ima_kb_subscriptions(group_id);
CREATE INDEX IF NOT EXISTS idx_subscriptions_kol_id ON subscriptions(kol_id);
CREATE INDEX IF NOT EXISTS idx_source_events_platform ON source_events(platform, created_at);

CREATE TABLE IF NOT EXISTS ai_analysis_tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    description TEXT,
    enabled INTEGER NOT NULL DEFAULT 1,
    target_kol_id INTEGER NOT NULL,
    time_range_start_days_offset INTEGER NOT NULL,
    time_range_start_time TEXT NOT NULL,
    time_range_end_days_offset INTEGER NOT NULL,
    time_range_end_time TEXT NOT NULL,
    selected_kol_ids TEXT NOT NULL,
    prompt_template TEXT NOT NULL,
    schedule_day_of_week TEXT NOT NULL,
    schedule_time TEXT NOT NULL,
    last_run_at TEXT,
    last_run_status TEXT,
    next_run_at TEXT,
    fail_count INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_ai_tasks_enabled ON ai_analysis_tasks(enabled);
CREATE INDEX IF NOT EXISTS idx_ai_tasks_target_kol ON ai_analysis_tasks(target_kol_id);

CREATE TABLE IF NOT EXISTS ai_analysis_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id INTEGER NOT NULL,
    started_at TEXT NOT NULL,
    completed_at TEXT,
    status TEXT NOT NULL,
    message TEXT,
    prompt_tokens INTEGER,
    completion_tokens INTEGER,
    total_tokens INTEGER,
    output_post_id INTEGER,
    prompt_text TEXT,
    post_count INTEGER,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_ai_logs_task ON ai_analysis_logs(task_id);
CREATE INDEX IF NOT EXISTS idx_ai_logs_status ON ai_analysis_logs(status);

-- MX 实时消息 LLM 打标：low 准确度标签的人工审核队列
CREATE TABLE IF NOT EXISTS post_tag_reviews (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    post_id INTEGER NOT NULL,
    tag TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT '',
    confidence TEXT NOT NULL DEFAULT 'low',
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(post_id, tag)
);
CREATE INDEX IF NOT EXISTS idx_post_tag_reviews_status ON post_tag_reviews(status, id);

-- 待审标签大众评审投票：普通用户对 pending 审核记录一人一票（不可改投），
-- 管理员直判不落此表；UNIQUE(review_id, user_id) 防重复投票
CREATE TABLE IF NOT EXISTS tag_review_votes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    review_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    vote TEXT NOT NULL,                      -- approve/reject
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(review_id, user_id)
);
CREATE INDEX IF NOT EXISTS idx_tag_review_votes_review ON tag_review_votes(review_id);

-- 大V消息操作标注：授权用户/管理员对单条 MX 消息标注「某个股的某操作（或非操作）」，
-- 修正观点研判/标签管线漏判误判（如清仓未被识别）。UNIQUE(post_id, user_id,
-- target_name)：一条消息可含多标的操作（如同时清仓两只票）——同一人对同一帖
-- 同一标的只有一个当前判断（改标即 upsert 覆盖），跨标的并存。
-- 生效与否不落库：回放（mx_kol_holdings）每次请求按 mx_action_marks.resolve 现算
CREATE TABLE IF NOT EXISTS mx_action_marks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    post_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    target_name TEXT NOT NULL,               -- 个股正式名（写入前经别名归一）
    action TEXT NOT NULL,                    -- 操作词（词表内）或 'none'=非操作（仅压制）
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(post_id, user_id, target_name)
);
CREATE INDEX IF NOT EXISTS idx_mx_action_marks_post ON mx_action_marks(post_id);

-- MX 大V实时观点：结构化多空观点明细 / 研判批次 / 快照存档
CREATE TABLE IF NOT EXISTS mx_opinions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id INTEGER NOT NULL,
    trading_day TEXT NOT NULL,
    snapshot_at TEXT NOT NULL,
    kol_id INTEGER NOT NULL,
    target_type TEXT NOT NULL,
    target_name TEXT NOT NULL,
    direction TEXT NOT NULL,
    action TEXT NOT NULL DEFAULT '',
    confidence TEXT NOT NULL DEFAULT 'high',
    summary TEXT NOT NULL DEFAULT '',
    evidence_post_ids TEXT NOT NULL DEFAULT '[]',
    occurred_at TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (batch_id, kol_id, target_type, target_name)
);
CREATE INDEX IF NOT EXISTS idx_mx_opinions_day_target ON mx_opinions(trading_day, target_type, target_name);
CREATE INDEX IF NOT EXISTS idx_mx_opinions_day_kol ON mx_opinions(trading_day, kol_id);
-- 单大V回放（预估持仓/盈亏逐票重放）按 kol_id 等值 + trading_day 范围取数：
-- 首列 trading_day 的两个索引覆盖不了（范围条件卡死第二列），汇总重建时对每个大V全扫
CREATE INDEX IF NOT EXISTS idx_mx_opinions_kol_day ON mx_opinions(kol_id, trading_day);

CREATE TABLE IF NOT EXISTS mx_view_batches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    trading_day TEXT NOT NULL,
    snapshot_at TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'live',
    status TEXT NOT NULL DEFAULT 'running',
    message_count INTEGER NOT NULL DEFAULT 0,
    error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (trading_day, snapshot_at, kind)
);

CREATE TABLE IF NOT EXISTS mx_view_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    trading_day TEXT NOT NULL,
    snapshot_at TEXT NOT NULL,
    seq INTEGER NOT NULL,
    kind TEXT NOT NULL DEFAULT 'live',
    payload TEXT NOT NULL,
    batch_id INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (trading_day, snapshot_at)
);
CREATE INDEX IF NOT EXISTS idx_mx_view_snapshots_day ON mx_view_snapshots(trading_day, snapshot_at);

-- 持股研判：用户的标的清单（个股/题材）。只是用户侧筛选指针，
-- 删除只影响该用户页面内容，posts/mx_opinions 等共享数据不动
CREATE TABLE IF NOT EXISTS user_holdings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES users(id),
    target_type TEXT NOT NULL,
    target_name TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (user_id, target_type, target_name)
);
CREATE INDEX IF NOT EXISTS idx_user_holdings_user ON user_holdings(user_id);

-- 大V预估盈亏的行情缓存（kol_price_feed）。(code, at) 为键：
-- 历史 at 存事件时刻价（上游契约保证不可变，永久缓存），
-- at='' 存最新价（TTL 300s，由读侧判过期重查）。
CREATE TABLE IF NOT EXISTS kol_price_cache (
    code TEXT NOT NULL,
    at TEXT NOT NULL DEFAULT '',
    price REAL NOT NULL,
    actual_at TEXT NOT NULL DEFAULT '',
    fetched_at TEXT NOT NULL DEFAULT (datetime('now')),
    fetched_ts REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (code, at)
);

-- 大V预估盈亏的小时级预计算缓存（scheduler 开盘时段每小时整批重算）。
-- (kol_id, window_days) 为键存整份预估盈亏 JSON；已了结盈亏只依赖事件时刻
-- 历史价（不可变），缓存唯一的新鲜度需求由重算任务满足。
CREATE TABLE IF NOT EXISTS kol_pnl_cache (
    kol_id INTEGER NOT NULL,
    window_days INTEGER NOT NULL,
    payload TEXT NOT NULL,
    computed_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (kol_id, window_days)
);
"""

ALLOWED_PLATFORMS = {"xueqiu", "combination", "weibo", "twitter", "ima", "zsxq", "mx", "system", "truth"}

def _publication_group(name: str) -> str:
    """财新与 FT 中文是两个大类；对不上的源保持原分组。"""
    text = (name or "").strip()
    folded = text.casefold().replace(" ", "")
    if "ft中文" in folded or folded.startswith("ft中文网"):
        return "FT中文"
    if "财新" in text or "caixin" in folded:
        return "财新"
    return ""


_BUILTIN_NEWS = (
    ("bloomberg", "Bloomberg", (("最新财经", "https://quanwenrss.com/bloomberg"),)),
    ("caixin", "财新", (("最新文章", "https://quanwenrss.com/caixin"),)),
    ("ft", "FT 中文网", (("综合新闻", "https://quanwenrss.com/ft"),)),
    ("morganstanley", "摩根士丹利", (
        ("中国", "https://quanwenrss.com/morganstanley/china"),
        ("全球", "https://quanwenrss.com/morganstanley/global"),
    )),
)


class DB:
    def __init__(self, path: str | Path, credential_key: str = ""):
        self.path = str(path)
        # 凭据加密密钥（Fernet 兼容 Base64）：来自 FEISHU_CREDENTIAL_KEY /
        # config.notifiers.feishu.credential_key，与飞书个人机器人共用一把
        self.credential_key = credential_key or ""
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        # RLock：_migrate 等内部路径会在持锁状态下调用 _rows/_execute，
        # 非重入锁会自死锁
        self._lock = threading.RLock()
        self._reader_condition = threading.Condition()
        self._active_readers = 0
        self._replace_pending = False
        # 跨进程文件锁包住建库+迁移：CI xdist 多 worker 并发 import app.main
        # 模块级 create_app() 时，对同一全新空库并发首启会互踩（见 _init_lock）
        with _init_lock(self.path):
            self._open_unlocked()
            self._migrate()
            self._conn.commit()

    def _open_unlocked(self) -> None:
        """建立连接。调用方须已持有 _lock，或处于 __init__ 的单线程窗口。"""
        self._conn = sqlite3.connect(self.path, check_same_thread=False, timeout=0)
        if self.path != ":memory:":
            Path(self.path).chmod(0o600)
        self._conn.row_factory = sqlite3.Row
        # 并发写（多 worker/健康检查脚本）时等待而非直接报错
        self._conn.execute("PRAGMA busy_timeout = 5000")
        # 默认回滚日志：Docker 里 /data 可能是 virtiofs 挂载，WAL 的共享内存映射
        # 不可靠（wal/shm 被删除后写入丢失）。库在本地盘时（如生产 VPS）可用
        # DB_JOURNAL_MODE=wal 切换，读不再被写阻塞——多用户下知识库列表
        # 「读等写锁 400-800ms」的问题即源于此。
        mode = os.environ.get("DB_JOURNAL_MODE", "delete").strip().lower() or "delete"
        if mode not in ("delete", "wal"):
            mode = "delete"
        self._conn.execute(f"PRAGMA journal_mode={mode.upper()}")
        self._conn.executescript(SCHEMA)

    def online_backup(self, target: str | Path) -> None:
        """整库备份。走独立只读连接：大库整库 copy 耗时数秒，持全局锁会把
        所有 API 请求一起卡住（生产实测 3 秒级停顿），只挡写提交并受 5s 忙等约束。
        与 replace_database 互斥靠 _reader_condition 登记。"""
        Path(target).parent.mkdir(parents=True, exist_ok=True)
        if self.path == ":memory:":
            with self._lock:
                dst = sqlite3.connect(str(target))
                try:
                    with dst:
                        self._conn.backup(dst)
                finally:
                    dst.close()
            return
        with self._reader_condition:
            while self._replace_pending:
                self._reader_condition.wait()
            self._active_readers += 1
        try:
            src = sqlite3.connect(
                Path(self.path).resolve().as_uri() + "?mode=ro", uri=True
            )
            try:
                src.execute("PRAGMA busy_timeout = 5000")
                dst = sqlite3.connect(str(target))
                try:
                    with dst:
                        src.backup(dst)
                finally:
                    dst.close()
            finally:
                src.close()
        finally:
            with self._reader_condition:
                self._active_readers -= 1
                if not self._active_readers:
                    self._reader_condition.notify_all()

    def reopen(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except sqlite3.Error:
                pass
            # 重开+迁移同样要走跨进程锁：与其它进程的首启互斥（见 _init_lock）
            with _init_lock(self.path):
                self._open_unlocked()
                # migrate 直接写连接，必须与在线线程共用一把锁：
                # 否则并行写入会把迁移的隐式事务提前 commit 成半迁移
                self._migrate()
                self._conn.commit()

    def replace_database(self, candidate: str | Path) -> None:
        """等待只读连接退出，原子替换库文件后重新打开。调用方负责失败回滚。"""
        path = Path(self.path)
        temp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
        with self._lock:
            with self._reader_condition:
                self._replace_pending = True
                while self._active_readers:
                    self._reader_condition.wait()
            try:
                shutil.copy2(candidate, temp)
                try:
                    self._conn.close()
                except sqlite3.Error:
                    pass
                temp.replace(path)
                Path(str(path) + "-wal").unlink(missing_ok=True)
                Path(str(path) + "-shm").unlink(missing_ok=True)
                # 库文件已被替换，重开+迁移须持跨进程锁（与其它进程首启互斥）
                with _init_lock(self.path):
                    self._open_unlocked()
                    self._migrate()
                    self._conn.commit()
            finally:
                try:
                    temp.unlink(missing_ok=True)
                finally:
                    with self._reader_condition:
                        self._replace_pending = False
                        self._reader_condition.notify_all()

    def _migrate(self):
        post_cols = {row["name"] for row in self._rows("PRAGMA table_info(posts)")}
        if "post_type" not in post_cols:
            self._conn.execute(
                "ALTER TABLE posts ADD COLUMN post_type TEXT NOT NULL DEFAULT ''"
            )
        if "detail" not in post_cols:
            self._conn.execute(
                "ALTER TABLE posts ADD COLUMN detail TEXT NOT NULL DEFAULT ''"
            )
        if "images" not in post_cols:
            self._conn.execute(
                "ALTER TABLE posts ADD COLUMN images TEXT NOT NULL DEFAULT ''"
            )
        if "tags" not in post_cols:
            self._conn.execute(
                "ALTER TABLE posts ADD COLUMN tags TEXT NOT NULL DEFAULT ''"
            )
        if "title_src" not in post_cols:
            self._conn.execute(
                "ALTER TABLE posts ADD COLUMN title_src TEXT NOT NULL DEFAULT ''"
            )
        if "content_src" not in post_cols:
            self._conn.execute(
                "ALTER TABLE posts ADD COLUMN content_src TEXT NOT NULL DEFAULT ''"
            )
        if "llm_tagged" not in post_cols:
            # MX 消息 LLM 打标标记：1=已经过 LLM 打标（含判定无标签的空结果），
            # 0=尚未处理。与 tags 是否为空独立，用于区分「未打标」与「零命中」。
            self._conn.execute(
                "ALTER TABLE posts ADD COLUMN llm_tagged INTEGER NOT NULL DEFAULT 0"
            )
        review_cols = {row["name"] for row in self._rows("PRAGMA table_info(post_tag_reviews)")}
        if "source" not in review_cols:
            # 标签来源：llm=MX LLM 打标，mx_view=智囊团观点回流打标
            self._conn.execute(
                "ALTER TABLE post_tag_reviews ADD COLUMN source TEXT NOT NULL DEFAULT 'llm'"
            )
        if "direction" not in review_cols:
            # 观点方向（智囊团回流登记）：bull/bear，其他来源为空串
            self._conn.execute(
                "ALTER TABLE post_tag_reviews ADD COLUMN direction TEXT NOT NULL DEFAULT ''"
            )
        if "blocked" not in post_cols:
            self._conn.execute(
                "ALTER TABLE posts ADD COLUMN blocked INTEGER NOT NULL DEFAULT 0"
            )
        if "block_hit" not in post_cols:
            self._conn.execute(
                "ALTER TABLE posts ADD COLUMN block_hit TEXT NOT NULL DEFAULT ''"
            )
        if "hidden" not in post_cols:
            self._conn.execute(
                "ALTER TABLE posts ADD COLUMN hidden INTEGER NOT NULL DEFAULT 0"
            )
        kol_cols = {row["name"] for row in self._rows("PRAGMA table_info(kols)")}
        if "block_keywords" not in kol_cols:
            self._conn.execute(
                "ALTER TABLE kols ADD COLUMN block_keywords TEXT NOT NULL DEFAULT ''"
            )
        sub_cols = {row["name"] for row in self._rows("PRAGMA table_info(subscriptions)")}
        if "type" not in sub_cols:
            self._conn.execute(
                "ALTER TABLE subscriptions ADD COLUMN type TEXT NOT NULL DEFAULT 'post'"
            )
        if "favorite" not in sub_cols:
            self._conn.execute(
                "ALTER TABLE subscriptions ADD COLUMN favorite INTEGER NOT NULL DEFAULT 0"
            )
        if "secondary" not in sub_cols:
            self._conn.execute(
                "ALTER TABLE subscriptions ADD COLUMN secondary INTEGER NOT NULL DEFAULT 0"
            )
        if "hide_images" not in sub_cols:
            self._conn.execute(
                "ALTER TABLE subscriptions ADD COLUMN hide_images INTEGER NOT NULL DEFAULT 0"
            )
        cols = {row["name"] for row in self._rows("PRAGMA table_info(kols)")}
        if "category_id" not in cols:
            self._conn.execute("ALTER TABLE kols ADD COLUMN category_id INTEGER")
        # 财经资讯「实时资讯」栏目：管理员勾选参与聚合动态流的大V
        if "news_selected" not in cols:
            self._conn.execute("ALTER TABLE kols ADD COLUMN news_selected INTEGER NOT NULL DEFAULT 0")
        # 财经资讯「调研纪要」栏目：与实时资讯同口径，管理员独立勾选
        if "research_selected" not in cols:
            self._conn.execute("ALTER TABLE kols ADD COLUMN research_selected INTEGER NOT NULL DEFAULT 0")
        if "secondary" not in cols:
            self._conn.execute("ALTER TABLE kols ADD COLUMN secondary INTEGER NOT NULL DEFAULT 0")
        if "silent" not in cols:
            self._conn.execute("ALTER TABLE kols ADD COLUMN silent INTEGER NOT NULL DEFAULT 0")
        if "priority" not in cols:
            self._conn.execute("ALTER TABLE kols ADD COLUMN priority INTEGER NOT NULL DEFAULT 0")
        # V平台 KOL 的入站 Webhook：URL 内嵌 token 鉴权 + 可选飞书同款签名密钥
        if "webhook_enabled" not in cols:
            self._conn.execute("ALTER TABLE kols ADD COLUMN webhook_enabled INTEGER NOT NULL DEFAULT 0")
        if "webhook_token" not in cols:
            self._conn.execute("ALTER TABLE kols ADD COLUMN webhook_token TEXT NOT NULL DEFAULT ''")
        if "webhook_secret" not in cols:
            self._conn.execute("ALTER TABLE kols ADD COLUMN webhook_secret TEXT NOT NULL DEFAULT ''")
        # token 唯一性（空串不算）：防碰撞 + 查询走索引
        self._conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_kols_webhook_token "
            "ON kols(webhook_token) WHERE webhook_token != ''"
        )
        # 知识星球默认次要：只跑一次，避免覆盖管理员后来改回的「普通」
        if (self.get_setting("zsxq_default_secondary_v1") or "") != "1":
            self._conn.execute(
                "UPDATE kols SET secondary = 1 WHERE platform = 'zsxq' AND COALESCE(priority, 0) = 0"
            )
            self._conn.execute(
                "INSERT INTO settings (key, value) VALUES ('zsxq_default_secondary_v1', '1') "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value"
            )
        push_cols = {row["name"] for row in self._rows("PRAGMA table_info(push_logs)")}
        if "user_id" not in push_cols:
            self._conn.execute("ALTER TABLE push_logs ADD COLUMN user_id INTEGER")
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_push_logs_user ON push_logs(user_id)")
        ai_log_cols = {row["name"] for row in self._rows("PRAGMA table_info(ai_analysis_logs)")}
        if "prompt_text" not in ai_log_cols:
            self._conn.execute("ALTER TABLE ai_analysis_logs ADD COLUMN prompt_text TEXT")
        if "post_count" not in ai_log_cols:
            self._conn.execute("ALTER TABLE ai_analysis_logs ADD COLUMN post_count INTEGER")
        # AI 任务连续失败计数：首次失败 5 分钟后自动重试一次，重试仍失败停用任务
        ai_task_cols = {row["name"] for row in self._rows("PRAGMA table_info(ai_analysis_tasks)")}
        if "fail_count" not in ai_task_cols:
            self._conn.execute(
                "ALTER TABLE ai_analysis_tasks ADD COLUMN fail_count INTEGER NOT NULL DEFAULT 0"
            )
        # AI 分析报告帖的 published_at 曾存 UTC ISO 串，与其余帖子「北京时间裸字符串」
        # 的约定不一致，时间线按墙钟解析会偏差 8 小时：一次性换算成北京时间
        for row in self._rows(
            "SELECT id, published_at FROM posts "
            "WHERE post_type = 'ai_analysis' AND published_at LIKE '%+00:00'"
        ):
            try:
                dt = datetime.fromisoformat(row["published_at"]).astimezone()
            except ValueError:
                continue
            self._conn.execute(
                "UPDATE posts SET published_at = ? WHERE id = ?",
                (dt.strftime("%Y-%m-%d %H:%M:%S"), row["id"]),
            )
        # MX 帖的 published_at 曾被截断到分钟，同分钟消息在时间线失去次序依据；
        # detail.createtime 存有毫秒时间戳，一次性回填真实秒位。
        # published_at 只有 1 个冒号即分钟精度（带秒的是 2 个），以此保持幂等；
        # 回填值的分钟位与现值不吻合视为 detail 错位，宁缺毋滥跳过
        cn_tz = timezone(timedelta(hours=8))
        for row in self._rows(
            "SELECT id, published_at, detail FROM posts "
            "WHERE platform = 'mx' AND detail != '' "
            "AND length(published_at) - length(replace(published_at, ':', '')) = 1"
        ):
            try:
                detail = json.loads(row["detail"]) if isinstance(row["detail"], str) else row["detail"]
                raw_ct = detail.get("createtime")
                ts = int(raw_ct) if raw_ct is not None and not isinstance(raw_ct, bool) else 0
            except (TypeError, ValueError):
                ts = 0
            if ts > 0:
                ts = ts / 1000 if ts > 1e12 else ts
                try:
                    formatted = datetime.fromtimestamp(ts, tz=cn_tz).strftime("%Y-%m-%d %H:%M:%S")
                except (ValueError, OSError, OverflowError):
                    continue
            elif isinstance(raw_ct, str) and len(raw_ct) >= 19 and raw_ct[16] == ":":
                # createtime 本就是带秒的北京时间串（"YYYY-MM-DD HH:MM:SS"），直接采用
                formatted = raw_ct[:19]
            else:
                continue
            if not row["published_at"].startswith(formatted[:16]):
                continue
            self._conn.execute(
                "UPDATE posts SET published_at = ? WHERE id = ?", (formatted, row["id"])
            )
        # MX 正文换行曾因服务端双重转义混入字面量「反斜杠+n/r」，与真实 CR 混杂，
        # 页面显示成 "\n" 文本或空行：统一还原成真实换行并折叠连续换行（与新抓取
        # 走同一归一化函数）。按内容含反斜杠/CR 筛选保持幂等，干净库不产生写入。
        from .fetchers.mx.fetcher import normalize_mx_text

        for row in self._rows(
            "SELECT id, content FROM posts "
            "WHERE platform = 'mx' "
            "AND (instr(content, char(92)) > 0 OR instr(content, char(13)) > 0)"
        ):
            cleaned = normalize_mx_text(row["content"])
            if cleaned != row["content"]:
                self._conn.execute(
                    "UPDATE posts SET content = ? WHERE id = ?", (cleaned, row["id"])
                )
        # MX 帖正文里只含列表符号的悬空占位行（如「文件：」后的「- 」）：文件本体
        # 是独立 file 消息、已抽成附件单独渲染，占位行只会渲染成空列表项/孤立
        # 短横线。一次性清理历史正文，与新抓取走同一判定；打标记保证只全量扫一遍
        if (self.get_setting("mx_dangling_marker_cleanup_v1") or "") != "1":
            from .fetchers.mx.fetcher import DANGLING_LIST_MARKER_RE

            for row in self._rows("SELECT id, content FROM posts WHERE platform = 'mx'"):
                cleaned = "\n".join(
                    line
                    for line in row["content"].split("\n")
                    if not DANGLING_LIST_MARKER_RE.match(line)
                )
                if cleaned != row["content"]:
                    self._conn.execute(
                        "UPDATE posts SET content = ? WHERE id = ?", (cleaned, row["id"])
                    )
            self._conn.execute(
                "INSERT INTO settings (key, value) VALUES ('mx_dangling_marker_cleanup_v1', '1') "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value"
            )
        # 知识星球帖的 published_at 曾存带毫秒+时区的 ISO 串（2026-09-03T15:48:42.756+0800），
        # 与其余帖子「北京时间裸字符串」的约定不一致：字符串排序会把星球帖顶到同日最前，
        # 展示也带 T/毫秒。统一换算成北京时间裸字符串；按「日期+T」特征筛选保持幂等，
        # 换算后为空格分隔不再命中
        from .fetchers.base import parse_published_at

        for row in self._rows(
            "SELECT id, published_at FROM posts WHERE published_at LIKE '____-__-__T%'"
        ):
            dt = parse_published_at(row["published_at"])
            if dt is None:
                continue
            formatted = dt.strftime("%Y-%m-%d %H:%M:%S")
            if formatted != row["published_at"]:
                self._conn.execute(
                    "UPDATE posts SET published_at = ? WHERE id = ?", (formatted, row["id"])
                )
        user_cols = {row["name"] for row in self._rows("PRAGMA table_info(users)")}
        if "wechat_openid" not in user_cols:
            self._conn.execute("ALTER TABLE users ADD COLUMN wechat_openid TEXT NOT NULL DEFAULT ''")
        if "feishu_chat_id" not in user_cols:
            self._conn.execute("ALTER TABLE users ADD COLUMN feishu_chat_id TEXT NOT NULL DEFAULT ''")
        if "daily_report" not in user_cols:
            self._conn.execute("ALTER TABLE users ADD COLUMN daily_report INTEGER NOT NULL DEFAULT 0")
        if "translate_twitter" not in user_cols:
            self._conn.execute(
                "ALTER TABLE users ADD COLUMN translate_twitter INTEGER NOT NULL DEFAULT 1"
            )
        if "push_channels" not in user_cols:
            self._conn.execute("ALTER TABLE users ADD COLUMN push_channels TEXT NOT NULL DEFAULT ''")
        if "dnd_start" not in user_cols:
            self._conn.execute("ALTER TABLE users ADD COLUMN dnd_start TEXT NOT NULL DEFAULT ''")
        if "dnd_end" not in user_cols:
            self._conn.execute("ALTER TABLE users ADD COLUMN dnd_end TEXT NOT NULL DEFAULT ''")
        if "dnd_allow_favorite" not in user_cols:
            self._conn.execute(
                "ALTER TABLE users ADD COLUMN dnd_allow_favorite INTEGER NOT NULL DEFAULT 0"
            )
        if "wecom_webhook" not in user_cols:
            self._conn.execute("ALTER TABLE users ADD COLUMN wecom_webhook TEXT NOT NULL DEFAULT ''")
        if "telegram_bot_token" not in user_cols:
            self._conn.execute("ALTER TABLE users ADD COLUMN telegram_bot_token TEXT NOT NULL DEFAULT ''")
        if "feed_token" not in user_cols:
            self._conn.execute("ALTER TABLE users ADD COLUMN feed_token TEXT NOT NULL DEFAULT ''")
        if "bark_key" not in user_cols:
            self._conn.execute("ALTER TABLE users ADD COLUMN bark_key TEXT NOT NULL DEFAULT ''")
        if "llm_api_base" not in user_cols:
            self._conn.execute("ALTER TABLE users ADD COLUMN llm_api_base TEXT NOT NULL DEFAULT ''")
        if "llm_api_key" not in user_cols:
            self._conn.execute("ALTER TABLE users ADD COLUMN llm_api_key TEXT NOT NULL DEFAULT ''")
        if "llm_model" not in user_cols:
            self._conn.execute("ALTER TABLE users ADD COLUMN llm_model TEXT NOT NULL DEFAULT ''")
        if "llm_api_format" not in user_cols:
            self._conn.execute(
                "ALTER TABLE users ADD COLUMN llm_api_format TEXT NOT NULL DEFAULT 'chat'"
            )
        if "llm_last_status" not in user_cols:
            self._conn.execute(
                "ALTER TABLE users ADD COLUMN llm_last_status TEXT NOT NULL DEFAULT ''"
            )
        if "token_version" not in user_cols:
            self._conn.execute("ALTER TABLE users ADD COLUMN token_version INTEGER NOT NULL DEFAULT 0")
        if "last_login_at" not in user_cols:
            self._conn.execute("ALTER TABLE users ADD COLUMN last_login_at TEXT")
        if "news_last_seen_at" not in user_cols:
            self._conn.execute("ALTER TABLE users ADD COLUMN news_last_seen_at TEXT")
        self._migrate_news()
        if "wecom_webhook_hash" not in user_cols:
            self._conn.execute("ALTER TABLE users ADD COLUMN wecom_webhook_hash TEXT NOT NULL DEFAULT ''")
        if "bark_key_hash" not in user_cols:
            self._conn.execute("ALTER TABLE users ADD COLUMN bark_key_hash TEXT NOT NULL DEFAULT ''")
        if "telegram_bot_token_hash" not in user_cols:
            self._conn.execute(
                "ALTER TABLE users ADD COLUMN telegram_bot_token_hash TEXT NOT NULL DEFAULT ''"
            )
        if "keywords_match_reports" not in user_cols:
            self._conn.execute(
                "ALTER TABLE users ADD COLUMN keywords_match_reports INTEGER NOT NULL DEFAULT 0"
            )
        if "keywords_match_reports_since" not in user_cols:
            self._conn.execute(
                "ALTER TABLE users ADD COLUMN keywords_match_reports_since TEXT NOT NULL DEFAULT ''"
            )
        if "keywords_match_news" not in user_cols:
            self._conn.execute(
                "ALTER TABLE users ADD COLUMN keywords_match_news INTEGER NOT NULL DEFAULT 0"
            )
        if "keywords_match_news_since" not in user_cols:
            self._conn.execute(
                "ALTER TABLE users ADD COLUMN keywords_match_news_since TEXT NOT NULL DEFAULT ''"
            )
        if "news_font_size" not in user_cols:
            self._conn.execute(
                "ALTER TABLE users ADD COLUMN news_font_size TEXT NOT NULL DEFAULT ''"
            )
        self._conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_users_feed_token "
            "ON users(feed_token) WHERE feed_token != ''"
        )
        self._conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_users_bark_key "
            "ON users(bark_key) WHERE bark_key != ''"
        )
        self._conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_users_telegram_bot_token_hash "
            "ON users(telegram_bot_token_hash) WHERE telegram_bot_token_hash != ''"
        )
        # 凭据加密迁移：配了凭据密钥才把明文收编成 enc1: 密文，并补齐
        # 唯一性哈希列；全部幂等（已是密文且哈希正确的行直接跳过）
        if self.credential_key:
            from .feishu_personal import decrypt_secret, encrypt_secret

            for col in SECRET_COLUMNS:
                hash_col = SECRET_HASH_COLUMNS.get(col)
                rows = self._rows(f"SELECT id, {col} AS v FROM users WHERE {col} != ''")
                for row in rows:
                    stored = row["v"]
                    if stored.startswith(SECRET_PREFIX):
                        try:
                            plain = decrypt_secret(self.credential_key, stored[len(SECRET_PREFIX):])
                        except Exception:  # noqa: S112
                            continue  # 密钥对不上：保持现状，配置正确后下轮再收编
                        target_cipher = stored  # 已是密文，无需重写
                    else:
                        plain = stored
                        target_cipher = SECRET_PREFIX + encrypt_secret(self.credential_key, plain)
                    digest = _secret_hash(plain)
                    need_write = target_cipher != stored
                    if hash_col:
                        current_hash = self._rows(
                            f"SELECT {hash_col} AS h FROM users WHERE id = ?", (row["id"],)
                        )[0]["h"]
                        need_write = need_write or current_hash != digest
                    if not need_write:
                        continue
                    if hash_col:
                        self._conn.execute(
                            f"UPDATE users SET {col} = ?, {hash_col} = ? WHERE id = ?",
                            (target_cipher, digest, row["id"]),
                        )
                    else:
                        self._conn.execute(
                            f"UPDATE users SET {col} = ? WHERE id = ?",
                            (target_cipher, row["id"]),
                        )
        # 无密钥时也能给明文凭据补哈希，保证查重列可用
        for col, hash_col in SECRET_HASH_COLUMNS.items():
            rows = self._rows(
                f"SELECT id, {col} AS v, {hash_col} AS h FROM users WHERE {col} != ''"
            )
            for row in rows:
                stored = row["v"]
                if stored.startswith(SECRET_PREFIX):
                    if not self.credential_key:
                        continue
                    from .feishu_personal import decrypt_secret

                    try:
                        plain = decrypt_secret(
                            self.credential_key, stored[len(SECRET_PREFIX):]
                        )
                    except Exception:  # noqa: S112
                        continue
                else:
                    plain = stored
                digest = _secret_hash(plain)
                if row["h"] != digest:
                    self._conn.execute(
                        f"UPDATE users SET {hash_col} = ? WHERE id = ?",
                        (digest, row["id"]),
                    )
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS webpush_subscriptions ("
            "  id INTEGER PRIMARY KEY AUTOINCREMENT,"
            "  user_id INTEGER NOT NULL,"
            "  endpoint TEXT NOT NULL UNIQUE,"
            "  p256dh TEXT NOT NULL,"
            "  auth TEXT NOT NULL,"
            "  user_agent TEXT NOT NULL DEFAULT '',"
            "  created_at TEXT NOT NULL DEFAULT (datetime('now'))"
            ")"
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_webpush_user ON webpush_subscriptions(user_id)"
        )
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS android_devices ("
            "  installation_id TEXT PRIMARY KEY,"
            "  user_id INTEGER NOT NULL,"
            "  token TEXT NOT NULL,"
            "  provider TEXT NOT NULL,"
            "  device_model TEXT NOT NULL DEFAULT '',"
            "  app_version TEXT NOT NULL DEFAULT '',"
            "  created_at TEXT NOT NULL DEFAULT (datetime('now')),"
            "  updated_at TEXT NOT NULL DEFAULT (datetime('now'))"
            ")"
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_android_devices_user ON android_devices(user_id)"
        )
        feishu_oauth_session_cols = {
            row["name"] for row in self._rows("PRAGMA table_info(feishu_document_oauth_sessions)")
        }
        if "code_verifier_ciphertext" not in feishu_oauth_session_cols:
            self._conn.execute(
                "ALTER TABLE feishu_document_oauth_sessions ADD COLUMN "
                "code_verifier_ciphertext TEXT NOT NULL DEFAULT ''"
            )
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS ima_kb_acl ("
            "  group_id TEXT NOT NULL,"
            "  user_id INTEGER NOT NULL,"
            "  PRIMARY KEY (group_id, user_id)"
            ")"
        )
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS ima_kb_subscriptions ("
            "  user_id INTEGER NOT NULL,"
            "  group_id TEXT NOT NULL,"
            "  created_at INTEGER NOT NULL,"
            "  PRIMARY KEY (user_id, group_id)"
            ")"
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_ima_kb_acl_user ON ima_kb_acl(user_id)"
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_ima_kb_sub_group ON ima_kb_subscriptions(group_id)"
        )
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS user_quota ("
            "  user_id INTEGER NOT NULL,"
            "  bucket TEXT NOT NULL,"
            "  period_start INTEGER NOT NULL,"
            "  count INTEGER NOT NULL,"
            "  PRIMARY KEY (user_id, bucket)"
            ")"
        )
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS bind_quota ("
            "  key TEXT PRIMARY KEY,"
            "  period_start INTEGER NOT NULL,"
            "  count INTEGER NOT NULL"
            ")"
        )
        self._ensure_ima_document_tables()
        self._migrate_ima_document_index()
        feishu_source_cols = {
            row["name"] for row in self._rows("PRAGMA table_info(feishu_document_sources)")
        }
        if "published_record_json" not in feishu_source_cols:
            self._conn.execute(
                "ALTER TABLE feishu_document_sources ADD COLUMN "
                "published_record_json TEXT NOT NULL DEFAULT ''"
            )
        if "published_state_json" not in feishu_source_cols:
            self._conn.execute(
                "ALTER TABLE feishu_document_sources ADD COLUMN "
                "published_state_json TEXT NOT NULL DEFAULT ''"
            )
        if "display_mode" not in feishu_source_cols:
            self._conn.execute(
                "ALTER TABLE feishu_document_sources ADD COLUMN "
                "display_mode TEXT NOT NULL DEFAULT 'timeline'"
            )
        if "display_name" not in feishu_source_cols:
            self._conn.execute(
                "ALTER TABLE feishu_document_sources ADD COLUMN "
                "display_name TEXT NOT NULL DEFAULT ''"
            )
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS user_keywords ("
            "  user_id INTEGER NOT NULL,"
            "  keyword TEXT NOT NULL,"
            "  created_at TEXT NOT NULL DEFAULT (datetime('now')),"
            "  UNIQUE (user_id, keyword)"
            ")"
        )
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS knowledge_keyword_notified ("
            "  user_id INTEGER NOT NULL,"
            "  group_id TEXT NOT NULL,"
            "  media_id TEXT NOT NULL,"
            "  created_at TEXT NOT NULL DEFAULT (datetime('now')),"
            "  PRIMARY KEY (user_id, group_id, media_id)"
            ")"
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_knowledge_kw_notified_user "
            "ON knowledge_keyword_notified(user_id)"
        )
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS news_keyword_notified ("
            "  user_id INTEGER NOT NULL,"
            "  article_id INTEGER NOT NULL,"
            "  created_at TEXT NOT NULL DEFAULT (datetime('now')),"
            "  PRIMARY KEY (user_id, article_id)"
            ")"
        )
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS hosted_images ("
            "  source_url TEXT PRIMARY KEY,"
            "  hosted_url TEXT NOT NULL DEFAULT '',"
            "  content_hash TEXT NOT NULL DEFAULT '',"
            "  status TEXT NOT NULL DEFAULT 'pending',"
            "  attempts INTEGER NOT NULL DEFAULT 0,"
            "  last_error TEXT NOT NULL DEFAULT '',"
            "  last_attempt_at TEXT NOT NULL DEFAULT '',"
            "  created_at TEXT NOT NULL DEFAULT (datetime('now'))"
            ")"
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_hosted_images_status "
            "ON hosted_images(status, last_attempt_at)"
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_hosted_images_hash "
            "ON hosted_images(content_hash) WHERE content_hash != ''"
        )
        kol_cols = {row["name"] for row in self._rows("PRAGMA table_info(kols)")}
        if "is_private" not in kol_cols:
            self._conn.execute("ALTER TABLE kols ADD COLUMN is_private INTEGER NOT NULL DEFAULT 0")
        if "recommend_weight" not in kol_cols:
            # 订阅广场推荐权重：越大越靠前，优先于订阅人数排序（0 = 默认）
            self._conn.execute(
                "ALTER TABLE kols ADD COLUMN recommend_weight INTEGER NOT NULL DEFAULT 0"
            )
        if "avatar_url" not in kol_cols:
            self._conn.execute("ALTER TABLE kols ADD COLUMN avatar_url TEXT NOT NULL DEFAULT ''")
        if "avatar_source" not in kol_cols:
            self._conn.execute("ALTER TABLE kols ADD COLUMN avatar_source TEXT NOT NULL DEFAULT ''")
        if "original_only" not in kol_cols:
            self._conn.execute("ALTER TABLE kols ADD COLUMN original_only INTEGER NOT NULL DEFAULT 0")
        if "baseline_ready" not in kol_cols:
            # 1=已建首次抓取基线（存量默认 1，升级后新帖照常推送）；0=新大V待首轮建基线
            self._conn.execute(
                "ALTER TABLE kols ADD COLUMN baseline_ready INTEGER NOT NULL DEFAULT 1"
            )
        if "last_post_at" not in kol_cols:
            self._conn.execute(
                "ALTER TABLE kols ADD COLUMN last_post_at TEXT NOT NULL DEFAULT ''"
            )
            self._conn.execute(
                "UPDATE kols SET last_post_at = COALESCE(("
                "SELECT MAX(fetched_at) FROM posts WHERE posts.kol_id = kols.id), '')"
            )
        if "extra_data" not in kol_cols:
            self._conn.execute("ALTER TABLE kols ADD COLUMN extra_data TEXT NOT NULL DEFAULT ''")
        if "last_fetch_at" not in kol_cols:
            self._conn.execute(
                "ALTER TABLE kols ADD COLUMN last_fetch_at TEXT NOT NULL DEFAULT ''"
            )
        if "last_fetch_error" not in kol_cols:
            self._conn.execute(
                "ALTER TABLE kols ADD COLUMN last_fetch_error TEXT NOT NULL DEFAULT ''"
            )
        if "fetch_fail_streak" not in kol_cols:
            self._conn.execute(
                "ALTER TABLE kols ADD COLUMN fetch_fail_streak INTEGER NOT NULL DEFAULT 0"
            )
        if "next_fetch_at" not in kol_cols:
            self._conn.execute(
                "ALTER TABLE kols ADD COLUMN next_fetch_at TEXT NOT NULL DEFAULT ''"
            )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_posts_kol_id_id ON posts(kol_id, id DESC)"
        )
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_push_logs_user ON push_logs(user_id)")
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_kol_acl_user ON kol_acl(user_id)")
        req_cols = {row["name"] for row in self._rows("PRAGMA table_info(kol_requests)")}
        if "category_id" not in req_cols:
            self._conn.execute("ALTER TABLE kol_requests ADD COLUMN category_id INTEGER")
        ev_cols = {row["name"] for row in self._rows("PRAGMA table_info(source_events)")}
        if "ok_count" not in ev_cols:
            self._conn.execute(
                "ALTER TABLE source_events ADD COLUMN ok_count INTEGER NOT NULL DEFAULT 0"
            )
        if "fail_count" not in ev_cols:
            self._conn.execute(
                "ALTER TABLE source_events ADD COLUMN fail_count INTEGER NOT NULL DEFAULT 0"
            )
        rc_cols = {row["name"] for row in self._rows("PRAGMA table_info(register_codes)")}
        if "batch_id" not in rc_cols:
            self._conn.execute(
                "ALTER TABLE register_codes ADD COLUMN batch_id TEXT NOT NULL DEFAULT ''"
            )
        if "expires_at" not in rc_cols:
            self._conn.execute("ALTER TABLE register_codes ADD COLUMN expires_at TEXT")
        if "revoked_at" not in rc_cols:
            self._conn.execute("ALTER TABLE register_codes ADD COLUMN revoked_at TEXT")
        if "created_by" not in rc_cols:
            self._conn.execute("ALTER TABLE register_codes ADD COLUMN created_by INTEGER")
        for row in self._rows("SELECT code FROM register_codes WHERE batch_id = ''"):
            self._conn.execute(
                "UPDATE register_codes SET batch_id = ? WHERE code = ?",
                (secrets.token_hex(8), row["code"]),
            )
        # 并发创建的历史重复项先合并/收口，再由数据库唯一索引兜底。
        duplicates = self._rows(
            "SELECT platform, external_id, MIN(id) AS keep_id FROM kols "
            "GROUP BY platform, external_id HAVING COUNT(*) > 1"
        )
        for group in duplicates:
            keep_id = group["keep_id"]
            duplicate_ids = [
                r["id"] for r in self._rows(
                    "SELECT id FROM kols WHERE platform = ? AND external_id = ? AND id != ?",
                    (group["platform"], group["external_id"], keep_id),
                )
            ]
            for duplicate_id in duplicate_ids:
                for subscription in self._rows(
                    "SELECT user_id, type, favorite, secondary, hide_images "
                    "FROM subscriptions WHERE kol_id = ?",
                    (duplicate_id,),
                ):
                    existing_rows = self._rows(
                        "SELECT type, favorite, secondary, hide_images FROM subscriptions "
                        "WHERE user_id = ? AND kol_id = ?",
                        (subscription["user_id"], keep_id),
                    )
                    existing = existing_rows[0] if existing_rows else None
                    if existing:
                        subscribe_type = (
                            existing["type"]
                            if existing["type"] == subscription["type"]
                            else "both"
                        )
                        self._conn.execute(
                            "UPDATE subscriptions SET type = ?, favorite = ?, secondary = ?, "
                            "hide_images = ? "
                            "WHERE user_id = ? AND kol_id = ?",
                            (
                                subscribe_type,
                                max(existing["favorite"], subscription["favorite"]),
                                max(existing["secondary"], subscription["secondary"]),
                                max(existing["hide_images"], subscription["hide_images"]),
                                subscription["user_id"],
                                keep_id,
                            ),
                        )
                    else:
                        self._conn.execute(
                            "INSERT INTO subscriptions "
                            "(user_id, kol_id, type, favorite, secondary, hide_images) "
                            "VALUES (?, ?, ?, ?, ?, ?)",
                            (
                                subscription["user_id"],
                                keep_id,
                                subscription["type"],
                                subscription["favorite"],
                                subscription["secondary"],
                                subscription["hide_images"],
                            ),
                        )
                self._conn.execute("DELETE FROM subscriptions WHERE kol_id = ?", (duplicate_id,))
                self._conn.execute(
                    "INSERT OR IGNORE INTO kol_acl (kol_id, user_id) "
                    "SELECT ?, user_id FROM kol_acl WHERE kol_id = ?",
                    (keep_id, duplicate_id),
                )
                self._conn.execute("DELETE FROM kol_acl WHERE kol_id = ?", (duplicate_id,))
                self._conn.execute("UPDATE posts SET kol_id = ? WHERE kol_id = ?", (keep_id, duplicate_id))
                self._conn.execute(
                    "INSERT OR IGNORE INTO cube_snapshots (kol_id, kind, payload, fetched_at) "
                    "SELECT ?, kind, payload, fetched_at FROM cube_snapshots WHERE kol_id = ?",
                    (keep_id, duplicate_id),
                )
                self._conn.execute("DELETE FROM cube_snapshots WHERE kol_id = ?", (duplicate_id,))
                self._conn.execute("DELETE FROM kols WHERE id = ?", (duplicate_id,))
        self._conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_kols_platform_external "
            "ON kols(platform, external_id)"
        )
        pending_duplicates = self._rows(
            "SELECT platform, external_id, MIN(id) AS keep_id FROM kol_requests "
            "WHERE status = 'pending' GROUP BY platform, external_id HAVING COUNT(*) > 1"
        )
        for group in pending_duplicates:
            self._conn.execute(
                "UPDATE kol_requests SET status = 'rejected', handled_at = datetime('now') "
                "WHERE platform = ? AND external_id = ? AND status = 'pending' AND id != ?",
                (group["platform"], group["external_id"], group["keep_id"]),
            )
        self._conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_kol_requests_pending "
            "ON kol_requests(platform, external_id) WHERE status = 'pending'"
        )

        # 渠道绑定唯一化：先清理重复（保留最早注册的用户），再建唯一索引，
        # 避免两个账号绑定同一个 chat_id/open_id 导致重复推送或 /bind 合并错账号。
        for column in (
            "telegram_chat_id",
            "feishu_open_id",
            "feishu_chat_id",
            "wechat_openid",
            "wecom_webhook",
            "telegram_bot_token",
        ):
            seen = set()
            for row in self._rows(
                f"SELECT id, {column} AS v FROM users WHERE {column} != '' ORDER BY id"
            ):
                if row["v"] in seen:
                    self._conn.execute(
                        f"UPDATE users SET {column} = '' WHERE id = ?", (row["id"],)
                    )
                else:
                    seen.add(row["v"])
            self._conn.execute(
                f"CREATE UNIQUE INDEX IF NOT EXISTS uq_users_{column} "
                f"ON users({column}) WHERE {column} != ''"
            )

        self._apply_schema_migrations()

        # MX 观点：历史合并标的名一次性拆分 + 受影响日快照重算（幂等，mx_target_split_v2）
        from .mx_view_analysis import migrate_split_combined_target_names

        migrate_split_combined_target_names(self)

    def _migrate_news(self) -> None:
        # 列迁移必须先于 v1 早退：老库补列与 seed 无关，不能被一次性 gate 跳过。
        source_cols = {row["name"] for row in self._rows("PRAGMA table_info(news_sources)")}
        if "group_name" not in source_cols:
            self._conn.execute(
                "ALTER TABLE news_sources ADD COLUMN group_name TEXT NOT NULL DEFAULT ''"
            )
        if "internal" not in source_cols:
            # internal=1：内容由外部 webhook 推入（不是本机出网拉取的 Feed）。
            # 对普通用户不可见，且它的占位 feed 不参与轮询。
            self._conn.execute(
                "ALTER TABLE news_sources ADD COLUMN internal INTEGER NOT NULL DEFAULT 0"
            )
        if "kind" not in source_cols:
            # feed：进资讯时间线。magazine：周刊，只在按期书架里读，不进时间线。
            self._conn.execute(
                "ALTER TABLE news_sources ADD COLUMN kind TEXT NOT NULL DEFAULT 'feed'"
            )
        if "platform" not in source_cols:
            # caixin / ft：心裁推送带来的平台角标。空串表示没有。
            self._conn.execute(
                "ALTER TABLE news_sources ADD COLUMN platform TEXT NOT NULL DEFAULT ''"
            )
        # 旧库没有这个字段。只填空的，不覆盖推送后来写上的值。
        self._conn.execute(
            "UPDATE news_sources SET platform = 'caixin' "
            "WHERE platform = '' AND (name LIKE '财新%' OR name LIKE 'Caixin%' OR slug = 'caixin')"
        )
        self._conn.execute(
            "UPDATE news_sources SET platform = 'ft' "
            "WHERE platform = '' AND (name LIKE 'FT%' OR name LIKE '金融时报%')"
        )
        article_cols = {row["name"] for row in self._rows("PRAGMA table_info(news_articles)")}
        if "topics" not in article_cols:
            self._conn.execute(
                "ALTER TABLE news_articles ADD COLUMN topics TEXT NOT NULL DEFAULT '[]'"
            )
        for column, ddl in (
            ("issue_key", "TEXT NOT NULL DEFAULT ''"),
            ("issue_label", "TEXT NOT NULL DEFAULT ''"),
            ("issue_title", "TEXT NOT NULL DEFAULT ''"),
            ("issue_cover", "TEXT NOT NULL DEFAULT ''"),
            ("section", "TEXT NOT NULL DEFAULT ''"),
            ("toc_order", "INTEGER NOT NULL DEFAULT 0"),
        ):
            if column not in article_cols:
                self._conn.execute(f"ALTER TABLE news_articles ADD COLUMN {column} {ddl}")
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_news_articles_issue "
            "ON news_articles(source_id, issue_key, toc_order, id)"
        )
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS news_article_reads ("
            "user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, "
            "article_id INTEGER NOT NULL REFERENCES news_articles(id) ON DELETE CASCADE, "
            "read_at TEXT NOT NULL, "
            "PRIMARY KEY (user_id, article_id))"
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_news_article_reads_article "
            "ON news_article_reads(article_id)"
        )
        # 内置源只在首次 seed（news_default_sources_v1 置位后整体跳过）：
        # 否则 INSERT OR IGNORE 拦不住已删除的行，管理员「彻底删除」内置源
        # 会在每次重启时复活。新增内置源时需换新 key（如 news_default_sources_v2）。
        if self.get_setting("news_default_sources_v1") != "1":
            for slug, name, feeds in _BUILTIN_NEWS:
                self._conn.execute(
                    "INSERT OR IGNORE INTO news_sources "
                    "(slug, name, built_in, default_selected) VALUES (?, ?, 1, ?)",
                    (slug, name, 1 if slug == "caixin" else 0),
                )
                source = self._conn.execute(
                    "SELECT id FROM news_sources WHERE slug = ?", (slug,)
                ).fetchone()
                for feed_name, url in feeds:
                    self._conn.execute(
                        "INSERT OR IGNORE INTO news_feeds "
                        "(source_id, name, url, normalized_url) VALUES (?, ?, ?, ?)",
                        (source["id"], feed_name, url, url),
                    )
            self._conn.execute(
                "INSERT OR IGNORE INTO settings (key, value) VALUES "
                "('news_enabled', '1'), ('news_visible', '1'), ('news_refresh_interval_seconds', '600')"
            )
            default_ids = [
                row["id"] for row in self._rows(
                    "SELECT id FROM news_sources WHERE built_in = 1 "
                    "AND default_selected = 1 AND archived_at IS NULL ORDER BY id"
                )
            ]
            for user in self._rows("SELECT id FROM users"):
                for source_id in default_ids:
                    self._conn.execute(
                        "INSERT OR IGNORE INTO user_news_sources (user_id, source_id) "
                        "VALUES (?, ?)",
                        (user["id"], source_id),
                    )
            self._conn.execute(
                "INSERT INTO settings (key, value) VALUES ('news_default_sources_v1', '1') "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value"
            )
        self._ensure_default_caixin()
        self._classify_publication_groups()

    def _ensure_default_caixin(self) -> None:
        if self.get_setting("news_default_caixin_v1") == "1":
            return
        self._conn.execute(
            "UPDATE news_sources SET default_selected = CASE WHEN slug = 'caixin' THEN 1 ELSE 0 END "
            "WHERE built_in = 1"
        )
        row = self._conn.execute(
            "SELECT id FROM news_sources WHERE slug = 'caixin' AND archived_at IS NULL"
        ).fetchone()
        if row:
            self._conn.execute(
                "INSERT OR IGNORE INTO user_news_sources (user_id, source_id) "
                "SELECT id, ? FROM users",
                (row["id"],),
            )
        self._conn.execute(
            "INSERT INTO settings (key, value) VALUES ('news_default_caixin_v1', '1') "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value"
        )

    def _classify_publication_groups(self) -> None:
        """心裁推过来的源拆成「财新」「FT中文」两大类；周刊标成 magazine。"""
        if self.get_setting("news_publication_groups_v1") == "1":
            return
        for row in self._rows("SELECT id, name, group_name FROM news_sources"):
            group = _publication_group(row["name"])
            kind = "magazine" if "周刊" in (row["name"] or "") else "feed"
            if group and (row["group_name"] or "") in ("", "心裁"):
                self._conn.execute(
                    "UPDATE news_sources SET group_name = ?, updated_at = datetime('now') WHERE id = ?",
                    (group, row["id"]),
                )
            if kind == "magazine":
                self._conn.execute(
                    "UPDATE news_sources SET kind = 'magazine', updated_at = datetime('now') WHERE id = ?",
                    (row["id"],),
                )
        self._conn.execute(
            "INSERT INTO settings (key, value) VALUES ('news_publication_groups_v1', '1') "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value"
        )

    def _ensure_ima_document_tables(self) -> None:
        # CREATE IF NOT EXISTS only. Do not insert meta here: a malformed table
        # without a unique id would gain an extra empty row before validation.
        # Use execute(), not executescript(): the latter issues COMMIT first.
        for sql in (
            IMA_DOCUMENT_INDEX_TABLE_SQL,
            IMA_DOCUMENT_TAGS_TABLE_SQL,
            IMA_DOCUMENT_INDEX_META_TABLE_SQL,
            REPORT_EXTRACTIONS_TABLE_SQL,
            REPORT_EXTRACTION_TICKERS_TABLE_SQL,
            IMA_TICKER_DIGEST_TABLE_SQL,
        ):
            self._conn.execute(sql)
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_report_tickers_code "
            "ON report_extraction_tickers(code)"
        )

    def _ima_index_key_columns(self, name: str) -> list[tuple[str, int]]:
        return [
            (row["name"], int(row["desc"]))
            for row in self._rows(f"PRAGMA index_xinfo({name})")
            if row["key"]
        ]

    def _rebuild_ima_document_table(self, old_columns: set[str]) -> None:
        self._conn.execute(
            "ALTER TABLE ima_document_index RENAME TO ima_document_index_legacy"
        )
        self._conn.execute(_ima_create_table_sql(IMA_DOCUMENT_INDEX_TABLE_SQL))
        columns = ", ".join(IMA_DOCUMENT_INDEX_COLUMNS)
        expressions = ", ".join(
            _ima_doc_select_expr(column, old_columns)
            for column in IMA_DOCUMENT_INDEX_COLUMNS
        )
        self._conn.execute(
            f"INSERT OR IGNORE INTO ima_document_index ({columns}) "
            f"SELECT {expressions} FROM ima_document_index_legacy "
            "ORDER BY rowid"
        )
        self._conn.execute("DROP TABLE ima_document_index_legacy")

    def _rebuild_ima_document_tags(self, old_columns: set[str]) -> None:
        self._conn.execute(
            "ALTER TABLE ima_document_tags RENAME TO ima_document_tags_legacy"
        )
        self._conn.execute(_ima_create_table_sql(IMA_DOCUMENT_TAGS_TABLE_SQL))
        columns = ", ".join(item[0] for item in _IMA_TAG_COLUMN_SPEC)
        expressions = ", ".join(
            _ima_tag_select_expr(column, old_columns)
            for column, *_ in _IMA_TAG_COLUMN_SPEC
        )
        self._conn.execute(
            f"INSERT OR IGNORE INTO ima_document_tags ({columns}) "
            f"SELECT {expressions} FROM ima_document_tags_legacy "
            "ORDER BY rowid"
        )
        self._conn.execute("DROP TABLE ima_document_tags_legacy")

    def _rebuild_ima_document_index_meta(self, old_columns: set[str]) -> None:
        self._conn.execute(
            "ALTER TABLE ima_document_index_meta "
            "RENAME TO ima_document_index_meta_legacy"
        )
        self._conn.execute(_ima_create_table_sql(IMA_DOCUMENT_INDEX_META_TABLE_SQL))
        columns = ", ".join(item[0] for item in _IMA_META_COLUMN_SPEC)
        expressions = ", ".join(
            _ima_meta_select_expr(column, old_columns)
            for column, *_ in _IMA_META_COLUMN_SPEC
        )
        order_expression = (
            "CASE WHEN CAST(id AS TEXT) = '1' THEN 0 ELSE 1 END"
            if "id" in old_columns
            else "rowid"
        )
        self._conn.execute(
            f"INSERT OR IGNORE INTO ima_document_index_meta ({columns}) "
            f"SELECT {expressions} FROM ima_document_index_meta_legacy "
            f"ORDER BY {order_expression}, rowid LIMIT 1"
        )
        self._conn.execute("DROP TABLE ima_document_index_meta_legacy")

    def _sync_ima_document_indexes(self) -> None:
        expected = {name: list(columns) for name, _, columns in _IMA_INDEX_SPECS}
        current = {
            name: self._ima_index_key_columns(name) for name in expected
        }
        if current == expected:
            return
        for name in expected:
            self._conn.execute(f"DROP INDEX IF EXISTS {name}")
        for name, target, _columns in _IMA_INDEX_SPECS:
            self._conn.execute(f"CREATE INDEX IF NOT EXISTS {name} ON {target}")

    def _migrate_ima_document_index(self) -> None:
        """Upgrade malformed read-model tables before creating dependent indexes."""
        # sqlite3 only auto-BEGINs DML. Rebuild uses DDL, so start a transaction
        # explicitly; otherwise a failed CREATE would leave the renamed legacy table.
        if not self._conn.in_transaction:
            self._conn.execute("BEGIN")
        try:
            doc_info = self._rows("PRAGMA table_info(ima_document_index)")
            tags_info = self._rows("PRAGMA table_info(ima_document_tags)")
            meta_info = self._rows("PRAGMA table_info(ima_document_index_meta)")
            meta_sql_rows = self._rows(
                "SELECT sql FROM sqlite_master WHERE type = 'table' "
                "AND name = 'ima_document_index_meta'"
            )
            meta_sql = meta_sql_rows[0]["sql"] if meta_sql_rows else ""

            if not _ima_pragma_matches(doc_info, _IMA_DOC_COLUMN_SPEC):
                self._rebuild_ima_document_table({row["name"] for row in doc_info})
            if not _ima_pragma_matches(tags_info, _IMA_TAG_COLUMN_SPEC):
                self._rebuild_ima_document_tags({row["name"] for row in tags_info})
            if (
                not _ima_pragma_matches(meta_info, _IMA_META_COLUMN_SPEC)
                or not _ima_meta_has_id_check(meta_sql)
                or len(self._rows("SELECT rowid FROM ima_document_index_meta")) > 1
            ):
                self._rebuild_ima_document_index_meta(
                    {row["name"] for row in meta_info}
                )
            self._conn.execute(
                "INSERT OR IGNORE INTO ima_document_index_meta (id) VALUES (1)"
            )
            self._sync_ima_document_indexes()
        except Exception:
            self._conn.rollback()
            raise

    def _apply_schema_migrations(self) -> None:
        """按 PRAGMA user_version 一次性执行有序迁移；失败回滚整个迁移并抛出。"""
        if not SCHEMA_MIGRATIONS:
            return
        current = self._conn.execute("PRAGMA user_version").fetchone()[0]
        for version, name, statements in SCHEMA_MIGRATIONS:
            if not isinstance(version, int) or version <= 0:
                raise ValueError(f"迁移版本必须为正整数: {version} ({name})")
            if version <= current:
                continue
            if not isinstance(statements, tuple):
                statements = (statements,)
            try:
                for statement in statements:
                    self._conn.execute(statement)
                self._conn.execute(f"PRAGMA user_version = {version}")
                self._conn.commit()
            except Exception as exc:
                self._conn.rollback()
                # 不用 from None：链上底层 sqlite 异常（locked/no such table），
                # 否则 CI 排查只剩迁移号，根因被吞（#2026092002 曾因此误判）
                raise RuntimeError(f"schema 迁移失败: #{version} {name}") from exc
            logging.getLogger(__name__).info("schema migration applied: #%s %s", version, name)

    def close(self):
        with self._lock:
            self._conn.close()

    def _encrypt_secret(self, value: str) -> str:
        """有密钥时存 enc1:<Fernet 密文>；无密钥保持原样（功能不退化）。"""
        value = (value or "").strip()
        if not value or not self.credential_key or value.startswith(SECRET_PREFIX):
            return value
        from .feishu_personal import encrypt_secret

        return SECRET_PREFIX + encrypt_secret(self.credential_key, value)

    def _rows(self, sql, params=()):
        started = time.monotonic()
        with self._lock:
            cur = self._conn.execute(sql, params)
            rows = [dict(row) for row in cur.fetchall()]
        _log_slow_query(sql, started)
        return rows

    def _read_only_rows(self, sql, params=()):
        if self.path == ":memory:":
            return self._rows(sql, params)
        started = time.monotonic()
        with self._reader_condition:
            while self._replace_pending:
                self._reader_condition.wait()
            self._active_readers += 1
        try:
            conn = sqlite3.connect(
                Path(self.path).resolve().as_uri() + "?mode=ro", uri=True
            )
            try:
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA busy_timeout = 5000")
                rows = [dict(row) for row in conn.execute(sql, params).fetchall()]
            finally:
                conn.close()
        finally:
            with self._reader_condition:
                self._active_readers -= 1
                if not self._active_readers:
                    self._reader_condition.notify_all()
        _log_slow_query(sql, started)
        return rows

    def _execute(self, sql, params=()):
        started = time.monotonic()
        with self._lock:
            cur = self._conn.execute(sql, params)
            self._conn.commit()
            rowid = cur.lastrowid
        _log_slow_query(sql, started)
        return rowid

    # ---- KOL ----
    def add_kol(
        self,
        platform: str,
        name: str,
        external_id: str,
        category_id: int | None = None,
        priority: bool = False,
        secondary: bool = False,
        original_only: bool = False,
        silent: bool = False,
    ) -> int:
        if platform not in ALLOWED_PLATFORMS:
            raise ValueError(f"不支持的平台: {platform}")
        if self._rows(
            "SELECT id FROM kols WHERE platform = ? AND external_id = ?",
            (platform, external_id),
        ):
            raise ValueError("该大V已存在")
        if platform == "zsxq":
            silent = True
            if not priority:
                secondary = True
        if priority and secondary:
            secondary = False  # 互斥：priority 优先（与 update_kol 行为一致）
        try:
            return self._execute(
                "INSERT INTO kols (platform, name, external_id, category_id, priority, secondary, original_only, baseline_ready, silent) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?)",
                (
                    platform,
                    name,
                    external_id,
                    category_id,
                    1 if priority else 0,
                    1 if secondary else 0,
                    1 if original_only else 0,
                    1 if silent else 0,
                ),
            )
        except sqlite3.IntegrityError:
            raise ValueError("该大V已存在") from None

    def get_kol(self, kol_id: int) -> dict | None:
        """单个大V（带 category_name；webhook 凭据字段不外泄）。"""
        rows = self._rows(
            "SELECT k.*, c.name AS category_name FROM kols k "
            "LEFT JOIN categories c ON c.id = k.category_id WHERE k.id = ?",
            (kol_id,),
        )
        return _strip_webhook_fields(rows[0]) if rows else None

    def update_kol_avatar(self, kol_id: int, avatar_url: str) -> None:
        self._execute(
            "UPDATE kols SET avatar_url = ? WHERE id = ?",
            (avatar_url or "", kol_id),
        )

    def update_kol_avatar_source(self, kol_id: int, source: str) -> None:
        self._execute(
            "UPDATE kols SET avatar_source = ? WHERE id = ?",
            (source or "", kol_id),
        )

    def record_kol_fetch(
        self, kol_id: int, *, at: int, error: str, streak: int, next_at: int
    ) -> None:
        """记下这个大V最后一次真正发出的抓取。空 error 表示成功。"""
        self._execute(
            "UPDATE kols SET last_fetch_at = ?, last_fetch_error = ?, "
            "fetch_fail_streak = ?, next_fetch_at = ? WHERE id = ?",
            (str(int(at)), (error or "")[:300], int(streak), str(int(next_at)), kol_id),
        )

    def _kol_filters(
        self,
        platform: str | None = None,
        category_id: int | None = None,
        q: str | None = None,
        status: int | None = None,
        exclude_platform: str | None = None,
    ) -> tuple[list[str], list]:
        conds, params = [], []
        if platform:
            conds.append("k.platform = ?")
            params.append(platform)
        if exclude_platform:
            conds.append("k.platform != ?")
            params.append(exclude_platform)
        if category_id is not None:
            conds.append("k.category_id = ?")
            params.append(category_id)
        if q:
            like = f"%{q}%"
            conds.append("(k.name LIKE ? OR k.external_id LIKE ?)")
            params.extend([like, like])
        if status is not None:
            conds.append("k.enabled = ?")
            params.append(1 if status else 0)
        return conds, params

    def list_kols(
        self,
        platform: str | None = None,
        category_id: int | None = None,
        q: str | None = None,
        status: int | None = None,
        limit: int | None = None,
        offset: int = 0,
        with_subscriber_count: bool = False,
        with_blocked_count: bool = False,
        exclude_platform: str | None = None,
    ) -> list[dict]:
        """大V列表：可选平台/分类/关键词/启用状态筛选 + 分页（管理列表用）。"""
        extra = (
            ", COALESCE(sc.n, 0) AS subscriber_count"
            if with_subscriber_count
            else ""
        )
        join_counts = (
            " LEFT JOIN (SELECT kol_id, COUNT(*) AS n FROM subscriptions GROUP BY kol_id) sc "
            "ON sc.kol_id = k.id"
            if with_subscriber_count
            else ""
        )
        if with_blocked_count:
            extra += ", COALESCE(bc.n, 0) AS blocked_count"
            join_counts += (
                " LEFT JOIN (SELECT kol_id, COUNT(*) AS n FROM posts "
                "WHERE blocked = 1 GROUP BY kol_id) bc ON bc.kol_id = k.id"
            )
        sql = (
            f"SELECT k.*, c.name AS category_name{extra} FROM kols k "
            f"LEFT JOIN categories c ON c.id = k.category_id{join_counts}"
        )
        conds, params = self._kol_filters(platform, category_id, q, status, exclude_platform)
        if conds:
            sql += " WHERE " + " AND ".join(conds)
        # 推荐权重置顶（订阅广场「置顶」位），其余按 id 稳定排序
        sql += " ORDER BY k.recommend_weight DESC, k.id"
        if limit:
            sql += " LIMIT ? OFFSET ?"
            params.extend([limit, offset])
        return [_strip_webhook_fields(r) for r in self._rows(sql, params)]

    def list_kol_ids(
        self,
        platform: str | None = None,
        category_id: int | None = None,
        q: str | None = None,
        status: int | None = None,
        exclude_platform: str | None = None,
    ) -> list[int]:
        """与 list_kols 同条件的全部 id（管理端跨页勾选用）。"""
        conds, params = self._kol_filters(platform, category_id, q, status, exclude_platform)
        sql = "SELECT k.id FROM kols k"
        if conds:
            sql += " WHERE " + " AND ".join(conds)
        sql += " ORDER BY k.id"
        return [r["id"] for r in self._rows(sql, params)]

    def count_enabled_kols_by_platform(self) -> dict[str, int]:
        """各平台当前启用的大V数（广场「自动」显隐用）。"""
        rows = self._rows(
            "SELECT platform, COUNT(*) AS n FROM kols WHERE enabled = 1 GROUP BY platform"
        )
        return {row["platform"]: _to_int(row["n"]) for row in rows}

    def count_kols(
        self,
        platform: str | None = None,
        category_id: int | None = None,
        q: str | None = None,
        status: int | None = None,
        exclude_platform: str | None = None,
    ) -> int:
        """与 list_kols 同条件的大V总数（分页控件用）。"""
        conds, params = self._kol_filters(platform, category_id, q, status, exclude_platform)
        where = f"WHERE {' AND '.join(conds)}" if conds else ""
        row = self._rows(f"SELECT COUNT(*) AS n FROM kols k {where}", params)
        return _to_int(row[0]["n"]) if row else 0

    def set_kols_enabled(self, ids: list[int], enabled: bool) -> None:
        placeholders = ",".join("?" * len(ids))
        self._execute(
            f"UPDATE kols SET enabled = ? WHERE id IN ({placeholders})",
            (1 if enabled else 0, *ids),
        )

    def set_kols_flag(self, ids: list[int], flag: str, value: bool) -> None:
        """批量设置 priority / secondary；设为 True 时清掉另一档（与 update_kol 互斥一致）。"""
        col = "priority" if flag == "priority" else "secondary"
        other = "secondary" if col == "priority" else "priority"
        placeholders = ",".join("?" * len(ids))
        if value:
            self._execute(
                f"UPDATE kols SET {col} = 1, {other} = 0 WHERE id IN ({placeholders})",
                ids,
            )
        else:
            self._execute(
                f"UPDATE kols SET {col} = 0 WHERE id IN ({placeholders})",
                ids,
            )

    def set_kols_category(self, ids: list[int], category_id: int | None) -> None:
        placeholders = ",".join("?" * len(ids))
        self._execute(
            f"UPDATE kols SET category_id = ? WHERE id IN ({placeholders})",
            (category_id, *ids),
        )

    def set_kols_news_selected(self, ids: list[int], selected: bool) -> None:
        """批量勾选/取消「实时资讯」栏目聚合的大V。"""
        placeholders = ",".join("?" * len(ids))
        self._execute(
            f"UPDATE kols SET news_selected = ? WHERE id IN ({placeholders})",
            (1 if selected else 0, *ids),
        )

    def replace_news_selected_kols(self, ids: list[int]) -> None:
        """全量替换「实时资讯」勾选：列表内置 1，其余全部置 0（单事务防中间态）。"""
        with self._lock:
            try:
                self._conn.execute("BEGIN")
                if ids:
                    placeholders = ",".join("?" * len(ids))
                    self._conn.execute(
                        f"UPDATE kols SET news_selected = CASE WHEN id IN ({placeholders}) "
                        "THEN 1 ELSE 0 END",
                        ids,
                    )
                else:
                    self._conn.execute("UPDATE kols SET news_selected = 0")
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    def news_selected_kols(self) -> list[dict]:
        """「实时资讯」栏目勾选的大V明细（id/名称/平台），前端来源筛选下拉用。"""
        return self._rows(
            "SELECT id, name, platform FROM kols WHERE news_selected = 1 AND enabled = 1 "
            "ORDER BY id"
        )

    def news_selected_kol_ids(self) -> list[int]:
        """「实时资讯」栏目勾选的大V：只含启用中的大V（V平台与其他平台同口径）。"""
        return [r["id"] for r in self.news_selected_kols()]

    # ---- 调研纪要栏目：与实时资讯完全同口径，独立勾选集 ----

    def set_kols_research_selected(self, ids: list[int], selected: bool) -> None:
        """批量勾选/取消「调研纪要」栏目聚合的大V。"""
        placeholders = ",".join("?" * len(ids))
        self._execute(
            f"UPDATE kols SET research_selected = ? WHERE id IN ({placeholders})",
            (1 if selected else 0, *ids),
        )

    def replace_research_selected_kols(self, ids: list[int]) -> None:
        """全量替换「调研纪要」勾选：列表内置 1，其余全部置 0（单事务防中间态）。"""
        with self._lock:
            try:
                self._conn.execute("BEGIN")
                if ids:
                    placeholders = ",".join("?" * len(ids))
                    self._conn.execute(
                        f"UPDATE kols SET research_selected = CASE WHEN id IN ({placeholders}) "
                        "THEN 1 ELSE 0 END",
                        ids,
                    )
                else:
                    self._conn.execute("UPDATE kols SET research_selected = 0")
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    def research_selected_kols(self) -> list[dict]:
        """「调研纪要」栏目勾选的大V明细（id/名称/平台），前端来源筛选下拉用。"""
        return self._rows(
            "SELECT id, name, platform FROM kols WHERE research_selected = 1 AND enabled = 1 "
            "ORDER BY id"
        )

    def research_selected_kol_ids(self) -> list[int]:
        """「调研纪要」栏目勾选的大V：只含启用中的大V（V平台与其他平台同口径）。"""
        return [r["id"] for r in self.research_selected_kols()]

    def get_kol_by_external(self, platform: str, external_id: str) -> dict | None:
        """按平台 + 外部ID 查大V（更新 external_id 时的唯一性校验用）。"""
        rows = self._rows(
            "SELECT * FROM kols WHERE platform = ? AND external_id = ?",
            (platform, external_id),
        )
        return rows[0] if rows else None

    def get_kol_by_webhook_token(self, token: str) -> dict | None:
        """按 Webhook token 取已启用的大V（token 唯一索引保证查询走索引）。"""
        rows = self._rows(
            "SELECT * FROM kols WHERE webhook_token = ? AND webhook_enabled = 1 AND enabled = 1",
            (token,),
        )
        return rows[0] if rows else None

    def set_kol_webhook(
        self,
        kol_id: int,
        enabled: bool | None = None,
        token: str | None = None,
        secret: str | None = None,
    ) -> None:
        """更新V平台 KOL 的 Webhook 配置；secret 落库前按凭据密钥加密。"""
        sets, params = [], []
        if enabled is not None:
            sets.append("webhook_enabled = ?")
            params.append(1 if enabled else 0)
        if token is not None:
            sets.append("webhook_token = ?")
            params.append(token)
        if secret is not None:
            sets.append("webhook_secret = ?")
            params.append(self._encrypt_secret(secret))
        if not sets:
            return
        params.append(kol_id)
        self._execute(f"UPDATE kols SET {', '.join(sets)} WHERE id = ?", tuple(params))

    def get_kol_webhook_config(self, kol_id: int) -> dict | None:
        """管理端专用：取大V完整行（含 webhook 配置列，get_kol 已剥离这些列）。"""
        rows = self._rows("SELECT * FROM kols WHERE id = ?", (kol_id,))
        return rows[0] if rows else None

    def get_kol_webhook_secret(self, kol_id: int) -> str:
        """取V平台 KOL Webhook 签名密钥明文（enc1: 前缀值解密；无密钥时原样返回）。"""
        rows = self._rows("SELECT webhook_secret FROM kols WHERE id = ?", (kol_id,))
        if not rows:
            return ""
        return decrypt_stored_secret(rows[0]["webhook_secret"], self.credential_key)

    def recommended_kols(self, user_id: int, limit: int = 4) -> list[dict]:
        """新用户引导推荐：启用且公开的大V，推荐权重优先，其后按订阅人数倒序。

        V平台 KOL 与其他平台同口径，参与推荐。
        """
        return [
            _strip_webhook_fields(r)
            for r in self._rows(
                "SELECT k.*, c.name AS category_name, "
                "(SELECT COUNT(*) FROM subscriptions s WHERE s.kol_id = k.id) AS subscriber_count, "
                "EXISTS(SELECT 1 FROM subscriptions mine "
                "       WHERE mine.kol_id = k.id AND mine.user_id = ?) AS subscribed "
                "FROM kols k LEFT JOIN categories c ON c.id = k.category_id "
                "WHERE k.enabled = 1 AND k.is_private = 0 "
                "ORDER BY k.recommend_weight DESC, subscriber_count DESC, k.id DESC LIMIT ?",
                (user_id, limit),
            )
        ]

    def last_post_time_by_kol(self) -> dict[int, str]:
        """每个大V最近一次抓到帖子的时间（kols.last_post_at），用于活跃度排序。"""
        rows = self._rows(
            "SELECT id, last_post_at FROM kols WHERE last_post_at IS NOT NULL AND last_post_at != ''"
        )
        return {r["id"]: r["last_post_at"] for r in rows}

    def update_kol(
        self,
        kol_id: int,
        name=None,
        external_id=None,
        enabled=None,
        original_only=_UNSET,
        news_selected=_UNSET,
        research_selected=_UNSET,
        category_id=_UNSET,
        priority=_UNSET,
        secondary=_UNSET,
        is_private=_UNSET,
        silent=_UNSET,
        extra_data=None,
        block_keywords=_UNSET,
        recommend_weight=_UNSET,
    ):
        sets, params = [], []
        if name is not None:
            sets.append("name = ?")
            params.append(name)
        if external_id is not None:
            sets.append("external_id = ?")
            params.append(external_id)
        if enabled is not None:
            sets.append("enabled = ?")
            params.append(1 if enabled else 0)
        if original_only is not _UNSET:
            sets.append("original_only = ?")
            params.append(1 if original_only else 0)
        if news_selected is not _UNSET:
            sets.append("news_selected = ?")
            params.append(1 if news_selected else 0)
        if research_selected is not _UNSET:
            sets.append("research_selected = ?")
            params.append(1 if research_selected else 0)
        if category_id is not _UNSET:
            sets.append("category_id = ?")
            params.append(category_id)
        if priority is not _UNSET:
            sets.append("priority = ?")
            params.append(1 if priority else 0)
            if priority:
                sets.append("secondary = 0")  # 互斥：优先大V不能同时是次要
        if secondary is not _UNSET:
            sets.append("secondary = ?")
            params.append(1 if secondary else 0)
            if secondary:
                sets.append("priority = 0")  # 互斥：次要大V不能同时是优先
        if is_private is not _UNSET:
            sets.append("is_private = ?")
            params.append(1 if is_private else 0)
        if silent is not _UNSET:
            sets.append("silent = ?")
            params.append(1 if silent else 0)
        if extra_data is not None:
            sets.append("extra_data = ?")
            params.append(extra_data)
        if block_keywords is not _UNSET:
            sets.append("block_keywords = ?")
            params.append(block_keywords)
        if recommend_weight is not _UNSET:
            sets.append("recommend_weight = ?")
            params.append(max(int(recommend_weight or 0), 0))
        if not sets:
            return
        params.append(kol_id)
        self._execute(f"UPDATE kols SET {', '.join(sets)} WHERE id = ?", params)

    def delete_kol(self, kol_id: int):
        # 级联清理必须作为一个事务，任一步失败都保留完整原状态。
        with self._lock:
            try:
                self._conn.execute("BEGIN")
                self._conn.execute("DELETE FROM kol_acl WHERE kol_id = ?", (kol_id,))
                self._conn.execute("DELETE FROM subscriptions WHERE kol_id = ?", (kol_id,))
                self._conn.execute(
                    "DELETE FROM push_logs WHERE post_id IN (SELECT id FROM posts WHERE kol_id = ?)",
                    (kol_id,),
                )
                self._conn.execute("DELETE FROM posts WHERE kol_id = ?", (kol_id,))
                self._conn.execute("DELETE FROM cube_snapshots WHERE kol_id = ?", (kol_id,))
                self._conn.execute("DELETE FROM kols WHERE id = ?", (kol_id,))
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    # ---- KOL 可见性（白名单） ----
    def set_kol_acl(self, kol_id: int, user_ids: list[int]) -> None:
        with self._lock:
            try:
                self._conn.execute("BEGIN")
                self._conn.execute("DELETE FROM kol_acl WHERE kol_id = ?", (kol_id,))
                for uid in set(user_ids):
                    self._conn.execute(
                        "INSERT OR IGNORE INTO kol_acl (kol_id, user_id) VALUES (?, ?)",
                        (kol_id, uid),
                    )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    def acl_usernames(self, kol_id: int) -> list[str]:
        return [
            r["username"]
            for r in self._rows(
                "SELECT u.username FROM kol_acl a JOIN users u ON u.id = a.user_id "
                "WHERE a.kol_id = ? ORDER BY u.username",
                (kol_id,),
            )
        ]

    def acl_user_ids(self, kol_id: int) -> list[int]:
        return [r["user_id"] for r in self._rows("SELECT user_id FROM kol_acl WHERE kol_id = ?", (kol_id,))]

    def set_ima_kb_acl(self, group_id: str, user_ids: list[int]) -> None:
        group_id = str(group_id or "").strip()
        allowed = {int(uid) for uid in user_ids}
        with self._lock:
            try:
                self._conn.execute("BEGIN")
                self._conn.execute("DELETE FROM ima_kb_acl WHERE group_id = ?", (group_id,))
                for uid in allowed:
                    self._conn.execute(
                        "INSERT OR IGNORE INTO ima_kb_acl (group_id, user_id) VALUES (?, ?)",
                        (group_id, uid),
                    )
                    self._conn.execute(
                        "INSERT OR IGNORE INTO ima_kb_subscriptions (user_id, group_id, created_at) "
                        "VALUES (?, ?, ?)",
                        (uid, group_id, int(time.time())),
                    )
                rows = self._conn.execute(
                    "SELECT user_id FROM ima_kb_subscriptions WHERE group_id = ?",
                    (group_id,),
                ).fetchall()
                for row in rows:
                    if int(row["user_id"]) not in allowed:
                        self._conn.execute(
                            "DELETE FROM ima_kb_subscriptions WHERE group_id = ? AND user_id = ?",
                            (group_id, row["user_id"]),
                        )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    def ima_kb_acl_usernames(self, group_id: str) -> list[str]:
        return [
            r["username"]
            for r in self._read_only_rows(
                "SELECT u.username FROM ima_kb_acl a JOIN users u ON u.id = a.user_id "
                "WHERE a.group_id = ? ORDER BY u.username",
                (group_id,),
            )
        ]

    def ima_kb_acl_user_ids(self, group_id: str) -> list[int]:
        return [
            r["user_id"]
            for r in self._read_only_rows(
                "SELECT user_id FROM ima_kb_acl WHERE group_id = ?",
                (group_id,),
            )
        ]

    def ima_kb_group_ids_for_user(self, user_id: int) -> list[str]:
        return [
            str(row["group_id"])
            for row in self._read_only_rows(
                "SELECT group_id FROM ima_kb_acl WHERE user_id = ? ORDER BY group_id",
                (int(user_id),),
            )
        ]

    def ima_kb_subscribed_group_ids_for_user(self, user_id: int) -> list[str]:
        return [
            str(row["group_id"])
            for row in self._read_only_rows(
                "SELECT group_id FROM ima_kb_subscriptions WHERE user_id = ? ORDER BY group_id",
                (int(user_id),),
            )
        ]

    def ima_kb_acl_map(self) -> dict[int, list[str]]:
        mapped: dict[int, list[str]] = {}
        for row in self._read_only_rows("SELECT user_id, group_id FROM ima_kb_acl"):
            mapped.setdefault(int(row["user_id"]), []).append(str(row["group_id"]))
        return mapped

    def ima_kb_sub_map(self) -> dict[int, list[str]]:
        mapped: dict[int, list[str]] = {}
        for row in self._read_only_rows("SELECT user_id, group_id FROM ima_kb_subscriptions"):
            mapped.setdefault(int(row["user_id"]), []).append(str(row["group_id"]))
        return mapped

    def set_ima_kb_acl_for_user(self, user_id: int, group_ids: list[str]) -> None:
        uid = int(user_id)
        allowed = {str(group_id).strip() for group_id in group_ids if str(group_id).strip()}
        with self._lock:
            try:
                self._conn.execute("BEGIN")
                existing = {
                    str(row["group_id"])
                    for row in self._conn.execute(
                        "SELECT group_id FROM ima_kb_acl WHERE user_id = ?",
                        (uid,),
                    ).fetchall()
                }
                for group_id in allowed - existing:
                    self._conn.execute(
                        "INSERT OR IGNORE INTO ima_kb_acl (group_id, user_id) VALUES (?, ?)",
                        (group_id, uid),
                    )
                    self._conn.execute(
                        "INSERT OR IGNORE INTO ima_kb_subscriptions (user_id, group_id, created_at) "
                        "VALUES (?, ?, ?)",
                        (uid, group_id, int(time.time())),
                    )
                for group_id in existing - allowed:
                    self._conn.execute(
                        "DELETE FROM ima_kb_acl WHERE group_id = ? AND user_id = ?",
                        (group_id, uid),
                    )
                    self._conn.execute(
                        "DELETE FROM ima_kb_subscriptions WHERE group_id = ? AND user_id = ?",
                        (group_id, uid),
                    )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    def consume_user_quota(
        self, user_id: int, bucket: str, period_start: int, limit: int, window_seconds: int
    ) -> tuple[bool, int]:
        """Increment a quota bucket. Returns (allowed, retry_after_seconds)."""
        uid = int(user_id)
        period_start = int(period_start)
        limit = max(int(limit), 1)
        window_seconds = max(int(window_seconds), 1)
        retry = max(period_start + window_seconds - int(time.time()), 1)
        with self._lock:
            row = self._conn.execute(
                "SELECT period_start, count FROM user_quota WHERE user_id = ? AND bucket = ?",
                (uid, bucket),
            ).fetchone()
            if row is None or int(row["period_start"]) != period_start:
                self._conn.execute(
                    "INSERT INTO user_quota (user_id, bucket, period_start, count) "
                    "VALUES (?, ?, ?, 1) "
                    "ON CONFLICT(user_id, bucket) DO UPDATE SET period_start = excluded.period_start, "
                    "count = excluded.count",
                    (uid, bucket, period_start),
                )
                self._conn.commit()
                return True, 0
            count = int(row["count"])
            if count >= limit:
                return False, retry
            self._conn.execute(
                "UPDATE user_quota SET count = count + 1 WHERE user_id = ? AND bucket = ?",
                (uid, bucket),
            )
            self._conn.commit()
            return True, 0

    def ima_kb_can_subscribe(self, user_id: int, group_id: str) -> bool:
        from .ima_kb import is_open_group
        if is_open_group(group_id):
            return True
        return bool(
            self._read_only_rows(
                "SELECT 1 FROM ima_kb_acl WHERE group_id = ? AND user_id = ?",
                (group_id, user_id),
            )
        )

    def ima_kb_subscribe(self, user_id: int, group_id: str) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR IGNORE INTO ima_kb_subscriptions (user_id, group_id, created_at) "
                "VALUES (?, ?, ?)",
                (user_id, group_id, int(time.time())),
            )
            self._conn.commit()

    def ima_kb_unsubscribe(self, user_id: int, group_id: str) -> None:
        with self._lock:
            self._conn.execute(
                "DELETE FROM ima_kb_subscriptions WHERE user_id = ? AND group_id = ?",
                (user_id, group_id),
            )
            self._conn.commit()

    def ima_kb_is_subscribed(self, user_id: int, group_id: str) -> bool:
        return bool(
            self._read_only_rows(
                "SELECT 1 FROM ima_kb_subscriptions WHERE user_id = ? AND group_id = ?",
                (user_id, group_id),
            )
        )

    def ima_kb_can_read(self, user_id: int, group_id: str) -> bool:
        return self.ima_kb_can_subscribe(user_id, group_id) and self.ima_kb_is_subscribed(
            user_id, group_id
        )

    def visible_kol_ids(self, user_id: int) -> set[int]:
        """用户可见的大V：公开大V + 白名单里的私有大V。"""
        rows = self._rows(
            "SELECT id FROM kols WHERE is_private = 0 "
            "UNION SELECT kol_id FROM kol_acl WHERE user_id = ?",
            (user_id,),
        )
        return {r["id"] for r in rows}

    # ---- 求添加申请 ----
    def add_kol_request(
        self, platform: str, external_id: str, user_id: int, name: str = "", category_id: int | None = None
    ) -> int:
        if platform not in ALLOWED_PLATFORMS:
            raise ValueError(f"不支持的平台: {platform}")
        if category_id is None:
            raise ValueError("请选择分类")
        if self.get_category(category_id) is None:
            raise ValueError("分类不存在")
        if self._rows(
            "SELECT id FROM kol_requests WHERE platform = ? AND external_id = ? AND status = 'pending'",
            (platform, external_id),
        ):
            raise ValueError("该大V的申请已在处理中")
        if self._rows(
            "SELECT id FROM kols WHERE platform = ? AND external_id = ?",
            (platform, external_id),
        ):
            raise ValueError("该大V已在目录中，直接订阅即可")
        try:
            return self._execute(
                "INSERT INTO kol_requests (platform, name, external_id, user_id, category_id) VALUES (?, ?, ?, ?, ?)",
                (platform, name.strip(), external_id, user_id, category_id),
            )
        except sqlite3.IntegrityError:
            raise ValueError("该大V的申请已在处理中") from None

    def list_kol_requests(
        self, status: str | None = None, user_id: int | None = None
    ) -> list[dict]:
        sql = (
            "SELECT r.*, u.username AS requester, c.name AS category_name "
            "FROM kol_requests r "
            "LEFT JOIN users u ON u.id = r.user_id "
            "LEFT JOIN categories c ON c.id = r.category_id"
        )
        conds: list[str] = []
        params: list = []
        if status:
            conds.append("r.status = ?")
            params.append(status)
        if user_id is not None:
            conds.append("r.user_id = ?")
            params.append(user_id)
        if conds:
            sql += " WHERE " + " AND ".join(conds)
        sql += " ORDER BY r.id DESC"
        return self._rows(sql, params)

    def count_pending_kol_requests(self) -> int:
        return _to_int((self._rows(
            "SELECT COUNT(*) AS v FROM kol_requests WHERE status = 'pending'"
        ) or [{}])[0].get("v"))

    def get_kol_request(self, request_id: int) -> dict | None:
        rows = self._rows("SELECT * FROM kol_requests WHERE id = ?", (request_id,))
        return rows[0] if rows else None

    def set_kol_request_status(self, request_id: int, status: str) -> None:
        self._execute(
            "UPDATE kol_requests SET status = ?, handled_at = datetime('now') WHERE id = ?",
            (status, request_id),
        )

    # ---- Category ----
    def list_categories(self) -> list[dict]:
        return self._rows(
            "SELECT c.*, (SELECT COUNT(*) FROM kols k WHERE k.category_id = c.id) AS kol_count "
            "FROM categories c ORDER BY c.id"
        )

    def get_category(self, category_id: int) -> dict | None:
        rows = self._rows("SELECT * FROM categories WHERE id = ?", (category_id,))
        return rows[0] if rows else None

    def add_category(self, name: str) -> int:
        try:
            return self._execute("INSERT INTO categories (name) VALUES (?)", (name,))
        except sqlite3.IntegrityError:
            raise ValueError(f"分类已存在: {name}") from None

    def rename_category(self, category_id: int, name: str) -> None:
        try:
            self._execute("UPDATE categories SET name = ? WHERE id = ?", (name, category_id))
        except sqlite3.IntegrityError:
            raise ValueError(f"分类已存在: {name}") from None

    def delete_category(self, category_id: int) -> None:
        # 两步落库必须原子：半提交会让 KOL 挂到已删除的分组上
        with self._lock:
            try:
                self._conn.execute("BEGIN")
                self._conn.execute(
                    "UPDATE kols SET category_id = NULL WHERE category_id = ?", (category_id,)
                )
                self._conn.execute("DELETE FROM categories WHERE id = ?", (category_id,))
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    # ---- User ----
    def get_user(self, user_id: int) -> dict | None:
        rows = self._rows("SELECT * FROM users WHERE id = ?", (user_id,))
        return rows[0] if rows else None

    def get_authenticated_user(self, user_id: int) -> dict | None:
        rows = self._read_only_rows("SELECT * FROM users WHERE id = ?", (user_id,))
        return rows[0] if rows else None

    def get_user_by_username(self, username: str) -> dict | None:
        rows = self._rows("SELECT * FROM users WHERE username = ?", (username,))
        return rows[0] if rows else None

    def get_user_by_username_ci(self, username: str) -> dict | None:
        """按用户名查找（不区分大小写），用于注册/改名的唯一性校验。"""
        rows = self._rows(
            "SELECT * FROM users WHERE username = ? COLLATE NOCASE",
            (username,),
        )
        return rows[0] if rows else None

    def get_user_by_telegram(self, chat_id: str) -> dict | None:
        rows = self._rows("SELECT * FROM users WHERE telegram_chat_id = ?", (chat_id,))
        return rows[0] if rows else None

    def get_user_by_telegram_bot(self, bot_token: str) -> dict | None:
        digest = _secret_hash(bot_token)
        if not digest:
            return None
        rows = self._rows(
            "SELECT * FROM users WHERE telegram_bot_token_hash = ?", (digest,)
        )
        return rows[0] if rows else None

    def get_user_by_feishu(self, open_id: str) -> dict | None:
        rows = self._rows("SELECT * FROM users WHERE feishu_open_id = ?", (open_id,))
        return rows[0] if rows else None

    def get_user_by_feishu_chat(self, chat_id: str) -> dict | None:
        rows = self._rows("SELECT * FROM users WHERE feishu_chat_id = ?", (chat_id,))
        return rows[0] if rows else None

    def get_user_by_wecom_webhook(self, webhook: str) -> dict | None:
        # 凭据列存的是密文，唯一性查找走明文哈希影子列
        digest = _secret_hash(webhook)
        if not digest:
            return None
        rows = self._rows(
            "SELECT * FROM users WHERE wecom_webhook_hash = ?", (digest,)
        )
        return rows[0] if rows else None

    def get_user_by_bark_key(self, bark_key: str) -> dict | None:
        digest = _secret_hash(bark_key)
        if not digest:
            return None
        rows = self._rows("SELECT * FROM users WHERE bark_key_hash = ?", (digest,))
        return rows[0] if rows else None

    def list_webpush_subscriptions(self, user_id: int) -> list[dict]:
        return self._rows(
            "SELECT endpoint, p256dh, auth, user_agent, created_at "
            "FROM webpush_subscriptions WHERE user_id = ? ORDER BY id",
            (user_id,),
        )

    def count_webpush_subscriptions(self, user_id: int) -> int:
        rows = self._rows(
            "SELECT COUNT(*) AS n FROM webpush_subscriptions WHERE user_id = ?",
            (user_id,),
        )
        return rows[0]["n"] if rows else 0

    def webpush_user_ids(self) -> set[int]:
        return {r["user_id"] for r in self._rows("SELECT DISTINCT user_id FROM webpush_subscriptions")}

    def upsert_webpush_subscription(
        self, user_id: int, endpoint: str, p256dh: str, auth: str, user_agent: str = ""
    ) -> None:
        self._execute(
            "INSERT INTO webpush_subscriptions (user_id, endpoint, p256dh, auth, user_agent) "
            "VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(endpoint) DO UPDATE SET "
            "user_id = excluded.user_id, p256dh = excluded.p256dh, "
            "auth = excluded.auth, user_agent = excluded.user_agent",
            (user_id, endpoint, p256dh, auth, user_agent or ""),
        )

    def delete_webpush_subscription(self, endpoint: str) -> None:
        self._execute("DELETE FROM webpush_subscriptions WHERE endpoint = ?", (endpoint,))

    def delete_webpush_subscriptions(self, user_id: int) -> None:
        self._execute("DELETE FROM webpush_subscriptions WHERE user_id = ?", (user_id,))

    def list_android_devices(self, user_id: int) -> list[dict]:
        return self._rows(
            "SELECT installation_id, user_id, token, provider, device_model, app_version, "
            "created_at, updated_at FROM android_devices WHERE user_id = ? "
            "ORDER BY updated_at DESC, installation_id",
            (user_id,),
        )

    def count_android_devices(self, user_id: int) -> int:
        rows = self._rows(
            "SELECT COUNT(*) AS n FROM android_devices WHERE user_id = ?", (user_id,)
        )
        return int(rows[0]["n"]) if rows else 0

    def upsert_android_device(
        self,
        installation_id: str,
        user_id: int,
        token: str,
        provider: str,
        device_model: str = "",
        app_version: str = "",
    ) -> None:
        with self._lock:
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                row = self._conn.execute(
                    "SELECT user_id FROM android_devices WHERE installation_id = ?",
                    (installation_id,),
                ).fetchone()
                if row is not None and int(row["user_id"]) != int(user_id):
                    raise ValueError("该设备已绑定其他账号")
                self._conn.execute(
                    "INSERT INTO android_devices "
                    "(installation_id, user_id, token, provider, device_model, app_version) "
                    "VALUES (?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(installation_id) DO UPDATE SET "
                    "token = excluded.token, provider = excluded.provider, "
                    "device_model = excluded.device_model, "
                    "app_version = excluded.app_version, updated_at = datetime('now')",
                    (
                        installation_id,
                        user_id,
                        token,
                        provider,
                        device_model or "",
                        app_version or "",
                    ),
                )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    def delete_android_device(self, installation_id: str, user_id: int) -> None:
        self._execute(
            "DELETE FROM android_devices WHERE installation_id = ? AND user_id = ?",
            (installation_id, user_id),
        )

    def get_user_by_openid(self, openid: str) -> dict | None:
        rows = self._rows("SELECT * FROM users WHERE wechat_openid = ?", (openid,))
        return rows[0] if rows else None

    def count_users(self) -> int:
        rows = self._rows("SELECT COUNT(*) AS n FROM users")
        return rows[0]["n"]

    def _insert_default_news_sources(self, user_id: int) -> None:
        self._conn.execute(
            "INSERT OR IGNORE INTO user_news_sources (user_id, source_id) "
            "SELECT ?, id FROM news_sources "
            "WHERE built_in = 1 AND default_selected = 1 AND archived_at IS NULL",
            (user_id,),
        )
        if self.get_setting("news_select_new_sources_v1") == "1":
            self._conn.execute(
                "INSERT OR IGNORE INTO user_news_sources (user_id, source_id) "
                "SELECT ?, id FROM news_sources "
                "WHERE archived_at IS NULL AND enabled = 1 AND internal = 1",
                (user_id,),
            )

    def add_user(
        self,
        username: str,
        password_hash: str,
        is_admin: bool = False,
        telegram_chat_id: str = "",
        feishu_open_id: str = "",
        feishu_chat_id: str = "",
        notify_enabled: bool = True,
        wechat_openid: str = "",
    ) -> int:
        if self.get_user_by_username_ci(username):
            raise ValueError(f"用户名已存在: {username}")
        with self._lock:
            try:
                self._conn.execute("BEGIN")
                insert = self._conn.execute(
                    "INSERT INTO users (username, password_hash, is_admin, telegram_chat_id, "
                    "feishu_open_id, feishu_chat_id, notify_enabled, wechat_openid) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (username, password_hash, 1 if is_admin else 0, telegram_chat_id, feishu_open_id,
                     feishu_chat_id, 1 if notify_enabled else 0, wechat_openid),
                )
                user_id = insert.lastrowid
                self._insert_default_news_sources(user_id)
                self._conn.commit()
                return user_id
            except sqlite3.IntegrityError:
                self._conn.rollback()
                raise ValueError(f"用户名已存在: {username}") from None
            except Exception:
                self._conn.rollback()
                raise

    def touch_last_login(self, user_id: int) -> None:
        try:
            self._execute(
                "UPDATE users SET last_login_at = datetime('now') WHERE id = ?",
                (user_id,),
            )
        except sqlite3.OperationalError as exc:
            # WAL writer contention must not 500 /api/me — the SPA treats that as a blank page.
            if "locked" not in str(exc).lower():
                raise

    def note_llm_status(self, user_id: int, status: str) -> None:
        self._execute(
            "UPDATE users SET llm_last_status = ? WHERE id = ?",
            (status, user_id),
        )

    # update_user 允许写入的字段白名单：拦截任意 key 拼接进 SQL（防注入脚枪）
    _UPDATE_USER_COLUMNS = frozenset({
        "username", "password_hash", "is_admin", "wechat_openid",
        "telegram_chat_id", "telegram_bot_token", "feishu_open_id",
        "feishu_chat_id", "wecom_webhook", "notify_enabled", "daily_report",
        "translate_twitter",
        "push_channels", "dnd_start", "dnd_end", "dnd_allow_favorite",
        "feed_token", "bark_key", "llm_api_base", "llm_api_key", "llm_model",
        "llm_api_format",
        "token_version", "last_login_at",
        "keywords_match_reports", "keywords_match_reports_since",
        "keywords_match_news", "keywords_match_news_since",
        "news_font_size",
    })

    def _build_user_sets(self, updates: dict) -> tuple[list, list]:
        """把字段更新字典归一化为 SET 子句；凭证列在此统一加密并维护哈希。"""
        sets, params = [], []
        for key, value in updates.items():
            if key not in self._UPDATE_USER_COLUMNS:
                raise ValueError(f"非法用户字段: {key}")
            if key in (
                "is_admin", "notify_enabled", "daily_report", "translate_twitter",
                "dnd_allow_favorite", "keywords_match_reports", "keywords_match_news",
            ):
                value = _to_bool(value)
            if key in SECRET_COLUMNS:
                plain = (value or "").strip()
                hash_col = SECRET_HASH_COLUMNS.get(key)
                if hash_col:
                    sets.append(f"{hash_col} = ?")
                    params.append(_secret_hash(plain))
                value = self._encrypt_secret(plain)
            sets.append(f"{key} = ?")
            params.append(value)
        return sets, params

    def update_user(self, user_id: int, **kwargs) -> None:
        sets, params = self._build_user_sets(kwargs)
        if not sets:
            return
        params.append(user_id)
        self._execute(f"UPDATE users SET {', '.join(sets)} WHERE id = ?", params)

    def set_users_notify(self, ids: list[int], enabled: bool) -> int:
        ids = [int(i) for i in ids]
        if not ids:
            return 0
        placeholders = ",".join("?" * len(ids))
        with self._lock:
            cur = self._conn.execute(
                f"UPDATE users SET notify_enabled = ? WHERE id IN ({placeholders})",
                (1 if enabled else 0, *ids),
            )
            self._conn.commit()
            return cur.rowcount

    def update_user_atomic(
        self,
        user_id: int,
        updates: dict,
        *,
        keywords=_UNSET,
        news_source_ids=_UNSET,
        revoke_tokens: bool = False,
    ) -> None:
        """一次提交用户字段与关键词；密码变更可同时撤销既有 token。"""
        sets, params = self._build_user_sets(updates)
        if revoke_tokens:
            sets.append("token_version = token_version + 1")
        with self._lock:
            try:
                self._conn.execute("BEGIN")
                if sets:
                    self._conn.execute(
                        f"UPDATE users SET {', '.join(sets)} WHERE id = ?",
                        (*params, user_id),
                    )
                if keywords is not _UNSET:
                    keywords = list(dict.fromkeys(keywords))
                    self._conn.execute("DELETE FROM user_keywords WHERE user_id = ?", (user_id,))
                    for keyword in keywords:
                        self._conn.execute(
                            "INSERT INTO user_keywords (user_id, keyword) VALUES (?, ?)",
                            (user_id, keyword),
                        )
                if news_source_ids is not _UNSET:
                    ids = list(dict.fromkeys(int(source_id) for source_id in news_source_ids))
                    if ids:
                        placeholders = ",".join("?" * len(ids))
                        valid = self._conn.execute(
                            f"SELECT id FROM news_sources WHERE archived_at IS NULL AND id IN ({placeholders})",
                            ids,
                        ).fetchall()
                        if {row["id"] for row in valid} != set(ids):
                            raise ValueError("来源不存在或已归档")
                    if self.get_setting("news_select_new_sources_v1") == "1":
                        kept = self._conn.execute(
                            "SELECT u.source_id FROM user_news_sources u "
                            "JOIN news_sources s ON s.id = u.source_id "
                            "WHERE u.user_id = ? AND s.enabled = 0 AND s.archived_at IS NULL",
                            (user_id,),
                        ).fetchall()
                        for row in kept:
                            source_id = int(row["source_id"])
                            if source_id not in ids:
                                ids.append(source_id)
                    self._conn.execute(
                        "DELETE FROM user_news_sources WHERE user_id = ?", (user_id,)
                    )
                    for source_id in ids:
                        self._conn.execute(
                            "INSERT INTO user_news_sources (user_id, source_id) VALUES (?, ?)",
                            (user_id, source_id),
                        )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    def update_user_password(self, user_id: int, password_hash: str) -> None:
        self.update_user_atomic(
            user_id, {"password_hash": password_hash}, revoke_tokens=True
        )

    def list_users(self) -> list[dict]:
        return self._rows("SELECT * FROM users ORDER BY id DESC")

    def get_inactive_policy(self) -> tuple[int, int]:
        raw_n = self.get_setting(INACTIVE_AFTER_KEY)
        raw_m = self.get_setting(INACTIVE_PURGE_KEY)
        n = _parse_inactive_days(raw_n, INACTIVE_AFTER_DEFAULT)
        m = _parse_inactive_days(raw_m, INACTIVE_PURGE_DEFAULT)
        if raw_n is None:
            self.set_setting(INACTIVE_AFTER_KEY, str(n))
        if raw_m is None:
            self.set_setting(INACTIVE_PURGE_KEY, str(m))
        return n, m

    def inactive_policy_customized(self) -> bool:
        return (self.get_setting(INACTIVE_CUSTOMIZED_KEY) or "").strip().lower() in {
            "1",
            "true",
            "yes",
        }

    def inactive_policy_counts(self, after_days: int, purge_after_days: int) -> tuple[int, int]:
        return (
            len(self.list_inactive_user_rows(after_days)),
            len(self.list_inactive_purge_ids(after_days, purge_after_days)),
        )

    def set_inactive_policy(self, after_days: int, purge_after_days: int) -> tuple[int, int]:
        n = int(after_days)
        m = int(purge_after_days)
        self.set_setting(INACTIVE_AFTER_KEY, str(n))
        self.set_setting(INACTIVE_PURGE_KEY, str(m))
        self.set_setting(INACTIVE_CUSTOMIZED_KEY, "1")
        return n, m

    def list_inactive_user_rows(self, after_days: int) -> list[dict]:
        if after_days <= 0:
            return []
        return self._rows(
            "SELECT * FROM users WHERE is_admin = 0 AND last_login_at IS NULL "
            f"AND created_at <= datetime('now', ?) AND NOT {_user_has_channel_sql()} "
            "AND NOT EXISTS (SELECT 1 FROM push_logs p WHERE p.user_id = users.id) "
            "AND NOT EXISTS (SELECT 1 FROM subscriptions s WHERE s.user_id = users.id)",
            (f"-{int(after_days)} days",),
        )

    def list_inactive_purge_ids(self, after_days: int, purge_after_days: int) -> list[int]:
        if after_days <= 0 or purge_after_days <= 0:
            return []
        total = int(after_days) + int(purge_after_days)
        return [
            r["id"]
            for r in self._rows(
                "SELECT id FROM users WHERE is_admin = 0 AND last_login_at IS NULL "
                f"AND created_at <= datetime('now', ?) AND NOT {_user_has_channel_sql()} "
                "AND NOT EXISTS (SELECT 1 FROM push_logs p WHERE p.user_id = users.id) "
                "AND NOT EXISTS (SELECT 1 FROM subscriptions s WHERE s.user_id = users.id)",
                (f"-{total} days",),
            )
        ]

    def purge_inactive_users(self) -> int:
        n_days, m_days = self.get_inactive_policy()
        ids = self.list_inactive_purge_ids(n_days, m_days)
        for uid in ids:
            row = self.get_user(uid)
            username = (row or {}).get("username") or ""
            self.log_admin_action(None, "purge_inactive_user", str(uid), username)
            self.delete_user(uid)
        return len(ids)

    def purge_inactive_users_if_due(self, now_ts: int | None = None) -> int:
        now_ts = int(now_ts or time.time())
        raw = self.get_setting(INACTIVE_LAST_PURGE_KEY) or "0"
        try:
            last = int(float(raw))
        except (TypeError, ValueError):
            last = 0
        if last and now_ts - last < 24 * 3600:
            return 0
        n = self.purge_inactive_users()
        self.set_setting(INACTIVE_LAST_PURGE_KEY, str(now_ts))
        return n

    def subscription_counts(self) -> dict[int, int]:
        return {
            r["user_id"]: r["n"]
            for r in self._rows("SELECT user_id, COUNT(*) AS n FROM subscriptions GROUP BY user_id")
        }

    # ---- 注册码 ----
    def log_admin_action(self, user_id: int | None, action: str, target: str = "", detail: str = "") -> None:
        self._execute(
            "INSERT INTO admin_logs (user_id, action, target, detail) VALUES (?, ?, ?, ?)",
            (user_id, action, target, detail),
        )

    def list_admin_logs(self, limit: int = 100) -> list[dict]:
        return self._rows(
            "SELECT l.*, u.username FROM admin_logs l LEFT JOIN users u ON u.id = l.user_id "
            "ORDER BY l.id DESC LIMIT ?",
            (limit,),
        )

    def add_register_code(
        self,
        code: str,
        note: str = "",
        batch_id: str | None = None,
        expires_at: str | None = None,
        created_by: int | None = None,
    ) -> None:
        try:
            self._execute(
                "INSERT INTO register_codes (code, note, batch_id, expires_at, created_by) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    code.strip().upper(),
                    note.strip(),
                    (batch_id or secrets.token_hex(8)).strip(),
                    expires_at or None,
                    created_by,
                ),
            )
        except sqlite3.IntegrityError:
            raise ValueError(f"注册码已存在: {code}") from None

    def list_register_codes(self) -> list[dict]:
        return self._rows(
            "SELECT rc.*, u.username AS used_by_name, c.username AS created_by_name "
            "FROM register_codes rc "
            "LEFT JOIN users u ON u.id = rc.used_by "
            "LEFT JOIN users c ON c.id = rc.created_by "
            "ORDER BY rc.created_at DESC"
        )

    def get_register_code(self, code: str) -> dict | None:
        rows = self._rows(
            "SELECT * FROM register_codes WHERE code = ?", (code.strip().upper(),)
        )
        return rows[0] if rows else None

    def revoke_register_code(self, code: str) -> bool:
        """软作废未使用的码；已使用返回 False。"""
        with self._lock:
            cur = self._conn.execute(
                "UPDATE register_codes SET revoked_at = datetime('now') "
                "WHERE code = ? AND used_by IS NULL AND revoked_at IS NULL",
                (code.strip().upper(),),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def delete_register_code(self, code: str) -> bool:
        """兼容旧名：软作废。"""
        return self.revoke_register_code(code)

    def revoke_unused_in_batch(self, batch_id: str) -> int:
        with self._lock:
            cur = self._conn.execute(
                "UPDATE register_codes SET revoked_at = datetime('now') "
                "WHERE batch_id = ? AND used_by IS NULL AND revoked_at IS NULL",
                (batch_id,),
            )
            self._conn.commit()
            return cur.rowcount

    def purge_register_codes(self, codes: list[str]) -> int:
        codes = [str(c).strip().upper() for c in codes if str(c).strip()]
        if not codes:
            return 0
        placeholders = ",".join("?" * len(codes))
        with self._lock:
            cur = self._conn.execute(
                f"DELETE FROM register_codes WHERE code IN ({placeholders}) AND ("
                "used_by IS NOT NULL OR revoked_at IS NOT NULL OR "
                "(expires_at IS NOT NULL AND expires_at <= datetime('now')))",
                codes,
            )
            self._conn.commit()
            return cur.rowcount

    def update_register_code_note(self, code: str, note: str) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "UPDATE register_codes SET note = ? WHERE code = ?",
                (note.strip(), code.strip().upper()),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def register_with_code(self, code: str, username: str, password_hash: str) -> int:
        """凭注册码注册：原子消费可用码 + 创建用户，任一失败整体回滚。"""
        code = code.strip().upper()
        with self._lock:
            try:
                self._conn.execute("BEGIN")
                cur = self._conn.execute(
                    "UPDATE register_codes SET used_at = datetime('now') "
                    "WHERE code = ? AND used_by IS NULL AND revoked_at IS NULL "
                    "AND (expires_at IS NULL OR expires_at > datetime('now'))",
                    (code,),
                )
                if cur.rowcount == 0:
                    row = self._conn.execute(
                        "SELECT used_by, revoked_at, expires_at FROM register_codes WHERE code = ?",
                        (code,),
                    ).fetchone()
                    if row is None or row["used_by"] is not None:
                        raise ValueError("邀请码无效或已被使用")
                    if row["revoked_at"]:
                        raise ValueError("邀请码已作废，请向管理员索取新的")
                    raise ValueError("邀请码已过期，请向管理员索取新的")
                if self._conn.execute(
                    "SELECT id FROM users WHERE username = ? COLLATE NOCASE",
                    (username,),
                ).fetchone():
                    raise ValueError(f"用户名已存在: {username}")
                try:
                    insert = self._conn.execute(
                        "INSERT INTO users (username, password_hash, is_admin) VALUES (?, ?, 0)",
                        (username, password_hash),
                    )
                except sqlite3.IntegrityError:
                    raise ValueError(f"用户名已存在: {username}") from None
                uid = insert.lastrowid
                self._insert_default_news_sources(uid)
                self._conn.execute(
                    "UPDATE register_codes SET used_by = ? WHERE code = ?",
                    (uid, code),
                )
                self._conn.commit()
                return uid
            except Exception:
                self._conn.rollback()
                raise

    def register_wechat_with_code(self, code: str, username: str, wechat_openid: str) -> int:
        """微信首次登录：原子消费邀请码并创建带 openid 的用户。"""
        code = code.strip().upper()
        wechat_openid = (wechat_openid or "").strip()
        if not wechat_openid:
            raise ValueError("微信登录态无效")
        with self._lock:
            try:
                self._conn.execute("BEGIN")
                existing = self._conn.execute(
                    "SELECT id FROM users WHERE wechat_openid = ?", (wechat_openid,)
                ).fetchone()
                if existing is not None:
                    raise ValueError("微信账号已存在")
                cur = self._conn.execute(
                    "UPDATE register_codes SET used_at = datetime('now') "
                    "WHERE code = ? AND used_by IS NULL AND revoked_at IS NULL "
                    "AND (expires_at IS NULL OR expires_at > datetime('now'))",
                    (code,),
                )
                if cur.rowcount == 0:
                    row = self._conn.execute(
                        "SELECT used_by, revoked_at, expires_at FROM register_codes WHERE code = ?",
                        (code,),
                    ).fetchone()
                    if row is None or row["used_by"] is not None:
                        raise ValueError("邀请码无效或已被使用")
                    if row["revoked_at"]:
                        raise ValueError("邀请码已作废，请向管理员索取新的")
                    raise ValueError("邀请码已过期，请向管理员索取新的")
                if self._conn.execute(
                    "SELECT id FROM users WHERE username = ? COLLATE NOCASE",
                    (username,),
                ).fetchone():
                    raise ValueError(f"用户名已存在: {username}")
                try:
                    insert = self._conn.execute(
                        "INSERT INTO users (username, password_hash, is_admin, wechat_openid) "
                        "VALUES (?, '', 0, ?)",
                        (username, wechat_openid),
                    )
                except sqlite3.IntegrityError:
                    raise ValueError("微信账号已存在") from None
                uid = insert.lastrowid
                self._insert_default_news_sources(uid)
                self._conn.execute(
                    "UPDATE register_codes SET used_by = ? WHERE code = ?",
                    (uid, code),
                )
                self._conn.commit()
                return uid
            except Exception:
                self._conn.rollback()
                raise

    # ---- Financial news ----
    def list_news_sources(
        self, include_archived: bool = False, *, exclude_internal: bool = False
    ) -> list[dict]:
        conds = [] if include_archived else ["archived_at IS NULL"]
        if exclude_internal:
            conds.append("internal = 0")
        sql = "SELECT * FROM news_sources"
        if conds:
            sql += " WHERE " + " AND ".join(conds)
        sql += " ORDER BY id"
        return self._rows(sql)

    def get_news_source(self, source_id: int) -> dict | None:
        rows = self._rows("SELECT * FROM news_sources WHERE id = ?", (source_id,))
        return rows[0] if rows else None

    def add_news_source(self, name: str, group_name: str = "") -> int:
        name = (name or "").strip()
        if not name or len(name) > 60:
            raise ValueError("媒体名称长度必须为 1-60 个字符")
        try:
            return self._execute(
                "INSERT INTO news_sources (slug, name, built_in, default_selected, group_name) "
                "VALUES (?, ?, 0, 0, ?)",
                (f"custom-{uuid.uuid4().hex}", name, (group_name or "").strip()[:40]),
            )
        except sqlite3.IntegrityError:
            raise ValueError("媒体名称已存在") from None

    def update_news_source(
        self,
        source_id: int,
        *,
        name: str | None = None,
        enabled: bool | None = None,
        group_name: str | None = None,
    ) -> dict | None:
        current = self.get_news_source(source_id)
        if current is None:
            return None
        sets: list[str] = []
        params: list[object] = []
        if name is not None:
            name = name.strip()
            if not name or len(name) > 60:
                raise ValueError("媒体名称长度必须为 1-60 个字符")
            sets.append("name = ?")
            params.append(name)
        if group_name is not None:
            sets.append("group_name = ?")
            params.append(group_name.strip()[:40])
        if enabled is not None:
            sets.append("enabled = ?")
            params.append(1 if enabled else 0)
        if not sets:
            return current
        sets.append("updated_at = datetime('now')")
        params.append(source_id)
        try:
            self._execute(
                f"UPDATE news_sources SET {', '.join(sets)} WHERE id = ?", params
            )
        except sqlite3.IntegrityError:
            raise ValueError("媒体名称已存在") from None
        return self.get_news_source(source_id)

    def set_news_source_archived(self, source_id: int, archived: bool) -> None:
        self._execute(
            "UPDATE news_sources SET archived_at = ?, updated_at = datetime('now') WHERE id = ?",
            (datetime.now(UTC).isoformat() if archived else None, source_id),
        )

    def delete_news_source(self, source_id: int) -> dict | None:
        """硬删除媒体并级联清除其文章、用户订阅与全部 Feed。"""
        with self._lock:
            try:
                self._conn.execute("BEGIN")
                rows = self._conn.execute(
                    "SELECT * FROM news_sources WHERE id = ?", (source_id,)
                ).fetchall()
                if not rows:
                    self._conn.rollback()
                    return None
                self._conn.execute(
                    "DELETE FROM news_article_reads WHERE article_id IN "
                    "(SELECT id FROM news_articles WHERE source_id = ?)",
                    (source_id,),
                )
                self._conn.execute(
                    "DELETE FROM news_articles WHERE source_id = ?", (source_id,)
                )
                self._conn.execute(
                    "DELETE FROM user_news_sources WHERE source_id = ?", (source_id,)
                )
                self._conn.execute(
                    "DELETE FROM news_feeds WHERE source_id = ?", (source_id,)
                )
                self._conn.execute(
                    "DELETE FROM news_sources WHERE id = ?", (source_id,)
                )
                self._conn.commit()
                return rows[0]
            except Exception:
                self._conn.rollback()
                raise

    def list_news_feeds(
        self, source_id: int | None = None, include_archived: bool = False
    ) -> list[dict]:
        conds: list[str] = []
        params: list[object] = []
        if source_id is not None:
            conds.append("source_id = ?")
            params.append(source_id)
        if not include_archived:
            conds.append("archived_at IS NULL")
        sql = "SELECT * FROM news_feeds"
        if conds:
            sql += " WHERE " + " AND ".join(conds)
        sql += " ORDER BY id"
        return self._rows(sql, params)

    def get_news_feed(self, feed_id: int) -> dict | None:
        rows = self._rows("SELECT * FROM news_feeds WHERE id = ?", (feed_id,))
        return rows[0] if rows else None

    def get_news_feed_by_normalized_url(self, normalized_url: str) -> dict | None:
        rows = self._rows(
            "SELECT * FROM news_feeds WHERE normalized_url = ?", (normalized_url,)
        )
        return rows[0] if rows else None

    def add_news_feed(
        self, source_id: int, name: str, url: str, normalized_url: str
    ) -> int:
        name, url, normalized_url = name.strip(), url.strip(), normalized_url.strip()
        if not name or len(name) > 80:
            raise ValueError("Feed 名称长度必须为 1-80 个字符")
        if not url or len(url) > 2048 or not normalized_url:
            raise ValueError("Feed URL 无效")
        try:
            return self._execute(
                "INSERT INTO news_feeds (source_id, name, url, normalized_url) "
                "VALUES (?, ?, ?, ?)",
                (source_id, name, url, normalized_url),
            )
        except sqlite3.IntegrityError as exc:
            if "normalized_url" in str(exc):
                raise ValueError("Feed URL 已存在") from None
            raise ValueError("该媒体下的 Feed 名称已存在") from None

    def get_or_create_internal_news_source(
        self, name: str, group_name: str = "", external_key: str = "", kind: str = "feed",
        platform: str = "",
    ) -> int:
        """按外部稳定键找（或建）一个内部媒体源：internal=1。

        一次性回填完成前，普通用户看不到；完成后新建的源默认勾给全部用户。

        external_key 是对端的来源 id（如 ``xincai-source-si35``）。**身份不能跟着显示名走**：
        管理员在后台改一次名，下次推送就会找不到、新建一个重复源，同一批文章挂两个媒体。
        找不到稳定键时才退回按名字匹配（老数据首次迁移用），并顺手把 slug 补上。
        """
        name = (name or "").strip()
        if not name or len(name) > 60:
            raise ValueError("媒体名称长度必须为 1-60 个字符")
        slug = (external_key or "").strip()[:80]

        row = None
        if slug:
            row = self._conn.execute(
                "SELECT id, internal FROM news_sources WHERE slug = ?", (slug,)
            ).fetchone()
        if row is None:
            by_name = self._conn.execute(
                "SELECT id, internal FROM news_sources WHERE name = ? COLLATE NOCASE", (name,)
            ).fetchone()
            if by_name is not None:
                if not int(by_name["internal"] or 0):
                    # 名字被公开源占用：报错而不是复用，否则会把公开源变成只有管理员能看的
                    raise ValueError(f"媒体名称已被公开源占用：{name}")
                row = by_name
                if slug:
                    self._execute(
                        "UPDATE news_sources SET slug = ?, updated_at = datetime('now') WHERE id = ?",
                        (slug, row["id"]),
                    )
        kind = "magazine" if kind == "magazine" else "feed"
        platform = platform if platform in ("caixin", "ft") else ""
        grouped = (_publication_group(name) or (group_name or "")).strip()[:40]
        if row is not None:
            source_id = int(row["id"])
            current = self.get_news_source(source_id) or {}
            if kind == "magazine" and (current.get("kind") or "feed") != "magazine":
                self._execute(
                    "UPDATE news_sources SET kind = 'magazine', updated_at = datetime('now') WHERE id = ?",
                    (source_id,),
                )
            if grouped and (current.get("group_name") or "") in ("", "心裁"):
                self._execute(
                    "UPDATE news_sources SET group_name = ?, updated_at = datetime('now') WHERE id = ?",
                    (grouped, source_id),
                )
            # 空值不覆盖：旧推送没有这个字段，不能把已经记上的角标擦掉。
            if platform and (current.get("platform") or "") != platform:
                self._execute(
                    "UPDATE news_sources SET platform = ?, updated_at = datetime('now') WHERE id = ?",
                    (platform, source_id),
                )
            return source_id
        source_id = self._execute(
            "INSERT INTO news_sources (slug, name, built_in, default_selected, group_name, internal, kind, platform) "
            "VALUES (?, ?, 0, 1, ?, 1, ?, ?)",
            (slug or f"internal-{uuid.uuid4().hex}", name, grouped, kind, platform),
        )
        self._grant_new_source_to_users(source_id)
        return source_id

    def _grant_new_source_to_users(self, source_id: int) -> None:
        if self.get_setting("news_select_new_sources_v1") != "1":
            return
        self._execute(
            "INSERT OR IGNORE INTO user_news_sources (user_id, source_id) "
            "SELECT id, ? FROM users",
            (source_id,),
        )

    def backfill_new_news_sources(self, now: datetime | None = None) -> int:
        """把已有的新内部源勾给全部用户。只跑一次。"""
        del now
        if self.get_setting("news_select_new_sources_v1") == "1":
            return 0
        with self._lock:
            self._conn.execute("BEGIN")
            try:
                cur = self._conn.execute(
                    "INSERT OR IGNORE INTO user_news_sources (user_id, source_id) "
                    "SELECT u.id, s.id FROM users u JOIN news_sources s "
                    "WHERE s.archived_at IS NULL AND s.enabled = 1 AND s.internal = 1"
                )
                self._conn.execute(
                    "UPDATE news_sources SET default_selected = 1 "
                    "WHERE internal = 1 AND enabled = 1 AND archived_at IS NULL"
                )
                self._conn.execute(
                    "INSERT INTO settings (key, value) VALUES ('news_select_new_sources_v1', '1') "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value"
                )
                self._conn.commit()
                return int(cur.rowcount)
            except Exception:
                self._conn.rollback()
                raise

    def get_or_create_internal_news_feed(self, source_id: int, name: str = "推送") -> int:
        """内部源的占位 feed：只为满足 news_articles.feed_id 的外键。

        enabled=0 —— list_due_news_feeds 只挑 enabled=1，所以它永远不会被轮询。
        """
        row = self._conn.execute(
            "SELECT id FROM news_feeds WHERE source_id = ? AND name = ?", (source_id, name)
        ).fetchone()
        if row is not None:
            return int(row["id"])
        return self._execute(
            "INSERT INTO news_feeds (source_id, name, url, normalized_url, enabled) "
            "VALUES (?, ?, '', ?, 0)",
            (source_id, name, f"internal://{source_id}/{uuid.uuid4().hex[:12]}"),
        )

    def update_news_feed(
        self,
        feed_id: int,
        *,
        name: str | None = None,
        url: str | None = None,
        normalized_url: str | None = None,
        enabled: bool | None = None,
    ) -> dict | None:
        current = self.get_news_feed(feed_id)
        if current is None:
            return None
        next_name = current["name"] if name is None else name.strip()
        next_url = current["url"] if url is None else url.strip()
        next_normalized = (
            current["normalized_url"] if normalized_url is None else normalized_url.strip()
        )
        if not next_name or len(next_name) > 80:
            raise ValueError("Feed 名称长度必须为 1-80 个字符")
        if not next_url or len(next_url) > 2048 or not next_normalized:
            raise ValueError("Feed URL 无效")
        url_changed = (
            next_url != current["url"] or next_normalized != current["normalized_url"]
        )
        sets = ["name = ?", "url = ?", "normalized_url = ?"]
        params: list[object] = [next_name, next_url, next_normalized]
        if enabled is not None:
            sets.append("enabled = ?")
            params.append(1 if enabled else 0)
        if url_changed:
            sets.extend([
                "etag = ''", "last_modified = ''", "last_attempt_at = NULL",
                "last_success_at = NULL", "last_error_code = ''",
                "last_error_detail = ''", "consecutive_failures = 0",
            ])
        sets.append("updated_at = datetime('now')")
        params.append(feed_id)
        try:
            self._execute(
                f"UPDATE news_feeds SET {', '.join(sets)} WHERE id = ?", params
            )
        except sqlite3.IntegrityError as exc:
            if "normalized_url" in str(exc):
                raise ValueError("Feed URL 已存在") from None
            raise ValueError("该媒体下的 Feed 名称已存在") from None
        return self.get_news_feed(feed_id)

    def set_news_feed_archived(self, feed_id: int, archived: bool) -> None:
        self._execute(
            "UPDATE news_feeds SET archived_at = ?, updated_at = datetime('now') WHERE id = ?",
            (datetime.now(UTC).isoformat() if archived else None, feed_id),
        )

    def delete_news_feed(self, feed_id: int) -> dict | None:
        """硬删除 Feed 并级联清除它抓取的全部文章。"""
        with self._lock:
            try:
                self._conn.execute("BEGIN")
                rows = self._conn.execute(
                    "SELECT * FROM news_feeds WHERE id = ?", (feed_id,)
                ).fetchall()
                if not rows:
                    self._conn.rollback()
                    return None
                self._conn.execute(
                    "DELETE FROM news_article_reads WHERE article_id IN "
                    "(SELECT id FROM news_articles WHERE feed_id = ?)",
                    (feed_id,),
                )
                self._conn.execute(
                    "DELETE FROM news_articles WHERE feed_id = ?", (feed_id,)
                )
                self._conn.execute("DELETE FROM news_feeds WHERE id = ?", (feed_id,))
                self._conn.commit()
                return rows[0]
            except Exception:
                self._conn.rollback()
                raise

    def list_user_news_source_ids(
        self, user_id: int, include_archived: bool = False
    ) -> list[int]:
        sql = (
            "SELECT u.source_id FROM user_news_sources u "
            "JOIN news_sources s ON s.id = u.source_id WHERE u.user_id = ?"
        )
        params: list[object] = [user_id]
        if not include_archived:
            sql += " AND s.archived_at IS NULL"
        sql += " ORDER BY u.source_id"
        return [row["source_id"] for row in self._rows(sql, params)]

    def set_user_news_sources(self, user_id: int, source_ids: list[int]) -> None:
        ids = list(dict.fromkeys(int(source_id) for source_id in source_ids))
        if ids:
            placeholders = ",".join("?" * len(ids))
            rows = self._rows(
                f"SELECT id FROM news_sources WHERE archived_at IS NULL AND id IN ({placeholders})",
                ids,
            )
            if {row["id"] for row in rows} != set(ids):
                raise ValueError("来源不存在或已归档")
        with self._lock:
            try:
                self._conn.execute("BEGIN")
                self._conn.execute(
                    "DELETE FROM user_news_sources WHERE user_id = ?", (user_id,)
                )
                for source_id in ids:
                    self._conn.execute(
                        "INSERT INTO user_news_sources (user_id, source_id) VALUES (?, ?)",
                        (user_id, source_id),
                    )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    def list_due_news_feeds(self, before_iso: str) -> list[dict]:
        return self._rows(
            "SELECT f.*, s.name AS source_name, s.enabled AS source_enabled "
            "FROM news_feeds f JOIN news_sources s ON s.id = f.source_id "
            "WHERE f.enabled = 1 AND f.archived_at IS NULL "
            "AND s.enabled = 1 AND s.archived_at IS NULL "
            "AND (f.last_attempt_at IS NULL OR f.last_attempt_at < ?) ORDER BY f.id",
            (before_iso,),
        )

    def mark_news_feed_attempt(self, feed_id: int, attempted_at: str) -> None:
        self._execute(
            "UPDATE news_feeds SET last_attempt_at = ?, updated_at = datetime('now') WHERE id = ?",
            (attempted_at, feed_id),
        )

    def mark_news_feed_success(
        self,
        feed_id: int,
        *,
        etag: str,
        last_modified: str,
        succeeded_at: str,
    ) -> None:
        self._execute(
            "UPDATE news_feeds SET etag = ?, last_modified = ?, last_success_at = ?, "
            "last_error_code = '', last_error_detail = '', consecutive_failures = 0, "
            "updated_at = datetime('now') WHERE id = ?",
            (etag or "", last_modified or "", succeeded_at, feed_id),
        )

    def mark_news_feed_failure(
        self, feed_id: int, code: str, detail: str, attempted_at: str
    ) -> None:
        self._execute(
            "UPDATE news_feeds SET last_error_code = ?, last_error_detail = ?, "
            "consecutive_failures = consecutive_failures + 1, last_attempt_at = ?, "
            "updated_at = datetime('now') WHERE id = ?",
            (code, detail[:300], attempted_at, feed_id),
        )

    def upsert_news_article(self, article: dict) -> int:
        images = article.get("images", [])
        if not isinstance(images, list):
            images = []
        values = (
            article["source_id"], article["feed_id"], article["external_id"],
            article["title"], article["url"], article.get("author", ""),
            article.get("summary", ""), article.get("content_html", ""),
            json.dumps(images, ensure_ascii=False),
            json.dumps(article.get("topics") or [], ensure_ascii=False),
            article["published_at"],
            article["fetched_at"], article.get("content_hash", ""),
            article.get("issue_key") or "",
            article.get("issue_label") or "",
            article.get("issue_title") or "",
            article.get("issue_cover") or "",
            article.get("section") or "",
            int(article.get("toc_order") or 0),
        )
        with self._lock:
            try:
                self._conn.execute(
                    "INSERT INTO news_articles "
                    "(source_id, feed_id, external_id, title, url, author, summary, "
                    "content_html, images, topics, published_at, fetched_at, content_hash, "
                    "issue_key, issue_label, issue_title, issue_cover, section, toc_order) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(source_id, external_id) DO UPDATE SET "
                    "feed_id = excluded.feed_id, title = excluded.title, url = excluded.url, "
                    "author = excluded.author, summary = excluded.summary, "
                    "content_html = excluded.content_html, images = excluded.images, "
                    "topics = excluded.topics, "
                    "published_at = excluded.published_at, fetched_at = excluded.fetched_at, "
                    "issue_key = excluded.issue_key, issue_label = excluded.issue_label, "
                    "issue_title = excluded.issue_title, issue_cover = excluded.issue_cover, "
                    "section = excluded.section, toc_order = excluded.toc_order, "
                    "content_hash = excluded.content_hash",
                    values,
                )
                row = self._conn.execute(
                    "SELECT id FROM news_articles WHERE source_id = ? AND external_id = ?",
                    (article["source_id"], article["external_id"]),
                ).fetchone()
                self._conn.commit()
                return row["id"]
            except Exception:
                self._conn.rollback()
                raise

    def upsert_news_articles_batch(self, articles: list[dict]) -> int:
        """一个 Feed 一次事务批量入库；返回入库篇数。"""
        if not articles:
            return 0
        rows = []
        for article in articles:
            images = article.get("images", [])
            if not isinstance(images, list):
                images = []
            rows.append((
                article["source_id"], article["feed_id"], article["external_id"],
                article["title"], article["url"], article.get("author", ""),
                article.get("summary", ""), article.get("content_html", ""),
                json.dumps(images, ensure_ascii=False),
                json.dumps(article.get("topics") or [], ensure_ascii=False),
                article["published_at"],
                article["fetched_at"], article.get("content_hash", ""),
                article.get("issue_key") or "",
                article.get("issue_label") or "",
                article.get("issue_title") or "",
                article.get("issue_cover") or "",
                article.get("section") or "",
                int(article.get("toc_order") or 0),
            ))
        with self._lock:
            try:
                self._conn.execute("BEGIN")
                self._conn.executemany(
                    "INSERT INTO news_articles "
                    "(source_id, feed_id, external_id, title, url, author, summary, "
                    "content_html, images, topics, published_at, fetched_at, content_hash, "
                    "issue_key, issue_label, issue_title, issue_cover, section, toc_order) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(source_id, external_id) DO UPDATE SET "
                    "feed_id = excluded.feed_id, title = excluded.title, url = excluded.url, "
                    "author = excluded.author, summary = excluded.summary, "
                    "content_html = excluded.content_html, images = excluded.images, "
                    "topics = excluded.topics, "
                    "published_at = excluded.published_at, fetched_at = excluded.fetched_at, "
                    "issue_key = excluded.issue_key, issue_label = excluded.issue_label, "
                    "issue_title = excluded.issue_title, issue_cover = excluded.issue_cover, "
                    "section = excluded.section, toc_order = excluded.toc_order, "
                    "content_hash = excluded.content_hash",
                    rows,
                )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
        return len(rows)

    def backfill_news_topics(self, classify) -> int:
        """给存量文章补主题标签；classify(title, summary) -> list[str]。"""
        rows = self._rows(
            "SELECT id, title, summary FROM news_articles WHERE topics = '[]'"
        )
        updated = 0
        for row in rows:
            topics = classify(row["title"], row["summary"])
            if topics:
                self._execute(
                    "UPDATE news_articles SET topics = ? WHERE id = ?",
                    (json.dumps(topics, ensure_ascii=False), row["id"]),
                )
                updated += 1
        return updated

    def delete_news_article(self, article_id: int) -> bool:
        with self._lock:
            self._conn.execute(
                "DELETE FROM news_article_reads WHERE article_id = ?", (article_id,)
            )
            cur = self._conn.execute(
                "DELETE FROM news_articles WHERE id = ?", (article_id,)
            )
            self._conn.commit()
            return cur.rowcount > 0

    def list_admin_news_articles(
        self,
        *,
        source_id: int | None = None,
        q: str = "",
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict]:
        conds: list[str] = []
        params: list[object] = []
        if source_id is not None:
            conds.append("a.source_id = ?")
            params.append(source_id)
        if (q or "").strip():
            conds.append("a.title LIKE ?")
            params.append(f"%{q.strip()}%")
        where = f"WHERE {' AND '.join(conds)}" if conds else ""
        params.extend([max(1, min(int(limit), 200)), max(0, int(offset))])
        return self._rows(
            "SELECT a.id, a.title, a.published_at, a.source_id, a.feed_id, "
            "s.name AS source_name, f.name AS feed_name "
            "FROM news_articles a "
            "JOIN news_sources s ON s.id = a.source_id "
            "JOIN news_feeds f ON f.id = a.feed_id "
            f"{where} ORDER BY a.published_at DESC, a.id DESC LIMIT ? OFFSET ?",
            params,
        )

    @staticmethod
    def _normalize_news_article(row: dict) -> dict:
        raw_images = row.get("images")
        try:
            images = json.loads(raw_images) if isinstance(raw_images, str) else raw_images
        except (TypeError, ValueError):
            images = []
        row["images"] = images if isinstance(images, list) else []
        # 列表查询用 SQL 别名预计算 has_image（不拖 images 列），此处不覆盖
        if "has_image" not in row:
            row["has_image"] = bool(row["images"])
        raw_topics = row.get("topics")
        try:
            topics = json.loads(raw_topics) if isinstance(raw_topics, str) else raw_topics
        except (TypeError, ValueError):
            topics = []
        row["topics"] = topics if isinstance(topics, list) else []
        return row

    def delete_news_articles_older_than(self, days: int) -> int:
        if days <= 0:
            return 0
        cutoff = (datetime.now(UTC) - timedelta(days=days)).isoformat()
        with self._lock:
            self._conn.execute(
                "DELETE FROM news_article_reads WHERE article_id IN "
                "(SELECT id FROM news_articles WHERE published_at < ?)",
                (cutoff,),
            )
            cur = self._conn.execute(
                "DELETE FROM news_articles WHERE published_at < ?", (cutoff,)
            )
            self._conn.commit()
            return cur.rowcount

    _NEWS_UNREAD_SQL = (
        "a.published_at > COALESCE("
        "(SELECT news_last_seen_at FROM users WHERE id = ?), '') "
        "AND NOT EXISTS (SELECT 1 FROM news_article_reads r "
        "WHERE r.user_id = ? AND r.article_id = a.id)"
    )

    def _news_article_filter(
        self, user_id: int, source_id: int | None, q: str, *, unread: bool = False,
        topic: str = "", exclude_internal: bool = False,
        after: tuple[str, int] | None = None,
    ) -> tuple[str, list[object]]:
        """source_id 给定时按源浏览（源未归档即可读），否则全部未归档源全局混排
        （财经资讯口径：不按用户订阅圈过滤；停用源留在流里供浏览）。

        unread：published_at 晚于 news_last_seen_at 且无 news_article_reads。
        topic 匹配 topics JSON 数组里的标签值（带引号防子串误配）。
        exclude_internal：把 webhook 推入的内部源整体排除（普通用户视角）。
        """
        conds = [
            "s.id = a.source_id",
            "s.archived_at IS NULL",
        ]
        if exclude_internal:
            conds.append("s.internal = 0")
        params: list[object] = []
        if source_id is not None:
            conds.append("a.source_id = ?")
            params.append(source_id)
        if unread:
            conds.append(self._NEWS_UNREAD_SQL)
            params.extend([user_id, user_id])
        if topic:
            conds.append("a.topics LIKE ?")
            params.append(f'%"{topic}"%')
        if q:
            conds.append("(a.title LIKE ? OR a.summary LIKE ?)")
            like = f"%{q}%"
            params.extend([like, like])
        if after:
            conds.append("(a.published_at > ? OR (a.published_at = ? AND a.id > ?))")
            params.extend([after[0], after[0], int(after[1])])
        return " AND ".join(conds), params

    def list_news_articles(
        self,
        user_id: int,
        *,
        source_id: int | None,
        q: str,
        limit: int | None,
        offset: int,
        unread: bool = False,
        topic: str = "",
        exclude_internal: bool = False,
        after: tuple[str, int] | None = None,
    ) -> list[dict]:
        where, params = self._news_article_filter(
            user_id, source_id, (q or "").strip(), unread=unread, topic=topic,
            exclude_internal=exclude_internal, after=after,
        )
        # hmf 口径：无订阅圈 JOIN（全局混排），SELECT 占位符仅 2 个 user_id
        params = [user_id, user_id, *params]
        paging = ""
        if limit is not None:
            params.extend([max(1, min(int(limit), 100)), max(0, int(offset))])
            paging = " LIMIT ? OFFSET ?"
        rows = self._rows(
            "SELECT a.id, a.title, a.url, a.author, a.summary, a.published_at, "
            "a.source_id, a.topics, s.name AS source_name, s.slug AS source_slug, "
            "s.platform AS source_platform, s.enabled AS source_enabled, "
            "(a.images IS NOT NULL AND a.images != '[]' AND a.images != '') AS has_image, "
            "CASE WHEN a.published_at <= COALESCE("
            "(SELECT news_last_seen_at FROM users WHERE id = ?), '') "
            "OR EXISTS (SELECT 1 FROM news_article_reads r "
            "WHERE r.user_id = ? AND r.article_id = a.id) "
            "THEN 1 ELSE 0 END AS is_read "
            "FROM news_articles a "
            "JOIN news_sources s ON s.id = a.source_id "
            f"WHERE {where} ORDER BY a.published_at DESC, a.id DESC{paging}",
            params,
        )
        result = []
        for row in rows:
            article = self._normalize_news_article(dict(row))
            article["is_read"] = bool(article["is_read"])
            result.append(article)
        return result

    def count_news_articles_for_source(self, source_id: int) -> int:
        rows = self._rows(
            "SELECT COUNT(*) AS n FROM news_articles WHERE source_id = ?", (source_id,)
        )
        return _to_int(rows[0]["n"]) if rows else 0

    def count_news_articles(
        self, user_id: int, *, source_id: int | None, q: str, unread: bool = False,
        topic: str = "", exclude_internal: bool = False,
    ) -> int:
        where, params = self._news_article_filter(
            user_id, source_id, (q or "").strip(), unread=unread, topic=topic,
            exclude_internal=exclude_internal,
        )
        rows = self._rows(
            "SELECT COUNT(*) AS n FROM news_articles a "
            "JOIN news_sources s ON s.id = a.source_id "
            f"WHERE {where}",
            params,
        )
        return _to_int(rows[0]["n"]) if rows else 0

    def unread_news_count(self, user_id: int) -> int:
        """全局未读文章总数（未归档源，含停用源）；水位线之后且无单篇已读记录。"""
        rows = self._rows(
            "SELECT COUNT(*) AS n FROM news_articles a "
            "JOIN news_sources s ON s.id = a.source_id "
            "WHERE s.archived_at IS NULL "
            "AND " + self._NEWS_UNREAD_SQL,
            (user_id, user_id),
        )
        return _to_int(rows[0]["n"]) if rows else 0

    def unread_news_counts_by_source(self, user_id: int) -> dict[int, int]:
        rows = self._rows(
            "SELECT a.source_id, COUNT(*) AS n FROM news_articles a "
            "JOIN news_sources s ON s.id = a.source_id "
            "WHERE s.archived_at IS NULL AND " + self._NEWS_UNREAD_SQL +
            " GROUP BY a.source_id",
            (user_id, user_id),
        )
        return {int(row["source_id"]): int(row["n"]) for row in rows}

    def list_magazine_issues(self, user_id: int, source_id: int) -> list[dict]:
        """一期一条：封面、栏目目录、已读进度。周刊不走时间线。"""
        rows = self._rows(
            "SELECT a.id, a.title, a.author, a.issue_key, a.issue_label, a.issue_title, "
            "a.issue_cover, a.section, a.published_at, a.toc_order, "
            "CASE WHEN a.published_at <= COALESCE("
            "(SELECT news_last_seen_at FROM users WHERE id = ?), '') "
            "OR EXISTS (SELECT 1 FROM news_article_reads r "
            "WHERE r.user_id = ? AND r.article_id = a.id) "
            "THEN 1 ELSE 0 END AS is_read "
            "FROM news_articles a "
            "JOIN news_sources s ON s.id = a.source_id "
            "WHERE a.source_id = ? AND s.archived_at IS NULL AND s.enabled = 1 "
            "AND a.issue_key != '' "
            "ORDER BY a.published_at DESC, a.toc_order ASC, a.id ASC",
            (user_id, user_id, source_id),
        )
        issues: dict[str, dict] = {}
        order: list[str] = []
        for row in rows:
            key = row["issue_key"]
            issue = issues.get(key)
            if issue is None:
                issue = {
                    "issue_key": key,
                    "label": row["issue_label"] or key,
                    "title": row["issue_title"] or "",
                    "cover": row["issue_cover"] or "",
                    "published_at": row["published_at"],
                    "articles": [],
                }
                issues[key] = issue
                order.append(key)
            if row["issue_cover"] and not issue["cover"]:
                issue["cover"] = row["issue_cover"]
            if row["issue_title"] and not issue["title"]:
                issue["title"] = row["issue_title"]
            issue["articles"].append({
                "id": row["id"],
                "title": row["title"],
                "author": row["author"] or "",
                "section": row["section"] or "正文",
                "is_read": bool(row["is_read"]),
            })
        return [issues[key] for key in order]

    _NEWS_ARTICLE_VISIBLE = (
        "SELECT a.*, s.name AS source_name, s.slug AS source_slug, "
        "s.platform AS source_platform, s.enabled AS source_enabled, s.kind AS source_kind "
        "FROM news_articles a "
        "JOIN news_sources s ON s.id = a.source_id "
        "WHERE s.archived_at IS NULL"
    )

    def get_news_article(
        self, article_id: int, user_id: int | None = None, *, exclude_internal: bool = False
    ) -> dict | None:
        sql = self._NEWS_ARTICLE_VISIBLE + " AND a.id = ?"
        params: list[object] = [article_id]
        if user_id is not None:
            # 全局混排口径：订阅圈外可读启用源（浏览模式），归档源仅历史订阅者不可见
            sql += " AND (s.enabled = 1 OR EXISTS (" \
                "SELECT 1 FROM user_news_sources u WHERE u.user_id = ? AND u.source_id = a.source_id))"
            params.append(user_id)
        # article_id 是自增的、可枚举，不挡住就等于把内部源的文章公开出去
        if exclude_internal:
            sql += " AND s.internal = 0"
        rows = self._rows(sql, params)
        return self._normalize_news_article(rows[0]) if rows else None

    def get_next_news_article(
        self, article: dict, user_id: int
    ) -> int | None:
        """阅读顺序中的下一篇（同排序规则下的后一行）。"""
        return self._adjacent_news_article(article, user_id, newer=False)

    def get_prev_news_article(
        self, article: dict, user_id: int
    ) -> int | None:
        """阅读顺序中的上一篇（同排序规则下的前一行）。"""
        return self._adjacent_news_article(article, user_id, newer=True)

    def _adjacent_news_article(
        self, article: dict, user_id: int, *, newer: bool
    ) -> int | None:
        magazine = article.get("source_kind") == "magazine" and article.get("issue_key")
        if magazine:
            if newer:
                boundary = " AND (a.toc_order < ? OR (a.toc_order = ? AND a.id < ?)) "
                order = "ORDER BY a.toc_order DESC, a.id DESC LIMIT 1"
            else:
                boundary = " AND (a.toc_order > ? OR (a.toc_order = ? AND a.id > ?)) "
                order = "ORDER BY a.toc_order ASC, a.id ASC LIMIT 1"
            scope = "AND a.source_id = ? AND a.issue_key = ? "
            params: list[object] = [
                int(article.get("toc_order") or 0), int(article.get("toc_order") or 0),
                article["id"], article["source_id"], article["issue_key"], user_id,
            ]
        else:
            if newer:
                boundary = (
                    " AND (a.published_at > ? OR (a.published_at = ? AND a.id > ?)) "
                )
                order = "ORDER BY a.published_at ASC, a.id ASC LIMIT 1"
            else:
                boundary = (
                    " AND (a.published_at < ? OR (a.published_at = ? AND a.id < ?)) "
                )
                order = "ORDER BY a.published_at DESC, a.id DESC LIMIT 1"
            scope = "AND COALESCE(s.kind, 'feed') != 'magazine' "
            params = [article["published_at"], article["published_at"], article["id"], user_id]
        sql = (
            self._NEWS_ARTICLE_VISIBLE
            + boundary
            + scope
            # hmf 口径：启用源人人可读，停用源仅历史订阅者可读（与列表可见性一致）
            + "AND (s.enabled = 1 OR EXISTS ("
            + "SELECT 1 FROM user_news_sources u WHERE u.user_id = ? AND u.source_id = a.source_id)) "
            + order
        )
        rows = self._rows(sql, params)
        return rows[0]["id"] if rows else None

    def advance_news_seen(self, user_id: int, view_started_at: str) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "UPDATE users SET news_last_seen_at = ? WHERE id = ? "
                "AND (news_last_seen_at IS NULL OR news_last_seen_at < ?)",
                (view_started_at, user_id, view_started_at),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def mark_news_article_read(self, user_id: int, article_id: int) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO news_article_reads (user_id, article_id, read_at) "
                "VALUES (?, ?, ?)",
                (user_id, article_id, datetime.now(UTC).isoformat()),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def restore_news_seen(
        self, user_id: int, expected_seen_at: str, previous_seen_at: str | None
    ) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "UPDATE users SET news_last_seen_at = ? "
                "WHERE id = ? AND news_last_seen_at = ?",
                (previous_seen_at, user_id, expected_seen_at),
            )
            self._conn.commit()
            return cur.rowcount > 0

    # 内部源超过这么久没有新内容就认为推送停了（推送端是每 30 分钟一轮）
    _INTERNAL_FRESH_HOURS = 6

    def news_source_statuses(self) -> list[dict]:
        statuses = []
        for source in self.list_news_sources():
            source_id = source["id"]
            # 心裁源走 webhook 到达时间判活，占位 feed 的 enabled 不可信
            if int(source.get("internal") or 0):
                statuses.append(self._internal_source_status(source))
                continue
            feeds = self.list_news_feeds(source_id)
            enabled_feeds = [feed for feed in feeds if feed["enabled"]]
            successes = [feed["last_success_at"] for feed in enabled_feeds if feed["last_success_at"]]
            if not source["enabled"] or not enabled_feeds:
                code = "paused"
            elif any(feed["consecutive_failures"] > 0 and not feed["last_success_at"] for feed in enabled_feeds):
                code = "unavailable"
            elif any(feed["consecutive_failures"] > 0 for feed in enabled_feeds):
                code = "delayed"
            else:
                code = "ok"
            statuses.append({
                "id": source_id,
                "code": code,
                "last_success_at": max(successes) if successes else None,
            })
        return statuses

    def _internal_source_status(self, source: dict) -> dict:
        """内部源的占位 feed 不参与轮询，但它的 last_success_at 会被 webhook 更新成到达时间。

        按 feed 的 enabled 判会让它永远显示「已暂停」，这里只看那个时间戳。
        不拿文章时间判是刻意的：栏目当天没更新 ≠ 推送链路断了。
        """
        feeds = self.list_news_feeds(source["id"])
        last = max((f["last_success_at"] for f in feeds if f["last_success_at"]), default=None)
        fresh = False
        if last:
            try:
                fresh = (
                    datetime.now(UTC) - datetime.fromisoformat(last)
                ) < timedelta(hours=self._INTERNAL_FRESH_HOURS)
            except (TypeError, ValueError):
                fresh = False
        return {
            "id": source["id"],
            "code": "ok" if (source["enabled"] and fresh) else "paused",
            "last_success_at": last,
        }

    # ---- Subscription ----
    def add_subscription(self, user_id: int, kol_id: int, type: str = "post") -> bool:
        try:
            self._execute(
                "INSERT INTO subscriptions (user_id, kol_id, type) VALUES (?, ?, ?)",
                (user_id, kol_id, type),
            )
            return True
        except sqlite3.IntegrityError:
            return False

    def update_subscription_type(self, user_id: int, kol_id: int, type: str) -> bool:
        """切换订阅类型：post / reply / both。"""
        if type not in ("post", "reply", "both"):
            raise ValueError(f"无效的订阅类型: {type}")
        with self._lock:
            cur = self._conn.execute(
                "UPDATE subscriptions SET type = ? WHERE user_id = ? AND kol_id = ?",
                (type, user_id, kol_id),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def remove_subscription(self, user_id: int, kol_id: int) -> None:
        self._execute(
            "DELETE FROM subscriptions WHERE user_id = ? AND kol_id = ?",
            (user_id, kol_id),
        )

    def list_subscriptions(self, user_id: int) -> list[dict]:
        rows = self._rows(
            "SELECT k.*, s.type AS subscribe_type, s.favorite AS favorite, "
            "s.secondary AS sub_secondary, s.hide_images AS hide_images, "
            "c.name AS category_name, "
            "s.created_at AS subscribed_at "
            "FROM subscriptions s JOIN kols k ON k.id = s.kol_id "
            "LEFT JOIN categories c ON c.id = k.category_id "
            "WHERE s.user_id = ? ORDER BY s.id",
            (user_id,),
        )
        # kols 表也有 secondary（全局次要）列，k.* 会与之同名冲突且 dict(row) 取到全局值；
        # 用别名带回个人次要（覆盖全局列）
        for r in rows:
            r["secondary"] = r.pop("sub_secondary")
            _strip_webhook_fields(r)
        return rows

    def count_subscriptions(self, user_id: int) -> int:
        rows = self._rows(
            "SELECT COUNT(*) AS n FROM subscriptions WHERE user_id = ?", (user_id,)
        )
        return rows[0]["n"]

    def dashboard_stats(self) -> dict:
        """业务数据看板聚合：用户/订阅/帖子/推送/数据源健康（近 N 天窗口用 UTC）。"""
        def scalar(sql: str, *params) -> int:
            return _to_int((self._rows(sql, params) or [{}])[0].get("v"))

        users = {
            "total": scalar("SELECT COUNT(*) AS v FROM users"),
            "admins": scalar("SELECT COUNT(*) AS v FROM users WHERE is_admin = 1"),
            "bound": scalar(
                "SELECT COUNT(*) AS v FROM users WHERE " + _user_has_channel_sql("users")
            ),
            "new_7d": scalar(
                "SELECT COUNT(*) AS v FROM users WHERE created_at >= datetime('now', '-7 days')"
            ),
        }
        subs_total = scalar("SELECT COUNT(*) AS v FROM subscriptions")
        subscriptions = {
            "total": subs_total,
            "favorite": scalar("SELECT COUNT(*) AS v FROM subscriptions WHERE favorite = 1"),
            "avg_per_user": round(subs_total / users["total"], 1) if users["total"] else 0,
        }
        posts = {
            "total": scalar("SELECT COUNT(*) AS v FROM posts"),
            "today": scalar(
                "SELECT COUNT(*) AS v FROM posts WHERE fetched_at >= datetime('now', '-24 hours')"
            ),
            "last_7d": scalar(
                "SELECT COUNT(*) AS v FROM posts WHERE fetched_at >= datetime('now', '-7 days')"
            ),
            "by_platform": {
                r["platform"]: _to_int(r["c"])
                for r in self._rows(
                    "SELECT platform, COUNT(*) AS c FROM posts GROUP BY platform ORDER BY c DESC"
                )
            },
        }
        push_ok = scalar(
            "SELECT COUNT(*) AS v FROM push_logs WHERE status = 'success' "
            "AND created_at >= datetime('now', '-7 days')"
        )
        push_total = scalar(
            "SELECT COUNT(*) AS v FROM push_logs WHERE created_at >= datetime('now', '-7 days')"
        )
        pushes = {
            "total_7d": push_total,
            "ok_7d": push_ok,
            "fail_7d": push_total - push_ok,
            # 无推送时置 None，前端显示 "—"，避免误导性的绿色 100%
            "success_rate": round(push_ok / push_total * 100, 1) if push_total else None,
            "today": scalar(
                "SELECT COUNT(*) AS v FROM push_logs WHERE created_at >= datetime('now', '-24 hours')"
            ),
            "by_channel": {
                r["channel"]: {"total": _to_int(r["c"]), "ok": _to_int(r["ok"])}
                for r in self._rows(
                    "SELECT channel, COUNT(*) AS c, "
                    "SUM(CASE WHEN status = 'success' THEN 1 ELSE 0 END) AS ok "
                    "FROM push_logs WHERE created_at >= datetime('now', '-7 days') "
                    "GROUP BY channel ORDER BY c DESC"
                )
            },
            "trend_14d": [
                {"date": r["d"], "pushed": _to_int(r["c"]), "ok": _to_int(r["ok"])}
                for r in self._rows(
                    # 按本地时间分桶显示，与看板事件流一致；窗口边界与其他统计统一用 UTC
                    "SELECT strftime('%Y-%m-%d', created_at, 'localtime') AS d, COUNT(*) AS c, "
                    "SUM(CASE WHEN status = 'success' THEN 1 ELSE 0 END) AS ok "
                    "FROM push_logs WHERE created_at >= datetime('now', '-13 days') "
                    "GROUP BY d ORDER BY d"
                )
            ],
        }
        sources_fail_24h = {
            r["platform"]: _to_int(r["c"])
            for r in self._rows(
                "SELECT platform, COUNT(*) AS c FROM source_events "
                "WHERE status != 'ok' AND created_at >= datetime('now', '-24 hours') "
                "GROUP BY platform"
            )
        }
        return {
            "users": users,
            "subscriptions": subscriptions,
            "posts": posts,
            "pushes": pushes,
            "sources_fail_24h": sources_fail_24h,
        }

    def subscribed_kol_ids(self, user_id: int) -> set[int]:
        rows = self._rows("SELECT kol_id FROM subscriptions WHERE user_id = ?", (user_id,))
        return {row["kol_id"] for row in rows}

    def kol_ids_with_subscribers(self) -> set[int]:
        """当前有任何订阅关系的大V id 集合（含关闭通知的订阅者）。

        抓取调度用它跳过无人订阅的大V——没有订阅者就没有推送/阅读对象，
        不值得每轮白耗抓取配额。
        """
        rows = self._rows("SELECT DISTINCT kol_id FROM subscriptions")
        return {row["kol_id"] for row in rows}

    def readable_subscribed_kol_ids(self, user_id: int, is_admin: bool = False) -> set[int]:
        """用户可读的已订阅大V集合：订阅集合 ∩ 可见集合（公开 + ACL 私有大V）。

        内容读取（动态/每日精选）统一走该集合，权限判断必须在后端完成；
        管理员保留对已订阅私有大V的管理访问语义，不做可见性过滤。
        """
        subscribed = self.subscribed_kol_ids(user_id)
        if is_admin:
            return subscribed
        return subscribed & self.visible_kol_ids(user_id)

    def subscribed_platforms(self, user_id: int, is_admin: bool = False) -> set[str]:
        ids = self.readable_subscribed_kol_ids(user_id, is_admin)
        if not ids:
            return set()
        placeholders = ",".join("?" * len(ids))
        rows = self._rows(
            f"SELECT DISTINCT platform FROM kols WHERE id IN ({placeholders})",
            tuple(ids),
        )
        return {row["platform"] for row in rows}

    def subscribed_kol_types(self, user_id: int) -> dict[int, str]:
        rows = self._rows(
            "SELECT kol_id, type FROM subscriptions WHERE user_id = ?", (user_id,)
        )
        return {row["kol_id"]: row["type"] for row in rows}

    def subscribers_of_kol(self, kol_id: int) -> list[dict]:
        """该大V的订阅者（启用通知且绑定了渠道的用户）。"""
        return self._rows(
            "SELECT u.*, s.type AS subscribe_type, s.favorite AS favorite, "
            "s.secondary AS secondary, s.hide_images AS hide_images FROM subscriptions s "
            "JOIN users u ON u.id = s.user_id "
            "JOIN kols k ON k.id = s.kol_id "
            "WHERE s.kol_id = ? AND u.notify_enabled = 1 "
            f"AND {_user_has_channel_sql('u')} "
            "AND (k.is_private = 0 OR EXISTS "
            "(SELECT 1 FROM kol_acl a WHERE a.kol_id = k.id AND a.user_id = u.id))",
            (kol_id,),
        )

    def get_subscription(self, user_id: int, kol_id: int) -> dict | None:
        """单个订阅记录（type/favorite/secondary/hide_images），未订阅返回 None。"""
        rows = self._rows(
            "SELECT type, favorite, secondary, hide_images FROM subscriptions "
            "WHERE user_id = ? AND kol_id = ?",
            (user_id, kol_id),
        )
        return rows[0] if rows else None

    def set_subscription_favorite(self, user_id: int, kol_id: int, favorite: bool) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "UPDATE subscriptions SET favorite = ? WHERE user_id = ? AND kol_id = ?",
                (1 if favorite else 0, user_id, kol_id),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def subscribed_favorite_ids(self, user_id: int) -> set[int]:
        rows = self._rows(
            "SELECT kol_id FROM subscriptions WHERE user_id = ? AND favorite = 1",
            (user_id,),
        )
        return {row["kol_id"] for row in rows}

    def set_subscription_secondary(self, user_id: int, kol_id: int, secondary: bool) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "UPDATE subscriptions SET secondary = ? WHERE user_id = ? AND kol_id = ?",
                (1 if secondary else 0, user_id, kol_id),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def set_subscription_hide_images(self, user_id: int, kol_id: int, hide_images: bool) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "UPDATE subscriptions SET hide_images = ? WHERE user_id = ? AND kol_id = ?",
                (1 if hide_images else 0, user_id, kol_id),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def subscribed_secondary_ids(self, user_id: int) -> set[int]:
        rows = self._rows(
            "SELECT kol_id FROM subscriptions WHERE user_id = ? AND secondary = 1",
            (user_id,),
        )
        return {row["kol_id"] for row in rows}

    def get_users_keywords(self, user_ids: list[int]) -> dict[int, list[str]]:
        """一次取出多名用户的关键词。"""
        if not user_ids:
            return {}
        out: dict[int, list[str]] = {int(uid): [] for uid in user_ids}
        placeholders = ", ".join("?" * len(user_ids))
        for row in self._rows(
            f"SELECT user_id, keyword FROM user_keywords WHERE user_id IN ({placeholders}) "
            "ORDER BY rowid",
            tuple(user_ids),
        ):
            out.setdefault(int(row["user_id"]), []).append(row["keyword"])
        return out

    def get_user_keywords(self, user_id: int) -> list[str]:
        """用户的关键词提醒规则（命中即穿透免打扰并加急推送）。"""
        return self.get_users_keywords([user_id]).get(int(user_id), [])

    def list_knowledge_keyword_users(self) -> list[dict]:
        return self._rows(
            "SELECT * FROM users WHERE notify_enabled = 1 AND keywords_match_reports = 1 "
            "ORDER BY id"
        )

    def list_news_keyword_users(self) -> list[dict]:
        return self._rows(
            "SELECT * FROM users WHERE notify_enabled = 1 AND keywords_match_news = 1 "
            "ORDER BY id"
        )

    def list_recent_news_articles(self, since: str, limit: int = 400) -> list[dict]:
        since = str(since or "").strip()
        if not since:
            return []
        rows = self._read_only_rows(
            "SELECT a.id, a.title, a.summary, a.author, a.published_at, "
            "s.name AS source_name FROM news_articles a "
            "JOIN news_sources s ON s.id = a.source_id "
            "WHERE a.fetched_at >= ? AND s.archived_at IS NULL "
            "AND s.internal = 0 "  # 内部源的内容不进关键词通知
            "ORDER BY a.fetched_at DESC, a.id DESC LIMIT ?",
            (since, max(1, min(int(limit), 800))),
        )
        return [dict(row) for row in rows]

    def filter_unnotified_news_articles(
        self, user_id: int, articles: list[dict]
    ) -> list[dict]:
        if not articles:
            return []
        ids = [int(a["id"]) for a in articles]
        placeholders = ",".join("?" * len(ids))
        notified = {
            row["article_id"]
            for row in self._read_only_rows(
                f"SELECT article_id FROM news_keyword_notified "
                f"WHERE user_id = ? AND article_id IN ({placeholders})",
                (user_id, *ids),
            )
        }
        return [a for a in articles if int(a["id"]) not in notified]

    def mark_news_keyword_notified(self, user_id: int, articles: list[dict]) -> None:
        rows = [(user_id, int(a["id"])) for a in articles]
        if not rows:
            return
        self._execute(
            f"INSERT OR IGNORE INTO news_keyword_notified (user_id, article_id) "
            f"VALUES {','.join('(?, ?)' for _ in rows)}",
            [v for pair in rows for v in pair],
        )

    def list_recent_ima_documents(self, since: str, limit: int = 400) -> list[dict]:
        since = str(since or "").strip()
        if not since:
            return []
        cap = max(1, min(int(limit), 800))
        rows = self._read_only_rows(
            "SELECT * FROM ima_document_index WHERE downloaded_at >= ? "
            "ORDER BY downloaded_at DESC, sort_date DESC LIMIT ?",
            (since, cap),
        )
        return [_ima_public_document(row) for row in rows]

    def filter_unnotified_knowledge_docs(self, user_id: int, docs: list[dict]) -> list[dict]:
        if not docs:
            return []
        keys = [
            (str(doc.get("group_id") or ""), str(doc.get("media_id") or ""))
            for doc in docs
        ]
        keys = [(g, m) for g, m in keys if g and m]
        if not keys:
            return []
        media_ids = list({media_id for _, media_id in keys})
        placeholders = ", ".join("?" * len(media_ids))
        seen = {
            (str(row["group_id"]), str(row["media_id"]))
            for row in self._rows(
                "SELECT group_id, media_id FROM knowledge_keyword_notified "
                f"WHERE user_id = ? AND media_id IN ({placeholders})",
                (int(user_id), *media_ids),
            )
        }
        out = []
        for doc in docs:
            key = (str(doc.get("group_id") or ""), str(doc.get("media_id") or ""))
            if key[0] and key[1] and key not in seen:
                out.append(doc)
        return out

    def mark_knowledge_keyword_notified(self, user_id: int, docs: list[dict]) -> None:
        rows = []
        seen: set[tuple[str, str]] = set()
        for doc in docs:
            group_id = str(doc.get("group_id") or "")
            media_id = str(doc.get("media_id") or "")
            if not group_id or not media_id or (group_id, media_id) in seen:
                continue
            seen.add((group_id, media_id))
            rows.append((int(user_id), group_id, media_id))
        if not rows:
            return
        with self._lock:
            self._conn.executemany(
                "INSERT OR IGNORE INTO knowledge_keyword_notified "
                "(user_id, group_id, media_id) VALUES (?, ?, ?)",
                rows,
            )
            self._conn.commit()

    def set_user_keywords(self, user_id: int, keywords: list[str]) -> None:
        # 先去重保序：user_keywords 有 UNIQUE(user_id, keyword)，重复值会让
        # 中途 INSERT 失败留下悬空事务
        keywords = list(dict.fromkeys(keywords))
        with self._lock:
            try:
                self._conn.execute("BEGIN")
                self._conn.execute("DELETE FROM user_keywords WHERE user_id = ?", (user_id,))
                for keyword in keywords:
                    self._conn.execute(
                        "INSERT INTO user_keywords (user_id, keyword) VALUES (?, ?)",
                        (user_id, keyword),
                    )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    # ---- 绑定码 ----
    def create_bind_code(self, code: str, user_id: int, expires_at: int) -> None:
        digest = _bind_code_digest(code)
        if not digest:
            raise ValueError("绑定码无效")
        self._execute(
            "INSERT INTO bind_codes (code, user_id, expires_at) VALUES (?, ?, ?)",
            (digest, user_id, expires_at),
        )

    def get_bind_code(self, code: str) -> dict | None:
        digest = _bind_code_digest(code)
        if not digest:
            return None
        rows = self._rows("SELECT * FROM bind_codes WHERE code = ?", (digest,))
        return rows[0] if rows else None

    def delete_bind_code(self, code: str) -> None:
        digest = _bind_code_digest(code)
        if not digest:
            return
        self._execute("DELETE FROM bind_codes WHERE code = ?", (digest,))

    def delete_expired_bind_codes(self) -> None:
        self._execute("DELETE FROM bind_codes WHERE expires_at < ?", (int(time.time()),))

    def consume_bind_quota(
        self, key: str, period_start: int, limit: int, window_seconds: int
    ) -> tuple[bool, int]:
        period_start = int(period_start)
        limit = max(int(limit), 1)
        window_seconds = max(int(window_seconds), 1)
        retry = max(period_start + window_seconds - int(time.time()), 1)
        with self._lock:
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                row = self._conn.execute(
                    "SELECT period_start, count FROM bind_quota WHERE key = ?", (key,)
                ).fetchone()
                if row is None or int(row["period_start"]) != period_start:
                    self._conn.execute(
                        "INSERT INTO bind_quota (key, period_start, count) VALUES (?, ?, 1) "
                        "ON CONFLICT(key) DO UPDATE SET period_start = excluded.period_start, "
                        "count = excluded.count",
                        (key, period_start),
                    )
                    self._conn.commit()
                    return True, 0
                count = int(row["count"])
                if count >= limit:
                    self._conn.commit()
                    return False, retry
                self._conn.execute(
                    "UPDATE bind_quota SET count = count + 1 WHERE key = ?", (key,)
                )
                self._conn.commit()
                return True, 0
            except Exception:
                self._conn.rollback()
                raise

    def get_quota_count(self, key: str, period_start: int) -> int:
        rows = self._rows(
            "SELECT period_start, count FROM bind_quota WHERE key = ?", (key,)
        )
        if not rows or int(rows[0]["period_start"]) != int(period_start):
            return 0
        return int(rows[0]["count"])

    # ---- MX 云网关：配对码 / 设备密钥 / 幂等窗 / 生命周期事件（票 #15）----

    def create_mx_pairing_code(self, ttl_seconds: int = 15 * 60) -> str:
        """生成 8 位一次性配对码（只存哈希，绑定前不出现在任何日志）。

        返回明文码给管理端展示；库里只有 sha256 哈希——配对码与
        bind_codes 同取舍：短时效一次性凭据，泄露面=窗口期内被抢先绑定。
        """
        import secrets as _secrets

        code = "".join(_secrets.choice("0123456789") for _ in range(8))
        self._execute(
            "INSERT INTO mx_pairing_codes (code_hash, expires_at) VALUES (?, ?)",
            (_secret_hash(code), time.time() + max(int(ttl_seconds), 60)),
        )
        self.delete_expired_mx_pairing_codes()
        return code

    def delete_expired_mx_pairing_codes(self) -> None:
        self._execute(
            "DELETE FROM mx_pairing_codes WHERE expires_at < ?",
            (time.time(),),
        )

    def consume_mx_pairing_code(self, code: str) -> bool:
        """一次性消费配对码（原子）：有效且未用过则置 used_at 并返回 True。

        先 SELECT 再 UPDATE 两步在并发下可能双消费；这里用带条件的单条
        UPDATE（rowcount 判定）保证「一码一设备」。
        """
        digest = _secret_hash((code or "").strip())
        if not digest:
            return False
        with self._lock:
            cur = self._conn.execute(
                "UPDATE mx_pairing_codes SET used_at = datetime('now') "
                "WHERE code_hash = ? AND used_at IS NULL AND expires_at >= ?",
                (digest, time.time()),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def add_mx_device(self, device_key: str, name: str = "") -> int:
        """登记配对成功的设备（密钥只存哈希），返回设备 id。"""
        rowid = self._execute(
            "INSERT INTO mx_devices (name, key_hash) VALUES (?, ?)",
            (str(name or "")[:64], _secret_hash(device_key)),
        )
        return int(rowid)

    def find_mx_device_by_key(self, device_key: str) -> dict | None:
        """按设备密钥查有效设备；吊销/未知一律 None（吊销后新连接拒绝）。"""
        digest = _secret_hash(device_key)
        if not digest:
            return None
        rows = self._rows(
            "SELECT * FROM mx_devices WHERE key_hash = ? AND revoked = 0",
            (digest,),
        )
        return rows[0] if rows else None

    def revoke_mx_device(self, device_id: int) -> None:
        """吊销设备：新连接拒绝，存量连接由网关自行掐断。"""
        self._execute(
            "UPDATE mx_devices SET revoked = 1 WHERE id = ?",
            (int(device_id),),
        )

    def touch_mx_device(self, device_id: int) -> None:
        self._execute(
            "UPDATE mx_devices SET last_seen_at = datetime('now') WHERE id = ?",
            (int(device_id),),
        )

    def seen_mx_ingest_seq(self, account: str, seq: int) -> bool:
        """(account, seq) 24h 幂等窗：首次见到则登记并返回 False，重复 True。

        INSERT OR IGNORE + rowcount 原子判重（表 PRIMARY KEY (account, seq)）；
        窗口过期行由登记时顺手清理（同账号行数有限，DELETE 开销可忽略）。
        """
        now = time.time()
        with self._lock:
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO mx_ingest_seq (account, seq, seen_at) "
                "VALUES (?, ?, ?)",
                (str(account), int(seq), now),
            )
            if not cur.rowcount:
                self._conn.commit()
                return True
            self._conn.execute(
                "DELETE FROM mx_ingest_seq WHERE account = ? AND seen_at < ?",
                (str(account), now - 24 * 3600),
            )
            self._conn.commit()
            return False

    def record_mx_ingest_event(
        self, device_id: int, account: str, event: str, detail: str = ""
    ) -> None:
        """记录采集器生命周期事件（启动/attach/断连/重登），排障可查询。"""
        self._execute(
            "INSERT INTO mx_ingest_events (device_id, account, event, detail) "
            "VALUES (?, ?, ?, ?)",
            (int(device_id), str(account or "")[:64], str(event or "")[:32],
             str(detail or "")[:500]),
        )

    def last_mx_ingest_seen_at(self) -> float | None:
        """全局最后帧到达时刻（mx_ingest_seq MAX(seen_at)）。

        采集停更看门狗的唯一权威信号（票 #25）：SW 冻结不产生断连事件，
        「帧还在到达吗」是唯一可靠的采集活性判定。表空返回 None（未部署
        / 无基线，调用方语义=不判定，见 app.services.mx_silence）。
        """
        rows = self._rows("SELECT MAX(seen_at) AS m FROM mx_ingest_seq")
        m = rows[0].get("m") if rows else None
        return float(m) if m is not None else None

    def list_mx_ingest_events(self, limit: int = 200) -> list[dict]:
        """最近的网关生命周期/断连事件（断采缺口核对入口）。"""
        return self._rows(
            "SELECT * FROM mx_ingest_events ORDER BY id DESC LIMIT ?",
            (max(1, min(int(limit), 1000)),),
        )

    def clear_quota(self, key: str) -> None:
        self._execute("DELETE FROM bind_quota WHERE key = ?", (key,))

    def consume_bind_code(self, code: str, identity_type: str, identity: str) -> dict | None:
        field = (
            "telegram_chat_id"
            if identity_type == "telegram_chat_id"
            else "feishu_open_id" if identity_type == "feishu_open_id" else ""
        )
        if not field:
            return None
        now = int(time.time())
        digest = _bind_code_digest(code)
        if not digest:
            return None
        with self._lock:
            try:
                self._conn.execute("BEGIN")
                claimed = self._conn.execute(
                    "DELETE FROM bind_codes WHERE code = ? AND expires_at >= ? RETURNING user_id",
                    (digest, now),
                ).fetchone()
                if claimed is None:
                    self._conn.commit()
                    return None
                target_id = int(claimed["user_id"])
                target = self._conn.execute(
                    "SELECT * FROM users WHERE id = ?", (target_id,)
                ).fetchone()
                if target is None:
                    self._conn.commit()
                    return None
                existing = self._conn.execute(
                    f"SELECT * FROM users WHERE {field} = ?", (identity,)
                ).fetchone()
                if existing is not None and int(existing["id"]) != target_id:
                    self._transfer_subscriptions_body(int(existing["id"]), target_id)
                    self._delete_user_body(int(existing["id"]))
                self._conn.execute(
                    f"UPDATE users SET {field} = ? WHERE id = ?", (identity, target_id)
                )
                self._conn.commit()
                user = self._conn.execute(
                    "SELECT * FROM users WHERE id = ?", (target_id,)
                ).fetchone()
                return dict(user) if user else None
            except Exception:
                self._conn.rollback()
                raise

    # ---- 账号合并 ----
    def _transfer_subscriptions_body(self, from_user_id: int, to_user_id: int) -> None:
        rows = self._conn.execute(
            "SELECT kol_id, type, favorite, secondary, hide_images "
            "FROM subscriptions WHERE user_id = ?",
            (from_user_id,),
        ).fetchall()
        for row in rows:
            existing = self._conn.execute(
                "SELECT type, favorite, secondary, hide_images FROM subscriptions "
                "WHERE user_id = ? AND kol_id = ?",
                (to_user_id, row["kol_id"]),
            ).fetchone()
            if existing is None:
                self._conn.execute(
                    "INSERT INTO subscriptions "
                    "(user_id, kol_id, type, favorite, secondary, hide_images) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        to_user_id,
                        row["kol_id"],
                        row["type"] or "post",
                        row["favorite"],
                        row["secondary"],
                        row["hide_images"],
                    ),
                )
            else:
                merged = _merge_sub_types(row["type"], existing["type"])
                favorite = 1 if (row["favorite"] or existing["favorite"]) else 0
                secondary = max(row["secondary"], existing["secondary"])
                hide_images = max(row["hide_images"], existing["hide_images"])
                self._conn.execute(
                    "UPDATE subscriptions SET type = ?, favorite = ?, secondary = ?, "
                    "hide_images = ? WHERE user_id = ? AND kol_id = ?",
                    (
                        merged,
                        favorite,
                        secondary,
                        hide_images,
                        to_user_id,
                        row["kol_id"],
                    ),
                )
        self._conn.execute(
            "INSERT OR IGNORE INTO user_news_sources (user_id, source_id, selected_at) "
            "SELECT ?, source_id, selected_at FROM user_news_sources WHERE user_id = ?",
            (to_user_id, from_user_id),
        )
        source_anchor = self._conn.execute(
            "SELECT news_last_seen_at FROM users WHERE id = ?", (from_user_id,)
        ).fetchone()["news_last_seen_at"]
        target_anchor = self._conn.execute(
            "SELECT news_last_seen_at FROM users WHERE id = ?", (to_user_id,)
        ).fetchone()["news_last_seen_at"]
        if source_anchor and (not target_anchor or source_anchor > target_anchor):
            self._conn.execute(
                "UPDATE users SET news_last_seen_at = ? WHERE id = ?",
                (source_anchor, to_user_id),
            )
        self._conn.execute(
            "INSERT OR IGNORE INTO news_article_reads (user_id, article_id, read_at) "
            "SELECT ?, article_id, read_at FROM news_article_reads WHERE user_id = ?",
            (to_user_id, from_user_id),
        )
        self._conn.execute(
            "DELETE FROM news_article_reads WHERE user_id = ?", (from_user_id,)
        )
        self._conn.execute(
            "DELETE FROM user_news_sources WHERE user_id = ?", (from_user_id,)
        )
        self._conn.execute(
            "DELETE FROM subscriptions WHERE user_id = ?", (from_user_id,)
        )

    def transfer_subscriptions(self, from_user_id: int, to_user_id: int) -> None:
        """把源账号的订阅合并到目标账号；同一大V保留更全的订阅类型。

        用于机器人账号绑定网页账号后的合并，避免「回复/帖子+回复」被降级成「帖子」。
        """
        if from_user_id == to_user_id:
            return
        with self._lock:
            try:
                self._conn.execute("BEGIN")
                self._transfer_subscriptions_body(from_user_id, to_user_id)
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    def _delete_user_body(self, user_id: int) -> None:
        self._conn.execute("DELETE FROM bind_codes WHERE user_id = ?", (user_id,))
        self._conn.execute(
            "DELETE FROM news_article_reads WHERE user_id = ?", (user_id,)
        )
        self._conn.execute("DELETE FROM user_news_sources WHERE user_id = ?", (user_id,))
        self._conn.execute("DELETE FROM subscriptions WHERE user_id = ?", (user_id,))
        self._conn.execute("DELETE FROM push_logs WHERE user_id = ?", (user_id,))
        self._conn.execute("DELETE FROM kol_acl WHERE user_id = ?", (user_id,))
        self._conn.execute("DELETE FROM ima_kb_acl WHERE user_id = ?", (user_id,))
        self._conn.execute("DELETE FROM ima_kb_subscriptions WHERE user_id = ?", (user_id,))
        self._conn.execute("DELETE FROM webpush_subscriptions WHERE user_id = ?", (user_id,))
        self._conn.execute("DELETE FROM android_devices WHERE user_id = ?", (user_id,))
        self._conn.execute("DELETE FROM user_keywords WHERE user_id = ?", (user_id,))
        self._conn.execute(
            "DELETE FROM knowledge_keyword_notified WHERE user_id = ?", (user_id,)
        )
        self._conn.execute("DELETE FROM feishu_personal_bots WHERE user_id = ?", (user_id,))
        self._conn.execute(
            "DELETE FROM feishu_registration_sessions WHERE user_id = ?", (user_id,)
        )
        self._conn.execute(
            "DELETE FROM daily_report_deliveries WHERE user_id = ?", (user_id,)
        )
        self._conn.execute("DELETE FROM kol_requests WHERE user_id = ?", (user_id,))
        self._conn.execute("DELETE FROM users WHERE id = ?", (user_id,))

    def delete_user(self, user_id: int) -> None:
        with self._lock:
            try:
                self._conn.execute("BEGIN")
                self._delete_user_body(user_id)
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    # ---- 雪球组合快照 ----
    def set_cube_snapshot(self, kol_id: int, kind: str, payload) -> None:
        """写入/覆盖组合快照（quote/holdings/nav），刷新 fetched_at。"""
        self._execute(
            "INSERT INTO cube_snapshots (kol_id, kind, payload) VALUES (?, ?, ?) "
            "ON CONFLICT(kol_id, kind) DO UPDATE SET "
            "payload = excluded.payload, fetched_at = datetime('now')",
            (kol_id, kind, json.dumps(payload, ensure_ascii=False)),
        )

    def get_cube_snapshot(self, kol_id: int, kind: str) -> dict | None:
        """读组合快照：{"payload": 已解析 JSON, "fetched_at": "YYYY-MM-DD HH:MM:SS"}。"""
        rows = self._rows(
            "SELECT payload, fetched_at FROM cube_snapshots WHERE kol_id = ? AND kind = ?",
            (kol_id, kind),
        )
        if not rows:
            return None
        try:
            payload = json.loads(rows[0]["payload"])
        except (TypeError, ValueError):
            return None
        return {"payload": payload, "fetched_at": rows[0]["fetched_at"]}

    def cube_snapshot_fresh(self, kol_id: int, kind: str, ttl_seconds: int) -> bool:
        """快照是否在 TTL 内（fetcher 据此决定要不要重新请求雪球）。"""
        rows = self._rows(
            "SELECT 1 FROM cube_snapshots WHERE kol_id = ? AND kind = ? "
            "AND CAST(strftime('%s', fetched_at) AS INTEGER) >= strftime('%s', 'now') - ?",
            (kol_id, kind, ttl_seconds),
        )
        return bool(rows)

    # ---- Post ----
    def post_exists(self, platform: str, external_id: str) -> bool:
        rows = self._rows(
            "SELECT id FROM posts WHERE platform = ? AND external_id = ?",
            (platform, external_id),
        )
        return bool(rows)

    def get_post_id(self, platform: str, external_id: str) -> int | None:
        rows = self._rows(
            "SELECT id FROM posts WHERE platform = ? AND external_id = ?",
            (platform, external_id),
        )
        return rows[0]["id"] if rows else None

    def existing_post_keys(self, pairs: list[tuple[str, str]]) -> set[tuple[str, str]]:
        """一次查出已存在的 (platform, external_id)。"""
        found: set[tuple[str, str]] = set()
        if not pairs:
            return found
        chunk = 200
        for i in range(0, len(pairs), chunk):
            part = pairs[i : i + chunk]
            # row-value IN 让规划器稳定走 UNIQUE(platform, external_id)，
            # 200 对 OR 写法会退化成全表扫（慢日志高频项）
            values = ", ".join("(?, ?)" for _ in part)
            params = [x for pair in part for x in pair]
            for row in self._rows(
                f"SELECT platform, external_id FROM posts "
                f"WHERE (platform, external_id) IN (VALUES {values})",
                params,
            ):
                found.add((row["platform"], row["external_id"]))
        return found

    def get_post_detail(self, platform: str, external_id: str) -> dict:
        """读单帖 detail JSON；不存在或解析失败返回空 dict。"""
        rows = self._rows(
            "SELECT detail FROM posts WHERE platform = ? AND external_id = ?",
            (platform, external_id),
        )
        if not rows:
            return {}
        raw = rows[0].get("detail") or ""
        try:
            d = json.loads(raw)
            return d if isinstance(d, dict) else {}
        except (TypeError, ValueError):
            return {}

    def find_zsxq_file_posts(self, file_id: str) -> list[dict]:
        """按 file_id 找星球帖（精确 JSON 边界，避免 123 命中 1234）。"""
        fid = str(file_id or "").strip()
        if not fid:
            return []
        rows = self._rows(
            "SELECT id, kol_id, detail FROM posts WHERE platform = 'zsxq' AND "
            "(detail LIKE ? OR detail LIKE ? OR detail LIKE ?)",
            (f'%"file_id": "{fid}"%', f'%"file_id":"{fid}"%', f'%"file_id": {fid}%'),
        )
        hits = []
        for row in rows:
            raw = row.get("detail") or ""
            try:
                detail = json.loads(raw) if isinstance(raw, str) else raw
            except (TypeError, ValueError):
                continue
            files = (detail or {}).get("files") if isinstance(detail, dict) else []
            if any(str(f.get("file_id")) == fid for f in (files or []) if isinstance(f, dict)):
                hits.append(row)
        return hits

    def update_post_details(self, updates: list[tuple[int, dict]]) -> None:
        if not updates:
            return
        with self._lock:
            for post_id, detail in updates:
                self._conn.execute(
                    "UPDATE posts SET detail = ? WHERE id = ?",
                    (json.dumps(detail, ensure_ascii=False), post_id),
                )
            self._conn.commit()

    def list_cube_snapshots(self, kol_ids: list[int], kind: str) -> dict[int, dict]:
        if not kol_ids:
            return {}
        placeholders = ", ".join("?" * len(kol_ids))
        rows = self._rows(
            f"SELECT kol_id, payload, fetched_at FROM cube_snapshots "
            f"WHERE kind = ? AND kol_id IN ({placeholders})",
            (kind, *kol_ids),
        )
        out = {}
        for row in rows:
            payload = row.get("payload")
            if isinstance(payload, str):
                try:
                    payload = json.loads(payload)
                except (TypeError, ValueError):
                    payload = None
            out[row["kol_id"]] = {"payload": payload, "fetched_at": row.get("fetched_at") or ""}
        return out

    def mark_kol_baseline(self, kol_id: int) -> None:
        """标记该大V已建立首次抓取基线（首次成功 fetch 后调用，含空列表）。"""
        self._execute("UPDATE kols SET baseline_ready = 1 WHERE id = ?", (kol_id,))

    def max_published_at(self, kol_id: int) -> str:
        rows = self._rows(
            "SELECT MAX(published_at) AS m FROM posts WHERE kol_id = ? AND published_at != ''",
            (kol_id,),
        )
        return str(rows[0]["m"] or "") if rows else ""

    def get_post(self, post_id: int) -> dict | None:
        rows = self._rows(
            "SELECT p.*, k.name AS kol_name, k.platform AS kol_platform "
            "FROM posts p JOIN kols k ON k.id = p.kol_id WHERE p.id = ?",
            (post_id,),
        )
        return rows[0] if rows else None

    def set_post_hidden(self, post_id: int, hidden: bool) -> bool:
        """设置帖子隐藏状态：所有用户侧列表/时间线/详情不再可见，内容保留库内。

        返回该帖是否存在（不存在返回 False）。
        """
        with self._lock:
            cur = self._conn.execute(
                "UPDATE posts SET hidden = ? WHERE id = ?",
                (1 if hidden else 0, post_id),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def delete_post(self, post_id: int) -> bool:
        """彻底删除单帖及其推送记录，返回该帖是否存在。

        与 delete_posts_older_than 同策略：只清 push_logs 与帖子本身，
        ai_analysis_logs.output_post_id 悬空由 get_post 返回 None 兜底。
        """
        with self._lock:
            try:
                self._conn.execute("BEGIN")
                cur = self._conn.execute("DELETE FROM posts WHERE id = ?", (post_id,))
                self._conn.execute(
                    "DELETE FROM push_logs WHERE post_id = ?", (post_id,)
                )
                self._conn.commit()
                return cur.rowcount > 0
            except Exception:
                self._conn.rollback()
                raise

    # ---- 大V 关键词屏蔽 ----
    def is_post_blocked(self, post_id: int) -> bool:
        """单帖是否已被关键词拦截（推送端跳过用）。"""
        rows = self._rows("SELECT blocked FROM posts WHERE id = ?", (post_id,))
        return bool(rows and rows[0]["blocked"])

    def blocked_post_ids(self, post_ids: list[int]) -> set[int]:
        """返回入参中已被关键词拦截的帖 id 集合（推送端批量跳过用）。"""
        if not post_ids:
            return set()
        placeholders = ", ".join("?" * len(post_ids))
        rows = self._rows(
            f"SELECT id FROM posts WHERE id IN ({placeholders}) AND blocked = 1",
            post_ids,
        )
        return {row["id"] for row in rows}

    def apply_kol_block_keywords(self, kol_id: int) -> tuple[int, int]:
        """按该大V当前屏蔽词重算其全部帖子的拦截标记，返回 (新拦截, 解除) 数。

        拦截状态始终反映当前关键词配置：命中任意关键词即拦截；配置变化后
        不再命中的旧帖随之解除拦截（block_hit 记录命中词，便于按词回溯）。
        """
        keywords = self._kol_block_keywords(kol_id)
        rows = self._rows(
            "SELECT id, title, content, title_src, content_src, blocked, block_hit "
            "FROM posts WHERE kol_id = ?",
            (kol_id,),
        )
        newly_blocked, unblocked = 0, 0
        with self._lock:
            for row in rows:
                hit = block_hit_keyword(
                    keywords, row["content"], row["title"], row["content_src"], row["title_src"]
                )
                blocked = 1 if hit else 0
                if blocked == row["blocked"] and hit == row["block_hit"]:
                    continue
                self._conn.execute(
                    "UPDATE posts SET blocked = ?, block_hit = ? WHERE id = ?",
                    (blocked, hit, row["id"]),
                )
                if blocked:
                    newly_blocked += 1
                else:
                    unblocked += 1
            self._conn.commit()
        return newly_blocked, unblocked

    def _kol_block_keywords(self, kol_id: int) -> list[str]:
        rows = self._rows(
            "SELECT block_keywords FROM kols WHERE id = ?", (kol_id,)
        )
        return parse_block_keywords(rows[0]["block_keywords"]) if rows else []

    def insert_post(
        self,
        platform,
        kol_id,
        external_id,
        title,
        content,
        url,
        published_at,
        post_type: str = "",
        detail: dict | None = None,
        images: list[str] | None = None,
        tags: list[str] | None = None,
        title_src: str = "",
        content_src: str = "",
    ) -> int | None:
        detail_json = _detail_json(detail)
        images_json = json.dumps(images, ensure_ascii=False) if images else ""
        # None=未打标（pending，待回填）；[]=已处理但零命中（也持久化为 '[]'，避免重复回填）
        tags_json = json.dumps(tags, ensure_ascii=False) if tags is not None else ""
        # 关键词屏蔽：命中即入库时打上拦截标记（前端不展示、推送跳过）
        hit = block_hit_keyword(
            self._kol_block_keywords(kol_id), content, title, content_src, title_src
        )
        try:
            with self._lock:
                cur = self._conn.execute(
                    "INSERT OR IGNORE INTO posts (platform, kol_id, external_id, title, content, title_src, content_src, post_type, images, url, published_at, detail, tags, blocked, block_hit) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        platform,
                        kol_id,
                        external_id,
                        to_simplified(title),
                        to_simplified(content),
                        title_src,
                        content_src,
                        post_type,
                        images_json,
                        url,
                        published_at,
                        detail_json,
                        tags_json,
                        1 if hit else 0,
                        hit,
                    ),
                )
                # 无论是否命中唯一约束都提交：忽略插入同样会打开隐式事务，
                # 提前 return 不提交会把悬空事务留给下一个 BEGIN（事务嵌套报错）
                if cur.rowcount:
                    self._conn.execute(
                        "UPDATE kols SET last_post_at = datetime('now') WHERE id = ?",
                        (kol_id,),
                    )
                self._conn.commit()
                if cur.rowcount == 0:
                    return None  # 唯一约束命中，帖子已存在
                return cur.lastrowid
        except sqlite3.IntegrityError:
            # 并发下重复插入，视为已存在；回滚关闭隐式事务，避免悬空事务污染后续 BEGIN
            self._conn.rollback()
            return None

    def save_post(self, post) -> int | None:
        """保存单个 Post 对象，返回 post_id 或 None（已存在）。"""
        return self.insert_post(
            platform=post.platform,
            kol_id=post.kol_id,
            external_id=post.external_id,
            title=post.title,
            content=post.content,
            url=post.url,
            published_at=post.published_at,
            post_type=post.post_type,
            detail=post.detail,
            images=post.images,
            tags=post.tags,
            title_src=post.title_src,
            content_src=post.content_src,
        )

    def insert_posts_batch(self, posts) -> list[int | None]:
        """一个事务批量插入帖子，返回与入参对齐的 id 列表（已存在为 None）。"""
        if not posts:
            return []
        # 繁转简/JSON 序列化/拦截词命中全部在锁外预计算：OpenCC 是 CPU 大头，
        # 长帖批量入库时在锁内做会把所有 API 请求卡住数秒，锁内只留纯 SQL
        kw_cache: dict[int, list[str]] = {}
        prepared: list[tuple] = []
        for p in posts:
            # 写回对象，后面 notify/digest 用的是同一份 Post，不能只在 SQL 里转
            p.title = to_simplified(p.title)
            p.content = to_simplified(p.content)
            if p.kol_id not in kw_cache:
                kw_cache[p.kol_id] = self._kol_block_keywords(p.kol_id)
            hit = block_hit_keyword(
                kw_cache[p.kol_id], p.content, p.title, p.content_src, p.title_src
            )
            prepared.append(
                (
                    p.platform,
                    p.kol_id,
                    p.external_id,
                    p.title,
                    p.content,
                    p.title_src or "",
                    p.content_src or "",
                    p.post_type,
                    json.dumps(p.images, ensure_ascii=False) if p.images else "",
                    p.url,
                    p.published_at,
                    _detail_json(p.detail),
                    json.dumps(p.tags, ensure_ascii=False) if p.tags is not None else "",
                    1 if hit else 0,
                    hit,
                )
            )
        with self._lock:
            try:
                self._conn.execute("BEGIN")
                ids: list[int | None] = []
                for p, row in zip(posts, prepared):
                    (
                        platform,
                        kol_id,
                        external_id,
                        title,
                        content,
                        title_src,
                        content_src,
                        post_type,
                        images_json,
                        url,
                        published_at,
                        detail_json,
                        tags_json,
                        blocked,
                        block_hit,
                    ) = row
                    cur = self._conn.execute(
                        "INSERT OR IGNORE INTO posts (platform, kol_id, external_id, title, content, title_src, content_src, post_type, images, url, published_at, detail, tags, blocked, block_hit) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            platform,
                            kol_id,
                            external_id,
                            title,
                            content,
                            title_src,
                            content_src,
                            post_type,
                            images_json,
                            url,
                            published_at,
                            detail_json,
                            tags_json,
                            blocked,
                            block_hit,
                        ),
                    )
                    if cur.rowcount:
                        ids.append(cur.lastrowid)
                    else:
                        ids.append(None)
                        # 星球附件/图片签名 URL 会过期，已存在帖回写最新 files+images
                        if p.platform == "zsxq":
                            self._conn.execute(
                                "UPDATE posts SET images = ?, detail = ? WHERE platform = ? AND external_id = ?",
                                (images_json, detail_json, p.platform, p.external_id),
                            )
                touched = {p.kol_id for p, pid in zip(posts, ids) if pid is not None}
                for kid in touched:
                    self._conn.execute(
                        "UPDATE kols SET last_post_at = datetime('now') WHERE id = ?",
                        (kid,),
                    )
                self._conn.commit()
                return ids
            except Exception:
                self._conn.rollback()
                raise

    def list_posts(
        self,
        limit: int = 100,
        platform: str | None = None,
        kol_id: int | None = None,
        q: str | None = None,
        offset: int = 0,
        untagged_only: bool = False,
        below_id: int | None = None,
        include_blocked: bool = False,
        blocked_only: bool = False,
        include_hidden: bool = False,
        hidden_only: bool = False,
        order_published: bool = False,
        with_view_directions: bool = False,
    ) -> list[dict]:
        sql = (
            "SELECT p.*, k.name AS kol_name, k.category_id AS category_id, "
            "k.avatar_url AS avatar_url, k.external_id AS kol_external_id, "
            "c.name AS category_name FROM posts p "
            "JOIN kols k ON k.id = p.kol_id "
            "LEFT JOIN categories c ON c.id = k.category_id"
        )
        conds, params = [], []
        if blocked_only:
            # 只看被关键词拦截的帖（管理端「拦截详情」用）
            conds.append("COALESCE(p.blocked, 0) = 1")
        elif not include_blocked:
            # 关键词拦截的帖：入库保留（可回溯），但任何列表/时间线都不展示
            conds.append("COALESCE(p.blocked, 0) = 0")
        if hidden_only:
            # 只看管理员隐藏的帖（管理端「帖子」页筛选用）
            conds.append("COALESCE(p.hidden, 0) = 1")
        elif not include_hidden:
            # 管理员隐藏的帖：内容保留库内（可恢复），但任何列表/时间线都不展示
            conds.append("COALESCE(p.hidden, 0) = 0")
        if platform:
            conds.append("p.platform = ?")
            params.append(platform)
        if kol_id:
            conds.append("p.kol_id = ?")
            params.append(kol_id)
        if q:
            escaped = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            conds.append("(p.title LIKE ? ESCAPE '\\' OR p.content LIKE ? ESCAPE '\\')")
            like = f"%{escaped}%"
            params.extend([like, like])
        if untagged_only:
            # 直接过滤未打标帖（tags 为空串），避免先取全量再在 Python 里过滤导致
            # 「最新 N 条都已打标」时回填数量恒为 0
            conds.append("(p.tags IS NULL OR p.tags = '')")
        if below_id is not None:
            # id 游标：只取该 id 之下的帖（配合 ORDER BY id DESC 实现一次扫描的分页回填）
            conds.append("p.id < ?")
            params.append(below_id)
        if conds:
            sql += " WHERE " + " AND ".join(conds)
        # below_id 游标（打标回填）依赖 id 序，默认保持不变；用户可见列表用发布时间序，
        # 避免首见入库的旧帖顶着最前
        order = "p.published_at DESC, p.id DESC" if order_published else "p.id DESC"
        sql += f" ORDER BY {order} LIMIT ? OFFSET ?"
        params.extend([limit, offset])
        rows = _sanitize_post_detail(
            _normalize_post_tags(_normalize_post_images(self._rows(sql, params), db=self))
        )
        if with_view_directions:
            # 用户时间线渲染多空方向徽标用；打标回填等内部遍历不附（省一条查询）
            self.attach_view_directions(rows)
        return rows

    def count_posts(self) -> int:
        rows = self._rows("SELECT COUNT(*) AS n FROM posts")
        return rows[0]["n"]

    def max_external_id_num(self, platform: str) -> int:
        """平台内最大数字 external_id（Truth 存档按 id 增量拉取）。无帖返回 0。"""
        rows = self._rows(
            "SELECT MAX(CAST(external_id AS INTEGER)) AS m FROM posts WHERE platform = ?",
            (platform,),
        )
        return int(rows[0]["m"] or 0)

    def delete_push_logs_older_than(self, days: int) -> int:
        """删除超过 N 天的推送日志，返回删除条数（帖子保留期之外的独立清理）。"""
        if days <= 0:
            return 0
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM push_logs WHERE created_at < datetime('now', ?)",
                (f"-{days} days",),
            )
            self._conn.commit()
            return cur.rowcount

    def delete_posts_older_than(self, days: int, batch_size: int = 500) -> int:
        """删除超过 N 天的帖子及其推送记录，返回删除条数。

        分批（默认每批 500）避免过期帖子量大时 IN (...) 触达 SQLite 变量上限。
        """
        if days <= 0:
            return 0
        removed = 0
        while True:
            rows = self._rows(
                "SELECT id FROM posts WHERE fetched_at < datetime('now', ?) "
                "ORDER BY id LIMIT ?",
                (f"-{days} days", batch_size),
            )
            ids = [row["id"] for row in rows]
            if not ids:
                break
            placeholders = ", ".join("?" * len(ids))
            with self._lock:
                try:
                    self._conn.execute("BEGIN")
                    self._conn.execute(
                        f"DELETE FROM push_logs WHERE post_id IN ({placeholders})", ids
                    )
                    self._conn.execute(
                        f"DELETE FROM posts WHERE id IN ({placeholders})", ids
                    )
                    self._conn.commit()
                except Exception:
                    self._conn.rollback()
                    raise
            removed += len(ids)
        return removed

    def list_feed_posts(
        self,
        kol_ids: list[int],
        limit: int = 100,
        user_id: int | None = None,
        offset: int = 0,
        platform: str | None = None,
        category_id: int | None = None,
        q: str | None = None,
        favorite: bool = False,
        tag: str | None = None,
        include_secondary: bool = False,
        kol_id: int | None = None,
        since_id: int | None = None,
        exclude_platforms: list[str] | None = None,
    ) -> list[dict]:
        if not kol_ids:
            return []
        hidden = [p for p in (exclude_platforms or []) if p]
        if platform and hidden and platform in hidden:
            return []
        if kol_id:
            if kol_id not in kol_ids:
                return []
            kol_ids = [kol_id]
        visibility = [
            "COALESCE(p.blocked, 0) = 0",
            # 管理员隐藏的帖对所有用户不可见
            "COALESCE(p.hidden, 0) = 0",
        ]
        if hidden and not platform:
            visibility.append(f"p.platform NOT IN ({', '.join('?' * len(hidden))})")
        # 按账号倒序读取可见帖。单个账号排在 offset + limit 之后的帖
        # 不可能进入全局当前页。账号级筛选可留在外层，逐帖筛选必须先于截断。
        # 限制 UNION 分支和候选集规模，深分页及复杂筛选沿用普通查询。
        depth = offset + limit
        if (2 <= len(kol_ids) <= 64 and limit > 0 and offset >= 0
                and depth * len(kol_ids) <= 8192 and len(hidden) <= 10
                and not (platform or q or tag or since_id)):
            branch = (
                "SELECT id FROM (SELECT p.id FROM posts p WHERE p.kol_id = ? AND "
                + " AND ".join(visibility)
                + " ORDER BY p.published_at DESC, p.id DESC LIMIT ?)"
            )
            candidates = " UNION ALL ".join([branch] * len(kol_ids))
            conds = [f"p.id IN ({candidates})"]
            params: list = [user_id]
            for kid in kol_ids:
                params.extend((kid, *hidden, depth))
        else:
            placeholders = ", ".join("?" * len(kol_ids))
            conds = [f"p.kol_id IN ({placeholders})", *visibility]
            params = [user_id, *kol_ids]
            if not platform:
                params.extend(hidden)
        if not include_secondary and not platform and not kol_id:
            # 默认隐藏次要大V的动态（全局 kols.secondary 或个人订阅 secondary）：
            # 避免连珠炮式发言刷屏时间线；特别关注（favorite）穿透始终显示
            # 点平台角标或指定大V时不隐藏次要，否则高频星球角标会空
            conds.append(
                "(s.favorite = 1 OR (COALESCE(k.secondary, 0) = 0 AND COALESCE(s.secondary, 0) = 0))"
            )
        if platform:
            conds.append("p.platform = ?")
            params.append(platform)
        if category_id:
            conds.append("k.category_id = ?")
            params.append(category_id)
        if q:
            escaped = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            conds.append("(p.title LIKE ? ESCAPE '\\' OR p.content LIKE ? ESCAPE '\\')")
            like = f"%{escaped}%"
            params.extend([like, like])
        if tag:
            # tags 列存 JSON 数组文本，按 JSON 编码后的元素边界匹配（%"标签"%）
            conds.append("p.tags LIKE ? ESCAPE '\\'")
            params.append(post_tag_like_pattern(tag))
        if favorite:
            conds.append("s.favorite = 1")
        if since_id:
            conds.append("p.id > ?")
            params.append(since_id)
            # 新帖检测只认近 48h 内发布的帖：回灌入库的旧帖 id 虽大，不该进「新动态」
            # 胶囊（与推送侧 STALE_HOURS 语义一致）。published_at 是北京时间文本，
            # datetime('now') 是 UTC，先 +8h 对齐再截到分钟
            conds.append(
                "p.published_at >= substr(datetime('now', '+8 hours', '-48 hours'), 1, 16)"
            )
        rows = _sanitize_post_detail(_normalize_post_tags(_normalize_post_images(self._rows(
            "SELECT p.*, k.name AS kol_name, k.category_id AS category_id, "
            "k.avatar_url AS avatar_url, k.external_id AS kol_external_id, "
            "c.name AS category_name, "
            "COALESCE(s.favorite, 0) AS favorite, "
            "COALESCE(s.hide_images, 0) AS _hide_images FROM posts p "
            "JOIN kols k ON k.id = p.kol_id "
            "LEFT JOIN categories c ON c.id = k.category_id "
            "LEFT JOIN subscriptions s ON s.kol_id = p.kol_id AND s.user_id = ? "
            # 按发布时间排序而非入库 id：大V置顶旧帖/解除隐藏/删帖后浮上来的
            # 首见旧帖会拿到最大 id，按 id 排会顶着动态页最前（推送侧有水位线，
            # 动态页只有这一道防线）
            f"WHERE {' AND '.join(conds)} ORDER BY p.published_at DESC, p.id DESC LIMIT ? OFFSET ?",
            (*params, limit, offset),
        ), db=self)))
        for row in rows:
            if row.pop("_hide_images"):
                row["images"] = []
        return rows

    def list_daily_posts(
        self, kol_ids: list[int], since: str, limit: int = 15, user_id: int | None = None
    ) -> list[dict]:
        """用户订阅大V在 since（北京时间 "YYYY-MM-DD HH:MM"）之后发布的帖，用于每日精选。

        按发布时间而非入库时间筛选：回灌入库的旧帖（fetched_at 是当天）不混进当日
        精选。published_at 与 since 同为北京钟面文本，直接字典序比较——不要经
        strftime（SQLite 会把北京时间当 UTC 解析，窗口漂 8 小时）。
        """
        if not kol_ids:
            return []
        placeholders = ", ".join("?" * len(kol_ids))
        return _sanitize_post_detail(_normalize_post_tags(_normalize_post_images(self._rows(
            "SELECT p.*, k.name AS kol_name, k.avatar_url AS avatar_url, "
            "c.name AS category_name, COALESCE(s.favorite, 0) AS favorite FROM posts p "
            "JOIN kols k ON k.id = p.kol_id "
            "LEFT JOIN categories c ON c.id = k.category_id "
            "LEFT JOIN subscriptions s ON s.kol_id = p.kol_id AND s.user_id = ? "
            f"WHERE p.kol_id IN ({placeholders}) AND p.published_at >= ? "
            "AND COALESCE(k.silent, 0) = 0 "
            "AND COALESCE(k.silent, 0) = 0 "
            "AND COALESCE(p.blocked, 0) = 0 "
            "AND COALESCE(p.hidden, 0) = 0 "
            "ORDER BY p.published_at DESC, p.id DESC LIMIT ?",
            (user_id, *kol_ids, since, limit),
        ), db=self)))

    def daily_report_users(self) -> list[dict]:
        """开启每日精选、启用通知且绑定过渠道的用户。"""
        return self._rows(
            "SELECT * FROM users WHERE notify_enabled = 1 AND daily_report = 1 "
            f"AND {_user_has_channel_sql()}"
        )

    def active_feishu_personal_user_ids(self) -> set[int]:
        return {
            row["user_id"]
            for row in self._rows(
                "SELECT user_id FROM feishu_personal_bots "
                "WHERE status = 'active' AND chat_id != ''"
            )
        }

    # ---- Push log ----
    def add_push_log(self, post_id: int, channel: str, status: str, error: str = "", user_id: int | None = None) -> int:
        return self._execute(
            "INSERT INTO push_logs (post_id, channel, status, error, user_id) VALUES (?, ?, ?, ?, ?)",
            (post_id, channel, status, redact_secrets(error), user_id),
        )

    # ---- 持久化错误日志（WARNING+，跨重启可查） ----
    ERROR_LOG_KEEP = 5000

    def record_error_log(self, level: str, logger: str, message: str) -> None:
        rowid = self._execute(
            "INSERT INTO error_logs (level, logger, message) VALUES (?, ?, ?)",
            (level.upper(), logger, redact_secrets(message)),
        )
        if rowid and rowid % 50 == 0:
            self._execute(
                "DELETE FROM error_logs WHERE id NOT IN "
                "(SELECT id FROM error_logs ORDER BY id DESC LIMIT ?)",
                (self.ERROR_LOG_KEEP,),
            )

    def list_error_logs(
        self, limit: int = 200, level: str | None = None, q: str | None = None
    ) -> list[dict]:
        conds, params = [], []
        if level:
            min_rank = {"DEBUG": 10, "INFO": 20, "WARNING": 30, "ERROR": 40, "CRITICAL": 50}[
                level.upper()
            ]
            conds.append(
                "CASE level WHEN 'DEBUG' THEN 10 WHEN 'INFO' THEN 20 WHEN 'WARNING' THEN 30 "
                "WHEN 'ERROR' THEN 40 WHEN 'CRITICAL' THEN 50 ELSE 0 END >= ?"
            )
            params.append(min_rank)
        if q:
            conds.append("(logger LIKE ? OR message LIKE ?)")
            like = f"%{q}%"
            params.extend([like, like])
        where = f"WHERE {' AND '.join(conds)}" if conds else ""
        return self._rows(
            f"SELECT id, level, logger, message, created_at FROM error_logs "
            f"{where} ORDER BY id DESC LIMIT ?",
            (*params, limit),
        )

    def list_push_logs(
        self,
        limit: int = 100,
        user_id: int | None = None,
        channel: str | None = None,
        status: str | None = None,
    ) -> list[dict]:
        conds, params = [], []
        if user_id is not None:
            conds.append("l.user_id = ?")
            params.append(user_id)
        if channel:
            conds.append("l.channel = ?")
            params.append(channel)
        if status:
            conds.append("l.status = ?")
            params.append(status)
        where = (" WHERE " + " AND ".join(conds)) if conds else ""
        return self._rows(
            "SELECT l.*, p.title, k.name AS kol_name, u.username AS user_name FROM push_logs l "
            "JOIN posts p ON p.id = l.post_id "
            "JOIN kols k ON k.id = p.kol_id "
            "LEFT JOIN users u ON u.id = l.user_id "
            f"{where} ORDER BY l.id DESC LIMIT ?",
            (*params, limit),
        )

    def list_failed_push_logs(self, since_hours: int = 24, limit: int = 2000) -> list[dict]:
        """最近 N 小时内失败的推送记录，含失败原因（用于重启后恢复重推）。"""
        return self._rows(
            "SELECT post_id, channel, user_id, error FROM push_logs "
            "WHERE status = 'failed' AND created_at >= datetime('now', ?) "
            "ORDER BY id DESC LIMIT ?",
            (f"-{since_hours} hours", limit),
        )

    def get_failed_push_error(self, post_id: int, channel: str, user_id: int | None) -> str:
        """最近一条失败推送的原始错误（重试成功前取用，写入日志便于追溯）。"""
        if user_id is not None:
            cond = "user_id = ?"
            params = (post_id, channel, user_id)
        else:
            cond = "user_id IS NULL"
            params = (post_id, channel)
        rows = self._rows(
            f"SELECT error FROM push_logs WHERE post_id = ? AND channel = ? AND {cond} "
            "AND status = 'failed' ORDER BY id DESC LIMIT 1",
            params,
        )
        return rows[0]["error"] if rows else ""

    def mark_failed_push_success(self, post_id: int, channel: str, user_id: int | None) -> None:
        """把最近一条失败推送标记为成功（重试成功后）。"""
        if user_id is not None:
            self._execute(
                "UPDATE push_logs SET status = 'success', error = '' WHERE id = ("
                "SELECT id FROM push_logs WHERE post_id = ? AND channel = ? "
                "AND user_id = ? AND status = 'failed' ORDER BY id DESC LIMIT 1)",
                (post_id, channel, user_id),
            )
        else:
            self._execute(
                "UPDATE push_logs SET status = 'success', error = '' WHERE id = ("
                "SELECT id FROM push_logs WHERE post_id = ? AND channel = ? "
                "AND user_id IS NULL AND status = 'failed' ORDER BY id DESC LIMIT 1)",
                (post_id, channel),
            )

    # ---- Settings ----
    def enqueue_hosted_image(self, source_url: str) -> bool:
        url = (source_url or "").strip()
        if not url:
            return False
        with self._lock:
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO hosted_images (source_url, status) VALUES (?, 'pending')",
                (url,),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def hosted_image_url(self, source_url: str) -> str:
        url = (source_url or "").strip()
        if not url:
            return ""
        rows = self._rows(
            "SELECT hosted_url FROM hosted_images WHERE source_url = ? AND status = 'ready' "
            "AND hosted_url != ''",
            (url,),
        )
        return (rows[0]["hosted_url"] if rows else "") or ""

    def hosted_image_url_by_hash(self, content_hash: str) -> str:
        digest = (content_hash or "").strip()
        if not digest:
            return ""
        rows = self._rows(
            "SELECT hosted_url FROM hosted_images WHERE content_hash = ? AND status = 'ready' "
            "AND hosted_url != '' LIMIT 1",
            (digest,),
        )
        return (rows[0]["hosted_url"] if rows else "") or ""

    def recent_mirrorable_image_rows(self, limit: int = 40) -> list[dict]:
        """最近的镜像源图（X / Truth Social），供图床缓慢回填。

        UNION ALL 双分支各自走 (platform, id DESC) 索引逆序扫，LIKE 只在
        命中平台内过滤，不再全表扫（批处理查询走只读连接不占写锁）。
        """
        return self._read_only_rows(
            "SELECT images FROM ("
            "SELECT id, images FROM posts WHERE platform = 'twitter' "
            "AND images LIKE '%twimg.com%' "
            "UNION ALL "
            "SELECT id, images FROM posts WHERE platform = 'truth' "
            "AND images LIKE '%truthsocial.com%'"
            ") ORDER BY id DESC LIMIT ?",
            (max(int(limit), 1),),
        )

    def list_untranslated_truth_posts(self, limit: int = 3, days: int = 1) -> list[dict]:
        """最近未翻译的 Truth 帖（content_src 为空），供后台低频回填。"""
        return self._rows(
            "SELECT id, title, content FROM posts "
            "WHERE platform = 'truth' AND content_src = '' AND length(content) >= 20 "
            "AND published_at >= datetime('now', ?) "
            "ORDER BY id DESC LIMIT ?",
            (f"-{int(days)} day", max(int(limit), 1)),
        )

    def set_post_translation(
        self, post_id: int, title: str, content: str, title_src: str, content_src: str
    ) -> None:
        self._execute(
            "UPDATE posts SET title = ?, content = ?, title_src = ?, content_src = ? WHERE id = ?",
            (to_simplified(title), to_simplified(content), title_src or "", content_src or "", int(post_id)),
        )

    def list_pending_hosted_images(self, limit: int = 8) -> list[dict]:
        from .imgbed import retry_cutoff

        cutoff = retry_cutoff()
        return self._rows(
            "SELECT source_url, hosted_url, content_hash, status, attempts, last_error, "
            "last_attempt_at FROM hosted_images "
            "WHERE status = 'pending' OR (status = 'failed' AND last_attempt_at <= ?) "
            "ORDER BY created_at LIMIT ?",
            (cutoff, max(int(limit), 1)),
        )

    def mark_hosted_image(
        self,
        source_url: str,
        *,
        status: str,
        hosted_url: str = "",
        content_hash: str = "",
        last_error: str = "",
    ) -> None:
        from .imgbed import utc_now

        self._execute(
            "UPDATE hosted_images SET status = ?, hosted_url = CASE WHEN ? != '' THEN ? ELSE hosted_url END, "
            "content_hash = CASE WHEN ? != '' THEN ? ELSE content_hash END, "
            "attempts = attempts + 1, last_error = ?, last_attempt_at = ? WHERE source_url = ?",
            (
                status,
                hosted_url,
                hosted_url,
                content_hash,
                content_hash,
                last_error,
                utc_now(),
                source_url,
            ),
        )

    def list_hosted_images_older_than(self, days: int, limit: int = 100) -> list[dict]:
        if days <= 0:
            return []
        return self._rows(
            "SELECT source_url, hosted_url FROM hosted_images "
            "WHERE created_at < datetime('now', ?) ORDER BY created_at LIMIT ?",
            (f"-{int(days)} days", max(int(limit), 1)),
        )

    def hosted_url_has_newer(self, hosted_url: str, days: int) -> bool:
        url = (hosted_url or "").strip()
        if not url or days <= 0:
            return False
        return bool(self._rows(
            "SELECT 1 FROM hosted_images WHERE hosted_url = ? "
            "AND created_at >= datetime('now', ?) LIMIT 1",
            (url, f"-{int(days)} days"),
        ))

    def delete_hosted_images(self, source_urls: list[str]) -> int:
        urls = [str(u).strip() for u in source_urls if str(u).strip()]
        if not urls:
            return 0
        placeholders = ",".join("?" * len(urls))
        with self._lock:
            cur = self._conn.execute(
                f"DELETE FROM hosted_images WHERE source_url IN ({placeholders})",
                urls,
            )
            self._conn.commit()
            return cur.rowcount

    def get_setting(self, key: str) -> str | None:
        reader = self._read_only_rows if str(key).startswith("ima_") else self._rows
        rows = reader("SELECT value FROM settings WHERE key = ?", (key,))
        return rows[0]["value"] if rows else None

    def set_setting(self, key: str, value: str) -> None:
        self._execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    def get_kol_price_cache(self, keys: list[tuple[str, str]]) -> dict[tuple[str, str], dict]:
        """批量读行情缓存：keys 为 (code, at) 列表，返回 {(code, at): row_dict}。

        合并成单条 IN 查询：逐对查询要打 N 次数据库锁，批量场景（盈亏页
        单次几十键）没必要。行值 IN 需 SQLite 3.15+；参数上限 999，超出分批。
        """
        uniq: list[tuple[str, str]] = []
        seen: set[tuple[str, str]] = set()
        for code, at in keys or []:
            key = (str(code or ""), str(at or ""))
            if not key[0] or key in seen:
                continue
            seen.add(key)
            uniq.append(key)
        out: dict[tuple[str, str], dict] = {}
        # 每对 2 个绑定参数：450 对 = 900 参数，老 SQLite（<3.32，默认上限 999）也放得下
        for i in range(0, len(uniq), 450):
            chunk = uniq[i:i + 450]
            rows = self._rows(
                "SELECT code, at, price, actual_at, fetched_ts FROM kol_price_cache "
                f"WHERE (code, at) IN ({','.join('(?,?)' for _ in chunk)})",
                [v for key in chunk for v in key],
            )
            for row in rows:
                out[(row["code"], row["at"])] = dict(row)
        return out

    def upsert_kol_price_cache(self, rows: list[dict]) -> None:
        """批量写行情缓存：rows 为 {code, at, price, actual_at} 列表。"""
        rows = [r for r in rows or [] if r.get("code") and r.get("price")]
        if not rows:
            return
        now_text = datetime.now(CN_TZ).strftime("%Y-%m-%d %H:%M:%S")
        now_ts = time.time()
        params = [
            (str(r["code"]), str(r.get("at") or ""), float(r["price"]),
             str(r.get("actual_at") or ""), now_text, now_ts)
            for r in rows
        ]
        with self._lock:
            self._conn.executemany(
                "INSERT INTO kol_price_cache (code, at, price, actual_at, fetched_at, fetched_ts) "
                "VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(code, at) DO UPDATE SET price = excluded.price, "
                "actual_at = excluded.actual_at, fetched_at = excluded.fetched_at, "
                "fetched_ts = excluded.fetched_ts",
                params,
            )
            self._conn.commit()

    # ---- 大V预估盈亏小时级缓存 ----
    # 有重算任务保证新鲜度的窗口集合：缓存读写只允许这些键，
    # 其余窗口（如 days=45）永远现算——落了缓存就没人刷，会永久陈旧
    PNL_CACHE_WINDOWS = (30, 60, 90)

    def get_kol_pnl_cache(self, kol_id: int, window_days: int) -> dict | None:
        """读单大V单窗口的预估盈亏缓存；未写返回 None。"""
        rows = self._rows(
            "SELECT payload, computed_at FROM kol_pnl_cache WHERE kol_id = ? AND window_days = ?",
            (int(kol_id), int(window_days)),
        )
        if not rows:
            return None
        try:
            payload = json.loads(rows[0]["payload"])
        except (TypeError, ValueError):
            return None
        return {"payload": payload, "computed_at": str(rows[0]["computed_at"] or "")}

    def upsert_kol_pnl_cache(self, kol_id: int, window_days: int, payload: dict) -> None:
        """覆盖写缓存：同 (kol_id, window_days) 键更新内容与计算时间戳。"""
        now_text = datetime.now(CN_TZ).strftime("%Y-%m-%d %H:%M:%S")
        self._execute(
            "INSERT INTO kol_pnl_cache (kol_id, window_days, payload, computed_at) "
            "VALUES (?, ?, ?, ?) "
            "ON CONFLICT(kol_id, window_days) DO UPDATE SET "
            "payload = excluded.payload, computed_at = excluded.computed_at",
            (int(kol_id), int(window_days), json.dumps(payload, ensure_ascii=False), now_text),
        )

    def delete_kol_pnl_cache(self, kol_id: int, window_days: int | None = None) -> None:
        """删除盈亏缓存行：指定 window_days 只删该窗口，不指定清该大V全部窗口。

        供小时重算在 build 返回 None（窗口内已无有效信号）时清理旧行——
        留着会让端点无限期回放最后一个 payload，时间越久越误导。"""
        if window_days is None:
            self._execute("DELETE FROM kol_pnl_cache WHERE kol_id = ?", (int(kol_id),))
        else:
            self._execute(
                "DELETE FROM kol_pnl_cache WHERE kol_id = ? AND window_days = ?",
                (int(kol_id), int(window_days)),
            )

    def delete_settings_prefix(self, prefix: str, below: str | None = None) -> int:
        """按前缀删除 settings 键，返回删除行数。

        below 给定时只删字典序小于 below 的键（时间戳形键名 YYYYMMDD_HH
        字典序即时间序，供调用方做滚动清理）。值全部参数化，无字符串拼接。"""
        if below is not None:
            sql = "DELETE FROM settings WHERE key LIKE ? AND key < ?"
            params = (prefix + "%", below)
        else:
            sql = "DELETE FROM settings WHERE key LIKE ?"
            params = (prefix + "%",)
        with self._lock:
            cur = self._conn.execute(sql, params)
            self._conn.commit()
            return cur.rowcount

    def set_settings_atomic(self, values: dict[str, str]) -> None:
        if not values:
            return
        sql = (
            "INSERT INTO settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value"
        )
        with self._lock:
            self._conn.execute("BEGIN")
            try:
                for key, value in values.items():
                    self._conn.execute(sql, (key, value))
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    # ---- 抓取代理池 ----
    def create_proxy_pool(
        self,
        name: str,
        kind: str = "static",
        extract_url: str = "",
        protocol: str = "http",
        expire_seconds: int = 0,
        refresh_interval_seconds: int = 0,
        enabled: bool = True,
    ) -> int:
        return self._execute(
            "INSERT INTO proxy_pools (name, kind, extract_url, protocol, "
            "expire_seconds, refresh_interval_seconds, enabled) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                name.strip(),
                kind,
                extract_url.strip(),
                protocol,
                int(expire_seconds or 0),
                int(refresh_interval_seconds or 0),
                1 if enabled else 0,
            ),
        )

    def get_proxy_pool(self, pool_id: int) -> dict | None:
        rows = self._rows("SELECT * FROM proxy_pools WHERE id = ?", (pool_id,))
        return rows[0] if rows else None

    def list_proxy_pools(self) -> list[dict]:
        return self._rows(
            "SELECT p.*, "
            "(SELECT COUNT(*) FROM proxies x WHERE x.pool_id = p.id) AS proxy_count "
            "FROM proxy_pools p ORDER BY p.id"
        )

    def update_proxy_pool(self, pool_id: int, **kwargs) -> None:
        allowed = {
            "name",
            "kind",
            "extract_url",
            "protocol",
            "expire_seconds",
            "refresh_interval_seconds",
            "enabled",
            "last_extract_at",
            "last_error",
        }
        sets = []
        params: list = []
        for key, value in kwargs.items():
            if key not in allowed:
                continue
            if key == "enabled":
                value = 1 if value else 0
            elif (
                key in {"name", "extract_url"}
                and isinstance(value, str)
            ):
                value = value.strip()
            sets.append(f"{key} = ?")
            params.append(value)
        if not sets:
            return
        params.append(pool_id)
        self._execute(
            f"UPDATE proxy_pools SET {', '.join(sets)} WHERE id = ?",
            params,
        )

    def delete_proxy_pool(self, pool_id: int) -> None:
        with self._lock:
            try:
                self._conn.execute("BEGIN")
                self._conn.execute("DELETE FROM proxies WHERE pool_id = ?", (pool_id,))
                self._conn.execute("DELETE FROM proxy_pools WHERE id = ?", (pool_id,))
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    def upsert_proxy(
        self,
        pool_id: int,
        protocol: str,
        host: str,
        port: int,
        username: str = "",
        password: str = "",
        source: str = "manual",
        expires_at: int | None = None,
    ) -> int:
        self._execute(
            "INSERT INTO proxies (pool_id, protocol, host, port, username, password, "
            "source, expires_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(pool_id, protocol, host, port, username) DO UPDATE SET "
            "password = excluded.password, "
            "expires_at = excluded.expires_at, "
            "source = excluded.source, "
            "status = 'unknown', "
            "fail_count = 0",
            (
                pool_id,
                protocol,
                host.strip(),
                int(port),
                username or "",
                password or "",
                source,
                expires_at,
            ),
        )
        rows = self._rows(
            "SELECT id FROM proxies WHERE pool_id = ? AND protocol = ? AND host = ? "
            "AND port = ? AND username = ?",
            (pool_id, protocol, host.strip(), int(port), username or ""),
        )
        return int(rows[0]["id"])

    def get_proxy(self, proxy_id: int) -> dict | None:
        rows = self._rows("SELECT * FROM proxies WHERE id = ?", (proxy_id,))
        return rows[0] if rows else None

    def list_proxies(self, pool_id: int | None = None) -> list[dict]:
        if pool_id is None:
            return self._rows("SELECT * FROM proxies ORDER BY id DESC")
        return self._rows(
            "SELECT * FROM proxies WHERE pool_id = ? ORDER BY id DESC", (pool_id,)
        )

    def delete_proxy(self, proxy_id: int) -> None:
        self._execute("DELETE FROM proxies WHERE id = ?", (proxy_id,))

    def delete_expired_extracted_proxies(self, now: int | None = None) -> int:
        ts = int(now if now is not None else time.time())
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM proxies WHERE source = 'extract' AND expires_at IS NOT NULL "
                "AND expires_at > 0 AND expires_at < ?",
                (ts,),
            )
            self._conn.commit()
            return cur.rowcount

    def list_usable_proxies(self, pool_id: int, now: int | None = None) -> list[dict]:
        ts = int(now if now is not None else time.time())
        return self._rows(
            "SELECT * FROM proxies WHERE pool_id = ? AND status IN ('unknown', 'ok') "
            "AND (expires_at IS NULL OR expires_at = 0 OR expires_at > ?) "
            "ORDER BY id",
            (pool_id, ts),
        )

    def mark_proxy_ok(self, proxy_id: int, now: int | None = None) -> None:
        ts = int(now if now is not None else time.time())
        self._execute(
            "UPDATE proxies SET status = 'ok', fail_count = 0, last_ok_at = ?, "
            "last_error = '' WHERE id = ?",
            (ts, proxy_id),
        )

    def mark_proxy_fail(
        self, proxy_id: int, error: str = "", dead_after: int = 3, now: int | None = None
    ) -> None:
        ts = int(now if now is not None else time.time())
        row = self.get_proxy(proxy_id)
        if row is None:
            return
        fails = int(row["fail_count"] or 0) + 1
        status = "dead" if fails >= dead_after else row["status"]
        if status != "dead" and row["status"] == "ok":
            status = "ok"
        self._execute(
            "UPDATE proxies SET fail_count = ?, status = ?, last_fail_at = ?, "
            "last_error = ? WHERE id = ?",
            (fails, status, ts, (error or "")[:300], proxy_id),
        )

    def update_post_tags(self, post_id: int, tags: list[str]) -> None:
        """回写单条贴文的标签（回填/纠错用），空列表持久化为 '[]'（已处理零命中）。"""
        tags_json = json.dumps(tags, ensure_ascii=False)
        self._execute("UPDATE posts SET tags = ? WHERE id = ?", (tags_json, post_id))

    def update_post_tags_llm(self, post_id: int, tags: list[str]) -> None:
        """LLM 打标回写：整体替换标签并标记该帖已经过 LLM 打标。

        llm_tagged 与「有无标签」独立：LLM 判定无标签（空数组）也算已处理，
        用于区分「未打标」与「打了但零命中」。规则回填走 update_post_tags，
        不打此标记。
        """
        tags_json = json.dumps(tags, ensure_ascii=False)
        self._execute(
            "UPDATE posts SET tags = ?, llm_tagged = 1 WHERE id = ?", (tags_json, post_id)
        )

    def merge_post_tags_llm(self, post_id: int, tags: list[str]) -> int:
        """LLM 打标结果与已有标签去重合并（已有在前、新标签补位），置 llm_tagged=1。

        总数截到 POST_TAGS_MAX。返回合并后的标签数。
        读-改-写全程持 _lock：RLock 可重入，锁内的 _rows/_execute 正常走；
        不持锁时多打标线程并发命中同一帖会互相丢标签（单语句原子不够）。
        """
        with self._lock:
            rows = self._rows("SELECT tags FROM posts WHERE id = ?", (post_id,))
            if not rows:
                return 0
            try:
                existing = json.loads(str(rows[0].get("tags") or "[]"))
            except ValueError:
                existing = []
            if not isinstance(existing, list):
                existing = []
            merged = [str(t) for t in existing if str(t)]
            for tag in tags or []:
                tag = str(tag)
                if tag and tag not in merged:
                    merged.append(tag)
            merged = merged[:POST_TAGS_MAX]
            self._execute(
                "UPDATE posts SET tags = ?, llm_tagged = 1 WHERE id = ?",
                (json.dumps(merged, ensure_ascii=False), post_id),
            )
            return len(merged)

    def merge_post_view_tags(self, post_id: int, tags: list[str]) -> int:
        """智囊团观点回流标签与已有标签去重合并（已有在前、新标签补位），截 POST_TAGS_MAX。

        与 merge_post_tags_llm 的唯一区别：不置 llm_tagged——那是 LLM 打标
        游标的属主标记，回流打标不把帖从 LLM 打标队列里偷走。
        读-改-写全程持 _lock（同 merge_post_tags_llm，防并发丢标签）。
        """
        with self._lock:
            rows = self._rows("SELECT tags FROM posts WHERE id = ?", (post_id,))
            if not rows:
                return 0
            try:
                existing = json.loads(str(rows[0].get("tags") or "[]"))
            except ValueError:
                existing = []
            if not isinstance(existing, list):
                existing = []
            merged = [str(t) for t in existing if str(t)]
            for tag in tags or []:
                tag = str(tag)
                if tag and tag not in merged:
                    merged.append(tag)
            merged = merged[:POST_TAGS_MAX]
            self._execute(
                "UPDATE posts SET tags = ? WHERE id = ?",
                (json.dumps(merged, ensure_ascii=False), post_id),
            )
            return len(merged)

    # ---- MX 实时消息 LLM 打标（app/mx_llm_tagging.py） ----

    def list_mx_posts_after(self, cursor: int, limit: int = 40) -> list[dict]:
        """取 id 大于游标的 MX 帖（id 升序，供 LLM 批量打标扫描）。

        blocked/hidden 的帖不取：它们不进任何展示与推送，由游标自然跳过，
        不浪费 LLM token。
        """
        return self._rows(
            "SELECT p.id, p.platform, p.external_id, p.title, p.content, "
            "p.published_at, k.name AS kol_name FROM posts p "
            "JOIN kols k ON k.id = p.kol_id "
            "WHERE p.platform = 'mx' AND p.id > ? "
            "AND COALESCE(p.blocked, 0) = 0 AND COALESCE(p.hidden, 0) = 0 "
            "ORDER BY p.id ASC LIMIT ?",
            (int(cursor), int(limit)),
        )

    def count_mx_pending_by_kol(self) -> list[dict]:
        """每个 MX 大V 的未 LLM 打标消息数（blocked/hidden 不算），含 0 条的大V。

        手动打标弹窗用：按未打标数降序、同名再按名称排，便于优先处理积压大户。
        """
        return self._rows(
            "SELECT k.id AS kol_id, k.name AS name, k.enabled AS enabled, "
            "COUNT(p.id) AS pending FROM kols k "
            "LEFT JOIN posts p ON p.kol_id = k.id AND p.platform = 'mx' "
            "AND COALESCE(p.blocked, 0) = 0 AND COALESCE(p.hidden, 0) = 0 "
            "AND COALESCE(p.llm_tagged, 0) = 0 "
            "WHERE k.platform = 'mx' "
            "GROUP BY k.id, k.name, k.enabled "
            "ORDER BY pending DESC, k.name ASC"
        )

    def count_mx_pending_total(self) -> int:
        """全部 MX 帖的未 LLM 打标消息总数（blocked/hidden 不算）。"""
        rows = self._rows(
            "SELECT COUNT(*) AS n FROM posts p "
            "WHERE p.platform = 'mx' AND COALESCE(p.blocked, 0) = 0 "
            "AND COALESCE(p.hidden, 0) = 0 AND COALESCE(p.llm_tagged, 0) = 0"
        )
        return int(rows[0]["n"]) if rows else 0

    def list_mx_pending_posts(self, kol_ids: list[int] | None, limit: int) -> list[dict]:
        """取待 LLM 打标的 MX 帖（未打标、未拦截/隐藏，id 升序=最旧优先）。

        kol_ids 为 None 时不限大V（试打用）；否则只取指定大V（手动打标用）。
        limit ≤ 0 表示不限条数（手动打标已放开总量上限）。
        行结构与 list_mx_posts_after 一致，另带 kol_id。
        """
        sql = (
            "SELECT p.id, p.platform, p.external_id, p.title, p.content, "
            "p.published_at, p.kol_id, k.name AS kol_name FROM posts p "
            "JOIN kols k ON k.id = p.kol_id "
            "WHERE p.platform = 'mx' AND COALESCE(p.llm_tagged, 0) = 0 "
            "AND COALESCE(p.blocked, 0) = 0 AND COALESCE(p.hidden, 0) = 0 "
        )
        params: list = []
        if kol_ids:
            placeholders = ",".join("?" for _ in kol_ids)
            sql += f"AND p.kol_id IN ({placeholders}) "
            params.extend(int(kid) for kid in kol_ids)
        sql += "ORDER BY p.id ASC"
        if limit and int(limit) > 0:
            sql += " LIMIT ?"
            params.append(int(limit))
        return self._rows(sql, params)

    # ---- MX 大V实时观点 ----

    # ---- MX 房间分组（多房间合并，spec 2026-11-16）----

    def list_mx_room_groups(self, enabled_only: bool = False) -> list[dict]:
        """列房间分组（含成员明细/成员数）；enabled_only 供观看端，False 供管理端。"""
        rows = self._rows(
            "SELECT * FROM mx_room_groups" + (" WHERE enabled = 1" if enabled_only else "")
            + " ORDER BY id"
        )
        for r in rows:
            r["member_ids"] = [
                int(m["kol_id"]) for m in self._rows(
                    "SELECT kol_id FROM mx_room_group_members WHERE group_id = ? ORDER BY kol_id",
                    (r["id"],),
                )
            ]
        return rows

    def get_mx_room_group(self, group_id: int) -> dict | None:
        rows = self._rows("SELECT * FROM mx_room_groups WHERE id = ?", (int(group_id),))
        if not rows:
            return None
        group = rows[0]
        group["member_ids"] = [
            int(m["kol_id"]) for m in self._rows(
                "SELECT kol_id FROM mx_room_group_members WHERE group_id = ? ORDER BY kol_id",
                (group["id"],),
            )
        ]
        return group

    def create_mx_room_group(self, name: str, member_ids: list[int],
                             push_mode: str = "merged") -> int:
        """建组：成员去重入组（存在性/启用性由管理端校验，这里只管存储）。"""
        name = str(name or "").strip()
        with self._lock:
            try:
                self._conn.execute("BEGIN")
                cur = self._conn.execute(
                    "INSERT INTO mx_room_groups (name, push_mode) VALUES (?, ?)",
                    (name, push_mode if push_mode in ("merged", "per_room") else "merged"),
                )
                group_id = int(cur.lastrowid)
                for kol_id in sorted({int(i) for i in member_ids}):
                    self._conn.execute(
                        "INSERT OR IGNORE INTO mx_room_group_members (group_id, kol_id) VALUES (?, ?)",
                        (group_id, kol_id),
                    )
                self._conn.execute("COMMIT")
                return group_id
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        # sqlite3.IntegrityError 在 with 外抛（重名 UNIQUE）：调用方转 409

    def update_mx_room_group(self, group_id: int, name: str | None = None,
                             enabled: bool | None = None, push_mode: str | None = None) -> bool:
        """改名/启停/推送模式；组不存在返回 False。"""
        sets, params = [], []
        if name is not None and str(name).strip():
            sets.append("name = ?")
            params.append(str(name).strip())
        if enabled is not None:
            sets.append("enabled = ?")
            params.append(1 if enabled else 0)
        if push_mode is not None:
            sets.append("push_mode = ?")
            params.append(push_mode if push_mode in ("merged", "per_room") else "merged")
        if not sets:
            return self.get_mx_room_group(group_id) is not None
        params.append(int(group_id))
        with self._lock:
            cur = self._conn.execute(
                f"UPDATE mx_room_groups SET {', '.join(sets)} WHERE id = ?", tuple(params)
            )
            self._conn.commit()
        return cur.rowcount > 0

    def replace_mx_room_group_members(self, group_id: int, member_ids: list[int]) -> bool:
        """全量替换成员（单事务防中间态）；组不存在返回 False。"""
        if not self.get_mx_room_group(group_id):
            return False
        with self._lock:
            try:
                self._conn.execute("BEGIN")
                self._conn.execute(
                    "DELETE FROM mx_room_group_members WHERE group_id = ?", (int(group_id),)
                )
                for kol_id in sorted({int(i) for i in member_ids}):
                    self._conn.execute(
                        "INSERT OR IGNORE INTO mx_room_group_members (group_id, kol_id) "
                        "VALUES (?, ?)",
                        (int(group_id), kol_id),
                    )
                self._conn.execute("COMMIT")
                return True
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def delete_mx_room_group(self, group_id: int) -> bool:
        """删组（级联删成员）：组是纯叠加层无历史资产，硬删。"""
        with self._lock:
            try:
                self._conn.execute("BEGIN")
                cur = self._conn.execute(
                    "DELETE FROM mx_room_groups WHERE id = ?", (int(group_id),)
                )
                self._conn.execute(
                    "DELETE FROM mx_room_group_members WHERE group_id = ?", (int(group_id),)
                )
                self._conn.execute("COMMIT")
                return cur.rowcount > 0
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def mx_room_group_member_ids(self, group_id: int) -> list[int]:
        """组成员的 kol_id（观看端过滤用；空组返回空列表）。"""
        return [
            int(r["kol_id"]) for r in self._rows(
                "SELECT kol_id FROM mx_room_group_members WHERE group_id = ? ORDER BY kol_id",
                (int(group_id),),
            )
        ]

    def upsert_mx_view_batch(self, trading_day, snapshot_at, kind, status="running",
                             message_count=0, error="") -> int:
        self._execute(
            "INSERT INTO mx_view_batches (trading_day, snapshot_at, kind, status, message_count, error) "
            "VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(trading_day, snapshot_at, kind) DO UPDATE SET "
            "status = excluded.status, message_count = excluded.message_count, error = excluded.error",
            (trading_day, snapshot_at, kind, status, int(message_count), str(error or "")),
        )
        rows = self._rows(
            "SELECT id FROM mx_view_batches WHERE trading_day = ? AND snapshot_at = ? AND kind = ?",
            (trading_day, snapshot_at, kind),
        )
        return int(rows[0]["id"])

    def has_done_mx_view_batch(self, trading_day, snapshot_at) -> bool:
        """该 (交易日, 快照时刻) 是否已有 done 批（回填跳过用，不限 kind）。"""
        rows = self._rows(
            "SELECT 1 FROM mx_view_batches "
            "WHERE trading_day = ? AND snapshot_at = ? AND status = 'done' LIMIT 1",
            (trading_day, snapshot_at),
        )
        return bool(rows)

    def delete_mx_view_day(self, trading_day: str) -> int:
        """删除指定交易日的全部观点研判数据（覆盖回填用）。

        先删 mx_opinions / mx_view_snapshots 再删 mx_view_batches，
        返回删除的批次数。
        """
        self._execute("DELETE FROM mx_opinions WHERE trading_day = ?", (trading_day,))
        self._execute("DELETE FROM mx_view_snapshots WHERE trading_day = ?", (trading_day,))
        rows = self._rows("SELECT COUNT(*) AS n FROM mx_view_batches WHERE trading_day = ?", (trading_day,))
        self._execute("DELETE FROM mx_view_batches WHERE trading_day = ?", (trading_day,))
        return _to_int(rows[0]["n"]) if rows else 0

    def purge_old_mx_view_batches(self, keep_days: int = 30) -> int:
        """按天保留期清理 mx_view_batches（默认 30 天，对齐回填窗口上限）。

        更早的批次行只剩审计价值，滚动删掉防表无限增长。trading_day 为
        YYYY-MM-DD 字符串，字典序比较即日期比较。返回删除行数。
        cutoff 按北京时间算：trading_day 是北京日期，非北京时区部署下
        datetime.now() 会把保留期边界偏移数小时。
        """
        cutoff = (datetime.now(CN_TZ) - timedelta(days=int(keep_days))).strftime("%Y-%m-%d")
        rows = self._rows("SELECT COUNT(*) AS n FROM mx_view_batches WHERE trading_day < ?", (cutoff,))
        if not rows or not int(rows[0]["n"]):
            return 0
        self._execute("DELETE FROM mx_view_batches WHERE trading_day < ?", (cutoff,))
        return int(rows[0]["n"])

    def purge_old_mx_opinions(self, keep_days: int = 120) -> int:
        """按天保留期清理 mx_opinions 与 mx_view_snapshots，返回删除行数（两表合计）。

        默认 120 天 = 预估持仓/盈亏最大回放窗口 90 天 + 30 天余量；批次表
        另有 30 天保留（purge_old_mx_view_batches），更早的快照本就没有
        可用回看入口（feed 依赖批次 meta 拼 seq）。两表不清理会随研判每天
        无限增长。cutoff 口径同 purge_old_mx_view_batches（北京日期）。"""
        cutoff = (datetime.now(CN_TZ) - timedelta(days=int(keep_days))).strftime("%Y-%m-%d")
        removed = 0
        with self._lock:
            cur = self._conn.execute("DELETE FROM mx_opinions WHERE trading_day < ?", (cutoff,))
            removed += cur.rowcount
            cur = self._conn.execute("DELETE FROM mx_view_snapshots WHERE trading_day < ?", (cutoff,))
            removed += cur.rowcount
            self._conn.commit()
        return removed

    def abort_stale_mx_view_batches(self) -> int:
        """启动清理：进程中断（重启/OOM）遗留的 running 批收尾为 aborted，
        状态页不再永久「运行中」、batches_today 不虚高。返回收尾行数。"""
        rows = self._rows("SELECT COUNT(*) AS n FROM mx_view_batches WHERE status = 'running'")
        self._execute(
            "UPDATE mx_view_batches SET status = 'aborted', "
            "error = '进程中断，启动时收尾' WHERE status = 'running'"
        )
        return _to_int(rows[0]["n"]) if rows else 0

    def finish_mx_view_batch(self, batch_id, status, message_count=0, error="") -> None:
        self._execute(
            "UPDATE mx_view_batches SET status = ?, message_count = ?, error = ? WHERE id = ?",
            (status, int(message_count), str(error or ""), int(batch_id)),
        )

    def replace_mx_opinions(self, batch_id, opinions: list[dict]) -> int:
        """整批替换该批次的观点（重跑同批先清后插，满足 UNIQUE 约束）。

        观点元素不携带 trading_day/snapshot_at（接口约定），交易日与快照时刻
        取自批次记录；元素显式给出时以元素为准。
        DELETE + INSERT 包进单事务：中断回滚不留「删了没插回」的半批脏数据，
        executemany 一次提交，避免每行一次 fsync。
        """
        batch_id = int(batch_id)
        with self._lock:
            self._conn.execute("BEGIN")
            try:
                batch = self._conn.execute(
                    "SELECT trading_day, snapshot_at FROM mx_view_batches WHERE id = ?", (batch_id,)
                ).fetchall()
                batch_day = str(batch[0]["trading_day"]) if batch else ""
                batch_at = str(batch[0]["snapshot_at"]) if batch else ""
                self._conn.execute("DELETE FROM mx_opinions WHERE batch_id = ?", (batch_id,))
                self._conn.executemany(
                    "INSERT OR IGNORE INTO mx_opinions (batch_id, trading_day, snapshot_at, kol_id, "
                    "target_type, target_name, direction, action, confidence, summary, "
                    "evidence_post_ids, occurred_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    [
                        (
                            batch_id, str(op.get("trading_day") or batch_day),
                            str(op.get("snapshot_at") or batch_at), int(op["kol_id"]),
                            str(op["target_type"]), str(op["target_name"]), str(op["direction"]),
                            str(op.get("action") or ""), str(op.get("confidence") or "high"),
                            str(op.get("summary") or ""),
                            json.dumps([int(i) for i in op.get("evidence_post_ids") or []]),
                            str(op.get("occurred_at") or ""),
                        )
                        for op in opinions or []
                    ],
                )
                cur = self._conn.execute(
                    "SELECT COUNT(*) AS n FROM mx_opinions WHERE batch_id = ?", (batch_id,)
                )
                count = int(cur.fetchone()["n"])
                self._conn.commit()
                return count
            except Exception:
                self._conn.rollback()
                raise

    def list_mx_opinions(self, trading_day, up_to_at=None, after_id: int = 0,
                         kol_ids: list[int] | None = None) -> list[dict]:
        """当日观点明细；kol_ids 非空时按集合过滤（房间分组视图用），
        None=不过滤（既有调用零改动）。"""
        sql = (
            "SELECT o.*, k.name AS kol_name, k.avatar_url, COALESCE(k.priority, 0) AS kol_priority "
            "FROM mx_opinions o JOIN kols k ON k.id = o.kol_id WHERE o.trading_day = ?"
        )
        params: list = [trading_day]
        if up_to_at:
            sql += " AND o.snapshot_at <= ?"
            params.append(up_to_at)
        if after_id:
            sql += " AND o.id > ?"
            params.append(int(after_id))
        if kol_ids is not None:
            if not kol_ids:
                return []  # 空集合=组无成员，语义上无观点（不出全量）
            sql += f" AND o.kol_id IN ({','.join('?' * len(kol_ids))})"
            params.extend(int(i) for i in kol_ids)
        sql += " ORDER BY o.snapshot_at ASC, o.occurred_at ASC, o.id ASC"
        return self._rows(sql, tuple(params))

    def list_mx_opinions_for_kol(self, kol_id, since_day: str = "") -> list[dict]:
        """单大V跨天观点回放：近 N 个自然日内按发生时间升序（同 list_mx_opinions 序）。

        预估持仓（mx_kol_holdings）唯一数据源：排序键必须与聚合同口径，
        occurred_at 缺失时按 snapshot_at 天序兜底，id 最终兜底。
        窗口下界由调用方按北京时间算好传入（SQLite date('now') 是 UTC，
        北京 00:00-07:59 两者差一天，会让观点源与标签源窗口边界错位）。
        """
        since_day = str(since_day or "").strip() or (
            (datetime.now(CN_TZ) - timedelta(days=30)).strftime("%Y-%m-%d")
        )
        sql = (
            "SELECT o.*, k.name AS kol_name, k.avatar_url FROM mx_opinions o "
            "JOIN kols k ON k.id = o.kol_id WHERE o.kol_id = ? AND o.trading_day >= ? "
            "ORDER BY o.trading_day ASC, o.occurred_at ASC, o.snapshot_at ASC, o.id ASC"
        )
        return self._rows(sql, (int(kol_id), since_day))

    def list_mx_action_tag_posts_for_kol(self, kol_id, since_day, action_tags) -> list[dict]:
        """单大V窗口内标签含操作词的 MX 消息（预估持仓的标签补充信号源）。

        标签打标是独立 LLM 管线，覆盖消息比观点研判窗口更全；LLM 研判漏提
        操作时，标签里的操作词（同一张词表）可补位。posts.tags 按元素边界
        LIKE 匹配任一操作词；blocked/hidden/停用大V排除。时间升序，tags 已
        解析为列表。
        """
        action_tags = [str(t).strip() for t in (action_tags or []) if str(t).strip()]
        if not action_tags:
            return []
        likes = " OR ".join("p.tags LIKE ? ESCAPE '\\'" for _ in action_tags)
        sql = (
            "SELECT p.id, substr(p.published_at, 1, 10) AS trading_day, p.published_at, "
            "p.content, p.tags FROM posts p JOIN kols k ON k.id = p.kol_id "
            "WHERE p.platform = 'mx' AND p.kol_id = ? AND substr(p.published_at, 1, 10) >= ? "
            "AND COALESCE(p.blocked, 0) = 0 AND COALESCE(p.hidden, 0) = 0 AND k.enabled = 1 "
            f"AND ({likes}) ORDER BY p.published_at ASC, p.id ASC"
        )
        rows = self._rows(sql, (int(kol_id), str(since_day),
                                *[post_tag_like_pattern(t) for t in action_tags]))
        return _normalize_post_tags(rows)

    def upsert_mx_view_snapshot(self, trading_day, snapshot_at, seq, kind, payload: dict, batch_id=0) -> None:
        self._execute(
            "INSERT INTO mx_view_snapshots (trading_day, snapshot_at, seq, kind, payload, batch_id) "
            "VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(trading_day, snapshot_at) DO UPDATE SET "
            "seq = excluded.seq, kind = excluded.kind, payload = excluded.payload, "
            "batch_id = excluded.batch_id, created_at = datetime('now')",
            (trading_day, snapshot_at, int(seq), kind,
             json.dumps(payload, ensure_ascii=False), int(batch_id)),
        )

    def _parse_snapshot_row(self, row) -> dict:
        snap = dict(row)
        try:
            snap["payload"] = json.loads(snap.get("payload") or "{}")
        except ValueError:
            snap["payload"] = {}
        return snap

    def list_mx_view_snapshots(self, trading_day) -> list[dict]:
        rows = self._rows(
            "SELECT * FROM mx_view_snapshots WHERE trading_day = ? ORDER BY snapshot_at ASC",
            (trading_day,),
        )
        return [self._parse_snapshot_row(r) for r in rows]

    def list_mx_view_snapshot_meta(self, trading_day) -> list[dict]:
        """轻量快照元数据（不解析 payload JSON）：调度 tick 与 /mx-views/day 用。"""
        return self._rows(
            "SELECT snapshot_at, seq, kind, "
            "COALESCE(json_extract(payload, '$.message_count'), 0) AS message_count "
            "FROM mx_view_snapshots WHERE trading_day = ? ORDER BY snapshot_at ASC",
            (trading_day,),
        )

    def get_mx_view_snapshot(self, trading_day, snapshot_at):
        rows = self._rows(
            "SELECT * FROM mx_view_snapshots WHERE trading_day = ? AND snapshot_at = ?",
            (trading_day, snapshot_at),
        )
        return self._parse_snapshot_row(rows[0]) if rows else None

    def mx_view_days(self) -> list[dict]:
        return self._rows(
            "SELECT trading_day, COUNT(*) AS snapshots FROM mx_view_snapshots "
            "GROUP BY trading_day ORDER BY trading_day DESC LIMIT 60"
        )

    def mx_opinion_days(self) -> list[str]:
        """全部含观点的交易日（无 LIMIT，mx_opinions 保留期内全量）。

        标的名拆分迁移等一次性全量扫描必须用这个，不能用 mx_view_days：
        那个带 LIMIT 60（页面下拉用），迁移只扫 60 天会让更老的天漏拆、
        且完成标记照落永不重跑。"""
        return [str(r["trading_day"]) for r in self._rows(
            "SELECT DISTINCT trading_day FROM mx_opinions ORDER BY trading_day DESC"
        )]

    def get_mx_view_cursor(self) -> int:
        raw = self.get_setting("mx_view_cursor")
        try:
            return int(raw or 0)
        except (TypeError, ValueError):
            return 0

    def set_mx_view_cursor(self, value: int) -> None:
        self.set_setting("mx_view_cursor", str(int(value)))

    def list_mx_posts_in_window(self, day, start_hhmm, end_hhmm, after_id=0,
                                kol_ids=None, limit=600) -> list[dict]:
        """取某天某快照窗口内的 MX 消息（(start, end] 半开区间，HH:MM 字典序比较）。

        blocked/hidden 不取（与打标游标同口径）；停用大V一并排除（设置里可能
        还残留其 id，避免停用后消息仍送 LLM 研判计费）；id > after_id 由游标保证不重扫。
        MX 日消息量千条级，substr 过滤不走索引可接受。
        """
        sql = (
            "SELECT p.id, p.external_id, p.title, p.content, p.published_at, p.kol_id, k.name AS kol_name "
            "FROM posts p JOIN kols k ON k.id = p.kol_id "
            "WHERE p.platform = 'mx' AND substr(p.published_at, 1, 10) = ? "
            "AND substr(p.published_at, 12, 5) > ? AND substr(p.published_at, 12, 5) <= ? "
            "AND p.id > ? AND COALESCE(p.blocked, 0) = 0 AND COALESCE(p.hidden, 0) = 0 "
            "AND k.enabled = 1"
        )
        params: list = [day, start_hhmm, end_hhmm, int(after_id)]
        if kol_ids:
            sql += " AND p.kol_id IN (%s)" % ",".join("?" for _ in kol_ids)
            params.extend(int(i) for i in kol_ids)
        sql += " ORDER BY p.id ASC LIMIT ?"
        params.append(int(limit))
        return self._rows(sql, tuple(params))

    def has_mx_posts_in_window(self, day, start_hhmm, end_hhmm, after_id=0, kol_ids=None) -> bool:
        """窗口 (start, end] 内、游标之后是否还有可研判消息（同 list_mx_posts_in_window
        的过滤口径：blocked/hidden/停用大V 一并排除）。

        调度 tick 先查这个再决定是否建批次：静默期无新消息直接返回，
        不再每分钟制造一条空批次行。EXISTS 命中即返回，代价可忽略。
        """
        sql = (
            "SELECT 1 FROM posts p JOIN kols k ON k.id = p.kol_id "
            "WHERE p.platform = 'mx' AND substr(p.published_at, 1, 10) = ? "
            "AND substr(p.published_at, 12, 5) > ? AND substr(p.published_at, 12, 5) <= ? "
            "AND p.id > ? AND COALESCE(p.blocked, 0) = 0 AND COALESCE(p.hidden, 0) = 0 "
            "AND k.enabled = 1"
        )
        params: list = [day, start_hhmm, end_hhmm, int(after_id)]
        if kol_ids:
            sql += " AND p.kol_id IN (%s)" % ",".join("?" for _ in kol_ids)
            params.extend(int(i) for i in kol_ids)
        sql += " LIMIT 1"
        return bool(self._rows(sql, tuple(params)))

    def max_mx_opinion_id(self, trading_day) -> int:
        """某交易日观点的最大 id（无观点返回 0）；/mx-views/feed 增量拉取用。"""
        rows = self._rows("SELECT COALESCE(MAX(id), 0) AS m FROM mx_opinions WHERE trading_day = ?",
                          (trading_day,))
        return int(rows[0]["m"]) if rows else 0

    def get_mx_view_target_detail(self, trading_day, target_type, target_name, up_to_at=None,
                                  kol_ids: list[int] | None = None):
        """题材/个股下钻：多空大V分组（各取最新一条）+ 观点时间线（含证据原帖全文）。
        kol_ids 非空按集合过滤（房间分组视图），None=不过滤。"""
        sql = ("SELECT o.*, k.name AS kol_name, k.avatar_url FROM mx_opinions o "
               "JOIN kols k ON k.id = o.kol_id WHERE o.trading_day = ? "
               "AND o.target_type = ? AND o.target_name = ?")
        params: list = [trading_day, target_type, target_name]
        if up_to_at:
            sql += " AND o.snapshot_at <= ?"
            params.append(up_to_at)
        if kol_ids is not None:
            if not kol_ids:
                return None  # 空组：该标的必无观点，短路不查
            sql += f" AND o.kol_id IN ({','.join('?' * len(kol_ids))})"
            params.extend(int(i) for i in kol_ids)
        sql += " ORDER BY o.snapshot_at ASC, o.occurred_at ASC, o.id ASC"
        rows = self._rows(sql, tuple(params))
        if not rows:
            return None
        latest: dict[int, dict] = {}
        for r in rows:  # 升序遍历，后者覆盖前者=最新
            latest[int(r["kol_id"])] = r

        def _kol_block(direction):
            kols = []
            for r in latest.values():
                if r["direction"] != direction:
                    continue
                kols.append({
                    "kol_id": int(r["kol_id"]), "name": r["kol_name"],
                    "avatar": r["avatar_url"] or "", "at": r["snapshot_at"],
                    "action": r["action"] or "", "summary": r["summary"] or "",
                    "occurred_at": r["occurred_at"] or "",
                })
            kols.sort(key=lambda x: x["occurred_at"], reverse=True)
            return {"count": len(kols), "kols": kols}

        timeline = []
        post_ids = []
        for r in rows:
            ev = json.loads(r["evidence_post_ids"] or "[]")
            post_ids.extend(ev)
            timeline.append({
                "snapshot_at": r["snapshot_at"], "kol_id": int(r["kol_id"]),
                "kol_name": r["kol_name"], "avatar": r["avatar_url"] or "",
                "direction": r["direction"], "action": r["action"] or "",
                "summary": r["summary"] or "", "occurred_at": r["occurred_at"] or "",
                "evidence": ev,
            })
        evidence = []
        unique_ids = list(dict.fromkeys(post_ids))  # 观点间证据常重复，IN 参数去重
        if unique_ids:
            marks = ",".join("?" for _ in unique_ids)
            # 证据原帖与正常列表同口径：被拦截/隐藏的帖不下发内容（缺行即从时间线剔除）
            for p in self._rows(
                f"SELECT p.id, p.content, p.published_at, k.name AS author FROM posts p "
                f"JOIN kols k ON k.id = p.kol_id WHERE p.id IN ({marks}) "
                f"AND COALESCE(p.blocked,0)=0 AND COALESCE(p.hidden,0)=0",
                tuple(unique_ids),
            ):
                evidence.append({
                    "post_id": int(p["id"]), "author": p["author"],
                    "time": p["published_at"], "content": (p["content"] or "")[:800],
                })
        ev_by_id = {e["post_id"]: e for e in evidence}
        for item in timeline:
            item["evidence"] = [ev_by_id[i] for i in item["evidence"] if i in ev_by_id]
        return {
            "trading_day": trading_day, "type": target_type, "name": target_name,
            "bull": _kol_block("bull"), "bear": _kol_block("bear"),
            "neutral": _kol_block("neutral"), "timeline": timeline,
        }

    def get_mx_view_kol_detail(self, kol_id, trading_day, up_to_at=None):
        """大V下钻：其 ≤at 的全部观点（附证据原帖）。"""
        sql = ("SELECT o.*, k.name AS kol_name, k.avatar_url FROM mx_opinions o "
               "JOIN kols k ON k.id = o.kol_id WHERE o.trading_day = ? AND o.kol_id = ?")
        params: list = [trading_day, int(kol_id)]
        if up_to_at:
            sql += " AND o.snapshot_at <= ?"
            params.append(up_to_at)
        sql += " ORDER BY o.snapshot_at ASC, o.occurred_at ASC, o.id ASC"
        rows = self._rows(sql, tuple(params))
        if not rows:
            return None
        post_ids = []
        timeline = []
        for r in rows:
            ev = json.loads(r["evidence_post_ids"] or "[]")
            post_ids.extend(ev)
            timeline.append({
                "snapshot_at": r["snapshot_at"], "kol_id": int(r["kol_id"]),
                "kol_name": r["kol_name"], "avatar": r["avatar_url"] or "",
                "target_type": r["target_type"],
                "target_name": r["target_name"], "direction": r["direction"],
                "action": r["action"] or "", "summary": r["summary"] or "",
                "occurred_at": r["occurred_at"] or "", "evidence": ev,
            })
        evidence = []
        if post_ids:
            marks = ",".join("?" for _ in set(post_ids))
            # 证据原帖与正常列表同口径：被拦截/隐藏的帖不下发内容（缺行即从时间线剔除）
            for p in self._rows(
                f"SELECT p.id, p.content, p.published_at, k.name AS author FROM posts p "
                f"JOIN kols k ON k.id = p.kol_id WHERE p.id IN ({marks}) "
                f"AND COALESCE(p.blocked,0)=0 AND COALESCE(p.hidden,0)=0",
                tuple(set(post_ids)),
            ):
                evidence.append({
                    "post_id": int(p["id"]), "author": p["author"],
                    "time": p["published_at"], "content": (p["content"] or "")[:800],
                })
        ev_by_id = {e["post_id"]: e for e in evidence}
        for item in timeline:
            item["evidence"] = [ev_by_id[i] for i in item["evidence"] if i in ev_by_id]
        return {
            "kol": {"kol_id": int(kol_id), "name": rows[0]["kol_name"],
                    "avatar": rows[0]["avatar_url"] or ""},
            "trading_day": trading_day, "timeline": timeline,
        }

    # ---- 持股研判：用户持股（用户侧筛选指针，不触碰共享数据） ----
    def list_user_holdings(self, user_id: int) -> list[dict]:
        """该用户的持股清单，添加时间倒序（新持仓在前）。"""
        return self._rows(
            "SELECT id, target_type, target_name, note, created_at, updated_at "
            "FROM user_holdings WHERE user_id = ? ORDER BY created_at DESC, id DESC",
            (int(user_id),),
        )

    def get_user_holding(self, user_id: int, holding_id: int) -> dict | None:
        rows = self._rows(
            "SELECT id, target_type, target_name, note, created_at, updated_at "
            "FROM user_holdings WHERE user_id = ? AND id = ?",
            (int(user_id), int(holding_id)),
        )
        return rows[0] if rows else None

    def count_user_holdings(self, user_id: int) -> int:
        rows = self._rows(
            "SELECT COUNT(*) AS c FROM user_holdings WHERE user_id = ?", (int(user_id),)
        )
        return int(rows[0]["c"]) if rows else 0

    def add_user_holding(self, user_id: int, target_type: str, target_name: str,
                         note: str = "") -> int:
        try:
            return self._execute(
                "INSERT INTO user_holdings (user_id, target_type, target_name, note) "
                "VALUES (?, ?, ?, ?)",
                (int(user_id), target_type, target_name, note),
            )
        except sqlite3.IntegrityError:
            raise ValueError(f"持股已存在: {target_name}") from None

    def update_user_holding(self, user_id: int, holding_id: int, fields: dict) -> None:
        """部分更新（字段已在校验层白名单过滤）；改名撞唯一约束抛 ValueError。"""
        sets = ", ".join(f"{key} = ?" for key in fields)
        params = list(fields.values()) + [int(user_id), int(holding_id)]
        try:
            self._execute(
                f"UPDATE user_holdings SET {sets}, updated_at = datetime('now') "
                "WHERE user_id = ? AND id = ?",
                tuple(params),
            )
        except sqlite3.IntegrityError:
            raise ValueError("持股已存在") from None

    def delete_user_holding(self, user_id: int, holding_id: int) -> None:
        self._execute(
            "DELETE FROM user_holdings WHERE user_id = ? AND id = ?",
            (int(user_id), int(holding_id)),
        )

    @staticmethod
    def _holding_pairs_clause(pairs: list[tuple[str, str]]) -> tuple[str, list]:
        clause = " OR ".join("(o.target_type = ? AND o.target_name = ?)" for _ in pairs)
        params: list = []
        for ttype, name in pairs:
            params.extend([ttype, name])
        return clause, params

    def list_holdings_opinions(self, user_id: int, since: str, after_id: int = 0,
                               before_id: int = 0, before_at: str = "",
                               holder: tuple[str, str] | None = None,
                               limit: int = 50) -> list[dict]:
        """该用户持股在 since 之后的相关观点（occurred_at 倒序）。

        holder 传 (target_type, target_name) 时只取该标的（聚合卡下钻用）；
        after_id 为增量拉新游标（id 单调即可：新批次 id 恒大于已见水位）；
        翻旧页必须传复合游标 (before_at, before_id)：排序键是
        (occurred_at, id)，而批次回填会产生「id 新、occurred_at 旧」的行——
        只按 id 翻页会把这类行整段跳过（实测丢数据），复合游标与排序键
        严格一致才不漏。before_at 为空时回落纯 id 游标（兼容旧客户端）。
        """
        if holder:
            pairs = [tuple(holder)]
        else:
            pairs = [(h["target_type"], h["target_name"])
                     for h in self.list_user_holdings(user_id)]
        if not pairs:
            return []
        clause, params = self._holding_pairs_clause(pairs)
        sql = (
            "SELECT o.id, o.target_type, o.target_name, o.direction, o.action, "
            "o.confidence, o.summary, o.occurred_at, o.evidence_post_ids, "
            "o.trading_day, o.snapshot_at, k.name AS kol_name, k.avatar_url "
            "FROM mx_opinions o JOIN kols k ON k.id = o.kol_id "
            f"WHERE o.occurred_at >= ? AND o.id > ? AND ({clause})"
        )
        values: list = [since, int(after_id)] + params
        if before_at:
            # 复合游标：严格小于 (before_at, before_id)，与 ORDER BY 键一致
            sql += " AND (o.occurred_at < ? OR (o.occurred_at = ? AND o.id < ?))"
            values.extend([before_at, before_at, int(before_id)])
        elif before_id > 0:
            sql += " AND o.id < ?"
            values.append(int(before_id))
        sql += " ORDER BY o.occurred_at DESC, o.id DESC LIMIT ?"
        values.append(int(limit))
        return self._rows(sql, tuple(values))

    def holdings_opinion_summary(self, user_id: int, since: str,
                                 ) -> list[dict]:
        """全窗口按标的聚合的多空计数（恒为全量口径，不随 items 筛选变化）。

        附带总览卡数据（与观点研判「大V观点总览」按个股卡同构）：
        - kols：去重大V口径——总数 + 各方向计数与名单（按该标的观点数降序，
          同数按最新观点时间降序，截前 12；计数不受截断影响）；
        - actions：操作词 × 次数（按次数降序、词序稳定）。
        """
        pairs = [(h["target_type"], h["target_name"])
                 for h in self.list_user_holdings(user_id)]
        if not pairs:
            return []
        clause, params = self._holding_pairs_clause(pairs)
        rows = self._rows(
            "SELECT o.target_type, o.target_name, "
            "SUM(CASE WHEN o.direction = 'bull' THEN 1 ELSE 0 END) AS bull, "
            "SUM(CASE WHEN o.direction = 'bear' THEN 1 ELSE 0 END) AS bear, "
            "SUM(CASE WHEN o.direction = 'neutral' THEN 1 ELSE 0 END) AS neutral, "
            "COUNT(*) AS total, MAX(o.occurred_at) AS latest_at "
            "FROM mx_opinions o "
            f"WHERE o.occurred_at >= ? AND ({clause}) "
            "GROUP BY o.target_type, o.target_name",
            tuple([since] + params),
        )
        out = [{
            "target_type": r["target_type"], "target_name": r["target_name"],
            "bull": int(r["bull"] or 0), "bear": int(r["bear"] or 0),
            "neutral": int(r["neutral"] or 0), "total": int(r["total"] or 0),
            "latest_at": r["latest_at"] or "",
        } for r in rows]
        out.sort(key=lambda x: (x["total"], x["latest_at"]), reverse=True)

        detail = self._rows(
            "SELECT o.target_type, o.target_name, o.direction, o.action, "
            "k.name AS kol_name, COUNT(*) AS c, MAX(o.occurred_at) AS latest "
            "FROM mx_opinions o JOIN kols k ON k.id = o.kol_id "
            f"WHERE o.occurred_at >= ? AND ({clause}) "
            "GROUP BY o.target_type, o.target_name, o.direction, o.action, k.name",
            tuple([since] + params),
        )
        names_cap = 12
        agg: dict[tuple[str, str], dict] = {}
        for r in detail:
            slot = agg.setdefault((str(r["target_type"]), str(r["target_name"])),
                                  {"bull": {}, "bear": {}, "neutral": {}, "actions": {}})
            d = str(r["direction"] or "")
            if d in slot:
                # 同大V同方向被 action 维度拆成多组：Python 侧按大V合并计数、取最新时间
                prev = slot[d].get(str(r["kol_name"]), (0, ""))
                slot[d][str(r["kol_name"])] = (
                    prev[0] + int(r["c"] or 0), max(prev[1], str(r["latest"] or "")))
            action = str(r["action"] or "")
            if action:
                slot["actions"][action] = slot["actions"].get(action, 0) + int(r["c"] or 0)

        def cap_names(by: dict[str, tuple[int, str]]) -> list[str]:
            # 次序：观点数降序 → 最新观点时间降序 → 名称升序；借助稳定性按次序从低到高分三轮排
            ordered = sorted(by.items(), key=lambda kv: kv[0])
            ordered.sort(key=lambda kv: kv[1][1], reverse=True)
            ordered.sort(key=lambda kv: kv[1][0], reverse=True)
            return [name for name, _c in ordered[:names_cap]]

        for item in out:
            a = agg.get((str(item["target_type"]), str(item["target_name"])))
            if not a:
                item["kols"] = {"count": 0, "bull": 0, "bear": 0, "neutral": 0,
                                "bull_names": [], "bear_names": [], "neutral_names": []}
                item["actions"] = {}
                continue
            kols: dict = {"bull": len(a["bull"]), "bear": len(a["bear"]),
                          "neutral": len(a["neutral"])}
            kols["count"] = len(set(a["bull"]) | set(a["bear"]) | set(a["neutral"]))
            kols["bull_names"] = cap_names(a["bull"])
            kols["bear_names"] = cap_names(a["bear"])
            kols["neutral_names"] = cap_names(a["neutral"])
            item["kols"] = kols
            item["actions"] = dict(sorted(a["actions"].items(),
                                          key=lambda kv: (-kv[1], kv[0])))
        return out

    def list_holdings_tag_posts(self, pairs: list[tuple[str, str]], since: str,
                                after_id: int = 0, before_id: int = 0,
                                before_at: str = "",
                                holder: tuple[str, str] | None = None,
                                limit: int = 50) -> list[dict]:
        """关注标的标签命中的快讯（posts.tags 精确含标的名，published_at 倒序）。

        标签口径与动态页标签筛选同源：规则/LLM/观点回流打标都落在 posts.tags
        一列，按 JSON 元素边界匹配；多空方向取观点回流登记（attach_view_directions）。
        holder 传 (target_type, target_name) 时只取该标的；after_id 为增量拉新游标；
        翻旧页传复合游标 (before_at, before_id)——排序键是 (published_at, id)，
        回灌入库的旧帖「id 新、published_at 旧」，纯 id 游标会整段漏页
        （与 list_holdings_opinions 同因同修）。before_at 为空回落纯 id 兼容旧客户端。
        """
        if holder:
            pairs = [tuple(holder)]
        else:
            pairs = list(pairs or [])
        if not pairs:
            return []
        likes = " OR ".join("p.tags LIKE ? ESCAPE '\\'" for _ in pairs)
        sql = (
            "SELECT p.id, p.platform, p.title, p.content, p.published_at, p.tags, "
            "k.name AS kol_name, k.avatar_url FROM posts p "
            "JOIN kols k ON k.id = p.kol_id "
            f"WHERE p.published_at >= ? AND COALESCE(p.blocked, 0) = 0 "
            f"AND COALESCE(p.hidden, 0) = 0 AND ({likes}) AND p.id > ?"
        )
        values: list = [since, *[post_tag_like_pattern(name) for _t, name in pairs],
                        int(after_id)]
        if before_at:
            # 复合游标：严格小于 (before_at, before_id)，与 ORDER BY 键一致
            sql += " AND (p.published_at < ? OR (p.published_at = ? AND p.id < ?))"
            values.extend([before_at, before_at, int(before_id)])
        elif before_id > 0:
            sql += " AND p.id < ?"
            values.append(int(before_id))
        sql += " ORDER BY p.published_at DESC, p.id DESC LIMIT ?"
        values.append(int(limit))
        rows = _sanitize_post_detail(_normalize_post_tags(self._rows(sql, tuple(values))))
        return self.attach_view_directions(rows)

    def holdings_tag_post_summary(self, pairs: list[tuple[str, str]], since: str) -> list[dict]:
        """全窗口按标的聚合的标签提及数（恒为全量口径，不随 items 筛选变化）。

        单次扫描窗口内帖子的 tags（有 published_at 索引），Python 侧对标的
        名集合计数——60s 兜底轮询 × 每在线用户的固定成本，LIKE 列方案会随
        持股数（上限 30 × 2 列）与帖子量线性放大，这里只读一遍 tags 列。
        """
        pairs = list(pairs or [])
        if not pairs:
            return []
        rows = self._rows(
            "SELECT p.tags, p.published_at FROM posts p "
            "WHERE p.published_at >= ? AND COALESCE(p.blocked, 0) = 0 "
            "AND COALESCE(p.hidden, 0) = 0 AND p.tags LIKE '%\"%'",
            (since,),
        )
        counts = {name: 0 for _t, name in pairs}
        latest = {name: "" for _t, name in pairs}
        for r in rows:
            try:
                tags = json.loads(r["tags"] or "[]")
            except (TypeError, ValueError):
                continue
            # 一帖对每标的至多计 1 次提及（与旧 SUM(CASE LIKE) 按帖计数同口径）
            hits = {str(t).strip() for t in tags} & counts.keys()
            if not hits:
                continue
            at = r["published_at"] or ""
            for name in hits:
                counts[name] += 1
                if at > latest[name]:
                    latest[name] = at
        out = [{
            "target_type": ttype, "target_name": name,
            "tag_count": counts[name],
            "latest_at": latest[name],
        } for ttype, name in pairs]
        out.sort(key=lambda x: (x["tag_count"], x["latest_at"]), reverse=True)
        return out

    def max_post_id_any(self) -> int:
        """全表快讯最大 id（无帖返回 0）；持股相关快讯流的增量游标。"""
        rows = self._rows("SELECT COALESCE(MAX(id), 0) AS m FROM posts")
        return int(rows[0]["m"]) if rows else 0

    def recent_topic_names(self, since_day: str, limit: int = 200) -> list[str]:
        """近 N 天研判产出过的题材名（按出现频次降序），题材建议列表用。"""
        rows = self._rows(
            "SELECT target_name, COUNT(*) AS c FROM mx_opinions "
            "WHERE target_type = 'topic' AND trading_day >= ? "
            "GROUP BY target_name ORDER BY c DESC, MAX(occurred_at) DESC LIMIT ?",
            (since_day, int(limit)),
        )
        return [r["target_name"] for r in rows]

    def max_mx_opinion_id_any(self) -> int:
        """全表观点最大 id（无观点返回 0）；持股相关观点流的增量游标。"""
        rows = self._rows("SELECT COALESCE(MAX(id), 0) AS m FROM mx_opinions")
        return int(rows[0]["m"]) if rows else 0

    def get_posts_brief_by_ids(self, post_ids) -> dict[int, dict]:
        """证据原帖简要信息（作者/时间/正文截断），按 id 索引；不存在的 id 跳过。

        blocked/hidden 帖一律排除：观点行的 evidence_post_ids 是研判时固化的，
        帖子事后被拦截/隐藏后 id 仍留在观点里，不能经任何出口把原文带出来。"""
        unique_ids = list(dict.fromkeys(int(i) for i in post_ids or []))
        if not unique_ids:
            return {}
        marks = ",".join("?" for _ in unique_ids)
        out: dict[int, dict] = {}
        for p in self._rows(
            f"SELECT p.id, p.content, p.published_at, k.name AS author FROM posts p "
            f"JOIN kols k ON k.id = p.kol_id WHERE p.id IN ({marks}) "
            f"AND COALESCE(p.blocked, 0) = 0 AND COALESCE(p.hidden, 0) = 0",
            tuple(unique_ids),
        ):
            out[int(p["id"])] = {
                "post_id": int(p["id"]), "author": p["author"],
                "time": p["published_at"], "content": (p["content"] or "")[:800],
            }
        return out

    def has_post(self, post_id: int) -> bool:
        """帖子是否存在（手动加标签区分 404 与标签满/重复用）。"""
        return bool(self._rows("SELECT 1 FROM posts WHERE id = ?", (int(post_id),)))

    def get_post_tags(self, post_id: int) -> list[str]:
        """读取单条帖子的标签列表（帖子不存在返回空列表）。"""
        rows = self._rows("SELECT tags FROM posts WHERE id = ?", (post_id,))
        if not rows:
            return []
        try:
            tags = json.loads(str(rows[0].get("tags") or "[]"))
        except ValueError:
            tags = []
        if not isinstance(tags, list):
            return []
        return [str(t) for t in tags if str(t)]

    def append_post_tag(self, post_id: int, tag: str) -> bool:
        """给帖子追加一个标签（审核通过/管理员手动加标签）；已存在或已达上限时不写。

        存在性检查 → 读标签 → 追加 → 写回全程持 _lock，与打标线程/回流打标
        并发命中同一帖时不丢标签（RLock 可重入，锁内 get/update 正常走）。
        """
        tag = str(tag or "").strip()
        if not tag:
            return False
        with self._lock:
            rows = self._rows("SELECT id FROM posts WHERE id = ?", (post_id,))
            if not rows:
                return False
            tags = self.get_post_tags(post_id)
            if tag in tags or len(tags) >= POST_TAGS_MAX:
                return False
            tags.append(tag)
            self.update_post_tags(post_id, tags)
            return True

    def post_tag_add_error(self, post_id: int, tag: str) -> str | None:
        """append_post_tag 返回 False 时的具体原因（帖删/已存在/已满），能成功则 None。"""
        tag = str(tag or "").strip()
        if not self._rows("SELECT id FROM posts WHERE id = ?", (post_id,)):
            return "帖子已删除"
        tags = self.get_post_tags(post_id)
        if tag in tags:
            return "该标签已在消息标签里"
        if len(tags) >= POST_TAGS_MAX:
            return f"消息标签已达上限 {POST_TAGS_MAX} 个"
        return None

    def remove_post_tag(self, post_id: int, tag: str) -> bool:
        """删除帖子上一个标签（管理员手动编辑用）；标签不存在或帖子已删返回 False。"""
        tag = str(tag or "").strip()
        if not tag:
            return False
        rows = self._rows("SELECT id FROM posts WHERE id = ?", (post_id,))
        if not rows:
            return False
        tags = self.get_post_tags(post_id)
        if tag not in tags:
            return False
        self.update_post_tags(post_id, [t for t in tags if t != tag])
        return True

    def add_pending_tag_review(self, post_id: int, tag: str, kind: str, confidence: str,
                               source: str = "llm", direction: str = "") -> bool:
        """登记一条待人工审核的标签；同帖同标签只登记一次（审核结论不被重跑覆盖）。

        标签已在帖上（规则标签/上一轮已写入/管理员手动加过）时不登记：
        通过与否该标签都已在帖，审核无意义。返回是否真正登记。
        """
        tag = str(tag or "").strip()
        if not tag or tag in self.get_post_tags(post_id):
            return False
        self._execute(
            "INSERT OR IGNORE INTO post_tag_reviews (post_id, tag, kind, confidence, source, direction) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (int(post_id), tag, str(kind), str(confidence), str(source or "llm"), str(direction or "")),
        )
        return True

    def record_llm_applied_tag(self, post_id: int, tag: str, kind: str) -> None:
        """登记 LLM high 直写的标签（status=applied），供「查看」弹窗区分标签来源。"""
        self.record_applied_tag(post_id, tag, kind, source="llm")

    def record_applied_tag(self, post_id: int, tag: str, kind: str,
                           source: str = "llm", direction: str = "") -> None:
        """登记直写标签（status=applied），带来源（llm/mx_view）与观点方向。

        同帖同标签已有 pending 行时升级为 applied（已实际写入，无需再审，来源
        保持原登记方）；applied/approved 行保持不变，仅方向非空时刷新为最新
        立场（同帖同标签被多条观点覆盖时取更晚快照的方向）。
        """
        tag = str(tag or "").strip()
        if not tag:
            return
        direction = str(direction or "").strip()
        self._execute(
            "INSERT OR IGNORE INTO post_tag_reviews (post_id, tag, kind, confidence, status, source, direction) "
            "VALUES (?, ?, ?, 'high', 'applied', ?, ?)",
            (int(post_id), tag, str(kind or ""), str(source or "llm"), direction),
        )
        self._execute(
            "UPDATE post_tag_reviews SET status = 'applied', confidence = 'high' "
            "WHERE post_id = ? AND tag = ? AND status = 'pending'",
            (int(post_id), tag),
        )
        if direction:
            self._execute(
                "UPDATE post_tag_reviews SET direction = ? "
                "WHERE post_id = ? AND tag = ? AND status IN ('applied', 'approved')",
                (direction, int(post_id), tag),
            )

    def get_post_tag_detail(self, post_id: int) -> dict | None:
        """标签审核「查看」弹窗数据：消息内容 + 当前标签 + LLM 打入的标签 + 待审核标签。

        llm_tags 只列仍在帖上的 LLM 来源标签（status=applied/approved 且在
        当前 tags 里），管理员手动删掉后自动从该列表消失。
        """
        rows = self._rows(
            "SELECT p.id, p.platform, p.title, p.content, p.published_at, p.tags, "
            "k.name AS kol_name FROM posts p JOIN kols k ON k.id = p.kol_id "
            "WHERE p.id = ?",
            (int(post_id),),
        )
        if not rows:
            return None
        row = dict(rows[0])
        try:
            tags = [str(t) for t in json.loads(str(row.pop("tags") or "[]")) if str(t)]
        except ValueError:
            tags = []
        reviews = self._rows(
            "SELECT id, tag, kind, confidence, status, source, direction FROM post_tag_reviews "
            "WHERE post_id = ? ORDER BY id",
            (int(post_id),),
        )
        tag_set = set(tags)
        llm_tags = [
            {"tag": r["tag"], "kind": r["kind"], "status": r["status"],
             "source": str(r["source"] or "llm"), "direction": str(r["direction"] or "")}
            for r in reviews
            if r["status"] in ("applied", "approved") and r["tag"] in tag_set
        ]
        pending = [
            {"id": r["id"], "tag": r["tag"], "kind": r["kind"], "confidence": r["confidence"],
             "source": str(r["source"] or "llm"), "direction": str(r["direction"] or "")}
            for r in reviews
            # 已在帖上的 pending 记录不展示：通过与否该标签都已在帖
            if r["status"] == "pending" and r["tag"] not in tag_set
        ]
        if pending:
            # 大众评审进度：管理员裁决前可参考普通用户的投票分布
            placeholders = ",".join("?" for _ in pending)
            vote_rows = self._rows(
                f"SELECT review_id, vote, COUNT(*) AS n FROM tag_review_votes "
                f"WHERE review_id IN ({placeholders}) GROUP BY review_id, vote",
                tuple(int(p["id"]) for p in pending),
            )
            votes_by_review: dict[int, dict[str, int]] = {}
            for vr in vote_rows:
                votes_by_review.setdefault(int(vr["review_id"]), {})[str(vr["vote"])] = int(vr["n"])
            for p in pending:
                counts = votes_by_review.get(int(p["id"]), {})
                p["votes"] = {"approve": counts.get("approve", 0), "reject": counts.get("reject", 0)}
        row.update({"tags": tags, "llm_tags": llm_tags, "pending_reviews": pending})
        return row

    def list_tag_reviews(self, status: str = "pending", limit: int = 200,
                         source: str | None = None) -> list[dict]:
        """按状态列审核队列（默认 pending），联 posts 取帖子摘要。

        pending 队列剔除标签已在帖上的记录：登记后标签又被直写/手动加上时，
        通过与否该标签都已在帖，继续挂着只会误导；其余状态原样返回。
        source 非空时只列该来源（llm / mx_view）的记录。
        """
        sql = (
            "SELECT r.id, r.post_id, r.tag, r.kind, r.confidence, r.status, r.created_at, "
            "r.source, r.direction, "
            "p.title, p.content, p.platform, p.tags, k.name AS kol_name "
            "FROM post_tag_reviews r "
            "JOIN posts p ON p.id = r.post_id "
            "JOIN kols k ON k.id = p.kol_id "
            "WHERE r.status = ?"
        )
        params: list = [str(status)]
        if source:
            sql += " AND r.source = ?"
            params.append(str(source))
        sql += " ORDER BY r.id DESC LIMIT ?"
        params.append(int(limit))
        rows = self._rows(sql, tuple(params))
        if status != "pending":
            return rows
        out = []
        for row in rows:
            try:
                tags = [str(t) for t in json.loads(str(row.pop("tags") or "[]")) if str(t)]
            except ValueError:
                tags = []
            if row["tag"] not in tags:
                out.append(row)
        return out

    def set_tag_review_status(self, review_id: int, status: str) -> dict | None:
        """更新审核状态，返回该条审核（含 post_id/tag），不存在返回 None。"""
        rows = self._rows("SELECT * FROM post_tag_reviews WHERE id = ?", (int(review_id),))
        if not rows:
            return None
        review = rows[0]
        self._execute(
            "UPDATE post_tag_reviews SET status = ? WHERE id = ?", (str(status), int(review_id))
        )
        return review

    def get_tag_review(self, review_id: int) -> dict | None:
        """取单条审核记录（含 post_id/tag/status），不存在返回 None。"""
        rows = self._rows("SELECT * FROM post_tag_reviews WHERE id = ?", (int(review_id),))
        return rows[0] if rows else None

    def add_tag_review_vote(self, review_id: int, user_id: int, vote: str) -> bool:
        """记录一次大众评审投票；一人一票，重复提交忽略不改投。返回是否为新投票。"""
        existing = self._rows(
            "SELECT vote FROM tag_review_votes WHERE review_id = ? AND user_id = ?",
            (int(review_id), int(user_id)),
        )
        if existing:
            return False
        self._execute(
            "INSERT OR IGNORE INTO tag_review_votes (review_id, user_id, vote) VALUES (?, ?, ?)",
            (int(review_id), int(user_id), str(vote)),
        )
        return True

    def tag_review_vote_summary(self, review_id: int, user_id: int | None = None) -> dict:
        """某审核的投票汇总：approve/reject 计数与 total；user_id 非空时带该用户所投。"""
        rows = self._rows(
            "SELECT vote, COUNT(*) AS n FROM tag_review_votes WHERE review_id = ? GROUP BY vote",
            (int(review_id),),
        )
        counts = {str(r["vote"]): int(r["n"]) for r in rows}
        summary = {"approve": counts.get("approve", 0), "reject": counts.get("reject", 0)}
        summary["total"] = summary["approve"] + summary["reject"]
        if user_id is not None:
            mine = self._rows(
                "SELECT vote FROM tag_review_votes WHERE review_id = ? AND user_id = ?",
                (int(review_id), int(user_id)),
            )
            summary["my_vote"] = str(mine[0]["vote"]) if mine else None
        return summary

    def decide_tag_review(self, review_id: int, status: str) -> dict | None:
        """条件裁决：仅当记录仍为 pending 时置为目标状态，返回裁决前的审核行。

        并发投票下防重复/翻转裁决：记录不存在、已被裁决或条件更新被并发抢先
        （再次读取状态与目标不符）都返回 None。approve 方的上帖失败回滚由调用方负责。
        """
        rows = self._rows("SELECT * FROM post_tag_reviews WHERE id = ?", (int(review_id),))
        if not rows or str(rows[0]["status"]) != "pending":
            return None
        self._execute(
            "UPDATE post_tag_reviews SET status = ? WHERE id = ? AND status = 'pending'",
            (str(status), int(review_id)),
        )
        check = self._rows("SELECT status FROM post_tag_reviews WHERE id = ?", (int(review_id),))
        if not check or str(check[0]["status"]) != str(status):
            return None
        return rows[0]

    # ---------- 大V消息操作标注（mx_action_marks） ----------

    def upsert_mx_action_mark(self, post_id: int, user_id: int, target_name: str, action: str) -> None:
        """写入/更新某用户对某帖某标的的操作标注：一人一帖一标的一判断，改标即覆盖。"""
        self._execute(
            "INSERT INTO mx_action_marks (post_id, user_id, target_name, action) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(post_id, user_id, target_name) DO UPDATE SET "
            "action = excluded.action, updated_at = datetime('now')",
            (int(post_id), int(user_id), str(target_name), str(action)),
        )

    def delete_mx_action_mark(self, post_id: int, user_id: int, target_name: str | None = None) -> bool:
        """撤销操作标注：默认撤该用户在此帖的全部标注，指定标的则只撤该标的。"""
        sql = "DELETE FROM mx_action_marks WHERE post_id = ? AND user_id = ?"
        params: list = [int(post_id), int(user_id)]
        if target_name is not None:
            sql += " AND target_name = ?"
            params.append(str(target_name))
        with self._lock:
            cur = self._conn.execute(sql, tuple(params))
            self._conn.commit()
            removed = cur.rowcount > 0
        return removed

    def _mx_action_mark_rows(self, where: str, params: tuple) -> list[dict]:
        """标注行统一取法：带标注人 username/is_admin（生效解析需判现任身份）。"""
        return self._rows(
            "SELECT m.id, m.post_id, m.user_id, m.target_name, m.action, "
            "m.created_at, m.updated_at, u.username, u.is_admin "
            "FROM mx_action_marks m JOIN users u ON u.id = m.user_id "
            f"WHERE {where} ORDER BY m.post_id, m.updated_at, m.id",
            params,
        )

    def list_mx_action_marks_for_posts(self, post_ids) -> list[dict]:
        """一批帖子的全部标注（弹窗名单与卡片角标的数据源）。"""
        ids = [int(p) for p in (post_ids or []) if p is not None]
        if not ids:
            return []
        placeholders = ",".join("?" for _ in ids)
        return self._mx_action_mark_rows(f"m.post_id IN ({placeholders})", tuple(ids))

    def list_mx_action_marks_for_kol(self, kol_id, since_day: str) -> list[dict]:
        """单大V窗口内帖子的全部标注（预估持仓回放的标注信号源）。

        与 list_mx_action_tag_posts_for_kol 同口径：platform='mx'、窗口按
        published_at 前 10 位、blocked/hidden 与停用大V排除——被屏蔽的消息
        本就不进回放，其标注也不该生效。
        """
        return self._mx_action_mark_rows(
            "m.post_id IN (SELECT p.id FROM posts p JOIN kols k ON k.id = p.kol_id "
            "WHERE p.platform = 'mx' AND p.kol_id = ? "
            "AND substr(p.published_at, 1, 10) >= ? "
            "AND COALESCE(p.blocked, 0) = 0 AND COALESCE(p.hidden, 0) = 0 AND k.enabled = 1)",
            (int(kol_id), str(since_day)),
        )

    def list_mx_action_marks_recent(self, limit: int = 100) -> list[dict]:
        """最近标注列表（管理端监督视角），按更新时间倒序。

        时间戳存储是 SQLite datetime('now') 的 UTC，展示按北京时间输出
        （datetime 列名加 _cn 后缀避免与原始列混淆），与其他模块的 CN_TZ
        展示口径一致；排序仍在 UTC 列上，语义不变。"""
        return self._rows(
            "SELECT m.id, m.post_id, m.user_id, m.target_name, m.action, "
            "m.created_at AS created_at_utc, "
            "datetime(m.created_at, '+8 hours') AS created_at_cn, "
            "datetime(m.updated_at, '+8 hours') AS updated_at_cn, "
            "u.username, u.is_admin, "
            "p.kol_id, p.published_at, p.content, k.name AS kol_name "
            "FROM mx_action_marks m "
            "JOIN users u ON u.id = m.user_id "
            "JOIN posts p ON p.id = m.post_id "
            "JOIN kols k ON k.id = p.kol_id "
            "ORDER BY m.updated_at DESC, m.id DESC LIMIT ?",
            (max(1, min(int(limit), 500)),),
        )

    def attach_view_directions(self, rows: list[dict]) -> list[dict]:
        """给一批帖子行附加 view_directions（{标签: bull/bear}）。

        取自 post_tag_reviews 里方向非空的登记（智囊团观点回流写入）；待审
        （pending）的也带上，供用户侧待审标签提示（实时决策需要尽早看到方向，
        拒绝的除外），一页帖子一条 IN 查询；帖子上没有方向登记时为空 dict。
        """
        ids = [int(r["id"]) for r in rows if r.get("id") is not None]
        if not ids:
            return rows
        placeholders = ",".join("?" for _ in ids)
        review_rows = self._rows(
            f"SELECT post_id, tag, direction FROM post_tag_reviews "
            f"WHERE post_id IN ({placeholders}) AND direction != '' "
            f"AND status IN ('pending', 'applied', 'approved')",
            tuple(ids),
        )
        by_post: dict[int, dict[str, str]] = {}
        for r in review_rows:
            by_post.setdefault(int(r["post_id"]), {})[str(r["tag"])] = str(r["direction"])
        for row in rows:
            row["view_directions"] = by_post.get(int(row["id"]), {})
        return rows

    def attach_pending_tags(self, rows: list[dict]) -> list[dict]:
        """给一批帖子行附加 pending_tags（审核队列中待审标签的提示性下发）。

        实时决策需要尽早看到标签，待审标签不再对用户隐藏；这里只读登记表，
        不写 posts.tags，审核通过与否的正式口径不变（前端以待审样式区分）。
        UNIQUE(post_id, tag) 保证同帖同标签至多一条；无待审标签的帖子为空列表。
        """
        ids = [int(r["id"]) for r in rows if r.get("id") is not None]
        if not ids:
            return rows
        placeholders = ",".join("?" for _ in ids)
        review_rows = self._rows(
            f"SELECT id, post_id, tag, kind, confidence, source, direction FROM post_tag_reviews "
            f"WHERE post_id IN ({placeholders}) AND status = 'pending'",
            tuple(ids),
        )
        by_post: dict[int, list[dict]] = {}
        for r in review_rows:
            by_post.setdefault(int(r["post_id"]), []).append({
                "id": int(r["id"]),
                "tag": str(r["tag"]),
                "kind": str(r["kind"]),
                "confidence": str(r["confidence"]),
                "source": str(r["source"]),
                "direction": str(r["direction"]),
            })
        for row in rows:
            row["pending_tags"] = by_post.get(int(row["id"]), [])
        return rows

    def mx_view_tag_day_stats(self, day: str) -> dict:
        """智囊团观点回流打标当日（CN 时区自然日）计数：直写与待审条数。

        created_at 落库为 UTC（datetime('now')），这里把 CN 日界换算成 UTC
        边界再做字符串区间比较。
        """
        cn = timezone(timedelta(hours=8))
        day_start = datetime.fromisoformat(f"{day}T00:00:00+08:00")
        start = day_start.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S")
        end = (day_start + timedelta(days=1)).astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S")
        rows = self._rows(
            "SELECT status, COUNT(*) AS n FROM post_tag_reviews "
            "WHERE source = 'mx_view' AND created_at >= ? AND created_at < ? "
            "GROUP BY status",
            (start, end),
        )
        counts = {str(r["status"]): int(r["n"]) for r in rows}
        return {"applied": counts.get("applied", 0), "pending": counts.get("pending", 0)}

    def view_tagged_post_ids(self, post_ids: list[int]) -> set[int]:
        """一批帖子里有智囊团回流标签（source=mx_view，任意状态）的 id 集合。

        规则回填重算全部时跳过这些帖：回流标签不重算就恢复不了。
        """
        ids = [int(p) for p in post_ids or []]
        if not ids:
            return set()
        placeholders = ",".join("?" for _ in ids)
        rows = self._rows(
            f"SELECT DISTINCT post_id FROM post_tag_reviews "
            f"WHERE source = 'mx_view' AND post_id IN ({placeholders})",
            tuple(ids),
        )
        return {int(r["post_id"]) for r in rows}

    def get_mx_llm_tag_auto_config(self) -> dict:
        """自动打标配置（JSON；未配置或损坏时返回空 dict，由调用方兜底）。"""
        raw = self.get_setting(MX_LLM_TAG_AUTO_CONFIG_KEY)
        if not raw:
            return {}
        try:
            cfg = json.loads(raw)
        except ValueError:
            return {}
        return cfg if isinstance(cfg, dict) else {}

    def set_mx_llm_tag_auto_config(self, cfg: dict) -> None:
        self.set_setting(
            MX_LLM_TAG_AUTO_CONFIG_KEY, json.dumps(cfg, ensure_ascii=False)
        )

    def max_mx_post_id(self) -> int:
        """MX 帖当前最大 id（无帖为 0）：自动打标触发水位布防用。"""
        rows = self._rows("SELECT COALESCE(MAX(id), 0) AS m FROM posts WHERE platform = 'mx'")
        return int(rows[0]["m"]) if rows else 0

    def count_mx_new_since(self, post_id: int) -> tuple[int, int]:
        """id 大于 post_id 的 MX 新消息数（blocked/hidden 不算）与其中最大 id。

        自动打标的条数触发用：返回 (新消息数, 水位推进目标)，触发后把水位
        推进到该 max id，之后的触发只统计更新到的消息。
        """
        rows = self._rows(
            "SELECT COUNT(*) AS c, COALESCE(MAX(id), ?) AS m FROM posts "
            "WHERE platform = 'mx' AND id > ? AND COALESCE(blocked, 0) = 0 "
            "AND COALESCE(hidden, 0) = 0",
            (int(post_id), int(post_id)),
        )
        if not rows:
            return 0, int(post_id)
        return int(rows[0]["c"]), int(rows[0]["m"])

    def get_mx_llm_tag_int_setting(self, key: str, default: int) -> int:
        try:
            return int(str(self.get_setting(key) or default))
        except ValueError:
            return default

    def get_action_tag_vocabulary(self) -> list[str]:
        raw = self.get_setting(ACTION_TAG_VOCABULARY_KEY)
        if not raw:
            return list(DEFAULT_ACTION_TAGS)
        try:
            parsed = json.loads(raw)
        except ValueError:
            return list(DEFAULT_ACTION_TAGS)
        if not isinstance(parsed, list):
            return list(DEFAULT_ACTION_TAGS)
        tags = [str(t).strip() for t in parsed if str(t).strip()]
        return tags or list(DEFAULT_ACTION_TAGS)

    def set_action_tag_vocabulary(self, tags: list[str]) -> None:
        cleaned = [str(t).strip() for t in tags or [] if str(t).strip()]
        self.set_setting(ACTION_TAG_VOCABULARY_KEY, json.dumps(cleaned, ensure_ascii=False))

    def get_stock_alias_candidates(self) -> list[dict]:
        raw = self.get_setting(STOCK_ALIAS_CANDIDATES_KEY)
        if not raw:
            return []
        try:
            parsed = json.loads(raw)
        except ValueError:
            return []
        return [item for item in parsed if isinstance(item, dict)] if isinstance(parsed, list) else []

    def set_stock_alias_candidates(self, items: list[dict]) -> None:
        self.set_setting(STOCK_ALIAS_CANDIDATES_KEY, json.dumps(items, ensure_ascii=False))

    def merge_stock_alias_candidates(self, pairs: list[tuple[str, str, int | None]]) -> int:
        """合并新发现的黑话候选（alias, stock, sample_post_id），同对 count+1，满则丢最旧。

        返回合并后的候选总数。调用方负责先做 kind=general / is_acceptable_alias
        预过滤，这里只做纯合并。
        """
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        items = self.get_stock_alias_candidates()
        index = {(str(i.get("alias")), str(i.get("stock"))): i for i in items}
        for alias, stock, sample_post_id in pairs:
            alias, stock = str(alias), str(stock)
            if not alias or not stock:
                continue
            existing = index.get((alias, stock))
            if existing is not None:
                existing["count"] = int(existing.get("count") or 0) + 1
                existing["last_seen_at"] = now
            else:
                item = {
                    "alias": alias,
                    "stock": stock,
                    "count": 1,
                    "first_seen_at": now,
                    "last_seen_at": now,
                }
                if sample_post_id is not None:
                    item["sample_post_id"] = int(sample_post_id)
                items.append(item)
                index[(alias, stock)] = item
        if len(items) > STOCK_ALIAS_CANDIDATES_MAX:
            items = items[len(items) - STOCK_ALIAS_CANDIDATES_MAX :]
        self.set_stock_alias_candidates(items)
        return len(items)


    @staticmethod
    def _ima_document_row(row, group_id: str | None = None) -> tuple[dict, list[str]]:
        source = dict(row)
        actual_group_id = str(source.get("group_id") or group_id or "")
        if group_id is not None and actual_group_id != str(group_id):
            raise ValueError("row group_id does not match group_id")
        media_id = str(source.get("media_id") or "")
        if not actual_group_id or not media_id:
            raise ValueError("IMA document requires group_id and media_id")

        raw_tags = source.get("tags", _UNSET)
        if raw_tags is _UNSET or raw_tags is None:
            try:
                raw_tags = json.loads(str(source.get("tags_json") or "[]"))
            except (TypeError, ValueError):
                raw_tags = []
        if not isinstance(raw_tags, (list, tuple, set)):
            raw_tags = []
        tags = list(dict.fromkeys(str(tag) for tag in raw_tags if str(tag)))
        day = str(source.get("day") or "unknown").strip() or "unknown"
        valid_day = int(day.isascii() and len(day) == 4 and day.isdigit())
        # 跨年排序键 YYYY-MM-DD：上层建行 helper（_index_row → ima_sort_date）总是显式携带；
        # 裸行（历史数据/直写）缺省按 valid_day 用当前年份补全，unknown 为空（排序沉底）。
        raw_sort_date = source.get("sort_date", _UNSET)
        if raw_sort_date is _UNSET:
            raw_sort_date = (
                f"{time.strftime('%Y', time.gmtime())}-{day[:2]}-{day[2:]}"
                if valid_day
                else ""
            )
        sort_date = str(raw_sort_date or "").strip()
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", sort_date):
            sort_date = ""
        values = {
            "group_id": actual_group_id,
            "media_id": media_id,
            "day": day,
            "valid_day": valid_day,
            "sort_date": sort_date,
            "name": str(source.get("name") or ""),
            "group_name": str(source.get("group_name") or ""),
            "name_folded": str(
                source.get("name_folded") or source.get("name") or ""
            ).casefold(),
            "metadata_folded": str(
                source.get("metadata_folded") or source.get("group_name") or ""
            ).casefold(),
            "abstract": str(source.get("abstract") or ""),
            "abstract_folded": str(
                source.get("abstract_folded") or source.get("abstract") or ""
            ).casefold(),
            "abstract_zh": str(source.get("abstract_zh") or ""),
            "abstract_src_hash": str(source.get("abstract_src_hash") or ""),
            "cover_url": str(source.get("cover_url") or ""),
            "tags_json": json.dumps(tags, ensure_ascii=False),
            "size": _to_int(source.get("size")),
            "chars": _to_int(source.get("chars")),
            "has_pdf": _to_bool(source.get("has_pdf", bool(source.get("pdf_path")))),
            "has_txt": _to_bool(source.get("has_txt", bool(source.get("txt_path")))),
            "pdf_path": str(source.get("pdf_path") or ""),
            "txt_path": str(source.get("txt_path") or ""),
            "downloaded_at": str(source.get("downloaded_at") or ""),
        }
        return values, tags

    @classmethod
    def _ima_document_insert_sql(cls, upsert: bool = False) -> str:
        columns = ", ".join(IMA_DOCUMENT_INDEX_COLUMNS)
        placeholders = ", ".join("?" for _ in IMA_DOCUMENT_INDEX_COLUMNS)
        sql = f"INSERT INTO ima_document_index ({columns}) VALUES ({placeholders})"
        if upsert:
            updates = ", ".join(
                f"{column} = excluded.{column}"
                for column in IMA_DOCUMENT_INDEX_COLUMNS[2:]
            )
            sql += (
                " ON CONFLICT(group_id, media_id) DO UPDATE SET "
                + updates
            )
        return sql

    def _insert_ima_document_rows_unlocked(
        self,
        prepared: list[tuple[dict, list[str]]],
        *,
        upsert: bool = False,
        tags_first: bool = False,
    ) -> None:
        if not prepared:
            return
        document_params = [
            tuple(row[column] for column in IMA_DOCUMENT_INDEX_COLUMNS)
            for row, _ in prepared
        ]
        tag_params = [
            (row["group_id"], row["media_id"], tag)
            for row, tags in prepared
            for tag in tags
        ]
        tag_sql = (
            "INSERT INTO ima_document_tags (group_id, media_id, tag) VALUES (?, ?, ?)"
        )
        if tags_first and tag_params:
            self._conn.executemany(tag_sql, tag_params)
        self._conn.executemany(
            self._ima_document_insert_sql(upsert=upsert), document_params
        )
        if not tags_first and tag_params:
            self._conn.executemany(tag_sql, tag_params)

    @staticmethod
    def _ima_meta_fallback() -> dict:
        return {
            "id": 1,
            "version": 1,
            "status": "fallback",
            "fingerprint": "",
            "rebuilt_at": "",
            "duration_ms": 0,
            "document_count": 0,
            "error": "",
        }

    def replace_ima_document_group(self, group_id: str, rows) -> None:
        group_id = str(group_id)
        prepared = [self._ima_document_row(row, group_id) for row in rows]
        with self._lock:
            try:
                self._conn.execute("BEGIN")
                self._conn.execute(
                    "DELETE FROM ima_document_tags WHERE group_id = ?", (group_id,)
                )
                self._conn.execute(
                    "DELETE FROM ima_document_index WHERE group_id = ?", (group_id,)
                )
                self._insert_ima_document_rows_unlocked(prepared)
                count = self._conn.execute(
                    "SELECT COUNT(*) FROM ima_document_index WHERE group_id = ?",
                    (group_id,),
                ).fetchone()[0]
                if int(count) != len(prepared):
                    raise sqlite3.IntegrityError("IMA document group count mismatch")
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    def replace_ima_document_index(
        self, rows, fingerprint: str, duration_ms: int
    ) -> None:
        prepared = [self._ima_document_row(row) for row in rows]
        with self._lock:
            try:
                self._conn.execute("BEGIN")
                self._conn.execute("DELETE FROM ima_document_tags")
                self._conn.execute("DELETE FROM ima_document_index")
                self._insert_ima_document_rows_unlocked(prepared)
                count = self._conn.execute(
                    "SELECT COUNT(*) FROM ima_document_index"
                ).fetchone()[0]
                if int(count) != len(prepared):
                    raise sqlite3.IntegrityError("IMA document count mismatch")
                self._conn.execute(
                    "UPDATE ima_document_index_meta SET version = 1, status = 'ready', "
                    "fingerprint = ?, rebuilt_at = datetime('now'), duration_ms = ?, "
                    "document_count = ?, error = '' WHERE id = 1",
                    (str(fingerprint or ""), _to_int(duration_ms), len(prepared)),
                )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    def set_ima_index_fingerprint(self, fingerprint: str) -> None:
        with self._lock:
            total = self._conn.execute(
                "SELECT COUNT(*) FROM ima_document_index"
            ).fetchone()[0]
            self._conn.execute(
                "UPDATE ima_document_index_meta SET fingerprint = ?, document_count = ? "
                "WHERE id = 1",
                (str(fingerprint or ""), int(total)),
            )
            self._conn.commit()

    def update_ima_document_batch(self, rows, fingerprint: str) -> int:
        prepared_by_key = {}
        for row in rows:
            prepared, tags = self._ima_document_row(row)
            prepared_by_key[(prepared["group_id"], prepared["media_id"])] = (
                prepared,
                tags,
            )
        prepared = list(prepared_by_key.values())
        if not prepared:
            return 0
        with self._lock:
            try:
                self._conn.execute("BEGIN")
                self._conn.executemany(
                    "DELETE FROM ima_document_tags WHERE group_id = ? AND media_id = ?",
                    [(row["group_id"], row["media_id"]) for row, _ in prepared],
                )
                self._insert_ima_document_rows_unlocked(
                    prepared, upsert=True, tags_first=True
                )
                self._conn.execute(
                    "UPDATE ima_document_index_meta SET fingerprint = ? WHERE id = 1",
                    (str(fingerprint or ""),),
                )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
        return len(prepared)

    def ima_document_index_meta(self) -> dict:
        rows = self._read_only_rows("SELECT * FROM ima_document_index_meta WHERE id = 1")
        if not rows:
            return self._ima_meta_fallback()
        meta = self._ima_meta_fallback()
        meta.update(rows[0])
        for field in ("id", "version", "duration_ms", "document_count"):
            meta[field] = _to_int(meta.get(field))
        for field in ("status", "fingerprint", "rebuilt_at", "error"):
            meta[field] = str(meta.get(field) or "")
        return meta

    def mark_ima_document_index(self, status: str, error: str = "") -> None:
        if status not in IMA_DOCUMENT_INDEX_STATUSES:
            raise ValueError(f"invalid IMA document index status: {status}")
        with self._lock:
            try:
                self._conn.execute("BEGIN")
                self._conn.execute(
                    "INSERT OR IGNORE INTO ima_document_index_meta (id) VALUES (1)"
                )
                self._conn.execute(
                    "UPDATE ima_document_index_meta SET status = ?, error = ? WHERE id = 1",
                    (status, str(error or "")),
                )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    def _ima_page_filters(
        self,
        groups: list[str],
        query: str,
        day: str,
        tag: str,
        rating: str = "",
        ticker: str = "",
    ) -> tuple[str, list, str, str | None, int]:
        clauses = [f"d.group_id IN ({', '.join('?' for _ in groups)})"]
        params: list = list(groups)
        if day:
            clauses.append("d.day = ?")
            params.append(day)
        if rating:
            # 研报结构化抽取（report_extractions）筛选：评级精确匹配
            clauses.append(
                "EXISTS (SELECT 1 FROM report_extractions re "
                "WHERE re.group_id = d.group_id AND re.media_id = d.media_id "
                "AND re.rating = ? AND re.status = 'ok')"
            )
            params.append(rating)
        if ticker:
            # 标的筛选：纯数字按代码精确匹配，否则按名称模糊
            if ticker.isdigit():
                clauses.append(
                    "EXISTS (SELECT 1 FROM report_extraction_tickers rt "
                    "WHERE rt.group_id = d.group_id AND rt.media_id = d.media_id "
                    "AND rt.code = ?)"
                )
                params.append(ticker)
            else:
                clauses.append(
                    "EXISTS (SELECT 1 FROM report_extraction_tickers rt "
                    "WHERE rt.group_id = d.group_id AND rt.media_id = d.media_id "
                    "AND rt.name LIKE ? ESCAPE '\\')"
                )
                params.append(_like_pattern(ticker))
        if tag:
            clauses.append(
                "EXISTS (SELECT 1 FROM ima_document_tags t "
                "WHERE t.group_id = d.group_id AND t.media_id = d.media_id "
                "AND t.tag = ?)"
            )
            params.append(tag)
        like = "LIKE ? ESCAPE '\\'"
        tag_like = (
            "EXISTS (SELECT 1 FROM ima_document_tags t "
            "WHERE t.group_id = d.group_id AND t.media_id = d.media_id "
            "AND t.tag {like})"
        )
        # 中文编译产物（机器摘要 abstract_zh + LLM 抽取 thesis）：正文以英文为主，
        # 中文查询只能靠它们召回，因此与 metadata/标签同级参与 LIKE 与排序。
        thesis_like = (
            "EXISTS (SELECT 1 FROM report_extractions re "
            "WHERE re.group_id = d.group_id AND re.media_id = d.media_id "
            f"AND re.status = 'ok' AND re.thesis {like})"
        )
        rank_sql = "0"
        pattern = None
        rank_placeholders = 0
        if query:
            pattern = _like_pattern(query)
            if len(query.strip()) < 2:
                clauses.append(f"(d.name_folded {like} OR d.metadata_folded {like})")
                params.extend([pattern, pattern])
                rank_sql = f"CASE WHEN d.name_folded {like} THEN 3 ELSE 2 END"
                rank_placeholders = 1
            else:
                clauses.append(
                    f"(d.name_folded {like} OR d.metadata_folded {like} "
                    f"OR d.abstract_folded {like} OR d.abstract_zh {like} "
                    f"OR {tag_like.format(like=like)} OR {thesis_like})"
                )
                params.extend([pattern] * 6)
                rank_sql = (
                    f"CASE WHEN d.name_folded {like} THEN 3 "
                    f"WHEN d.metadata_folded {like} OR d.abstract_zh {like} "
                    f"OR {tag_like.format(like=like)} OR {thesis_like} THEN 2 "
                    "ELSE 1 END"
                )
                rank_placeholders = 5
        return " AND ".join(clauses), params, rank_sql, pattern, rank_placeholders

    def ima_document_page(
        self,
        readable_group_ids: list[str],
        *,
        group: str = "",
        query: str = "",
        day: str = "",
        tag: str = "",
        rating: str = "",
        ticker: str = "",
        limit: int = 50,
        offset: int = 0,
        facets: bool = True,
    ) -> dict:
        requested_day = str(day or "").strip()
        requested_tag = str(tag or "").strip()
        requested_query = str(query or "").strip()
        requested_rating = str(rating or "").strip()
        requested_ticker = str(ticker or "").strip()
        if requested_query and not _ima_query_usable(requested_query):
            requested_query = ""
        page_limit = max(int(limit), 1)
        page_offset = max(int(offset), 0)
        groups = _ima_authorized_groups(readable_group_ids, group)
        if not groups:
            return _ima_empty_page(requested_day, page_offset)

        where_sql, where_params, rank_sql, pattern, rank_n = self._ima_page_filters(
            groups, requested_query, requested_day, requested_tag,
            requested_rating, requested_ticker,
        )
        if pattern:
            item_params = [pattern] * rank_n + list(where_params)
            rows = self._read_only_rows(
                f"SELECT d.*, {rank_sql} AS match_rank FROM ima_document_index d "
                f"WHERE {where_sql} "
                # 跨年排序：sort_date（YYYY-MM-DD）DESC，空串（unknown）沉底
                "ORDER BY match_rank DESC, (d.sort_date = '') ASC, d.sort_date DESC, "
                "d.name DESC, d.group_id ASC, d.media_id ASC LIMIT ? OFFSET ?",
                (*item_params, page_limit + 1, page_offset),
            )
        elif not any(
            (requested_day, requested_tag, requested_rating, requested_ticker)
        ):
            if len(groups) == 1:
                rows = self._read_only_rows(
                    "SELECT d.* FROM ima_document_index d INDEXED BY idx_ima_doc_group_latest "
                    f"WHERE {where_sql} "
                    "ORDER BY d.sort_date DESC, d.name DESC, d.media_id ASC "
                    "LIMIT ? OFFSET ?",
                    (*where_params, page_limit + 1, page_offset),
                )
            else:
                rows = self._read_only_rows(
                    "SELECT d.* FROM ima_document_index d INDEXED BY idx_ima_doc_latest "
                    f"WHERE {where_sql} "
                    "ORDER BY d.sort_date DESC, d.name DESC, d.group_id ASC, d.media_id ASC "
                    "LIMIT ? OFFSET ?",
                    (*where_params, page_limit + 1, page_offset),
                )
        else:
            branches: list[str] = []
            slice_params: list[object] = []
            for group_id in groups:
                group_where, group_params, *_ = self._ima_page_filters(
                    [group_id], "", requested_day, requested_tag,
                    requested_rating, requested_ticker,
                )
                branches.append(
                    "SELECT * FROM (SELECT d.* FROM ima_document_index d "
                    f"WHERE {group_where} "
                    "ORDER BY d.sort_date DESC, d.name DESC, d.media_id ASC LIMIT ?)"
                )
                slice_params.extend([*group_params, page_offset + page_limit + 1])
            rows = self._read_only_rows(
                f"SELECT * FROM ({' UNION ALL '.join(branches)}) d "
                "ORDER BY d.sort_date DESC, d.name DESC, d.group_id ASC, d.media_id ASC "
                "LIMIT ? OFFSET ?",
                (*slice_params, page_limit + 1, page_offset),
            )
        has_more = len(rows) > page_limit
        items = [_ima_public_document(row) for row in rows[:page_limit]]

        searching = bool(requested_query)
        if searching:
            return {
                "items": items,
                "days": [],
                "tags": [],
                "tag_counts": {},
                "document_count": page_offset + len(items) + int(has_more),
                "day": requested_day,
                "has_more": has_more,
                "offset": page_offset,
                "group_counts": {},
            }

        if not facets:
            # 首屏只要列表：分面（总数/分组/日期/标签）由客户端随后单独取一次，
            # 冷页缓存下聚合查询比列表切片慢得多，不拖首屏。
            return {
                "items": items,
                "days": [],
                "tags": [],
                "tag_counts": {},
                "document_count": 0,
                "day": requested_day,
                "has_more": has_more,
                "offset": page_offset,
                "group_counts": {},
            }

        count_row = self._read_only_rows(
            f"SELECT COUNT(*) AS n FROM ima_document_index d WHERE {where_sql}",
            where_params,
        )
        group_rows = self._read_only_rows(
            f"SELECT d.group_id AS group_id, COUNT(*) AS n "
            f"FROM ima_document_index d WHERE {where_sql} GROUP BY d.group_id",
            where_params,
        )
        group_counts = {row["group_id"]: int(row["n"]) for row in group_rows}
        # 日期 DISTINCT 全库会扫两万行；标签 JOIN 文档表生产实测 ~800ms。
        # 全库只跳过日期面。标签改扫 ima_document_tags（按 group_id，约 17ms）。
        need_day_facets = len(groups) == 1 or bool(requested_day or requested_tag)
        if need_day_facets:
            days = [
                row["day"]
                for row in self._read_only_rows(
                    f"SELECT DISTINCT d.day FROM ima_document_index d "
                    f"WHERE {where_sql} ORDER BY d.valid_day DESC, d.day DESC",
                    where_params,
                )
            ]
        else:
            days = []
        if requested_day:
            tag_rows = self._read_only_rows(
                "SELECT t.tag AS tag, COUNT(*) AS n FROM ima_document_tags t "
                "JOIN ima_document_index d "
                "ON d.group_id = t.group_id AND d.media_id = t.media_id "
                f"WHERE {where_sql} GROUP BY t.tag ORDER BY n DESC, t.tag",
                where_params,
            )
        else:
            tag_rows = self._read_only_rows(
                "SELECT t.tag AS tag, COUNT(*) AS n FROM ima_document_tags t "
                f"WHERE t.group_id IN ({', '.join('?' for _ in groups)}) "
                "GROUP BY t.tag ORDER BY n DESC, t.tag",
                groups,
            )
        tag_counts = {row["tag"]: int(row["n"]) for row in tag_rows}
        return {
            "items": items,
            "days": days,
            "tags": list(tag_counts),
            "tag_counts": tag_counts,
            "document_count": int(count_row[0]["n"] if count_row else 0),
            "day": requested_day,
            "has_more": has_more,
            "offset": page_offset,
            "group_counts": group_counts,
        }

    def warm_ima_document_page(self, limit: int = 50) -> int:
        """启动后预热研报列表页：按首屏同样形态跑一次只读查询，把索引页/数据页带进页缓存。"""
        try:
            groups = [
                row["group_id"]
                for row in self._read_only_rows(
                    "SELECT DISTINCT d.group_id FROM ima_document_index d"
                )
            ]
            if not groups:
                return 0
            self.ima_document_page(groups, limit=limit)
            return len(groups)
        except Exception as exc:
            logging.getLogger(__name__).warning("[ima-page-warmup] %s", exc)
            return 0

    def ima_document_match_count(
        self,
        readable_group_ids: list[str],
        *,
        group: str = "",
        query: str = "",
        day: str = "",
        tag: str = "",
        rating: str = "",
        ticker: str = "",
    ) -> int:
        requested_query = str(query or "").strip()
        if requested_query and not _ima_query_usable(requested_query):
            requested_query = ""
        groups = _ima_authorized_groups(readable_group_ids, group)
        if not groups:
            return 0
        where_sql, where_params, _rank_sql, _pattern, _rank_n = self._ima_page_filters(
            groups,
            requested_query,
            str(day or "").strip(),
            str(tag or "").strip(),
            str(rating or "").strip(),
            str(ticker or "").strip(),
        )
        rows = self._read_only_rows(
            f"SELECT COUNT(*) AS n FROM ima_document_index d WHERE {where_sql}",
            where_params,
        )
        return int(rows[0]["n"] if rows else 0)

    def ima_document_index_rows(self, group_ids) -> list[dict]:
        groups = list(dict.fromkeys(str(item).strip() for item in group_ids if str(item).strip()))
        if not groups:
            return []
        # ponytail: 全库 FTS 体量索引在生产跑不动（NFS 归档 + 1C1G），这里不再带 thesis。
        return self._rows(
            "SELECT * FROM ima_document_index "
            f"WHERE group_id IN ({', '.join('?' for _ in groups)}) "
            "ORDER BY group_id, media_id",
            groups,
        )

    # ---- 研报结构化抽取（report_extractions，LLM 批处理） ----

    def attach_report_extractions(self, items: list[dict]) -> list[dict]:
        """给文档列表项就地挂 extraction 字段（无抽取结果则不挂）。"""
        if not items:
            return items
        found = self.report_extractions_for_keys(
            [(item.get("group_id"), item.get("media_id")) for item in items]
        )
        if not found:
            return items
        from .llm import report_rating_zh

        for item in items:
            extra = found.get((str(item.get("group_id") or ""), str(item.get("media_id") or "")))
            if extra:
                extra = dict(extra)
                extra["rating"] = report_rating_zh(extra.get("rating") or "")
                item["extraction"] = extra
        return items

    def pending_report_extractions(
        self,
        limit: int = 40,
        group_ids: list[str] | None = None,
        min_sort_date: str = "",
        per_group: int | None = None,
    ) -> list[dict]:
        """待抽取研报：有 txt 或 pdf、尚无抽取行，且可限制最早研报日期。

        per_group 开启按库轮转公平配额（ROW_NUMBER 分组编号后 rn<=N），
        避免单个大库的存量垄断队列头导致其他库饿死；空则退化为全局新→旧。
        """
        params: list = []
        where = ["d.has_txt = 1 AND d.txt_path != '' OR d.has_pdf = 1 AND d.pdf_path != ''"]
        groups = [str(g).strip() for g in (group_ids or []) if str(g).strip()]
        if groups:
            where.append(f"d.group_id IN ({', '.join('?' for _ in groups)})")
            params.extend(groups)
        if min_sort_date:
            where.append("d.sort_date >= ?")
            params.append(min_sort_date)
        if per_group:
            params.append(max(int(per_group), 1))
        params.append(max(int(limit), 1))
        rn_filter = "WHERE rn <= ? " if per_group else ""
        return self._read_only_rows(
            "SELECT group_id, media_id, txt_path, pdf_path, name, sort_date FROM ("
            "SELECT d.group_id AS group_id, d.media_id AS media_id, d.txt_path AS txt_path, "
            "d.pdf_path AS pdf_path, d.name AS name, d.sort_date AS sort_date, "
            "ROW_NUMBER() OVER (PARTITION BY d.group_id "
            "ORDER BY (d.sort_date = '') ASC, d.sort_date DESC, d.media_id) AS rn "
            "FROM ima_document_index d LEFT JOIN report_extractions re "
            "ON re.group_id = d.group_id AND re.media_id = d.media_id "
            f"WHERE ({where[0]}) AND {' AND '.join(where[1:]) or '1=1'} "
            "AND re.media_id IS NULL"
            f") {rn_filter}ORDER BY sort_date DESC, group_id LIMIT ?",
            params,
        )

    def report_extraction_group_ids(self, min_sort_date: str = "") -> list[str]:
        """列出可抽取的研报库；飞书个人文档不参与研报结构化。"""
        params: list[str] = []
        where = [
            "group_id NOT LIKE 'feishu-%'",
            "(has_txt = 1 AND txt_path != '' OR has_pdf = 1 AND pdf_path != '')",
        ]
        if min_sort_date:
            where.append("sort_date >= ?")
            params.append(min_sort_date)
        rows = self._rows(
            "SELECT DISTINCT group_id FROM ima_document_index "
            f"WHERE {' AND '.join(where)} ORDER BY group_id",
            params,
        )
        return [str(row["group_id"]) for row in rows]

    def reset_report_extractions(
        self,
        statuses: tuple[str, ...],
        group_ids: list[str] | None = None,
        min_sort_date: str = "",
    ) -> int:
        """删除指定范围的失败态，使修复后的抽取管线可以重新处理。"""
        recoverable = tuple(
            status for status in statuses if status in {"failed", "notext", "empty", "nofile"}
        )
        if not recoverable:
            return 0
        placeholders = ", ".join("?" for _ in recoverable)
        groups = [str(group).strip() for group in (group_ids or []) if str(group).strip()]

        def scope(alias: str) -> tuple[str, list[str]]:
            conditions = [f"{alias}.status IN ({placeholders})"]
            params = list(recoverable)
            if groups:
                conditions.append(
                    f"{alias}.group_id IN ({', '.join('?' for _ in groups)})"
                )
                params.extend(groups)
            if min_sort_date:
                conditions.append(
                    "EXISTS (SELECT 1 FROM ima_document_index d "
                    f"WHERE d.group_id = {alias}.group_id AND d.media_id = {alias}.media_id "
                    "AND d.sort_date >= ?)"
                )
                params.append(min_sort_date)
            return " AND ".join(conditions), params

        ticker_scope, ticker_params = scope("re")
        extraction_scope, extraction_params = scope("report_extractions")
        with self._lock:
            try:
                self._conn.execute("BEGIN")
                self._conn.execute(
                    "DELETE FROM report_extraction_tickers WHERE EXISTS ("
                    "SELECT 1 FROM report_extractions re "
                    "WHERE re.group_id = report_extraction_tickers.group_id "
                    "AND re.media_id = report_extraction_tickers.media_id "
                    f"AND {ticker_scope})",
                    ticker_params,
                )
                cursor = self._conn.execute(
                    f"DELETE FROM report_extractions WHERE {extraction_scope}",
                    extraction_params,
                )
                self._conn.commit()
                return max(int(cursor.rowcount), 0)
            except Exception:
                self._conn.rollback()
                raise

    def save_report_extraction(
        self,
        group_id: str,
        media_id: str,
        *,
        txt_hash: str = "",
        report_kind: str = "",
        rating: str = "",
        target_price: str = "",
        thesis: str = "",
        tickers: list[dict] | None = None,
        model: str = "",
        status: str = "ok",
    ) -> None:
        """写入/覆盖单篇抽取结果；无论成败都落行，防止同篇被反复重试。"""
        with self._lock:
            try:
                self._conn.execute("BEGIN")
                self._conn.execute(
                    "INSERT INTO report_extractions (group_id, media_id, txt_hash, report_kind, rating, target_price, thesis, model, status, extracted_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now')) "
                    "ON CONFLICT(group_id, media_id) DO UPDATE SET "
                    "txt_hash = excluded.txt_hash, report_kind = excluded.report_kind, "
                    "rating = excluded.rating, target_price = excluded.target_price, "
                    "thesis = excluded.thesis, model = excluded.model, "
                    "status = excluded.status, extracted_at = excluded.extracted_at",
                    (
                        group_id,
                        media_id,
                        txt_hash,
                        report_kind,
                        rating,
                        target_price,
                        thesis,
                        model,
                        status,
                    ),
                )
                self._conn.execute(
                    "DELETE FROM report_extraction_tickers WHERE group_id = ? AND media_id = ?",
                    (group_id, media_id),
                )
                for t in tickers or []:
                    code = str(t.get("code") or "").strip()
                    if not code:
                        continue
                    self._conn.execute(
                        "INSERT OR IGNORE INTO report_extraction_tickers "
                        "(group_id, media_id, code, name, stance) VALUES (?, ?, ?, ?, ?)",
                        (group_id, media_id, code, str(t.get("name") or ""), str(t.get("stance") or "")),
                    )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    # ---- 标的聚合编译（ima_ticker_digests，LLM 增量综述） ----

    def ima_ticker_code(self, ticker: str) -> str:
        """把标的筛选词解析成规范代码（聚合键）：纯数字/代码直通，名称查词表。

        与列表筛选同语义：纯数字按代码，非数字是名称（中文库名习惯）。
        """
        raw = str(ticker or "").strip()
        if not raw or raw.isdigit():
            return raw
        rows = self._rows(
            "SELECT code FROM report_extraction_tickers WHERE name = ? "
            "GROUP BY code ORDER BY COUNT(*) DESC LIMIT 1",
            (raw,),
        )
        return str(rows[0]["code"]) if rows else raw.upper()

    def ima_ticker_reports(self, code, group_ids=None, limit: int = 200) -> list[dict]:
        """单个标的的历史研报时间线（按可读库过滤）：标的页与综述编译共用。

        ponytail: 按 sort_date 取最近 limit 篇；热门标的历史更长，需要全量时再分页。
        """
        code = self.ima_ticker_code(code)  # 名称或代码都接受（列表筛选同语义）
        if not code:
            return []
        where = ["t.code = ?"]
        params: list = [code]
        groups = [str(g).strip() for g in (group_ids or []) if str(g).strip()]
        if groups:
            where.append(f"t.group_id IN ({', '.join('?' for _ in groups)})")
            params.extend(groups)
        params.append(max(int(limit), 1))
        return self._read_only_rows(
            "SELECT t.group_id AS group_id, t.media_id AS media_id, t.name AS ticker_name, "
            "t.stance AS stance, d.name AS name, d.sort_date AS sort_date, d.day AS day, "
            "d.has_txt AS has_txt, re.rating AS rating, re.target_price AS target_price, "
            "re.thesis AS thesis, re.report_kind AS report_kind, re.status AS status "
            "FROM report_extraction_tickers t "
            "JOIN ima_document_index d ON d.group_id = t.group_id AND d.media_id = t.media_id "
            "LEFT JOIN report_extractions re ON re.group_id = t.group_id AND re.media_id = t.media_id "
            f"WHERE {' AND '.join(where)} "
            "ORDER BY (d.sort_date = '') ASC, d.sort_date DESC, d.media_id DESC LIMIT ?",
            params,
        )

    def ima_ticker_groups(self, code) -> list[str]:
        """该标的被哪些库收录（综述按全部库编译，据此判定谁能看这份摘要）。"""
        normalized = self.ima_ticker_code(code)
        if not normalized:
            return []
        rows = self._read_only_rows(
            "SELECT DISTINCT group_id FROM report_extraction_tickers WHERE code = ?",
            (normalized,),
        )
        return [str(row["group_id"]) for row in rows]

    def ima_ticker_digest(self, code, kind: str = "ticker") -> dict:
        """读缓存的聚合综述（无则空字典）。"""
        rows = self._rows(
            "SELECT * FROM ima_ticker_digests WHERE kind = ? AND code = ?",
            (kind, str(code or "").strip()),
        )
        return rows[0] if rows else {}

    def ima_digest_candidates(
        self,
        kind: str = "ticker",
        group_ids=None,
        min_reports: int = 2,
        limit: int = 50,
    ) -> list[dict]:
        """聚合单元候选（按研报数排序）+ 当前源签名，调用方比签名决定是否重编。"""
        where: list[str] = []
        params: list = [kind]
        groups = [str(g).strip() for g in (group_ids or []) if str(g).strip()]
        if groups:
            where.append(f"t.group_id IN ({', '.join('?' for _ in groups)})")
            params.extend(groups)
        params.extend((max(int(min_reports), 1), max(int(limit), 1)))
        rows = self._rows(
            "SELECT t.code AS code, MAX(t.name) AS name, "
            "COUNT(DISTINCT t.group_id || '/' || t.media_id) AS report_count, "
            "COALESCE(MAX(d.sort_date), '') AS latest_date, "
            "COALESCE(g.signature, '') AS signature, COALESCE(g.digest, '') AS digest "
            "FROM report_extraction_tickers t "
            "JOIN ima_document_index d ON d.group_id = t.group_id AND d.media_id = t.media_id "
            "LEFT JOIN ima_ticker_digests g ON g.kind = ? AND g.code = t.code "
            f"WHERE {' AND '.join(where) or '1=1'} "
            "GROUP BY t.code HAVING report_count >= ? "
            "ORDER BY report_count DESC, latest_date DESC LIMIT ?",
            params,
        )
        for row in rows:
            row["source_signature"] = f"{row['report_count']}:{row['latest_date']}"
            # 缓存行不存在（没编过）或源签名变了才重编；失败行也落了签名，不空转惹 LLM
            row["stale"] = row["signature"] != row["source_signature"]
        return rows

    def save_ima_digest(
        self,
        code,
        *,
        kind: str = "ticker",
        name: str = "",
        signature: str = "",
        source_count: int = 0,
        digest: str = "",
        model: str = "",
        status: str = "ok",
    ) -> None:
        """写入聚合综述（签名相同则内容不会变，重编失败也要落行以免每轮重试）。"""
        with self._lock:
            try:
                self._conn.execute("BEGIN")
                self._conn.execute(
                    "INSERT INTO ima_ticker_digests (kind, code, name, signature, source_count, digest, model, status, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, datetime('now')) "
                    "ON CONFLICT(kind, code) DO UPDATE SET "
                    "name = excluded.name, signature = excluded.signature, "
                    "source_count = excluded.source_count, digest = excluded.digest, "
                    "model = excluded.model, status = excluded.status, "
                    "updated_at = excluded.updated_at",
                    (
                        kind,
                        str(code or "").strip(),
                        name,
                        signature,
                        int(source_count),
                        digest,
                        model,
                        status,
                    ),
                )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    def report_extractions_for_keys(
        self, keys: list[tuple[str, str]]
    ) -> dict[tuple[str, str], dict]:
        """批量取抽取结果（含标的），键为 (group_id, media_id)。"""
        out: dict[tuple[str, str], dict] = {}
        clean = [(str(g), str(m)) for g, m in keys if str(g) and str(m)]
        chunk = 200
        for i in range(0, len(clean), chunk):
            part = clean[i : i + chunk]
            conds = " OR ".join("(group_id = ? AND media_id = ?)" for _ in part)
            params = [x for pair in part for x in pair]
            rows = self._rows(
                "SELECT group_id, media_id, rating, target_price, thesis, status, model "
                f"FROM report_extractions WHERE {conds}",
                params,
            )
            if not rows:
                continue
            trows = self._rows(
                "SELECT group_id, media_id, code, name, stance "
                f"FROM report_extraction_tickers WHERE {conds}",
                params,
            )
            tickmap: dict[tuple[str, str], list[dict]] = {}
            for tr in trows:
                tickmap.setdefault((tr["group_id"], tr["media_id"]), []).append(
                    {"code": tr["code"], "name": tr["name"], "stance": tr["stance"]}
                )
            for r in rows:
                k = (r["group_id"], r["media_id"])
                out[k] = {
                    "rating": r["rating"],
                    "target_price": r["target_price"],
                    "thesis": r["thesis"],
                    "status": r["status"],
                    "model": r["model"],
                    "tickers": tickmap.get(k, []),
                }
        return out

    def ima_documents_by_keys(
        self,
        keys,
        readable_group_ids: list[str],
        *,
        group: str = "",
        query: str = "",
        day: str = "",
        tag: str = "",
    ) -> list[dict]:
        groups = _ima_authorized_groups(readable_group_ids, group)
        allowed = set(groups)
        pairs: list[tuple[str, str]] = []
        seen: set[tuple[str, str]] = set()
        for key in keys:
            try:
                group_id, media_id = (str(value).strip() for value in key)
            except (TypeError, ValueError):
                continue
            pair = (group_id, media_id)
            if group_id in allowed and media_id and pair not in seen:
                seen.add(pair)
                pairs.append(pair)
            if len(pairs) >= 200:
                break
        if not groups or not pairs:
            return []

        requested_query = str(query or "").strip()
        if requested_query and not _ima_query_usable(requested_query):
            requested_query = ""
        requested_day = str(day or "").strip()
        requested_tag = str(tag or "").strip()
        base_where, base_params, _rank_sql, _pattern, _rank_n = self._ima_page_filters(
            groups, "", requested_day, requested_tag
        )
        metadata_where, metadata_params, _rank_sql, _pattern, _rank_n = (
            self._ima_page_filters(
                groups, requested_query, requested_day, requested_tag
            )
        )
        pair_sql = " OR ".join(
            "(d.group_id = ? AND d.media_id = ?)" for _ in pairs
        )
        rows = self._read_only_rows(
            f"SELECT d.*, CASE WHEN {metadata_where} THEN 1 ELSE 0 END "
            "AS metadata_match FROM ima_document_index d "
            f"WHERE {base_where} AND ({pair_sql})",
            (
                *metadata_params,
                *base_params,
                *(value for pair in pairs for value in pair),
            ),
        )
        items = []
        for row in rows:
            item = _ima_public_document(row)
            item["_metadata_match"] = bool(row["metadata_match"])
            items.append(item)
        return items

    def ima_document_catalog_stats(self, group_ids: list[str]) -> dict[str, dict]:
        groups = _ima_authorized_groups(group_ids)
        if not groups:
            return {}
        placeholders = ", ".join("?" for _ in groups)
        rows = self._read_only_rows(
            "WITH counts AS ("
            "SELECT group_id, COUNT(*) AS document_count FROM ima_document_index "
            f"WHERE group_id IN ({placeholders}) GROUP BY group_id) "
            "SELECT counts.group_id, counts.document_count, "
            "d.day, d.sort_date, d.name, d.media_id FROM counts "
            "JOIN ima_document_index AS d ON d.rowid = ("
            "SELECT latest.rowid FROM ima_document_index AS latest "
            "WHERE latest.group_id = counts.group_id "
            "ORDER BY latest.sort_date DESC, latest.name DESC LIMIT 1)",
            groups,
        )
        return {
            row["group_id"]: {
                "document_count": int(row["document_count"]),
                "latest_day": row["day"],
                "latest_sort_date": row["sort_date"],
                "latest_title": row["name"],
                "latest_media_id": row["media_id"],
            }
            for row in rows
        }

    def ima_document_from_index(
        self,
        media_id: str,
        readable_group_ids: list[str],
        group: str = "",
    ) -> dict | None:
        media_id = str(media_id or "").strip()
        groups = _ima_authorized_groups(readable_group_ids, group)
        if not media_id or not groups:
            return None
        rows = self._read_only_rows(
            "SELECT * FROM ima_document_index WHERE media_id = ? "
            f"AND group_id IN ({', '.join('?' for _ in groups)}) "
            "ORDER BY valid_day DESC, day DESC, name DESC",
            (media_id, *groups),
        )
        if len(rows) != 1:
            return None
        return _ima_public_document(rows[0])

    def ima_document_index_count(self, group_id: str = "") -> int:
        if group_id:
            rows = self._read_only_rows(
                "SELECT COUNT(*) AS n FROM ima_document_index WHERE group_id = ?",
                (group_id,),
            )
        else:
            rows = self._read_only_rows("SELECT COUNT(*) AS n FROM ima_document_index")
        return int(rows[0]["n"] if rows else 0)

    def ima_downloads_between(self, group_id: str, started: int, finished: int) -> int:
        if not group_id or finished < started:
            return 0
        start = datetime.fromtimestamp(max(int(started) - 2, 0), UTC).isoformat()
        end = datetime.fromtimestamp(int(finished) + 2, UTC).isoformat()
        rows = self._read_only_rows(
            "SELECT COUNT(*) AS n FROM ima_document_index "
            "WHERE group_id = ? AND downloaded_at >= ? AND downloaded_at <= ?",
            (group_id, start, end),
        )
        return int(rows[0]["n"] if rows else 0)

    def ima_latest_download_batch(self, group_id: str) -> tuple[str, int]:
        """Newest downloaded_at and how many rows share that second."""
        rows = self._read_only_rows(
            "SELECT downloaded_at FROM ima_document_index "
            "WHERE group_id = ? AND downloaded_at != '' "
            "ORDER BY downloaded_at DESC LIMIT 1",
            (group_id,),
        )
        if not rows:
            return "", 0
        stamp = str(rows[0]["downloaded_at"] or "")
        prefix = stamp[:19]
        if len(prefix) < 19:
            return stamp, 1
        counted = self._read_only_rows(
            "SELECT COUNT(*) AS n FROM ima_document_index "
            "WHERE group_id = ? AND downloaded_at LIKE ?",
            (group_id, prefix + "%"),
        )
        return stamp, int(counted[0]["n"] if counted else 0)

    def get_tag_vocabulary(self) -> list[dict]:
        """读贴文打标词表（settings 持久化），返回「标签 + 关键词」对象数组。

        兼容旧格式：settings 里若是纯字符串数组（旧 LLM 打标版本），自动迁移——
        tag 在默认规则里则补默认关键词，否则给空关键词（管理页可见可改）。
        """
        default_tags = {r["tag"]: r.get("keywords") or [] for r in DEFAULT_TAG_RULES}
        raw = self.get_setting(TAG_VOCABULARY_KEY)
        if raw:
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, list) and parsed:
                    if isinstance(parsed[0], str):
                        # 旧格式：字符串数组 → 迁移为对象数组
                        return [
                            {"tag": t, "keywords": list(default_tags.get(t, []))}
                            for t in parsed
                        ]
                    rules = []
                    for r in parsed:
                        if not isinstance(r, dict) or not str(r.get("tag") or "").strip():
                            continue
                        rules.append(
                            {
                                "tag": str(r["tag"]).strip(),
                                "keywords": [
                                    str(k).strip() for k in (r.get("keywords") or []) if str(k).strip()
                                ],
                            }
                        )
                    if rules:
                        return rules
            except (TypeError, ValueError):
                pass
        return [dict(r) for r in DEFAULT_TAG_RULES]

    def set_tag_vocabulary(self, tags: list[dict]) -> None:
        """保存贴文打标词表（对象数组：tag + keywords）。"""
        self.set_setting(TAG_VOCABULARY_KEY, json.dumps(tags, ensure_ascii=False))

    def merge_default_tag_vocabulary(self) -> int:
        """把默认词表里还没有的标签追加进去，不改已有标签的关键词。返回新增条数。"""
        from .tagging import TAG_VOCABULARY_MAX

        current = self.get_tag_vocabulary()
        have = {r["tag"] for r in current}
        extra = [dict(r) for r in DEFAULT_TAG_RULES if r["tag"] not in have]
        room = max(0, TAG_VOCABULARY_MAX - len(current))
        extra = extra[:room]
        if not extra:
            return 0
        self.set_tag_vocabulary(current + extra)
        return len(extra)

    def tag_stats(self) -> dict:
        """打标统计（管理端回填进度展示用）。

        processed = 已成功执行规则（含零命中）；tagged = 实际有标签；
        pending = 尚未执行规则（'' 或 NULL，需回填）。
        """
        rows = self._rows(
            "SELECT COUNT(*) AS n, "
            "SUM(CASE WHEN tags != '' THEN 1 ELSE 0 END) AS processed, "
            "SUM(CASE WHEN tags != '' AND tags != '[]' THEN 1 ELSE 0 END) AS tagged "
            "FROM posts"
        )
        row = rows[0] if rows else {"n": 0, "processed": 0, "tagged": 0}
        total = _to_int(row["n"])
        processed = _to_int(row["processed"])
        return {
            "total": total,
            "processed": processed,
            "tagged": _to_int(row["tagged"]),
            "pending": total - processed,
        }

    def get_stock_names(self) -> list[str]:
        """读常用股票名表（settings 持久化），从未保存过时用内置默认名单。"""
        raw = self.get_setting(STOCK_NAMES_KEY)
        if raw:
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, list):
                    return [str(n) for n in parsed]
            except (TypeError, ValueError):
                pass
        return list(DEFAULT_STOCK_NAMES)

    def set_stock_names(self, names: list[str]) -> None:
        """保存常用股票名表。空列表表示管理员清空，不再回落到默认名单。"""
        self.set_setting(STOCK_NAMES_KEY, json.dumps(names, ensure_ascii=False))

    def get_stock_name_exclusions(self) -> list[str]:
        """管理员删掉、维护不得加回的股票名。"""
        raw = self.get_setting(STOCK_NAMES_EXCLUDED_KEY)
        if raw:
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, list):
                    seen, out = set(), []
                    for n in parsed:
                        name = str(n).strip()
                        if name and name not in seen:
                            seen.add(name)
                            out.append(name)
                    return out
            except (TypeError, ValueError):
                pass
        return []

    def set_stock_name_exclusions(self, names: list[str]) -> None:
        seen, out = set(), []
        for n in names or []:
            name = str(n).strip()
            if name and name not in seen:
                seen.add(name)
                out.append(name)
        self.set_setting(STOCK_NAMES_EXCLUDED_KEY, json.dumps(out, ensure_ascii=False))

    def sync_stock_name_exclusions(self, previous, updated) -> list[str]:
        """按管理员本次编辑更新排除表。返回新删掉的名字。"""
        prev = {str(n).strip() for n in previous or [] if str(n).strip()}
        new = {str(n).strip() for n in updated or [] if str(n).strip()}
        excluded = set(self.get_stock_name_exclusions())
        removed = sorted(prev - new)
        excluded.update(removed)
        excluded -= new
        self.set_stock_name_exclusions(sorted(excluded))
        return removed

    def get_stock_aliases(self) -> list[dict]:
        """读黑话别名表（settings 持久化），缺省空表。

        兼容旧数据：元素若是纯字符串（早期格式），视为无对应正式名，跳过。
        """
        raw = self.get_setting(STOCK_ALIASES_KEY)
        if raw:
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, list):
                    aliases = []
                    for a in parsed:
                        if isinstance(a, dict):
                            alias = str(a.get("alias") or "").strip()
                            stock = str(a.get("stock") or "").strip()
                            if alias and stock:
                                aliases.append({"alias": alias, "stock": stock})
                        elif isinstance(a, str) and a.strip():
                            # 旧格式纯字符串：只有别名无正式名，无法打标，忽略
                            continue
                    return aliases
            except (TypeError, ValueError):
                pass
        return []

    def set_stock_aliases(self, aliases: list[dict]) -> None:
        """保存黑话别名表。"""
        self.set_setting(STOCK_ALIASES_KEY, json.dumps(aliases, ensure_ascii=False))

    def merge_default_stock_aliases(self) -> dict:
        """去掉正式名切半等碎片别名，并合并种子黑话。返回 purged/seeded。"""
        from .tagging import reconcile_alias_table

        kept, purged, seeded = reconcile_alias_table(
            self.get_stock_aliases(), self.get_stock_names(), DEFAULT_STOCK_ALIASES
        )
        if purged or seeded:
            self.set_stock_aliases(kept)
        return {"purged": purged, "seeded": seeded}

    def get_tag_maintain_last(self) -> dict | None:
        """读最近一次标签维护摘要；无记录或损坏返回 None。"""
        raw = self.get_setting(TAG_MAINTAIN_LAST_KEY)
        if not raw:
            return None
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError):
            return None
        return parsed if isinstance(parsed, dict) else None

    def set_tag_maintain_last(self, data: dict) -> None:
        """保存最近一次标签维护摘要。"""
        self.set_setting(TAG_MAINTAIN_LAST_KEY, json.dumps(data, ensure_ascii=False))

    def aggregate_post_tags(self, limit: int = 50, ttl_seconds: int = 600) -> list[str]:
        """聚合贴文里出现过的全部标签（去重，按出现次数降序）。

        供前端动态标签筛选下拉使用（词表标签之外的实际标签，如股票名）。
        全表扫描 + Python 聚合，结果带 TTL 缓存（标签变化低频，10 分钟内
        新标签可接受）；防缓存击穿用 monotonic 时间戳。
        """
        now = time.monotonic()
        cached = getattr(self, "_tag_aggregate_cache", None)
        if cached is not None and now - getattr(self, "_tag_aggregate_at", 0.0) < ttl_seconds:
            return cached[:limit]
        counts: dict[str, int] = {}
        for row in self._read_only_rows("SELECT tags FROM posts WHERE tags != ''"):
            raw = row["tags"]
            if not raw:
                continue
            try:
                parsed = json.loads(raw)
            except (TypeError, ValueError):
                continue
            if not isinstance(parsed, list):
                continue
            for tag in parsed:
                tag = str(tag).strip()
                if tag:
                    counts[tag] = counts.get(tag, 0) + 1
        ranked = [tag for tag, _ in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))]
        self._tag_aggregate_cache = ranked
        self._tag_aggregate_at = now
        return ranked[:limit]

    # ---- 每日精选投递状态（按渠道幂等） ----
    def daily_report_delivered(self, user_id: int, report_date: str, channel: str) -> bool:
        """该用户当日该渠道是否已成功投递。"""
        rows = self._rows(
            "SELECT 1 FROM daily_report_deliveries "
            "WHERE user_id = ? AND report_date = ? AND channel = ? AND status = 'success'",
            (user_id, report_date, channel),
        )
        return bool(rows)

    def mark_daily_report_delivered(self, user_id: int, report_date: str, channel: str) -> None:
        """标记渠道当日投递成功；重复标记覆盖为成功（幂等）。"""
        self._execute(
            "INSERT INTO daily_report_deliveries (user_id, report_date, channel, status) "
            "VALUES (?, ?, ?, 'success') "
            "ON CONFLICT(user_id, report_date, channel) "
            "DO UPDATE SET status = 'success', updated_at = datetime('now')",
            (user_id, report_date, channel),
        )

    def mark_daily_report_failed(self, user_id: int, report_date: str, channel: str) -> None:
        """标记渠道当日投递失败（用于重试时区分，成功标记覆盖失败标记）。"""
        self._execute(
            "INSERT INTO daily_report_deliveries (user_id, report_date, channel, status) "
            "VALUES (?, ?, ?, 'failed') "
            "ON CONFLICT(user_id, report_date, channel) "
            "DO UPDATE SET status = 'failed', updated_at = datetime('now')",
            (user_id, report_date, channel),
        )

    def delete_daily_report_deliveries_older_than(self, days: int) -> int:
        """清理超过 N 天的每日精选投递状态，避免表无限增长。"""
        if days <= 0:
            return 0
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM daily_report_deliveries WHERE report_date < date('now', ?)",
                (f"-{days} days",),
            )
            self._conn.commit()
            return cur.rowcount

    # ---- 数据源稳定性事件 ----
    def add_source_event(
        self, platform: str, status: str, detail: str = "", ok_count: int = 0, fail_count: int = 0
    ) -> None:
        """记录一次数据源事件：ok（本轮有抓取成功）/ fail（本轮有失败）/ warn（降级）。

        ok_count/fail_count 是本轮该平台成功/失败的大V抓取次数，用于按
        「尝试次数」统计真实成功率，避免单个大V失败被同平台多数成功掩盖。
        """
        self._execute(
            "INSERT INTO source_events (platform, status, detail, ok_count, fail_count) "
            "VALUES (?, ?, ?, ?, ?)",
            (platform, status, detail[:300], int(ok_count), int(fail_count)),
        )

    def source_event_stats(self, platform: str, hours: int = 24) -> dict[str, int]:
        """最近 N 小时内的抓取成功/失败次数与降级事件数。

        ok/fail 按「尝试次数」求和；旧版事件行（迁移前 ok_count=0）按 1 次
        计，避免升级后 24h 内成功率瞬时归零。
        """
        rows = self._rows(
            "SELECT status, "
            "SUM(CASE WHEN ok_count > 0 THEN ok_count ELSE 1 END) AS ok, "
            "SUM(CASE WHEN fail_count > 0 THEN fail_count ELSE 1 END) AS fail, "
            "COUNT(*) AS n "
            "FROM source_events "
            "WHERE platform = ? AND created_at >= datetime('now', ?) "
            "GROUP BY status",
            (platform, f"-{hours} hours"),
        )
        out = {"ok": 0, "fail": 0, "warn": 0}
        for row in rows:
            status = row["status"]
            if status == "warn":
                out["warn"] = row["n"]
            elif status == "ok":
                out["ok"] = int(row["ok"] or 0)
            elif status == "fail":
                out["fail"] = int(row["fail"] or 0)
        return out

    def recent_source_events(self, limit: int = 30) -> list[dict]:
        return self._rows(
            "SELECT * FROM source_events ORDER BY id DESC LIMIT ?",
            (min(max(limit, 1), 200),),
        )

    def delete_source_events_older_than(self, days: int) -> int:
        if days <= 0:
            return 0
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM source_events WHERE created_at < datetime('now', ?)",
                (f"-{days} days",),
            )
            self._conn.commit()
            return cur.rowcount

    def delete_admin_logs_older_than(self, days: int) -> int:
        """删除超过 N 天的管理员操作日志，返回删除条数。"""
        if days <= 0:
            return 0
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM admin_logs WHERE created_at < datetime('now', ?)",
                (f"-{days} days",),
            )
            self._conn.commit()
            return cur.rowcount

    # ---- 飞书个人机器人 ----
    _PERSONAL_BOT_COLUMNS = frozenset({
        "app_id", "app_secret_ciphertext", "open_id", "chat_id",
        "tenant_brand", "status", "last_error", "verified_at", "last_success_at",
    })

    def get_feishu_personal_bot(self, user_id: int) -> dict | None:
        rows = self._rows(
            "SELECT * FROM feishu_personal_bots WHERE user_id = ?", (user_id,)
        )
        return rows[0] if rows else None

    def get_feishu_personal_bot_by_app(self, app_id: str) -> dict | None:
        rows = self._rows(
            "SELECT * FROM feishu_personal_bots WHERE app_id = ?", (app_id,)
        )
        return rows[0] if rows else None

    def save_feishu_personal_bot(self, user_id: int, app_id: str,
                                 app_secret_ciphertext: str, tenant_brand: str,
                                 status: str, *, open_id: str = "", chat_id: str = "",
                                 last_error: str = "") -> None:
        """按 user_id upsert 个人机器人记录（唯一约束：每用户一条）。"""
        self._execute(
            "INSERT INTO feishu_personal_bots "
            "(user_id, app_id, app_secret_ciphertext, tenant_brand, status, open_id, chat_id, last_error, verified_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, CASE WHEN ? = 'active' THEN datetime('now') ELSE NULL END, datetime('now')) "
            "ON CONFLICT(user_id) DO UPDATE SET "
            "app_id=excluded.app_id, app_secret_ciphertext=excluded.app_secret_ciphertext, "
            "tenant_brand=excluded.tenant_brand, status=excluded.status, open_id=excluded.open_id, "
            "chat_id=excluded.chat_id, last_error=excluded.last_error, "
            "verified_at=CASE WHEN excluded.status = 'active' THEN datetime('now') ELSE verified_at END, "
            "updated_at=datetime('now')",
            (user_id, app_id, app_secret_ciphertext, tenant_brand, status, open_id, chat_id, last_error, status),
        )

    def update_feishu_personal_bot(self, user_id: int, **kwargs) -> None:
        sets, params = [], []
        for key, value in kwargs.items():
            if key not in self._PERSONAL_BOT_COLUMNS:
                raise ValueError(f"非法个人机器人字段: {key}")
            sets.append(f"{key} = ?")
            params.append(value)
        if not sets:
            return
        sets.append("updated_at = datetime('now')")
        params.append(user_id)
        self._execute(
            f"UPDATE feishu_personal_bots SET {', '.join(sets)} WHERE user_id = ?", params
        )

    def delete_feishu_personal_bot(self, user_id: int) -> None:
        self._execute("DELETE FROM feishu_personal_bots WHERE user_id = ?", (user_id,))

    # ---- 飞书个人机器人注册会话 ----
    _REG_SESSION_COLUMNS = frozenset({
        "device_code_ciphertext", "registration_base_url", "verification_uri",
        "candidate_app_id", "candidate_app_secret_ciphertext", "candidate_tenant_brand",
        "expected_open_id", "bind_code_hash", "bind_code_expires_at",
        "session_expires_at", "poll_interval", "status", "last_error",
    })

    def create_feishu_registration_session(self, **kwargs) -> None:
        keys = [k for k in kwargs if k in self._REG_SESSION_COLUMNS or k == "session_id" or k == "user_id"]
        missing = {"session_id", "user_id", "device_code_ciphertext", "registration_base_url",
                   "verification_uri", "session_expires_at", "poll_interval", "status"} - set(keys)
        if missing:
            raise ValueError(f"注册会话缺少必填字段: {', '.join(sorted(missing))}")
        cols = ", ".join(keys)
        marks = ", ".join("?" for _ in keys)
        self._execute(
            f"INSERT INTO feishu_registration_sessions ({cols}) VALUES ({marks})",
            tuple(kwargs[k] for k in keys),
        )

    def get_feishu_registration_session(self, session_id: str) -> dict | None:
        rows = self._rows(
            "SELECT * FROM feishu_registration_sessions WHERE session_id = ?", (session_id,)
        )
        return rows[0] if rows else None

    def get_active_feishu_registration_session(self, user_id: int) -> dict | None:
        rows = self._rows(
            "SELECT * FROM feishu_registration_sessions WHERE user_id = ? "
            "AND status NOT IN ('expired', 'cancelled') ORDER BY created_at DESC LIMIT 1",
            (user_id,),
        )
        return rows[0] if rows else None

    def update_feishu_registration_session(self, session_id: str, **kwargs) -> None:
        sets, params = [], []
        for key, value in kwargs.items():
            if key not in self._REG_SESSION_COLUMNS:
                raise ValueError(f"非法注册会话字段: {key}")
            sets.append(f"{key} = ?")
            params.append(value)
        if not sets:
            return
        sets.append("updated_at = datetime('now')")
        params.append(session_id)
        self._execute(
            f"UPDATE feishu_registration_sessions SET {', '.join(sets)} WHERE session_id = ?",
            params,
        )

    def cancel_feishu_registration_sessions_by_user(self, user_id: int) -> None:
        """取消某用户所有未结束的注册会话（开始新会话前调用）。"""
        self._execute(
            "UPDATE feishu_registration_sessions SET status = 'cancelled', "
            "updated_at = datetime('now') WHERE user_id = ? AND status NOT IN ('expired', 'cancelled')",
            (user_id,),
        )

    def expire_stale_feishu_registration_sessions(self, now: int | None = None) -> int:
        """把已过期的非终态会话置为 expired（启动清理），返回处理条数。"""
        now = int(now if now is not None else time.time())
        stale = self._rows(
            "SELECT session_id FROM feishu_registration_sessions "
            "WHERE status NOT IN ('expired', 'cancelled', 'active') AND session_expires_at < ?",
            (now,),
        )
        for row in stale:
            self._execute(
                "UPDATE feishu_registration_sessions SET status = 'expired', "
                "updated_at = datetime('now') WHERE session_id = ?",
                (row["session_id"],),
            )
        return len(stale)

    # ---- AI Analysis Tasks ----

    def create_ai_task(self, name: str, description: str | None, target_kol_id: int,
                                 time_range_start_days_offset: int, time_range_start_time: str,
                                 time_range_end_days_offset: int, time_range_end_time: str,
                                 selected_kol_ids: list[int], prompt_template: str,
                                 schedule_day_of_week: str, schedule_time: str) -> int:
            """创建AI分析任务"""
            return self._execute(
                """INSERT INTO ai_analysis_tasks
                   (name, description, target_kol_id,
                    time_range_start_days_offset, time_range_start_time,
                    time_range_end_days_offset, time_range_end_time,
                    selected_kol_ids, prompt_template, schedule_day_of_week, schedule_time)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (name, description or "", target_kol_id,
                 time_range_start_days_offset, time_range_start_time,
                 time_range_end_days_offset, time_range_end_time,
                 json.dumps(selected_kol_ids), prompt_template,
                 schedule_day_of_week, schedule_time),
            )

    def update_ai_task(self, task_id: int, **kwargs) -> None:
            """更新AI分析任务"""
            allowed_fields = ["name", "description", "enabled", "target_kol_id",
                              "time_range_start_days_offset", "time_range_start_time",
                              "time_range_end_days_offset", "time_range_end_time",
                              "selected_kol_ids", "prompt_template",
                              "schedule_day_of_week", "schedule_time",
                              "last_run_at", "last_run_status", "next_run_at", "fail_count"]
            updates = []
            params = []
            for key, value in kwargs.items():
                if key in allowed_fields:
                    updates.append(f"{key} = ?")
                    if key == "selected_kol_ids" and isinstance(value, list):
                        params.append(json.dumps(value))
                    else:
                        params.append(value)
            if updates:
                updates.append("updated_at = datetime('now')")
                params.append(task_id)
                with self._lock:
                    self._conn.execute(
                        f"UPDATE ai_analysis_tasks SET {', '.join(updates)} WHERE id = ?",
                        params
                    )
                    self._conn.commit()

    def _parse_selected_kol_ids(self, value):
        """安全解析 selected_kol_ids，兼容多种格式"""
        if not value:
            return []
        if isinstance(value, list):
            return value
        # 尝试JSON解析
        try:
            return json.loads(value)
        except (json.JSONDecodeError, TypeError):
            pass
        # 尝试逗号分隔解析
        try:
            return [int(x.strip()) for x in value.split(',') if x.strip()]
        except (ValueError, TypeError):
            return []

    def get_ai_task(self, task_id: int) -> dict | None:
        """获取单个AI分析任务"""
        rows = self._rows("SELECT * FROM ai_analysis_tasks WHERE id = ?", (task_id,))
        if rows:
            task = dict(rows[0])
            task["selected_kol_ids"] = self._parse_selected_kol_ids(task["selected_kol_ids"])
            return task
        return None

    def list_ai_tasks(self, include_disabled: bool = True) -> list[dict]:
        """列出所有AI分析任务"""
        query = "SELECT * FROM ai_analysis_tasks"
        params = []
        if not include_disabled:
            query += " WHERE enabled = 1"
        query += " ORDER BY created_at DESC"
        rows = self._rows(query, params)
        tasks = []
        for row in rows:
            task = dict(row)
            task["selected_kol_ids"] = self._parse_selected_kol_ids(task["selected_kol_ids"])
            tasks.append(task)
        return tasks

    def delete_ai_task(self, task_id: int) -> None:
            """删除AI分析任务"""
            self._execute("DELETE FROM ai_analysis_tasks WHERE id = ?", (task_id,))

    def get_due_ai_tasks(self, now_str: str) -> list[dict]:
        """获取到期需要运行的任务（用于调度器）"""
        rows = self._rows(
            """SELECT * FROM ai_analysis_tasks WHERE enabled = 1
               AND (next_run_at IS NULL OR next_run_at <= ?)""",
            (now_str,)
        )
        tasks = []
        for row in rows:
            task = dict(row)
            task["selected_kol_ids"] = self._parse_selected_kol_ids(task["selected_kol_ids"])
            tasks.append(task)
        return tasks

    # ---- AI Analysis Logs ----

    def create_ai_log(self, task_id: int, started_at: str, status: str = "pending") -> int:
            """创建AI分析日志"""
            return self._execute(
                """INSERT INTO ai_analysis_logs
                   (task_id, started_at, status) VALUES (?, ?, ?)""",
                (task_id, started_at, status),
            )

    def update_ai_log(self, log_id: int, **kwargs) -> None:
            """更新AI分析日志"""
            allowed_fields = ["completed_at", "status", "message",
                              "prompt_tokens", "completion_tokens", "total_tokens", "output_post_id",
                              "prompt_text", "post_count"]
            updates = []
            params = []
            for key, value in kwargs.items():
                if key in allowed_fields:
                    updates.append(f"{key} = ?")
                    params.append(value)
            if updates:
                params.append(log_id)
                with self._lock:
                    self._conn.execute(
                        f"UPDATE ai_analysis_logs SET {', '.join(updates)} WHERE id = ?",
                        params
                    )
                    self._conn.commit()

    def get_ai_logs_for_task(self, task_id: int, limit: int = 50) -> list[dict]:
        """获取任务的执行日志（不含 prompt_text 全文，仅返回 has_prompt 标记）"""
        rows = self._rows(
            """SELECT id, task_id, started_at, completed_at, status, message,
                      prompt_tokens, completion_tokens, total_tokens, output_post_id,
                      post_count, created_at,
                      (prompt_text IS NOT NULL AND prompt_text != '') AS has_prompt
               FROM ai_analysis_logs WHERE task_id = ?
               ORDER BY created_at DESC LIMIT ?""",
            (task_id, limit)
        )
        return [dict(row) for row in rows]

    def get_ai_log_prompt(self, log_id: int) -> str | None:
        """获取单条日志记录的完整提示词"""
        rows = self._rows(
            "SELECT prompt_text FROM ai_analysis_logs WHERE id = ?",
            (log_id,)
        )
        if not rows:
            return None
        return rows[0]["prompt_text"] or None

    def delete_old_ai_logs(self, older_than_days: int = 30) -> int:
            """删除旧日志，返回删除数量"""
            if older_than_days <= 0:
                return 0
            with self._lock:
                cursor = self._conn.execute(
                    """DELETE FROM ai_analysis_logs
                       WHERE created_at < datetime('now', ?)""",
                    (f"-{older_than_days} days",),
                )
                self._conn.commit()
                return cursor.rowcount

    # ---- 飞书文档 OAuth 与来源 ----
    _FEISHU_DOCUMENT_SOURCE_COLUMNS = frozenset({
        "document_id", "title", "revision_id", "content_hash", "timeline_path",
        "txt_path", "asset_root", "entry_count", "published_record_json",
        "published_state_json", "display_mode", "display_name", "enabled", "sync_status",
        "last_checked_at", "last_success_at", "last_error", "deleted_at",
    })

    def create_feishu_oauth_session(
        self,
        state_hash: str,
        user_id: int,
        expires_at: int,
        code_verifier: str = "",
    ) -> None:
        verifier_ciphertext = self._encrypt_secret(code_verifier) if code_verifier else ""
        with self._lock:
            self._conn.execute(
                "DELETE FROM feishu_document_oauth_sessions WHERE expires_at < ? OR consumed_at IS NOT NULL",
                (int(time.time()),),
            )
            self._conn.execute(
                "INSERT INTO feishu_document_oauth_sessions "
                "(state_hash, user_id, expires_at, code_verifier_ciphertext) VALUES (?, ?, ?, ?)",
                (state_hash, int(user_id), int(expires_at), verifier_ciphertext),
            )
            self._conn.commit()

    def consume_feishu_oauth_session(self, state_hash: str, now: int) -> dict | None:
        with self._lock:
            try:
                self._conn.execute("BEGIN")
                row = self._conn.execute(
                    "SELECT * FROM feishu_document_oauth_sessions "
                    "WHERE state_hash = ? AND consumed_at IS NULL AND expires_at >= ?",
                    (state_hash, int(now)),
                ).fetchone()
                if row is None:
                    self._conn.rollback()
                    return None
                self._conn.execute(
                    "UPDATE feishu_document_oauth_sessions SET consumed_at = ? WHERE state_hash = ?",
                    (int(now), state_hash),
                )
                self._conn.commit()
                value = dict(row)
                ciphertext = str(value.pop("code_verifier_ciphertext", "") or "")
                value["code_verifier"] = (
                    decrypt_stored_secret(ciphertext, self.credential_key)
                    if ciphertext else ""
                )
                return value
            except Exception:
                self._conn.rollback()
                raise

    def save_feishu_oauth_credential(self, token: dict) -> None:
        access = str(token.get("access_token") or "").strip()
        refresh = str(token.get("refresh_token") or "").strip()
        if not access or not refresh or not self.credential_key:
            raise ValueError("飞书 OAuth 凭据不完整或未配置加密密钥")
        now = int(time.time())
        expires_at = now + int(token.get("expires_in") or 0)
        refresh_expires_at = now + int(token.get("refresh_token_expires_in") or token.get("refresh_expires_in") or 0)
        access_cipher = self._encrypt_secret(access)
        refresh_cipher = self._encrypt_secret(refresh)
        with self._lock:
            self._conn.execute(
                "INSERT INTO feishu_document_oauth "
                "(id, access_token_ciphertext, refresh_token_ciphertext, expires_at, refresh_expires_at, scopes, open_id, tenant_key, updated_at) "
                "VALUES (1, ?, ?, ?, ?, ?, ?, ?, datetime('now')) "
                "ON CONFLICT(id) DO UPDATE SET access_token_ciphertext=excluded.access_token_ciphertext, "
                "refresh_token_ciphertext=excluded.refresh_token_ciphertext, expires_at=excluded.expires_at, "
                "refresh_expires_at=excluded.refresh_expires_at, scopes=excluded.scopes, open_id=excluded.open_id, "
                "tenant_key=excluded.tenant_key, updated_at=datetime('now')",
                (
                    access_cipher,
                    refresh_cipher,
                    expires_at,
                    refresh_expires_at,
                    str(token.get("scope") or ""),
                    str(token.get("open_id") or ""),
                    str(token.get("tenant_key") or ""),
                ),
            )
            self._conn.commit()

    def get_feishu_oauth_credential(self, *, decrypt: bool = False) -> dict | None:
        rows = self._read_only_rows("SELECT * FROM feishu_document_oauth WHERE id = 1")
        if not rows:
            return None
        row = rows[0]
        if decrypt:
            row["access_token"] = decrypt_stored_secret(row.pop("access_token_ciphertext"), self.credential_key)
            row["refresh_token"] = decrypt_stored_secret(row.pop("refresh_token_ciphertext"), self.credential_key)
        else:
            row.pop("access_token_ciphertext", None)
            row.pop("refresh_token_ciphertext", None)
        return row

    # ---- 飞书文档应用配置（设置页可改，优先于环境变量） ----
    _FEISHU_DOCS_PLAIN_KEYS = ("app_id", "redirect_uri", "scopes", "interval_seconds")

    def set_feishu_docs_settings(self, values: dict) -> None:
        secret = str(values.get("app_secret") or "").strip()
        if secret:
            if not self.credential_key:
                raise ValueError("未配置 FEISHU_CREDENTIAL_KEY，无法保存应用密钥")
            self.set_setting("feishu_docs_app_secret", self._encrypt_secret(secret))
        for key in self._FEISHU_DOCS_PLAIN_KEYS:
            if values.get(key) is not None:
                self.set_setting(f"feishu_docs_{key}", str(values[key]))

    def get_feishu_docs_settings(self) -> dict:
        # 只读连接：同步线程每轮都会调用，不得抢占 DB._lock（与飞书来源读路径同一约定）
        out: dict[str, str] = {}
        for key in self._FEISHU_DOCS_PLAIN_KEYS:
            rows = self._read_only_rows(
                "SELECT value FROM settings WHERE key = ?", (f"feishu_docs_{key}",)
            )
            out[key] = str(rows[0]["value"]) if rows else ""
        cipher_rows = self._read_only_rows(
            "SELECT value FROM settings WHERE key = ?", ("feishu_docs_app_secret",)
        )
        cipher = str(cipher_rows[0]["value"]) if cipher_rows else ""
        if cipher.startswith(SECRET_PREFIX):
            out["app_secret"] = decrypt_stored_secret(cipher, self.credential_key)
        else:
            out["app_secret"] = cipher
        return out

    def upsert_feishu_document_source(self, parsed: dict[str, str]) -> dict:
        key_hash = hashlib.sha256(parsed["source_key"].encode()).hexdigest()
        with self._lock:
            self._conn.execute(
                "INSERT INTO feishu_document_sources "
                "(source_key_hash, host, source_type, source_token, canonical_url, group_id, media_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(source_key_hash) DO UPDATE SET "
                "host=excluded.host, source_type=excluded.source_type, source_token=excluded.source_token, "
                "canonical_url=excluded.canonical_url, enabled=1, deleted_at=NULL, sync_status='pending', "
                "last_error='', updated_at=datetime('now')",
                (
                    key_hash, parsed["host"], parsed["source_type"], parsed["source_token"],
                    parsed["canonical_url"], parsed["group_id"], parsed["media_id"],
                ),
            )
            self._conn.commit()
        row = self.get_feishu_document_source_by_hash(key_hash)
        if row is None:
            raise sqlite3.IntegrityError("飞书文档来源写入失败")
        return row

    def get_feishu_document_source_by_hash(self, source_key_hash: str) -> dict | None:
        rows = self._read_only_rows("SELECT * FROM feishu_document_sources WHERE source_key_hash = ?", (source_key_hash,))
        return rows[0] if rows else None

    def get_feishu_document_source(self, source_id: int) -> dict | None:
        rows = self._read_only_rows("SELECT * FROM feishu_document_sources WHERE id = ?", (int(source_id),))
        return rows[0] if rows else None

    def get_feishu_document_source_by_group(self, group_id: str) -> dict | None:
        rows = self._read_only_rows("SELECT * FROM feishu_document_sources WHERE group_id = ?", (group_id,))
        return rows[0] if rows else None

    def list_feishu_document_sources(
        self, *, active_only: bool = False, include_deleted: bool = False
    ) -> list[dict]:
        if active_only:
            where = "WHERE enabled = 1 AND deleted_at IS NULL"
        elif include_deleted:
            where = ""
        else:
            where = "WHERE deleted_at IS NULL"
        return self._read_only_rows(f"SELECT * FROM feishu_document_sources {where} ORDER BY id")

    def update_feishu_document_source(self, source_id: int, **kwargs) -> None:
        sets, params = [], []
        for key, value in kwargs.items():
            if key not in self._FEISHU_DOCUMENT_SOURCE_COLUMNS:
                raise ValueError(f"非法飞书文档字段: {key}")
            sets.append(f"{key} = ?")
            params.append(_to_bool(value) if key == "enabled" else value)
        if not sets:
            return
        sets.append("updated_at = datetime('now')")
        params.append(int(source_id))
        self._execute(f"UPDATE feishu_document_sources SET {', '.join(sets)} WHERE id = ?", params)

    def publish_feishu_document_source(self, source_id: int, **kwargs) -> None:
        values = dict(kwargs)
        values.update({"sync_status": "succeeded", "last_error": "", "last_checked_at": kwargs.get("last_success_at") or ""})
        self.update_feishu_document_source(source_id, **values)

    def soft_delete_feishu_document_source(self, source_id: int) -> dict | None:
        source = self.get_feishu_document_source(source_id)
        if source is None:
            return None
        now = datetime.now(UTC).isoformat()
        self.update_feishu_document_source(source_id, enabled=0, sync_status="disabled", deleted_at=now)
        return source
