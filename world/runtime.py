"""启动 World、Web 和配置启用的渠道服务。"""
import argparse
import asyncio
import logging
import logging.handlers
import os
import signal
import socket
import time
from contextlib import nullcontext

from config import ConfigError, ROOT, load_app, load_secrets

from .config import load_config
from .engine import World
from .image_cleanup import cleanup_loop as cleanup_images
from .remote_access import load_remote
from .scheduler import Scheduler
from .shutdown import shutdown_step
from .ssh_tunnel import load_tunnel
from .trace import Trace
from .transport import TransportRouter
from .webchat import WebHub

LOGGER_NAME = "world"
log = logging.getLogger("world.runtime")


def setup_logging(level: int = logging.INFO) -> None:
    root = logging.getLogger()
    for handler in list(root.handlers):
        root.removeHandler(handler)
    root.setLevel(level)
    if not any(isinstance(h, logging.FileHandler) for h in root.handlers):
        fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s",
                                "%Y-%m-%d %H:%M:%S")
        log_dir = os.path.join(os.getcwd(), "logs")
        os.makedirs(log_dir, exist_ok=True)
        fh = logging.handlers.TimedRotatingFileHandler(
            os.path.join(log_dir, "world.log"), when="midnight",
            backupCount=14, encoding="utf-8")
        fh.setFormatter(fmt)
        root.addHandler(fh)
        sh = logging.StreamHandler()
        sh.setFormatter(fmt)
        root.addHandler(sh)
    logging.getLogger(LOGGER_NAME).setLevel(level)


async def serve(cfg, trace, enabled_channels=None, stop=None, *, remote=None, remote_port=0, tunnel=None):
    router = TransportRouter()
    world = World(cfg, emitter=router.send, trace=trace, mod_root=ROOT / "mod",
                  validate_target=router.validate_target)
    scheduler = Scheduler(world, on_new_batch=world.group_followup.on_new_batch)
    world.scheduler = scheduler
    hub = None
    audio_cleanup = None
    image_cleanup = None
    transports = []
    try:
        transports = world.mods.create_channels(scheduler.submit, enabled_channels)
        for channel, transport in transports:
            router.register(channel, transport.send)
        if cfg.web_enabled:
            hub = WebHub(cfg, world, scheduler.submit)
            router.register("web", hub.broadcast)
            world.trace.sink = hub.trace_sink
            await hub.start()
            if remote is not None:
                await hub.start_remote(remote, remote_port)

        await scheduler.start()
        world.deferred_replies.start(scheduler.schedule)
        for _, transport in transports:
            await transport.start()
        if tunnel is not None:
            tunnel.start()
        world.memory.start_search()
        world.maintenance.start()
        audio_cleanup = asyncio.create_task(world.tts.cleanup_loop(), name="audio-cleanup")
        image_cleanup = asyncio.create_task(
            cleanup_images(world.images, ROOT, cfg.room_dir), name="image-cleanup")
        await (stop if stop is not None else asyncio.Event()).wait()
    finally:
        # 先停止外部入口，再停调度和维护，最后关闭 World 的共享资源。
        with shutdown_step("World 服务清理"):
            if tunnel is not None:
                try:
                    with shutdown_step("SSH 隧道"):
                        await tunnel.close()
                except Exception:
                    log.exception("SSH 隧道关闭失败")
            for channel, transport in reversed(transports):
                try:
                    with shutdown_step(f"聊天渠道 {channel}"):
                        await transport.close()
                except Exception:
                    log.exception("渠道关闭失败")
            try:
                if hub is not None:
                    await hub.stop()
            finally:
                try:
                    try:
                        with shutdown_step("延迟回复服务"):
                            await world.deferred_replies.close()
                    finally:
                        with shutdown_step("调度器和模组"):
                            await scheduler.stop()
                finally:
                    if audio_cleanup is not None:
                        with shutdown_step("临时语音清理任务"):
                            audio_cleanup.cancel()
                            await asyncio.gather(audio_cleanup, return_exceptions=True)
                    if image_cleanup is not None:
                        with shutdown_step("临时图片清理任务"):
                            image_cleanup.cancel()
                            await asyncio.gather(image_cleanup, return_exceptions=True)
                    await world.close()


def _request_stop(stop, source):
    if not stop.is_set():
        log.info("收到退出请求：%s", source)
        stop.set()


async def _watch_stop_request(path, stop):
    # 运维脚本通过本次进程专属的文件请求退出。
    while not path.is_file():
        await asyncio.sleep(0.25)
    _request_stop(stop, "停止脚本")


async def _run_service(cfg, trace, enabled_channels, stop_request, *, remote, remote_port, tunnel):
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()

    def request_stop(_signum, _frame):
        loop.call_soon_threadsafe(_request_stop, stop, "Ctrl+C")

    try:
        loop.add_signal_handler(signal.SIGTERM, _request_stop, stop, "SIGTERM")
    except NotImplementedError:
        pass
    # Python 3.9 的默认 Ctrl+C 会打断事件循环并同时取消清理任务。
    # 让 Ctrl+C 走和停止脚本相同的退出流程，先回收子进程与管道。
    previous_sigint = signal.signal(signal.SIGINT, request_stop)
    watcher = asyncio.create_task(_watch_stop_request(stop_request, stop))
    try:
        await serve(cfg, trace, enabled_channels, stop,
                    remote=remote, remote_port=remote_port, tunnel=tunnel)
    finally:
        try:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)
        finally:
            signal.signal(signal.SIGINT, previous_sigint)
    log.info("退出阶段开始：事件循环和后台线程回收")
    return time.monotonic()


def run(argv=None):
    parser = argparse.ArgumentParser(prog="world.runtime")
    parser.add_argument("--trace", default="all", choices=["all", "full", "tools", "off"])
    parser.add_argument("--reasoning-chars", type=int, default=0)
    parser.add_argument("--no-channels", action="store_true", help="仅运行 World 和配置启用的 Web 服务")
    parser.add_argument("--record-trace", action="store_true", help="将交互轨迹追加到 logs/trace.log")
    args = parser.parse_args(argv)

    try:
        cfg = load_config()
        app = load_app()
        remote, remote_port = load_remote(app, load_secrets() if app.get("web.remote.enabled", False) else None)
        if remote is not None and (not cfg.web_enabled or remote_port == cfg.web_port):
            raise ConfigError("远程聊天需要启用 Web，并指定与本机 Web 不同的端口")
        tunnel = load_tunnel(app, remote_port) if remote is not None else None
        enabled = [] if args.no_channels else (
            app.get("channels.enabled", []) if "channels" in app.data else None)
    except ConfigError as exc:
        print(exc)
        return 2
    setup_logging(getattr(logging, cfg.log_level.upper(), logging.INFO))
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as lock:
        try:
            lock.bind(("127.0.0.1", cfg.lock_port))
            lock.listen(1)
        except OSError as exc:
            print(f"无法绑定 World 锁端口 {cfg.lock_port}：{exc}")
            return 3
        # 只有取得运行锁的实例可发布 PID，防止管理脚本指向第二个实例。
        process_dir = ROOT / "data"
        process_dir.mkdir(parents=True, exist_ok=True)
        pid = os.getpid()
        pid_file = process_dir / "world.pid"
        stop_request = process_dir / f"world.stop.{pid}"
        stop_request.unlink(missing_ok=True)
        pid_file.write_text(str(pid), encoding="ascii")
        try:
            record = (open(os.path.join("logs", "trace.log"), "a", encoding="utf-8")
                      if args.record_trace else nullcontext())
            with record as stream:
                trace = Trace(level=args.trace, max_reasoning=args.reasoning_chars, record=stream)
                loop_cleanup_started = asyncio.run(_run_service(
                    cfg, trace, enabled, stop_request, remote=remote, remote_port=remote_port, tunnel=tunnel))
                log.info("退出阶段结束：事件循环和后台线程回收，耗时 %.3f 秒",
                         time.monotonic() - loop_cleanup_started)
        except ConfigError as exc:
            print(exc)
            return 2
        except KeyboardInterrupt:
            pass
        finally:
            with shutdown_step("运行记录"):
                pid_file.unlink(missing_ok=True)
                stop_request.unlink(missing_ok=True)
    log.info("World 已退出")
    return 0


if __name__ == "__main__":
    raise SystemExit(run())
