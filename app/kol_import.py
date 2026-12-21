import re

from . import kol_requests


def _normalize_weibo_id(external_id: str) -> str:
    """微博主页链接（https://weibo.com/u/<uid>）提取 UID。"""
    match = re.search(r"weibo\.com/u/(\d+)", external_id)
    return match.group(1) if match else external_id


def _parse_batch_kol_line(line: str, default_platform: str = "") -> tuple[str, str, str, str | None]:
    """批量导入单行解析：返回 (platform, external_id, nickname, error)。

    error 非空时本行失败。只认链接/组合码能识别出的平台（雪球主页/组合/微博/X/
    知识星球/ima）；纯数字 UID 或无法识别的 URL 不再回退默认平台。X 统一存 screen name。
    例外：default_platform == "system"（V平台 KOL 批量导入）时，支持「中文名 外部ID」
    （空格分隔，最后一个字段是外部 ID，中文名可省略）；识别出的链接仍按原平台导入。
    """
    nickname = ""
    external_id = ""
    platform = ""
    parse_error = None
    unrecognized = False
    for token in line.split():
        detected = kol_requests.detect_platform_from_link(token)
        if detected:
            ext, err = kol_requests.normalize_kol_request_input(detected, token)
            if err:
                parse_error = err
                continue
            platform, external_id, parse_error = detected, ext, None
            unrecognized = False
            continue
        if token.startswith(("http://", "https://")):
            if default_platform == "system" and not external_id:
                external_id = token  # V平台 KOL：无法识别的源地址直接作为外部 ID
            else:
                unrecognized = True
            continue
        if token.isdigit():
            if default_platform == "system" and not external_id:
                external_id = token
            else:
                unrecognized = True
            continue
        nickname = f"{nickname} {token}".strip()
    if not external_id:
        if default_platform == "system":
            # V平台：「中文名 外部ID」按空格拆分，最后一个字段是外部 ID；
            # 整行只有一段文本时仍把整行作为外部 ID
            tokens = line.split()
            if len(tokens) >= 2:
                return default_platform, tokens[-1], " ".join(tokens[:-1]), None
            if nickname:
                return default_platform, nickname, "", None
            return default_platform, "", "", "未识别到链接或ID，请至少输入一个 ID 或昵称"
        if unrecognized:
            return "", "", nickname, "无法识别平台，请粘贴雪球/微博/X/知识星球主页链接"
        return "", "", nickname, parse_error or "未识别到链接或ID"
    if not platform:
        if default_platform == "system":
            return default_platform, external_id, nickname, None
        return "", "", nickname, parse_error or "无法识别平台，请粘贴主页链接"
    ext, err = kol_requests.normalize_kol_request_input(platform, external_id)
    if err:
        return platform, "", nickname, err
    return platform, ext, nickname, None
