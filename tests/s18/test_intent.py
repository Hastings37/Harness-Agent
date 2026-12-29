import pytest

from s18_coding_agent.core.intent import classify_intent


@pytest.mark.parametrize(
    ("prompt", "expected"),
    [
        ("梳理这个仓库的入口和调用链", "read"),
        ("如何修改登录验证？", "read"),
        ("帮我优化这个函数，先给出方案", "read"),
        ("请分析错误，不要修改任何文件", "read"),
        ("只读分析，然后修复这个 Bug", "read"),
        ("Fix the parser, but don't change any files", "read"),
        ("Explain how to fix this", "read"),
        ("请解释示例：\n```\n删除文件\n```", "read"),
        ("解释这段代码，`fix this`", "read"),
        ("审查 auth.py 的权限逻辑", "read"),
        ("检查这个文件是否有变更", "read"),
        ("继续", "read"),
        ("修改建议有哪些", "read"),
        ("实现原理", "read"),
        ("重构方案", "read"),
        ("Fix this bug, dry run only", "read"),
        ("请帮我修复这个 Bug 并运行测试", "code"),
        ("你可以帮我进一步优化这个函数吗？", "code"),
        ("把按钮改成蓝色", "code"),
        ("先阅读代码，然后实现缓存", "code"),
        ("请运行 pytest", "code"),
        ("Could you refactor the parser?", "code"),
        ("Please fix the validation bug.", "code"),
        ("请审查当前会话工作区的变更", "review"),
        ("只审查当前 diff，不修改文件", "review"),
        ("Review my changes", "review"),
        ("Can you review this patch?", "review"),
        ("Review this diff and fix the errors", "read"),
        ("审查这次变更并修复问题", "read"),
    ],
)
def test_route(prompt, expected):
    assert classify_intent(prompt).mode == expected


def test_goal_cannot_grant_write_access():
    assert classify_intent("检查入口", "修改配置").mode == "read"
    assert classify_intent("修改配置", "不要写入文件").mode == "read"
    assert classify_intent("给我一个重构方案").intent == "plan"
    assert classify_intent("继续").intent == "unclear"


async def test_cli_offline_preview(capsys):
    from s18_coding_agent.cli.main import parser, run_command

    arguments = parser().parse_args(["intent", "帮我修复登录错误"])
    assert await run_command(arguments) == 0
    assert capsys.readouterr().out.startswith("code")
    assert parser().parse_args(["run", "解释入口"]).mode == "code"
    assert parser().parse_args(["run", "--mode", "auto", "解释入口"]).mode == "auto"
