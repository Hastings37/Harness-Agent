from __future__ import annotations

import json
import re
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from s18_coding_agent.tools.base import ToolContext, ToolRegistry, ToolSpec, object_schema

SAFE_NAME = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$")


@dataclass(slots=True)
class MCPServerConfig:
    name: str
    transport: str
    command: str | None = None
    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    cwd: str | None = None
    url: str | None = None
    auto_connect: bool = False

    @classmethod
    def from_dict(cls, name: str, value: dict[str, Any]) -> MCPServerConfig:
        if not SAFE_NAME.fullmatch(name):
            raise ValueError(f"MCP Server 名称无效：{name}")
        transport = str(value.get("transport", "stdio"))
        if transport not in {"stdio", "streamable-http"}:
            raise ValueError("MCP transport 只支持 stdio 或 streamable-http")
        config = cls(
            name=name,
            transport=transport,
            command=value.get("command"),
            args=[str(item) for item in value.get("args", [])],
            env={str(key): str(item) for key, item in value.get("env", {}).items()},
            cwd=value.get("cwd"),
            url=value.get("url"),
            auto_connect=bool(value.get("auto_connect", False)),
        )
        if transport == "stdio" and not config.command:
            raise ValueError(f"stdio MCP Server {name} 缺少 command")
        if transport == "streamable-http":
            if not config.url:
                raise ValueError(f"HTTP MCP Server {name} 缺少 url")
            parsed = urlparse(config.url)
            local_hosts = {"localhost", "127.0.0.1", "::1"}
            if parsed.scheme not in {"http", "https"}:
                raise ValueError("MCP URL 只支持 HTTP 或 HTTPS")
            if parsed.scheme == "http" and parsed.hostname not in local_hosts:
                raise ValueError("远程 MCP 只允许 HTTPS；HTTP 仅限本机")
        return config


@dataclass(slots=True)
class MCPConnection:
    config: MCPServerConfig
    client: Any
    tool_names: list[str]
    stack: AsyncExitStack | None = None


class MCPManager:
    """官方 MCP SDK v2 客户端；连接生命周期与动态工具注册由宿主持有。"""

    def __init__(self, registry: ToolRegistry, config_path: Path) -> None:
        self.registry = registry
        self.config_path = config_path
        self.configs: dict[str, MCPServerConfig] = {}
        self.connections: dict[str, MCPConnection] = {}
        self.startup_errors: dict[str, str] = {}

    def load_config(self) -> dict[str, MCPServerConfig]:
        if not self.config_path.exists():
            self.configs = {}
            return self.configs
        payload = json.loads(self.config_path.read_text(encoding="utf-8"))
        servers = payload.get("servers", {})
        if not isinstance(servers, dict):
            raise ValueError("mcp_servers.json 的 servers 必须是 object")
        self.configs = {
            name: MCPServerConfig.from_dict(name, value)
            for name, value in servers.items()
            if isinstance(value, dict)
        }
        return self.configs

    @staticmethod
    def _tool_name(server: str, tool: str) -> str:
        normalized = re.sub(r"[^a-zA-Z0-9_-]", "_", tool)
        return f"mcp__{server}__{normalized}"

    async def connect(self, name: str) -> str:
        if name in self.connections:
            return f"MCP Server 已连接：{name}"
        if not self.configs:
            self.load_config()
        config = self.configs.get(name)
        if config is None:
            raise ValueError(f"MCP Server 未配置：{name}")
        try:
            from mcp.client.stdio import StdioServerParameters
        except ImportError as error:  # pragma: no cover - 由安装后的 E2E 覆盖
            raise RuntimeError("请安装 mcp>=2：pip install 'mcp[cli]>=2,<3'") from error
        target: Any
        if config.transport == "stdio":
            target = StdioServerParameters(
                command=str(config.command),
                args=config.args,
                env=config.env or None,
                cwd=config.cwd,
            )
        else:
            target = str(config.url)
        stack: AsyncExitStack | None = None
        source = f"mcp:{name}"
        try:
            from mcp import Client  # type: ignore[attr-defined]  # MCP SDK v2
        except ImportError:  # MCP SDK v1 兼容层，方便旧环境迁移
            Client = None  # type: ignore[assignment,misc]
        if Client is not None:
            client = Client(target)
            await client.__aenter__()
        else:  # pragma: no cover - v2 是正式依赖，v1 仅作为兼容路径
            from mcp import ClientSession
            from mcp.client.stdio import stdio_client
            from mcp.client.streamable_http import streamable_http_client

            stack = AsyncExitStack()
            if config.transport == "stdio":
                streams = await stack.enter_async_context(stdio_client(target))
            else:
                streams = await stack.enter_async_context(streamable_http_client(str(config.url)))
            read_stream, write_stream = streams[0], streams[1]
            client = await stack.enter_async_context(ClientSession(read_stream, write_stream))
            await client.initialize()
        try:
            listed = await client.list_tools()
            tools = getattr(listed, "tools", listed)
            names = []
            self.registry.unregister_source(source)
            for remote_tool in tools:
                remote_name = str(getattr(remote_tool, "name", ""))
                if not remote_name:
                    continue
                local_name = self._tool_name(name, remote_name)
                schema = getattr(remote_tool, "input_schema", None)
                if schema is None:
                    schema = getattr(remote_tool, "inputSchema", None)
                if schema is not None and hasattr(schema, "model_dump"):
                    schema = schema.model_dump(mode="json")
                description = str(getattr(remote_tool, "description", "") or remote_name)

                async def handler(
                    _context: ToolContext,
                    arguments: dict[str, Any],
                    *,
                    connection_client: Any = client,
                    tool_name: str = remote_name,
                ) -> str:
                    result = await connection_client.call_tool(tool_name, arguments)
                    content = getattr(result, "content", [])
                    rendered = []
                    for block in content:
                        if hasattr(block, "text"):
                            rendered.append(str(block.text))
                        elif hasattr(block, "model_dump"):
                            rendered.append(
                                json.dumps(block.model_dump(mode="json"), ensure_ascii=False)
                            )
                        else:
                            rendered.append(str(block))
                    if getattr(result, "is_error", False):
                        return "Error: MCP tool error\n" + "\n".join(rendered)
                    return "\n".join(rendered) or "(MCP 工具没有返回文本内容)"

                self.registry.register(
                    ToolSpec(
                        local_name,
                        f"[{name}] {description}",
                        schema if isinstance(schema, dict) else object_schema({}),
                        handler,
                        source=source,
                    )
                )
                names.append(local_name)
            self.connections[name] = MCPConnection(config, client, names, stack)
            self.startup_errors.pop(name, None)
            return f"已连接 MCP Server {name}，发现 {len(names)} 个工具：{', '.join(names)}"
        except BaseException:
            self.registry.unregister_source(source)
            if stack is not None:
                await stack.aclose()
            else:
                await client.__aexit__(None, None, None)
            raise

    async def connect_automatic(self) -> None:
        """自动连接是可选能力；单个外部 Server 失败不会阻止本地 Agent 启动。"""
        for name, config in self.configs.items():
            if not config.auto_connect:
                continue
            try:
                await self.connect(name)
            except Exception as error:
                self.startup_errors[name] = f"{type(error).__name__}: {error}"

    async def disconnect(self, name: str) -> str:
        connection = self.connections.pop(name, None)
        if connection is None:
            return f"MCP Server 未连接：{name}"
        self.registry.unregister_source(f"mcp:{name}")
        if connection.stack is not None:
            await connection.stack.aclose()
        else:
            await connection.client.__aexit__(None, None, None)
        return f"已断开 MCP Server：{name}"

    async def close(self) -> None:
        for name in list(self.connections):
            await self.disconnect(name)

    def status(self) -> dict[str, Any]:
        return {
            "configured": sorted(self.configs),
            "connected": {
                name: connection.tool_names for name, connection in self.connections.items()
            },
            "startup_errors": dict(sorted(self.startup_errors.items())),
        }

    def register_tools(self) -> None:
        async def connect_handler(_context: ToolContext, arguments: dict[str, Any]) -> str:
            return await self.connect(str(arguments["name"]))

        async def disconnect_handler(_context: ToolContext, arguments: dict[str, Any]) -> str:
            return await self.disconnect(str(arguments["name"]))

        async def list_handler(_context: ToolContext, _arguments: dict[str, Any]) -> str:
            if not self.configs:
                self.load_config()
            return json.dumps(self.status(), ensure_ascii=False, indent=2)

        self.registry.register(
            ToolSpec(
                "connect_mcp",
                "连接配置中的真实 MCP Server，并动态注册其工具。",
                object_schema({"name": {"type": "string"}}, ["name"]),
                connect_handler,
            )
        )
        self.registry.register(
            ToolSpec(
                "disconnect_mcp",
                "断开 MCP Server 并移除其动态工具。",
                object_schema({"name": {"type": "string"}}, ["name"]),
                disconnect_handler,
            )
        )
        self.registry.register(
            ToolSpec(
                "list_mcp",
                "列出已配置、已连接的 MCP Server 和工具。",
                object_schema({}),
                list_handler,
                read_only=True,
            )
        )
