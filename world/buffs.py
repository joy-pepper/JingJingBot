"""核心持续效果：状态归 World，读取按真实时间过滤，不创建后台任务。"""
from copy import deepcopy
from datetime import datetime, timedelta
import json
import logging
import math
import re

from config import ConfigError

DEFAULT_SETTINGS = {"max_active": 8, "max_description_chars": 200}
log = logging.getLogger("world.buffs")


class BuffError(ValueError):
    pass


def settings_of(raw=None):
    raw = {} if raw is None else raw
    if not isinstance(raw, dict) or set(raw) - set(DEFAULT_SETTINGS):
        raise ConfigError("world.buffs 有未知字段或类型错误")
    settings = dict(DEFAULT_SETTINGS, **raw)
    for key, maximum in (("max_active", 100), ("max_description_chars", 2000)):
        if type(settings[key]) is not int or not 1 <= settings[key] <= maximum:
            raise ConfigError("world.buffs.%s 必须为 1 至 %d 的整数" % (key, maximum))
    return settings


def now_local():
    return datetime.now().astimezone()


def local_time(value):
    return datetime.fromisoformat(value).astimezone().strftime("%Y-%m-%d %H:%M:%S")


def definitions(value, settings=None):
    """物品和调用接口使用同一份校验；不把错误字段静默裁掉后当作成功。"""
    settings = settings_of(settings)
    rows = [value] if isinstance(value, dict) else value
    if not isinstance(rows, list) or not rows:
        raise BuffError("buff 必须是效果对象或非空对象列表")
    result, ids = [], set()
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"id", "name", "description", "duration_seconds"}:
            raise BuffError("buff 必须且只能包含 id、name、description、duration_seconds")
        if not isinstance(row["id"], str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,80}", row["id"]):
            raise BuffError("buff.id 须为 1–80 位字母、数字、下划线、点、冒号或连字符")
        for key, maximum in (("name", 40), ("description", settings["max_description_chars"])):
            if not isinstance(row[key], str) or not row[key].strip() or len(row[key]) > maximum:
                raise BuffError("buff.%s 须为 1–%d 字的非空文本" % (key, maximum))
        duration = row["duration_seconds"]
        if type(duration) is not int or duration <= 0:
            raise BuffError("buff.duration_seconds 必须为正整数秒")
        try:
            now_local() + timedelta(seconds=duration)
        except (OverflowError, ValueError):
            raise BuffError("buff 持续时间超出可表示范围") from None
        if row["id"] in ids:
            raise BuffError("一次操作不能重复填写相同 buff.id")
        ids.add(row["id"])
        result.append(deepcopy(row))
    return result


class Buffs:
    def __init__(self, state, settings=None):
        self.state = state
        self.settings = settings_of(settings)

    def active(self, now=None):
        now = now or now_local()
        result = []
        rows = self.state.data.get("buffs", [])
        for row in rows if isinstance(rows, list) else []:
            try:
                start = datetime.fromisoformat(row["started_at"])
                end = datetime.fromisoformat(row["expires_at"])
                if start.tzinfo is None or end.tzinfo is None or end <= start or end <= now:
                    continue
                spec = {key:row[key] for key in ("id", "name", "description")}
                spec["duration_seconds"] = max(1, math.ceil((end-start).total_seconds()))
                # 配置缩小时不能把仍有效的旧效果悄悄当作不存在，加载阶段另行明确报错。
                definitions(spec, dict(self.settings, max_description_chars=2000))
                if not isinstance(row.get("source"), str):
                    continue
                result.append(deepcopy(row))
            except (KeyError, TypeError, ValueError, OverflowError):
                continue
        # 同一 id 仅保留最新条目；不要因配置降低上限而静默隐藏仍有效的效果。
        return list({row["id"]:row for row in result}.values())

    def prune(self, now=None):
        rows = self.active(now)
        if len(rows) > self.settings["max_active"]:
            raise ConfigError("当前有效 buff 多于 world.buffs.max_active，请提高上限或先移除效果")
        if any(len(row["description"]) > self.settings["max_description_chars"] for row in rows):
            raise ConfigError("当前有效 buff 描述超过 world.buffs.max_description_chars，请提高上限或先移除效果")
        self.state.data["buffs"] = rows

    def prepare(self, value, now=None):
        specs = definitions(value, self.settings)
        current = {row["id"] for row in self.active(now)}
        if len(current | {row["id"] for row in specs}) > self.settings["max_active"]:
            raise BuffError("有效效果已达容量上限 %d；无法添加新效果，已有同名 ID 仍可刷新" % self.settings["max_active"])
        return specs

    def add_many(self, value, source="", now=None):
        now = now or now_local()
        specs = self.prepare(value, now)
        current = {row["id"]:row for row in self.active(now)}
        receipts = []
        # 所有参数和容量先校验，再一次性发布；失败不遗留半组新效果。
        for spec in specs:
            try:
                expires = now + timedelta(seconds=spec["duration_seconds"])
            except (OverflowError, ValueError):
                raise BuffError("buff 持续时间超出可表示范围") from None
            row = {key:spec[key] for key in ("id", "name", "description")}
            row.update(started_at=now.isoformat(), expires_at=expires.isoformat(), source=str(source)[:200])
            receipts.append(dict(row, refreshed=spec["id"] in current,
                                 duration_seconds=spec["duration_seconds"]))
            current[spec["id"]] = row
        old = self.state.data.get("buffs", [])
        self.state.data["buffs"] = list(current.values())
        try:
            self.state.save()
        except Exception:
            self.state.data["buffs"] = old
            raise
        log.info("持续效果已保存：%s", ", ".join("%s:%s" % (r["id"], "刷新" if r["refreshed"] else "获得") for r in receipts))
        return receipts

    def add(self, value, source="", now=None):
        if not isinstance(value, dict):
            raise BuffError("add 只接受单个 buff 对象，批量添加请用 add_many")
        return self.add_many(value, source, now)[0]

    def remove(self, buff_id, now=None):
        current = self.active(now)
        retained = [row for row in current if row["id"] != buff_id]
        if len(retained) == len(current):
            return False
        old = self.state.data.get("buffs", [])
        self.state.data["buffs"] = retained
        try:
            self.state.save()
        except Exception:
            self.state.data["buffs"] = old
            raise
        log.info("持续效果已移除：%s", buff_id)
        return True


def receipt_text(receipt, cfg=None):
    from .prompt_store import get_store
    # 展示列表与工具回执共用人工可调说明，防止只看到工具结果时把效果原文当台词。
    guidance = get_store(cfg).render("buff_behavior.md")
    return "%s效果「%s」：%s\n持续 %d 秒；生效：%s；到期：%s。\n%s" % (
        "刷新" if receipt["refreshed"] else "获得", receipt["name"], receipt["description"],
        receipt["duration_seconds"], local_time(receipt["started_at"]), local_time(receipt["expires_at"]), guidance)


def prompt_messages(cfg, state, now=None):
    """独立的动态 system 分区，Engine 可替换它，不重建其余记忆或复制旧效果快照。"""
    now = now or now_local()
    store = getattr(state, "buffs", None)
    rows = store.active(now) if store is not None else []
    if not rows:
        return []
    from .prompt_store import get_store
    lines = []
    for row in rows:
        remaining = max(1, math.ceil((datetime.fromisoformat(row["expires_at"])-now).total_seconds()))
        lines.append("- %s：%s\n  生效：%s；到期：%s；剩余约 %d 秒。" % (
            json.dumps(row["name"], ensure_ascii=False), json.dumps(row["description"], ensure_ascii=False),
            local_time(row["started_at"]), local_time(row["expires_at"]), remaining))
    prompts = get_store(cfg)
    text = prompts.render("buffs.md", updated_at=now.strftime("%Y-%m-%d %H:%M:%S"),
                          effects="\n".join(lines), behavior_guidance=prompts.render("buff_behavior.md"))
    return [{"role":"system", "content":text, "_prompt_section":"buffs"}]
