"""延迟回复的约定存储与到期触发。"""

import asyncio
from datetime import datetime, timedelta

from .jobs import JOB_DEFER, P1


class DeferredReplies:
    def __init__(self, state, poll_seconds=15.0):
        self.state = state
        self.poll_seconds = max(0.05, float(poll_seconds))
        self.task = None

    def create(self, user_id, reply_to, conversation, minutes=None, note=""):
        try:
            minutes = max(1, min(120, int(minutes or 5)))
        except (TypeError, ValueError):
            minutes = 5
        now = datetime.now().astimezone()
        pending = self.state.data.setdefault("pending", {})
        items = pending.setdefault("deferred", [])
        items.append({
            "id": "d_%s" % now.strftime("%H%M%S"),
            "user_id": user_id,
            "reply_to": reply_to,
            "conversation": conversation or user_id,
            "at": (now + timedelta(minutes=minutes)).isoformat(),
            "note": (note or "")[:120],
            "status": "pending",
        })
        pending["deferred"] = items[-20:]
        return minutes

    def dispatch_due(self, schedule, now=None):
        now = now or datetime.now().astimezone()
        items = (self.state.data.get("pending") or {}).get("deferred") or []
        changed = False
        for item in items:
            if item.get("status") != "pending":
                continue
            try:
                due = datetime.fromisoformat(item.get("at", ""))
            except ValueError:
                item["status"] = "fired"
                changed = True
                continue
            if due <= now:
                # 沿用已触发标记；实际回复随后由队列中的 Session 执行。
                item["status"] = "fired"
                changed = True
                payload = {key: item[key] for key in ("user_id", "note", "reply_to", "conversation")
                           if key in item}
                schedule(JOB_DEFER, payload, priority=P1)
        if changed:
            self.state.save()

    def start(self, schedule):
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(self._run(schedule), name="deferred-replies")

    async def close(self):
        if self.task is not None:
            task, self.task = self.task, None
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _run(self, schedule):
        while True:
            await asyncio.sleep(self.poll_seconds)
            self.dispatch_due(schedule)
