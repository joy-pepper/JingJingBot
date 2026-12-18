import asyncio
from copy import deepcopy
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from world.asr import ASRFactory
from world.local_asr import VoskRuntime, VoskASR
from world.voice_config import DEFAULTS, load, save
from world.voice_hotkey import GlobalHotkey, parse


class LocalASRTests(unittest.IsolatedAsyncioTestCase):
    async def test_local_model_is_shared_but_decoder_is_per_utterance(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            (path / "am").mkdir(); (path / "conf").mkdir()
            (path / "am" / "final.mdl").touch(); (path / "conf" / "model.conf").touch()
            models, decoders = [], []
            def model(name):
                item = object(); models.append(item); return item
            class Decoder:
                def __init__(self, item, rate):
                    decoders.append(self)
                def AcceptWaveform(self, data):
                    return data == b"commit"
                def Result(self):
                    return json.dumps({"text": "你 好"})
                def PartialResult(self):
                    return json.dumps({"partial": "世 界"})
                def FinalResult(self):
                    return json.dumps({"text": "世 界"})
            module = SimpleNamespace(Model=model, KaldiRecognizer=Decoder, SetLogLevel=lambda _: None)
            runtime = VoskRuntime()
            self.addAsyncCleanup(runtime.close)
            cfg = dict(DEFAULTS["asr"], provider="vosk", model_path=folder)
            with patch.dict("sys.modules", {"vosk": module}), patch("world.asr.load_secrets", side_effect=AssertionError("本地不应读取云凭据")):
                asr = VoskASR(cfg, runtime)
                await asr.prepare()
                for _ in range(2):
                    queue = asyncio.Queue()
                    for block in (b"commit", b"partial", None): queue.put_nowait(block)
                    partials = []
                    self.assertEqual(await asr.recognize(queue, partials.append), "你好世界")
                    self.assertEqual(partials, ["你好", "你好世界", "你好世界"])
            self.assertEqual(len(models), 1)
            self.assertEqual(len(decoders), 2)

    async def test_missing_model_explains_setup_before_start(self):
        factory = ASRFactory()
        self.addAsyncCleanup(factory.close)
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaisesRegex(RuntimeError, "模型不存在"):
                await factory(dict(DEFAULTS["asr"], provider="vosk", model_path=folder)).prepare()

    async def test_global_hotkey_edges_ignore_repeat_and_cancel_on_close(self):
        # 不读取实际键盘，用同一轮询逻辑验证按下/松开/关闭边界。
        hook = GlobalHotkey.__new__(GlobalHotkey)
        state, events = [False], []
        hook.pressed = lambda: state[0]
        hook.callback = events.append
        hook.task = None
        hook.start()
        await asyncio.sleep(.02)
        state[0] = True
        await asyncio.sleep(.05)
        state[0] = False
        await asyncio.sleep(.03)
        await hook.close()
        self.assertEqual(events, ["begin", "end", "cancel"])

    def test_hotkey_bindings_and_config_validation(self):
        self.assertEqual(parse("Ctrl+Alt+KeyV"), ("KeyV", ["Ctrl", "Alt"], 86))
        self.assertEqual(parse("F8")[2], 0x77)
        for invalid in ("Ctrl", "Ctrl+Ctrl+F8", "F25", "Escape", "Alt+", None):
            with self.assertRaises(ValueError): parse(invalid)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "voice.json"
            data = deepcopy(DEFAULTS)
            data["asr"]["provider"] = "vosk"
            save(data, path)
            self.assertEqual(load(path)["input"]["mode"], "push_to_talk")
            data["input"].update(backend="browser", hotkey_scope="global")
            with self.assertRaisesRegex(ValueError, "全局快捷键"):
                save(data, path)
            self.assertEqual(load(path)["input"]["backend"], "native")
