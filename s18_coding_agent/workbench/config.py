from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv


@dataclass(frozen=True)
class WorkbenchSettings:
    database_url: str = field(repr=False)
    redis_url: str = field(repr=False)
    access_token: str = field(repr=False)
    data_dir: Path
    repo_roots: tuple[Path, ...]
    api_key: str = field(default="", repr=False)
    model: str = "deepseek-flash"
    evaluator_model: str = "deepseek-flash"
    base_url: str = "https://api.deepseek.com/anthropic"
    thinking: bool = False
    demo: bool = False
    concurrency: int = 2
    lease_seconds: int = 45
    run_timeout: int = 1800
    approval_timeout: int = 600
    max_turns: int = 60
    token_budget: int = 100_000
    model_available: bool = False
    fast_model: str = ""
    reasoning_model: str = ""

    def __post_init__(self) -> None:
        if len(self.access_token) < 24:
            raise ValueError("WORKBENCH_TOKEN 至少需要 24 个字符，请先执行 setup")
        if self.concurrency < 1 or self.lease_seconds < 6:
            raise ValueError("并发数必须大于 0，租约至少 6 秒")

    @classmethod
    def from_env(cls) -> WorkbenchSettings:
        root = Path(__file__).resolve().parent
        load_dotenv(root / ".env", override=False)
        return cls(
            database_url=os.getenv(
                "WORKBENCH_DATABASE_URL",
                "postgresql+asyncpg://workbench:workbench@127.0.0.1:55432/workbench",
            ),
            redis_url=os.getenv("WORKBENCH_REDIS_URL", "redis://127.0.0.1:56379/0"),
            access_token=os.getenv("WORKBENCH_TOKEN", ""),
            data_dir=Path(os.getenv("WORKBENCH_DATA_DIR", str(root / ".data"))).resolve(),
            repo_roots=tuple(
                Path(p).resolve()
                for p in os.getenv("WORKBENCH_REPO_ROOTS", str(Path.cwd())).split(os.pathsep)
                if p
            ),
            api_key=os.getenv("DEEPSEEK_API_KEY", ""),
            model=os.getenv("WORKBENCH_MODEL", "deepseek-flash"),
            evaluator_model=os.getenv(
                "WORKBENCH_EVALUATOR_MODEL", os.getenv("WORKBENCH_MODEL", "deepseek-flash")
            ),
            fast_model=os.getenv("WORKBENCH_FAST_MODEL", ""),
            reasoning_model=os.getenv("WORKBENCH_REASONING_MODEL", ""),
            base_url=os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com/anthropic"),
            thinking=os.getenv("DEEPSEEK_THINKING", "false").lower() == "true",
            demo=os.getenv("WORKBENCH_DEMO", "false").lower() == "true",
            concurrency=int(os.getenv("WORKBENCH_CONCURRENCY", "2")),
            run_timeout=int(os.getenv("WORKBENCH_RUN_TIMEOUT", "1800")),
            token_budget=int(os.getenv("WORKBENCH_TOKEN_BUDGET", "100000")),
            model_available=os.getenv("WORKBENCH_MODEL_AVAILABLE", "false").lower() == "true",
        )
