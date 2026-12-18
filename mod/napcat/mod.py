"""NapCat 渠道注册；账号连接和协议状态全部留在本模组。"""
from mod.napcat.config import load_config, qq_number
from mod.napcat.transport import NapCatTransport
from world.prompt_store import get_store

NAME = "napcat"
DESCRIPTION = "通过 NapCat / OneBot 11 收发个人 QQ 的私聊与群聊"
_transport = None


def create_transport(world, submit):
    global _transport
    _transport = NapCatTransport(world, submit, load_config())
    return _transport


def is_active():
    return _transport is not None and _transport.ready.is_set()


def PROMPT_BUILDER(world, scene):
    # 启用与连通分别展示；自身 QQ 只在 get_login_info 已通过账号校验后作为事实提供。
    if _transport is None or not _transport.settings.enabled:
        return ""
    prompts = get_store(world.cfg)
    connected = is_active()
    identity = prompts.render("mods/napcat/identity.md", self_qq=_transport.settings.self_id) if connected else ""
    return prompts.render("mods/napcat/channel.md",
                          connection_status="已连接，登录账号已确认" if connected else "尚未连接或正在重连，相关工具暂不可用",
                          identity_section=identity)


async def contacts(ctx, args):
    if not is_active():
        return "NapCat 尚未连接，请由人检查模组配置与 QQ 登录状态"
    return await _transport.contacts(args["kind"], args.get("query", ""), args.get("offset", 0), args.get("limit", 20))


def status(router, ctx):
    if _transport is None:
        return "NapCat 渠道未加载；请检查 channels.enabled"
    if not _transport.settings.enabled:
        return "NapCat 未启用；请检查 config/mods/napcat.json"
    return "NapCat 账号 %s：%s" % (_transport.settings.self_id, "已连接" if is_active() else _transport.last_error)


def command(router, ctx):
    """QQ 号只在模组解析，最终复用内核用户屏蔽命令及其权限。"""
    parts = (ctx.get("args") or "").split()
    if not parts or parts == ["status"]:
        return status(router, ctx)
    if len(parts) == 3 and parts[0] == "block":
        target = qq_number(parts[1])
        if not target:
            return "QQ 号必须是正整数"
        if _transport is None or not _transport.settings.self_id:
            return "NapCat 尚未配置登录账号，无法解析该 QQ 身份"
        entry = router.commands["set_user_blocked"]
        if not router.can(ctx["user_id"], entry.permission):
            return "还需要 %s 权限" % entry.permission
        if target == _transport.settings.self_id:
            return "不能把当前 NapCat 登录账号当作外部用户屏蔽"
        identity = "napcat:%s:user:%s" % (_transport.settings.self_id, target)
        return entry.handler(router, dict(ctx, args=identity + " " + parts[2]))
    return "NapCat 用法：%napcat status；%napcat block QQ号 on|off（开启|取消屏蔽）。设置屏蔽还需 set_user_blocked 权限。"


CHANNELS = {"napcat": create_transport}
COMMANDS = {"napcat": {"permission": "napcat", "description": "NapCat 命令入口：%napcat status / block QQ号 on|off / help", "handler": command}}
TOOLS = {
    "napcat_contacts": {
        "description": {"file": "contacts.md"},
        "parameters": {
            "type": "object", "properties": {
                "kind": {"type": "string", "enum": ["user", "group"], "description": "user 查好友，group 查群"},
                "query": {"type": "string", "maxLength": 100, "description": "按昵称、备注、QQ 号或群号筛选"},
                "offset": {"type": "integer", "minimum": 0, "maximum": 100000},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50},
            }, "required": ["kind"], "additionalProperties": False,
        }, "handler": contacts,
    },
}
