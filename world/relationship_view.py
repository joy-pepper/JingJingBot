"""只读的关系资料视图：统一身份、群范围和排版，不创建或改写关系档案。"""
from .clock import local_time
from .prompt_store import get_store


class RelationshipView:
    def __init__(self, relations, ids=None, groups=None, cfg=None, character="当前模拟角色"):
        self.relations, self.ids, self.groups = relations, ids, groups
        self.cfg, self.character = cfg, character

    def records(self, uid, gid=""):
        person = next((r for r in self.relations.items if r.get("user_id") == uid), None)
        # 指定群时只查本群；无群上下文才分别返回各群资料，绝不取首个群冒充全局。
        memberships = ([(gid, self.relations.members.get(gid, {}))] if gid else
                       self.relations.members.items())
        members = [(group_id, rows[uid]) for group_id, rows in memberships if uid in rows]
        if person is not None:
            result = dict(person, _who_global=True)
            if gid and members:
                member = members[0][1]
                result.update(group_id=gid, group_nickname=member.get("nickname") or "",
                              familiarity=member.get("familiarity", 0), msg_count=member.get("msg_count", 0),
                              group_last_seen=member.get("last_seen") or "")
            return [result]
        return [dict(row, is_member=True, group_id=group_id, _who_global=False)
                for group_id, row in members]

    def label(self, rel):
        code = self.ids.person_code(rel["user_id"]) if self.ids else ""
        return "%s%s" % (rel.get("nickname") or "未命名用户", (" " + code) if code else "")

    def group_label(self, gid):
        item = self.groups.get(gid) if self.groups is not None else None
        name = (item or {}).get("name") or "未命名群"
        group_code = getattr(self.ids, "group_code", None)
        code = group_code(gid) if callable(group_code) else gid
        return "%s %s" % (name, code)

    @staticmethod
    def is_global(rel):
        return rel.get("_who_global", not rel.get("is_member"))

    def scope(self, rel):
        if self.is_global(rel):
            return "全局用户资料" + ("；群内统计：" + self.group_label(rel["group_id"]) if rel.get("group_id") else "")
        return "群成员资料；群：" + self.group_label(rel.get("group_id") or "")

    @staticmethod
    def text_list(values, maximum, chars, *, recent=False):
        values = list(values or [])
        shown = (values[-maximum:] if recent else values[:maximum]) if maximum else []
        lines = []
        for value in shown:
            text = str(value).strip()
            if not text:
                continue
            if len(text) > chars:
                text = text[:chars] + "…（已截断，不能据此补全未显示含义）"
            lines.append("- " + text.replace("\n", "\n  "))
        if len(values) > maximum:
            lines.append("- 另有 %d 条未显示。" % (len(values)-maximum))
        return "\n".join(lines) or "无记录。"

    def facts(self, rel, *, detail=False):
        lines = []
        if self.is_global(rel):
            lines += ["- 亲近度：%d" % rel.get("closeness", 0), "- 信任度：%d" % rel.get("trust", 0)]
            if detail:
                lines.append("- 资料隐私：%s" % (rel.get("privacy") or "normal"))
        if rel.get("group_id"):
            lines.append("- 群内熟悉度：%d" % rel.get("familiarity", 0))
            if detail:
                lines.append("- 群内发言数：%d" % rel.get("msg_count", 0))
        if rel.get("group_nickname") and rel["group_nickname"] != rel.get("nickname"):
            lines.append("- 群昵称：%s" % rel["group_nickname"])
        if detail:
            for key, title in (("last_seen", "最近互动"), ("group_last_seen", "最近群内互动")):
                if rel.get(key):
                    lines.append("- %s：%s" % (title, local_time(rel[key])))
        return lines

    def event_text(self, rel, maximum, chars):
        events = rel.get("events") or []
        if not events or not maximum:
            return ""
        shown = ["[%s] %s：%s" % (local_time(e.get("at")), e.get("kind", "事件"), e.get("text") or "")
                 for e in events[-maximum:]]
        text = "\n#### 相关事件\n\n" + self.text_list(shown, maximum, chars)
        if len(events) > maximum:
            text += "\n- 另有 %d 条较早事件未显示。" % (len(events)-maximum)
        return text

    def summary(self, rel, *, tags=4, notes=2, note_chars=60, events=0):
        note_text = ("\n#### 备注（原文）\n\n" + self.text_list(rel["notes"], notes, note_chars, recent=True)
                     if notes and rel.get("notes") else "")
        return get_store(self.cfg).render("relationships/summary.md", subject=self.label(rel),
            scope=self.scope(rel), character=self.character, facts="\n".join(self.facts(rel)),
            tags=self.text_list(rel.get("tags"), tags, 160), notes=note_text,
            events=self.event_text(rel, events, 40))

    def guidance(self):
        return get_store(self.cfg).render("relationships/guidance.md")

    def write_snapshot(self, uid, gid=""):
        """写入目标与 Relationships.note/adjust 一致；不得把其他群的档案当作写入前状态。"""
        from copy import deepcopy
        person = next((r for r in self.relations.items if r.get("user_id") == uid), None)
        return deepcopy(person if person is not None else self.relations.members.get(gid, {}).get(uid, {}))

    def receipt(self, uid, gid, before, args, *, adjustment=False, protected_name=False):
        records = self.records(uid, gid)
        if not records:
            return "关系记录未保留：目标档案在保存时被既有成员清理规则移除；本次修改不能视为已保存。"
        after = records[0]
        lines = ["### 用户关系数值已更新" if adjustment else "### 用户关系记录已更新", "",
                 "- 资料对象：" + self.label(after), "- 作用范围：" + self.scope(after)]
        changes = []
        if adjustment:
            metrics = (("closeness", "亲近度", "closeness_delta", 0, 100),
                       ("trust", "信任度", "trust_delta", -100, 100)) if self.is_global(after) else (
                       ("familiarity", "群内熟悉度", "closeness_delta", 0, 100),)
            for key, name, delta_key, lower, upper in metrics:
                old, new = before.get(key, 30 if key == "closeness" else 0), after.get(key, 0)
                requested = int(args.get(delta_key) or 0)
                note = "（已达上限）" if requested > 0 and new == upper and old + requested > upper else (
                       "（已达下限）" if requested < 0 and new == lower and old + requested < lower else
                       "（未变化）" if old == new else "")
                changes.append("- %s：%s → %s%s" % (name, old if before else "无记录", new, note))
            if not self.is_global(after) and args.get("trust_delta"):
                changes.append("- 群成员资料没有信任度字段，本次 trust_delta 未应用。")
            if not before:
                changes.append("- 此前无全局资料，本次按现有规则建立了初始资料；初始数值包含首次接触默认值。")
        else:
            if before.get("nickname") != after.get("nickname"):
                changes.append("- 称呼：%s → %s" % (before.get("nickname") or "未命名用户", after.get("nickname") or "未命名用户"))
            if protected_name:
                changes.append("- 管理员称呼受保护，本次未按请求改名。")
            elif args.get("nickname") and len(args["nickname"]) > 24:
                changes.append("- 称呼按 24 字上限保存。")
            old_tags, new_tags = before.get("tags") or [], after.get("tags") or []
            added = [tag for tag in new_tags if tag not in old_tags]
            if added:
                changes += ["\n#### 实际新增的标签（原文）\n", self.text_list(added, 8, 160)]
            requested = list(dict.fromkeys(args.get("tags") or []))
            duplicate = sum(tag in old_tags for tag in requested)
            dropped = sum(tag not in new_tags for tag in requested)
            if duplicate:
                changes.append("- %d 个请求标签已存在，无重复新增。" % duplicate)
            if dropped:
                changes.append("- %d 个新标签因 8 条上限未保存。" % dropped)
        # 备注允许重复追加；即使达到 12 条后淘汰旧项，也应返回这次真正保存的尾项。
        note = args.get("note") or ""
        if note and after.get("notes") and after["notes"][-1] == note[:120]:
            changes += ["\n#### 实际新增的备注（原文）\n", self.text_list([after["notes"][-1]], 1, 120)]
            if len(note) > 120:
                changes.append("- 备注按 120 字上限保存，超出部分未保存。")
            if len(before.get("notes") or []) >= 12:
                changes.append("- 备注只保留最近 12 条，较早记录已移出。")
        lines += changes or ["- 本次没有新增或修改记录。"]
        return "\n".join(lines) + "\n\n" + self.guidance()
