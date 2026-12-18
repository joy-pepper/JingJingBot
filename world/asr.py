"""豆包流式 ASR 二进制协议；凭据与错误不会回显到模型或页面。"""
import asyncio
import gzip
import json
import struct
import uuid

import aiohttp

from config import load_secrets


def packet(kind, payload, final=False):
    raw = gzip.compress(payload)
    return bytes([0x11, (kind << 4) | (2 if final else 0),
                  (0x10 if kind == 1 else 0) | 1, 0]) + struct.pack(">I", len(raw)) + raw


def response(data):
    if len(data) < 8:
        raise ValueError("ASR 返回了不完整协议包")
    header = (data[0] & 15) * 4
    kind, flags = data[1] >> 4, data[1] & 15
    offset = header
    if kind == 15:
        code = struct.unpack_from(">I", data, offset)[0]
        raise RuntimeError("ASR 服务拒绝请求，错误码 %s；请检查语音识别服务授权和资源配置" % code)
    if kind != 9:
        return {}, False
    if flags & 1:
        offset += 4
    size = struct.unpack_from(">I", data, offset)[0]
    body = data[offset + 4:offset + 4 + size]
    if len(body) != size:
        raise ValueError("ASR 返回包长度不符")
    if data[2] & 15 == 1:
        body = gzip.decompress(body)
    return json.loads(body.decode("utf-8")), bool(flags & 2)


class VolcASR:
    def __init__(self, cfg):
        self.cfg = cfg

    async def prepare(self):
        await self.probe()

    def headers(self):
        secret = load_secrets()
        values = [secret.get("voice.asr." + key) for key in ("api_key", "appid", "token")]
        # 独立识别凭据必须作为一组使用，避免 TTS API key 覆盖显式的 ASR appid/token。
        if not any(values):
            values = [secret.get("tts." + key) for key in ("api_key", "appid", "token")]
        api_key, appid, token = values
        headers = {"X-Api-Resource-Id": self.cfg["resource_id"],
                   "X-Api-Request-Id": str(uuid.uuid4()), "X-Api-Sequence": "-1"}
        if api_key:
            headers["X-Api-Key"] = api_key
        elif appid and token:
            headers.update({"X-Api-App-Key": appid, "X-Api-Access-Key": token})
        else:
            raise ValueError("未配置 ASR 凭据：在 secrets.local.json 填写 voice.asr.api_key，或 appid/token")
        return headers

    async def probe(self):
        """先验证握手授权，再打开麦克风；不发送任何环境音频。"""
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as client:
            try:
                ws = await client.ws_connect(self.cfg["url"], headers=self.headers(),
                                              timeout=aiohttp.ClientWSTimeout(ws_close=1))
            except aiohttp.ClientResponseError as exc:
                raise RuntimeError("ASR 连接失败（HTTP %s），请检查语音识别授权和资源ID" % exc.status) from None
            except asyncio.TimeoutError:
                raise RuntimeError("ASR 连接超时，请检查网络和识别服务") from None
            await ws.close()

    async def recognize(self, queue, on_partial):
        timeout = self.cfg["timeout"]
        headers = self.headers()
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=None, sock_connect=10)) as client:
            try:
                ws = await client.ws_connect(self.cfg["url"], headers=headers, heartbeat=10,
                                              timeout=aiohttp.ClientWSTimeout(ws_close=1), max_msg_size=1024 * 1024)
            except aiohttp.ClientResponseError as exc:
                raise RuntimeError("ASR 连接失败（HTTP %s），请检查语音识别授权和资源ID" % exc.status) from None
            async with ws:
                body = {"user": {"uid": "qqbot-dialogue"},
                        "audio": {"format": "pcm", "codec": "raw", "rate": 16000,
                                  "bits": 16, "channel": 1},
                        "request": {"model_name": "bigmodel", "enable_itn": True,
                                    "enable_punc": True, "show_utterances": True}}
                await ws.send_bytes(packet(1, json.dumps(body).encode("utf-8")))

                async def send():
                    buffer = bytearray()
                    while True:
                        chunk = await queue.get()
                        if chunk is None:
                            await ws.send_bytes(packet(2, bytes(buffer), final=True))
                            return
                        buffer.extend(chunk)
                        while len(buffer) >= 6400:
                            await ws.send_bytes(packet(2, bytes(buffer[:6400])))
                            del buffer[:6400]

                sender = asyncio.create_task(send())
                text = ""
                try:
                    while True:
                        try:
                            message = await asyncio.wait_for(ws.receive(), timeout)
                        except asyncio.TimeoutError:
                            raise RuntimeError("ASR 识别进度超时，请检查网络或识别服务") from None
                        if message.type != aiohttp.WSMsgType.BINARY:
                            if message.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.ERROR):
                                raise RuntimeError("ASR 在最终识别完成前断开")
                            continue
                        result, final = response(message.data)
                        data = result.get("result") or {}
                        if isinstance(data, list):
                            data = data[-1] if data else {}
                        text = str(data.get("text") or text)
                        on_partial(text)
                        if final:
                            await sender
                            return text.strip()
                finally:
                    sender.cancel()
                    await asyncio.gather(sender, return_exceptions=True)


class ASRFactory:
    """后端准备统一入口：本地识别不依赖云端凭据或联网探测。"""
    def __init__(self):
        from .local_asr import VoskRuntime
        self.local = VoskRuntime()

    def __call__(self, cfg):
        if cfg["provider"] == "volc":
            return VolcASR(cfg)
        if cfg["provider"] == "vosk":
            from .local_asr import VoskASR
            return VoskASR(cfg, self.local)
        raise ValueError("未知语音识别后端")

    async def close(self):
        await self.local.close()
