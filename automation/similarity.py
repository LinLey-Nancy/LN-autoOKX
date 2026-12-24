# -*- coding: utf-8 -*-
"""纯 Python 反雷同 / 防机器人检查（零第三方依赖）。

- 正文 3-gram Jaccard 相似度（归一化时去掉标签、免责声明与空白/标点）
- 首句钩子相似度（2-gram Jaccard）
- 与最近 N 篇（默认 20）比对，返回
  ``{max_similarity, matched_post_id, matched_snippet, max_hook_similarity, warn, blocked}``
- 默认阈值：Jaccard ≥ 0.45 为 block，≥ 0.30 为 warn；首句 ≥ 0.65 为 warn；
  阈值均可用关键字参数覆盖。
"""

from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

DEFAULT_BLOCK_THRESHOLD = 0.45
DEFAULT_WARN_THRESHOLD = 0.30
DEFAULT_HOOK_THRESHOLD = 0.65
DEFAULT_NGRAM = 3
DEFAULT_HOOK_NGRAM = 2
DEFAULT_RECENT_LIMIT = 20

_TAG_RE = re.compile(r"(?:\$[A-Za-z][A-Za-z0-9]{1,11}|#[^\s#]+)")
# 免责声明整句（「⚠️ 个人观点，不构成投资建议，盈亏自负。」等）
_DISCLAIMER_RE = re.compile(
    r"[^\n。！？!?]*(?:不构成投资建议|盈亏自负)[^\n。！？!?]*[。！？!?]?"
)
_COLUMN_TAG_RE = re.compile(r"【[^】]{1,24}】")
_SENTENCE_SPLIT_RE = re.compile(r"[。！？!?\n\r]")


def normalize_text(text: Any) -> str:
    """归一化正文：去掉免责声明、$/# 标签、栏目标签、空白与标点符号。"""
    s = str(text or "")
    s = _DISCLAIMER_RE.sub("", s)
    s = _COLUMN_TAG_RE.sub("", s)
    s = _TAG_RE.sub("", s)
    s = s.lower()
    # 去掉空白、标点、符号（保留中英文与数字）
    s = re.sub(r"[\W_]+", "", s)
    return s


def char_ngrams(text: Any, n: int = DEFAULT_NGRAM, *, normalize: bool = False) -> Set[str]:
    """生成字符 n-gram 集合；normalize=True 时先做 normalize_text。"""
    s = normalize_text(text) if normalize else str(text or "")
    try:
        n_int = int(n)
    except (TypeError, ValueError):
        n_int = DEFAULT_NGRAM
    if n_int <= 0 or not s:
        return set()
    if len(s) <= n_int:
        return {s}
    return {s[i:i + n_int] for i in range(len(s) - n_int + 1)}


def jaccard_sets(a: Iterable[str], b: Iterable[str]) -> float:
    """两个集合的 Jaccard 相似度；任一为空返回 0.0。"""
    sa = set(a or [])
    sb = set(b or [])
    if not sa or not sb:
        return 0.0
    union = sa | sb
    if not union:
        return 0.0
    return len(sa & sb) / len(union)


def jaccard_similarity(a_text: Any, b_text: Any, n: int = DEFAULT_NGRAM) -> float:
    """归一化后按字符 n-gram 计算 Jaccard 相似度。"""
    na = normalize_text(a_text)
    nb = normalize_text(b_text)
    if not na or not nb:
        return 0.0
    return jaccard_sets(char_ngrams(na, n), char_ngrams(nb, n))


def extract_hook(text: Any, max_len: int = 80) -> str:
    """提取首句钩子：跳过空行与栏目标签，取第一句（最多 max_len 字）。"""
    raw = str(text or "").strip()
    if not raw:
        return ""
    for line in raw.splitlines():
        ln = line.strip()
        if not ln:
            continue
        if re.fullmatch(r"【[^】]{1,24}】", ln):
            continue
        ln = re.sub(r"^【[^】]{1,24}】\s*", "", ln)
        ln = _TAG_RE.sub("", ln).strip()
        if not ln:
            continue
        parts = _SENTENCE_SPLIT_RE.split(ln, maxsplit=1)
        hook = (parts[0] if parts else ln).strip()
        hook = re.sub(r"\s+", "", hook)
        if hook:
            return hook[:max_len]
    return ""


def hook_similarity(a_text: Any, b_text: Any, n: int = DEFAULT_HOOK_NGRAM) -> float:
    """首句钩子相似度：归一化后的字符 2-gram Jaccard。"""
    ha = normalize_text(extract_hook(a_text))
    hb = normalize_text(extract_hook(b_text))
    if not ha or not hb:
        return 0.0
    if ha == hb:
        return 1.0
    return jaccard_sets(char_ngrams(ha, n), char_ngrams(hb, n))


def _coerce_recent(items: Optional[Sequence[Any]]) -> List[Dict[str, Any]]:
    """把 recent 输入统一成 [{'id': ..., 'text': ...}]。"""
    out: List[Dict[str, Any]] = []
    for idx, item in enumerate(items or []):
        if item is None:
            continue
        if isinstance(item, str):
            out.append({"id": None, "text": item})
            continue
        if isinstance(item, tuple) and len(item) >= 2:
            out.append({"id": item[0], "text": str(item[1] or "")})
            continue
        if isinstance(item, Mapping):
            data: Dict[str, Any] = dict(item)
        elif hasattr(item, "keys"):
            try:
                data = {k: item[k] for k in item.keys()}  # type: ignore[index]
            except Exception:  # noqa: BLE001
                data = {}
        else:
            data = {}
        pid = data.get("id", data.get("post_id"))
        if pid is None:
            pid = data.get("content_id")
        if pid is None and "post" in data and isinstance(data.get("post"), Mapping):
            pid = data["post"].get("id")
        text = None
        for key in ("text", "final_text", "draft_text", "body", "content", "summary", "excerpt"):
            val = data.get(key)
            if val and str(val).strip():
                text = str(val)
                break
        if text is None:
            text = str(item)
        out.append({"id": pid if pid is not None else idx, "text": text})
    return out


def _snippet(text: Any, limit: int = 80) -> str:
    s = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(s) <= limit:
        return s
    return s[: max(0, limit - 1)] + "…"


def check_similarity(
    text: Any,
    recent_texts: Optional[Sequence[Any]],
    *,
    block_threshold: float = DEFAULT_BLOCK_THRESHOLD,
    warn_threshold: float = DEFAULT_WARN_THRESHOLD,
    hook_threshold: float = DEFAULT_HOOK_THRESHOLD,
    max_items: int = DEFAULT_RECENT_LIMIT,
    ngram: int = DEFAULT_NGRAM,
    hook_ngram: int = DEFAULT_HOOK_NGRAM,
) -> Dict[str, Any]:
    """把候选正文与最近 N 篇帖子比对，返回相似度判定结果。

    阈值参数均可覆盖；``blocked`` 只由正文 Jaccard 触发，``warn`` 由正文或首句钩子触发。
    """
    candidate_norm = normalize_text(text)
    candidate_hook = normalize_text(extract_hook(text))
    try:
        limit = max(0, int(max_items))
    except (TypeError, ValueError):
        limit = DEFAULT_RECENT_LIMIT
    recent = _coerce_recent(recent_texts)[:limit]

    max_sim = 0.0
    matched_id: Any = None
    matched_snippet = ""
    max_hook = 0.0
    matched_hook_id: Any = None

    if candidate_norm:
        cand_grams = char_ngrams(candidate_norm, ngram)
        cand_hook_grams = char_ngrams(candidate_hook, hook_ngram) if candidate_hook else set()
        for item in recent:
            other_norm = normalize_text(item.get("text"))
            if other_norm:
                sim = jaccard_sets(cand_grams, char_ngrams(other_norm, ngram))
                if sim > max_sim:
                    max_sim = sim
                    matched_id = item.get("id")
                    matched_snippet = _snippet(item.get("text"))
            other_hook_raw = extract_hook(item.get("text"))
            other_hook_norm = normalize_text(other_hook_raw)
            if candidate_hook and other_hook_norm:
                if candidate_hook == other_hook_norm:
                    hsim = 1.0
                else:
                    hsim = jaccard_sets(cand_hook_grams, char_ngrams(other_hook_norm, hook_ngram))
                if hsim > max_hook:
                    max_hook = hsim
                    matched_hook_id = item.get("id")

    reasons: List[str] = []
    blocked = max_sim >= float(block_threshold)
    warn = max_sim >= float(warn_threshold) or max_hook >= float(hook_threshold)
    if blocked:
        reasons.append(
            f"正文 {ngram}-gram 相似度 {max_sim:.3f} ≥ 阈值 {block_threshold:.2f}"
            f"（命中帖子 #{matched_id}）"
        )
    elif max_sim >= float(warn_threshold):
        reasons.append(
            f"正文 {ngram}-gram 相似度 {max_sim:.3f} ≥ 提醒阈值 {warn_threshold:.2f}"
            f"（命中帖子 #{matched_id}）"
        )
    if max_hook >= float(hook_threshold):
        reasons.append(
            f"首句钩子相似度 {max_hook:.3f} ≥ 阈值 {hook_threshold:.2f}"
            f"（命中帖子 #{matched_hook_id}）"
        )

    return {
        "max_similarity": round(max_sim, 4),
        "matched_post_id": matched_id,
        "matched_snippet": matched_snippet,
        "max_hook_similarity": round(max_hook, 4),
        "matched_hook_post_id": matched_hook_id,
        "warn": bool(warn),
        "blocked": bool(blocked),
        "compared": len(recent),
        "reasons": reasons,
        "thresholds": {
            "block": float(block_threshold),
            "warn": float(warn_threshold),
            "hook": float(hook_threshold),
        },
    }


__all__ = [
    "DEFAULT_BLOCK_THRESHOLD",
    "DEFAULT_WARN_THRESHOLD",
    "DEFAULT_HOOK_THRESHOLD",
    "normalize_text",
    "char_ngrams",
    "jaccard_sets",
    "jaccard_similarity",
    "extract_hook",
    "hook_similarity",
    "check_similarity",
]
