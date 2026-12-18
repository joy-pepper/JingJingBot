"""记录退出清理阶段的开始时间和耗时。"""

import logging
from contextlib import contextmanager
from time import monotonic

log = logging.getLogger("world.shutdown")


@contextmanager
def shutdown_step(label):
    # 先记录进入阶段，即使网络、设备或线程迟迟不返回也能定位等待点。
    started = monotonic()
    log.info("退出阶段开始：%s", label)
    try:
        yield
    finally:
        log.info("退出阶段结束：%s，耗时 %.3f 秒", label, monotonic() - started)
