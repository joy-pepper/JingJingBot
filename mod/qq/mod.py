"""QQ 渠道注册及连接生命周期。"""
import asyncio
import logging

from mod.qq.config import load_config
from config import ConfigError
from world.transport import Transport

NAME = "qq"
log = logging.getLogger("world.qq")


class QQTransport(Transport):
    def __init__(self, world, submit, settings):
        self.world = world
        self.submit = submit
        self.settings = settings
        self.client = None
        self.task = None

    async def start(self):
        import botpy
        from mod.qq.adapter import QQBot, install_group_full_mode, patch_group_at_user

        patch_group_at_user()
        install_group_full_mode()
        self.task = asyncio.create_task(self._connect(QQBot, botpy), name="channel:qq")

    async def _connect(self, client_type, botpy):
        # 平台连接损坏时只重建 QQ 客户端，同一时刻仅运行一个连接任务。
        while True:
            loop = asyncio.get_running_loop()
            previous_handler = loop.get_exception_handler()
            try:
                async with client_type(
                    self.world, self.submit, self.settings,
                    intents=botpy.Intents(public_messages=True),
                    is_sandbox=self.settings.sandbox, timeout=20,
                    bot_log=None, ext_handlers=False,
                ) as client:
                    self.client = client
                    # SDK 为阻塞入口安装了会停止事件循环的 handler，共享循环由通用入口管理。
                    connection = await client.start(
                        appid=self.settings.appid, secret=self.settings.appsecret, ret_coro=True)
                    loop.set_exception_handler(previous_handler)
                    while connection is not None:
                        await connection
                        connection = client.next_connection()
            except Exception:
                log.exception("QQ 连接中断，稍后重试")
            finally:
                self.client = None
                loop.set_exception_handler(previous_handler)
            await asyncio.sleep(15)

    async def send(self, target, text):
        if self.client is None or self.client.qq is None:
            raise ConnectionError("QQ 渠道尚未连接")
        await self.client.send_message(target, text)

    async def close(self):
        if self.task is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None


def create_transport(world, submit):
    settings = load_config()
    problems = settings.problems()
    if problems:
        raise ConfigError("；".join(problems))
    return QQTransport(world, submit, settings)


CHANNELS = {"qq": create_transport}
