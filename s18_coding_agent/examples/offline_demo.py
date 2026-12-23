"""不使用 API Key，演示统一工具池、文件写入和会话持久化。"""

from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path

from s18_coding_agent.core.config import Settings
from s18_coding_agent.core.runtime import CodingAgentRuntime
from s18_coding_agent.providers import FakeModelProvider, ModelResponse


async def main() -> None:
    with tempfile.TemporaryDirectory(prefix="harness-agent-demo-") as directory:
        workdir = Path(directory)
        provider = FakeModelProvider(
            [
                ModelResponse(
                    content=[
                        {
                            "type": "tool_use",
                            "id": "tool_1",
                            "name": "write_file",
                            "input": {"path": "DEMO.md", "content": "# 离线演示\n"},
                        }
                    ]
                ),
                ModelResponse(content=[{"type": "text", "text": "演示文件已经写入。"}]),
                # Memory 自动提取调用：没有值得长期记忆的内容。
                ModelResponse(content=[{"type": "text", "text": '{"memories":[]}'}]),
            ]
        )
        settings = Settings(
            workdir=workdir,
            state_dir=workdir / ".coding-agent",
            database_path=workdir / ".coding-agent" / "state.db",
            model_id="fake-model",
            evaluator_model_id="fake-evaluator",
        )
        runtime = await CodingAgentRuntime.create(settings, provider=provider)
        try:
            session = runtime.session()
            result = await session.submit("创建一个演示说明")
            print(result)
            print("工具池包含 Workflow：", "Workflow" in runtime.registry.names())
            print("文件内容：", (workdir / "DEMO.md").read_text(encoding="utf-8"))

            restored = runtime.session(session_id=session.session_id)
            print("会话可以恢复：", await restored.restore())
        finally:
            await runtime.close()


if __name__ == "__main__":
    asyncio.run(main())
