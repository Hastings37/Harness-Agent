from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ToolHandler = Callable[["ToolContext", dict[str, Any]], Awaitable[Any] | Any]


@dataclass(frozen=True, slots=True)
class ToolContext:
    session_id: str
    actor: str
    workdir: Path
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class ToolSpec:
    name: str
    description: str
    input_schema: dict[str, Any]
    handler: ToolHandler
    source: str = "builtin"
    read_only: bool = False

    def as_model_tool(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "input_schema": self.input_schema,
        }


class ToolRegistry:
    """工具定义和执行函数必须一起注册，避免 schema/handler 漂移。"""

    def __init__(self) -> None:
        self._tools: dict[str, ToolSpec] = {}

    def register(self, spec: ToolSpec, *, replace: bool = False) -> None:
        if spec.name in self._tools and not replace:
            raise ValueError(f"工具已注册：{spec.name}")
        self._tools[spec.name] = spec

    def unregister_source(self, source: str) -> None:
        self._tools = {name: spec for name, spec in self._tools.items() if spec.source != source}

    def get(self, name: str) -> ToolSpec | None:
        return self._tools.get(name)

    def definitions(self) -> list[dict[str, Any]]:
        return [self._tools[name].as_model_tool() for name in sorted(self._tools)]

    def names(self) -> list[str]:
        return sorted(self._tools)

    async def execute(self, name: str, context: ToolContext, arguments: dict[str, Any]) -> str:
        spec = self.get(name)
        if spec is None:
            return f"Error: 未知工具 {name}"
        try:
            validate_json(arguments, spec.input_schema, path=f"工具 {name} 的参数")
            result = spec.handler(context, arguments)
            if inspect.isawaitable(result):
                result = await result
            return str(result)
        except Exception as error:
            return f"Error: {type(error).__name__}: {error}"


def validate_json(value: Any, schema: dict[str, Any], path: str = "$") -> None:
    """校验工具边界使用的 JSON Schema 子集，拒绝模型提交的畸形参数。"""
    expected = schema.get("type")
    matches = {
        "object": isinstance(value, dict),
        "array": isinstance(value, list),
        "string": isinstance(value, str),
        "number": isinstance(value, (int, float)) and not isinstance(value, bool),
        "integer": isinstance(value, int) and not isinstance(value, bool),
        "boolean": isinstance(value, bool),
        "null": value is None,
    }
    if expected in matches and not matches[expected]:
        raise ValueError(f"{path} 应为 {expected}")
    if "enum" in schema and value not in schema["enum"]:
        raise ValueError(f"{path} 不在允许值中")

    if expected == "object":
        assert isinstance(value, dict)
        properties = schema.get("properties", {})
        for key in schema.get("required", []):
            if key not in value:
                raise ValueError(f"{path} 缺少字段 {key}")
        if schema.get("additionalProperties") is False:
            extras = sorted(set(value) - set(properties))
            if extras:
                raise ValueError(f"{path} 包含未声明字段：{', '.join(extras)}")
        for key, child in properties.items():
            if key in value and isinstance(child, dict):
                validate_json(value[key], child, f"{path}.{key}")
    elif expected == "array":
        assert isinstance(value, list)
        child = schema.get("items")
        if isinstance(child, dict):
            for index, item in enumerate(value):
                validate_json(item, child, f"{path}[{index}]")
    elif expected == "string":
        assert isinstance(value, str)
        if "minLength" in schema and len(value) < int(schema["minLength"]):
            raise ValueError(f"{path} 长度小于 {schema['minLength']}")
        if "maxLength" in schema and len(value) > int(schema["maxLength"]):
            raise ValueError(f"{path} 长度超过 {schema['maxLength']}")

    if expected in {"number", "integer"}:
        assert isinstance(value, (int, float)) and not isinstance(value, bool)
        if "minimum" in schema and value < schema["minimum"]:
            raise ValueError(f"{path} 小于最小值 {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            raise ValueError(f"{path} 超过最大值 {schema['maximum']}")


def object_schema(properties: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": required or [],
        "additionalProperties": False,
    }
