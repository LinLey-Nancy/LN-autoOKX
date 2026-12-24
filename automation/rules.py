# -*- coding: utf-8 -*-
"""规则与近期上下文：动态读取 docs/ 写作规范摘要 + 聚合 SQLite 近期帖子。

- :func:`load_writing_guidelines` 基于 ``config.root_dir`` 读取仓库内四份规范文档，
  抽取可精简放入 prompt 的规则要点；任何文件缺失或解析异常都安全降级为内置核心规则，
  绝不抛错。
- :func:`get_recent_context` 从 posts（published / ready）汇总最近帖子清单、话题累计使用
  次数、最近结尾类型、格式家族、近 10 篇「空仓」出现次数，以及可选复盘结论
  ``settings['latest_digest_memo']``，供排期与写稿规避雷同。
"""

from __future__ import annotations

import re
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from . import db as dbmod
from .config import Config, parse_datetime

# ---------------------------------------------------------------------------
# 内置核心规则（文档缺失 / 抽取失败时的兜底，也是所有 prompt 的共同底线）
# ---------------------------------------------------------------------------

BUILTIN_CORE_RULES: List[str] = [
    "短帖正文 ≤500 字（JS UTF-16 码元），$币种 ≤3，$ 与 # 标签必须原样出现在正文里。",
    "#话题 ≤1 个，必须原样出现在正文里（平台中文标题）；同一话题本账号累计 1–2 篇就换，不挂无关话题。",
    "结尾必须有风险提示句：普通帖「⚠️ 个人观点，不构成投资建议，盈亏自负。」；手记 B 用「⚠️ 以上为个人交易记录与感悟，不构成投资建议，盈亏自负。」。",
    "禁用冒号标签 / 冒号小标题（如「我的看法：」「说人话：」「结论：」「注意：」），改成自然口语过渡（我觉得…/说白了…/要我说…/话说回来…）。",
    "不用一问一答 / Q&A / 自问自答 / 三问三答体，改成自然叙述或聊天式表达。",
    "不写红线词：稳赚、必涨、包回本、保证收益；不诱导互动/关注；不写站外联系方式、链接、二维码、邀请码、返佣。",
    "不做具体交易推荐：只写第一人称条件计划（「如果…我就…，错了就…」），带失效条件与止损；不写祈使句荐单、不写目标收益。",
    "不编造数字、收益、持仓、经历；没有真实素材就写公开数据 + 自己的判断；空仓可写可不写（写了要带止损）。",
    "去 AI 味：不写对仗排比/生造词/空泛总结/套话连接词（综合来看、值得注意的是、总体而言、归根结底等）；第一人称、具体时间与价位、句子长短不齐、段落长短不齐，像交易员在群里随手打字。",
    "结尾提问可选：最近 2 条问过（问号结尾）→ 这条不再以问号结尾；不硬造金句、不硬凑总分总。",
    "轮换：最近 2 条不重复同一子模板、不重复结尾类型；最近 3 条至少覆盖 2 个格式家族；不连续 3 条以上都是同一种类型。",
    "盘面类需现价/区间、阻力位+意义、支撑位+失效条件、我的看法、我的计划+止损（空仓可写可不写）、一段数据解读。",
    "相对时间词（今晚/今天/明天/明早/昨晚/本周/下周/周末）必须与发布日一致，鼓励适度使用。",
    "爆料/吃瓜：核实不了不发；彻底打码、不写 @/链接/账号名；问事不问人、不猜动机；结算前最后 24 小时不发。",
]

# 文档抽取配置：(section 键, 相对路径, 标题正则列表)
_DOC_SOURCES: Tuple[Tuple[str, str, Tuple[str, ...]], ...] = (
    (
        "format_library",
        "docs/format-library.md",
        (r"^##\s*6\.\s*别做清单", r"^##\s*7\.\s*排版"),
    ),
    (
        "content_strategy",
        "docs/content-strategy.md",
        (r"^##\s*6\.\s*合规红线",),
    ),
    (
        "posting_sop",
        "docs/posting-sop.md",
        (r"^###\s*B\.\s*通用", r"^###\s*D\.\s*官方防机器人", r"^##\s*6\.\s*红线"),
    ),
    (
        "writing_style",
        "docs/writing-style-analysis.md",
        (r"^###\s*6\.4",),
    ),
)

_DOC_TITLES = {
    "format_library": "格式库要点",
    "content_strategy": "内容策略与合规要点",
    "posting_sop": "发帖 SOP 要点",
    "writing_style": "去 AI 味要点",
}


# ---------------------------------------------------------------------------
# 文档读取与规则抽取
# ---------------------------------------------------------------------------

def _read_doc(root: Path, rel_path: str) -> Optional[str]:
    try:
        p = Path(root) / rel_path
        if not p.is_file():
            return None
        return p.read_text(encoding="utf-8-sig", errors="replace")
    except Exception:  # noqa: BLE001
        return None


def _heading_level(line: str) -> int:
    m = re.match(r"^(#{1,6})\s+", line.strip())
    return len(m.group(1)) if m else 0


def _clean_bullet(raw: str, max_chars: int = 160) -> str:
    s = raw.strip()
    s = re.sub(r"^[-*+]\s+(?:\[[ xX]\]\s*)?", "", s)
    s = s.replace("**", "").replace("`", "")
    s = re.sub(r"\s+", " ", s).strip()
    if len(s) > max_chars:
        s = s[: max_chars - 1] + "…"
    return s


def _extract_section_bullets(
    text: str,
    heading_patterns: Tuple[str, ...],
    *,
    max_items: int = 10,
    max_chars: int = 1200,
) -> List[str]:
    """抽取指定标题下（直到同级/更高级标题）的列表项，返回去重后的精简句子。"""
    lines = str(text or "").splitlines()
    found: List[str] = []
    seen = set()
    for pattern in heading_patterns:
        regex = re.compile(pattern)
        start = None
        level = 0
        for i, line in enumerate(lines):
            m = re.match(r"^(#{1,6})\s+", line.strip())
            if m and regex.search(line.strip()):
                start = i + 1
                level = len(m.group(1))
                break
        if start is None:
            continue
        for line in lines[start:]:
            stripped = line.strip()
            if stripped.startswith("#"):
                lvl = _heading_level(stripped)
                if 0 < lvl <= level:
                    break
                continue
            if not re.match(r"^[-*+]\s+", stripped):
                continue
            item = _clean_bullet(stripped)
            if not item or item in seen:
                continue
            seen.add(item)
            found.append(item)
            if len(found) >= max_items:
                break
    # 按总字数截断
    out: List[str] = []
    total = 0
    for item in found:
        if total + len(item) > max_chars and out:
            break
        out.append(item)
        total += len(item)
    return out


def _default_root(config: Optional[Config]) -> Path:
    root = getattr(config, "root_dir", None) if config is not None else None
    if root:
        return Path(root)
    return Path(__file__).resolve().parent.parent


def load_writing_guidelines(config: Optional[Config] = None) -> Dict[str, Any]:
    """读取并精简 docs/ 中的写作规范，返回可直接用于 prompt 的摘要。

    返回字典：
        summary: 合并后的规则摘要文本（始终非空，含内置核心规则）
        core_rules: 内置核心规则列表
        sections: {source_key: 抽取出的要点列表}
        sources: 成功读取并抽取到规则的相对路径列表
        missing: 缺失或未能抽取到规则的相对路径列表
        degraded: 是否存在降级（任一文件缺失/为空）
    """
    root = _default_root(config)
    sections: Dict[str, List[str]] = {}
    sources: List[str] = []
    missing: List[str] = []

    for key, rel_path, patterns in _DOC_SOURCES:
        text = _read_doc(root, rel_path)
        items: List[str] = []
        if text is not None:
            try:
                items = _extract_section_bullets(text, patterns)
            except Exception:  # noqa: BLE001
                items = []
        if items:
            sections[key] = items
            sources.append(rel_path)
        else:
            sections[key] = []
            missing.append(rel_path)

    parts: List[str] = ["【核心硬规则】"]
    parts.extend(f"- {rule}" for rule in BUILTIN_CORE_RULES)
    for key, _rel_path, _patterns in _DOC_SOURCES:
        items = sections.get(key) or []
        if not items:
            continue
        parts.append("")
        parts.append(f"【{_DOC_TITLES.get(key, key)}】")
        parts.extend(f"- {item}" for item in items)

    summary = "\n".join(parts).strip()
    if not summary:  # 理论上不会发生，双保险
        summary = "\n".join(f"- {rule}" for rule in BUILTIN_CORE_RULES)

    return {
        "summary": summary,
        "core_rules": list(BUILTIN_CORE_RULES),
        "sections": sections,
        "sources": sources,
        "missing": missing,
        "degraded": bool(missing),
    }


# ---------------------------------------------------------------------------
# 格式家族 / 结尾类型归一化
# ---------------------------------------------------------------------------

_FAMILY_RULES: Tuple[Tuple[str, str], ...] = (
    (r"盘面|关键位|A[1357]\b|条件剧本|A7", "盘面"),
    (r"资金|数据解读|情报|A[246]\b|费率|持仓|温度计|数据故事", "资金/数据"),
    (r"事件|新闻|宏观|跨市场|日历|算账", "事件"),
    (r"手记|复盘|认错|^B\b|^E\b|周复盘", "复盘/手记"),
    (r"对话|^F\b", "对话"),
    (r"清单|纪律|新手|^D\b|^G\b", "清单/纪律"),
    (r"科普|误区|术语|机制|工具", "知识"),
    (r"问答|答疑|Q&A|提问", "问答"),
    (r"观点|人物|反驳|评论|爆料|吃瓜", "观点/爆料"),
    (r"对比|反常识|时间线|情景|三问|睡前|开盘前|一条新闻", "轻量骨架"),
)


def classify_format_family(format_type: Any) -> str:
    """把 format_type 文本粗分成格式家族，用于轮换与防雷同统计。"""
    s = str(format_type or "").strip()
    if not s:
        return "其他"
    for pattern, family in _FAMILY_RULES:
        if re.search(pattern, s, flags=re.I):
            return family
    return "其他"


def normalize_ending(value: Any, text: Optional[str] = None) -> str:
    """把结尾类型归一化成 'question' 或 'statement'。"""
    s = str(value or "").strip().lower()
    if s:
        if "问" in s or "question" in s or s in ("?", "？"):
            return "question"
        if "陈" in s or "statement" in s:
            return "statement"
    tail = str(text or "").strip()
    if tail:
        if tail[-1] in "?？":
            return "question"
        return "statement"
    return "statement"


def _row_text(row: Any) -> str:
    for key in ("final_text", "draft_text", "summary", "first_hand_note"):
        try:
            val = row[key]
        except (KeyError, IndexError, TypeError):
            val = None
        if val and str(val).strip():
            return str(val).strip()
    return ""


def _clip(text: Any, limit: int = 120) -> str:
    s = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(s) <= limit:
        return s
    return s[: max(0, limit - 1)] + "…"


def _sort_key(row: Any) -> Tuple[datetime, int]:
    value = None
    for key in ("actual_at", "target_at", "post_date", "created_at"):
        try:
            value = row[key]
        except (KeyError, IndexError, TypeError):
            value = None
        if value:
            break
    dt = parse_datetime(value) if value else None
    rid = _row_get(row, "id")
    if dt is None:
        return (datetime.min, int(rid or 0))
    # 统一去掉时区后比较，避免 naive/aware 混比异常
    try:
        key_dt = dt.replace(tzinfo=None)
    except Exception:  # noqa: BLE001
        key_dt = datetime.min
    return (key_dt, int(rid or 0))


def _row_get(row: Any, key: str) -> Any:
    try:
        return row[key]
    except (KeyError, IndexError, TypeError):
        return None


def _topic_keys(row: Any) -> List[str]:
    keys: List[str] = []
    tid = _row_get(row, "topic_id")
    title = _row_get(row, "topic_title")
    if tid is not None and str(tid).strip():
        keys.append(f"id:{str(tid).strip()}")
    if title is not None and str(title).strip():
        keys.append(f"title:{str(title).strip()}")
    return keys


def get_topic_usage(
    conn: sqlite3.Connection,
    *,
    statuses: Optional[Tuple[str, ...]] = None,
) -> Dict[str, int]:
    """统计各话题累计使用次数（key 为 ``id:<topic_id>`` / ``title:<title>``）。"""
    if statuses is None:
        statuses = ("published", "ready")
    marks = ",".join("?" for _ in statuses)
    rows = conn.execute(
        f"SELECT id, topic_id, topic_title FROM posts WHERE status IN ({marks})",
        tuple(statuses),
    ).fetchall()
    counts: Dict[str, int] = {}
    for row in rows:
        for key in _topic_keys(row):
            counts[key] = counts.get(key, 0) + 1
    return counts


def topic_usage_count(
    conn: sqlite3.Connection,
    *,
    topic_id: Any = None,
    topic_title: Any = None,
    statuses: Tuple[str, ...] = ("published", "ready", "publishing"),
    exclude_post_id: Optional[int] = None,
) -> int:
    """统计某话题在指定状态帖子中的累计使用次数（可按 id 或标题匹配）。"""
    tid = str(topic_id).strip() if topic_id not in (None, "") else ""
    title = str(topic_title).strip() if topic_title not in (None, "") else ""
    if not tid and not title:
        return 0
    marks = ",".join("?" for _ in statuses)
    rows = conn.execute(
        f"SELECT id, topic_id, topic_title FROM posts WHERE status IN ({marks})",
        tuple(statuses),
    ).fetchall()
    count = 0
    for row in rows:
        rid = _row_get(row, "id")
        if exclude_post_id is not None and rid is not None and int(rid) == int(exclude_post_id):
            continue
        rid_tid = str(_row_get(row, "topic_id") or "").strip()
        rid_title = str(_row_get(row, "topic_title") or "").strip()
        matched = False
        if tid and rid_tid and rid_tid == tid:
            matched = True
        elif title and rid_title and rid_title == title:
            matched = True
        if matched:
            count += 1
    return count


def get_recent_context(conn: sqlite3.Connection, limit: int = 12) -> Dict[str, Any]:
    """汇总最近已发布/已就绪帖子的上下文，供排期与写稿规避雷同。

    返回：
        recent_posts: 最近帖子清单（按时间倒序，最新在前）
        topic_usage: 各话题累计次数（优先以 topic_id 为 key，缺失时用标题）
        topic_usage_by_id / topic_usage_by_title: 分开的累计次数
        topic_usage_all: 所有未跳过/未失败帖子的累计次数（含计划/草稿，key 为 id:/title: 前缀）
        recent_endings: 最近 2 条结尾类型（'question'/'statement'，最新在前）
        recent_format_families: 最近 3 条格式家族（最新在前）
        recent_empty_position_count: 近 10 篇里正文/摘要含「空仓」的篇数
        latest_digest_memo: settings['latest_digest_memo'] 复盘结论（可能为空串）
    """
    try:
        limit_int = max(1, int(limit))
    except (TypeError, ValueError):
        limit_int = 12

    rows = conn.execute(
        "SELECT id, post_date, status, actual_at, target_at, format_type, column_tag, "
        "topic_id, topic_title, ending_type, has_images, summary, first_hand_note, "
        "draft_text, final_text, content_id, created_at "
        "FROM posts WHERE status IN ('published', 'ready')"
    ).fetchall()
    ordered = sorted(rows, key=_sort_key, reverse=True)
    recent_rows = ordered[:limit_int]

    recent_posts: List[Dict[str, Any]] = []
    for row in recent_rows:
        text = _row_text(row)
        ending = normalize_ending(_row_get(row, "ending_type"), text)
        has_images = int(_row_get(row, "has_images") or 0)
        recent_posts.append({
            "id": int(_row_get(row, "id") or 0),
            "post_date": _row_get(row, "post_date"),
            "status": _row_get(row, "status"),
            "actual_at": _row_get(row, "actual_at"),
            "target_at": _row_get(row, "target_at"),
            "format_type": _row_get(row, "format_type"),
            "format_family": classify_format_family(_row_get(row, "format_type")),
            "column_tag": _row_get(row, "column_tag"),
            "topic_id": _row_get(row, "topic_id"),
            "topic_title": _row_get(row, "topic_title"),
            "ending_type": _row_get(row, "ending_type"),
            "ending": ending,
            "has_images": 1 if has_images else 0,
            "summary": _row_get(row, "summary"),
            "excerpt": _clip(text, 140),
        })

    # 话题累计次数（published + ready）
    by_id: Dict[str, int] = {}
    by_title: Dict[str, int] = {}
    merged_usage: Dict[str, int] = {}
    for row in ordered:
        tid = _row_get(row, "topic_id")
        title = _row_get(row, "topic_title")
        if tid not in (None, ""):
            key = str(tid).strip()
            by_id[key] = by_id.get(key, 0) + 1
            merged_usage[key] = merged_usage.get(key, 0) + 1
        if title not in (None, ""):
            key = str(title).strip()
            by_title[key] = by_title.get(key, 0) + 1
            if tid in (None, ""):
                merged_usage[key] = merged_usage.get(key, 0) + 1

    usage_all = get_topic_usage(conn, statuses=(
        "published", "ready", "publishing", "reviewed", "drafted", "outlined", "planned",
    ))

    recent_endings = [p["ending"] for p in recent_posts[:2]]
    recent_families = [p["format_family"] for p in recent_posts[:3]]

    # 近 10 篇「空仓」出现次数
    recent_ten = ordered[:10]
    empty_count = 0
    for row in recent_ten:
        text = _row_text(row)
        if "空仓" in text:
            empty_count += 1

    digest_memo = ""
    try:
        digest_memo = dbmod.get_setting(conn, "latest_digest_memo", "") or ""
    except Exception:  # noqa: BLE001
        digest_memo = ""
    if len(digest_memo) > 1200:
        digest_memo = digest_memo[:1199] + "…"

    return {
        "recent_posts": recent_posts,
        "topic_usage": merged_usage,
        "topic_usage_by_id": by_id,
        "topic_usage_by_title": by_title,
        "topic_usage_all": usage_all,
        "recent_endings": recent_endings,
        "recent_format_families": recent_families,
        "recent_empty_position_count": empty_count,
        "recent_empty_position_window": len(recent_ten),
        "latest_digest_memo": digest_memo,
    }


def format_recent_context_for_prompt(ctx: Dict[str, Any]) -> str:
    """把 get_recent_context 的结果压成紧凑文本，便于塞进 LLM prompt。"""
    lines: List[str] = []
    recent = ctx.get("recent_posts") or []
    if recent:
        lines.append("最近帖子（最新在前）：")
        for p in recent[:12]:
            when = p.get("actual_at") or p.get("target_at") or p.get("post_date") or ""
            lines.append(
                f"- [{when}] {p.get('format_type') or '未标注格式'}"
                f"｜结尾={p.get('ending')}"
                f"｜配图={p.get('has_images')}"
                f"｜话题={p.get('topic_title') or '无'}"
                f"｜{(p.get('summary') or p.get('excerpt') or '')[:80]}"
            )
    else:
        lines.append("最近帖子：暂无记录。")

    endings = ctx.get("recent_endings") or []
    families = ctx.get("recent_format_families") or []
    lines.append(f"最近2条结尾类型（最新在前）：{endings or '无'}")
    lines.append(f"最近3条格式家族（最新在前）：{families or '无'}")
    lines.append(
        f"近 {ctx.get('recent_empty_position_window', 10)} 篇出现「空仓」："
        f"{ctx.get('recent_empty_position_count', 0)} 次"
    )

    usage = ctx.get("topic_usage_all") or ctx.get("topic_usage") or {}
    if usage:
        parts = [f"{k}={v}" for k, v in sorted(usage.items(), key=lambda kv: (-kv[1], kv[0]))[:30]]
        lines.append("话题累计使用次数：" + "，".join(parts))
    memo = str(ctx.get("latest_digest_memo") or "").strip()
    if memo:
        lines.append("复盘结论（latest_digest_memo）：" + _clip(memo, 600))
    return "\n".join(lines)


__all__ = [
    "BUILTIN_CORE_RULES",
    "load_writing_guidelines",
    "get_recent_context",
    "get_topic_usage",
    "topic_usage_count",
    "classify_format_family",
    "normalize_ending",
    "format_recent_context_for_prompt",
]
