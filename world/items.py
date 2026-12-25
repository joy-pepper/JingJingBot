# -*- coding: utf-8 -*-
""".item 物品：模型只能 check / use / combine / split，不能读写原文。

字段（都可省）：
  name         名字
  description  描述（模型可见）
  use_effect   效果（模型不可见）
  uses         每个物品能用几次：1=用一次消耗一件；-1=无限；0=不可使用
               可堆叠物品只能是 1 / 0 / -1
  stackable    能否堆叠（默认 true）
  amount       堆叠数量（不可堆叠固定 1）
  max_stack    堆叠上限（默认 99）
  from         谁寄的（可选）
"""
from __future__ import annotations

import json
import logging
import re
import secrets
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional
from .buffs import BuffError, receipt_text

log = logging.getLogger("world.items")

SUFFIX = ".item"
MAX_STACK = 99

DEFAULTS: Dict[str, Any] = {
    "name": "",
    "image": "",
    "position": [],
    "size": [],
    "description": "",
    "use_effect": {},
    "uses": 1,
    "stackable": True,
    "amount": 1,
    "max_stack": MAX_STACK,
    "from": "",
    "id": "",
    "created_at": "",
    "seen": False,
    "extraData": {},
}


class ItemError(Exception):
    pass


def _as_int(value, fallback: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return fallback


def normalize(data: Any, fallback_name: str = "") -> Dict[str, Any]:
    raw = data if isinstance(data, dict) else {}
    item = dict(DEFAULTS)
    for key in DEFAULTS:
        if key in raw and raw[key] is not None:
            item[key] = raw[key]

    item["name"] = str(item["name"] or fallback_name or "未命名物品")[:40]
    item["description"] = str(item["description"] or "")[:300]
    item["from"] = str(item["from"] or "")[:40]
    item["image"] = str(item.get("image") or "")[:200]
    pos = item.get("position")
    item["position"] = [float(pos[0]), float(pos[1])] if isinstance(pos, list) and len(pos) == 2 else []
    size = item.get("size")
    item["size"] = [float(size[0]), float(size[1])] if isinstance(size, list) and len(size) == 2 else []
    ident = str(item["id"] or "").strip().lower()
    item["id"] = ident if re.fullmatch(r"[a-z0-9_-]{1,8}", ident) else secrets.token_hex(4)
    item["created_at"] = str(item["created_at"] or "")
    item["seen"] = bool(item["seen"])
    _extra = item.get("extraData")
    item["extraData"] = _extra if isinstance(_extra, dict) else {}

    effect = item["use_effect"]
    if isinstance(effect, str):
        effect = {"freeform": effect}
    item["use_effect"] = effect if isinstance(effect, dict) else {}

    item["stackable"] = bool(item["stackable"])
    item["uses"] = _as_int(item["uses"], 1)
    item["amount"] = max(1, _as_int(item["amount"], 1))
    item["max_stack"] = max(1, _as_int(item["max_stack"], MAX_STACK))

    if not item["stackable"]:
        item["amount"] = 1
    elif item["uses"] > 1:
        item["uses"] = 1          # 可堆叠物品只能是 1 / 0 / -1
    return item


def load(path: Path) -> Optional[Dict[str, Any]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    item = normalize(data, fallback_name=path.stem)
    if data.get("id") != item["id"]:
        # 旧物品缺少 ID 时必须落盘，不能每次查看都临时生成不同身份。
        data["id"] = item["id"]
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return item


def save(path: Path, data: Dict[str, Any]) -> Dict[str, Any]:
    item = normalize(data, fallback_name=path.stem)
    path.parent.mkdir(parents=True, exist_ok=True)
    # 保存失败时保留原物品文件，避免扣次数失败后只剩空文件。
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, encoding="utf-8", mode="w",
                                         suffix=".tmp", delete=False) as output:
            temporary = Path(output.name)
            json.dump(item, output, ensure_ascii=False, indent=2)
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return item


def short_id(item):
    return "#i" + item["id"]


def label(item):
    return "%s %s" % (item["name"], short_id(item))


def title(item):
    return "「%s」%s" % (item["name"], short_id(item))


def _paths(root):
    root = Path(root).resolve()
    seen = set()
    for candidate in sorted(root.rglob("*" + SUFFIX)):
        try:
            path = candidate.resolve()
            relative = path.relative_to(root)
        except (ValueError, OSError):
            continue
        if path in seen or any(part.startswith(".") for part in relative.parts) or not path.is_file():
            continue
        seen.add(path)
        yield path


def _issued(root):
    path = Path(root) / ".item_ids.json"
    if not path.exists():
        return set()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, list) or any(not isinstance(v, str) for v in data):
            raise ValueError()
        return set(data)
    except (OSError, ValueError):
        raise ItemError("物品 ID 登记文件无法读取，未重新分配历史 ID") from None


def _save_issued(root, issued):
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    target = root / ".item_ids.json"
    temporary = target.with_suffix(".tmp")
    temporary.write_text(json.dumps(sorted(issued)), encoding="utf-8")
    temporary.replace(target)


def _fresh_id(issued):
    for _ in range(128):
        ident = secrets.token_hex(4)
        if ident not in issued:
            issued.add(ident)
            return ident
    raise ItemError("无法分配新的物品短 ID，请重试")


def ensure_ids(root):
    """房间内 ID 唯一且稳定；登记已签发 ID，消耗后也不复用给新物品。"""
    issued = _issued(root)
    previous = set(issued)
    rows = [(p, load(p)) for p in _paths(root)]
    rows = [(p, d) for p, d in rows if d is not None]
    issued.update(d["id"] for _, d in rows)
    seen = set()
    for path, item in rows:
        if item["id"] in seen:
            item["id"] = _fresh_id(issued)
            raw = json.loads(path.read_text(encoding="utf-8-sig"))
            raw["id"] = item["id"]
            path.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")
            log.info("已修复重复物品短 ID：%s %s", path.name, short_id(item))
        seen.add(item["id"])
    if issued != previous:
        _save_issued(root, issued)
    return rows


def new_id(root):
    ensure_ids(root)
    issued = _issued(root)
    ident = _fresh_id(issued)
    _save_issued(root, issued)
    return ident


def find(root: Path, key: str) -> Optional[Path]:
    key = (key or "").strip()
    if not key:
        return None
    root = Path(root).resolve()
    rows = ensure_ids(root)
    match = re.search(r"(?:^|\s)#i([a-zA-Z0-9_-]{1,8})$", key)
    if match or re.fullmatch(r"#[a-fA-F0-9]{1,8}", key):
        ident = (match[1] if match else key[1:]).lower()
        return next((p for p,d in rows if d["id"] == ident), None)
    # 完整路径/文件名是显式定位；裸名称匹配多个实例时不擅自取第一个。
    if "/" in key or "\\" in key or key.endswith(SUFFIX):
        relative = key.replace("\\", "/")
        direct = (root / (relative if relative.endswith(SUFFIX) else relative + SUFFIX)).resolve()
        try:
            inside = direct.relative_to(root)
        except ValueError:
            return None
        if any(part.startswith(".") for part in inside.parts):
            return None
        if direct.is_file() and direct.suffix == SUFFIX:
            return direct
    target = key[:-len(SUFFIX)] if key.endswith(SUFFIX) else key
    matches = [(p,d) for p,d in rows if p.stem == target or d["name"] == target]
    if len(matches) > 1:
        raise ItemError("有多个同名物品，请用短 ID 或完整路径选择：" + "；".join(
            "%s（%s）" % (label(d), p.relative_to(root).as_posix()) for p,d in matches))
    return matches[0][0] if matches else None


def list_items(root: Path) -> List[Dict[str, Any]]:
    root = Path(root).resolve()
    out = []
    for path, item in ensure_ids(root):
        out.append({"path": path.relative_to(root).as_posix(),
                    "name": item["name"], "id": item["id"], "label": label(item), "summary": describe(item)})
    return out


def describe(item: Dict[str, Any]) -> str:
    """索引和 check 用的一句话状态。"""
    uses = item["uses"]
    if uses == 0:
        state = "不可使用"
    elif uses < 0:
        state = "无限使用"
    elif uses > 1:
        state = "%d 次" % uses
    else:
        state = "每个 1 次" if (item["stackable"] and item["amount"] > 1) else "1 次"
    if item["stackable"] and item["amount"] > 1:
        return "×%d，%s" % (item["amount"], state)
    return state


def stamps(item: Dict[str, Any]) -> str:
    """给我看的时间标签。"""
    raw = item.get("created_at") or ""
    when = ""
    if raw:
        try:
            when = datetime.fromisoformat(raw).strftime("%m-%d %H:%M")
        except ValueError:
            when = raw[:16]
    parts = []
    if when:
        parts.append(("新到 " if not item.get("seen") else "到于 ") + when)
    if item.get("id"):
        parts.append(short_id(item))
    return "，".join(parts)


def check_text(path: Path, images=None) -> str:
    item = load(path)
    if item is None:
        return "这个物品坏掉了，读不出来"
    lines = [title(item),
             item["description"] or "（没有描述）", describe(item)]
    lines.append("可堆叠（上限 %d）" % item["max_stack"] if item["stackable"] else "不可堆叠")
    if item.get("from"):
        lines.append("寄件人：%s" % item["from"])
    if item.get("image") and images is not None:
        try:
            img_path = images.resolve(item["image"], must_exist=True)
            meta = images.meta_of(img_path)
            desc = ((meta.get("vlm") or {}).get("desc") or "还没看过")
            lines.append("图片：%s\n      %s" % (images.rel(img_path), desc))
        except Exception:
            lines.append("图片：%s（找不到）" % item["image"])
    if stamps(item):
        lines.append(stamps(item))
    if not item.get("seen"):
        item["seen"] = True
        save(path, item)
    return "\n".join(lines)


async def use(path: Path, toolbox, params: Optional[Dict[str, Any]] = None) -> str:
    ensure_ids(toolbox.room.root)
    item = load(path)
    if item is None:
        return "这个物品坏掉了，用不了"
    if item["uses"] == 0:
        return "%s用不了" % title(item)
    effect = item.get("use_effect") or {}
    spawn_plan = None
    if "spawn" in effect:
        from .item_templates import (instance_payloads, load_catalog, resolve_template,
                                     spawn_spec, validate_item)
        world = getattr(toolbox, "world", None) or getattr(getattr(toolbox, "mods", None), "world", None)
        mods = getattr(toolbox, "mods", None)
        images = getattr(toolbox, "images", None)
        try:
            destination, count, key, data = spawn_spec(effect["spawn"])
            if key:
                cfg = getattr(world, "cfg", None)
                if cfg is None or mods is None:
                    raise ItemError("当前无法读取物品模板")
                data = resolve_template(load_catalog(cfg, mods, images), mods, key)
            else:
                validate_item(data, mods, images)
            payloads, actual = instance_payloads(data, count)
            spawn_plan = destination, key, payloads, actual < count
        except (ItemError, ValueError, TypeError, OverflowError, OSError) as exc:
            return "%s用不了：%s；物品未消耗，效果未执行。" % (title(item), exc)
    if "buff" in effect:
        try:
            # 在调用模组或执行任何效果前检查，参数/容量失败不扣次数，也不先发生其他效果。
            toolbox.state.buffs.prepare(effect["buff"])
        except BuffError as exc:
            return "%s用不了：%s；物品未消耗，效果未执行。" % (title(item), exc)
    if not item.get("seen"):
        item["seen"] = True
        save(path, item)

    mod_text = ""
    consume = True
    if effect.get("mod"):
        registry = getattr(toolbox, "mods", None)
        fn = registry.action(effect["mod"], effect.get("action") or "") if registry else None
        if fn is None:
            return "%s的机制坏了（找不到 mod）" % title(item)
        rel = path.relative_to(toolbox.room.root).as_posix()
        ctx = registry.context(toolbox, rel, effect["mod"])
        merged = dict(effect.get("params") or {})
        if isinstance(params, dict):
            merged.update(params)
        try:
            outcome = fn(ctx, item, merged) or {}
            if hasattr(outcome, "__await__"):
                before_use = (item["id"], item["uses"], item["amount"])
                outcome = await outcome
                if spawn_plan is not None:
                    current = load(path)
                    if current is None or (current["id"], current["uses"], current["amount"]) != before_use:
                        return "%s在模组执行期间已改变；本次未生成产物、未扣次数。" % title(item)
        except Exception:
            log.exception("mod 执行失败")
            return "%s使用失败：%s 执行出错，无法确认是否产生部分效果；物品次数未扣除。" % (title(item), effect["mod"])
        if outcome.get("error"):
            return "%s用不了：%s" % (title(item), outcome["error"])
        if outcome.get("extraData"):
            data = dict(item.get("extraData") or {})
            data.update(outcome["extraData"])
            item["extraData"] = data
        if outcome.get("description"):
            item["description"] = str(outcome["description"])[:300]
        if outcome.get("name") and outcome["name"] != item["name"]:
            item["name"] = str(outcome["name"])[:40]
            path = _rename(path, item["name"])
        if outcome.get("image"):
            try:
                images = getattr(toolbox, "images", None)
                path_img = images.resolve(str(outcome["image"]), must_exist=True) if images else None
                item["image"] = images.rel(path_img) if images else str(outcome["image"])
            except Exception:
                pass
        if outcome.get("uses") is not None:
            item["uses"] = int(outcome["uses"])
        if outcome.get("say"):
            toolbox.outbox.append((toolbox.reply_to, str(outcome["say"])[:300]))
        mod_text = str(outcome.get("result") or "")
        consume = outcome.get("consume") is not False

    buff_notes = []
    if "buff" in effect:
        try:
            source = "物品%s：%s" % (title(item), path.relative_to(toolbox.room.root).as_posix())
            receipts = toolbox.state.buffs.add_many(effect["buff"], source=source)
            cfg = getattr(getattr(getattr(toolbox, "mods", None), "world", None), "cfg", None)
            buff_notes = [receipt_text(row, cfg) for row in receipts]
        except BuffError as exc:
            # 模组调用期间可能有别的操作占满容量，不能把检查时可用当成最终成功。
            return "\n".join(filter(None, ["物品：%s" % title(item), mod_text, "buff 未施加：%s；物品次数未扣除。" % exc]))
    spawn_notes = []
    consumed_note = ""
    if spawn_plan is not None:
        destination, key, payloads, limited = spawn_plan
        mailbox = destination == "mailbox"
        sender = label(item)
        root = toolbox.room.root
        target = root / "邮箱" if mailbox else path.parent
        placed = []
        try:
            placed = create_instances(root, target, payloads, sender=sender if mailbox else "",
                                      mailbox=mailbox)
            # 固定产物写入后立即结算来源，之后的自由效果可能挂起或被打断。
            if consume:
                consumed_note = _consume(path, item)
            else:
                save(path, item)
        except (ItemError, OSError, ValueError) as exc:
            discard_instances(placed)
            return "\n".join(filter(None, ["物品：%s" % title(item), mod_text, *buff_notes,
                                          "产物生成失败：%s；物品次数未扣除。" % exc]))
        if mailbox:
            record_mail(placed, sender, key, getattr(world, "trace", None))
        spawn_notes = ["%s「%s」（%s）→ %s" % (
            "寄送了" if mailbox else "生成了", label(data), describe(data),
            placed_path.relative_to(root).as_posix()) for placed_path, data in placed]
        if limited:
            spawn_notes.append("不可堆叠，最多生成 3 个。")
    if not consume:
        if spawn_plan is None:
            save(path, item)
        details = "\n".join(filter(None, [mod_text, *buff_notes, *spawn_notes])) or "使用完成，未消耗物品。"
        return "物品：%s\n%s" % (title(item), details)

    if isinstance(params, dict) and params and not effect.get("mod"):
        import json as _json
        mod_text = (mod_text + "\n操作参数：" + _json.dumps(params, ensure_ascii=False)).strip()
    notes = buff_notes + spawn_notes + await _apply(item, toolbox, path, mod_text)
    if mod_text:
        notes.insert(0, mod_text)
    notes.insert(0, "用掉了 1 个%s" % title(item) if item["stackable"] and item["uses"] > 0
                 else "用了%s" % title(item))

    notes.append(_consume(path, item) if spawn_plan is None else consumed_note)
    return "\n".join(n for n in notes if n) or "%s用掉了，好像没什么反应" % title(item)


def _consume(path, item):
    if item["uses"] < 0:
        save(path, item)
        return ""
    field = "amount" if item["stackable"] else "uses"
    item[field] -= 1
    if item[field] <= 0:
        path.unlink(missing_ok=True)
        return "%s用完了，没了" % title(item)
    save(path, item)
    if item["stackable"]:
        return "%s还剩 ×%d" % (title(item), item["amount"])
    return "%s还能用 %d 次" % (title(item), item["uses"])


def find_by_id(root: Path, item_id: str):
    if not item_id:
        return None
    return next((p for p,d in ensure_ids(root) if d["id"] == str(item_id).lower()), None)


def spawn(root: Path, folder: str, data: Dict[str, Any]) -> str:
    """在指定目录里生成一件新物品（物品效果专用）。"""
    [(path, item)] = create_instances(root, root / (folder or "").strip("/"), [data])
    return "生成了「%s」（%s）→ %s" % (
        label(item), describe(item), path.relative_to(root).as_posix())


def create_instances(root, target_dir, payloads, *, sender="", mailbox=False):
    """批量创建独立实例；中途失败时清理本批已写入的文件。"""
    try:
        target_dir.resolve().relative_to(root.resolve())
    except ValueError:
        raise ItemError("放不到房间外面去")

    batch = []
    for data in payloads:
        payload = dict(data or {})
        if sender and not payload.get("from"):
            payload["from"] = sender
        payload.setdefault("created_at", datetime.now().astimezone().isoformat())
        item = normalize(payload)
        item["id"] = new_id(root)
        batch.append((item, json.dumps(item, ensure_ascii=False, indent=2)))
    if not mailbox:
        paths = list(root.rglob("*"))
        total = sum(p.stat().st_size for p in paths if p.is_file())
        if total + sum(len(text.encode("utf-8")) for _, text in batch) > 5 * 1024 * 1024:
            raise ItemError("房间放不下了")
        if len(paths) + len(batch) > 201:
            raise ItemError("房间里的东西太多了")

    target_dir.mkdir(parents=True, exist_ok=True)
    placed = []
    try:
        for item, text in batch:
            stem = re.sub(r'[\\/:*?"<>|]', "", item["name"]).strip() or "无名物品"
            index = 1
            while True:
                suffix = "" if index == 1 else ("_%d" if mailbox else "(%d)") % index
                path = target_dir / (stem + suffix + SUFFIX)
                try:
                    output = path.open("x", encoding="utf-8")
                except FileExistsError:
                    index += 1
                    continue
                placed.append((path, item))
                with output:
                    output.write(text)
                break
    except OSError:
        discard_instances(placed)
        raise
    return placed


def discard_instances(placed):
    for path, _ in placed:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            log.exception("回滚生成的物品失败：%s", path.name)


def record_mail(placed, sender="", template_id="", trace=None):
    for path, item in placed:
        try:
            ledger = path.parent / "物品记录（自动）.md"
            stamp = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M")
            with ledger.open("a", encoding="utf-8") as fh:
                line = "- %s  %s 寄来了「%s」（%s）→ %s" % (
                    stamp, sender or "有人", label(item), describe(item), path.name)
                fh.write(line + ("（预设 %s）" % template_id if template_id else "") + "\n")
        except OSError:
            log.exception("写邮箱台账失败")
        if trace is not None:
            trace.event("（收到物品）%s" % label(item))


def _rename(path: Path, name: str) -> Path:
    target = path.with_name(name + SUFFIX)
    index = 2
    while target.exists() and target != path:
        target = path.with_name("%s(%d)%s" % (name, index, SUFFIX))
        index += 1
    try:
        path.rename(target)
        return target
    except OSError:
        return path


def _drop(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass


def combine(root: Path, first: str, second: str) -> str:
    a = find(root, first)
    b = find(root, second)
    if a is None or b is None:
        raise ItemError("找不到要合并的物品")
    if a == b:
        raise ItemError("不能和自己合并")
    ia, ib = load(a), load(b)
    if ia is None or ib is None:
        raise ItemError("物品坏了")
    if not (ia["stackable"] and ib["stackable"]):
        raise ItemError("只有可堆叠物品才能合并")
    if ia["name"] != ib["name"]:
        raise ItemError("名字不一样，合不到一起")
    if ia["use_effect"] != ib["use_effect"]:
        raise ItemError("效果不一样，合不到一起")
    if ia["uses"] != ib["uses"]:
        raise ItemError("剩余次数不一样，合不到一起")
    total = ia["amount"] + ib["amount"]
    if total > ia["max_stack"]:
        raise ItemError("超过堆叠上限 %d 了" % ia["max_stack"])
    ia["amount"] = total
    if (ia.get("from") or "") != (ib.get("from") or ""):
        ia["from"] = ""            # 来自不同人，去掉来源
    save(a, ia)
    _drop(b)
    return "合成了%s %s（已并入并消耗 %s）" % (title(ia), describe(ia), title(ib))


def split(root: Path, where: str, count: int) -> str:
    path = find(root, where)
    if path is None:
        raise ItemError("找不到这个物品")
    item = load(path)
    if item is None:
        raise ItemError("物品坏了")
    if not item["stackable"]:
        raise ItemError("%s不可堆叠，分不开" % title(item))
    try:
        count = int(count)
    except (TypeError, ValueError):
        raise ItemError("要分多少个？")
    if count < 1 or count >= item["amount"]:
        raise ItemError("分不了这么多（现在有 %d 个）" % item["amount"])

    new_item = dict(item)
    new_item["id"] = new_id(root)
    new_item["created_at"] = datetime.now().astimezone().isoformat()
    new_item["seen"] = False
    new_item["amount"] = count
    item["amount"] -= count
    save(path, item)

    index = 2
    while True:
        target = path.with_name("%s(%d)%s" % (path.stem, index, SUFFIX))
        if not target.exists():
            break
        index += 1
    save(target, new_item)
    return "分出%s %s → %s（原物品 %s 剩下 %s）" % (
        title(new_item), describe(new_item), target.name, title(item), describe(item))


async def _apply(item: Dict[str, Any], toolbox, path: Path,
                 mod_text: str = "") -> List[str]:
    effect = item["use_effect"] or {}
    notes: List[str] = []

    say = effect.get("say")
    if say and toolbox.reply_to:
        toolbox.outbox.append((toolbox.reply_to, str(say)[:300]))
        notes.append("已排队发送：" + str(say)[:300])
    elif say:
        notes.append("发送未执行：当前没有接收对象。")

    mood = effect.get("mood")
    if isinstance(mood, dict):
        current = toolbox.state.mood
        patch = {}
        for key in ("valence", "energy", "irritation", "curiosity"):
            if key in mood and mood[key] is not None:
                try:
                    delta = int(mood[key])
                except (TypeError, ValueError):
                    continue
                patch[key] = max(0, min(100, int(current.get(key, 0)) + delta))
        if patch:
            before = dict(current)
            toolbox.state.set_mood(**patch)
            changes = ["%s %s → %s" % (key, before.get(key), toolbox.state.mood.get(key))
                       for key in patch if before.get(key) != toolbox.state.mood.get(key)]
            notes.append("心情：%s%s" % (toolbox.state.mood_line(),
                         "（%s）" % "；".join(changes) if changes else "（数值未变化，可能已达边界或被锁定）"))

    think = effect.get("think")
    if isinstance(think, dict) and think.get("text"):
        try:
            toolbox.memory.log("think", str(think["text"])[:300])
            notes.append("使用后的感受：" + _feedback(think["text"]))
            toolbox.memory.remember(str(think["text"]), int(think.get("weight") or 15), kind="thought")
        except Exception as exc:
            notes.append("感受记忆未完整保存：%s" % type(exc).__name__)

    remember = effect.get("remember")
    if isinstance(remember, dict) and remember.get("text"):
        try:
            toolbox.memory.remember(str(remember["text"]), int(remember.get("weight") or 60))
            notes.append("记住了：" + _feedback(remember["text"]))
        except Exception as exc:
            notes.append("记忆未保存：%s" % type(exc).__name__)

    write = effect.get("write")
    if isinstance(write, dict) and write.get("path"):
        try:
            written = toolbox.room.write(str(write["path"]), str(write.get("content") or ""),
                                         str(write.get("mode") or "append"))
            notes.append("已写入「%s」（%s）：%s" % (written, write.get("mode") or "append",
                         _feedback(write.get("content") or "", 200)))
        except Exception as exc:
            notes.append("没写成：%s" % exc)

    freeform = effect.get("freeform")
    if freeform and toolbox.side_runner:
        rel = path.relative_to(toolbox.room.root).as_posix()
        extra = ("（刚才的结果：%s）" % mod_text) if mod_text else ""
        try:
            text = await toolbox.side_runner(str(freeform) + "\n" + extra,
                                             label(item), rel)
            notes.append(text or "自然语言效果未返回可确认的执行结果。")
        except Exception as exc:
            log.exception("物品自然语言效果执行失败")
            notes.append("自然语言效果未完成：%s；之前列出的效果已发生。" % type(exc).__name__)
    elif freeform:
        notes.append("自然语言效果未执行：当前没有效果执行器。")

    return notes


def _feedback(value, limit=600):
    text = str(value)
    return text[:limit] + "…（结果节选）" if len(text) > limit else text


def merge_from(item: Dict[str, Any], sender: str) -> Dict[str, Any]:
    if sender and not item.get("from"):
        item["from"] = sender
    return item
