"""交互式创建、修改或删除远程聊天账号。"""
import argparse
from getpass import getpass
import sys

from config import ConfigError, load_secrets
from world.remote_access import ACCOUNT_NAME, hash_password
from world.state import _atomic_write


def run(argv=None):
    parser = argparse.ArgumentParser(prog="python -m tools.web_account")
    commands = parser.add_subparsers(dest="action", required=True)
    update = commands.add_parser("set", help="创建账号或重置密码与权限")
    update.add_argument("username")
    update.add_argument("--admin", action="store_true", help="完整聊天控制台权限")
    update.add_argument("--user-id", help="绑定私聊身份 ID；管理员可以省略，默认使用 World 所有者")
    remove = commands.add_parser("remove", help="删除账号")
    remove.add_argument("username")
    args = parser.parse_args(argv)
    if not ACCOUNT_NAME.fullmatch(args.username):
        parser.error("账号须为 1 至 40 位字母、数字、下划线或连字符")

    try:
        config = load_secrets()
        accounts = config.get("web.remote_accounts", {})
        if args.action == "set":
            user_id = (args.user_id or "").strip()
            if (not args.admin and not user_id) or user_id.startswith(("group:", "qq:group:")):
                parser.error("--user-id 必须为有效的私聊身份")
            password = getpass("密码（12 至 256 个字符）：")
            if not 12 <= len(password) <= 256 or password != getpass("再输入一次密码："):
                parser.error("密码长度不合要求或两次输入不同")
            entry = {"role": "admin" if args.admin else "chat", "password_hash": hash_password(password)}
            if user_id:
                entry["user_id"] = user_id
            accounts[args.username] = entry
        else:
            if args.username not in accounts:
                parser.error("账号不存在")
            del accounts[args.username]
        config.data.setdefault("web", {})["remote_accounts"] = accounts
        _atomic_write(config.path, config.data)
    except (ConfigError, OSError, EOFError) as exc:
        print(f"无法更新远程账号：{exc}", file=sys.stderr)
        return 1
    print("远程账号已更新，重启 World 后生效。")
    return 0


if __name__ == "__main__":
    raise SystemExit(run())
