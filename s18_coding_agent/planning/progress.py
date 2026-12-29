"""Bounded traces for repeated calls and actual command evidence."""

from __future__ import annotations

import hashlib
import json
import re
import shlex
from collections import deque
from pathlib import Path
from typing import Any


def check_kind(command: str) -> str:
    """Recognize simple test runner invocations for learning, never for authorization."""
    if re.search(r"[;&|<>$\x60\n\r]", command):
        return ""
    try:
        argv = shlex.split(command)
    except ValueError:
        return ""
    if not argv or set(argv) & {
        "--collect-only",
        "--co",
        "--help",
        "-h",
        "--version",
        "-V",
        "--listTests",
        "--dry-run",
    }:
        return ""
    if argv[:2] in (["python", "-m"], ["python3", "-m"]):
        argv = argv[2:]
    if argv[:1] == ["pytest"]:
        return "pytest"
    if argv[:2] in (["npm", "test"], ["pnpm", "test"], ["yarn", "test"]):
        return "js-test"
    if argv[:2] == ["go", "test"]:
        return "go-test"
    return ""


class Progress:
    def __init__(self) -> None:
        self.window: deque[tuple[str, str]] = deque(maxlen=8)
        self.blocks = 0
        self.denied = False
        self.unknown = False
        self.checks: dict[str, bool] = {}
        self.modified: set[str] = set()
        self.required_checks: set[str] = set()

    @property
    def needs_retest(self) -> bool:
        return any(not self.checks.get(runner) for runner in self.required_checks)

    @property
    def stop_reason(self) -> str:
        if self.denied:
            return "操作被拒绝，已停止本次执行"
        if self.unknown:
            return "命令结果未知，已停止执行，请核查现场"
        if self.blocks >= 2:
            return "重复调用仍无进展，已停止执行"
        return ""

    def verification_issue(self, required: bool) -> str:
        if self.stop_reason:
            return self.stop_reason
        if any(not ok for ok in self.checks.values()):
            return "测试失败或没有有效的通过记录，请核对命令输出"
        if self.needs_retest:
            return "测试完成后工作区可能已经变化，请重新验证最新代码"
        if required and not self.checks:
            return "缺少可识别的测试结果，请检查测试命令与输出"
        return ""

    def signature(self, name: str, args: dict[str, Any]) -> str:
        return hashlib.sha256(
            json.dumps([name, args], sort_keys=True, ensure_ascii=False).encode()
        ).hexdigest()

    def repeats(self, signature: str) -> bool:
        trace = list(self.window)
        for size in range(1, 5):
            if (
                len(trace) >= 2 * size
                and trace[-size:] == trace[-2 * size : -size]
                and trace[-size][0] == signature
            ):
                self.blocks += 1
                return True
        return False

    def observe(self, name: str, args: dict[str, Any], output: str) -> None:
        self.window.append(
            (self.signature(name, args), hashlib.sha256(output.encode()).hexdigest())
        )
        if output.startswith(("Permission denied:", "Hook blocked:")):
            self.denied = True
            return
        if name in {"write_file", "edit_file"} and not output.startswith("Error:"):
            self.modified.add(str(Path(args.get("path", ""))))
            self.checks.clear()  # Evidence before a later edit cannot validate the new state.
        if name == "bash":
            status = output.rsplit("\n", 1)[-1]
            if not re.fullmatch(r"\[exit_code=\d+\]", status):
                self.unknown = True
            runner = check_kind(str(args.get("command", "")))
            if not runner:
                # A shell command may also write files. Its effects are not known here.
                self.checks.clear()
            else:
                self.required_checks.add(runner)
                success = status == "[exit_code=0]"
                if runner == "pytest":
                    success = success and bool(re.search(r"\b[1-9]\d* passed\b", output))
                self.checks[runner] = success
