#!/usr/bin/env python3
"""无需密钥的 MCP v2 stdio 示例 Server。"""

from pathlib import Path

try:
    from mcp.server import MCPServer  # type: ignore[attr-defined]
except ImportError:  # MCP SDK v1 迁移兼容；正式依赖使用 v2
    from mcp.server.fastmcp import FastMCP as MCPServer  # type: ignore[attr-defined]


mcp = MCPServer("s18-workspace-example")


@mcp.tool()
def repository_summary(path: str = ".") -> dict[str, object]:
    """返回仓库的文件类型和数量，不读取文件正文。"""
    root = Path(path).resolve()
    counts: dict[str, int] = {}
    total = 0
    for item in root.rglob("*"):
        if not item.is_file() or ".git" in item.parts:
            continue
        suffix = item.suffix.lower() or "(none)"
        counts[suffix] = counts.get(suffix, 0) + 1
        total += 1
    return {"root": str(root), "files": total, "by_extension": counts}


@mcp.tool()
def read_project_manifest(path: str = ".") -> dict[str, str]:
    """读取常见项目清单中的第一个，输出限制为 20KB。"""
    root = Path(path).resolve()
    for name in ("pyproject.toml", "package.json", "Cargo.toml", "go.mod"):
        candidate = (root / name).resolve()
        if candidate.is_relative_to(root) and candidate.is_file():
            return {"name": name, "content": candidate.read_text(encoding="utf-8")[:20_000]}
    return {"name": "", "content": "没有找到支持的项目清单"}


if __name__ == "__main__":
    mcp.run("stdio")
