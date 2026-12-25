"""语音控制与播放器协议，复用本机 token / 远程管理员登录。"""
import asyncio
import json
from pathlib import Path
import uuid

from aiohttp import web

from .audio_io import devices
from .voice_config import load, save


def mount(hub, app):
    def authorize(request):
        if not hub._ok(request):
            raise web.HTTPForbidden(text="forbidden")
        account = request.get("remote_account")
        if account is not None:
            access = request.get("remote_access")
            if not account.admin or access is None or access.account(request) is None:
                raise web.HTTPForbidden(text="需要管理员身份管理角色的麦克风与播放设备")
        origin = request.headers.get("Origin")
        if origin:
            expected = request["remote_access"].origin if account else request.scheme + "://" + request.host
            if origin.rstrip("/") != expected.rstrip("/"):
                raise web.HTTPForbidden(text="请求来源无效")

    async def page(request):
        authorize(request)
        return hub._page("voice.html")

    async def worklet(request):
        authorize(request)
        text = (Path(__file__).parent / "web" / "voice-worklet.js").read_text(encoding="utf-8")
        return web.Response(text=text, content_type="application/javascript")

    async def client_script(request):
        authorize(request)
        text = (Path(__file__).parent / "web" / "voice.js").read_text(encoding="utf-8")
        return web.Response(text=text, content_type="application/javascript")

    async def status(request):
        authorize(request)
        result = hub.world.voice.status()
        result["people"] = [{"user_id": p["user_id"], "name": p.get("nickname") or p["user_id"],
                             "label": (p.get("nickname") or p["user_id"]) + " " + hub.world.ids.person_code(p["user_id"])}
                            for p in hub.world.relations.items if p.get("user_id")]
        result["default_user"] = result["config"]["user_id"] or hub.world.relations.owner
        try:
            result["devices"] = await asyncio.to_thread(devices)
        except Exception as exc:
            result["devices"] = []
            result["device_error"] = str(exc)[:180]
        return web.json_response(result)

    async def action(request):
        authorize(request)
        try:
            data = await request.json()
            if not isinstance(data, dict):
                raise ValueError("请求应为对象")
            op = data.get("op")
            if op == "start":
                await hub.world.voice.start(str(data.get("user_id") or ""), data.get("input"), data.get("device"))
            elif op == "stop":
                current = hub.world.voice.call
                if not data.get("call_id") or current is None or data["call_id"] == current.id:
                    await hub.world.voice.stop()
            elif op == "interrupt":
                hub.world.voice.interrupt()
            elif op == "mute":
                await hub.world.voice.mute(data.get("muted", True))
            elif op == "ptt":
                accepted = hub.world.voice.ptt(data.get("call_id"), data.get("action"), data.get("utterance_id"), "page")
                return web.json_response(dict(hub.world.voice.status(), accepted=accepted))
            elif op == "configure":
                call = hub.world.voice.call
                if call is not None and not call.closed:
                    raise ValueError("请先停止通话再切换身份、设备和播放后端")
                cfg = load()
                cfg["user_id"] = str(data.get("user_id") or "")
                if cfg["user_id"] and not hub.world.relations.get(cfg["user_id"]):
                    raise ValueError("无效 people 身份")
                cfg["input"].update(backend=data.get("input", cfg["input"]["backend"]),
                                    device=data.get("input_device"))
                for key in ("mode", "hotkey", "hotkey_scope"):
                    cfg["input"][key] = data.get(key, cfg["input"][key])
                cfg["asr"]["provider"] = data.get("provider", cfg["asr"]["provider"])
                cfg["playback"].update(backend=data.get("playback", cfg["playback"]["backend"]),
                                       device=data.get("output_device"))
                save(cfg)
            elif op == "test":
                return web.json_response(await hub.world.speech.speak("这是语音播放测试。"))
            else:
                raise ValueError("未知语音操作")
            return web.json_response(hub.world.voice.status())
        except Exception as exc:
            return web.json_response({"error": str(exc)[:250]}, status=400)

    async def player(request):
        authorize(request)
        ws = web.WebSocketResponse(heartbeat=10, max_msg_size=65536)
        await ws.prepare(request)
        speech = hub.world.speech

        async def send(data):
            authorize(request)
            await ws.send_json(data)

        ident = ""
        try:
            ident = await speech.attach(send)
            while not ws.closed:
                authorize(request)
                try:
                    message = await asyncio.wait_for(ws.receive(), 5)
                except asyncio.TimeoutError:
                    continue
                if message.type == web.WSMsgType.TEXT:
                    try:
                        data = json.loads(message.data)
                        if isinstance(data, dict):
                            if data.get("type") == "ready":
                                await speech.player_ready(ident, data.get("ready"))
                            else:
                                speech.report(ident, data.get("speech_id"), data.get("type"),
                                              data.get("position", 0), data.get("duration", 0), data.get("error", ""))
                    except (ValueError, TypeError):
                        await ws.close(code=1008, message=b"invalid report")
                elif message.type in (web.WSMsgType.CLOSE, web.WSMsgType.CLOSED, web.WSMsgType.ERROR):
                    break
        finally:
            if ident:
                await speech.detach(ident)
            await ws.close()
        return ws

    async def microphone(request):
        authorize(request)
        call = hub.world.voice.call
        if call is None or call.closed or call.id != request.query.get("call"):
            raise web.HTTPConflict(text="通话未开始或已经失效")
        if call.input_client:
            raise web.HTTPConflict(text="已有页面连接此通话的收音控制")
        owner = uuid.uuid4().hex
        call.input_client = owner
        ws = web.WebSocketResponse(heartbeat=10, max_msg_size=6400)
        try:
            await ws.prepare(request)
            while not ws.closed:
                authorize(request)
                if call.closed:
                    break
                try:
                    message = await asyncio.wait_for(ws.receive(), 5)
                except asyncio.TimeoutError:
                    continue
                if message.type == web.WSMsgType.BINARY:
                    if call.input_backend == "browser":
                        hub.world.voice.feed(call.id, message.data)
                elif message.type == web.WSMsgType.TEXT:
                    try:
                        data = json.loads(message.data)
                        if not isinstance(data, dict) or data.get("type") != "ptt":
                            raise ValueError("无效收音控制")
                        accepted = hub.world.voice.ptt(call.id, data.get("action"), data.get("utterance_id"), owner)
                        await ws.send_json({"type": "ptt", "accepted": accepted,
                                            "utterance_id": data.get("utterance_id")})
                    except (ValueError, TypeError):
                        await ws.close(code=1008, message=b"invalid capture command")
                elif message.type in (web.WSMsgType.CLOSE, web.WSMsgType.CLOSED, web.WSMsgType.ERROR):
                    break
        finally:
            call.input_client = ""
            ticket = call.capture_ticket
            if ticket is not None and call.ptt_owner == owner:
                hub.world.voice.ptt(call.id, "cancel", ticket[1], owner)
            if not call.closed and call.input_backend == "browser":
                await hub.world.voice.stop("浏览器麦克风断开", expected=call)
            await ws.close()
        return ws

    app.add_routes([web.get("/voice", page), web.get("/api/voice/status", status),
                    web.post("/api/voice/action", action), web.get("/api/voice/microphone", hub._stream(microphone)),
                    web.get("/api/voice/client", client_script),
                    web.get("/api/voice/worklet", worklet), web.get("/api/speech/player", hub._stream(player))])
