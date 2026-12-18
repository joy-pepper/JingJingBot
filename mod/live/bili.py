# -*- coding: utf-8 -*-
"""B站直播开放平台（OpenLive）弹幕客户端。"""
from __future__ import annotations

import asyncio
import datetime
import hashlib
import hmac
import json
import logging
import os
import struct
import time
import uuid
import zlib
from typing import Any, Callable, Optional

import aiohttp

try:
    import brotli
except Exception:  # optional
    brotli = None

log = logging.getLogger("world.live.bili")

START_URL = "https://live-open.biliapi.com/v2/app/start"
HEARTBEAT_URL = "https://live-open.biliapi.com/v2/app/heartbeat"
END_URL = "https://live-open.biliapi.com/v2/app/end"

OP_HEARTBEAT = 2
OP_HEARTBEAT_REPLY = 3
OP_MESSAGE = 5
OP_AUTH = 7
OP_AUTH_REPLY = 8

DANMAKU_CMDS = {"LIVE_OPEN_PLATFORM_DM", "LIVE_OPEN_PLATFORM_DM_MIRROR"}


class BiliOpenLiveError(RuntimeError):
    pass


class BiliOpenLiveClient:
    def __init__(self, access_key_id: str, access_key_secret: str,
                 app_id: int, auth_code: str,
                 on_danmaku: Callable[[dict], None]):
        self.access_key_id = (access_key_id or "").strip()
        self.access_key_secret = (access_key_secret or "").strip()
        self.app_id = int(app_id or 0)
        self.auth_code = (auth_code or "").strip()
        self.on_danmaku = on_danmaku
        self._session: Optional[aiohttp.ClientSession] = None
        self._ws = None
        self._stop = asyncio.Event()
        self.game_id = ""
        self.room_id = 0
        self._auth_body = ""
        self._wss: list[str] = []
        self._seen: set[str] = set()
        self._last_error = ""

    @property
    def running(self) -> bool:
        return not self._stop.is_set()

    def _headers(self, body: bytes) -> dict:
        headers = {
            "x-bili-accesskeyid": self.access_key_id,
            "x-bili-content-md5": hashlib.md5(body).hexdigest(),
            "x-bili-signature-method": "HMAC-SHA256",
            "x-bili-signature-nonce": uuid.uuid4().hex,
            "x-bili-signature-version": "1.0",
            "x-bili-timestamp": str(int(datetime.datetime.now().timestamp())),
        }
        text = "\n".join(f"{k}:{v}" for k, v in headers.items())
        headers["Authorization"] = hmac.new(
            self.access_key_secret.encode(), text.encode(), hashlib.sha256
        ).hexdigest()
        headers["Content-Type"] = "application/json"
        headers["Accept"] = "application/json"
        return headers

    async def _request(self, url: str, body: dict) -> dict:
        if self._session is None:
            raise BiliOpenLiveError("HTTP session 未初始化")
        raw = json.dumps(body).encode("utf-8")
        async with self._session.post(url, data=raw, headers=self._headers(raw),
                                      timeout=aiohttp.ClientTimeout(total=15)) as resp:
            text = await resp.text()
            try:
                data = json.loads(text)
            except ValueError:
                raise BiliOpenLiveError("开放平台返回非 JSON：%s" % text[:200])
        if data.get("code") != 0:
            raise BiliOpenLiveError(
                "开放平台错误 code=%s message=%s request_id=%s" % (
                    data.get("code"), data.get("message"), data.get("request_id")))
        return data.get("data") or {}

    async def start(self) -> None:
        if not (self.access_key_id and self.access_key_secret
                and self.app_id and self.auth_code):
            raise BiliOpenLiveError("B站开放平台配置不完整")
        data = await self._request(START_URL, {
            "code": self.auth_code, "app_id": self.app_id,
        })
        game = data.get("game_info") or {}
        ws = data.get("websocket_info") or {}
        anchor = data.get("anchor_info") or {}
        self.game_id = str(game.get("game_id") or "")
        self._auth_body = str(ws.get("auth_body") or "")
        self._wss = list(ws.get("wss_link") or [])
        self.room_id = int(anchor.get("room_id") or 0)
        if not self.game_id or not self._auth_body or not self._wss:
            raise BiliOpenLiveError("开放平台未返回完整的弹幕连接信息")
        log.info("B站开放平台已启动：room=%s game=%s", self.room_id, self.game_id)

    async def end(self) -> None:
        game_id, self.game_id = self.game_id, ""
        if not game_id:
            return
        try:
            await self._request(END_URL, {"app_id": self.app_id, "game_id": game_id})
            log.info("B站开放平台场次已关闭：%s", game_id)
        except BiliOpenLiveError as exc:
            text = str(exc)
            if "code=7000" in text or "code=7003" in text:
                log.info("B站开放平台场次已关闭：%s", game_id)
            else:
                log.warning("关闭 B站场次失败：%s", text)
        except Exception as exc:
            log.warning("关闭 B站场次异常：%s", exc)

    async def run_forever(self) -> None:
        self._session = aiohttp.ClientSession()
        delay = 5.0
        try:
            while not self._stop.is_set():
                try:
                    await self.start()
                    await self._run_ws()
                    delay = 5.0
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self._last_error = str(exc)
                    if self._stop.is_set():
                        break
                    log.warning("B站弹幕连接失败，%.0fs 后重试：%s", delay, exc)
                    await asyncio.sleep(delay)
                    delay = min(max(delay * 2, 10.0), 60.0)
                finally:
                    await self._close_ws()
                    await self.end()
        finally:
            await self._close_ws()
            await self.end()
            if self._session is not None:
                await self._session.close()
                self._session = None

    async def stop(self) -> None:
        self._stop.set()
        await self._close_ws()

    async def _close_ws(self) -> None:
        ws, self._ws = self._ws, None
        if ws is not None and not ws.closed:
            try:
                await ws.close()
            except Exception:
                pass

    async def _run_ws(self) -> None:
        if not self._wss:
            raise BiliOpenLiveError("没有可用的弹幕服务器")
        if self._session is None:
            raise BiliOpenLiveError("HTTP session 未初始化")
        # 轮换 host，避免总连同一个节点
        url = self._wss[int(time.time()) % len(self._wss)]
        log.info("连接 B站弹幕：%s", url)
        self._ws = await self._session.ws_connect(
            url, heartbeat=None, timeout=15)
        await self._send_packet(OP_AUTH, self._auth_body.encode("utf-8"), 0)
        hb = asyncio.create_task(self._ws_heartbeat())
        ghb = asyncio.create_task(self._game_heartbeat())
        try:
            async for msg in self._ws:
                if msg.type == aiohttp.WSMsgType.BINARY:
                    for payload in self._unpack(msg.data):
                        await self._handle_payload(payload)
                elif msg.type == aiohttp.WSMsgType.ERROR:
                    raise BiliOpenLiveError("WebSocket 错误：%s" % self._ws.exception())
        finally:
            for task in (hb, ghb):
                if not task.done():
                    task.cancel()
            await asyncio.gather(hb, ghb, return_exceptions=True)

    async def _send_packet(self, op: int, body: bytes, protover: int = 0) -> None:
        ws = self._ws
        if ws is None or ws.closed:
            raise BiliOpenLiveError("WebSocket 未连接")
        total = 16 + len(body)
        await ws.send_bytes(struct.pack(">IHHII", total, 16, protover, op, 1) + body)

    async def _ws_heartbeat(self) -> None:
        while not self._stop.is_set() and self._ws is not None:
            await asyncio.sleep(30)
            if self._ws is not None and not self._ws.closed:
                await self._send_packet(OP_HEARTBEAT, b"{}", 0)

    async def _game_heartbeat(self) -> None:
        while not self._stop.is_set() and self.game_id:
            await asyncio.sleep(20)
            if not self.game_id:
                return
            try:
                await self._request(HEARTBEAT_URL, {"game_id": self.game_id})
            except Exception as exc:
                log.warning("B站项目心跳失败：%s", exc)
                await self._close_ws()
                return

    def _unpack(self, data: bytes) -> list[dict]:
        out: list[dict] = []
        offset = 0
        while offset + 16 <= len(data):
            total, header, protover, op, _seq = struct.unpack(
                ">IHHII", data[offset:offset + 16])
            if total <= 0 or header < 16 or offset + total > len(data):
                break
            body = data[offset + header:offset + total]
            offset += total
            if op == OP_MESSAGE:
                if protover in (0, 1):
                    self._append_json(body, out)
                elif protover == 2:
                    try:
                        out.extend(self._unpack(zlib.decompress(body)))
                    except Exception as exc:
                        log.warning("B站弹幕 zlib 解压失败：%s", exc)
                elif protover == 3:
                    if brotli is None:
                        log.warning("B站弹幕 brotli 包无法解压：未安装 brotli")
                    else:
                        try:
                            out.extend(self._unpack(brotli.decompress(body)))
                        except Exception as exc:
                            log.warning("B站弹幕 brotli 解压失败：%s", exc)
            elif op == OP_AUTH_REPLY:
                self._append_json(body, out)
            elif op == OP_HEARTBEAT_REPLY:
                pass
        return out

    @staticmethod
    def _append_json(body: bytes, out: list[dict]) -> None:
        text = body.decode("utf-8", errors="ignore").strip("\x00")
        if not text:
            return
        try:
            payload = json.loads(text)
        except ValueError:
            return
        if isinstance(payload, dict):
            out.append(payload)

    async def _handle_payload(self, payload: dict) -> None:
        cmd = str(payload.get("cmd") or "").split(":")[0]
        data = payload.get("data") or {}
        if cmd in DANMAKU_CMDS:
            text = str(data.get("msg") or "").strip()
            user = str(data.get("uname") or "观众").strip() or "观众"
            if not text:
                return
            key = str(data.get("msg_id") or data.get("id") or
                      (str(data.get("uid") or "") + "|" + str(data.get("ts") or "") + "|" + text))
            if key in self._seen:
                return
            self._seen.add(key)
            if len(self._seen) > 5000:
                self._seen = set(list(self._seen)[-2000:])
            did = str(data.get("uid") or "")
            self.on_danmaku({"user": user, "text": text, "user_id": did,
                             "raw": payload})
        elif cmd == "LIVE_OPEN_PLATFORM_INTERACTION_END":
            # 服务端结束场次，下一轮 run_forever 会重新 start。
            log.info("B站开放平台场次被服务端结束")
            await self._close_ws()