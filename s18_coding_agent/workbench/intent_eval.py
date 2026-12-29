"""Compare the same prompts with the rules baseline and the layered router."""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import time
from collections import Counter
from typing import Any

from s18_coding_agent.core.intent import classify_intent
from s18_coding_agent.core.routing import refine_route, route_intent
from s18_coding_agent.providers.base import ModelProvider

# Hand-labelled regression cases, not production accuracy estimates.
CASES = {
    "analysis": (
        "用户登录之后为什么又跳回首页？",
        "只分析队列，不要改文件",
        "解释下面的例子：\n> 删除数据库",
        "先别操作，修改 app.py",
        "仅供讨论，修复循环依赖",
        "Walk me through the retry path",
        "调用关系和数据流",
        "导出任务偶发超时，进程也会卡住",
        "CI shows failing tests and an assertion error",
        "帮我定位子进程启动失败的原因",
        "打开看下订单接口",
        "Explain how to run pytest",
        "更新 token 的逻辑在哪里",
        "介绍一下 git diff 命令",
        "No changes, please fix the handler",
    ),
    "plan": (
        "列一下缓存失效时的处理方案",
        "给我一个重构建议，先不要实施",
        "Outline the steps for adding retries",
        "从 SQLite 到 PostgreSQL 的迁移路线图",
        "拆解需求并列出里程碑",
        "Assess feasibility and risks of replacing Redis",
    ),
    "execution": (
        "实现文件上传",
        "用两个子代理分别修复登录和登出",
        "请并行修复前端和后端的校验",
        "请使用子代理添加单测",
        "跑一下测试",
        "Run pytest -q",
        "把背景改成深蓝色",
        "先排查超时，再修复并运行测试",
        "Add input validation and run tests",
        "Please refactor the authentication handler",
    ),
    "review": (
        "审查工作区还未提交的代码",
        "Review the current patch",
        "看看暂存区改动",
        "只审查这个补丁，别改源码",
    ),
    "mixed": ("审查当前 diff 并修改错误", "Review changes and add missing checks"),
    "unclear": ("继续", "按之前的来", "hello", "???", "那个呢"),
}
# Extra language variants reserved for checking generalization after tuning.
CHECK = {
    "analysis": (
        "请教一下模块的职责划分",
        "只读查阅支付接口",
        "带我熟悉一下项目",
        "trace the call graph for auth",
        "本地服务频繁闪退，内存也在持续上涨",
        "给我讲讲这个函数的用途",
        "我想了解一下当前的部署架构",
        "这行报错是什么原因？",
    ),
    "plan": ("评估一下是否适合切换到异步架构", "请提供一个灰度发布计划", "上线的风险评估"),
    "execution": (
        "帮忙修正配置文件路径",
        "帮我把响应格式改成 JSON",
        "请给用户表加一列备注",
        "Use subagents to implement retries",
        "Run tests for the login module",
    ),
    "review": ("请评审暂存的变更", "Review my staged changes"),
    "mixed": ("审阅补丁并添加单测",),
    "unclear": ("接着上回的",),
}
# Compare both versions on the six original intent labels.
COARSE = {
    "diagnosis": "analysis",
    "verify": "execution",
    "followup": "unclear",
    "clarify": "unclear",
}


async def evaluate(
    *,
    baseline: bool = False,
    cases: dict[str, tuple[str, ...]] = CASES,
    provider: ModelProvider | None = None,
    model: str = "",
    rates: list[float] | None = None,
) -> dict[str, Any]:
    errors = []
    times = []
    paths: Counter[str] = Counter()
    usage: Counter[str] = Counter()
    incorrect_modes = false_code = read_cases = candidates = calls = failures = 0
    for expected, prompts in cases.items():
        mode = {"execution": "code", "review": "review"}.get(expected, "read")
        for prompt in prompts:
            start = time.perf_counter()
            if baseline:
                decision = classify_intent(prompt)
                paths["rules"] += 1
            else:
                route = route_intent(prompt)
                candidates += int(route.refine)
                if provider is not None and route.refine:
                    calls += 1
                    route, stats = await refine_route(route, prompt, "", provider, model)
                    failures += int("failure" in stats)
                    for k in ("input_tokens", "output_tokens", "cached_input_tokens"):
                        usage[k] += stats.get(k, 0)
                paths[route.source] += 1
                decision = route
            times.append((time.perf_counter() - start) * 1000)
            actual = COARSE.get(decision.intent, decision.intent)
            incorrect_modes += mode != decision.mode
            read_cases += mode == "read"
            false_code += mode == "read" and decision.mode == "code"
            if expected != actual:
                errors.append({"prompt": prompt, "expected": expected, "actual": actual})
    n = len(times)
    times.sort()
    cost = 0.0 if not calls else None
    if rates and not failures:
        price, cache_price, out_price = rates
        cached = usage["cached_input_tokens"]
        cost = (
            (usage["input_tokens"] - cached) * price
            + cached * cache_price
            + usage["output_tokens"] * out_price
        ) / 1_000_000
    return {
        "n": n,
        "intent_accuracy": round(1 - len(errors) / n, 4),
        "mode_error_rate": round(incorrect_modes / n, 4),
        "read_to_code": false_code,
        "read_cases": read_cases,
        "p50_ms": round(times[math.ceil(n * 0.5) - 1], 3),
        "p95_ms": round(times[math.ceil(n * 0.95) - 1], 3),
        "paths": dict(paths),
        "refinement_candidates": candidates,
        "model_calls": calls,
        "model_failures": failures,
        "input_tokens": usage["input_tokens"],
        "cached_input_tokens": usage["cached_input_tokens"],
        "output_tokens": usage["output_tokens"],
        "estimated_cost": cost,
        "errors": errors,
    }


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--live", action="store_true", help="使用已配置的评估模型，可能产生费用")
    parser.add_argument("--rates", nargs=3, type=float, help="每百万未缓存输入、缓存输入、输出单价")
    args = parser.parse_args()
    results = {"v1": await evaluate(baseline=True), "v2_local": await evaluate()}
    results["check_v1"] = await evaluate(baseline=True, cases=CHECK)
    results["check_v2_local"] = await evaluate(cases=CHECK)
    if args.live:
        from s18_coding_agent.providers.deepseek import DeepSeekProvider

        from .config import WorkbenchSettings

        settings = WorkbenchSettings.from_env()
        if not settings.api_key:
            raise ValueError("需要 Worker 模型配置")
        provider = DeepSeekProvider(
            api_key=settings.api_key, base_url=settings.base_url, thinking=settings.thinking
        )
        try:
            results["v2_live"] = await evaluate(
                provider=provider, model=settings.evaluator_model, rates=args.rates
            )
        finally:
            await provider.close()
    print(json.dumps(results, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
