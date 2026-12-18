"""转发 Web 调试台与已配置游戏之间的协议消息。"""

import asyncio
import json

import aiohttp
from aiohttp import web


async def _send_commands(browser, game_socket, game_id):
    started = False
    seq = 1  # hello 由服务端在连接时发送。
    async for message in browser:
        if message.type != aiohttp.WSMsgType.TEXT:
            continue
        try:
            data = json.loads(message.data)
        except ValueError:
            data = None
        kind = data.get("type") if isinstance(data, dict) else None
        if kind == "start" and not started:
            # 手动调试不创建 Game Session。游戏可用该选项处理输入完成后的帧。
            command = {"type": "start", "session": game_id, "options": {"manual": True}}
            started = True
        elif kind == "input" and started and isinstance(data.get("input"), dict):
            command = {"type": "input", "input": data["input"]}
        elif kind == "snapshot" and started:
            command = {"type": "snapshot"}
        elif kind == "stop":
            await game_socket.send_json({"type": "stop", "seq": seq + 1})
            return
        else:
            await browser.send_json({"type": "error", "message": "请先开始调试，并检查消息格式。"})
            continue
        seq += 1
        await game_socket.send_json(dict(command, seq=seq))


async def _send_messages(game_socket, browser):
    async for message in game_socket:
        if message.type == aiohttp.WSMsgType.TEXT:
            await browser.send_str(message.data)


async def relay(request, game, token, connect_timeout):
    browser = web.WebSocketResponse(heartbeat=30, max_msg_size=64 * 1024)
    await browser.prepare(request)
    try:
        # 连接超时只限制握手，游戏结算期间由页面按各游戏的时间等待结果。
        timeout = aiohttp.ClientTimeout(total=None, connect=connect_timeout, sock_read=None)
        async with aiohttp.ClientSession(trust_env=False, timeout=timeout) as client:
            game_socket = await asyncio.wait_for(client.ws_connect(game["url"]), timeout=connect_timeout)
            async with game_socket:
                await game_socket.send_json({"type": "hello", "protocol": 1, "token": token, "seq": 1})
                await browser.send_json({"type": "debug_connected"})
                tasks = (asyncio.create_task(_send_commands(browser, game_socket, game["id"])),
                         asyncio.create_task(_send_messages(game_socket, browser)))
                try:
                    done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                    for task in done:
                        task.result()
                finally:
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
    except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError):
        if not browser.closed:
            await browser.send_json({"type": "error", "message": "游戏连接失败或已断开，请确认游戏和桥接已启动。"})
    finally:
        await browser.close()
    return browser
