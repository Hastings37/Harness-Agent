"""Local, deterministic task routing. Only the user's request can opt into edits."""

import re
import unicodedata
from dataclasses import dataclass
from typing import Literal

Mode = Literal["read", "code", "review"]


@dataclass(frozen=True)
class Intent:
    intent: str
    mode: Mode
    reason: str


# Ignore examples, quoted commands and pasted code as sources of write intent.
_QUOTED = re.compile(
    r'```.*?(?:```|\Z)|`[^`\n]*`|“[^”\n]*”|"[^"\n]*"|「[^」\n]*」|^[ \t]*>[^\n]*',
    re.DOTALL | re.MULTILINE,
)
_READ_ONLY = re.compile(
    r"只读|只(?:需要?|要)?(?:看|分析|读|解释|讲|给|提供|输出|定位|检查|讨论|审查)|"
    r"(?:不(?:要|用|必|许|允许|需要)?|别|禁止|无需|勿)[^,。.!?\n]{0,10}"
    r"(?:改|写|动|删|执行|运行|实现|修复|操作|重构|创建|新增|添加|落地)|"
    r"\b(?:read[- ]only|no (?:code )?(?:changes?|edits?|writes?)|"
    r"without (?:changing|modifying|editing|writing)|do not|don['’]t|never|dry[- ]run)\b"
)
_PLAN = re.compile(
    r"(?:给|制定|写|出|列|设计|提供|讨论|生成|规划).{0,24}(?:方案|思路|计划|步骤|建议)|"
    r"先规划|^规划|(?:修改|优化|修复|重构)(?:建议|方案|思路|计划|步骤)|"
    r"^plan\b|\b(?:propose|suggest|outline|draft a plan|plan only)\b"
)
_QUESTION = re.compile(
    r"为什么|怎么|如何|是否|有没有|能否|什么|哪里|哪儿|吗[?。! ]*$|哪[个些]|"
    r"\b(?:how|why|where|what|should|would|could|can)\b"
)
_REVIEW = re.compile(
    r"审查|评审|审阅|走查|\breview\b|(?:检查|看看|看下).{0,12}(?:diff|改动|变更|补丁)"
)
_DIFF = re.compile(r"变更|改动|更改|补丁|未提交|暂存|本次修改|这次修改|\b(?:diff|changes?|patch)\b")
# Only imperative clauses count. "解释如何修改" and "explain the fix" stay read-only.
_COMMAND = re.compile(
    r"(?:^|[,。!;\n]|然后|并且|并|再|接着|\band\b|\bthen\b)\s*"
    r"(?:(?:请|麻烦|帮我|帮忙|给我|直接|先|尝试|继续|现在|需要你|顺便|同时|只|进一步|"
    r"please\b|then\b|and\b)\s*){0,6}"
    r"(?:(?:把|将)[^,。!;\n]{1,48}?(?:改为|改成|换成|改到|替换|修改|移到|删除|更新)|"
    r"修复|修好|修正|修改|改写|改造|改成|优化|实现(?!原理|方式|细节|逻辑)|新增|新建|创建|添加|增加|加入|"
    r"重构|删除|移除|更新|编写|补充|补齐|替换|调整|写入|写一个|加一个|完成修改|改一下|改下|"
    r"跑(?:一下|一遍|下)?(?:单元)?测试|(?:执行|运行|跑)\s*(?:测试|pytest|命令)|"
    r"(?:fix|modify|edit|update|implement|add|create|remove|delete|rewrite|refactor|"
    r"rename|replace|optimize|write|run tests?|run pytest)\b)"
)
_ANALYZE = re.compile(
    r"解释|介绍|分析|定位|梳理|查看|查找|理解|排查|检查|看看|读懂|"
    r"\b(?:read|explain|describe|find|inspect|analyze|debug|show)\b"
)


def classify_intent(prompt: str, goal: str = "") -> Intent:
    """Use goal constraints to narrow access, never to grant write access."""
    text = unicodedata.normalize("NFKC", prompt).strip().casefold()
    constraints = text + "\n" + unicodedata.normalize("NFKC", goal).casefold()
    text = _QUOTED.sub(" ", text).strip()
    polite = re.match(r"^(?:你可以帮我|能不能帮我|可以帮我|(?:can|could|would) you\b)\s*", text)
    if polite:
        text = text[polite.end() :].rstrip("?").removesuffix("吗")
    if _PLAN.search(text):
        return Intent("plan", "read", "先给出方案与验证步骤，不修改文件")
    if _QUESTION.search(text) or text.endswith("?"):
        return Intent("analysis", "read", "先回答问题，不自动执行修改")

    review = _REVIEW.search(text) and _DIFF.search(text)
    command = _COMMAND.search(text)
    if review and not command and not re.search(r"(?:不要|别|不用|不需要)(?:审查|评审)", text):
        return Intent("review", "review", "审查当前工作区差异，需要本会话已有变更")
    if _READ_ONLY.search(constraints):
        return Intent("analysis", "read", "有只读或禁止操作的要求，仅分析仓库")
    if review and command:
        return Intent("mixed", "read", "同时涉及审查和改动，请拆成两个任务或手动选择模式")
    if command:
        return Intent("execution", "code", "检测到执行请求，可修改工作区，Shell 仍需审批")
    if _ANALYZE.search(text) or _REVIEW.search(text):
        return Intent("analysis", "read", "按代码阅读或问题排查处理")
    return Intent("unclear", "read", "未识别到明确操作，默认只读，可手动切换")
