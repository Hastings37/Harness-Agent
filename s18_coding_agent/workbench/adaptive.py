"""Execute and learn from a bounded, independently verified team run."""

from __future__ import annotations

import asyncio
from pathlib import Path

from s18_coding_agent.collaboration.crew import TeamRun
from s18_coding_agent.planning.adaptive import investigate_plan, plan_for
from s18_coding_agent.planning.progress import Progress

from .experience import library, recall, similar_episodes
from .git import snapshot
from .parallel import Approve, parallel_edit
from .provider import MeteredProvider
from .repository import Repository


async def adaptive_run(
    team: TeamRun,
    run: dict,
    project_id: str,
    workspace: Path,
    prompt: str,
    repo: Repository,
    demo: bool,
    approve: Approve | None = None,
) -> tuple[str, str, str]:
    lead = team.lead
    assert lead.route is not None
    intent = lead.route.intent
    guides, episodes = [], []
    if lead.project_memory:
        async with repo.db.sessions() as db:
            guides, episodes = await library(db, project_id, demo)
    history = recall(episodes, intent)
    history["cases"] = similar_episodes(episodes, intent, list(lead.route.steps))
    names = []
    approved = []
    for guide in guides:
        if guide["status"] != "approved" or guide["intent"] != intent:
            continue
        if guide["name"] in team.runtime.skills.catalog:
            continue
        team.runtime.skills.add_approved(guide["name"], guide["description"], guide["body"])
        names.append(guide["name"])
        approved.append({"stages": guide["stages"], "runner": guide["runner"]})
        if len(names) >= 2:
            break
    history["approved"] = approved
    if names:
        lead.skill_names = (*names, *lead.skill_names)
    await repo.emit(
        run["id"],
        "experience_recalled",
        {
            **history,
            "skills": names,
            "scope": "project" if lead.project_memory else "session",
            "working": len(lead.messages),
        },
    )
    failure = None
    replanned = False
    reason = ""
    summary = ""
    status = "incomplete"
    stages: list[list[str]] = []
    files: list[str] = []
    progress = Progress()
    lead.progress = progress
    approved_diff = None
    for revision in range(2):
        plan = await plan_for(team, history, failure)
        await repo.emit(run["id"], "adaptive_plan", {"revision": revision, **plan.view()})
        if not plan.jobs:
            break
        stages = [[job.focus for job in layer] for layer in plan.layers()]
        await investigate_plan(team, plan, revision, failure)
        if team.parallel_files:
            if not approve or revision or lead.read_only or lead.route.intent != "execution":
                raise ValueError("不允许在此任务中应用并行提案")
            if not await parallel_edit(team, workspace, approve):
                return "incomplete", "两份候选补丁均未应用。", "用户未批准合并"
            approved_diff = await snapshot(workspace)
            progress.modified.update(team.parallel_files)
            lead.tool_scope = frozenset(
                {"read_file", "grep", "glob", "git_status", "git_diff", "bash"}
            )
            await repo.emit(run["id"], "parallel_applied", {"files": list(team.parallel_files)})
            prompt += (
                "\n两份编辑已由用户批准并合入工作区。"
                "请只读取变更文件，执行项目测试并汇报结果，禁止再修改。"
                "按项目选择 python -m pytest -q、npm test、pnpm test、yarn test 或 go test ./...。"
            )
        if revision:
            replanned = True
            if isinstance(team.runtime.provider, MeteredProvider):
                team.runtime.provider.repair = True
            # Preserve the original goal and authority, never replay the previous tool calls.
            prompt = (
                "复核未通过。先核查当前工作区与上一轮工具证据，仅修正已确认的缺口。"
                "不要重复已生效的操作，不得改变验收要求。\n原任务：\n" + prompt
            )
            if run["goal"]:
                lead.goal.set(run["goal"])
        before = len(lead.command_results)
        try:
            result = await lead.submit(prompt)
            while result.status == "deferred":
                await team.runtime.wakeup.wait()
                result = await lead.continue_with_events()
        except BaseException as exc:
            await team.phase(
                "lead", "cancelled" if isinstance(exc, asyncio.CancelledError) else "failed"
            )
            raise
        summary = result.text
        ok = result.status in {"return", "achieved"}
        await team.phase("lead", "done" if ok else "failed", tokens=result.tokens)
        if not ok:
            status = "incomplete" if result.status == "limit" else "failed"
            reason = (
                "denied"
                if progress.denied
                else "unknown"
                if progress.unknown
                else "loop"
                if progress.blocks >= 2
                else "lead"
            )
            summary += "\n\n" + result.reason
            break
        result_diff, files = await snapshot(workspace)
        if approved_diff is not None and (result_diff, files) != approved_diff:
            reason = "drift"
            summary += "\n\n审批后出现额外改动，请人工核实。"
            break
        passed, note = await team.verify(summary, files)
        summary += "\n\n### 独立复核\n" + note
        if passed:
            status = "succeeded"
            break
        reason = (
            "invalid"
            if team.verification_error
            else "test"
            if not all(progress.checks.values())
            else "evidence"
            if progress.needs_retest or ("verify" in lead.route.steps and not progress.checks)
            else "review"
        )
        if (
            revision
            or team.parallel_files
            or reason == "invalid"
            or progress.blocks
            or (not files and lead.route.intent == "verify")
        ):
            break
        failure = {
            "reason": reason,
            "note": note[:800],
            "previous": stages,
            "exit_status": lead.command_results[before:][-6:],
        }
        await repo.emit(run["id"], "reflection", {"reason": reason, "revision": 1})

    runner = next((name for name, passed in progress.checks.items() if passed), "")
    eligible = bool(
        status == "succeeded"
        and runner
        and progress.modified.intersection(files)
        and stages
        and not progress.denied
        and not progress.unknown
        and not progress.blocks
        and all(progress.checks.values())
    )
    await repo.emit(
        run["id"],
        "memory_layers",
        {
            "facts": lead.recall_count,
            "episodes": sum(history["outcomes"].values()),
            "procedures": len(names),
            "working": len(lead.messages),
            "scope": "project" if lead.project_memory else "session",
        },
    )
    if lead.project_memory:
        await repo.emit(
            run["id"],
            "experience",
            {
                "demo": demo,
                "intent": intent,
                "steps": list(lead.route.steps),
                "stages": stages,
                "runner": runner,
                "failure": reason,
                "eligible": eligible,
                "replanned": replanned,
            },
        )
        if status == "succeeded":
            added = await team.runtime.memory.extract_after_turn(
                [{"role": "user", "content": run["prompt"]}]
            )
            await repo.emit(run["id"], "memory_updated", {"added": added})
    return (
        status,
        summary,
        ("" if status == "succeeded" else "未通过验收，现场已保留，请核查执行记录"),
    )
