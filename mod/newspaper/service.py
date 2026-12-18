# -*- coding: utf-8 -*-
"""抓取、审核并投递报纸。投递位置、报头和来源由模组配置指定。

    python -m mod.newspaper.service           # 投递上一日的报纸
    python -m mod.newspaper.service --dry     # 只打印不落盘
"""
from __future__ import annotations

import argparse
import asyncio
import html
import json
import logging
import re
import socket
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List
from xml.etree import ElementTree

import httpx

from config import ConfigError, ROOT
from world.config import WorldConfig, load_config
from world.llm import LLM
from world.prompt_store import PromptStore, get_store
from .config import load_config as load_newspaper_config

log = logging.getLogger("world.mod.newspaper")

# 硬过滤：出现这些词直接不进候选
BLOCK_WORDS = [
    "习近平", "政治局", "国务院", "人大", "政协", "选举", "外交", "军事", "战争", "俄乌",
    "巴以", "台独", "台湾", "香港", "新疆", "西藏", "抗议", "示威", "政变", "制裁",
    "死亡", "遇难", "身亡", "事故", "车祸", "坠", "凶杀", "犯罪", "诈骗", "逮捕", "判刑",
    "自杀", "跳楼", "抑郁", "癌", "疫情", "病毒", "失业", "裁员", "破产", "房价", "股灾",
    "明星", "出轨", "离婚", "塌房", "爆料", "争议",
]

TAG_RE = re.compile(r"<[^>]+>")
WS_RE = re.compile(r"\s+")


def _clean(text: str) -> str:
    text = html.unescape(TAG_RE.sub(" ", text or ""))
    return WS_RE.sub(" ", text).strip()


def _strip_ns(tag: str) -> str:
    return tag.split("}")[-1].lower()


def fetch_feed(name: str, url: str, timeout: float = 15.0) -> List[Dict[str, str]]:
    try:
        resp = httpx.get(url, timeout=timeout, follow_redirects=True,
                         headers={"User-Agent": "Mozilla/5.0 (WhalePaper)"})
        resp.raise_for_status()
    except Exception as exc:
        log.warning("抓取失败 %s：%s", name, type(exc).__name__)
        return []

    try:
        root = ElementTree.fromstring(resp.content)
    except ElementTree.ParseError:
        log.warning("解析失败 %s", name)
        return []

    items: List[Dict[str, str]] = []
    for node in root.iter():
        if _strip_ns(node.tag) != "item":
            continue
        title = summary = link = ""
        for child in node:
            tag = _strip_ns(child.tag)
            if tag == "title":
                title = _clean(child.text or "")
            elif tag in ("description", "summary"):
                summary = _clean(child.text or "")
            elif tag == "link":
                link = (child.text or "").strip()
        if title and len(title) >= 6:
            items.append({"title": title, "summary": summary, "link": link, "source": name})
    return items


def _allowed(item: Dict[str, str]) -> bool:
    blob = item["title"] + item["summary"]
    return not any(word in blob for word in BLOCK_WORDS)


def candidates(feeds, limit: int = 80) -> List[Dict[str, str]]:
    pool: List[Dict[str, str]] = []
    seen = set()
    for name, url in feeds:
        for item in fetch_feed(name, url):
            if not _allowed(item):
                continue
            key = item["title"][:20]
            if key in seen:
                continue
            seen.add(key)
            pool.append(item)
    return pool[:limit]




async def _review(cfg: WorldConfig, model: LLM, pool: List[Dict[str, str]]) -> List[Dict[str, str]]:
    prompts = get_store(cfg)
    if "mods/newspaper/review.md" not in prompts.texts:
        # 独立命令行运行时只注册本模组自己的提示词。
        prompts = PromptStore(cfg.prompts_dir, {"newspaper": Path(__file__).parent / "prompts"})
    payload_items = [
        {"title": i["title"], "summary": i["summary"][:200], "source": i["source"]}
        for i in pool
    ]
    messages = [
        {"role": "system", "content": prompts.render("mods/newspaper/review.md")},
        {"role": "user", "content": json.dumps(payload_items, ensure_ascii=False)},
    ]
    # 传输重试归统一模型客户端。审核没有可用条目时，仅再尝试生成一次。
    for attempt in range(2):
        result = await model.turn(messages, max_tokens=12000, stream=False)
        items = _parse_review(result.get("content") or "[]", result.get("finish"))
        if items:
            return items
        log.warning("审核第 %d 次没有拿到条目", attempt + 1)
    return []


def _parse_review(raw: str, finish: str | None) -> List[Dict[str, str]]:
    raw = re.sub(r"^```[a-zA-Z]*\n?", "", raw.strip())
    raw = re.sub(r"\n?```$", "", raw).strip()

    parsed = None
    try:
        parsed = json.loads(raw)
    except ValueError:
        # 常见情况：外面包了一层对象，或者末尾被截断
        start, end = raw.find("{"), raw.rfind("}")
        if start >= 0 and end > start:
            try:
                parsed = json.loads(raw[start:end + 1])
            except ValueError:
                parsed = None
        if parsed is None:
            salvaged = []
            for match in re.finditer(r"\{[^{}]*\}", raw, re.S):
                block = match.group(0)
                if '"title"' not in block or '"summary"' not in block:
                    continue
                try:
                    obj = json.loads(block)
                except ValueError:
                    continue
                if isinstance(obj, dict) and obj.get("title"):
                    salvaged.append({"title": str(obj["title"]), "summary": str(obj.get("summary") or "")})
            if salvaged:
                log.warning("JSON 截断，抢救回 %d 条", len(salvaged))
                parsed = salvaged
            else:
                log.warning("审核结果不是 JSON：%s", raw[:160])
                return []

    if isinstance(parsed, dict):
        for key in ("items", "news", "list", "data"):
            if isinstance(parsed.get(key), list):
                parsed = parsed[key]
                break
    out = []
    for item in parsed if isinstance(parsed, list) else []:
        if isinstance(item, dict) and item.get("title"):
            out.append({"title": str(item["title"])[:80],
                        "summary": str(item.get("summary") or "")[:400]})
    if not out:
        log.warning("审核空：finish=%s 长度=%d", finish, len(raw))
    return out[:16]


def render(day: str, items: List[Dict[str, str]], title: str) -> str:
    if not items:
        return f"《{title}》  {day}\n\n今天的报纸没送来。\n"
    lines = [f"《{title}》  {day}（共 {len(items)} 条）", ""]
    for index, item in enumerate(items, 1):
        lines.append("%d. %s" % (index, item["title"]))
        if item.get("summary"):
            lines.append("   " + item["summary"])
        if item.get("source"):
            lines.append("   —— %s" % item["source"])
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


async def _prepare(cfg, settings, model, when=None):
    when = when or datetime.now().astimezone()
    day = (when - timedelta(days=1)).strftime("%Y-%m-%d")
    room = cfg.room_dir.resolve()
    path = (room / settings.output_path).resolve()
    # 实际落盘路径也要检查，已有链接不能把报纸写到房间外。
    if room not in path.parents:
        raise ConfigError("newspaper.json 的投递位置超出了角色房间")

    pool = await asyncio.to_thread(candidates, settings.feeds)
    log.info("候选新闻 %d 条", len(pool))

    items: List[Dict[str, str]] = []
    if pool:
        try:
            items = await _review(cfg, model, pool)
        except Exception as exc:
            log.warning("AI 审核失败：%s", type(exc).__name__)

    return {"day": day, "count": len(items), "path": str(path), "text": render(day, items, settings.title)}


async def refresh(world, *, when=None, settings=None):
    """投递成功后通过 World 保存覆盖日期，定时任务和手动投递共用。"""
    settings = settings if settings is not None else load_newspaper_config()
    if not settings.enabled:
        return None
    result = await _prepare(world.cfg, settings, world.model_client(), when)
    path = Path(result["path"])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(result["text"], encoding="utf-8")

    state = world.state
    clock = state.data["clock"]
    state.data["clock"] = dict(clock, last_paper=result["day"])
    try:
        state.save()
    except Exception:
        # 保存失败时保留原标记，后续仍可重试投递。
        state.data["clock"] = clock
        raise
    return result


async def _run_cli(cfg, dry):
    settings = load_newspaper_config()
    if not settings.enabled:
        return None
    if dry:
        # 预览只需要模型客户端，避免创建 World 时初始化角色数据。
        model = LLM(cfg)
        try:
            return await _prepare(cfg, settings, model)
        finally:
            await model.close()

    from world.engine import World

    # 手动投递同样使用角色的运行锁，避免另一个 World 覆盖正在运行的状态。
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as lock:
        try:
            lock.bind(("127.0.0.1", cfg.lock_port))
            lock.listen(1)
        except OSError as exc:
            raise ConfigError(f"无法取得 World 运行锁（端口 {cfg.lock_port}），请停止内核或使用 --dry。") from exc
        world = World(cfg, mod_root=ROOT / "mod")
        try:
            return await refresh(world, settings=settings)
        finally:
            await world.close()


def main() -> int:
    parser = argparse.ArgumentParser(prog="mod.newspaper.service")
    parser.add_argument("--dry", action="store_true", help="只打印，不写文件")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    try:
        result = asyncio.run(_run_cli(load_config(), args.dry))
    except ConfigError as exc:
        print(exc)
        return 2
    if result is None:
        print("报纸未启用。请在 config/mods/newspaper.json 中填写来源并设置 enabled=true。")
        return 0
    print(result["text"])
    print("→", result["path"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
