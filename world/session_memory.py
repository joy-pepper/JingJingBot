"""Session 自己持有的关联记忆策略与快照；World 只提供共享检索能力。"""
import asyncio
from copy import deepcopy
from datetime import datetime
import hashlib
import inspect
import json
import logging
import math

from .long_memory import stamp

log = logging.getLogger("world.session.memory")
MODES = {"auto", "once", "manual", "off"}


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def checked_filters(raw):
    if not isinstance(raw, dict) or set(raw) - {"people", "start", "end", "public_only"}:
        raise ValueError("关联记忆筛选只接受 people/start/end/public_only")
    result = deepcopy(raw)
    people = result.get("people", [])
    if not isinstance(people, list) or len(people) > 16 or any(not isinstance(v, str) or len(v) > 200 for v in people):
        raise ValueError("关联记忆 people 应为不超过 16 项的身份或名称列表")
    if "public_only" in result and type(result["public_only"]) is not bool:
        raise ValueError("关联记忆 public_only 必须为布尔值")
    for key in ("start", "end"):
        if result.get(key):
            result[key] = stamp(result[key])
    if result.get("start") and result.get("end") and result["start"] >= result["end"]:
        raise ValueError("关联记忆结束时间必须晚于开始时间")
    return result


def input_text(row):
    """检索使用实际话题；输入时间仍用于事件识别，避免每次时间变化都重新编码。"""
    text = str(row.get("content") or "")
    if text.startswith("【") and "时间：" in text.split("\n", 1)[0]:
        text = text.partition("\n")[2]
    if text.startswith("【收到的话】\n"):
        text = text[len("【收到的话】\n"):]
    if text.startswith("来源：") and "；接收时间：" in text.split("\n", 1)[0]:
        text = text.partition("\n")[2]
    return "" if text in ("（一个人待着）", "（时间到了）") else text[-500:]


class SessionMemory:
    def __init__(self):
        self.mode, self.query_builder = "auto", None
        self.limit, self.timeout_seconds = None, None
        self.filters = {}
        self.configured = False
        self.request_version = 0
        self.snapshot = {}
        self.last_error = ""

    def configure(self, *, mode="auto", query_builder=None, limit=None, timeout_seconds=None, filters=None):
        if mode not in MODES:
            raise ValueError("关联记忆 mode 应为 auto/once/manual/off")
        if query_builder is not None and (not callable(query_builder) or inspect.iscoroutinefunction(query_builder) or asyncio.iscoroutinefunction(query_builder)):
            raise ValueError("关联记忆 query_builder 必须是快速同步回调")
        if limit is not None and (type(limit) is not int or not 0 <= limit <= 100):
            raise ValueError("关联记忆 limit 应为 0~100，仍受场景长期记忆总量限制")
        if timeout_seconds is not None and (type(timeout_seconds) not in (int, float) or not math.isfinite(timeout_seconds) or not .01 <= timeout_seconds <= 1):
            raise ValueError("关联记忆等待时间应为 0.01~1 秒")
        filters = checked_filters({} if filters is None else filters)
        self.mode, self.query_builder = mode, query_builder
        self.limit, self.timeout_seconds, self.filters = limit, timeout_seconds, filters
        self.configured, self.snapshot = True, {}
        self.request_version = 0

    def request(self):
        self.request_version += 1

    def _valid_items(self, world, ctx):
        public = ctx.get("scene") == "group" or str(ctx.get("conversation") or "").startswith("group:")
        out = []
        for old in self.snapshot.get("items", []):
            current = world.memory.long_store.get(old["id"])
            if current and current["version"] == old["version"] and current["status"] == "active" and not (public and current["sensitivity"] == "private"):
                out.append(current)
        return out

    async def prepare(self, session, world, history, ctx, settings):
        display = settings["prompt"]
        limit = min(display["long_memory"]["limit"], display["related_memory"]["limit"],
                    self.limit if self.limit is not None else 100, 100)
        if self.mode == "off" or limit <= 0:
            self.snapshot = {}
            return {}
        scope = [str(world.cfg.brain_dir), ctx.get("scene", ""), ctx.get("conversation", ""), ctx.get("user_id", "")]
        scope_key = fingerprint(scope)
        same_scope = self.snapshot.get("scope") == scope_key
        # 手动和仅首次只冻结关联结果，原档案版本及隐私仍在每次生成前核验。
        manual = self.request_version != self.snapshot.get("request_version", 0)
        if same_scope and not manual and self.mode in ("once", "manual"):
            return dict(self.snapshot, items=self._valid_items(world, ctx)[:limit])
        if self.mode == "manual" and not manual:
            return {}
        service = getattr(world.memory, "vectors", None)
        # 只从保留的外部输入提取默认话题，不用系统提示词、工具结果或模型草稿反向自我联想。
        users = [row for row in history if row.get("role") == "user" and str(row.get("content", "")).startswith(("【输入时间：", "【接收时间：", "【消息时间：", "【事件发生时间："))]
        recent = [{"role": "user", "content": input_text(row)} for row in users[-3:] if input_text(row)]
        resume = getattr(session, "resume_version", 0)
        event_key = fingerprint([[str(r.get("content") or "")[-1000:] for r in users[-3:]], resume, self.request_version, limit,
                                 getattr(service, "model_key", ""), scope])
        if same_scope and self.snapshot.get("event_key") == event_key:
            return dict(self.snapshot, items=self._valid_items(world, ctx)[:limit])
        reason = "manual" if manual else "start" if not self.snapshot else "resume" if self.snapshot.get("resume_version") != resume else "input"
        event = dict(reason=reason, scene=ctx.get("scene", ""), conversation=ctx.get("conversation", ""),
                     user_id=ctx.get("user_id", ""), input=recent[-1]["content"] if recent else "",
                     recent_inputs=deepcopy(recent))
        filters, items, error, retrieved_at = deepcopy(self.filters), [], "", ""
        query = "\n".join(row["content"] for row in reversed(recent))
        try:
            if self.query_builder is not None:
                supplied = self.query_builder(session, deepcopy(event))
                if inspect.isawaitable(supplied):
                    if inspect.iscoroutine(supplied):
                        supplied.close()
                    raise ValueError("检索信息回调不能等待网络或模型调用")
                if isinstance(supplied, str):
                    query = supplied
                elif isinstance(supplied, dict) and not set(supplied) - {"query", "people", "start", "end", "public_only"}:
                    query = supplied.get("query", "")
                    filters.update({k:v for k,v in supplied.items() if k != "query"})
                else:
                    raise ValueError("检索信息回调应返回字符串或包含 query 的筛选对象")
            if not isinstance(query, str):
                raise ValueError("关联记忆 query 必须为字符串")
            filters = checked_filters(filters)
            filters["public_only"] = filters.get("public_only", False) or ctx.get("scene") == "group" or str(ctx.get("conversation") or "").startswith("group:")
            filters["archived"] = False
            if service is not None and service.running and query.strip():
                query = query[:service.settings["max_query_chars"]]
                query_key = fingerprint([query, filters, limit, service.model_key, world.memory.long_store.change_marker()])
                if same_scope and not manual and self.snapshot.get("query_key") == query_key and self.snapshot.get("items"):
                    items = self._valid_items(world, ctx)
                    retrieved_at = self.snapshot.get("retrieved_at", "")
                else:
                    budget = min(1., service.settings.get("prompt_wait_seconds", 1.), self.timeout_seconds or 1.)
                    items = await asyncio.wait_for(service.search(query, limit, **filters), budget)
                    retrieved_at = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")
            else:
                query_key = ""
        except asyncio.TimeoutError:
            error, query_key = "timeout", ""
        except Exception as exc:
            error, query_key = type(exc).__name__, ""
        if error and error != self.last_error:
            log.warning("Session 关联记忆准备失败，保留普通长期记忆：job=%s kind=%s", getattr(session, "job_id", ""), error)
        self.last_error = error
        self.snapshot = dict(scope=scope_key, event_key=event_key, query_key=query_key,
                             request_version=self.request_version, resume_version=resume,
                             retrieved_at=retrieved_at, items=items[:limit])
        return dict(self.snapshot, items=self._valid_items(world, ctx)[:limit])
