"""群聊跟进的会话计数、延时安排与取消策略。"""

import logging
import time

from .jobs import JOB_WAIT, P1

log = logging.getLogger("world.session")


class GroupFollowup:
    WAITS = (10.0, 20.0, 30.0)

    def __init__(self):
        self.topic = {}

    def schedule(self, scheduler, gid, stops=0, delay=None, *, conversation, reply_to):
        if delay is None:
            delay = self.WAITS[min(stops, len(self.WAITS) - 1)]
        count = self.topic.get(conversation, 1)
        # 当前跟进结束前就可能约好下一轮。同一个键只合并排队项。
        scheduler.schedule(
            JOB_WAIT, (gid, count, stops, conversation, reply_to),
            priority=P1, coalesce="wait:" + conversation, not_before=time.time() + delay,
            allow_active=True,
        )

    def on_new_batch(self, message, cancel):
        # 已有 Session 接收的缓冲消息不经过这里，沿用原先的取消时机。
        if message.scene == "group":
            cancel("wait:" + message.conv)

    async def run(self, world, session):
        gid, count, stops, conversation, reply_to = session.job.payload
        result = await world.on_group_followup(
            gid, count, stops, conversation=conversation, reply_to=reply_to)
        self.topic[conversation] = result.get("count", count)
        action = result.get("action")
        if action == "continue":
            self.schedule(session.scheduler, gid, conversation=conversation, reply_to=reply_to)
        elif action in ("wait", "stop", "failed"):
            nxt = stops + 1
            if nxt < 3:
                if action == "failed":
                    log.warning("群跟进：第 %d 轮判断失败，%g 秒后重试：%s", nxt,
                                self.WAITS[nxt], result.get("reason", "未知原因"))
                else:
                    log.info("群跟进：第 %d 轮 action=%s，%g 秒后再看", nxt, action, self.WAITS[nxt])
                self.schedule(session.scheduler, gid, stops=nxt, conversation=conversation, reply_to=reply_to)
            else:
                self.topic.pop(conversation, None)
                log.info("群跟进结束：conv=%s，已完成 %d 轮，最后结果=%s%s", conversation, nxt, action,
                         "，原因=" + result.get("reason", "未知") if action == "failed" else "")
