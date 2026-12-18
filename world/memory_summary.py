"""小时摘要与夜间档案整理：共享来源、输入预算及幂等结果提交。"""
from datetime import datetime, timedelta
import json
import logging

from .long_memory import MemoryChangeError, digest, people_of, stamp
from .prompt_store import get_store
from .clock import local_time
from .llm import LLM

log = logging.getLogger("world.memory.summary")
HOURLY_MID_LIMIT = 5


def source_units(sources, settings, *, stage="nightly"):
    """一次请求只判断一个小来源组；调用方按单元分别提交并继续其余单元。"""
    size = min(settings["source_batch_limit"], settings[
        "hourly_source_unit_limit" if stage == "hourly" else "source_unit_limit"])
    return [sources[start:start + size] for start in range(0, len(sources), size)]


def source_tag(item, groups=None, relations=None, ids=None):
    meta = item.get("meta") or {}
    scene = meta.get("scene") or ""
    conversation = str(meta.get("conversation") or meta.get("target") or "")
    if not scene:
        scene = "group" if conversation.startswith("group:") else "c2c"
    if scene == "group":
        gid = conversation.removeprefix("group:")
        name = str(groups.name_of(gid) or "")[:20] if groups else gid[:8]
        code = ids.group_code(gid) if ids else ""
        group = (groups.data.get(gid) or {}) if groups else {}
        private = group.get("privacy", "private") == "private"
        return "[群:%s%s]%s " % (name, " " + code if code else "", "[私密]" if private else ""), private
    if scene == "c2c":
        person = (relations.get(meta.get("user_id") or "") or {}) if relations else {}
        private = person.get("privacy", "private") == "private"
        return "[私密] " if private else "", private
    return "", False


def source_record(item, kind, locator, private=False, label=""):
    meta = item.get("meta") or {}
    when = item.get("observed_at") or item.get("ts")
    if not when:
        raise MemoryChangeError("记忆来源缺少事件时间")
    when = stamp(when)
    people = item.get("people") or [value for value in (meta.get("user_id"), meta.get("who"), meta.get("target_name")) if isinstance(value, str) and value]
    private = private or item.get("sensitivity") == "private" or meta.get("sensitivity") == "private"
    ref = "%s:%s:%s" % (kind, locator, digest(dict(item=item, private=private)))
    return dict(ref=ref, kind=kind, text=str(item.get("text") or ""), observed_at=when,
                people=people_of(people), sensitivity="private" if private else "public",
                label=label, raw=item)


def mid_sources(memory, day):
    date = day.strftime("%Y-%m-%d")
    out = []
    # 兼容旧版 23 点摘要按 end=次日 00:00 写入的记录，不遗漏最后一个小时。
    for offset in (0, 1):
        bucket = day + timedelta(days=offset)
        for index, item in enumerate(memory.mid_day(bucket)):
            belongs = str(item.get("hour") or item.get("ts") or "")[:10]
            if belongs != date:
                continue
            try:
                out.append(source_record(item, "mid", "%s:%d" % (bucket.strftime("%Y-%m-%d"), index)))
            except MemoryChangeError:
                log.warning("中期记忆来源时间无效，未纳入本轮整理：%s #%d", date, index)
    return out


def parse_plan(text):
    text = str(text or "").strip()
    if text.startswith("```"):
        text = "\n".join(text.splitlines()[1:])
        if text.rstrip().endswith("```"):
            text = text.rstrip()[:-3]
    try:
        value = json.loads(text)
    except ValueError:
        raise MemoryChangeError("输出不是完整 JSON 对象") from None
    if not isinstance(value, dict) or not isinstance(value.get("operations"), list):
        raise MemoryChangeError("输出必须包含 operations 数组，无变更时写空数组")
    return value


def materialize_mid(memory, result):
    for item in result.get("mid", []):
        observed = datetime.fromisoformat(item["observed_at"]).astimezone()
        memory.remember(item["text"], item["weight"], item["people"], item["sensitivity"],
                        kind="hourly", dt=observed,
                        extra={"id": item["id"], "hour": item["hour"], "sources": item["sources"],
                               "observed_at": item["observed_at"], "recorded_at": item["recorded_at"]})


class SummaryRunner:
    def __init__(self, cfg, memory, llm, trace=None):
        self.cfg, self.memory, self.llm, self.trace = cfg, memory, llm, trace
        self.settings = memory.settings

    def _payload(self, sources, candidates, scope, error, review_targets=None, context_limited=False, *, hourly=False):
        refs, displayed = {}, []
        for index, source in enumerate(sources, 1):
            ref = "S%d" % index
            refs[ref] = source
            displayed.append(dict(ref=ref, **{key: source[key] for key in
                                              ("kind", "text", "observed_at", "people", "sensitivity", "label")}))
            displayed[-1]["observed_at"] = local_time(source["observed_at"])
        old = []
        for index, candidate in enumerate(candidates, 1):
            ref = "L%d" % index
            refs[ref] = dict(candidate, kind="long", ref="long:%s:%s" % (candidate["id"], candidate["version"]))
            old.append(dict(ref=ref, **{key: candidate[key] for key in
                                       ("id", "version", "text", "people", "topic", "weight", "sensitivity", "observed_at", "protected")}))
            old[-1]["observed_at"] = local_time(candidate["observed_at"])
            if review_targets is not None:
                old[-1]["role"] = "target" if candidate["id"] in review_targets else "reference"
                excerpts = []
                for evidence in self.memory.long_store.sources(candidate["id"]):
                    raw = evidence.get("raw") or evidence
                    meta = raw.get("meta") or {}
                    excerpts.append(dict(kind=raw.get("kind", evidence.get("kind", "unknown")),
                                         observed_at=evidence.get("observed_at", candidate["observed_at"]),
                                         speaker=meta.get("who") or meta.get("user_id") or "",
                                         text=str(raw.get("text") or evidence.get("text") or "")[:400]))
                old[-1]["source_excerpts"] = sorted(excerpts, key=lambda row: row["observed_at"], reverse=True)[:2]
                for excerpt in old[-1]["source_excerpts"]:
                    excerpt["observed_at"] = local_time(excerpt["observed_at"])
        data = dict(period=scope, sources=displayed, candidates=old,
                    active=self.memory.long_store.stats(),
                    # 把实际生成额度交给提示词，避免人工改配置后预算提醒失真。
                    generation_max_tokens=self.settings["hourly_generation_max_tokens"] if hourly else self.settings["generation_max_tokens"],
                    generation_budget_scope=getattr(getattr(self.llm, "profile", None), "capabilities", {}).get("output_budget_scope", "total"),
                    active_target_count=self.settings["active_target_count"],
                    active_target_chars=self.settings["active_target_chars"],
                    max_text_chars=self.settings["max_text_chars"], max_operations=self.settings["max_operations"])
        data["time_basis"] = "全部时间已换算为运行环境的本地时间，格式为 年-月-日 时:分:秒，无需再换算时区。"
        data["unit"] = "一条旧档案目标及相关参考" if review_targets is not None else "一个中短期来源小组"
        data["allowed_operations"] = ["update", "merge", "archive", "keep"] if review_targets is not None else ["create", "update", "merge", "archive", "keep"]
        if hourly:
            data["max_mid_items"] = HOURLY_MID_LIMIT
        if review_targets is not None:
            data.update(review_targets=[row["id"] for row in candidates if row["id"] in review_targets],
                        context_limited=context_limited, reference_coverage="partial_hybrid_retrieval" if getattr(getattr(self.memory, "vectors", None), "running", False) else "partial_keyword_retrieval",
                        reference_note="相关记忆与来源节选均非完整历史；未检索到不代表不存在，摘要及角色陈述不能当作独立验证。")
        if error:
            data["previous_error"] = error[:400]
        return data, refs

    def _messages(self, template, payload):
        store = get_store(self.cfg)
        text = store.render(template)
        if template != "memory/review.md":
            text += "\n\n" + store.render("memory/changes.md")
        return [{"role": "system", "content": text},
                {"role": "user", "content": json.dumps(payload, ensure_ascii=False)}]

    @staticmethod
    def estimate(messages):
        # 用 UTF-8 字节数作保守 token 估计，不假装与所有供应商的 tokenizer 精确一致。
        return len(json.dumps(messages, ensure_ascii=False).encode("utf-8")) + 128

    def fit(self, template, sources, candidates, scope, error="", fixed_sources=False, review_targets=None):
        sources, candidates = list(sources), list(candidates)
        limited = False
        while True:
            data, refs = self._payload(sources, candidates, scope, error, review_targets, limited,
                                       hourly=template == "memory/hourly.md")
            messages = self._messages(template, data)
            if self.estimate(messages) <= self.settings["input_budget_tokens"] - 1600:
                return sources, candidates, refs, messages
            if not fixed_sources and len(sources) > 1:
                sources.pop()
            elif candidates and (sources or len(candidates) > 1):
                candidates.pop()
                limited = True
            else:
                # 单条超大旧档案不能默默移出候选，否则每轮复核都没有进展。
                raise MemoryChangeError("单条来源、档案或提示词超过整理输入预算，请提高 memory.json 的 input_budget_tokens")

    def _mid(self, entries, refs, batch_id, scope):
        if not isinstance(entries, list) or len(entries) > HOURLY_MID_LIMIT:
            raise MemoryChangeError("mid 必须为至多 %d 条的数组" % HOURLY_MID_LIMIT)
        out = []
        for index, item in enumerate(entries):
            if not isinstance(item, dict) or not isinstance(item.get("text"), str) or not 4 <= len(item["text"].strip()) <= 300:
                raise MemoryChangeError("中期记忆正文应为 4–300 字")
            references = item.get("sources")
            if not isinstance(references, list) or not references or any(not isinstance(ref, str) or ref not in refs for ref in references):
                raise MemoryChangeError("中期记忆必须引用已提供的 sources")
            evidence = [refs[ref] for ref in references]
            if any(source.get("kind") == "long" for source in evidence):
                raise MemoryChangeError("中期摘要只能引用本批新来源 S，不能把长期候选反复写成中期摘要")
            weight = item.get("weight", 60)
            if type(weight) is not int or not 1 <= weight <= 100:
                raise MemoryChangeError("中期记忆权重应为 1–100")
            out.append(dict(id="mid_" + digest([batch_id, index])[:24], text=item["text"].strip(), weight=weight,
                            people=people_of(item.get("people") or []), hour=scope,
                            sensitivity="private" if item.get("sensitivity") == "private" or any(src.get("sensitivity") == "private" for src in evidence) else "public",
                            observed_at=max(stamp(src["observed_at"]) for src in evidence), recorded_at=stamp(),
                            sources=[src["ref"] for src in evidence]))
        return out

    async def run(self, sources, *, stage, scope, maintenance=None, dry=False):
        reviewing = maintenance is not None
        template = "memory/review.md" if reviewing else "memory/hourly.md" if stage == "hourly" else "memory/nightly.md"
        if reviewing:
            stage = "review"
        hourly = stage == "hourly"
        unit_limit = self.settings["hourly_source_unit_limit"] if hourly else self.settings["source_unit_limit"]
        generation_limit = self.settings["hourly_generation_max_tokens"] if hourly else self.settings["generation_max_tokens"]
        selected = list(sources[:min(self.settings["source_batch_limit"], unit_limit)])
        # 旧档案每次只判断一条目标，参考仍可参与显式合并，合并整体原子提交。
        targets = list(maintenance or [])[:1]
        target_ids = {row["id"] for row in targets} if reviewing else None
        if reviewing:
            candidates = targets + await self.memory.review_references_async(targets, self.settings["maintenance_reference_limit"])
        else:
            candidates = await self.memory.long_candidates_async(selected)
        selected, candidates, refs, messages = self.fit(template, selected, candidates, scope, review_targets=target_ids)
        if not selected and not candidates:
            return None, 0
        identity = [row["ref"] for row in selected] if selected else [[row["id"], row["version"]] for row in candidates if target_ids is None or row["id"] in target_ids]
        batch_id = "unit:%s:%s:%s" % (stage, scope, digest(identity))
        previous = self.memory.long_store.batch(batch_id)
        if previous is not None and not dry:
            return dict(previous, batch_id=batch_id), len(selected)
        error = ""
        for attempt in (1, 2):
            if attempt > 1:
                # 写入冲突时重读实际候选，不对过期版本反复提交同一份计划。
                if reviewing:
                    targets = [row for row in (self.memory.long_store.get(item["id"]) for item in candidates if item["id"] in target_ids)
                               if row is not None and row["status"] == "active"]
                    target_ids = {row["id"] for row in targets}
                    if not targets:
                        return None, 0
                    candidates = targets + await self.memory.review_references_async(targets, self.settings["maintenance_reference_limit"])
                else:
                    candidates = await self.memory.long_candidates_async(selected)
                selected, candidates, refs, messages = self.fit(template, selected, candidates, scope, error, fixed_sources=True, review_targets=target_ids)
            payload = json.loads(messages[-1]["content"])
            if reviewing and not dry:
                self.memory.long_store.reserve_review_call(scope)
            log.info("记忆整理单元开始 stage=%s scope=%s sources=%s targets=%s references=%s", stage, scope, len(selected),
                     len(payload.get("review_targets", [])), sum(row.get("role") == "reference" for row in payload.get("candidates", [])))
            callbacks = {}
            if isinstance(self.llm, LLM):
                callbacks = dict(on_content=getattr(self.trace, "content", None),
                                 on_output_end=getattr(self.trace, "end_output", None))
            result = await self.llm.turn(messages, max_tokens=generation_limit,
                                         on_reasoning=getattr(self.trace, "reasoning", None), **callbacks)
            if self.trace is not None:
                self.trace.end_reasoning()
            log.info("记忆整理 stage=%s scope=%s batch=%s attempt=%s finish=%s usage=%s", stage, scope, batch_id, attempt, result.get("finish"), result.get("usage"))
            try:
                if result.get("finish") == "length":
                    raise MemoryChangeError("生成额度耗尽，输出被截断；请精简操作并输出完整 JSON")
                plan = parse_plan(result.get("content"))
                if reviewing and any(op.get("op") == "create" for op in plan["operations"] if isinstance(op, dict)):
                    raise MemoryChangeError("旧档案复核禁止 create 新增，只能修改已有档案或保持不变")
                mid = self._mid(plan.get("mid", []), refs, batch_id, scope) if stage == "hourly" else []
                if dry:
                    return dict(preview=plan, batch_id=batch_id, mid=[]), len(selected)
                result = self.memory.apply_long_changes(
                    plan["operations"], batch_id, refs, candidates,
                    # 与来源账本同一事务写入；旧轻量回执没有此标记，夜间不能误跳过它们。
                    extras={"mid": mid, "long_term_processed": True, "source_count": len(selected),
                            "review_target_count": len(payload.get("review_targets", []))},
                    review_day=scope if reviewing else None, review_targets=payload.get("review_targets") if reviewing else None,
                    context_limited=payload.get("context_limited", False),
                    stage=stage, scope=scope, source_refs=[row["ref"] for row in selected])
                if stage == "hourly":
                    materialize_mid(self.memory, result)
                log.info("记忆整理单元已提交 stage=%s scope=%s unit=%s sources=%s created=%s updated=%s archived=%s",
                         stage, scope, batch_id, len(selected), result["created"], result["updated"], result["merged"] + result["archived"])
                return dict(result, batch_id=batch_id), len(selected)
            except MemoryChangeError as exc:
                error = str(exc)
                log.warning("记忆整理未提交 stage=%s scope=%s attempt=%s reason=%s", stage, scope, attempt, error)
        raise MemoryChangeError(error)
