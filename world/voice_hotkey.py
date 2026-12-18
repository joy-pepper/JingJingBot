"""按住说话快捷键：网页与本机共用绑定格式，本机只查询用户配置的按键。"""
import asyncio
import re
import sys

MODIFIERS = {"Ctrl": 0x11, "Alt": 0x12, "Shift": 0x10, "Meta": 0x5B}


def parse(binding):
    if not isinstance(binding, str):
        raise ValueError("快捷键应为字符串")
    parts = binding.split("+")
    code = parts[-1]
    modifiers = parts[:-1]
    if len(set(modifiers)) != len(modifiers) or any(key not in MODIFIERS for key in modifiers):
        raise ValueError("快捷键修饰键支持 Ctrl/Alt/Shift/Meta")
    if re.fullmatch(r"Key[A-Z]", code):
        vk = ord(code[-1])
    elif re.fullmatch(r"Digit[0-9]", code):
        vk = ord(code[-1])
    elif re.fullmatch(r"F([1-9]|1[0-9]|2[0-4])", code):
        vk = 0x6F + int(code[1:])
    elif code == "Space":
        vk = 0x20
    else:
        raise ValueError("快捷键主键支持 F1–F24、字母、数字和空格")
    return code, modifiers, vk


class GlobalHotkey:
    def __init__(self, binding, callback):
        if sys.platform != "win32":
            raise ValueError("本机全局快捷键当前支持 Windows，其他系统请选择页面快捷键")
        import ctypes
        self.user32 = ctypes.WinDLL("user32", use_last_error=True)
        self.user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
        self.user32.GetAsyncKeyState.restype = ctypes.c_short
        self.code, self.modifiers, self.vk = parse(binding)
        self.callback = callback
        self.task = None

    def pressed(self):
        if not self.user32.GetAsyncKeyState(self.vk) & 0x8000:
            return False
        return all(bool((self.user32.GetAsyncKeyState(vk) |
                         (self.user32.GetAsyncKeyState(0x5C) if name == "Meta" else 0)) & 0x8000) == (name in self.modifiers)
                   for name, vk in MODIFIERS.items())

    def start(self):
        self.task = asyncio.create_task(self._poll(), name="voice-hotkey")

    async def _poll(self):
        # 已按住的键必须先松开再武装；避免开始通话时误录正在进行的按键。
        previous = self.pressed()
        armed = not previous
        try:
            while True:
                down = self.pressed()
                if not down:
                    armed = True
                if armed and down != previous:
                    self.callback("begin" if down else "end")
                previous = down
                await asyncio.sleep(.015)
        finally:
            self.callback("cancel")

    async def close(self):
        if self.task is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None
