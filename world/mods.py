# -*- coding: utf-8 -*-
"""mod：把确定性逻辑从核心解耦出去。

mod/<name>/mod.py 可以导出：
  NAME / DESCRIPTION
  ACTIONS = {"water": fn}      fn(ctx, item, params) -> dict
  COMMANDS = {"name": {"permission": "...", "description": "...", "handler": fn}}
  TOOLS = {"name": {"description": "...", "parameters": {...}, "handler": fn}}
  JOB_SPECS = {"scene": builder}
  SESSION_HANDLERS = {"task_kind": async_handler}
"""
from __future__ import annotations

import importlib.util
import json
import logging
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from .tools import make_tool_registry
from .shutdown import shutdown_step

log = logging.getLogger("world.mod")


class ModContext:
    """mod 能用的受控门面。"""

    def __init__(self, world, toolbox, item_path: str = "", mod_name: str = ""):
        self.world = world
        self.toolbox = toolbox
        self.item_path = item_path
        self.mod_name = mod_name
        self.replaced_tool = ""

    @property
    def prompt_messages(self):
        """返回当前模型请求使用的提示词快照副本，不重组历史或暴露共享可写引用。"""
        return deepcopy(getattr(self.toolbox, "prompt_messages", []))

    @property
    def messages(self):
        return deepcopy(getattr(self.toolbox, "context_messages", []))

    def resolve_message_target(self, who=""):
        return self.toolbox._outbound_target(who) if self.toolbox is not None else None

    async def call_original_tool(self, args):
        if self.toolbox is None or not self.replaced_tool:
            raise RuntimeError("只有显式替换工具的处理函数可以调用该工具的原始实现")
        # 绕过本层替换分派，继续原实现的地址校验、排队和出站钩子，不能递归调用自己。
        return await self.toolbox.execute_original(self.replaced_tool, args)

    # ---- 世界 ----
    @property
    def room(self):
        return self.toolbox.room if self.toolbox is not None else self.world.room

    @property
    def state(self):
        return self.toolbox.state if self.toolbox is not None else self.world.state

    @property
    def memory(self):
        return self.toolbox.memory if self.toolbox is not None else self.world.memory

    @property
    def groups(self):
        return self.world.groups

    @property
    def relations(self):
        return self.toolbox.relations if self.toolbox is not None else self.world.relations

    @property
    def trace(self):
        return self.world.trace

    def now(self) -> datetime:
        return datetime.now().astimezone()

    @property
    def session(self):
        return getattr(getattr(self.toolbox, "control", None), "session", None)

    @property
    def scene(self) -> str:
        return (getattr(self.toolbox, "ctx", None) or {}).get("scene") or ""

    # ---- 动作 ----
    def say(self, text: str) -> None:
        if self.toolbox is None:
            return
        target = getattr(self.toolbox, "reply_to", "") or ""
        if target and text:
            self.toolbox.outbox.append((target, str(text)[:300]))

    def image(self, name: str) -> str:
        """mod 自己的图：返回 mod:<名字>/<文件>，并确认文件存在。"""
        if not self.mod_name:
            raise RuntimeError("没有 mod 名")
        rel = "mod:%s/%s" % (self.mod_name, name)
        self.world.images.resolve(rel, must_exist=True)
        return rel

    def set_mood(self, **kwargs) -> None:
        self.state.set_mood(**kwargs)

    @property
    def buffs(self):
        """通用核心效果服务；模组不必自行维护计时任务或修改提示词。"""
        return self.state.buffs

    def add_buff(self, buff):
        source = "mod:%s%s" % (self.mod_name, (":" + self.item_path) if self.item_path else "")
        return self.buffs.add(buff, source=source)

    def remove_buff(self, buff_id):
        return self.buffs.remove(buff_id)

    def remember(self, text: str, weight: int = 50) -> None:
        if text:
            self.memory.remember(text, weight)

    def write(self, path: str, content: str, mode: str = "append") -> str:
        return self.room.write(path, content, mode)

    async def ask(self, prompt: str, system: str = "") -> str:
        messages = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": prompt})
        result = await self.world.llm.turn(messages, max_tokens=400)
        return (result.get("content") or "").strip()


class ModRegistry:
    def __init__(self, root: Path, world):
        self.root = root
        self.world = world
        self.mods: Dict[str, Any] = {}
        self.images: Dict[str, Path] = {}
        self.item_template_files: Dict[str, Path] = {}
        self.prompt_roots: Dict[str, Path] = {}
        self.disabled: set = set()
        self._started_mods = {}
        self.tools = make_tool_registry()
        self._job_specs = {}
        self._scene_flags = {}
        self._scene_owners = {}

    def validate_prompt_files(self, prompts):
        from config import ConfigError
        for name, module in self.mods.items():
            references = list(getattr(module, "PROMPT_SECTIONS", []) or [])
            references += list(getattr(module, "GLOBAL_SECTIONS", []) or [])
            for section in references:
                if isinstance(section, dict) and section.get("position", "body") not in ("body", "top"):
                    raise ConfigError(f"模组 {name} 的提示词 position 必须为 body 或 top")
            references += list((getattr(module, "TOOL_NOTES", {}) or {}).values())
            for section in references:
                if isinstance(section, dict) and "file" in section:
                    filename = section["file"]
                    if not isinstance(filename, str) or f"mods/{name}/{filename}" not in prompts.texts:
                        raise ConfigError(f"模组 {name} 引用了未注册的提示词 {filename}")
        for tool in self.tools.values():
            if isinstance(tool.description, dict):
                path = "mods/" + tool.owner + "/" + tool.description["file"]
                # 工具说明可使用人物名，其余动态参数必须由工具自己返回。
                prompts.render(path, name=self.world.display_name())

    def _register_extensions(self) -> None:
        """加载完成后统一建立索引：先校验后发布，不按 mod 名称查找场景。"""
        tools = make_tool_registry()
        builders, flags, owners = {}, {}, {}
        for owner, module in self.mods.items():
            for export, target, value_type in (("JOB_SPECS", builders, "builder"),
                                                ("SCENE_FLAGS", flags, "flags"),
                                                ("TOOLS", None, "tool"),
                                                ("TOOL_REPLACEMENTS", None, "replacement")):
                entries = getattr(module, export, {})
                if not isinstance(entries, dict):
                    log.error("mod 扩展表必须为字典：%s.%s", owner, export)
                    continue
                for name, value in entries.items():
                    try:
                        if value_type in ("tool", "replacement"):
                            tools.register(owner, name, value, replace=value_type == "replacement")
                            continue
                        if not isinstance(name, str) or not name.strip():
                            raise ValueError("场景名必须为非空字符串")
                        if value_type == "builder" and not callable(value):
                            raise ValueError("JOB_SPECS 必须提供 builder 函数")
                        if value_type == "flags" and not isinstance(value, dict):
                            raise ValueError("SCENE_FLAGS 必须提供配置对象")
                        if name in owners and owners[name] != owner:
                            raise ValueError(f"场景已由模组 {owners[name]} 注册")
                        owners[name] = owner
                        target[name] = deepcopy(value) if value_type == "flags" else value
                    except (TypeError, ValueError) as exc:
                        # 与命令注册一致：拒绝坏条目及同名覆盖，保留其他有效扩展。
                        log.error("mod 扩展注册失败：%s.%s[%r]（%s）", owner, export, name, exc)
        self.tools, self._job_specs = tools, builders
        self._scene_flags, self._scene_owners = flags, owners

    def job_spec(self, scene: str):
        return self._job_specs.get(scene)

    def job_scenes(self) -> tuple:
        return tuple(self._job_specs)

    def prompt_scenes(self) -> tuple:
        """直接运行 Session 的模组也可以声明提示词场景，无需注册 JOB_SPECS。"""
        scenes = dict.fromkeys((*self.job_scenes(), *self._scene_flags))
        for module in self.mods.values():
            for section in getattr(module, "PROMPT_SECTIONS", []) or []:
                if isinstance(section, dict):
                    scene = section.get("scene")
                    if isinstance(scene, str) and scene.strip():
                        scenes.setdefault(scene, None)
        return tuple(scenes)

    def _tool_active(self, owner: str) -> bool:
        module = self.mods.get(owner)
        if module is None:
            return False
        active = getattr(module, "is_active", None)
        if callable(active):
            try:
                return bool(active())
            except Exception:
                log.exception("mod 工具激活状态读取失败：%s", owner)
                return False
        return True

    def tool_schemas(self, scene: str) -> list:
        def describe(owner, value):
            return self.world._mod_section(owner, value).replace("{name}", self.world.display_name())
        return self.tools.schemas(scene, self._tool_active, describe)

    def merge_tool_schemas(self, base, scene):
        """替换只在原工具本来可见的场景生效；禁用后自然保留原 schema。"""
        extensions = {row["function"]["name"]:row for row in self.tool_schemas(scene)}
        merged = [extensions.pop(row["function"]["name"], row) for row in base]
        merged.extend(row for name, row in extensions.items() if not self.tools.get(name).replacement)
        return merged

    async def execute_tool(self, name: str, args, toolbox) -> str:
        scene = toolbox.ctx.get("scene") or ""
        tool = self.tools.resolve(name, scene, self._tool_active)
        ctx = toolbox
        if tool is not None and tool.owner is not None:
            ctx = self.context(toolbox, mod_name=tool.owner)
            ctx.replaced_tool = name if tool.replacement else ""
        return await self.tools.execute(tool, args, ctx, scene, self._tool_active)

    def session_factory(self, kind: str):
        for module in self.mods.values():
            kinds = getattr(module, "SESSION_KINDS", {}) or {}
            if kind in kinds:
                factory = getattr(module, "create_session", None)
                if callable(factory):
                    return factory
        return None

    def scene_flags(self, scene: str) -> Dict[str, Any]:
        return deepcopy(self._scene_flags.get(scene, {}))

    def scene_for_conversation(self, conv: str) -> str:
        for name, module in self.mods.items():
            mapping = getattr(module, "CONVERSATION_SCENES", {}) or {}
            for prefix, scene in mapping.items():
                if str(conv) == prefix or str(conv).startswith(prefix + ":"):
                    return str(scene)
        return ""

    def notify(self, hook: str, payload: dict) -> None:
        for name, module in self.mods.items():
            fn = getattr(module, hook, None)
            if not callable(fn):
                continue
            try:
                fn(payload)
            except Exception:
                log.exception("mod 钩子失败：%s.%s", name, hook)

    # ---------- 加载 ----------
    def load(self) -> None:
        if not self.root.exists():
            return
        for folder in sorted(self.root.iterdir()):
            if not folder.is_dir():
                continue
            entry = folder / "mod.py"
            if not entry.exists():
                continue
            enabled = True
            meta_file = folder / "mod.json"
            if meta_file.exists():
                try:
                    meta = json.loads(meta_file.read_text(encoding="utf-8"))
                    enabled = bool(meta.get("enabled", True))
                except (OSError, ValueError):
                    enabled = True
            if not enabled:
                self.disabled.add(folder.name)
                log.info("mod 已关闭：%s", folder.name)
                continue
            try:
                spec = importlib.util.spec_from_file_location(
                    "mod_%s" % folder.name, entry)
                module = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(module)
            except Exception:
                log.exception("mod 加载失败：%s", folder.name)
                continue
            name = getattr(module, "NAME", folder.name)
            if not isinstance(name, str) or not name.strip() or name in self.mods:
                log.error("mod 名称无效或重复：%r（%s）", name, folder.name)
                continue
            self.mods[name] = module
            self.prompt_roots[name] = folder / "prompts"
            # 模板文件归属模组，命令侧统一校验和实例化。
            self.item_template_files[name] = folder / "items.json"
            if getattr(module, "IMAGES", False):
                image_dir = folder / getattr(module, "IMAGE_DIR", "image")
                if image_dir.is_dir():
                    self.images[name] = image_dir.resolve()
                    log.info("mod 图片已授权：%s（%d 张）", name,
                             len(list(image_dir.glob("*"))))
            setup = getattr(module, "SETUP", None)
            if callable(setup):
                try:
                    setup(self.world)
                except Exception:
                    log.exception("mod SETUP 失败：%s", name)
            log.info("mod 已加载：%s（%d 个动作）", name,
                     len(getattr(module, "ACTIONS", {}) or {}))
        self._register_extensions()

    def start(self) -> None:
        for name, module in self.mods.items():
            if name in self._started_mods:
                continue
            # 即使启动中途失败，关闭钩子也可以清理已分配的资源。
            self._started_mods[name] = module
            fn = getattr(module, "on_scheduler_start", None)
            if callable(fn):
                try:
                    fn(self.world)
                except Exception:
                    log.exception("mod 启动失败：%s", name)

    async def stop(self) -> None:
        # 按启动的逆序关闭，各模组的清理失败相互隔离。
        while self._started_mods:
            name, module = self._started_mods.popitem()
            fn = getattr(module, "on_scheduler_stop", None)
            if callable(fn):
                try:
                    with shutdown_step(f"模组 {name}"):
                        result = fn(self.world)
                        if hasattr(result, "__await__"):
                            await result
                except Exception:
                    log.exception("mod 关闭失败：%s", name)

    def register_commands(self, router) -> None:
        """把已加载 mod 声明的命令加入内置命令使用的路由表。"""
        for mod_name, module in self.mods.items():
            commands = getattr(module, "COMMANDS", {})
            if not isinstance(commands, dict):
                log.error("mod 命令表必须为字典：%s", mod_name)
                continue
            for name, spec in commands.items():
                try:
                    router.register(name, spec["permission"], spec["description"],
                                    silent=spec.get("silent", False))(spec["handler"])
                except (AttributeError, KeyError, TypeError, ValueError) as exc:
                    log.error("mod 命令注册失败：%s.%s（%s）", mod_name, name, exc)

    def register_session_handlers(self, registry) -> None:
        """已加载 mod 的任务与内置任务使用同一注册表。"""
        for mod_name, module in self.mods.items():
            handlers = getattr(module, "SESSION_HANDLERS", {})
            if not isinstance(handlers, dict):
                log.error("mod Session handler 表必须为字典：%s", mod_name)
                continue
            for kind, handler in handlers.items():
                try:
                    registry.register(kind, handler)
                except ValueError as exc:
                    log.error("mod Session handler 注册失败：%s.%s（%s）", mod_name, kind, exc)

    def create_channels(self, submit, enabled=None):
        """只构造已启用的渠道，World 的启动入口负责管理其生命周期。"""
        from config import ConfigError

        factories = {}
        for module in self.mods.values():
            for channel, factory in (getattr(module, "CHANNELS", {}) or {}).items():
                if channel in factories:
                    raise ConfigError(f"渠道重复注册：{channel}")
                factories[channel] = factory
        selected = list(factories) if enabled is None else list(dict.fromkeys(enabled))
        for channel in selected:
            if channel not in factories:
                raise ConfigError(f"渠道未注册：{channel}")
        return [(channel, factories[channel](self.world, submit)) for channel in selected]

    # ---------- 调用 ----------
    def action(self, mod: str, name: str) -> Optional[Callable]:
        module = self.mods.get(mod)
        if module is None:
            return None
        return (getattr(module, "ACTIONS", {}) or {}).get(name)

    def context(self, toolbox, item_path: str = "", mod_name: str = "") -> ModContext:
        return ModContext(self.world, toolbox, item_path, mod_name)
