"""Derive reviewable, non-executable playbooks from project-scoped execution evidence."""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from s18_coding_agent.planning.adaptive import FOCUS

from .models import Event, Run, Session


def recipe(episode: dict) -> dict[str, Any] | None:
    runner = episode.get("runner")
    stages = episode.get("stages", [])
    if (
        runner not in {"pytest", "js-test", "go-test"}
        or not episode.get("eligible")
        or not stages
        or not all(layer and all(item in FOCUS for item in layer) for layer in stages)
    ):
        return None
    intent = episode["intent"]
    if intent != "execution":
        return None
    stages = [sorted(layer) for layer in stages]
    encoded = json.dumps([intent, runner, stages], sort_keys=True)
    name = "learned-" + hashlib.sha256(encoded.encode()).hexdigest()[:12]
    body = ["仅供同项目改码任务参考。先确认当前需求和授权范围。"]
    for i, layer in enumerate(stages, 1):
        body.append(f"{i}. " + "，同时".join(FOCUS[item][1] for item in layer) + "。")
    body.append(f"按调查结果最小化修改，申请批准后使用 {runner} 验证。")
    body.append("核查退出状态并重新阅读改动文件，缺少证据时转人工确认。")
    return {
        "name": name,
        "intent": intent,
        "runner": runner,
        "stages": stages,
        "description": f"修改代码并运行测试 · {runner} · 已复核的项目流程",
        "body": "\n".join(body),
    }


async def library(db: AsyncSession, project_id: str, demo: bool) -> tuple[list[dict], list[dict]]:
    rows = await db.execute(
        select(Event.name, Event.data, Run.status, Run.session_id, Run.id)
        .join(Run, Event.run_id == Run.id)
        .join(Session, Session.id == Run.session_id)
        .where(Session.project_id == project_id, Event.name.in_(("experience", "skill_decision")))
        .order_by(Event.id.desc())
    )
    decisions: dict[str, str] = {}
    drafts: dict[str, dict] = {}
    sessions: dict[str, set[str]] = {}
    examples = []
    for kind, item, status, session_id, run_id in rows:
        if item.get("demo") != demo:
            continue
        if kind == "skill_decision":
            decisions.setdefault(item["name"], item["status"])
        elif status in {"succeeded", "incomplete", "failed"}:
            examples.append({**item, "outcome": status})
            if status != "succeeded" or not (draft := recipe(item)):
                continue
            name = draft["name"]
            if session_id in sessions.setdefault(name, set()):
                continue
            sessions[name].add(session_id)
            value = drafts.setdefault(name, {**draft, "evidence": []})
            if len(value["evidence"]) < 5:
                value["evidence"].append(run_id)
    result = []
    for name, value in drafts.items():
        n = len(sessions[name])
        if n >= 2:
            result.append({**value, "count": n, "status": decisions.get(name, "pending")})
    return result, examples


def similar_episodes(examples: list[dict], intent: str, steps: list[str]) -> list[dict]:
    """Only bounded, structured evidence is reusable across sessions."""
    recent = [e for e in examples if e.get("intent") == intent][:15]
    recent.sort(key=lambda e: e.get("steps") != steps)
    return [
        {key: e[key] for key in ("stages", "runner", "failure", "replanned", "outcome") if key in e}
        for e in recent[:3]
    ]


def recall(examples: list[dict], intent: str) -> dict:
    matches = [row for row in examples if row["intent"] == intent][:15]
    outcomes = Counter(r["outcome"] for r in matches)
    causes = Counter(r["failure"] for r in matches if r.get("failure"))
    return {"outcomes": dict(outcomes), "obstacles": dict(causes)}
