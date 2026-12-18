"""QQ 模组的凭据连通性检查，不发送聊天消息。"""
import httpx

TOKEN_URL = "https://bots.qq.com/app/getAppAccessToken"
API_HOST = "api.sgroup.qq.com"
SANDBOX_HOST = "sandbox.api.sgroup.qq.com"
OK, BAD = "[ OK ]", "[FAIL]"


async def check_credentials(settings) -> bool:
    appid, secret, sandbox = settings.appid, settings.appsecret, settings.sandbox
    print("1) 校验 QQ 机器人凭据 …")
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            resp = await client.post(TOKEN_URL, json={"appId": appid, "clientSecret": secret})
            data = resp.json() if resp.text else {}
            token = data.get("access_token")
            if not token:
                code = data.get("code") if isinstance(data, dict) else None
                message = data.get("message") if isinstance(data, dict) else None
                print("   %s 平台没有下发 token：HTTP %s code=%s message=%s" % (BAD, resp.status_code, code, message))
                if code == 10004:
                    print("    → 平台说“机器人不存在”：AppID 填错了，或不是当前账号创建的机器人。")
                elif code in (100007, 100016):
                    print("    → AppSecret 不对：去开发设置重置后重新复制。")
                else:
                    print("    → 检查 AppID / AppSecret 是否复制完整（有无空格或换行）。")
                return False
            print("   %s access_token 获取成功（有效期 %s 秒）" % (OK, data.get("expires_in")))

            host = SANDBOX_HOST if sandbox else API_HOST
            me = await client.get(
                "https://%s/users/@me" % host,
                headers={"Authorization": "QQBot " + token, "X-Union-Appid": appid},
            )
            if me.status_code != 200:
                print("   %s 查询机器人信息失败：HTTP %s %s" % (BAD, me.status_code, me.text[:300]))
                if me.status_code == 401:
                    print("    → token 通过了，但接口拒绝访问：确认机器人已创建、且 AppID 正确。")
                return False
            info = me.json()
            print("   %s 机器人：%s（id=%s）" % (OK, info.get("username") or "?", info.get("id")))
            return True
    except httpx.HTTPError as exc:
        print("   %s 网络错误：%s" % (BAD, exc))
        return False
