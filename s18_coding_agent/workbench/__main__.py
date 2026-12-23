from __future__ import annotations

import argparse
import asyncio
import os
import secrets
from pathlib import Path


def migrate() -> None:
    from alembic import command
    from alembic.config import Config

    from .config import WorkbenchSettings

    settings = WorkbenchSettings.from_env()
    config = Config(str(Path(__file__).parent / "alembic.ini"))
    config.set_main_option("sqlalchemy.url", settings.database_url.replace("%", "%%"))
    command.upgrade(config, "head")


def setup() -> None:
    from dotenv import dotenv_values

    root = Path(__file__).resolve().parent
    target = root / ".env"
    if target.exists():
        print(f"配置已存在，保留原文件：{target}")
        return
    previous = dotenv_values(Path.cwd() / ".env")
    key = os.getenv("DEEPSEEK_API_KEY", "") or previous.get("DEEPSEEK_API_KEY", "") or ""
    if not key and "deepseek.com" in str(previous.get("ANTHROPIC_BASE_URL", "")):
        key = previous.get("ANTHROPIC_API_KEY", "") or ""

    # dotenv 引号转义，密钥不会进入日志或命令行参数。
    def quote(value: str) -> str:
        return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"

    token, password = secrets.token_urlsafe(32), secrets.token_urlsafe(24)
    data = root / ".data"
    database_url = f"postgresql+asyncpg://workbench:{password}@127.0.0.1:55432/workbench"
    text = (
        f"WORKBENCH_TOKEN={quote(token)}\nPOSTGRES_PASSWORD={quote(password)}\n"
        f"WORKBENCH_DATABASE_URL={quote(database_url)}\n"
        "WORKBENCH_REDIS_URL='redis://127.0.0.1:56379/0'\n"
        f"WORKBENCH_DATA_DIR={quote(str(data))}\n"
        f"WORKBENCH_REPO_ROOTS={quote(str(Path.cwd().resolve()))}\n"
        f"HOST_REPO_ROOT={quote(str(Path.cwd().resolve()))}\n"
        f"WORKBENCH_UID={os.getuid()}\nWORKBENCH_GID={os.getgid()}\n"
        f"DEEPSEEK_API_KEY={quote(key)}\nWORKBENCH_MODEL='deepseek-flash'\n"
        f"WORKBENCH_DEMO={'false' if key else 'true'}\n"
    )
    target.write_text(text, encoding="utf-8")
    target.chmod(0o600)
    data.mkdir(parents=True, exist_ok=True)
    print(f"已生成私有配置：{target}")
    print("已配置 DeepSeek。" if key else "未检测到官方密钥，默认启用离线演示。")
    print("使用 token 子命令在自己的终端查看访问口令。")


async def demo_repository() -> None:
    from sqlalchemy import select

    from .config import WorkbenchSettings
    from .database import WorkbenchDatabase
    from .git import git
    from .models import Project

    settings = WorkbenchSettings.from_env()
    path = settings.data_dir / "demo-repository"
    if not path.exists():
        path.mkdir(parents=True)
        (path / "calculator.py").write_text(
            '"""工作台示例：纯 Python 小项目。"""\n'
            "def add(a: int, b: int) -> int:\n    return a + b\n",
            encoding="utf-8",
        )
        (path / "test_calculator.py").write_text(
            "from calculator import add\n\ndef test_add():\n    assert add(2, 3) == 5\n",
            encoding="utf-8",
        )
        (path / ".gitignore").write_text(
            "__pycache__/\n.pytest_cache/\n.coding-agent/\n", encoding="utf-8"
        )
        (path / "README.md").write_text(
            "# 示例仓库\n\n用于演示代码阅读、Worktree 修改、Shell 审批和测试执行。\n",
            encoding="utf-8",
        )
        await git(path, "init", "-b", "main")
        await git(path, "add", ".")
        await git(
            path,
            "-c",
            "user.name=Workbench Demo",
            "-c",
            "user.email=demo@localhost",
            "commit",
            "-m",
            "Initialize demo repository",
        )
    database = WorkbenchDatabase(settings.database_url)
    try:
        async with database.sessions.begin() as session:
            if not await session.scalar(select(Project.id).where(Project.path == str(path))):
                session.add(
                    Project(
                        name="示例 Python 仓库",
                        path=str(path),
                        description="体验仓库阅读、独立工作区、权限审批和真实测试。",
                    )
                )
        print(f"示例仓库已就绪：{path}")
    finally:
        await database.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Harness Workbench 本地服务")
    parser.add_argument(
        "command", choices=["setup", "migrate", "api", "worker", "demo", "token", "eval"]
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--live", action="store_true", help="允许验收脚本调用真实模型并产生用量")
    args = parser.parse_args()
    import logging

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    if args.command == "setup":
        setup()
    elif args.command == "migrate":
        migrate()
    elif args.command == "api":
        import uvicorn

        uvicorn.run(
            "s18_coding_agent.workbench.api:create_app",
            factory=True,
            host=args.host,
            port=args.port,
        )
    elif args.command == "worker":
        from .worker import main as worker

        asyncio.run(worker())
    elif args.command == "demo":
        asyncio.run(demo_repository())
    elif args.command == "token":
        from .config import WorkbenchSettings

        print(WorkbenchSettings.from_env().access_token)
    elif args.command == "eval":
        if not args.live:
            parser.error("真实模型验收需要显式添加 --live")
        from .evals import evaluate

        report = asyncio.run(evaluate())
        if not all(item["passed"] for item in report["results"]):
            raise SystemExit(1)


if __name__ == "__main__":
    main()
