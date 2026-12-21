"""把被墙图床（主要是 X）的配图异步镜像到自建 CloudFlare ImgBed。

采集仍写入原始 URL；展示时优先用图床公开地址，失败则退回 /api/img-proxy。
"""
from __future__ import annotations

import hashlib
import json
import logging
import mimetypes
import threading
from datetime import UTC, datetime, timedelta
from urllib.parse import quote, urlparse

import httpx

from .avatar_cache import headers_for
from .logging_setup import redact_secrets
from .url_safety import is_safe_http_url, safe_get_limited

logger = logging.getLogger(__name__)

SOURCE_HOSTS = frozenset({
    "pbs.twimg.com",
    "video.twimg.com",
    "abs.twimg.com",
    "static-assets-1.truthsocial.com",
})
ALLOWED_TYPES = {
    "image/jpeg": "jpg",
    "image/png": "png",
    "image/webp": "webp",
    "image/gif": "gif",
    "video/mp4": "mp4",  # Truth 视频帖（图床支持视频）
    "video/quicktime": "mp4",  # Truth 部分视频返回 quicktime 类型，容器同为 mp4
}
MAX_BYTES = 10 * 1024 * 1024
VIDEO_MAX_BYTES = 60 * 1024 * 1024  # Trump 视频实测 13~36MB，留余量
VIDEO_EXTS = (".mp4", ".webm")
VIDEO_UPLOAD_TIMEOUT = 240
UPLOAD_TIMEOUT = 30
BATCH_LIMIT = 8
PURGE_LIMIT = 100
DEFAULT_RETENTION_DAYS = 30
MAX_RETENTION_DAYS = 3650
RETRY_AFTER = timedelta(minutes=15)
BROWSER_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"
)

_config = None


def configure(config) -> None:
    global _config
    _config = getattr(config, "imgbed", None)


def current_config():
    return _config


def enabled(config=None) -> bool:
    cfg = config if config is not None else _config
    if cfg is None:
        return False
    cfg = getattr(cfg, "imgbed", cfg)
    return bool(getattr(cfg, "base_url", "") and getattr(cfg, "token", ""))


def source_host(url: str) -> str:
    try:
        host = urlparse(url).hostname
    except Exception:
        return ""
    return (host or "").lower()


def is_source_url(url: str) -> bool:
    host = source_host(url)
    return host in SOURCE_HOSTS


def public_host() -> str:
    cfg = current_config()
    host = source_host(getattr(cfg, "base_url", "") if cfg is not None else "")
    return host or "img.053727.xyz"


def public_url(url: str) -> bool:
    return source_host(url) == public_host()


def _is_video_url(url: str) -> bool:
    return str(url).lower().split("?", 1)[0].endswith(VIDEO_EXTS)


def enqueue_urls(db, urls: list[str] | None) -> int:
    if not enabled() or not urls:
        return 0
    queued = 0
    for url in urls:
        raw = (url or "").strip()
        if not is_source_url(raw) or _is_video_url(raw):
            # 图床对视频不回 206，播放改走 /api/img-proxy 流式 Range
            continue
        if db.enqueue_hosted_image(raw):
            queued += 1
    return queued


def _mirror_candidate(raw: str) -> bool:
    return bool(raw) and not public_url(raw) and is_source_url(raw) and not _is_video_url(raw)


def rewrite_post_images(db, rows: list[dict]) -> None:
    """Resolve each unique source once per page, preserving post and image order."""
    unique = {}
    for row in rows:
        row["images"] = [url.strip() for url in row["images"] if isinstance(url, str)]
        unique.update(dict.fromkeys(row["images"]))
    sources = [url for url in unique if _mirror_candidate(url)]
    if sources:
        hosted = db.hosted_image_urls(sources)
        for row in rows:
            row["images"] = [hosted.get(url, url) for url in row["images"]]


def display_url(db, url: str) -> str:
    raw = (url or "").strip()
    if not _mirror_candidate(raw):
        return raw
    hosted = db.hosted_image_url(raw)
    return hosted or raw


def rewrite_urls(db, urls: list[str] | None) -> list[str]:
    if not urls:
        return []
    return [display_url(db, url) for url in urls]


def enqueue_recent_posts(db, limit: int = 40) -> int:
    rows = db.recent_mirrorable_image_rows(limit=limit)
    queued = 0
    for row in rows:
        raw = row.get("images") or ""
        try:
            urls = json.loads(raw) if isinstance(raw, str) and raw.startswith("[") else []
        except (TypeError, ValueError):
            urls = []
        queued += enqueue_urls(db, urls if isinstance(urls, list) else [])
    return queued


def apply_runtime(base_url: str, token: str, channel: str = "", channel_name: str = "", folder: str = "") -> None:
    from .config import ImgbedConfig

    current = current_config() or ImgbedConfig()
    configure(
        type("ImgbedRuntime", (), {"imgbed": ImgbedConfig(
            base_url=base_url or current.base_url,
            token=token or current.token,
            channel=channel or current.channel,
            channel_name=channel_name or current.channel_name,
            folder=folder or current.folder,
        )})()
    )


def probe(base_url: str) -> tuple[bool, str]:
    """轻量连通检查：主机应答（含 4xx）即算可达；网络错误/5xx 判失败。"""
    url = (base_url or "").strip()
    if not url:
        return False, "未配置图床地址"
    try:
        with _http_client(timeout=5, follow_redirects=False) as client:
            resp = client.get(url.rstrip("/") + "/", headers={"User-Agent": BROWSER_UA})
    except Exception as exc:  # noqa: BLE001 - 探测失败是结果不是异常
        return False, redact_secrets(f"{type(exc).__name__}: {exc}")[:200]
    if resp.status_code < 500:
        return True, ""
    return False, f"图床返回 HTTP {resp.status_code}"


def reset_to_env() -> None:
    """清除库内配置后回到环境变量/默认值。"""
    import os

    from .config import ImgbedConfig

    configure(type("ImgbedRuntime", (), {"imgbed": ImgbedConfig(
        base_url=os.environ.get("IMGBED_BASE_URL", "").strip(),
        token=os.environ.get("IMGBED_TOKEN", "").strip(),
        channel=os.environ.get("IMGBED_CHANNEL", "") or "telegram",
        channel_name=os.environ.get("IMGBED_CHANNEL_NAME", "") or "vpush-imgbed",
        folder=os.environ.get("IMGBED_FOLDER", "") or "vpush",
    )})())


def process_pending(db, config=None, limit: int = BATCH_LIMIT) -> int:
    if config is None:
        cfg = _config
    else:
        cfg = getattr(config, "imgbed", None) or config
    if not enabled(cfg):
        return 0
    enqueue_recent_posts(db)
    rows = db.list_pending_hosted_images(limit=limit)
    done = 0
    for row in rows:
        if _mirror_one(db, cfg, row):
            done += 1
    return done


def retention_days(db) -> int:
    raw = (db.get_setting("imgbed_retention_days") or "").strip()
    if not raw:
        return DEFAULT_RETENTION_DAYS
    try:
        days = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_RETENTION_DAYS
    return max(0, min(days, MAX_RETENTION_DAYS))


def purge_expired(db, config=None) -> int:
    days = retention_days(db)
    if days <= 0:
        return 0
    rows = db.list_hosted_images_older_than(days, PURGE_LIMIT)
    if not rows:
        return 0
    if config is None:
        cfg = _config
    else:
        cfg = getattr(config, "imgbed", None) or config
    drop = []
    remote = {}
    for row in rows:
        src = (row.get("source_url") or "").strip()
        hosted = (row.get("hosted_url") or "").strip()
        if not src:
            continue
        if not hosted:
            drop.append(src)
            continue
        remote.setdefault(hosted, []).append(src)
    for hosted, sources in remote.items():
        if db.hosted_url_has_newer(hosted, days):
            drop.extend(sources)
            continue
        if enabled(cfg) and _delete_remote(cfg, hosted):
            drop.extend(sources)
    return db.delete_hosted_images(drop) if drop else 0


def _mirror_one(db, cfg, row: dict) -> bool:
    source_url = (row.get("source_url") or "").strip()
    if not is_source_url(source_url):
        db.mark_hosted_image(source_url, status="skipped", last_error="非白名单图床")
        return False
    if not is_safe_http_url(source_url):
        db.mark_hosted_image(source_url, status="skipped", last_error="不安全的下载地址")
        return False
    existing = db.hosted_image_url(source_url)
    if existing:
        return False
    try:
        content, content_type = _download(source_url)
        digest = hashlib.sha256(content).hexdigest()
        reused = db.hosted_image_url_by_hash(digest)
        if reused:
            db.mark_hosted_image(
                source_url,
                status="ready",
                hosted_url=reused,
                content_hash=digest,
            )
            _prewarm_hosted_async(reused)
            return True
        hosted = _upload(cfg, source_url, content, content_type)
        db.mark_hosted_image(
            source_url,
            status="ready",
            hosted_url=hosted,
            content_hash=digest,
        )
        _prewarm_hosted_async(hosted)
        return True
    except Exception as exc:  # noqa: BLE001 - 镜像失败不能影响抓取
        db.mark_hosted_image(
            source_url,
            status="failed",
            last_error=redact_secrets(exc)[:300],
        )
        logger.warning("图床镜像失败 url=%s err=%s", source_url[:120], type(exc).__name__)
        return False


def _http_client(**kwargs) -> httpx.Client:
    return httpx.Client(**kwargs)


def _prewarm_hosted_async(hosted_url: str) -> None:
    """镜像成功后立刻拉一次公开地址，把 CF 边缘缓存烧热（新图首访不再吃 7-14s 冷启动）。"""
    if not hosted_url:
        return
    threading.Thread(target=_prewarm_hosted, args=(hosted_url,), daemon=True).start()


def _prewarm_hosted(hosted_url: str) -> None:
    try:
        with _http_client(timeout=15, follow_redirects=False) as client:
            client.get(hosted_url, headers={"User-Agent": BROWSER_UA})
    except Exception:  # noqa: BLE001, S110 - 预热失败不影响镜像
        pass


def _download(url: str) -> tuple[bytes, str]:
    is_video = url.lower().split("?", 1)[0].endswith(VIDEO_EXTS)
    max_bytes = VIDEO_MAX_BYTES if is_video else MAX_BYTES
    timeout = 90 if is_video else 15
    client = _http_client(timeout=timeout, follow_redirects=False, headers=headers_for(url))
    try:
        resp = safe_get_limited(client, url, max_bytes=max_bytes, timeout=timeout)
    finally:
        client.close()
    if resp.status_code != 200 or not resp.content:
        raise RuntimeError(f"源图下载失败 HTTP {resp.status_code}")
    content_type = (resp.headers.get("content-type") or "").split(";")[0].strip().lower()
    if content_type not in ALLOWED_TYPES:
        raise RuntimeError(f"非图片内容 {content_type or 'unknown'}")
    if len(resp.content) <= 2048:
        raise RuntimeError("图片过小")
    return resp.content, content_type


def _upload(cfg, source_url: str, content: bytes, content_type: str) -> str:
    ext = ALLOWED_TYPES[content_type]
    filename = f"{hashlib.sha1(source_url.encode()).hexdigest()[:16]}.{ext}"
    guessed = mimetypes.guess_type(filename)[0] or content_type
    params = {
        "uploadChannel": cfg.channel or "telegram",
        "returnFormat": "full",
        "uploadNameType": "index",
        "serverCompress": "false",
    }
    if cfg.channel_name:
        params["channelName"] = cfg.channel_name
    if cfg.folder:
        params["uploadFolder"] = cfg.folder.strip("/")
    files = {"file": (filename, content, guessed)}
    headers = {
        "Authorization": f"Bearer {cfg.token}",
        "User-Agent": BROWSER_UA,
        "Origin": cfg.base_url.rstrip("/"),
        "Referer": cfg.base_url.rstrip("/") + "/",
    }
    upload_timeout = VIDEO_UPLOAD_TIMEOUT if content_type == "video/mp4" else UPLOAD_TIMEOUT
    with _http_client(timeout=upload_timeout, follow_redirects=False) as client:
        resp = client.post(
            cfg.base_url.rstrip("/") + "/upload",
            params=params,
            files=files,
            headers=headers,
        )
    if resp.status_code != 200:
        raise RuntimeError(f"图床上传失败 HTTP {resp.status_code}")
    try:
        payload = resp.json()
    except ValueError as exc:
        raise RuntimeError("图床上传响应不是 JSON") from exc
    hosted = _extract_hosted_url(payload, cfg.base_url)
    if not hosted:
        raise RuntimeError("图床上传未返回公开地址")
    if not hosted.startswith(cfg.base_url.rstrip("/") + "/"):
        raise RuntimeError("图床返回了非本域地址")
    return hosted


def _extract_hosted_url(payload, base_url: str) -> str:
    items = payload if isinstance(payload, list) else [payload]
    for item in items:
        if not isinstance(item, dict):
            continue
        for key in ("publicUrl", "src"):
            raw = str(item.get(key) or "").strip()
            if not raw:
                continue
            if raw.startswith("/"):
                return base_url.rstrip("/") + raw
            return raw
    return ""


def _hosted_file_path(hosted_url: str, base_url: str) -> str:
    prefix = (base_url or "").rstrip("/") + "/file/"
    if hosted_url.startswith(prefix):
        return hosted_url[len(prefix):].lstrip("/")
    path = urlparse(hosted_url).path or ""
    marker = "/file/"
    if marker in path:
        return path.split(marker, 1)[1].lstrip("/")
    return ""


def _delete_remote(cfg, hosted_url: str) -> bool:
    path = _hosted_file_path(hosted_url, getattr(cfg, "base_url", ""))
    if not path:
        return True
    url = getattr(cfg, "base_url", "").rstrip("/") + "/api/manage/delete/" + quote(path, safe="/")
    headers = {
        "Authorization": f"Bearer {getattr(cfg, 'token', '')}",
        "User-Agent": BROWSER_UA,
    }
    try:
        with _http_client(timeout=15, follow_redirects=False) as client:
            resp = client.get(url, headers=headers)
    except Exception as exc:  # noqa: BLE001 - 删除失败下次再试
        logger.warning("图床删除失败 url=%s err=%s", hosted_url[:120], type(exc).__name__)
        return False
    if resp.status_code in (404, 410):
        return True
    if resp.status_code >= 400:
        logger.warning("图床删除失败 HTTP %s path=%s", resp.status_code, path[:120])
        return False
    try:
        payload = resp.json()
    except ValueError:
        return True
    if isinstance(payload, dict) and not payload.get("success", True):
        logger.warning("图床删除失败 path=%s", path[:120])
        return False
    return True


def utc_now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")


def retry_cutoff() -> str:
    return (datetime.now(UTC) - RETRY_AFTER).strftime("%Y-%m-%d %H:%M:%S")
