"""模型工具的通用注册与参数校验；不保存 Session 或领域状态。"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
import inspect
import json
import logging
import re
from typing import Any, Callable, Optional

from jsonschema import Draft202012Validator, SchemaError, ValidationError
from referencing import Registry

log = logging.getLogger("world.tool")


@dataclass(frozen=True)
class RegisteredTool:
    owner: Optional[str]
    name: str
    description: Any
    parameters: dict
    handler: Callable
    scenes: Optional[frozenset]
    validator: Any
    replacement: bool = False
    normalize: Optional[Callable] = None
    hidden_in: Optional[frozenset] = frozenset()
    scene_error: str = ""

    def visible(self, scene):
        return (self.hidden_in is not None and scene not in self.hidden_in
                and (self.scenes is None or scene in self.scenes))

    def schema(self, description):
        return {"type": "function", "function": {
            "name": self.name, "description": description,
            "parameters": deepcopy(self.parameters),
        }}


class ToolRegistry:
    def __init__(self, originals=()):
        self._originals = {tool.name: tool for tool in originals}
        self._tools = {}

    def register(self, owner: Optional[str], name: str, spec: dict, *, replace=False, normalize=None,
                 validate_arguments=True, hidden_in=frozenset(), scene_error="") -> None:
        if not isinstance(name, str) or re.fullmatch(r"[A-Za-z0-9_-]{1,64}", name) is None:
            raise ValueError("工具名须为 1～64 位英文字母、数字、下划线或连字符")
        # 内核先登记原工具，模组显式替换时保留原定义和校验器。
        entries = self._originals if owner is None else self._tools
        original = self._originals.get(name)
        if name in self._tools or (owner is None and name in self._originals):
            raise ValueError(f"工具已注册或为内置工具保留：{name}")
        if replace:
            if owner is None or original is None or original.hidden_in is None:
                raise ValueError(f"只能显式替换已有内置工具：{name}")
        elif owner is not None and original is not None:
            raise ValueError(f"工具已注册或为内置工具保留：{name}")
        if not isinstance(spec, dict) or not callable(spec.get("handler")):
            raise ValueError("工具必须声明 handler 函数")
        unknown = set(spec) - {"description", "parameters", "handler", "scenes"}
        if unknown:
            raise ValueError(f"工具声明包含未知字段：{sorted(map(str, unknown))}")
        description = spec.get("description")
        if not ((isinstance(description, str) and description.strip())
                or (isinstance(description, dict) and set(description) == {"file"}
                    and isinstance(description["file"], str) and description["file"])):
            raise ValueError("工具 description 必须为非空文字或 {'file': '模板.md'}")
        parameters = spec.get("parameters")
        if not isinstance(parameters, dict) or parameters.get("type") != "object":
            raise ValueError("工具 parameters 必须为 type=object 的 JSON Schema")
        try:
            json.dumps(parameters, allow_nan=False)
            Draft202012Validator.check_schema(parameters)
        except (SchemaError, TypeError, ValueError) as exc:
            raise ValueError(f"工具参数 schema 无效：{exc}") from exc
        scenes = spec.get("scenes")
        if scenes is not None and (not isinstance(scenes, (list, tuple, set, frozenset))
                                   or not scenes or any(not isinstance(s, str) or not s.strip() for s in scenes)):
            raise ValueError("工具 scenes 必须为非空的场景名列表；省略表示所有场景")
        # 定义与返回给模型的 schema 分离，避免调用方修改注册后的参数约束。
        parameters = deepcopy(parameters)
        # 旧内置工具已各自处理默认值、类型转换和错误回执，迁移注册时沿用其参数契约。
        validator = Draft202012Validator(parameters, registry=Registry()) if validate_arguments else None
        entries[name] = RegisteredTool(owner, name, deepcopy(description), parameters,
                                       spec["handler"], frozenset(scenes) if scenes is not None else None,
                                       validator, replace, normalize, hidden_in, scene_error)

    def get(self, name: str, *, original=False):
        builtin = self._originals.get(name)
        return builtin if original else self._tools.get(name, builtin)

    def values(self):
        """返回模组扩展，内置定义通过 original 查阅。"""
        return self._tools.values()

    def originals(self):
        return self._originals.values()

    def resolve(self, name, scene, active):
        tool = self._tools.get(name)
        original = self._originals.get(name)
        if tool is None:
            return original
        if tool.replacement and (not original.visible(scene) or not self.available(tool, scene, active)):
            return original
        return tool

    @staticmethod
    def available(tool: RegisteredTool, scene: str, active: Optional[Callable] = None) -> bool:
        return (tool.owner is None or active is not None and active(tool.owner)) and (
            tool.scenes is None or scene in tool.scenes)

    def schemas(self, scene: str, active: Callable, describe: Callable) -> list:
        out = []
        for tool in self._tools.values():
            if self.available(tool, scene, active):
                out.append(tool.schema(describe(tool.owner, tool.description)))
        return out

    async def execute(self, tool: Optional[RegisteredTool], args, ctx, scene: str, active=None) -> str:
        if tool is None:
            return "没有这个工具"
        name = tool.name
        # 与 schema 展示使用同一范围检查，模型手写隐藏工具名也不能绕过。
        if not self.available(tool, scene, active):
            return tool.scene_error or f"工具 {name} 在当前场景不可用，或所属模组未激活"
        # 参数副本供兼容处理和执行使用，日志保留模型传入的原值。
        args = deepcopy(args)
        if tool.validator is not None:
            if not isinstance(args, dict):
                return f"工具 {name} 参数无效：必须提供 JSON 对象"
            try:
                if tool.normalize is not None:
                    args = tool.normalize(args)
                tool.validator.validate(args)
            except ValidationError as exc:
                path = ".".join(map(str, exc.absolute_path)) or "参数"
                return f"工具 {name} 参数无效：{path}：{exc.message}"
            except ValueError as exc:
                return f"工具 {name} 参数无效：{exc}"
            except Exception as exc:
                log.exception("工具 schema 校验失败：%s.%s", tool.owner or "core", name)
                return f"工具 {name} 参数 schema 无法校验：{type(exc).__name__}"
        try:
            result = tool.handler(ctx, args)
            if inspect.isawaitable(result):
                result = await result
            return result if tool.owner is None or isinstance(result, str) else json.dumps(
                result, ensure_ascii=False, allow_nan=False)
        except Exception as exc:
            if tool.owner is None:
                raise
            log.exception("工具执行失败：%s.%s", tool.owner or "core", name)
            return f"工具 {name} 执行失败：{type(exc).__name__}：{str(exc)[:200]}"
