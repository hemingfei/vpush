"""SQLite feed query construction, independent of connection and row decoding."""
import json


def post_tag_like_pattern(tag: str) -> str:
    """posts.tags（JSON 数组文本）的元素边界 LIKE 模式（%"标签"%）。

    避免「宏观」误中「宏观经济」；标签含引号/反斜杠时 json.dumps 保证转义一致。
    """
    escaped = json.dumps(str(tag), ensure_ascii=False)[1:-1]
    escaped = escaped.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f'%"{escaped}"%'


def build_feed_query(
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
) -> tuple[str, tuple] | None:
    if not kol_ids:
        return None
    hidden = [p for p in (exclude_platforms or []) if p]
    if platform and hidden and platform in hidden:
        return None
    if kol_id:
        if kol_id not in kol_ids:
            return None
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
    return (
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
    )
