"""本机音频适配器：设备只在用户开始通话或选择扬声器播放时打开。"""
import asyncio
from array import array
from collections import deque
import math
import time
import threading


def devices():
    import sounddevice as sd
    return [{"id": i, "name": d["name"], "inputs": d["max_input_channels"],
             "outputs": d["max_output_channels"], "sample_rate": d["default_samplerate"]}
            for i, d in enumerate(sd.query_devices())]


def audio_info(path):
    import soundfile as sf
    with sf.SoundFile(str(path)) as audio:
        return {"duration": len(audio) / audio.samplerate, "sample_rate": audio.samplerate,
                "channels": audio.channels}


def echo_reference(path):
    import numpy as np
    import soundfile as sf
    data, rate = sf.read(str(path), dtype="float32", always_2d=True)
    mono = data.mean(axis=1)
    if rate != 16000 and len(mono):
        mono = np.interp(np.arange(0, len(mono), rate / 16000), np.arange(len(mono)), mono)
    return mono


class NativeInput:
    def __init__(self, device=None):
        self.device = device
        self.stream = None
        self.lock = threading.RLock()

    def start(self, loop, queue, packetize=None):
        import sounddevice as sd

        def callback(data, frames, timing, status):
            block = bytes(data)
            item = packetize(block) if packetize is not None else block
            if item is None:
                return

            def deliver():
                if queue.full():
                    # 丢帧后不能把残缺音频当完整一句话，消费端会重置当前识别。
                    queue.get_nowait()
                    queue.put_nowait(None)
                else:
                    queue.put_nowait(item)
            loop.call_soon_threadsafe(deliver)

        with self.lock:
            self.stream = sd.RawInputStream(samplerate=16000, channels=1, dtype="int16",
                                            blocksize=320, device=self.device, callback=callback)
            try:
                self.stream.start()
            except BaseException:
                self.stream.close()
                self.stream = None
                raise

    def close(self):
        with self.lock:
            if self.stream is not None:
                self.stream.abort()
                self.stream.close()
                self.stream = None


class Segmenter:
    """20ms 帧断句，开始确认前保留前滚；噪声门限和 VAD 同时成立才算人声。"""
    def __init__(self, cfg, detector=None):
        if detector is None:
            import webrtcvad
            detector = webrtcvad.Vad(int(cfg["mode"])).is_speech
        self.detector = detector
        self.cfg = cfg
        self.pending = bytearray()
        self.preroll = deque(maxlen=max(1, int(cfg["preroll_ms"] / 20)))
        self.active = False
        self.voiced = self.silent = self.total = 0
        self.voiced_ms = 0

    def feed(self, block):
        self.pending.extend(block)
        events = []
        while len(self.pending) >= 640:
            frame = bytes(self.pending[:640])
            del self.pending[:640]
            values = array("h", frame)
            rms = math.sqrt(sum(v * v for v in values) / len(values))
            voiced = rms >= self.cfg["min_rms"] and self.detector(frame, 16000)
            if voiced:
                self.voiced_ms += 20
            if not self.active:
                self.preroll.append(frame)
                self.voiced = self.voiced + 20 if voiced else 0
                if self.voiced >= self.cfg["start_ms"]:
                    self.active = True
                    self.total = self.voiced
                    self.silent = 0
                    events.append(("start", b"".join(self.preroll)))
                    self.preroll.clear()
            else:
                events.append(("audio", frame))
                self.total += 20
                self.voiced += 20 if voiced else 0
                self.silent = 0 if voiced else self.silent + 20
                if self.silent >= self.cfg["end_ms"] or self.total >= self.cfg["max_seconds"] * 1000:
                    events.append(("end", self.voiced >= self.cfg["min_ms"]))
                    self.active = False
                    self.voiced = self.silent = self.total = 0
        return events


class Speaker:
    def check_device(self, device):
        """合成前检查所选设备，实际打开输出流仍在播放时完成。"""
        import sounddevice as sd
        if not sd.query_devices(device, kind="output")["max_output_channels"]:
            raise RuntimeError("设备没有音频输出通道")

    async def play(self, path, device, report):
        import sounddevice as sd
        import soundfile as sf
        audio = sf.SoundFile(str(path))
        stream = None
        operation = None
        position = 0.0
        completed = False

        async def device_call(fn, *args):
            nonlocal operation
            operation = asyncio.create_task(asyncio.to_thread(fn, *args))
            try:
                # 取消 asyncio 等待并不会终止 PortAudio 工作线程，保留引用供退出时回收。
                return await asyncio.shield(operation)
            finally:
                if operation.done():
                    operation = None

        try:
            stream = sd.RawOutputStream(samplerate=audio.samplerate, channels=audio.channels,
                                        dtype="int16", device=device, latency="low")
            await device_call(stream.start)
            began = stream.time
            duration = len(audio) / audio.samplerate
            report("started", 0, duration)
            while True:
                block = audio.buffer_read(max(1, audio.samplerate // 50), dtype="int16")
                if not len(block):
                    break
                await device_call(stream.write, block)
                position = max(0, min(duration, stream.time - began - stream.latency))
                report("progress", position, duration)
            await device_call(stream.stop)
            report("completed", duration, duration)
            completed = True
        finally:
            if stream is not None:
                # abort 清掉设备尚未输出的缓冲；不把写入缓冲的采样数冒充播放进度。
                await asyncio.to_thread(stream.abort)
                if operation is not None:
                    # abort 先解除阻塞写入，线程退出后才能关闭设备，避免访问已释放句柄。
                    await asyncio.gather(operation, return_exceptions=True)
                if not completed:
                    report("stopped", position, len(audio) / audio.samplerate)
                await asyncio.to_thread(stream.close)
            audio.close()
