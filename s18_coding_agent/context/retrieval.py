"""Project-local hybrid recall. No external models or cross-project index."""

from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from typing import Any

from s18_coding_agent.core.semantic import embed

_PREFER = {
    "diagnosis": "feedback",
    "plan": "project",
    "verify": "feedback",
    "execution": "project",
    "analysis": "reference",
}


def _words(text: str) -> Counter[str]:
    tokens = Counter(re.findall(r"[a-z0-9_]{3,}", text.casefold()))
    for chunk in re.findall(r"[\u4e00-\u9fff]{2,}", text):
        for width in range(2, min(4, len(chunk)) + 1):
            tokens.update(chunk[i : i + width] for i in range(len(chunk) - width + 1))
    return tokens


def rank_memories(
    records: list[dict[str, Any]], query: str, *, intent: str = "", limit: int = 5
) -> list[dict[str, Any]]:
    if not records or not query.strip() or limit <= 0:
        return []
    # Keep deterministic order for tied scores. Original word counts are bounded by BM25.
    texts = [str(row["search_text"])[:6000] for row in records]
    docs = [_words(text) for text in texts]
    df = Counter(word for doc in docs for word in doc)
    average = sum(doc.total() for doc in docs) / len(docs) or 1
    tokens = _words(query)
    vector, known = embed(query)
    sparse: dict[int, float] = {}
    semantic: dict[int, float] = {}
    for idx, doc in enumerate(docs):
        norm = 1.2 * (0.25 + 0.75 * doc.total() / average)
        score = 0.0
        for word in tokens.keys() & doc.keys():
            rarity = math.log(1 + (len(docs) - df[word] + 0.5) / (df[word] + 0.5))
            score += rarity * (2.2 * doc[word]) / (norm + doc[word])
        if score:
            sparse[idx] = score
        if known >= 2:
            item, hits = embed(texts[idx])
            sim = sum(a * b for a, b in zip(item, vector, strict=True))
            if hits >= 2 and sim >= 0.62:
                semantic[idx] = sim

    scores: dict[int, float] = defaultdict(float)
    for channel, weight in ((sparse, 1.0), (semantic, 0.85)):
        ranked = sorted(channel, key=lambda i: (-channel[i], records[i]["id"]))
        for rank, idx in enumerate(ranked[: max(20, limit * 4)], 1):
            scores[idx] += weight / (60 + rank)
    for idx in scores:
        if records[idx]["kind"] == _PREFER.get(intent):
            scores[idx] *= 1.025
    ordered = sorted(scores, key=lambda i: (-scores[i], records[i]["id"]))
    return [records[idx] for idx in ordered[:limit]]
