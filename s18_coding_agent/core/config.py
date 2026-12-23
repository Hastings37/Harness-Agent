from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv


@dataclass(frozen=True, slots=True)
class Settings:
    """运行时配置；所有相对路径最终都锚定在工作区。"""

    workdir: Path
    state_dir: Path
    database_path: Path
    model_id: str
    evaluator_model_id: str
    base_url: str | None = None
    fallback_model_id: str | None = None
    max_tokens: int = 8_000
    max_turns: int = 100
    context_char_limit: int = 120_000
    tool_result_char_limit: int = 200_000
    max_concurrency: int = 8
    command_timeout: float = 120.0
    approval_mode: str = "interactive"
    provider: str = "anthropic"
    api_key: str | None = field(default=None, repr=False)
    database_url: str | None = field(default=None, repr=False)
    database_schema: str = "agent"
    thinking_enabled: bool = False

    def __post_init__(self) -> None:
        if self.approval_mode not in {"interactive", "deny"}:
            raise ValueError("APPROVAL_MODE 只支持 interactive 或 deny")
        positive = {
            "max_tokens": self.max_tokens,
            "max_turns": self.max_turns,
            "context_char_limit": self.context_char_limit,
            "tool_result_char_limit": self.tool_result_char_limit,
            "max_concurrency": self.max_concurrency,
            "command_timeout": self.command_timeout,
        }
        invalid = [name for name, value in positive.items() if value <= 0]
        if invalid:
            raise ValueError("以下配置必须大于 0：" + ", ".join(invalid))

    @classmethod
    def from_env(cls, workdir: str | Path | None = None) -> Settings:
        load_dotenv(override=False)
        root = Path(workdir or os.getcwd()).resolve()
        provider = os.getenv(
            "LLM_PROVIDER", "deepseek" if os.getenv("DEEPSEEK_API_KEY") else "anthropic"
        )
        model = os.getenv("MODEL_ID", "deepseek-flash" if provider == "deepseek" else "").strip()
        if not model:
            raise ValueError("MODEL_ID 未配置，请在 .env 或环境变量中设置")
        state_dir = root / ".coding-agent"
        return cls(
            workdir=root,
            state_dir=state_dir,
            database_path=state_dir / "state.db",
            model_id=model,
            evaluator_model_id=(os.getenv("GOAL_EVALUATOR_MODEL_ID", "").strip() or model),
            base_url=(
                os.getenv("DEEPSEEK_BASE_URL")
                if provider == "deepseek"
                else os.getenv("ANTHROPIC_BASE_URL")
            )
            or None,
            fallback_model_id=os.getenv("FALLBACK_MODEL_ID") or None,
            max_tokens=int(os.getenv("MAX_TOKENS", "8000")),
            max_turns=int(os.getenv("MAX_TURNS", "100")),
            context_char_limit=int(os.getenv("CONTEXT_CHAR_LIMIT", "120000")),
            tool_result_char_limit=int(os.getenv("TOOL_RESULT_CHAR_LIMIT", "200000")),
            max_concurrency=int(os.getenv("MAX_CONCURRENCY", "8")),
            command_timeout=float(os.getenv("COMMAND_TIMEOUT", "120")),
            approval_mode=os.getenv("APPROVAL_MODE", "interactive"),
            provider=provider,
            api_key=os.getenv("DEEPSEEK_API_KEY") if provider == "deepseek" else None,
            thinking_enabled=os.getenv("DEEPSEEK_THINKING", "false").lower() == "true",
        )

    def ensure_directories(self) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        try:
            self.state_dir.chmod(0o700)
        except OSError:
            pass
        for name in ("artifacts", "tool-results", "transcripts", "worktrees"):
            (self.state_dir / name).mkdir(parents=True, exist_ok=True)
