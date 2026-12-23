from __future__ import annotations

import asyncio
import glob as glob_module
import os
import re
import tempfile
from pathlib import Path
from typing import Any

from .base import ToolContext, ToolRegistry, ToolSpec, object_schema

MAX_READ_CHARS = 100_000
MAX_MATCHES = 500


def safe_path(workdir: Path, raw_path: str) -> Path:
    root = workdir.resolve()
    candidate = (root / raw_path).resolve()
    if not candidate.is_relative_to(root):
        raise ValueError(f"路径越过工作区：{raw_path}")
    return candidate


def permitted_path(context: ToolContext, path: Path) -> bool:
    policy = context.metadata.get("path_filter")
    if policy is None:
        return True
    root = context.workdir.resolve()
    resolved = path.resolve()
    return resolved.is_relative_to(root) and bool(policy(str(resolved.relative_to(root))))


def _read(context: ToolContext, arguments: dict[str, Any]) -> str:
    path = safe_path(context.workdir, str(arguments["path"]))
    if not permitted_path(context, path):
        raise ValueError("宿主策略不允许操作该路径")
    offset = max(1, int(arguments.get("offset", 1)))
    limit = min(max(1, int(arguments.get("limit", 2_000))), 10_000)
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    selected = lines[offset - 1 : offset - 1 + limit]
    numbered = "\n".join(
        f"{line_number:>6}\t{line}" for line_number, line in enumerate(selected, start=offset)
    )
    if offset - 1 + limit < len(lines):
        numbered += f"\n... ({len(lines) - (offset - 1 + limit)} 行未显示)"
    return numbered[:MAX_READ_CHARS] or "(空文件)"


def _atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
        raise


def _write(context: ToolContext, arguments: dict[str, Any]) -> str:
    path = safe_path(context.workdir, str(arguments["path"]))
    if not permitted_path(context, path):
        raise ValueError("宿主策略不允许操作该路径")
    content = str(arguments["content"])
    _atomic_write(path, content)
    return f"已写入 {len(content.encode('utf-8'))} bytes：{path.relative_to(context.workdir)}"


def _edit(context: ToolContext, arguments: dict[str, Any]) -> str:
    path = safe_path(context.workdir, str(arguments["path"]))
    if not permitted_path(context, path):
        raise ValueError("宿主策略不允许操作该路径")
    old = str(arguments["old_text"])
    new = str(arguments["new_text"])
    expected = int(arguments.get("expected_replacements", 1))
    if not old:
        raise ValueError("old_text 不能为空")
    content = path.read_text(encoding="utf-8")
    count = content.count(old)
    if count != expected:
        raise ValueError(f"期望匹配 {expected} 次，实际匹配 {count} 次；文件未修改")
    _atomic_write(path, content.replace(old, new, expected))
    return f"已编辑 {path.relative_to(context.workdir)}，替换 {expected} 处"


def _glob(context: ToolContext, arguments: dict[str, Any]) -> str:
    pattern = str(arguments["pattern"])
    root = context.workdir.resolve()
    matches: list[str] = []
    for raw in glob_module.iglob(pattern, root_dir=root, recursive=True):
        candidate = (root / raw).resolve()
        if candidate.is_relative_to(root) and permitted_path(context, candidate):
            matches.append(raw)
            if len(matches) >= MAX_MATCHES:
                break
    return "\n".join(sorted(set(matches))) or "(没有匹配项)"


def _grep(context: ToolContext, arguments: dict[str, Any]) -> str:
    pattern = str(arguments["pattern"])
    include = str(arguments.get("glob", "**/*"))
    limit = min(max(1, int(arguments.get("limit", 200))), 1_000)
    expression = re.compile(pattern)
    root = context.workdir.resolve()
    matches: list[str] = []
    for path in root.glob(include):
        if len(matches) >= limit:
            break
        if (
            not path.is_file()
            or not path.resolve().is_relative_to(root)
            or not permitted_path(context, path)
        ):
            continue
        try:
            for line_number, line in enumerate(
                path.read_text(encoding="utf-8", errors="replace").splitlines(), start=1
            ):
                if expression.search(line):
                    matches.append(f"{path.relative_to(root)}:{line_number}:{line}")
                    if len(matches) >= limit:
                        break
        except OSError:
            continue
    return "\n".join(matches) or "(没有匹配项)"


async def _to_thread(handler: Any, context: ToolContext, arguments: dict[str, Any]) -> str:
    return await asyncio.to_thread(handler, context, arguments)


def register_filesystem_tools(registry: ToolRegistry) -> None:
    string_path = {"type": "string", "description": "相对工作区的路径"}
    registry.register(
        ToolSpec(
            "read_file",
            "读取 UTF-8 文本文件并返回带行号的片段。",
            object_schema(
                {
                    "path": string_path,
                    "offset": {"type": "integer", "minimum": 1},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 10000},
                },
                ["path"],
            ),
            lambda c, a: _to_thread(_read, c, a),
            read_only=True,
        )
    )
    registry.register(
        ToolSpec(
            "write_file",
            "原子写入工作区内的 UTF-8 文件。",
            object_schema(
                {"path": string_path, "content": {"type": "string"}}, ["path", "content"]
            ),
            lambda c, a: _to_thread(_write, c, a),
        )
    )
    registry.register(
        ToolSpec(
            "edit_file",
            "精确替换文件内容；匹配数量不符时拒绝修改。",
            object_schema(
                {
                    "path": string_path,
                    "old_text": {"type": "string"},
                    "new_text": {"type": "string"},
                    "expected_replacements": {"type": "integer", "minimum": 1},
                },
                ["path", "old_text", "new_text"],
            ),
            lambda c, a: _to_thread(_edit, c, a),
        )
    )
    registry.register(
        ToolSpec(
            "glob",
            "使用 glob 模式列出工作区文件。",
            object_schema({"pattern": {"type": "string"}}, ["pattern"]),
            lambda c, a: _to_thread(_glob, c, a),
            read_only=True,
        )
    )
    registry.register(
        ToolSpec(
            "grep",
            "使用 Python 正则表达式搜索文本文件。",
            object_schema(
                {
                    "pattern": {"type": "string"},
                    "glob": {"type": "string"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 1000},
                },
                ["pattern"],
            ),
            lambda c, a: _to_thread(_grep, c, a),
            read_only=True,
        )
    )
