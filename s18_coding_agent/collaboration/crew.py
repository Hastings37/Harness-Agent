"""Run-scoped, single-writer crew. No ambient teammates or shared mailbox."""

from __future__ import annotations

import asyncio
import json
from contextvars import ContextVar
from typing import Any

from s18_coding_agent.core.agent import AgentSession
from s18_coding_agent.core.events import RuntimeEvent
from s18_coding_agent.planning.progress import Progress

active_role: ContextVar[str] = ContextVar("active_role", default="lead")
READERS = frozenset({"read_file", "grep", "glob", "git_status"})
LEAD = READERS | {
    "git_diff",
    "git_log",
    "load_skill",
    "edit_file",
    "write_file",
    "bash",
    "todo_write",
}
ROLES = {
    "explorer": "定位入口、调用链和修改边界。给出路径、依据及潜在影响。",
    "tester": "独立调查现有测试、边界条件和最小验收方法。区分已有测试和建议。",
    "verifier": (
        "独立核查主执行者的结论，重新读取相关文件，优先核对变更文件。对照用户请求、"
        "完成条件和命令退出状态。不能确认时标为 needs_review。最后只输出 JSON "
        '{"verdict":"pass 或 needs_review","reason":"准确说明已核查的依据和缺口"}。'
    ),
}


class TeamRun:
    """Two independent investigations, one lead, then a separate verification session."""

    def __init__(self, lead: AgentSession, request: str, goal: str):
        self.adaptive = False
        self.parallel_files: tuple[str, ...] = ()
        self.board: list[dict[str, Any]] = []
        self.lead = lead
        self.runtime = lead.runtime
        self.request = {"request": request, "goal": goal}
        self.lead.tool_scope = LEAD
        self.slots = asyncio.Semaphore(min(2, self.runtime.settings.max_concurrency))

    async def phase(self, role: str, status: str, **details: Any) -> None:
        await self.runtime.events.publish(
            RuntimeEvent(
                "team_phase", self.lead.session_id, {"role": role, "status": status, **details}
            )
        )

    async def investigate(self, role: str, extra: dict | None = None) -> dict[str, Any]:
        token = active_role.set(role)
        try:
            async with self.slots, asyncio.timeout(120):
                child = self.runtime.session(actor=role, restricted=True)
                child.read_only = child.specialist = True
                child.tool_scope = READERS
                if self.lead.progress:
                    child.progress = Progress()
                child.turn_limit = min(6, child.turn_limit)
                await self.phase(
                    role, "running", member=child.session_id, focus=(extra or {}).get("focus", "")
                )
                request = (
                    ROLES[role]
                    + "\n输入资料：\n"
                    + json.dumps({**self.request, **(extra or {})}, ensure_ascii=False)
                )
                result = await child.submit(request)
                if (
                    result.status not in {"return", "achieved"}
                    or not result.text.strip()
                    or not child.read_paths
                ):
                    raise ValueError("没有得到带文件依据的结论")
                files = sorted(child.read_paths)[:10]
                verdict = "done"
                text = result.text[:2400]
                if role == "verifier":
                    review = json.loads(result.text)
                    if (
                        not isinstance(review, dict)
                        or review.get("verdict") not in ("pass", "needs_review")
                        or not isinstance(review.get("reason"), str)
                        or not review["reason"].strip()
                    ):
                        raise ValueError("复核结论格式无效")
                    verdict = review["verdict"]
                    text = review["reason"][:1200]
                    changed = set((extra or {}).get("changed_files", []))
                    if changed and not changed.intersection(child.read_paths):
                        verdict, text = "needs_review", "未直接读取变更文件，需要人工核对。"
                    if (
                        self.lead.route
                        and "verify" in self.lead.route.steps
                        and not self.lead.command_results
                    ):
                        verdict, text = "needs_review", "任务要求执行验证，但没有实际命令结果。"
                    if (
                        self.lead.command_results
                        and self.lead.command_results[-1] != "[exit_code=0]"
                    ):
                        verdict, text = (
                            "needs_review",
                            "最后一条命令缺少成功退出证据，请核对执行记录。",
                        )
                    progress = self.lead.progress
                    if progress:
                        if progress.modified and not progress.modified.intersection(
                            child.read_paths
                        ):
                            verdict, text = "needs_review", "未核对本轮直接修改的文件。"
                        if self.parallel_files and not set(self.parallel_files).issubset(
                            child.read_paths
                        ):
                            verdict, text = "needs_review", "需要逐一核对两个并行修改的文件"
                        issue = progress.verification_issue(
                            bool(self.lead.route and "verify" in self.lead.route.steps)
                        )
                        if issue:
                            verdict, text = "needs_review", issue
                await self.phase(
                    role, verdict, files=files, turns=result.turns, tokens=result.tokens
                )
                return {"role": role, "files": files, "report": text, "status": verdict}
        except asyncio.CancelledError:
            await self.phase(role, "cancelled")
            raise
        except Exception as error:
            await self.phase(role, "failed", failure=type(error).__name__)
            raise
        finally:
            active_role.reset(token)

    async def prepare(self) -> None:
        try:
            async with asyncio.TaskGroup() as group:
                branches = [
                    group.create_task(self.investigate(role)) for role in ("explorer", "tester")
                ]
        except ExceptionGroup as error:
            raise ValueError("团队调查未完成，主执行者尚未开始。请检查成员事件。") from error
        self.lead.team_brief = "只读调查报告（仅供核对）：\n" + json.dumps(
            [branch.result() for branch in branches], ensure_ascii=False
        )
        await self.phase("lead", "running")

    async def verify(self, summary: str, files: list[str]) -> tuple[bool, str]:
        self.verification_error = False
        try:
            report = await self.investigate(
                "verifier",
                {
                    **({"investigations": self.board} if self.board else {}),
                    "lead_summary": summary[:4000],
                    "changed_files": files[:100],
                    **(
                        {
                            "required_reads": list(self.parallel_files),
                            "requirement": "必须读取两个修改文件",
                        }
                        if self.parallel_files
                        else {}
                    ),
                    "command_exits": self.lead.command_results[-20:],
                },
            )
        except Exception:
            self.verification_error = True
            return False, "独立复核未完成，已保留主执行者的输出和工作区。"
        return report["status"] == "pass", report["report"]
