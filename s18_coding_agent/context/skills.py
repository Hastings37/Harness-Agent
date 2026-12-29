from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml

from s18_coding_agent.tools.base import ToolContext, ToolRegistry, ToolSpec, object_schema


class SkillLoader:
    """启动时仅读取 frontmatter，正文在模型明确调用时才加载。"""

    def __init__(self, skills_dir: Path) -> None:
        self.skills_dir = skills_dir.resolve()
        self.catalog: dict[str, dict[str, str]] = {}
        self._approved: dict[str, str] = {}

    def add_approved(self, name: str, description: str, body: str) -> None:
        """A reviewed, project-local guide. Never write generated files into the worktree."""
        if not name.startswith("learned-") or name in self.catalog:
            raise ValueError("技能名称未保留或已存在")
        self._approved[name] = body
        self.catalog[name] = {"name": name, "description": description}

    def scan(self) -> dict[str, dict[str, str]]:
        self.catalog.clear()
        self._approved.clear()
        if not self.skills_dir.exists():
            return self.catalog
        for manifest in sorted(self.skills_dir.glob("*/SKILL.md")):
            text = manifest.read_text(encoding="utf-8", errors="replace")
            match = re.match(r"^---\s*\n(.*?)\n---\s*\n", text, re.S)
            if not match:
                continue
            try:
                metadata = yaml.safe_load(match.group(1)) or {}
            except yaml.YAMLError:
                continue
            name = str(metadata.get("name", manifest.parent.name)).strip()
            description = str(metadata.get("description", "")).strip()
            if name and description:
                self.catalog[name] = {
                    "name": name,
                    "description": description,
                    "path": str(manifest.resolve()),
                }
        return self.catalog

    def prompt_catalog(self) -> str:
        if not self.catalog:
            self.scan()
        if not self.catalog:
            return "没有可用技能。"
        return "\n".join(
            f"- {record['name']}: {record['description']}" for record in self.catalog.values()
        )

    def load(self, name: str) -> str:
        if name in self._approved:
            return self._approved[name]
        if not self.catalog:
            self.scan()
        record = self.catalog.get(name)
        if record is None:
            raise ValueError(f"未知技能：{name}")
        path = Path(record["path"]).resolve()
        if not path.is_relative_to(self.skills_dir) or not path.is_file():
            raise ValueError("技能清单路径不可信")
        return path.read_text(encoding="utf-8", errors="replace")

    def register_tool(self, registry: ToolRegistry) -> None:
        async def handler(_context: ToolContext, arguments: dict[str, Any]) -> str:
            return self.load(str(arguments["name"]))

        registry.register(
            ToolSpec(
                "load_skill",
                "按名称加载一个技能的完整 SKILL.md。",
                object_schema({"name": {"type": "string"}}, ["name"]),
                handler,
                read_only=True,
            )
        )
