"""Small offline term/context embeddings built from paired bilingual examples."""

import math
import re
from collections import Counter
from functools import lru_cache

# One dimension per bilingual context. No user text is added to the vocabulary.
_CONTEXTS = {
    "analysis": (
        "带我读懂项目入口 模块职责 架构概览 walk me through project architecture overview",
        "讲讲核心逻辑 工作原理 数据流 内部机制 describe internals data flow",
        "调用链 调用关系 函数依赖 从入口到出口 trace call graph dependencies",
        "读一下源码 带我过一遍 实现细节 source code walkthrough",
        "总结接口用途 配置含义 功能说明 summarize behavior purpose",
        "对比两种实现 差异 优缺点 compare implementations differences",
    ),
    "diagnosis": (
        "服务启动崩溃 进程闪退 堆栈异常 crash traceback stack trace",
        "偶发超时 请求卡住 接口变慢 性能瓶颈 timeout latency bottleneck",
        "内存泄漏 持续上涨 资源耗尽 memory leak exhaustion",
        "单测失败 回归报错 断言不通过 failing tests assertion error",
        "并发死锁 偶发阻塞 线程卡死 race condition deadlock hangs",
        "排错 故障 根因 原因 排障 复现 troubleshoot root cause failure",
    ),
    "plan": (
        "列个清单 验收步骤 实施清单 checklist milestones",
        "拆解需求 任务拆分 里程碑 迭代顺序 break down tasks roadmap",
        "技术选型 架构设计 权衡替代方案 design options tradeoffs",
        "可行性评估 风险评估 影响范围 assess risks feasibility",
        "迁移路线 演进路径 改造路线图 migration strategy rollout",
        "给个思路 大纲 草案 建议 提案 outline proposal recommendations",
    ),
}


def terms(text: str) -> set[str]:
    words: set[str] = set()
    for token in re.findall(r"[a-z][a-z0-9]+|[\u3400-\u9fff]+", text.casefold()):
        if token.isascii():
            words.add(token)
        else:
            words.update(token[i : i + 2] for i in range(len(token) - 1))
    return words


def _unit(vector: list[float]) -> list[float]:
    length = math.sqrt(sum(x * x for x in vector)) or 1
    return [x / length for x in vector]


@lru_cache(maxsize=1)
def _index() -> tuple[dict[str, list[float]], dict[str, list[float]]]:
    docs = [(label, terms(row)) for label, rows in _CONTEXTS.items() for row in rows]
    counts = Counter(t for _, row in docs for t in row)
    total = sum(counts.values())
    # Positive pointwise mutual information, using binary document occurrences.
    vectors = {
        t: [max(0.0, math.log(total / (df * len(row)))) if t in row else 0.0 for _, row in docs]
        for t, df in counts.items()
    }
    centers = {label: _unit([float(tag == label) for tag, _ in docs]) for label in _CONTEXTS}
    return vectors, centers


def embed(text: str) -> tuple[list[float], int]:
    """Return a unit vector and number of known terms for the local domain vocabulary."""
    vectors, centers = _index()
    rows = [vectors[t] for t in sorted(terms(text)) if t in vectors]
    if not rows:
        return [0.0] * len(next(iter(centers.values()))), 0
    return _unit([sum(xs) for xs in zip(*rows, strict=True)]), len(rows)


def nearest(text: str) -> tuple[str, float, float]:
    """Cosine to centroid and top-two margin. Unknown or tied inputs abstain."""
    _, centers = _index()
    query, hits = embed(text)
    ranked = sorted(
        (
            (sum(x * y for x, y in zip(query, c, strict=True)), label)
            for label, c in centers.items()
        ),
        reverse=True,
    )
    (score, label), (second, _) = ranked[:2]
    margin = score - second
    if score < 0.38 or margin < 0.15 or hits < 2:
        label = ""
    return label, round(score, 3), round(margin, 3)
