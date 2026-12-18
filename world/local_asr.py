"""Vosk 可选离线后端：模型共享，解码状态逐句独立，CPU 工作不占事件循环。"""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import re

from config import ROOT


class VoskRuntime:
    def __init__(self):
        self.executor = None
        self.model = None
        self.model_path = ""
        self.closed = False

    async def run(self, fn, *args):
        if self.closed:
            raise RuntimeError("本地识别服务已关闭")
        if self.executor is None:
            self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="voice-asr")
        future = asyncio.get_running_loop().run_in_executor(self.executor, fn, *args)
        # await 被打断不能强杀 C++；串行队列保证旧解码退出后才开始下一项。
        future.add_done_callback(lambda done: None if done.cancelled() else done.exception())
        return await asyncio.shield(future)

    def load(self, model_path):
        path = Path(model_path)
        if not path.is_absolute():
            path = ROOT / path
        path = path.resolve()
        if not (path / "am" / "final.mdl").is_file() or not (path / "conf" / "model.conf").is_file():
            raise RuntimeError("本地 Vosk 模型不存在或不完整，请先运行 tools/setup_local_asr.py")
        try:
            import vosk
        except ImportError:
            raise RuntimeError("未安装本地识别依赖，请安装 requirements-voice-local.txt") from None
        if self.model is None or str(path) != self.model_path:
            vosk.SetLogLevel(-1)
            self.model = vosk.Model(str(path))
            self.model_path = str(path)
        return self.model

    async def close(self):
        self.closed = True
        if self.executor is not None:
            await asyncio.to_thread(self.executor.shutdown, wait=True)
            self.executor = None
        self.model = None


class VoskASR:
    def __init__(self, cfg, runtime):
        self.cfg, self.runtime = cfg, runtime

    async def prepare(self):
        await asyncio.wait_for(self.runtime.run(self.runtime.load, self.cfg["model_path"]), self.cfg["timeout"])

    def _decoder(self):
        from vosk import KaldiRecognizer
        return KaldiRecognizer(self.runtime.load(self.cfg["model_path"]), 16000)

    async def recognize(self, queue, on_partial):
        decoder = await self.runtime.run(self._decoder)
        committed = []
        def normalized(parts):
            text = " ".join(part for part in parts if part).strip()
            return re.sub(r"(?<=[\u3400-\u9fff])\s+(?=[\u3400-\u9fff])", "", text)
        def decode(block):
            if block is None:
                return True, json.loads(decoder.FinalResult()).get("text", "")
            complete = decoder.AcceptWaveform(block)
            row = json.loads(decoder.Result() if complete else decoder.PartialResult())
            return complete, row.get("text" if complete else "partial", "")
        while True:
            try:
                block = await asyncio.wait_for(queue.get(), self.cfg["timeout"])
            except asyncio.TimeoutError:
                raise RuntimeError("本地识别等待音频超时") from None
            complete, text = await self.runtime.run(decode, block)
            if complete:
                committed.append(text)
            on_partial(normalized(committed if complete else committed + [text]))
            if block is None:
                return normalized(committed)
