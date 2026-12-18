"""通用用户接收策略；渠道在产生流水、下载或命令记录之前调用。"""


def is_user_blocked(world, user_id):
    aliases = getattr(world, "aliases", None)
    uid = aliases.resolve(user_id) if aliases is not None else user_id
    check = getattr(getattr(world, "relations", None), "blocked", None)
    return bool(check(uid)) if callable(check) else False


def resolve_user(relations, ids, aliases, query):
    """按精确身份或短 ID 解析；同名不猜测，屏蔽不接受群 ID。"""
    query = str(query or "").strip()
    if not query or query.startswith(("group:", "#g")):
        return None
    uid = ids.user_of(query) if query.startswith("#") and ids is not None else None
    if not uid and (relations.get(query) or ":" in query):
        uid = query
    if not uid:
        candidates = {r.get("user_id") for r in relations.items if r.get("nickname") == query}
        for rows in getattr(relations, "members", {}).values():
            candidates.update(key for key, row in rows.items() if row.get("nickname") == query)
        candidates = {aliases.resolve(key) if aliases else key for key in candidates if key}
        if len(candidates) == 1:
            uid = candidates.pop()
    return (aliases.resolve(uid) if aliases else uid) if uid else None
