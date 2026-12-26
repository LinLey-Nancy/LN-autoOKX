# -*- coding: utf-8 -*-
"""阶段 4 内容流水线：plan -> outline -> draft -> review -> gate（停在 ready 安全模式）。

严格约束：
- 每一步完全无状态、独立可重跑；读写 SQLite，并通过 ``db.record_step_run`` 记录执行日志。
- 仅生成内容并把合格稿件推进到 ``status='ready'``，**绝不执行真实发帖**。
- 纯标准库实现，零第三方依赖；``gate`` 全部为纯 Python 硬校验，不调用 AI。
"""

from __future__ import annotations

import inspect
import json
import random
import re
import sqlite3
import time
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from . import capture as capture_mod
from . import db as dbmod
from . import media as media_mod
from . import predictions as predictions_mod
from . import prompts_loader
from . import user_notes as user_notes_mod
from .config import Config, get_tz, now_iso, parse_datetime, to_iso
from .llm import extract_json
from .market import fetch_market_snapshot, format_snapshot_for_prompt
from .rules import (
    AVOID_TOPIC_IDS,
    DEFAULT_RECENT_LIMIT,
    DISCLAIMER_NOTE_B,
    DISCLAIMER_STANDARD,
    LOW_FREQ_COLUMNS,
    check_disclaimer,
    column_tag_weekly_limit,
    count_column_tag_usage,
    detect_disclaimer_variant,
    detect_qa_style,
    disclaimer_variant_for_format,
    extract_cash_tags,
    extract_hash_tags,
    find_forbidden_outreach,
    find_imperative_trade,
    find_irrelevant_cash_tags,
    find_redline_finance,
    format_recent_context_for_prompt,
    get_recent_context,
    get_topic_usage,
    is_gossip_content,
    is_settlement_window,
    last_body_sentence,
    load_writing_guidelines,
    normalize_column_tag,
    normalize_ending,
    relative_time_issues,
    topic_usage_count,
)
from .similarity import check_similarity

# ---------------------------------------------------------------------------
# 常量与提示词
# ---------------------------------------------------------------------------

POST_MAX_CHARS = 500  # JS UTF-16 码元上限（短帖，与 orbit.cli.POST_MAX_CHARS 一致）
LONG_POST_MAX_CHARS = 1200  # 长文试验 post_kind=long 上限（短帖仍严格 500）
MAX_CASH_TAGS = 3
MAX_TOPIC_TAGS = 1
SIMILARITY_RECENT_LIMIT = 20
LONG_POST_WEEKLY_LIMIT = 1
MAX_LONG_POSTS_PER_DAY = 1
_post_kind_short = "short"

DEFAULT_FORMATS = (
    "盘面 A1 关键位速评",
    "事件解读 C",
    "数据解读 / 资金面",
    "科普 / 机制解释",
    "对比体",
    "时间线复盘",
    "观点 / 热点评论",
    "数字故事",
)

STEP_PLAN = "pipeline_plan"
STEP_OUTLINE = "pipeline_outline"
STEP_DRAFT = "pipeline_draft"
STEP_REVIEW = "pipeline_review"
STEP_GATE = "pipeline_gate"
STEP_PREPARE = "pipeline_prepare"

# 提示词已拆到 automation/prompts/*.md，经 prompts_loader 按配置目录加载渲染。
# 调用处会按 config.prompts_dir 动态加载；仅保留有测试直接引用的向后兼容别名并标注。
DRAFT_SYSTEM = prompts_loader.load_prompt("pipeline_draft_system")  # 向后兼容别名（测试引用）

_TOPIC_SOURCES = ("常规盘面", "事件", "数据", "热点", "读者提问", "其他", "常规", "爆料")
_CN_WEEKDAYS = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")


class PipelineError(RuntimeError):
    """内容流水线错误。"""


# ---------------------------------------------------------------------------
# 通用工具
# ---------------------------------------------------------------------------

def _clip(value: Any, limit: int = 300) -> str:
    s = re.sub(r"\s+", " ", "" if value is None else str(value)).strip()
    if len(s) <= limit:
        return s
    return s[: max(0, limit - 1)] + "…"


def _js_len(text: str) -> int:
    """模拟 JS 的 String.length（UTF-16 码元数，emoji 算 2）。"""
    return len(str(text or "").encode("utf-16-le")) // 2


def _strip_fences(text: Any) -> str:
    s = "" if text is None else str(text)
    s = s.lstrip("\ufeff").strip()
    m = re.match(r"^```[A-Za-z0-9_-]*\s*\r?\n(.*?)\r?\n```\s*$", s, re.S)
    if m:
        s = m.group(1).strip()
    return s


def _llm_text(result: Any) -> str:
    if result is None:
        return ""
    if isinstance(result, str):
        return result
    text = getattr(result, "text", None)
    return "" if text is None else str(text)


def _now(config: Optional[Config] = None) -> str:
    tz_name = getattr(config, "tz", None) if config is not None else None
    return now_iso(tz_name)


def _elapsed_ms(start_monotonic: float) -> int:
    return max(0, int((time.monotonic() - start_monotonic) * 1000))


def _record_step(
    conn: sqlite3.Connection,
    config: Optional[Config],
    step_name: str,
    *,
    post_id: Optional[int] = None,
    started_iso: str,
    start_monotonic: float,
    status: str = "ok",
    summary: Optional[str] = None,
    error_text: Optional[str] = None,
) -> Optional[int]:
    """记录一次步骤运行；日志写入失败不应掩盖业务错误。"""
    if status not in ("ok", "warn", "error", "skipped"):
        status = "ok"
    try:
        return dbmod.record_step_run(
            conn,
            step_name,
            post_id=post_id,
            started_at=started_iso,
            finished_at=_now(config),
            duration_ms=_elapsed_ms(start_monotonic),
            status=status,
            summary=_clip(summary, 500) or None,
            error_text=_clip(error_text, 1200) if error_text else None,
        )
    except Exception:  # noqa: BLE001
        return None


def _get_post(conn: sqlite3.Connection, post_id: Any) -> sqlite3.Row:
    try:
        pid = int(post_id)
    except (TypeError, ValueError):
        raise PipelineError(f"无效的帖子 ID：{post_id}")
    row = conn.execute("SELECT * FROM posts WHERE id = ?", (pid,)).fetchone()
    if row is None:
        raise PipelineError(f"帖子不存在：{post_id}")
    return row


def _post_dict(row: Any) -> Dict[str, Any]:
    if row is None:
        return {}
    if isinstance(row, dict):
        return dict(row)
    try:
        return {k: row[k] for k in row.keys()}
    except Exception:  # noqa: BLE001
        return dict(row)


def _update_post(
    conn: sqlite3.Connection,
    post_id: int,
    config: Optional[Config],
    **fields: Any,
) -> None:
    allowed = {
        "post_date", "seq_no", "status", "target_at", "actual_at", "format_type",
        "column_tag", "topic_id", "topic_title", "topic_alive", "ending_type",
        "has_images", "image_paths_json", "prediction_event_id", "topic_source",
        "first_hand_note", "summary", "outline_json", "draft_text",
        "review_notes_json", "gate_report_json", "final_text", "publish_id",
        "content_id", "review_state", "last_error", "source_origin",
        "post_kind", "user_note_ids_json", "article_title", "approval_status",
    }
    updates = {k: v for k, v in fields.items() if k in allowed}
    if not updates:
        return
    updates["updated_at"] = _now(config)
    cols = ", ".join(f"{k} = ?" for k in updates.keys())
    conn.execute(
        f"UPDATE posts SET {cols} WHERE id = ?",
        list(updates.values()) + [int(post_id)],
    )
    conn.commit()


def _json_loads(value: Any, default: Any = None) -> Any:
    if value is None or (isinstance(value, str) and not value.strip()):
        return default
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(str(value))
    except (ValueError, TypeError):
        return default


def _json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _int_setting(conn: sqlite3.Connection, key: str, default: int) -> int:
    raw = dbmod.get_setting(conn, key, str(default))
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        return default


def _is_truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    return str(value or "").strip().lower() in ("1", "true", "yes", "on", "y")


def _status_guard(row: sqlite3.Row, *, action: str) -> Optional[str]:
    status = str(row["status"] or "")
    if status in ("published", "publishing", "skipped"):
        return f"当前状态 {status} 不允许执行 {action}"
    return None


def _recent_post_texts(
    conn: sqlite3.Connection,
    limit: int = SIMILARITY_RECENT_LIMIT,
    exclude_post_id: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """读取最近已发布/已就绪帖子正文，供相似度比对（最新在前）。"""
    rows = conn.execute(
        "SELECT id, post_date, actual_at, target_at, created_at, status, final_text, "
        "draft_text, summary, topic_title FROM posts "
        "WHERE status IN ('published', 'ready', 'publishing')"
    ).fetchall()
    items: List[Tuple[datetime, int, Dict[str, Any]]] = []
    for row in rows:
        rid = row["id"]
        if exclude_post_id is not None and rid is not None and int(rid) == int(exclude_post_id):
            continue
        # 未发布的 ready 帖子（无 actual_at）可能是未来计划，不参与相似度比对
        if str(row["status"] or "") == "ready" and not row["actual_at"]:
            continue
        text = row["final_text"] or row["draft_text"] or row["summary"] or ""
        if not str(text).strip():
            continue
        dt = None
        for key in ("actual_at", "target_at", "post_date", "created_at"):
            val = row[key]
            if val:
                dt = parse_datetime(val)
                if dt is not None:
                    break
        key_dt = dt.replace(tzinfo=None) if dt is not None else datetime.min
        items.append((key_dt, int(rid or 0), {
            "id": rid,
            "text": str(text),
            "topic_title": row["topic_title"],
            "post_date": row["post_date"],
        }))
    items.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return [it[2] for it in items[: max(1, int(limit))]]


def _recent_materials(
    conn: sqlite3.Connection,
    *,
    limit: int = 10,
    hours: Optional[int] = 48,
    now_dt: Optional[datetime] = None,
) -> List[Dict[str, Any]]:
    """读取近期素材：解析标签/权重，按规范化 URL+标题去重并按可信度×时效权重排序。"""
    try:
        from .collect import dedupe_material_rows, material_weight
    except Exception:  # noqa: BLE001
        dedupe_material_rows = None  # type: ignore[assignment]
        material_weight = None  # type: ignore[assignment]
    rows = conn.execute(
        "SELECT source, external_id, title, url, summary, coin_tags_json, "
        "COALESCE(topic_tags_json, '[]') AS topic_tags_json, "
        "COALESCE(meta_json, '{}') AS meta_json, published_at, fetched_at "
        "FROM materials ORDER BY COALESCE(fetched_at, published_at) DESC, id DESC LIMIT 200"
    ).fetchall()
    out: List[Dict[str, Any]] = []
    cutoff = None
    if hours is not None and now_dt is not None:
        cutoff = now_dt - timedelta(hours=hours)
    for row in rows:
        ref = row["published_at"] or row["fetched_at"]
        dt = parse_datetime(ref) if ref else None
        if cutoff is not None and dt is not None:
            try:
                if dt.replace(tzinfo=None) < cutoff.replace(tzinfo=None):
                    continue
            except Exception:  # noqa: BLE001
                pass
        tags = []
        try:
            raw_tags = json.loads(row["coin_tags_json"]) if row["coin_tags_json"] else []
            if isinstance(raw_tags, list):
                tags = [str(x) for x in raw_tags]
        except (ValueError, TypeError):
            tags = []
        topic_tags: List[str] = []
        try:
            raw_topics = json.loads(row["topic_tags_json"]) if row["topic_tags_json"] else []
            if isinstance(raw_topics, list):
                topic_tags = [str(x) for x in raw_topics]
        except (ValueError, TypeError):
            topic_tags = []
        meta: Dict[str, Any] = {}
        try:
            raw_meta = json.loads(row["meta_json"]) if row["meta_json"] else {}
            if isinstance(raw_meta, dict):
                meta = raw_meta
        except (ValueError, TypeError):
            meta = {}
        weight_val = None
        try:
            weight_val = float(meta.get("weight")) if meta.get("weight") is not None else None
        except (TypeError, ValueError):
            weight_val = None
        if weight_val is None and material_weight is not None:
            try:
                weight_val = float(material_weight(
                    row["source"], row["url"] or "", ref, now=now_dt,
                ).get("weight") or 0.5)
            except Exception:  # noqa: BLE001
                weight_val = 0.5
        out.append({
            "source": row["source"],
            "external_id": row["external_id"],
            "title": row["title"] or "",
            "summary": row["summary"] or "",
            "url": row["url"] or "",
            "norm_url": meta.get("norm_url") or row["url"] or "",
            "coin_tags": tags,
            "topic_tags": topic_tags,
            "weight": weight_val if weight_val is not None else 0.5,
            "meta": meta,
            "published_at": row["published_at"],
            "fetched_at": row["fetched_at"],
        })
    if dedupe_material_rows is not None:
        out, _dropped = dedupe_material_rows(out)
    # 权重高的优先；同权重保持时间倒序（最新在前）
    out.sort(
        key=lambda m: str(m.get("published_at") or m.get("fetched_at") or ""),
        reverse=True,
    )
    out.sort(key=lambda m: -float(m.get("weight") or 0))
    return out[: max(1, int(limit))]


def _safe_market_snapshot(
    config: Config,
    market_fetcher: Optional[Callable[..., Any]] = None,
) -> Tuple[Dict[str, Any], Optional[str]]:
    fetcher = market_fetcher or fetch_market_snapshot
    try:
        try:
            snap = fetcher(config)
        except TypeError as first_err:
            # 兼容测试里注入的无参 mock：fetcher()
            try:
                snap = fetcher()  # type: ignore[call-arg]
            except TypeError:
                raise first_err
        if not isinstance(snap, dict):
            raise PipelineError("行情快照返回格式异常（非 dict）")
        return snap, None
    except Exception as e:  # noqa: BLE001
        return {
            "fetched_at": _now(config),
            "status": "error",
            "coins": {},
            "errors": [str(e)],
        }, str(e)


# ---------------------------------------------------------------------------
# 上下文 / 素材 / 时间辅助
# ---------------------------------------------------------------------------

def _now_local_text(config: Optional[Config] = None) -> str:
    """当前本地时间（含时区），供 prompt 说明相对时间基准。"""
    tz_name = getattr(config, "tz", None) if config is not None else None
    try:
        dt = datetime.now(get_tz(tz_name))
    except Exception:  # noqa: BLE001
        dt = datetime.now()
    return dt.strftime("%Y-%m-%d %H:%M:%S %Z")


def _cn_weekday(date_str: Any) -> str:
    try:
        d = datetime.strptime(str(date_str), "%Y-%m-%d")
    except (TypeError, ValueError):
        return ""
    return _CN_WEEKDAYS[d.weekday()]


def _recent_ctx_excluding(ctx: Dict[str, Any], post_id: Optional[int]) -> Dict[str, Any]:
    """复制近期上下文并排除当前帖子，避免自己和自己比对。"""
    if post_id is None:
        return ctx
    try:
        pid = int(post_id)
    except (TypeError, ValueError):
        return ctx
    recent = [p for p in (ctx.get("recent_posts") or []) if int(p.get("id") or 0) != pid]
    out = dict(ctx)
    out["recent_posts"] = recent
    out["recent_endings"] = [p.get("ending") for p in recent[:2]]
    out["recent_format_families"] = [p.get("format_family") for p in recent[:3]]
    return out


_MATERIAL_TOKEN_RE = re.compile(r"[A-Za-z]{2,}[0-9]*|[0-9]+(?:\.[0-9]+)?%")


def _material_tokens(text: Any) -> List[str]:
    s = str(text or "")
    tokens: List[str] = []
    tokens.extend(t.lower() for t in _MATERIAL_TOKEN_RE.findall(s))
    # 中文按 2-gram 做粗相关度（去重、忽略常见虚词）
    cn = re.sub(r"[^\u4e00-\u9fff]", "", s)
    stop = {"的是", "了在", "和与", "美联", "联储备", "我们", "这个", "一个", "但是", "因为", "所以"}
    for i in range(max(0, len(cn) - 1)):
        bg = cn[i:i + 2]
        if bg not in stop:
            tokens.append(bg)
    return list(dict.fromkeys(tokens))


def _material_relevance(post: Any, material: Mapping[str, Any]) -> int:
    try:
        post_text = " ".join([
            str(_row_val(post, "summary") or ""),
            str(_row_val(post, "topic_title") or ""),
            str(_row_val(post, "format_type") or ""),
            str(_row_val(post, "title") or ""),
        ])
    except Exception:  # noqa: BLE001
        post_text = ""
    mat_text = " ".join([
        str(material.get("title") or ""),
        str(material.get("summary") or ""),
        ",".join(str(x) for x in (material.get("coin_tags") or [])),
    ])
    p_tokens = set(_material_tokens(post_text))
    m_tokens = set(_material_tokens(mat_text))
    if not p_tokens or not m_tokens:
        return 0
    return len(p_tokens & m_tokens)


def _row_val(row: Any, key: str) -> Any:
    try:
        return row[key]
    except (KeyError, IndexError, TypeError):
        return None


def _filter_materials(
    materials: Sequence[Mapping[str, Any]],
    post: Any,
    *,
    limit: int = 5,
) -> List[Dict[str, Any]]:
    """按帖子 topic/summary 关键词挑最相关的素材（无相关命中时返回空，不硬塞无关素材）。"""
    scored: List[Tuple[int, int, Dict[str, Any]]] = []
    for idx, m in enumerate(materials or []):
        if not isinstance(m, Mapping):
            continue
        score = _material_relevance(post, m)
        if score > 0:
            scored.append((score, idx, dict(m)))
    scored.sort(key=lambda x: (-x[0], x[1]))
    return [m for _score, _idx, m in scored[: max(1, int(limit))]]


def _format_material_lines(materials: Sequence[Mapping[str, Any]], *, limit: int = 5) -> List[str]:
    lines: List[str] = []
    for m in list(materials or [])[: max(1, int(limit))]:
        when = str(m.get("published_at") or m.get("fetched_at") or "")[:16]
        url = str(m.get("url") or "")
        summary = _clip(m.get("summary"), 120)
        lines.append(
            f"- [{m.get('source') or '来源'}{('｜' + when) if when else ''}] "
            f"{_clip(m.get('title'), 80)}｜{summary}"
            + (f"｜币种={','.join(m.get('coin_tags') or [])}" if m.get("coin_tags") else "")
            + (f"｜链接={url}" if url else "")
        )
    return lines


def _ending_hint_for(post: Any) -> str:
    ending_raw = str(_row_val(post, "ending_type") or "").strip()
    norm = normalize_ending(ending_raw, None) if ending_raw else None
    if norm == "question":
        return "以一句具体可回答的问句收尾（问号结尾），位置在风险提示句之前的最后一句正文"
    if norm == "statement":
        return "陈述句自然收住（不要以问号结尾），位置在风险提示句之前的最后一句正文"
    return "结尾提问可选：想问就问，不想问就自然收住（问句或陈述均可，不硬造金句）"


def _disclaimer_hint_for(post: Any, draft_text: Optional[str] = None) -> str:
    """确定应该保持的风险提示句变体（优先保留原稿已有的手记 B 变体）。"""
    if draft_text and detect_disclaimer_variant(draft_text) == DISCLAIMER_NOTE_B:
        return DISCLAIMER_NOTE_B
    return disclaimer_variant_for_format(_row_val(post, "format_type"))


def _recent_structured_block(recent_posts: Sequence[Mapping[str, Any]], *, limit: int = 10) -> str:
    """把近期帖子压成结构化元信息（不贴大段正文，便于审稿判断结构与结尾轮换）。"""
    lines: List[str] = []
    for p in list(recent_posts or [])[: max(1, int(limit))]:
        when = p.get("actual_at") or p.get("target_at") or p.get("post_date") or ""
        ending_raw = str(p.get("ending") or "")
        ending_cn = "问句" if ending_raw == "question" else ("陈述" if ending_raw == "statement" else ending_raw)
        hook = p.get("hook") or ""
        tail = p.get("tail") or ""
        lines.append(
            f"- #{p.get('id') or '-'} [{when}] 格式={p.get('format_type') or '未标注'}"
            f"｜家族={p.get('format_family') or '其他'}"
            f"｜结尾={ending_cn or '未知'}"
            f"｜话题={p.get('topic_title') or '无'}"
            f"｜钩子={hook or '无'}"
            + (f"｜尾句={tail}" if tail else "")
            + (f"｜摘要={_clip(p.get('summary'), 60)}" if p.get("summary") else "")
        )
    return "\n".join(lines)


def _recent_endings_cn(ctx: Dict[str, Any]) -> str:
    vals = []
    for e in (ctx.get("recent_endings") or []):
        vals.append("问句" if e == "question" else ("陈述" if e == "statement" else str(e)))
    return "、".join(vals) if vals else "无（历史不足 2 条）"


def _material_block_text(materials: Sequence[Mapping[str, Any]]) -> str:
    lines = _format_material_lines(materials, limit=5)
    return "\n".join(lines) if lines else "（暂无与本篇直接相关的素材；不要编造新闻或经历，只能写公开行情数据与判断）"


# ---------------------------------------------------------------------------
# 篇幅（post_kind）/ 用户观点 / 评论种子 / 预测卡 辅助
# ---------------------------------------------------------------------------

def normalize_post_kind(value: Any) -> str:
    """把 post_kind 归一化为 short / long（默认 short）。"""
    s = str(value or "").strip().lower()
    if s in ("long", "长文", "长帖", "article"):
        return "long"
    return "short"


def post_kind_of(post: Any) -> str:
    val = _row_val(post, "post_kind")
    return normalize_post_kind(val)


def max_chars_for_post_kind(kind: Any) -> int:
    return LONG_POST_MAX_CHARS if normalize_post_kind(kind) == "long" else POST_MAX_CHARS


def length_hint_for_post(post: Any) -> str:
    kind = post_kind_of(post)
    if kind == "long":
        return (
            f"长文试验（post_kind=long）：正文 ≤{LONG_POST_MAX_CHARS} 字（JS UTF-16），"
            "需要有 3–5 个自然段的完整论证/复盘（信息密度高、不注水），"
            "依然禁用冒号小标题、问答体、祈使句荐单与站外引流"
        )
    return (
        f"短帖（post_kind=short）：正文 ≤{POST_MAX_CHARS} 字（JS UTF-16），"
        "节奏紧凑、一段到几段即可"
    )


def length_hint_for_kind(kind: Any) -> str:
    return length_hint_for_post({"post_kind": normalize_post_kind(kind)})


def derive_article_title(post: Any) -> str:
    """给长文帖生成一个候选标题（≤40 字）：已填 article_title 优先，否则从摘要派生。"""
    raw = str(_row_val(post, "article_title") or "").strip()
    title = raw
    if not title:
        summary = str(_row_val(post, "summary") or "").strip()
        head = re.split(r"[：:，,。\n]", summary, maxsplit=1)[0].strip() if summary else ""
        if 4 <= _js_len(head) <= 40:
            title = head
        elif summary:
            title = summary
        else:
            title = str(_row_val(post, "format_type") or "").strip() or "LinLey 长文复盘"
        title = title.strip().lstrip("#").strip()
    if _js_len(title) > 40:
        title = title[:39].rstrip("，。、：:；; ") + "…"
    return title


def _select_notes_for_post_safe(
    conn: sqlite3.Connection,
    config: Config,
    post: Any,
    *,
    snapshot: Any = None,
    llm: Any = None,
    now: Any = None,
    max_notes: int = 2,
    save_to_post: bool = True,
    reserve: bool = True,
) -> Dict[str, Any]:
    """安全的 user_notes 选择封装：任何异常都降级为空 block，不阻断主流程。"""
    empty = {"block": "无", "notes": [], "result": None, "error": None}
    try:
        post_id = _row_val(post, "id")
        res = user_notes_mod.select_fresh_notes_for_post(
            conn,
            post,
            snapshot=snapshot,
            llm=llm,
            config=config,
            now=now,
            max_notes=max_notes,
            post_id=post_id,
            use_llm=llm is not None,
            reserve=bool(reserve and post_id is not None),
        )
        notes = list(res.get("notes") or [])
        if notes and save_to_post and post_id is not None:
            user_notes_mod.record_note_ids_for_post(conn, post_id, [n.get("id") for n in notes])
        return {
            "block": user_notes_mod.format_user_notes_block(notes),
            "notes": notes,
            "result": res,
            "error": None,
        }
    except Exception as e:  # noqa: BLE001
        return {"block": "无", "notes": [], "result": None, "error": f"{type(e).__name__}: {e}"}


def _has_active_user_notes(conn: sqlite3.Connection) -> bool:
    try:
        row = conn.execute(
            "SELECT 1 FROM user_notes WHERE status = 'active' LIMIT 1"
        ).fetchone()
        return row is not None
    except Exception:  # noqa: BLE001
        return False


def _release_notes_safe(
    conn: sqlite3.Connection,
    config: Optional[Config],
    post_id: Any,
    *,
    reopen_used: bool = False,
    now: Any = None,
) -> None:
    """释放某篇帖子对个人观点的预留（失败/跳过/重置时调用，不提前消费）。"""
    try:
        user_notes_mod.release_notes_for_post(
            conn, post_id, config=config, now=now, reopen_used=reopen_used,
        )
    except Exception:  # noqa: BLE001
        pass


def _comment_seeds_block(conn: sqlite3.Connection, now_dt: Optional[datetime]) -> Tuple[str, List[Dict[str, Any]]]:
    try:
        from . import replies as replies_mod
        seeds = replies_mod.extract_comment_topic_seeds(conn, days=7, limit=5, now=now_dt)
        return replies_mod.format_comment_seeds_for_prompt(seeds), seeds
    except Exception:  # noqa: BLE001
        return "无（本期暂无可用的读者讨论种子；不要编造读者提问或评论）", []


def _count_recent_long_posts(conn: sqlite3.Connection, post_date: Any) -> int:
    """统计 post_date 之前 6 天及当天已存在的 long 帖（活跃状态）。"""
    try:
        day = datetime.strptime(str(post_date), "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return 0
    start = (day - timedelta(days=6)).isoformat()
    end = day.isoformat()
    marks = ",".join("?" for _ in TOPIC_USAGE_STATUSES_WITH_PLAN)
    try:
        row = conn.execute(
            f"SELECT COUNT(*) AS c FROM posts WHERE post_kind = 'long' "
            f"AND COALESCE(post_date, substr(created_at, 1, 10)) BETWEEN ? AND ? "
            f"AND status IN ({marks})",
            (start, end) + tuple(TOPIC_USAGE_STATUSES_WITH_PLAN),
        ).fetchone()
        return int(row["c"] or 0) if row is not None else 0
    except Exception:  # noqa: BLE001
        return 0


TOPIC_USAGE_STATUSES_WITH_PLAN = (
    "planned", "outlined", "drafted", "reviewed",
    "ready", "publishing", "published",
)


def is_long_post_day(post_date: Any) -> bool:
    """长文试验只在周六排期（周六/周日由用户在 TG 审核，通过才发）。"""
    try:
        return datetime.strptime(str(post_date), "%Y-%m-%d").weekday() == 5
    except (TypeError, ValueError):
        return False


def _post_kind_plan_hint(conn: sqlite3.Connection, post_date: Any) -> str:
    if not is_long_post_day(post_date):
        return (
            "长文试验（post_kind=long）只安排在周六（周六排期、周末 TG 人工审核，通过才发）；"
            "今天不是周六，所有条目必须填 post_kind=\"short\"（≤500 字）。"
        )
    used = _count_recent_long_posts(conn, post_date)
    remaining = max(0, LONG_POST_WEEKLY_LIMIT - used)
    if remaining <= 0:
        return (
            f"长文试验（post_kind=long）本周额度已用完（近 7 天已有 {used} 篇，上限 {LONG_POST_WEEKLY_LIMIT} 篇/周），"
            "今天所有条目必须填 post_kind=\"short\"（≤500 字）。"
        )
    return (
        f"长文试验（post_kind=long）只在周六排、每周最多 {LONG_POST_WEEKLY_LIMIT} 篇；近 7 天已排 {used} 篇，"
        f"今天（周六）最多可排 {min(remaining, MAX_LONG_POSTS_PER_DAY)} 篇 long（仅限高信息量复盘/专题/清单，≤1200 字；"
        "周六/周日由用户在 TG 审核，通过才发），其余条目一律填 post_kind=\"short\"（≤500 字）；不确定就填 short。"
    )


# ---------------------------------------------------------------------------
# 排期时间工具
# ---------------------------------------------------------------------------

def _parse_hhmm(value: Any) -> Optional[Tuple[int, int]]:
    if value is None:
        return None
    m = re.match(r"^\s*(\d{1,2})[:：](\d{2})(?::\d{2})?\s*$", str(value))
    if not m:
        return None
    hh, mm = int(m.group(1)), int(m.group(2))
    if 0 <= hh < 24 and 0 <= mm < 60:
        return hh, mm
    return None


def _parse_plan_minute(value: Any, tz_name: str) -> Optional[int]:
    """把 LLM 给的时间（HH:MM / ISO / 时间戳）解析成当天分钟数（0..1439）。"""
    if value is None or str(value).strip() == "":
        return None
    hm = _parse_hhmm(value)
    if hm is not None:
        return hm[0] * 60 + hm[1]
    dt = parse_datetime(value, tz_name)
    if dt is None:
        return None
    try:
        local = dt.astimezone(get_tz(tz_name))
        return local.hour * 60 + local.minute
    except Exception:  # noqa: BLE001
        return dt.hour * 60 + dt.minute


def _allowed_intervals(quiet_start: Any, quiet_end: Any) -> List[Tuple[int, int]]:
    """根据静默时段返回允许发布的 [start, end) 分钟区间列表。"""
    qs = _parse_hhmm(quiet_start) or (0, 0)
    qe = _parse_hhmm(quiet_end) or (0, 0)
    start_m = qs[0] * 60 + qs[1]
    end_m = qe[0] * 60 + qe[1]
    if start_m == end_m:
        return [(0, 1440)]
    if start_m < end_m:
        out: List[Tuple[int, int]] = []
        if start_m > 0:
            out.append((0, start_m))
        if end_m < 1440:
            out.append((end_m, 1440))
        return out or [(0, 1440)]
    # 跨零点静默（如 23:00–07:00）：允许 [end, start]
    return [(end_m, start_m)] if end_m < start_m else [(0, 1440)]


def _non_round_minute(t: int, low: int, high: int, rng: random.Random) -> int:
    """把整点分钟（minute-of-hour == 0）抖动到非整点，并限制在 [low, high]。"""
    low = max(0, int(low))
    high = min(1439, int(high))
    if high < low:
        low, high = high, low
    value = max(low, min(high, int(t)))
    if value % 60 != 0:
        return value
    deltas = [rng.randint(1, 12), -rng.randint(1, 12)] + list(range(1, 60))
    for delta in deltas:
        if delta == 0:
            continue
        for cand in (value + delta, value - delta):
            if low <= cand <= high and cand % 60 != 0:
                return cand
    return value


def _even_schedule(
    start: int,
    end: int,
    n: int,
    min_interval: int,
    rng: random.Random,
) -> List[int]:
    """在 [start, end] 内均匀生成 n 个非整点、间隔 ≥ min_interval 的分钟。"""
    if n <= 0:
        return []
    if end < start:
        start, end = end, start
    if n == 1:
        span = max(0, end - start)
        offset = min(span, 30 + rng.randint(0, 60)) if span > 0 else 0
        return [_non_round_minute(start + offset, start, end, rng)]

    span = max(0, end - start)
    need = (n - 1) * min_interval
    if span <= need:
        step = max(1, span // max(1, n - 1))
        t0 = start
    else:
        step = max(min_interval + 3, span // n)
        total = step * (n - 1)
        if total > span:
            step = max(min_interval, span // (n - 1))
            total = step * (n - 1)
        slack = max(0, span - total)
        t0 = start + (rng.randint(0, min(slack, 45)) if slack > 0 else 0)

    out: List[int] = []
    for i in range(n):
        raw = t0 + i * step
        low = start if not out else out[-1] + min_interval
        t = _non_round_minute(min(raw, end), max(start, low), end, rng)
        if out and t - out[-1] < min_interval:
            t = out[-1] + min_interval
            if t % 60 == 0:
                t = _non_round_minute(t, t, end, rng)
            t = min(t, end)
        out.append(t)
    return out


def _clip_intervals(
    intervals: Sequence[Tuple[int, int]],
    earliest_minute: int = 0,
    latest_minute: int = 1439,
) -> List[Tuple[int, int]]:
    """把允许区间裁剪到 [earliest, latest+1)；过窄的窗口直接丢弃。"""
    out: List[Tuple[int, int]] = []
    for start, end in intervals:
        s0 = max(0, int(start), int(earliest_minute))
        e0 = min(1440, int(end), int(latest_minute) + 1)
        if e0 - s0 >= 2:
            out.append((s0, e0))
    return out


def _schedule_across_intervals(
    n: int,
    intervals: Sequence[Tuple[int, int]],
    min_interval: int,
    rng: random.Random,
) -> List[int]:
    """在多个允许窗口（如日间静默拆成上午+下午）之间分配 n 个非整点时间点。"""
    if n <= 0:
        return []
    windows = [(max(0, int(s)), min(1440, int(e))) for s, e in intervals if int(e) - int(s) >= 2]
    if not windows:
        return []
    if len(windows) == 1:
        s, e = windows[0]
        return _even_schedule(s, min(1439, e - 1), n, min_interval, rng)

    lengths = [e - s for s, e in windows]
    counts = [0] * len(windows)
    remaining = n
    # 先保证每个窗口至少 1 个（名额足够时）
    for i in sorted(range(len(windows)), key=lambda k: -lengths[k]):
        if remaining <= 0:
            break
        counts[i] += 1
        remaining -= 1
    # 按剩余窗口长度/已分配名额比例分配
    guard = 0
    while remaining > 0 and guard < 1000:
        guard += 1
        best_idx = None
        best_per = -1.0
        for i in range(len(windows)):
            capacity = max(1, lengths[i] // max(1, min_interval) + 1)
            if counts[i] >= capacity:
                continue
            per = lengths[i] / float(counts[i] + 1)
            if per > best_per:
                best_per = per
                best_idx = i
        if best_idx is None:
            best_idx = max(range(len(windows)), key=lambda k: lengths[k])
        counts[best_idx] += 1
        remaining -= 1

    slots: List[int] = []
    for i, (s, e) in enumerate(windows):
        k = counts[i]
        if k <= 0:
            continue
        part = _even_schedule(s, min(1439, e - 1), k, min_interval, rng)
        # 窗口太小塞不下时重排（_even_schedule 内部会尽量保证间隔）
        slots.extend(part)
    slots = sorted(set(slots))
    if len(slots) >= n and all(
        slots[i] - slots[i - 1] >= min_interval for i in range(1, len(slots))
    ):
        return slots[:n]
    # 回退：在容量最大的窗口里排
    s, e = max(windows, key=lambda x: x[1] - x[0])
    return _even_schedule(s, min(1439, e - 1), n, min_interval, rng)


def _repair_schedule_minutes(
    desired: Sequence[Optional[int]],
    min_interval_min: int,
    quiet_start: Any,
    quiet_end: Any,
    rng: random.Random,
    *,
    earliest_minute: int = 0,
    latest_minute: int = 1439,
) -> List[int]:
    """校验/修整一组分钟时间：避开静默（支持多窗口）、非整点、间隔 ≥ min_interval。

    ``earliest_minute`` 用于「当天排期不得早于 now+15 分钟」的约束。
    """
    n = len(desired)
    if n <= 0:
        return []
    intervals = _clip_intervals(
        _allowed_intervals(quiet_start, quiet_end),
        earliest_minute=earliest_minute,
        latest_minute=latest_minute,
    )
    if not intervals:
        return []
    min_interval = max(1, int(min_interval_min or 1))

    def _window_of(m: int) -> Optional[Tuple[int, int]]:
        for s0, e0 in intervals:
            if s0 <= m < e0:
                return s0, e0
        return None

    valid: List[Optional[int]] = []
    for m in desired:
        if m is None:
            valid.append(None)
            continue
        try:
            mi = int(m)
        except (TypeError, ValueError):
            valid.append(None)
            continue
        valid.append(mi if _window_of(mi) is not None else None)

    if all(v is not None for v in valid):
        numbers = sorted(int(v) for v in valid)
        # 整点抖动
        for i, m in enumerate(numbers):
            if m % 60 == 0:
                win = _window_of(m)
                if win is not None:
                    numbers[i] = _non_round_minute(m, win[0], win[1] - 1, rng)
        numbers.sort()
        spacing_ok = all(numbers[i] - numbers[i - 1] >= min_interval for i in range(1, n))
        non_round = all(m % 60 != 0 for m in numbers)
        if spacing_ok and non_round and all(_window_of(m) is not None for m in numbers):
            return numbers

    return _schedule_across_intervals(n, intervals, min_interval, rng)


def _target_at_for_date(post_date: str, minute_of_day: int, tz_name: str) -> str:
    try:
        day = datetime.strptime(str(post_date), "%Y-%m-%d")
    except (TypeError, ValueError):
        day = datetime.now(get_tz(tz_name))
    base = day.replace(tzinfo=get_tz(tz_name), hour=0, minute=0, second=0, microsecond=0)
    dt = base + timedelta(minutes=int(minute_of_day))
    return to_iso(dt, tz_name) or dt.isoformat(timespec="seconds")


# ---------------------------------------------------------------------------
# plan_day
# ---------------------------------------------------------------------------

def _normalize_topic_source(raw: Any) -> str:
    ts = str(raw or "").strip()
    if ts in _TOPIC_SOURCES:
        return ts
    if "盘面" in ts:
        return "常规盘面"
    if "事件" in ts:
        return "事件"
    if "数据" in ts:
        return "数据"
    if "热点" in ts or "热搜" in ts:
        return "热点"
    if "读者" in ts or "提问" in ts or "评论" in ts or "粉丝" in ts:
        return "读者提问"
    if "爆料" in ts or "吃瓜" in ts:
        return "爆料"
    return "其他"


def _normalize_plan_item(raw: Any, index: int) -> Dict[str, Any]:
    if not isinstance(raw, Mapping):
        raw = {"summary": str(raw or "")}
    target = raw.get("target_at")
    if target in (None, ""):
        target = raw.get("target_time")
    if target in (None, ""):
        target = raw.get("time")
    if target in (None, ""):
        target = raw.get("publish_at")
    format_type = raw.get("format_type") or raw.get("format") or raw.get("type") or DEFAULT_FORMATS[index % len(DEFAULT_FORMATS)]
    ending_raw = raw.get("ending_type")
    if ending_raw in (None, ""):
        ending_raw = raw.get("ending")
    topic_id = raw.get("topic_id")
    topic_title = raw.get("topic_title") or raw.get("topic")
    has_images_raw = raw.get("has_images")
    if has_images_raw is None:
        has_images_raw = raw.get("with_images", 0)
    # 兼容新字段 public_data_angle 与旧字段 first_hand_note
    public_data_angle = raw.get("public_data_angle")
    if public_data_angle in (None, ""):
        public_data_angle = raw.get("first_hand_note") or raw.get("first_hand")
    column_tag: Optional[str] = normalize_column_tag(raw.get("column_tag"))
    pred_id_raw = raw.get("prediction_event_id")
    prediction_event_id = (
        None if pred_id_raw in (None, "") else str(pred_id_raw).strip() or None
    )
    return {
        "index": index,
        "target_at": target,
        "format_type": str(format_type).strip() or DEFAULT_FORMATS[index % len(DEFAULT_FORMATS)],
        "ending_type_raw": ending_raw,
        "post_kind": normalize_post_kind(raw.get("post_kind") or raw.get("kind") or raw.get("length")),
        "topic_id": None if topic_id in (None, "") else str(topic_id).strip(),
        "topic_title": None if topic_title in (None, "") else str(topic_title).strip().lstrip("#").strip() or None,
        "topic_source": _normalize_topic_source(raw.get("topic_source") or raw.get("source") or "其他"),
        "prediction_event_id": prediction_event_id,
        "summary": str(raw.get("summary") or raw.get("angle") or raw.get("title") or "").strip(),
        "public_data_angle": "" if public_data_angle in (None, "") else str(public_data_angle).strip(),
        "first_hand_note": "" if public_data_angle in (None, "") else str(public_data_angle).strip(),
        "has_images": 1 if _is_truthy(has_images_raw) else 0,
        "column_tag": column_tag,
    }


def _load_topic_pool(conn: sqlite3.Connection) -> List[Dict[str, Any]]:
    rows = conn.execute(
        "SELECT topic_id, title, description, post_count, is_alive FROM topics "
        "WHERE is_alive = 1 ORDER BY COALESCE(post_count, 0) DESC, id ASC LIMIT 60"
    ).fetchall()
    out: List[Dict[str, Any]] = []
    for row in rows:
        tid = str(row["topic_id"]).strip() if row["topic_id"] is not None else None
        if tid and tid in AVOID_TOPIC_IDS:
            continue
        out.append({
            "topic_id": tid,
            "title": (row["title"] or "").strip() or None,
            "description": (row["description"] or "").strip(),
            "post_count": row["post_count"],
        })
    return out


def _topic_lookup(conn: sqlite3.Connection) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Dict[str, Any]]]:
    rows = conn.execute("SELECT topic_id, title, is_alive FROM topics").fetchall()
    by_id: Dict[str, Dict[str, Any]] = {}
    by_title: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        tid = str(row["topic_id"] or "").strip()
        title = str(row["title"] or "").strip()
        item = {"topic_id": tid or None, "title": title or None, "is_alive": int(row["is_alive"] or 0)}
        if tid:
            by_id[tid] = item
        if title:
            by_title[title] = item
    return by_id, by_title


def _unified_topic_usage(
    ctx: Dict[str, Any], topic_id: Optional[str], topic_title: Optional[str]
) -> int:
    """统一口径的话题累计使用次数（published/ready 展示 + 统一窗口计数取最大）。"""
    usage_all = ctx.get("topic_usage_all") or {}
    usage_by_id = ctx.get("topic_usage_by_id") or {}
    usage_by_title = ctx.get("topic_usage_by_title") or {}
    vals: List[int] = []
    if topic_id:
        tid = str(topic_id).strip()
        vals.append(int(usage_by_id.get(tid, 0)))
        vals.append(int(usage_all.get(f"id:{tid}", 0)))
    if topic_title:
        title = str(topic_title).strip()
        vals.append(int(usage_by_title.get(title, 0)))
        vals.append(int(usage_all.get(f"title:{title}", 0)))
    return max(vals) if vals else 0


def _repair_plan_topics(
    conn: sqlite3.Connection,
    items: List[Dict[str, Any]],
    ctx: Dict[str, Any],
    warnings: List[str],
) -> None:
    """校验话题：不自动补挂热门话题；下架/已满/常驻 123/157 一律留空。

    同批计划内滚动计数，避免同一批多条抢同一个话题（统一用 :data:`TOPIC_USAGE_STATUSES`）。
    """
    by_id, by_title = _topic_lookup(conn)
    usage_all = ctx.get("topic_usage_all") or {}
    usage_by_id = ctx.get("topic_usage_by_id") or {}
    usage_by_title = ctx.get("topic_usage_by_title") or {}
    batch_counts: Dict[str, int] = {}

    def _usage(tid: Optional[str], title: Optional[str]) -> int:
        vals: List[int] = []
        if tid:
            tid_s = str(tid).strip()
            vals.append(max(int(usage_by_id.get(tid_s, 0)), int(usage_all.get(f"id:{tid_s}", 0))))
            vals.append(int(batch_counts.get(f"id:{tid_s}", 0)))
        if title:
            title_s = str(title).strip()
            vals.append(max(int(usage_by_title.get(title_s, 0)), int(usage_all.get(f"title:{title_s}", 0))))
            vals.append(int(batch_counts.get(f"title:{title_s}", 0)))
        return max(vals) if vals else 0

    def _inc(tid: Optional[str], title: Optional[str]) -> None:
        if tid:
            key = f"id:{str(tid).strip()}"
            batch_counts[key] = batch_counts.get(key, 0) + 1
        if title:
            key = f"title:{str(title).strip()}"
            batch_counts[key] = batch_counts.get(key, 0) + 1

    for item in items:
        tid = item.get("topic_id")
        title = item.get("topic_title")
        meta = None
        if tid and tid in by_id:
            meta = by_id[tid]
        elif title and title in by_title:
            meta = by_title[title]
        dead = False
        if meta is not None:
            if int(meta.get("is_alive") or 0) == 0:
                dead = True
            if not tid and meta.get("topic_id"):
                tid = meta["topic_id"]
            if not title and meta.get("title"):
                title = meta["title"]

        if tid and str(tid).strip() in AVOID_TOPIC_IDS:
            warnings.append(f"话题「{title or tid}」属于常驻话题 {tid}，自动排期不挂（已留空）")
            tid, title = None, None
        elif dead:
            warnings.append(f"话题「{title or tid}」已下架，已留空（不硬挂无关话题）")
            tid, title = None, None
        elif tid or title:
            used = _usage(tid, title)
            if used >= 2:
                warnings.append(f"话题「{title or tid}」累计已用 {used} 次（≥2），已留空（不硬挂无关话题）")
                tid, title = None, None
        # 没给话题就保持留空：贴合才挂，不自动塞热门话题
        if tid is None and title is None:
            item["topic_id"] = None
            item["topic_title"] = None
        else:
            _inc(tid, title)
            item["topic_id"] = tid
            item["topic_title"] = title

        ts = _normalize_topic_source(item.get("topic_source"))
        if ts != str(item.get("topic_source") or "").strip():
            warnings.append(f"topic_source「{item.get('topic_source')}」不在约定取值内，已归一为「{ts}」")
        item["topic_source"] = ts


def _repair_plan_column_tags(
    items: List[Dict[str, Any]],
    warnings: List[str],
    *,
    conn: Optional[sqlite3.Connection] = None,
    post_date: Any = None,
) -> None:
    """栏目名适度使用 + 低频栏目周上限：
    - 【LinLey 风控笔记】：单日约 1/3 且 ≤3 篇，一周最多 7 篇；
    - 【周数据复盘】：单日 ≤1、每周最多 1 次（低频固定栏目）。
    """
    # 先按白名单归一化并按单日规则裁剪
    for it in items:
        if it.get("column_tag"):
            it["column_tag"] = normalize_column_tag(it.get("column_tag"))
    weekly_used: Dict[str, int] = {}
    if conn is not None:
        for tag in LOW_FREQ_COLUMNS.keys():
            weekly_used[tag] = count_column_tag_usage(conn, tag, days=7, ref_date=post_date)
    kept_per_tag: Dict[str, int] = {}
    total_kept = 0
    daily_cap_ratio = max(1, len(items) // 3 + (1 if len(items) % 3 else 0))
    for it in items:
        tag = it.get("column_tag")
        if not tag:
            continue
        cfg = LOW_FREQ_COLUMNS.get(tag) or {}
        daily_abs = int(cfg.get("daily_max_abs") or 3)
        daily_ratio = float(cfg.get("daily_max_ratio") or (1.0 / 3.0))
        daily_limit = max(1, min(daily_abs, int(len(items) * daily_ratio + 0.999)))
        if tag == "【LinLey 风控笔记】":
            daily_limit = min(daily_limit, daily_cap_ratio)
        week_limit = int(cfg.get("max_per_week") or 7)
        used_before = int(weekly_used.get(tag, 0))
        kept_tag = int(kept_per_tag.get(tag, 0))
        if used_before + kept_tag >= week_limit:
            warnings.append(
                f"栏目「{tag}」本周已达上限（近 7 天已用 {used_before} 篇 / 上限 {week_limit}），已清空该篇栏目名"
            )
            it["column_tag"] = None
            continue
        if kept_tag >= daily_limit:
            warnings.append(f"栏目「{tag}」单日挂载过多，已清空多余篇目（单日最多 {daily_limit} 篇）")
            it["column_tag"] = None
            continue
        kept_per_tag[tag] = kept_tag + 1
        total_kept += 1
    if total_kept > max(1, min(3, len(items) // 3 + (1 if len(items) % 3 else 0)) + sum(
        1 for it in items if it.get("column_tag") == "【周数据复盘】"
    )):
        # 总量兜底（风控笔记与周复盘可各占额度，但不要篇篇都挂）
        max_total = max(1, min(4, len(items) // 2 + 1))
        if total_kept > max_total:
            dropped = 0
            for it in items:
                if it.get("column_tag") and total_kept > max_total:
                    it["column_tag"] = None
                    total_kept -= 1
                    dropped += 1
            if dropped:
                warnings.append(f"栏目名挂载过多，已清空 {dropped} 篇（保留最必需的篇目）")


def _repair_plan_post_kinds(
    items: List[Dict[str, Any]],
    warnings: List[str],
    *,
    conn: Optional[sqlite3.Connection] = None,
    post_date: Any = None,
) -> None:
    """长文试验默认关闭：只在周六排、每周 ≤1 篇、每天 ≤1 篇；不符合的自动降级 short。"""
    used_before = _count_recent_long_posts(conn, post_date) if conn is not None else 0
    quota = max(0, LONG_POST_WEEKLY_LIMIT - used_before)
    kept_today = 0
    for it in items:
        kind = normalize_post_kind(it.get("post_kind"))
        if kind != "long":
            it["post_kind"] = "short"
            continue
        if not is_long_post_day(post_date):
            warnings.append("长文试验（post_kind=long）只安排在周六，非周六已降级为 short")
            it["post_kind"] = "short"
            continue
        if quota <= 0:
            warnings.append("长文试验（post_kind=long）本周额度已用完，已降级为 short")
            it["post_kind"] = "short"
            continue
        if kept_today >= MAX_LONG_POSTS_PER_DAY:
            warnings.append(f"长文试验每天最多 {MAX_LONG_POSTS_PER_DAY} 篇，已将其余降级为 short")
            it["post_kind"] = "short"
            continue
        kept_today += 1
        quota -= 1
        it["post_kind"] = "long"


def _repair_plan_predictions(
    items: List[Dict[str, Any]],
    listing: Mapping[str, Any],
    warnings: List[str],
) -> None:
    """只接受本地可用预测卡候选；无效/过期/不存在的一律清空，不硬凑。"""
    valid_ids = {
        str(c.get("prediction_event_id"))
        for c in (listing.get("cards") or [])
        if isinstance(c, Mapping) and c.get("usable") and c.get("prediction_event_id")
    }
    used_cards: Dict[str, int] = {}
    for it in items:
        pid = it.get("prediction_event_id")
        if not pid:
            it["prediction_event_id"] = None
            continue
        pid_s = str(pid).strip()
        if pid_s not in valid_ids:
            warnings.append(f"预测卡 eventId={pid_s} 不在可用候选（不存在/已过期/无效），已清空")
            it["prediction_event_id"] = None
            continue
        if used_cards.get(pid_s, 0) >= 1:
            warnings.append(f"预测卡 eventId={pid_s} 已在同批另一条使用，已清空避免重复挂卡")
            it["prediction_event_id"] = None
            continue
        used_cards[pid_s] = used_cards.get(pid_s, 0) + 1
        it["prediction_event_id"] = pid_s


def _repair_plan_endings(items: List[Dict[str, Any]], ctx: Dict[str, Any]) -> None:
    """结尾轮换：只禁连续重复，不做强制问/陈交替。

    - 最近 2 条都是 question → 强制 statement；
    - 最近 2 条都是 statement → 强制 question；
    - 一问一陈（或历史不足 2 条）→ 尊重模型给的选择，不覆盖。
    没给 ending_type 时优先自然陈述（若最近 2 条同为陈述则问句）。
    """
    recent = [e for e in reversed(ctx.get("recent_endings") or []) if e in ("question", "statement")]
    history: List[str] = recent[-2:]
    for item in items:
        raw = item.get("ending_type_raw")
        last_two = history[-2:] if len(history) >= 2 else []
        both_question = len(last_two) == 2 and all(e == "question" for e in last_two)
        both_statement = len(last_two) == 2 and all(e == "statement" for e in last_two)
        if raw in (None, ""):
            if both_question:
                chosen = "statement"
            elif both_statement:
                chosen = "question"
            elif history and history[-1] == "question":
                chosen = "statement"
            else:
                chosen = "statement"
        else:
            chosen = normalize_ending(raw)
            if chosen == "question" and both_question:
                chosen = "statement"
            elif chosen == "statement" and both_statement:
                chosen = "question"
        item["ending_type"] = "问句" if chosen == "question" else "陈述"
        item["ending_norm"] = chosen
        history.append(chosen)


def _repair_plan_images(items: List[Dict[str, Any]], ctx: Dict[str, Any]) -> None:
    """has_images 不连续 3 篇相同（连同近期历史一起滚动检查）。"""
    recent_posts = list(reversed(ctx.get("recent_posts") or []))
    history: List[int] = [1 if int(p.get("has_images") or 0) else 0 for p in recent_posts[-10:]]
    for item in items:
        val = 1 if int(item.get("has_images") or 0) else 0
        if len(history) >= 2 and history[-1] == val and history[-2] == val:
            val = 1 - val
        item["has_images"] = val
        history.append(val)


def plan_day(
    conn: sqlite3.Connection,
    config: Config,
    llm: Any,
    post_date: Optional[str] = None,
    force: bool = False,
    *,
    rng: Optional[random.Random] = None,
    now: Any = None,
    market_fetcher: Optional[Callable[..., Any]] = None,
    snapshot_override: Any = None,
) -> Dict[str, Any]:
    """生成某天的轻量发帖日计划并写入 posts（status='planned'）。"""
    started_iso = _now(config)
    started_mono = time.monotonic()
    tz_name = getattr(config, "tz", "Asia/Shanghai") or "Asia/Shanghai"
    now_dt_aware = parse_datetime(now, tz_name) if now is not None else None
    if now_dt_aware is None:
        now_dt_aware = datetime.now(get_tz(tz_name))
    try:
        now_local_dt = now_dt_aware.astimezone(get_tz(tz_name))
    except Exception:  # noqa: BLE001
        now_local_dt = now_dt_aware
    if post_date in (None, ""):
        post_date = now_local_dt.strftime("%Y-%m-%d")
    post_date = str(post_date).strip()
    try:
        post_dt = datetime.strptime(post_date, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        post_dt = now_local_dt.date()
    is_today = post_dt == now_local_dt.date()
    weekday_cn = _CN_WEEKDAYS[post_dt.weekday()]
    in_settlement = post_dt.weekday() == 6

    def _finish(status: str, payload: Dict[str, Any], summary: str, error_text: Optional[str] = None) -> Dict[str, Any]:
        _record_step(
            conn, config, STEP_PLAN, post_id=None, started_iso=started_iso,
            start_monotonic=started_mono, status=status, summary=summary,
            error_text=error_text,
        )
        payload.setdefault("status", status)
        payload.setdefault("post_date", post_date)
        return payload

    # 0) 暂停开关
    if _is_truthy(dbmod.get_setting(conn, "paused", "0")):
        return _finish(
            "skipped", {"reason": "paused", "created": 0, "post_ids": []},
            "paused=1，跳过排期",
        )

    # 1) 幂等保护：当天已有未跳过/未失败计划 → 跳过
    if not force:
        existing = conn.execute(
            "SELECT id, status, seq_no FROM posts WHERE post_date = ? "
            "AND status NOT IN ('skipped', 'failed', 'candidate') ORDER BY id",
            (post_date,),
        ).fetchall()
        if existing:
            ids = [int(r["id"]) for r in existing]
            return _finish(
                "skipped",
                {
                    "reason": "already_planned",
                    "created": 0,
                    "post_ids": ids,
                    "existing_count": len(ids),
                    "hint": "如需重新排期请加 --force",
                },
                f"{post_date} 已有 {len(ids)} 篇未跳过/未失败帖子，跳过排期",
            )

    # 2) 读取 settings / 上下文 / 候选素材
    min_posts = max(1, _int_setting(conn, "daily_min_posts", 3))
    max_posts = max(min_posts, _int_setting(conn, "daily_max_posts", 6))
    min_interval = max(1, _int_setting(conn, "min_interval_min", 25))
    quiet_start = dbmod.get_setting(conn, "quiet_start", "00:00") or "00:00"
    quiet_end = dbmod.get_setting(conn, "quiet_end", "07:30") or "07:30"

    ctx = get_recent_context(conn, limit=DEFAULT_RECENT_LIMIT, now=now_local_dt)
    alive_topics = _load_topic_pool(conn)
    materials = _recent_materials(conn, limit=12, hours=24, now_dt=now_local_dt)
    guidelines = load_writing_guidelines(config, for_stage="plan")

    topic_lines = []
    for t in alive_topics[:25]:
        usage = _unified_topic_usage(ctx, t.get("topic_id"), t.get("title"))
        topic_lines.append(
            f"- id={t.get('topic_id')}｜{t.get('title')}｜累计已用={usage}"
            + ("（已满，不可再用）" if usage >= 2 else "")
            + (f"｜简介：{_clip(t.get('description'), 60)}" if t.get("description") else "")
        )

    material_lines = _format_material_lines(materials, limit=12)
    now_hhmm = now_local_dt.strftime("%H:%M") if is_today else "00:00"
    earliest_minute = (
        now_local_dt.hour * 60 + now_local_dt.minute + 15 if is_today else 0
    )

    # 读者评论种子 / 个人观点 / 预测卡 / 长文额度
    comment_seeds_block, comment_seeds = _comment_seeds_block(conn, now_local_dt)
    prediction_listing = predictions_mod.list_available_cards(config, now=now_local_dt)
    prediction_cards_block = predictions_mod.cards_block_for_plan(prediction_listing)
    post_kind_plan_hint = _post_kind_plan_hint(conn, post_date)
    user_notes_block = "无"
    if _has_active_user_notes(conn):
        snap_for_notes: Any = None
        if isinstance(snapshot_override, dict):
            snap_for_notes = snapshot_override
        elif isinstance(snapshot_override, tuple) and snapshot_override:
            snap_for_notes = snapshot_override[0]
        else:
            snap_for_notes, _snap_err = _safe_market_snapshot(config, market_fetcher)
        try:
            plan_notes = user_notes_mod.select_fresh_notes_for_plan(
                conn, snapshot=snap_for_notes, config=config, now=now_local_dt, limit=4,
            )
            user_notes_block = user_notes_mod.format_user_notes_block(plan_notes.get("notes"))
        except Exception:  # noqa: BLE001
            user_notes_block = "无"

    prompt = prompts_loader.render_prompt(
        "pipeline_plan_user",
        {
            "post_date": post_date,
            "weekday": weekday_cn or "未知",
            "is_settlement_window": (
                "是（周日结算前 24h 窗口：禁止排爆料/吃瓜/争议帖）" if in_settlement else "否"
            ),
            "min_posts": min_posts,
            "max_posts": max_posts,
            "min_interval": min_interval,
            "quiet_start": quiet_start,
            "quiet_end": quiet_end,
            "now_hhmm": now_hhmm,
            "post_kind_plan_hint": post_kind_plan_hint,
            "comment_seeds_block": comment_seeds_block,
            "user_notes_block": user_notes_block,
            "prediction_cards_block": prediction_cards_block,
            "guidelines_summary": guidelines.get("summary", ""),
            "recent_context": format_recent_context_for_prompt(ctx),
            "topic_lines": (
                "\n".join(topic_lines)
                if topic_lines
                else "（暂无存活话题，topic_id/topic_title 可留空）"
            ),
            "material_lines": (
                "\n".join(material_lines)
                if material_lines
                else "（暂无近 24h 素材，可基于常规盘面/数据选题）"
            ),
        },
        config=config,
    )

    # 3) 调 LLM 生成计划 JSON
    try:
        plan_system = prompts_loader.load_prompt("pipeline_plan_system", config)
        raw_plan = llm.generate_json(prompt, system=plan_system, effort="max")
    except Exception as e:  # noqa: BLE001
        return _finish(
            "error",
            {"status": "error", "error": str(e), "created": 0, "post_ids": []},
            "LLM 排期失败",
            error_text=str(e),
        )

    raw_items: Any = raw_plan
    if isinstance(raw_plan, Mapping):
        raw_items = raw_plan.get("posts")
        if raw_items is None:
            raw_items = raw_plan.get("items")
        if raw_items is None:
            raw_items = raw_plan.get("plan")
        if isinstance(raw_items, Mapping) and "posts" in raw_items:
            raw_items = raw_items["posts"]
    if isinstance(raw_items, Mapping):
        raw_items = [raw_items]
    if not isinstance(raw_items, list):
        raw_items = []

    warnings: List[str] = []
    items = [_normalize_plan_item(raw, i) for i, raw in enumerate(raw_items)]

    # 4) 数量修剪 / 周日爆料过滤 / 补齐到 [min_posts, max_posts]
    if len(items) > max_posts:
        warnings.append(f"LLM 返回 {len(items)} 条，已截断到上限 {max_posts} 条")
        items = items[:max_posts]
    if in_settlement:
        kept = []
        dropped = 0
        for it in items:
            if is_gossip_content(it.get("format_type"), it.get("summary")):
                dropped += 1
            else:
                kept.append(it)
        if dropped:
            warnings.append(f"周日结算前 24h 窗口：已移除 {dropped} 条爆料/吃瓜/争议类计划")
        items = kept
    while len(items) < min_posts:
        idx = len(items)
        fmt = DEFAULT_FORMATS[idx % len(DEFAULT_FORMATS)]
        if in_settlement and is_gossip_content(fmt, ""):
            fmt = "盘面 A1 关键位速评"
        items.append(_normalize_plan_item({
            "format_type": fmt,
            "topic_id": "",
            "topic_title": "",
            "topic_source": "其他",
            "has_images": idx % 2,
            "summary": "补充候选：结合当下行情/热点确认角度后再写",
            "public_data_angle": "",
        }, idx))
        warnings.append(f"LLM 返回不足 {min_posts} 条，已补齐到 {min_posts} 条")

    # 5) 预测卡 / 长文试验 / 栏目名 / 话题校验（不自动补挂；规避已用 ≥2 次、下架、常驻 123/157）
    _repair_plan_predictions(items, prediction_listing, warnings)
    _repair_plan_post_kinds(items, warnings, conn=conn, post_date=post_date)
    _repair_plan_column_tags(items, warnings, conn=conn, post_date=post_date)
    _repair_plan_topics(conn, items, ctx, warnings)

    # 6) 时间排期修整（静默时段多窗口 / 最小间隔 / 非整点抖动 / 当天不早于 now+15）
    rng_obj = rng if rng is not None else random.Random()
    desired_minutes = [_parse_plan_minute(it.get("target_at"), tz_name) for it in items]
    final_minutes = _repair_schedule_minutes(
        desired_minutes, min_interval, quiet_start, quiet_end, rng_obj,
        earliest_minute=earliest_minute,
    )
    if not final_minutes and earliest_minute > 0:
        warnings.append("当天剩余可用时段不足（now+15 之后无可排时段），已回退到当天允许时段排期")
        final_minutes = _repair_schedule_minutes(
            desired_minutes, min_interval, quiet_start, quiet_end, rng_obj,
            earliest_minute=0,
        )
    if not final_minutes:
        warnings.append("未能生成合法排期时间（静默时段/间隔约束过紧），请人工调整")
        final_minutes = [max(0, earliest_minute) for _ in items]
    order = sorted(
        range(len(items)),
        key=lambda i: (
            desired_minutes[i] is None,
            desired_minutes[i] if desired_minutes[i] is not None else 0,
            i,
        ),
    )
    for rank, idx in enumerate(order):
        minute = final_minutes[rank] if rank < len(final_minutes) else final_minutes[-1]
        items[idx]["target_at"] = _target_at_for_date(post_date, minute, tz_name)
        items[idx]["_minute"] = minute
    items.sort(key=lambda it: (it.get("_minute", 0), it.get("index", 0)))

    # 7) 结尾轮换 & 配图连续性
    _repair_plan_endings(items, ctx)
    _repair_plan_images(items, ctx)

    # 8) 写入 posts（status='planned', source_origin='auto'）
    now_s = _now(config)
    post_ids: List[int] = []
    created_posts: List[Dict[str, Any]] = []
    try:
        for seq, item in enumerate(items, start=1):
            public_angle = item.get("public_data_angle") or item.get("first_hand_note") or None
            cur = conn.execute(
                "INSERT INTO posts("
                "post_date, seq_no, status, target_at, format_type, column_tag, topic_id, "
                "topic_title, ending_type, has_images, topic_source, first_hand_note, "
                "summary, post_kind, prediction_event_id, source_origin, created_at, updated_at"
                ") VALUES (?, ?, 'planned', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'auto', ?, ?)",
                (
                    post_date, seq, item.get("target_at"), item.get("format_type"),
                    item.get("column_tag"), item.get("topic_id"), item.get("topic_title"),
                    item.get("ending_type"), int(item.get("has_images") or 0),
                    item.get("topic_source"), public_angle,
                    item.get("summary"), normalize_post_kind(item.get("post_kind")),
                    item.get("prediction_event_id"), now_s, now_s,
                ),
            )
            pid = int(cur.lastrowid)
            conn.commit()
            post_ids.append(pid)
            created_posts.append({
                "id": pid,
                "seq_no": seq,
                "target_at": item.get("target_at"),
                "format_type": item.get("format_type"),
                "column_tag": item.get("column_tag"),
                "ending_type": item.get("ending_type"),
                "post_kind": normalize_post_kind(item.get("post_kind")),
                "prediction_event_id": item.get("prediction_event_id"),
                "topic_id": item.get("topic_id"),
                "topic_title": item.get("topic_title"),
                "topic_source": item.get("topic_source"),
                "has_images": int(item.get("has_images") or 0),
                "summary": item.get("summary"),
                "public_data_angle": item.get("public_data_angle") or "",
            })
    except Exception as e:  # noqa: BLE001
        try:
            conn.rollback()
        except Exception:  # noqa: BLE001
            pass
        return _finish(
            "error",
            {"status": "error", "error": str(e), "created": len(post_ids), "post_ids": post_ids},
            "写入计划失败",
            error_text=str(e),
        )

    return _finish(
        "ok",
        {
            "status": "ok",
            "post_date": post_date,
            "weekday": weekday_cn,
            "is_settlement_window": in_settlement,
            "created": len(post_ids),
            "post_ids": post_ids,
            "posts": created_posts,
            "warnings": warnings,
            "settings": {
                "daily_min_posts": min_posts,
                "daily_max_posts": max_posts,
                "min_interval_min": min_interval,
                "quiet_start": quiet_start,
                "quiet_end": quiet_end,
            },
        },
        f"{post_date} 生成 {len(post_ids)} 篇计划（间隔≥{min_interval}min，静默 {quiet_start}-{quiet_end}）",
    )


# ---------------------------------------------------------------------------
# run_outline
# ---------------------------------------------------------------------------

def _topic_context(conn: sqlite3.Connection, post: sqlite3.Row) -> Optional[Dict[str, Any]]:
    tid = post["topic_id"]
    title = post["topic_title"]
    row = None
    if tid not in (None, ""):
        row = conn.execute(
            "SELECT topic_id, title, description, post_count, is_alive FROM topics WHERE topic_id = ?",
            (str(tid),),
        ).fetchone()
    if row is None and title not in (None, ""):
        row = conn.execute(
            "SELECT topic_id, title, description, post_count, is_alive FROM topics WHERE title = ?",
            (str(title),),
        ).fetchone()
    if row is None:
        return None
    return {
        "topic_id": row["topic_id"],
        "title": row["title"],
        "description": row["description"] or "",
        "post_count": row["post_count"],
        "is_alive": int(row["is_alive"] or 0),
    }


def _format_post_meta(post: sqlite3.Row) -> str:
    kind = post_kind_of(post)
    topic_source = str(_row_val(post, "topic_source") or "").strip()
    source_line = f"选题来源：{topic_source or '未标注'}"
    if topic_source == "读者提问":
        source_line += "（确实源自读者评论；可自然承接如「上回有人问……」，但不编造没发生过的评论、不挂 @、不泄露账号/联系方式）"
    elif "爆料" in topic_source or "吃瓜" in topic_source:
        source_line += "（爆料/吃瓜：彻底打码、问事不问人、不写 @/链接/账号名）"
    lines = [
        f"发布日期：{post['post_date'] or ''}",
        f"目标发布时间：{post['target_at'] or '未定'}",
        f"篇幅：{length_hint_for_post(post)}",
        f"格式/类型：{post['format_type'] or '未定'}",
        f"{source_line}",
        f"话题：{post['topic_title'] or '无'}"
        + (f"（topic_id={post['topic_id']}）" if post["topic_id"] else ""),
        f"栏目名：{post['column_tag'] or '不挂'}（如挂则只在开头写【LinLey 风控笔记】/【周数据复盘】一行）",
        f"结尾要求：{post['ending_type'] or '未指定'}",
        f"是否配图：{'是（计划配图，需 2 张互补）' if int(post['has_images'] or 0) else '否'}",
        f"选题摘要/角度：{post['summary'] or '无'}",
    ]
    pred = _row_val(post, "prediction_event_id")
    if pred:
        lines.append(f"预测卡 eventId：{pred}")
    angle = post["first_hand_note"] if "first_hand_note" in post.keys() else None
    if angle:
        lines.append(
            f"公开数据/新闻切入点（只限公开可核验数据，禁止编写个人看盘/持仓细节；"
            f"不是用户个人原话，用户真实看盘原话见 user_notes_block）：{angle}"
        )
    return "\n".join(lines)


def run_outline(
    conn: sqlite3.Connection,
    config: Config,
    llm: Any,
    post_id: int,
    *,
    market_fetcher: Optional[Callable[..., Any]] = None,
    snapshot_override: Any = None,
) -> Dict[str, Any]:
    """生成 3 个差异化结构骨架并独立盲评选出最佳，写入 outline_json。"""
    started_iso = _now(config)
    started_mono = time.monotonic()
    try:
        post = _get_post(conn, post_id)
    except PipelineError as e:
        _record_step(
            conn, config, STEP_OUTLINE, post_id=None, started_iso=started_iso,
            start_monotonic=started_mono, status="error", summary="帖子不存在", error_text=str(e),
        )
        return {"status": "error", "post_id": post_id, "error": str(e)}

    guard = _status_guard(post, action="outline")
    if guard:
        _record_step(
            conn, config, STEP_OUTLINE, post_id=int(post["id"]), started_iso=started_iso,
            start_monotonic=started_mono, status="error", summary="状态不允许", error_text=guard,
        )
        return {"status": "error", "post_id": int(post["id"]), "error": guard}

    ctx = get_recent_context(conn, limit=DEFAULT_RECENT_LIMIT)
    ctx_for_prompt = _recent_ctx_excluding(ctx, int(post["id"]))
    topic = _topic_context(conn, post)
    now_dt = datetime.now(get_tz(config.tz))
    raw_materials = _recent_materials(conn, limit=20, hours=72, now_dt=now_dt)
    materials = _filter_materials(raw_materials, post, limit=5)
    guidelines = load_writing_guidelines(config, for_stage="outline")

    materials_block = _material_block_text(materials)
    recent_ctx_text = format_recent_context_for_prompt(ctx_for_prompt)
    post_meta = _format_post_meta(post)
    length_hint = length_hint_for_post(post)
    user_notes_block = "无"
    notes_error: Optional[str] = None
    if _has_active_user_notes(conn):
        snap_for_notes: Any = None
        if isinstance(snapshot_override, dict):
            snap_for_notes = snapshot_override
        elif isinstance(snapshot_override, tuple) and snapshot_override:
            snap_for_notes = snapshot_override[0]
        else:
            snap_for_notes, _snap_err = _safe_market_snapshot(config, market_fetcher)
        notes_res = _select_notes_for_post_safe(
            conn, config, post, snapshot=snap_for_notes, llm=llm, now=now_dt,
        )
        user_notes_block = notes_res.get("block") or "无"
        notes_error = notes_res.get("error")
    topic_line = "无指定话题"
    if topic:
        topic_line = (
            f"{topic.get('title')}（id={topic.get('topic_id')}，存活={topic.get('is_alive')}）"
            f" 简介：{_clip(topic.get('description'), 150)}"
        )

    task_prompt = prompts_loader.render_prompt(
        "pipeline_outline_user",
        {
            "post_meta": post_meta,
            "length_hint": length_hint,
            "topic_line": topic_line,
            "materials_block": materials_block,
            "user_notes_block": user_notes_block,
            "recent_context": recent_ctx_text,
            "guidelines_summary": guidelines.get("summary", ""),
        },
        config=config,
    )
    judge_context = "\n\n".join([
        "【帖子元信息】\n" + post_meta,
        "【对应话题】\n" + topic_line,
        "【本篇素材】\n" + materials_block,
        "【用户本人真实看盘原话（须保留立场，不可歪曲/编造）】\n" + user_notes_block,
        "【近期钩子/结构/结尾（避免雷同）】\n" + recent_ctx_text,
        "【核心要求】\n生成 3 个结构骨架：钩子≤30字、信息增量、以 BTC/ETH 交易者视角并落回加密、"
        "避开近期结构与钩子、结尾按元信息（问句/陈述，提问可选）、合规不编造、"
        "篇幅按元信息要求（短帖 ≤500 / 长文 ≤1200）、有用户原话时不得歪曲立场。",
    ])

    try:
        outline_system = prompts_loader.load_prompt("pipeline_outline_system", config)
        outline_rubric = prompts_loader.load_prompt("pipeline_outline_rubric", config)
        picked = llm.generate_candidates_and_pick(
            task_prompt,
            outline_rubric,
            n=3,
            system=outline_system,
            effort="max",
            judge_effort="max",
            judge_context=judge_context,
        )
    except Exception as e:  # noqa: BLE001
        _update_post(conn, int(post["id"]), config, last_error=str(e))
        _release_notes_safe(conn, config, int(post["id"]))
        _record_step(
            conn, config, STEP_OUTLINE, post_id=int(post["id"]), started_iso=started_iso,
            start_monotonic=started_mono, status="error", summary="生成骨架失败", error_text=str(e),
        )
        return {"status": "error", "post_id": int(post["id"]), "error": str(e)}

    chosen = _strip_fences((picked or {}).get("chosen", "") if isinstance(picked, Mapping) else "")
    try:
        parsed = extract_json(chosen)
    except (ValueError, TypeError):
        parsed = None
    if isinstance(parsed, list):
        parsed = {"sections": parsed}
    if not isinstance(parsed, dict):
        parsed = {"raw_outline": chosen}
    outline_data: Dict[str, Any] = dict(parsed)
    picked_map = picked if isinstance(picked, Mapping) else {}
    cand_list = list(picked_map.get("candidates") or [])
    outline_data["_meta"] = {
        "generated_at": _now(config),
        "chosen_index": picked_map.get("chosen_index"),
        "score": picked_map.get("score"),
        "reason": picked_map.get("reason"),
        "candidates_count": len(cand_list),
        "candidate_previews": [_clip(c, 80) for c in cand_list[:3]],
        "judge_scores": picked_map.get("judge_scores") or [],
        "judge_fallback": picked_map.get("judge_fallback"),
    }

    try:
        _update_post(
            conn, int(post["id"]), config,
            outline_json=_json_dumps(outline_data),
            status="outlined",
            last_error=None,
        )
    except Exception as e:  # noqa: BLE001
        _release_notes_safe(conn, config, int(post["id"]))
        _record_step(
            conn, config, STEP_OUTLINE, post_id=int(post["id"]), started_iso=started_iso,
            start_monotonic=started_mono, status="error", summary="写入骨架失败", error_text=str(e),
        )
        return {"status": "error", "post_id": int(post["id"]), "error": str(e)}

    meta = outline_data["_meta"]
    summary = (
        f"生成3个骨架并盲评选中 #{meta.get('chosen_index')}（score={meta.get('score')}）"
        + ("；" + " | ".join(f"#{i + 1}:{p}" for i, p in enumerate(meta.get("candidate_previews") or [])) if meta.get("candidate_previews") else "")
    )
    _record_step(
        conn, config, STEP_OUTLINE, post_id=int(post["id"]), started_iso=started_iso,
        start_monotonic=started_mono, status="ok" if not meta.get("judge_fallback") else "warn",
        summary=summary,
        error_text=("盲评降级：" + str(meta.get("judge_fallback"))) if meta.get("judge_fallback") else None,
    )
    return {
        "status": "ok",
        "post_id": int(post["id"]),
        "post_status": "outlined",
        "outline": outline_data,
        "chosen_index": meta.get("chosen_index"),
        "score": meta.get("score"),
        "reason": meta.get("reason"),
        "candidates_count": meta.get("candidates_count"),
        "candidate_previews": meta.get("candidate_previews") or [],
        "judge_fallback": meta.get("judge_fallback"),
    }


# ---------------------------------------------------------------------------
# run_draft
# ---------------------------------------------------------------------------

def _draft_prompt(
    post: sqlite3.Row,
    outline: Any,
    snapshot_text: str,
    guidelines_summary: str,
    recent_ctx_text: str,
    config: Optional[Config] = None,
    *,
    materials_block: str = "",
    now_local: str = "",
    user_notes_block: str = "无",
    length_hint: str = "",
) -> str:
    outline_text = _json_dumps(outline) if not isinstance(outline, str) else outline
    if len(outline_text) > 2500:
        outline_text = outline_text[:2499] + "…"
    ending_hint = _ending_hint_for(post)
    topic_title = (post["topic_title"] or "").strip()
    tag_hint = (
        f"正文必须原样包含话题标签 #{topic_title}（只能有这 1 个 # 话题）"
        if topic_title else "如无指定话题则不硬挂话题标签（不贴合宁可留空）"
    )
    disclaimer_variant = disclaimer_variant_for_format(post["format_type"])
    return prompts_loader.render_prompt(
        "pipeline_draft_user",
        {
            "post_meta": _format_post_meta(post),
            "outline_text": outline_text,
            "snapshot_text": snapshot_text,
            "materials_block": materials_block or _material_block_text([]),
            "user_notes_block": user_notes_block or "无",
            "recent_ctx_text": recent_ctx_text,
            "guidelines_summary": guidelines_summary,
            "ending_hint": ending_hint,
            "tag_hint": tag_hint,
            "now_local": now_local or _now_local_text(config),
            "disclaimer_hint": disclaimer_variant,
            "length_hint": length_hint or length_hint_for_post(post),
        },
        config=config,
    )


def run_draft(
    conn: sqlite3.Connection,
    config: Config,
    llm: Any,
    post_id: int,
    market_fetcher: Optional[Callable[..., Any]] = None,
    *,
    snapshot_override: Optional[Tuple[Dict[str, Any], Optional[str]]] = None,
) -> Dict[str, Any]:
    """拉取实时行情，按骨架生成 2 篇不同口吻初稿并用独立盲评选出更自然的一篇。"""
    started_iso = _now(config)
    started_mono = time.monotonic()
    try:
        post = _get_post(conn, post_id)
    except PipelineError as e:
        _record_step(
            conn, config, STEP_DRAFT, post_id=None, started_iso=started_iso,
            start_monotonic=started_mono, status="error", summary="帖子不存在", error_text=str(e),
        )
        return {"status": "error", "post_id": post_id, "error": str(e)}

    guard = _status_guard(post, action="draft")
    if guard:
        _record_step(
            conn, config, STEP_DRAFT, post_id=int(post["id"]), started_iso=started_iso,
            start_monotonic=started_mono, status="error", summary="状态不允许", error_text=guard,
        )
        return {"status": "error", "post_id": int(post["id"]), "error": guard}

    outline = _json_loads(post["outline_json"], None)
    if not outline:
        err = "缺少 outline_json，请先执行 outline"
        _record_step(
            conn, config, STEP_DRAFT, post_id=int(post["id"]), started_iso=started_iso,
            start_monotonic=started_mono, status="error", summary=err, error_text=err,
        )
        return {"status": "error", "post_id": int(post["id"]), "error": err}

    if snapshot_override is not None and isinstance(snapshot_override, tuple) and len(snapshot_override) == 2:
        snap = snapshot_override[0] if isinstance(snapshot_override[0], dict) else {}
        market_error = snapshot_override[1]
    else:
        snap, market_error = _safe_market_snapshot(config, market_fetcher)
    snapshot_text = format_snapshot_for_prompt(snap)
    if market_error:
        snapshot_text += f"\n注意：实时行情获取失败（{market_error}），请避免写死具体行情数字或明确注明缺失。"

    ctx = get_recent_context(conn, limit=DEFAULT_RECENT_LIMIT)
    ctx_for_prompt = _recent_ctx_excluding(ctx, int(post["id"]))
    guidelines = load_writing_guidelines(config, for_stage="draft")
    now_dt = datetime.now(get_tz(config.tz))
    raw_materials = _recent_materials(conn, limit=20, hours=72, now_dt=now_dt)
    materials = _filter_materials(raw_materials, post, limit=5)
    materials_block = _material_block_text(materials)
    recent_ctx_text = format_recent_context_for_prompt(ctx_for_prompt)
    now_local = _now_local_text(config)
    post_meta = _format_post_meta(post)
    outline_text = _json_dumps(outline)
    length_hint = length_hint_for_post(post)
    notes_res = _select_notes_for_post_safe(
        conn, config, post, snapshot=snap, llm=llm, now=now_dt,
    )
    user_notes_block = notes_res.get("block") or "无"
    notes_error = notes_res.get("error")
    task_prompt = _draft_prompt(
        post, outline, snapshot_text, guidelines.get("summary", ""),
        recent_ctx_text,
        config=config,
        materials_block=materials_block,
        now_local=now_local,
        user_notes_block=user_notes_block,
        length_hint=length_hint,
    )
    judge_context = "\n\n".join([
        "【帖子元信息】\n" + post_meta,
        "【选定骨架】\n" + (outline_text[:1500] + ("…" if len(outline_text) > 1500 else "")),
        "【实时行情快照（数字必须一致，缺失不编造）】\n" + snapshot_text,
        "【本篇相关素材（带日期/来源）】\n" + materials_block,
        "【用户本人真实看盘原话（须保留立场，不可歪曲/编造）】\n" + user_notes_block,
        "【近期钩子/结尾（避免雷同）】\n" + recent_ctx_text,
        "【当前时间与结尾】\n" + now_local + "；" + _ending_hint_for(post),
        "【核心标准】\n像真人交易者、有判断和失效条件、落回 BTC/ETH 或加密影响、$币种只挂正文讲到的资产、"
        "不用冒号标签/问答体、有规范风险提示句；篇幅严格遵守元信息（短帖 ≤500 / 长文 ≤1200）。",
    ])

    try:
        draft_system = prompts_loader.load_prompt("pipeline_draft_system", config)
        draft_rubric = prompts_loader.load_prompt("pipeline_draft_rubric", config)
        picked = llm.generate_candidates_and_pick(
            task_prompt,
            draft_rubric,
            n=2,
            system=draft_system,
            effort="max",
            judge_effort="max",
            judge_context=judge_context,
        )
    except Exception as e:  # noqa: BLE001
        _update_post(conn, int(post["id"]), config, last_error=str(e))
        _release_notes_safe(conn, config, int(post["id"]))
        _record_step(
            conn, config, STEP_DRAFT, post_id=int(post["id"]), started_iso=started_iso,
            start_monotonic=started_mono, status="error", summary="生成初稿失败", error_text=str(e),
        )
        return {"status": "error", "post_id": int(post["id"]), "error": str(e)}

    picked_map = picked if isinstance(picked, Mapping) else {}
    draft_text = _strip_fences(picked_map.get("chosen", ""))
    if not draft_text.strip():
        err = "LLM 返回空初稿"
        _update_post(conn, int(post["id"]), config, last_error=err)
        _release_notes_safe(conn, config, int(post["id"]))
        _record_step(
            conn, config, STEP_DRAFT, post_id=int(post["id"]), started_iso=started_iso,
            start_monotonic=started_mono, status="error", summary=err, error_text=err,
        )
        return {"status": "error", "post_id": int(post["id"]), "error": err}

    try:
        _update_post(
            conn, int(post["id"]), config,
            draft_text=draft_text,
            status="drafted",
            last_error=None,
        )
    except Exception as e:  # noqa: BLE001
        _release_notes_safe(conn, config, int(post["id"]))
        _record_step(
            conn, config, STEP_DRAFT, post_id=int(post["id"]), started_iso=started_iso,
            start_monotonic=started_mono, status="error", summary="写入初稿失败", error_text=str(e),
        )
        return {"status": "error", "post_id": int(post["id"]), "error": str(e)}

    warnings: List[str] = []
    if market_error:
        warnings.append(f"行情快照获取失败：{market_error}")
    if notes_error:
        warnings.append(f"个人观点选材异常（已按无观点处理）：{notes_error}")
    step_status = "warn" if warnings else "ok"
    score = picked_map.get("score")
    chosen_index = picked_map.get("chosen_index")
    cand_list = list(picked_map.get("candidates") or [])
    candidate_previews = [_clip(c, 60) for c in cand_list[:3]]
    judge_fallback = picked_map.get("judge_fallback")
    if judge_fallback:
        warnings.append(f"盲评降级：{judge_fallback}")
    summary = (
        f"生成{max(1, len(cand_list))}篇初稿并盲评选中 #{chosen_index}（score={score}），"
        f"{_js_len(draft_text)}字"
        + ("；候选：" + " | ".join(f"#{i + 1}:{p}" for i, p in enumerate(candidate_previews)) if candidate_previews else "")
    )
    _record_step(
        conn, config, STEP_DRAFT, post_id=int(post["id"]), started_iso=started_iso,
        start_monotonic=started_mono, status="warn" if (warnings or judge_fallback) else "ok",
        summary=summary,
        error_text="; ".join(warnings) if warnings else None,
    )
    return {
        "status": "ok",
        "step_status": "warn" if warnings else "ok",
        "has_warning": bool(warnings),
        "post_id": int(post["id"]),
        "post_status": "drafted",
        "draft_text": draft_text,
        "chars": _js_len(draft_text),
        "chosen_index": chosen_index,
        "score": score,
        "reason": picked_map.get("reason"),
        "candidate_previews": candidate_previews,
        "judge_fallback": judge_fallback,
        "warnings": warnings,
    }


# ---------------------------------------------------------------------------
# run_review
# ---------------------------------------------------------------------------

def _review_prompt(
    post: sqlite3.Row,
    draft_text: str,
    snapshot_text: str,
    guidelines_summary: str,
    ctx: Dict[str, Any],
    materials_block: str,
    now_local: str,
    config: Optional[Config] = None,
    *,
    user_notes_block: str = "无",
    length_hint: str = "",
) -> str:
    recent_posts = ctx.get("recent_posts") or []
    recent_block = _recent_structured_block(recent_posts, limit=10) or "（暂无历史帖子）"
    return prompts_loader.render_prompt(
        "pipeline_review_user",
        {
            "post_date": post["post_date"] or "",
            "target_at": post["target_at"] or "未定",
            "now_local": now_local or _now_local_text(config),
            "post_meta": _format_post_meta(post),
            "draft_text": draft_text,
            "snapshot_text": snapshot_text,
            "materials_block": materials_block,
            "user_notes_block": user_notes_block or "无",
            "recent_block": recent_block,
            "recent_endings": _recent_endings_cn(ctx),
            "guidelines_summary": guidelines_summary,
            "length_hint": length_hint or length_hint_for_post(post),
        },
        config=config,
    )


def _normalize_review_verdict(raw: Any) -> Dict[str, Any]:
    if not isinstance(raw, Mapping):
        return {
            "pass": False,
            "issues": [{
                "type": "format", "severity": "error", "quote": "",
                "problem": "审稿输出不是 JSON 对象", "suggestion": "按格式重新输出",
            }],
            "scores": {},
            "summary": "审稿输出格式异常",
        }
    issues_raw = raw.get("issues")
    if issues_raw is None:
        issues_raw = raw.get("problems")
    issues: List[Dict[str, Any]] = []
    if isinstance(issues_raw, list):
        for it in issues_raw:
            if isinstance(it, Mapping):
                issues.append({
                    "type": str(it.get("type") or "other"),
                    "severity": str(it.get("severity") or "error").strip().lower() or "error",
                    "quote": str(it.get("quote") or ""),
                    "problem": str(it.get("problem") or it.get("issue") or it.get("message") or ""),
                    "suggestion": str(it.get("suggestion") or it.get("fix") or ""),
                })
            elif it not in (None, ""):
                issues.append({
                    "type": "other", "severity": "error", "quote": "",
                    "problem": str(it), "suggestion": "",
                })
    # 只有 error 级问题触发 pass=false；warn 只记录、不阻断通过
    has_error = any(i.get("severity") == "error" for i in issues)
    passed = not has_error

    scores = raw.get("scores") if isinstance(raw.get("scores"), Mapping) else {}
    summary = str(raw.get("summary") or raw.get("reason") or "")
    return {"pass": passed, "issues": issues, "scores": dict(scores), "summary": summary}


def _rewrite_prompt(
    post: sqlite3.Row,
    draft_text: str,
    issues: List[Dict[str, Any]],
    snapshot_text: str,
    guidelines_summary: str,
    config: Optional[Config] = None,
    *,
    recent_ctx_text: str = "",
    outline_text: str = "",
    materials_block: str = "",
    now_local: str = "",
    ending_hint: str = "",
    disclaimer_hint: str = "",
    user_notes_block: str = "无",
    length_hint: str = "",
) -> str:
    issue_lines = []
    for i, it in enumerate(issues or [], start=1):
        issue_lines.append(
            f"{i}. [{it.get('type')}/{it.get('severity')}] 问题：{it.get('problem')}"
            + (f"｜原文：「{_clip(it.get('quote'), 80)}」" if it.get("quote") else "")
            + (f"｜建议：{it.get('suggestion')}" if it.get("suggestion") else "")
        )
    return prompts_loader.render_prompt(
        "pipeline_rewrite_user",
        {
            "post_meta": _format_post_meta(post),
            "draft_text": draft_text,
            "issue_lines": (
                "\n".join(issue_lines)
                if issue_lines
                else "（无 error 级意见；请仅做必要的合规/自然度微调）"
            ),
            "snapshot_text": snapshot_text,
            "materials_block": materials_block or _material_block_text([]),
            "user_notes_block": user_notes_block or "无",
            "recent_ctx_text": recent_ctx_text,
            "outline_text": outline_text or "（未保存骨架，按当前正文结构微调）",
            "now_local": now_local or _now_local_text(config),
            "ending_hint": ending_hint or _ending_hint_for(post),
            "disclaimer_hint": disclaimer_hint or disclaimer_variant_for_format(post["format_type"]),
            "guidelines_summary": guidelines_summary,
            "length_hint": length_hint or length_hint_for_post(post),
        },
        config=config,
    )


def run_review(
    conn: sqlite3.Connection,
    config: Config,
    llm: Any,
    post_id: int,
    max_rounds: int = 3,
    *,
    market_fetcher: Optional[Callable[..., Any]] = None,
    snapshot_override: Optional[Tuple[Dict[str, Any], Optional[str]]] = None,
) -> Dict[str, Any]:
    """独立审稿；未通过且还有轮次时按 error 级 issues 定向重写后复审，最多 max_rounds 轮。"""
    started_iso = _now(config)
    started_mono = time.monotonic()
    try:
        post = _get_post(conn, post_id)
    except PipelineError as e:
        _record_step(
            conn, config, STEP_REVIEW, post_id=None, started_iso=started_iso,
            start_monotonic=started_mono, status="error", summary="帖子不存在", error_text=str(e),
        )
        return {"status": "error", "post_id": post_id, "error": str(e)}

    guard = _status_guard(post, action="review")
    if guard:
        _record_step(
            conn, config, STEP_REVIEW, post_id=int(post["id"]), started_iso=started_iso,
            start_monotonic=started_mono, status="error", summary="状态不允许", error_text=guard,
        )
        return {"status": "error", "post_id": int(post["id"]), "error": guard}

    current_text = str(post["draft_text"] or "").strip()
    if not current_text:
        err = "缺少 draft_text，请先执行 draft"
        _record_step(
            conn, config, STEP_REVIEW, post_id=int(post["id"]), started_iso=started_iso,
            start_monotonic=started_mono, status="error", summary=err, error_text=err,
        )
        return {"status": "error", "post_id": int(post["id"]), "error": err}

    try:
        rounds_max = max(1, int(max_rounds))
    except (TypeError, ValueError):
        rounds_max = 3

    ctx = get_recent_context(conn, limit=DEFAULT_RECENT_LIMIT)
    ctx_for_prompt = _recent_ctx_excluding(ctx, int(post["id"]))
    recent_ctx_text = format_recent_context_for_prompt(ctx_for_prompt)
    guidelines = load_writing_guidelines(config, for_stage="review")
    now_dt = datetime.now(get_tz(config.tz))
    raw_materials = _recent_materials(conn, limit=20, hours=72, now_dt=now_dt)
    materials = _filter_materials(raw_materials, post, limit=5)
    materials_block = _material_block_text(materials)
    now_local = _now_local_text(config)
    if snapshot_override is not None and isinstance(snapshot_override, tuple) and len(snapshot_override) == 2:
        snap = snapshot_override[0] if isinstance(snapshot_override[0], dict) else {}
        market_error = snapshot_override[1]
    else:
        snap, market_error = _safe_market_snapshot(config, market_fetcher)
    snapshot_text = format_snapshot_for_prompt(snap)
    if market_error:
        snapshot_text += (
            f"\n注意：实时行情获取失败（{market_error}），无法核对实时数字；"
            "请重点检查正文是否编造行情数字/是否含糊，并保留这一提醒。"
        )
    outline_raw = post["outline_json"] if "outline_json" in post.keys() else None
    outline_text = str(outline_raw or "")[:2500]
    rewrite_guidelines = load_writing_guidelines(config, for_stage="rewrite")
    length_hint = length_hint_for_post(post)
    notes_res = _select_notes_for_post_safe(
        conn, config, post, snapshot=snap, llm=llm, now=now_dt,
    )
    user_notes_block = notes_res.get("block") or "无"
    notes_error = notes_res.get("error")

    rounds: List[Dict[str, Any]] = []
    final_verdict: Optional[Dict[str, Any]] = None
    try:
        for round_no in range(1, rounds_max + 1):
            review_prompt = _review_prompt(
                post, current_text, snapshot_text, guidelines.get("summary", ""),
                ctx_for_prompt, materials_block, now_local, config=config,
                user_notes_block=user_notes_block, length_hint=length_hint,
            )
            review_system = prompts_loader.load_prompt("pipeline_review_system", config)
            verdict_raw = llm.generate_json(review_prompt, system=review_system, effort="max")
            verdict = _normalize_review_verdict(verdict_raw)
            final_verdict = verdict
            error_issues = [i for i in verdict["issues"] if i.get("severity") == "error"]
            rounds.append({
                "round": round_no,
                "pass": verdict["pass"],
                "issues": verdict["issues"],
                "error_issues": error_issues,
                "scores": verdict["scores"],
                "summary": verdict["summary"],
                "draft_text": current_text,
            })
            if verdict["pass"] or round_no >= rounds_max:
                break
            if not error_issues:
                break  # 只有 warn 级问题不触发返修
            disclaimer_hint = _disclaimer_hint_for(post, current_text)
            rewrite = _rewrite_prompt(
                post, current_text, error_issues, snapshot_text,
                rewrite_guidelines.get("summary", ""),
                config=config,
                recent_ctx_text=recent_ctx_text,
                outline_text=outline_text,
                materials_block=materials_block,
                now_local=now_local,
                ending_hint=_ending_hint_for(post),
                disclaimer_hint=disclaimer_hint,
                user_notes_block=user_notes_block,
                length_hint=length_hint,
            )
            rewrite_system = prompts_loader.load_prompt("pipeline_rewrite_system", config)
            rewrite_res = llm.generate_text(rewrite, system=rewrite_system, effort="max")
            new_text = _strip_fences(_llm_text(rewrite_res)).strip()
            if not new_text:
                raise PipelineError("重写返回空文本")
            # 防止返修模型丢掉原有风险提示句变体（尤其手记 B）
            if detect_disclaimer_variant(new_text) is None:
                if disclaimer_hint:
                    new_text = new_text.rstrip() + "\n\n" + disclaimer_hint
            current_text = new_text
    except Exception as e:  # noqa: BLE001
        _update_post(conn, int(post["id"]), config, last_error=str(e))
        _release_notes_safe(conn, config, int(post["id"]))
        _record_step(
            conn, config, STEP_REVIEW, post_id=int(post["id"]), started_iso=started_iso,
            start_monotonic=started_mono, status="error", summary="审稿/重写失败", error_text=str(e),
        )
        return {"status": "error", "post_id": int(post["id"]), "error": str(e)}

    final_verdict = final_verdict or {"pass": False, "issues": [], "scores": {}, "summary": ""}
    passed = bool(final_verdict.get("pass"))
    all_issues = final_verdict.get("issues") or []
    error_issues = [i for i in all_issues if i.get("severity") == "error"]
    warn_issues = [i for i in all_issues if i.get("severity") != "error"]
    notes: Dict[str, Any] = {
        "reviewed_at": _now(config),
        "pass": passed,
        "rounds_count": len(rounds),
        "max_rounds": rounds_max,
        "issues": all_issues,
        "error_issues": error_issues,
        "warn_issues": warn_issues,
        "scores": final_verdict.get("scores") or {},
        "summary": final_verdict.get("summary") or "",
        "rounds": rounds,
    }
    if market_error:
        notes["market_error"] = market_error
    if notes_error:
        notes["user_notes_error"] = notes_error

    try:
        _update_post(
            conn, int(post["id"]), config,
            draft_text=current_text,
            review_notes_json=_json_dumps(notes),
            status="reviewed",
            last_error=None,
        )
    except Exception as e:  # noqa: BLE001
        _release_notes_safe(conn, config, int(post["id"]))
        _record_step(
            conn, config, STEP_REVIEW, post_id=int(post["id"]), started_iso=started_iso,
            start_monotonic=started_mono, status="error", summary="写入审稿结果失败", error_text=str(e),
        )
        return {"status": "error", "post_id": int(post["id"]), "error": str(e)}

    issue_count = len(all_issues)
    step_status = "ok" if passed else "warn"
    summary = f"审稿 {len(rounds)}/{rounds_max} 轮，pass={passed}，问题 {issue_count} 个（error {len(error_issues)} / warn {len(warn_issues)}）"
    _record_step(
        conn, config, STEP_REVIEW, post_id=int(post["id"]), started_iso=started_iso,
        start_monotonic=started_mono, status=step_status, summary=summary,
        error_text=None if passed else f"审稿未通过，剩余 {issue_count} 个问题",
    )
    return {
        "status": "ok" if passed else "warn",
        "post_id": int(post["id"]),
        "post_status": "reviewed",
        "pass": passed,
        "rounds": len(rounds),
        "max_rounds": rounds_max,
        "issues": all_issues,
        "error_issues": error_issues,
        "warn_issues": warn_issues,
        "scores": final_verdict.get("scores") or {},
        "summary": final_verdict.get("summary") or "",
        "draft_text": current_text,
        "review_notes": notes,
        "warnings": (
            ([f"行情快照获取失败：{market_error}"] if market_error else [])
            + ([f"个人观点选材异常（已按无观点处理）：{notes_error}"] if notes_error else [])
        ),
    }


# ---------------------------------------------------------------------------
# run_gate（纯 Python、零 AI 硬校验）
# ---------------------------------------------------------------------------

def _topic_info_alive(info: Any) -> bool:
    """判断 orbit.api.topic_info 返回值是否说明话题仍在线。"""
    if not info:
        return False
    if isinstance(info, Mapping):
        for key in ("isAlive", "is_alive", "online", "alive", "status"):
            if key in info and info[key] is not None:
                val = info[key]
                if isinstance(val, bool):
                    return val
                if isinstance(val, (int, float)):
                    return bool(val)
                if isinstance(val, str):
                    s = val.strip().lower()
                    if s in ("1", "true", "yes", "alive", "online", "ok", "active"):
                        return True
                    if s in ("0", "false", "no", "dead", "offline", "off", "removed", "inactive"):
                        return False
        if any(info.get(k) not in (None, "") for k in ("id", "topicId", "activityKey", "title")):
            return True
        return False
    return bool(info)


def _default_api_module():
    from orbit import api as orbit_api
    return orbit_api


def _run_lint(text: str) -> Dict[str, Any]:
    """只 import 调用 orbit.cli.lint_text，不修改 orbit/。"""
    from orbit.cli import lint_text
    return lint_text(text)


# 冒号标签精准判定（gate 层二次校验，不动 orbit/cli.py）：
# orbit.cli.lint_text 的行首正则 `^\s*([^\n：:]{1,12})[：:]` 会把
# 「拆开更直白。OKX 16:45」「今天 16:00 的结算」「#话题：标题」误判为冒号标签。
# 这里基于正文重新判定：放行时间戳、话题标签内部冒号、带断句符或较长的正文句；
# 仍硬拦截真正的行首短冒号标签与已知标签词 + 冒号。
_COLON_KNOWN_LABELS = (
    "我的看法", "我的判断", "我的观点", "我的计划", "我的结论", "说人话", "简单来说",
    "一句话", "先说结论", "划重点", "总结", "结论", "注意", "提醒", "原因", "答案",
    "问题", "建议", "目标", "看法", "判断",
)
_COLON_KNOWN_LABEL_RE = re.compile(
    r"(?:" + "|".join(re.escape(w) for w in _COLON_KNOWN_LABELS) + r")[：:]"
)
_COLON_TIME_RE = re.compile(r"(?<!\d)\d{1,2}\s*([：:])\s*\d{2}(?!\d)")
_COLON_HASHTAG_RE = re.compile(r"#[^\s#]+")
_COLON_SENTENCE_BREAK_CHARS = "。！？!?；;…"
_COLON_SHORT_LABEL_MAX_LEN = 12
_COLON_LABEL_HINT = "（改成自然口语过渡，如「我觉得…」「说白了…」，禁用 xx：式标签）"


def detect_colon_labels(text: Any) -> List[str]:
    """精准识别正文里的冒号标签/冒号小标题，返回命中的标签描述列表（去重保序）。"""
    s = str(text or "")
    if not s.strip():
        return []
    hits: List[str] = []
    tag_spans = [(m.start(), m.end()) for m in _COLON_HASHTAG_RE.finditer(s)]
    time_colons = {m.start(1) for m in _COLON_TIME_RE.finditer(s)}

    # 1) 已知标签词 + 冒号（全文扫描，先屏蔽话题标签内部，避免「#交易建议：…」误杀）
    masked_chars = list(s)
    for start, end in tag_spans:
        for i in range(start, min(end, len(masked_chars))):
            if masked_chars[i] not in "\r\n":
                masked_chars[i] = " "
    masked = "".join(masked_chars)
    for m in _COLON_KNOWN_LABEL_RE.finditer(masked):
        hits.append(m.group(0))

    # 2) 行首短冒号标签
    pos = 0
    for raw_line in s.splitlines(keepends=True):
        line = raw_line.rstrip("\r\n")
        line_start = pos
        pos += len(raw_line)
        stripped = line.lstrip()
        if not stripped:
            continue
        lead = len(line) - len(stripped)
        colon_idx = -1
        for i, ch in enumerate(stripped):
            if ch in "：:":
                colon_idx = i
                break
        if colon_idx < 0:
            continue
        abs_colon = line_start + lead + colon_idx
        prefix = stripped[:colon_idx].strip()
        # 放行 1：话题标签内部冒号（如 #美股资产年终复盘：2027第一波行情花落谁家？）
        if any(start <= abs_colon < end for start, end in tag_spans):
            continue
        # 放行 2：HH:MM 时间戳（如 OKX 16:45 快照 / 今天 16:00 的结算）
        if abs_colon in time_colons:
            continue
        # 放行 2.1：URL 协议头（http:// / https://）不是冒号标签
        if s[abs_colon:abs_colon + 3] in ("://", "：//"):
            continue
        # 放行 3：冒号前已超过短标签长度（正文长句）
        if len(prefix) > _COLON_SHORT_LABEL_MAX_LEN:
            continue
        # 放行 4：冒号前含句号/问号/感叹号/分号等断句符（如 拆开更直白。OKX 16:45）
        if any(ch in prefix for ch in _COLON_SENTENCE_BREAK_CHARS):
            continue
        # 放行 5：空前缀或纯数字/点/横线/空格
        if not prefix or re.fullmatch(r"[0-9:.\-\s]+", prefix):
            continue
        hits.append(prefix + "：")
    return list(dict.fromkeys(hits))


def format_colon_label_error(hits: Sequence[str]) -> str:
    uniq = list(dict.fromkeys(str(h) for h in hits if str(h)))
    return "冒号标签/冒号小标题：" + "、".join(uniq[:5]) + _COLON_LABEL_HINT


def run_gate(
    conn: sqlite3.Connection,
    config: Config,
    post_id: int,
    api_client: Any = None,
    check_topic_online: bool = True,
    allow_failed_review: bool = False,
) -> Dict[str, Any]:
    """纯 Python 硬校验 gate：全部 error 为 0 才写 final_text 并置 status='ready'。"""
    started_iso = _now(config)
    started_mono = time.monotonic()
    try:
        post = _get_post(conn, post_id)
    except PipelineError as e:
        _record_step(
            conn, config, STEP_GATE, post_id=None, started_iso=started_iso,
            start_monotonic=started_mono, status="error", summary="帖子不存在", error_text=str(e),
        )
        return {"status": "error", "post_id": post_id, "passed": False, "error": str(e)}

    pid = int(post["id"])
    guard = _status_guard(post, action="gate")
    if guard:
        _record_step(
            conn, config, STEP_GATE, post_id=pid, started_iso=started_iso,
            start_monotonic=started_mono, status="error", summary="状态不允许", error_text=guard,
        )
        return {"status": "error", "post_id": pid, "passed": False, "error": guard}

    text = str(post["draft_text"] or post["final_text"] or "").strip()
    errors: List[str] = []
    warnings: List[str] = []
    infos: List[str] = []

    def _row(key: str, default: Any = None) -> Any:
        try:
            return post[key]
        except (KeyError, IndexError, TypeError):
            return default

    # 0) 审稿结论兜底：review_notes_json.pass=false 默认拦截，防止绕过审稿直接 gate
    review_notes_pass: Optional[bool] = None
    review_notes = _json_loads(_row("review_notes_json"), None)
    if isinstance(review_notes, Mapping) and "pass" in review_notes:
        review_notes_pass = bool(review_notes.get("pass"))
        if review_notes_pass is False and not allow_failed_review:
            errors.append(
                "审稿未通过（review_notes_json.pass=false），禁止直接 gate → ready；"
                "如确需人工放行请显式传 allow_failed_review=True"
            )
        elif review_notes_pass is False and allow_failed_review:
            warnings.append("审稿未通过但 allow_failed_review=True，已人工放行")

    # 1) 复用 orbit.cli.lint_text
    #    注意：orbit.cli 是短帖发布器，硬编码 500 字上限；长文试验（post_kind=long）由
    #    本函数按 LONG_POST_MAX_CHARS 自行校验，因此这里过滤掉 lint 的短帖过长报错。
    post_kind = post_kind_of(post)
    max_chars = max_chars_for_post_kind(post_kind)
    lint_res: Dict[str, Any] = {"errors": [], "warnings": [], "infos": [], "stats": {}}
    try:
        lint_res = _run_lint(text) or lint_res
    except Exception as e:  # noqa: BLE001
        errors.append(f"lint 执行失败：{e}")
    lint_errors = [str(x) for x in (lint_res.get("errors") or [])]
    # 冒号标签：orbit.cli 的粗暴行首正则会误杀时间/话题标签内部冒号，
    # 这里丢弃它的冒号标签 error，改由 detect_colon_labels 基于正文精准二次判定。
    lint_colon_errors = [e for e in lint_errors if e.startswith("冒号标签/冒号小标题")]
    lint_errors = [e for e in lint_errors if not e.startswith("冒号标签/冒号小标题")]
    if post_kind == "long":
        lint_errors = [e for e in lint_errors if "正文过长" not in e]
    errors.extend(lint_errors)
    colon_hits = detect_colon_labels(text)
    if colon_hits:
        errors.append(format_colon_label_error(colon_hits))
    warnings.extend(str(x) for x in (lint_res.get("warnings") or []))
    infos.extend(str(x) for x in (lint_res.get("infos") or []))
    stats = dict(lint_res.get("stats") or {})

    # 2) 字数：短帖 ≤500（严格不变）；长文试验 post_kind=long ≤1200（JS UTF-16 码元）
    js_len = _js_len(text)
    if js_len > max_chars and not any("过长" in e or "超长" in e for e in errors):
        errors.append(
            f"字数超限：{js_len} 字（上限 {max_chars}，JS UTF-16 码元；post_kind={post_kind}）"
        )
    if not text:
        if not any("正文为空" in e for e in errors):
            errors.append("正文为空")
    if post_kind == "long" and js_len > POST_MAX_CHARS:
        warnings.append(
            f"长文试验帖 {js_len} 字超过短帖发布器上限 {POST_MAX_CHARS} 字：orbit post 仅支持短帖，"
            "自动发布会拦截；请人工用 orbit article 发布或保留 ready 供审阅"
        )

    # 3) 风险提示句：按 format_type 校验规范常量（普通版 / 手记 B 版，含 ⚠️）
    disc_ok, disc_msg = check_disclaimer(text, _row("format_type"))
    has_risk = disc_ok
    if not disc_ok:
        if any("风险提示" in e for e in errors):
            # lint 已经报了缺句；若只是变体不符再补一条明确说明
            if detect_disclaimer_variant(text) is not None or "不构成投资建议" in text:
                errors.append(disc_msg)
        else:
            errors.append(disc_msg)
    disclaimer_variant = detect_disclaimer_variant(text)

    # 4) $币种 ≤3 / 相关性；#话题 ≤1 且正文原样包含登记话题（剥离紧跟标点）
    cash_tags = extract_cash_tags(text)
    if len(cash_tags) > MAX_CASH_TAGS and not any("币种标签过多" in e for e in errors):
        errors.append(f"币种标签过多：{len(cash_tags)} 个（最多 {MAX_CASH_TAGS}）：{', '.join(cash_tags)}")
    irrelevant_cash = find_irrelevant_cash_tags(text)
    if irrelevant_cash:
        errors.append(
            "币种标签与正文无关（正文没讲到对应资产）："
            + ", ".join(irrelevant_cash)
            + "（禁止为凑标签挂无关的 $BTC/$ETH）"
        )
    topic_id = str(_row("topic_id")).strip() if _row("topic_id") not in (None, "") else None
    topic_title = str(_row("topic_title")).strip() if _row("topic_title") not in (None, "") else None
    topic_title_clean = topic_title.lstrip("#").strip() if topic_title else None
    expected_tag = f"#{topic_title_clean}" if topic_title_clean else None
    # 传入登记话题标签：标题本身以 ？/！ 结尾时不被 TRAILING_TAG_PUNCT 裁掉
    hash_tags = extract_hash_tags(text, expected_tag=expected_tag)
    if len(hash_tags) > MAX_TOPIC_TAGS and not any("话题标签过多" in e for e in errors):
        errors.append(f"话题标签过多：{len(hash_tags)} 个（最多 {MAX_TOPIC_TAGS}）：{', '.join(hash_tags)}")

    if expected_tag:
        if expected_tag not in text:
            errors.append(f"正文未原样包含登记话题标签：{expected_tag}")
        for ht in hash_tags:
            if ht != expected_tag:
                errors.append(f"正文话题标签与登记话题不一致：{ht}（应为 {expected_tag}）")
    elif hash_tags:
        warnings.append("正文含 #话题 但帖子未登记 topic_title，请确认话题标题与 topic_id")
    if topic_title_clean and not topic_id:
        warnings.append("登记了 topic_title 但缺少 topic_id：发布时只能传 --topic，activityKey 可能为空")
    if topic_id and topic_id in AVOID_TOPIC_IDS:
        warnings.append(f"话题 {topic_id} 属于常驻活动话题（123/157），自动排期不推荐，请确认贴合度")
    topic_source = str(_row("topic_source") or "").strip()
    if (topic_id or topic_title_clean) and topic_source not in _TOPIC_SOURCES:
        warnings.append(f"topic_source 缺失或不在约定取值内：{topic_source or '空'}")

    # 4.1) 引流 / 诱导互动 / 祈使句荐单 / 红线词
    outreach_hits = find_forbidden_outreach(text)
    if outreach_hits:
        errors.append("命中引流/诱导互动/违规词：" + "、".join(outreach_hits))
    imperative_hits = find_imperative_trade(text)
    if imperative_hits:
        errors.append(
            "疑似祈使句荐单/目标收益：" + "、".join(imperative_hits)
            + "（只写第一人称条件计划，不写命令句/目标收益）"
        )
    redline_hits = find_redline_finance(text)
    if redline_hits and not any(("红线词" in e or "稳赚" in e) for e in errors):
        errors.append("红线词：" + "、".join(redline_hits))

    # 4.2) 问答体启发性检查
    qa = detect_qa_style(text)
    if qa.get("explicit"):
        errors.append("检测到问答体/Q&A 格式（如 问：…答：… / Q：…A：…），请改成自然叙述")
    elif int(qa.get("self_qa_run") or 0) >= 3:
        warnings.append(f"疑似连续自问自答 {qa.get('self_qa_run')} 组，建议改成自然叙述")

    # 5) 话题累计使用次数 < 2（统一窗口，排除本篇）
    try:
        usage_count = topic_usage_count(
            conn,
            topic_id=topic_id,
            topic_title=topic_title_clean,
            exclude_post_id=pid,
        )
    except Exception as e:  # noqa: BLE001
        usage_count = 0
        warnings.append(f"话题累计次数查询失败：{e}")
    if (topic_id or topic_title_clean) and usage_count >= 2:
        errors.append(
            f"话题累计已使用 {usage_count} 次（≥2），按规范需更换话题：{topic_title_clean or topic_id}"
        )

    # 6) 话题存活检查
    db_topic = None
    if topic_id or topic_title_clean:
        try:
            if topic_id:
                db_topic = conn.execute(
                    "SELECT topic_id, title, is_alive FROM topics WHERE topic_id = ?", (topic_id,)
                ).fetchone()
            if db_topic is None and topic_title_clean:
                db_topic = conn.execute(
                    "SELECT topic_id, title, is_alive FROM topics WHERE title = ?", (topic_title_clean,)
                ).fetchone()
        except Exception:  # noqa: BLE001
            db_topic = None
    topic_alive: Optional[bool] = None
    online_checked = False
    if db_topic is not None:
        topic_alive = bool(int(db_topic["is_alive"] or 0))
        if not topic_alive:
            errors.append(f"话题已标记下架（topics.is_alive=0）：{topic_title_clean or topic_id}")

    if topic_id and check_topic_online:
        online_checked = True
        try:
            client = api_client or _default_api_module()
            info = client.topic_info(topic_id)
            info_alive = _topic_info_alive(info)
            if info_alive:
                topic_alive = True
            else:
                topic_alive = False
                errors.append(f"话题线上校验未通过（疑似已下架）：{topic_id} {topic_title_clean or ''}".strip())
        except Exception as e:  # noqa: BLE001
            if db_topic is None:
                warnings.append(f"话题线上校验失败且本地无记录，无法确认存活：{_clip(e, 120)}")
            else:
                warnings.append(f"话题线上校验失败，已回退 topics.is_alive={int(db_topic['is_alive'] or 0)}：{_clip(e, 120)}")
    elif topic_id and not check_topic_online:
        if db_topic is None:
            warnings.append("未做线上话题校验且本地无话题记录（offline 模式）")

    # 7) 与最近 20 篇相似度检查
    recent_texts = _recent_post_texts(conn, limit=SIMILARITY_RECENT_LIMIT, exclude_post_id=pid)
    sim = check_similarity(text, recent_texts)
    if sim.get("blocked"):
        errors.append(
            f"与最近帖子相似度过高：max_similarity={sim.get('max_similarity')}"
            f"（命中帖子 #{sim.get('matched_post_id')}，阈值 {sim.get('thresholds', {}).get('block')}）"
        )
    elif sim.get("warn"):
        warnings.append(
            f"与近期帖子相似度偏高：max_similarity={sim.get('max_similarity')}，"
            f"max_hook_similarity={sim.get('max_hook_similarity')}"
        )

    # 8) 结尾一致性：剥离标签/免责后最后一句与 ending_type 比对；连续 3 条问句收尾升级为 error
    body_sentence = last_body_sentence(text)
    ending_derived = normalize_ending(None, text)
    ending_registered_raw = str(_row("ending_type") or "").strip()
    ending_registered = normalize_ending(ending_registered_raw, None) if ending_registered_raw else None
    if ending_registered and ending_derived != ending_registered:
        warnings.append(
            f"正文最后一句（{_clip(body_sentence, 40)}）归属为"
            f"{'问句' if ending_derived == 'question' else '陈述'}，与登记结尾类型"
            f"「{ending_registered_raw}」不一致"
        )
    if ending_derived == "question":
        try:
            gate_ctx = get_recent_context(conn, limit=5)
            recent_two = list(gate_ctx.get("recent_endings") or [])[:2]
        except Exception:  # noqa: BLE001
            recent_two = []
        if len(recent_two) >= 2 and all(e == "question" for e in recent_two[:2]):
            errors.append("连续 3 条帖子以问句收尾（最近 2 条 + 本篇），请改为陈述收尾")

    # 9) 配图一致性：has_images=1 必须有有效配图（gate 阶段允许尚未自动截图，但会给 warning；
    #    发布前 publisher 会硬拦截）
    has_images_flag = 1 if _int_or_zero_safe(_row("has_images")) else 0
    try:
        image_paths = media_mod.parse_image_paths(post)
    except Exception:  # noqa: BLE001
        image_paths = []
    image_valid_ok: Optional[bool] = None
    if has_images_flag:
        if not image_paths:
            warnings.append("has_images=1 但尚无配图（需在发布前完成自动截图，否则 publisher 会拦截发布）")
        else:
            try:
                img_res = media_mod.validate_images(image_paths, base_dir=config.root_dir)
                image_valid_ok = bool(img_res.get("ok"))
                if not image_valid_ok:
                    errors.append(
                        "has_images=1 但配图校验未通过："
                        + ("; ".join(str(x) for x in (img_res.get("errors") or [])) or "未知错误")
                    )
            except Exception as e:  # noqa: BLE001
                warnings.append(f"配图校验异常：{_clip(e, 120)}")
    else:
        image_valid_ok = True

    # 10) 周日结算前 24h 窗口禁止爆料/吃瓜/争议帖
    settlement_hit = False
    target_ref = _row("target_at") or _row("post_date")
    if is_settlement_window(target_ref, getattr(config, "tz", None)) and is_gossip_content(
        _row("format_type"), _row("summary")
    ):
        settlement_hit = True
        errors.append("周日 00:00–23:59（UTC+8）结算前 24h 窗口内不得发布爆料/吃瓜/争议帖")

    # 11) 相对时间词弱校验（只报明确带日期的明显矛盾）
    rel_issues = relative_time_issues(text, _row("post_date") or target_ref, getattr(config, "tz", None))
    warnings.extend(rel_issues)

    errors = list(dict.fromkeys(errors))
    warnings = list(dict.fromkeys(warnings))
    infos = list(dict.fromkeys(infos))
    passed = len(errors) == 0

    report: Dict[str, Any] = {
        "checked_at": _now(config),
        "post_id": pid,
        "passed": passed,
        "errors": errors,
        "warnings": warnings,
        "infos": infos,
        "stats": {
            "chars": js_len,
            "post_kind": post_kind,
            "max_chars": max_chars,
            "cash_count": len(cash_tags),
            "cash_tags": cash_tags,
            "irrelevant_cash_tags": irrelevant_cash,
            "hash_count": len(hash_tags),
            "hash_tags": hash_tags,
            "has_risk_disclaimer": has_risk,
            "disclaimer_variant": disclaimer_variant,
            "ending_derived": ending_derived,
            "has_images": has_images_flag,
            "image_count": len(image_paths),
        },
        "checks": {
            "lint": {
                "errors": list(lint_res.get("errors") or []),
                "warnings": list(lint_res.get("warnings") or []),
                "infos": list(lint_res.get("infos") or []),
                "stats": stats,
            },
            "colon_labels": {
                # orbit.cli 的原始冒号标签 error 仅保留在 lint.errors 供排查；
                # gate 实际结论以精准二次判定 hits 为准。
                "orbit_errors": lint_colon_errors,
                "hits": colon_hits,
                "ok": not colon_hits,
            },
            "length": {"chars": js_len, "max": max_chars, "post_kind": post_kind, "ok": js_len <= max_chars},
            "compliance": {
                "risk_disclaimer_ok": has_risk,
                "disclaimer_variant": disclaimer_variant,
                "review_notes_pass": review_notes_pass,
                "outreach_hits": outreach_hits,
                "imperative_trade_hits": imperative_hits,
                "qa": qa,
                "settlement_gossip_blocked": settlement_hit,
            },
            "tags": {
                "cash_tags": cash_tags,
                "cash_count": len(cash_tags),
                "irrelevant_cash_tags": irrelevant_cash,
                "hash_tags": hash_tags,
                "hash_count": len(hash_tags),
                "expected_topic_tag": expected_tag,
            },
            "topic": {
                "topic_id": topic_id,
                "topic_title": topic_title_clean,
                "topic_source": topic_source or None,
                "usage_count": usage_count,
                "alive": topic_alive,
                "online_checked": online_checked,
                "db_record": bool(db_topic is not None),
            },
            "ending": {
                "registered": ending_registered,
                "derived": ending_derived,
                "last_sentence": _clip(body_sentence, 80),
            },
            "images": {
                "has_images": has_images_flag,
                "count": len(image_paths),
                "valid": image_valid_ok,
            },
            "relative_time": {"issues": rel_issues},
            "similarity": sim,
        },
    }

    report_json = _json_dumps(report)
    marked_note_ids: List[int] = []
    try:
        if passed:
            _update_post(
                conn, pid, config,
                final_text=text,
                status="ready",
                gate_report_json=report_json,
                last_error=None,
            )
            # 进入 ready 后才正式消费引用的个人观点（used / used_post_id / used_at）
            try:
                marked_note_ids = user_notes_mod.mark_post_notes_used(
                    conn, pid, config=config, now=_now(config),
                )
            except Exception:  # noqa: BLE001
                marked_note_ids = []
        else:
            _update_post(
                conn, pid, config,
                final_text=None,
                status="reviewed",
                gate_report_json=report_json,
                last_error="; ".join(errors)[:1000],
            )
    except Exception as e:  # noqa: BLE001
        _record_step(
            conn, config, STEP_GATE, post_id=pid, started_iso=started_iso,
            start_monotonic=started_mono, status="error", summary="写入 gate 结果失败", error_text=str(e),
        )
        return {"status": "error", "post_id": pid, "passed": False, "error": str(e)}

    if passed:
        _record_step(
            conn, config, STEP_GATE, post_id=pid, started_iso=started_iso,
            start_monotonic=started_mono, status="ok",
            summary=f"gate 通过：{js_len}字，话题={topic_title_clean or '无'}，相似度={sim.get('max_similarity')}",
        )
        return {
            "status": "ok",
            "post_id": pid,
            "passed": True,
            "post_status": "ready",
            "final_text": text,
            "errors": [],
            "warnings": warnings,
            "infos": infos,
            "report": report,
            "post_kind": post_kind,
            "max_chars": max_chars,
            "marked_user_note_ids": marked_note_ids,
        }

    _record_step(
        conn, config, STEP_GATE, post_id=pid, started_iso=started_iso,
        start_monotonic=started_mono, status="warn",
        summary=f"gate 拦截：{len(errors)} 个错误，停留 reviewed",
        error_text="; ".join(errors)[:1000],
    )
    return {
        "status": "blocked",
        "post_id": pid,
        "passed": False,
        "post_status": "reviewed",
        "final_text": None,
        "errors": errors,
        "warnings": warnings,
        "infos": infos,
        "report": report,
    }


def _int_or_zero_safe(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


# ---------------------------------------------------------------------------
# run_prepare
# ---------------------------------------------------------------------------

def _call_capture_fn(
    fn: Callable[..., Any],
    conn: sqlite3.Connection,
    config: Config,
    post_id: int,
    *,
    snapshot: Any = None,
    market_fetcher: Any = None,
) -> Any:
    """兼容 (conn, config, post_id) / (conn, config, **ctx) / () 等截图回调写法。"""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return fn(conn, config, post_id)
    params = sig.parameters
    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    has_var_pos = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params.values())
    positional = [
        p for p in params.values()
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    if has_var_pos or len(positional) >= 2:
        args: List[Any] = [conn, config]
    elif len(positional) == 1:
        args = [conn]
    else:
        args = []
    consumed = {p.name for p in positional[: len(args)]}
    kwargs: Dict[str, Any] = {}
    extras = {
        "post_id": int(post_id),
        "now": _now(config),
        "snapshot": snapshot,
        "market_fetcher": market_fetcher,
    }
    for key, value in extras.items():
        if key in consumed:
            continue
        if has_var_kw or key in params:
            kwargs[key] = value
    return fn(*args, **kwargs)


def run_prepare(
    conn: sqlite3.Connection,
    config: Config,
    llm: Any,
    post_id: int,
    *,
    market_fetcher: Optional[Callable[..., Any]] = None,
    api_client: Any = None,
    max_review_rounds: int = 3,
    check_topic_online: bool = True,
    capture_fn: Any = None,
) -> Dict[str, Any]:
    """按顺序串联 outline -> draft -> review -> gate；任一步失败立即中止并保留当前状态。"""
    started_iso = _now(config)
    started_mono = time.monotonic()
    steps: Dict[str, Any] = {}

    def _current_status() -> Optional[str]:
        try:
            row = conn.execute("SELECT status FROM posts WHERE id = ?", (int(post_id),)).fetchone()
            return row["status"] if row is not None else None
        except Exception:  # noqa: BLE001
            return None

    def _finish(status: str, failed_step: Optional[str], payload: Dict[str, Any], summary: str) -> Dict[str, Any]:
        step_status = "warn" if status == "blocked" else status
        _record_step(
            conn, config, STEP_PREPARE, post_id=int(post_id) if str(post_id).isdigit() else None,
            started_iso=started_iso, start_monotonic=started_mono, status=step_status,
            summary=summary,
            error_text=payload.get("error") or (payload.get("errors") or [None])[0] if status in ("error", "blocked") else None,
        )
        out = dict(payload)
        out.update({
            "status": status,
            "post_id": post_id,
            "failed_step": failed_step,
            "post_status": _current_status(),
            "steps": steps,
        })
        return out

    # 同一 prepare 会话复用同一份行情快照，消除 outline/draft/review 之间的价格漂移误杀
    snapshot_override = _safe_market_snapshot(config, market_fetcher)
    outline_snapshot = snapshot_override
    res = run_outline(
        conn, config, llm, post_id,
        market_fetcher=market_fetcher,
        snapshot_override=outline_snapshot,
    )
    steps["outline"] = res
    if res.get("status") != "ok":
        return _finish("error", "outline", {"error": res.get("error") or "outline 失败"}, "prepare 在 outline 中止")

    res = run_draft(
        conn, config, llm, post_id,
        market_fetcher=market_fetcher,
        snapshot_override=snapshot_override,
    )
    steps["draft"] = res
    if res.get("status") != "ok":
        return _finish("error", "draft", {"error": res.get("error") or "draft 失败"}, "prepare 在 draft 中止")

    res = run_review(
        conn, config, llm, post_id,
        max_rounds=max_review_rounds,
        market_fetcher=market_fetcher,
        snapshot_override=snapshot_override,
    )
    steps["review"] = res
    if res.get("status") == "error":
        return _finish("error", "review", {"error": res.get("error") or "review 失败"}, "prepare 在 review 中止")
    if not res.get("pass"):
        return _finish(
            "warn", "review",
            {"error": "审稿未通过（已保留 reviewed 状态，可单步重试）", "issues": res.get("issues") or []},
            f"prepare 停在 review：审稿 {res.get('rounds')} 轮未通过",
        )

    res = run_gate(
        conn, config, post_id,
        api_client=api_client,
        check_topic_online=check_topic_online,
    )
    steps["gate"] = res
    if res.get("status") == "error":
        return _finish("error", "gate", {"error": res.get("error") or "gate 异常"}, "prepare 在 gate 异常中止")
    if not res.get("passed"):
        return _finish(
            "blocked", "gate",
            {"error": res.get("error"), "errors": res.get("errors") or []},
            f"prepare 停在 gate：{len(res.get('errors') or [])} 个错误",
        )

    gate_warnings: List[str] = list(res.get("warnings") or [])
    draft_warnings = list(steps.get("draft", {}).get("warnings") or [])
    review_warnings = list(steps.get("review", {}).get("warnings") or [])
    payload: Dict[str, Any] = {
        "final_text": res.get("final_text"),
        "warnings": gate_warnings + draft_warnings + review_warnings,
    }
    summary = "prepare 全流程通过，已停在 ready（未发帖）"

    # 长文试验（post_kind=long）：gate 通过后不自动发，标为「待人工审核」，
    # 由 TG 推送全文 + 通过/不发/改短帖按钮（publish 循环会跳过 pending 的长文）。
    is_long = False
    try:
        post_row_for_kind = _get_post(conn, post_id)
        is_long = post_kind_of(post_row_for_kind) == "long"
    except PipelineError:
        is_long = False
    if is_long:
        title = derive_article_title(post_row_for_kind)
        try:
            _update_post(
                conn, int(post_id), config,
                approval_status="pending",
                article_title=title,
            )
            payload["approval_status"] = "pending"
            payload["article_title"] = title
        except Exception as e:  # noqa: BLE001
            payload["approval_status_error"] = f"{type(e).__name__}: {e}"

    # 可选自动截图：gate 通过且 has_images=1、image_paths_json 为空、功能开启时尝试。
    # 至少截到 2 张合格图片才算成功；不足 2 张不回滚 ready 文本，
    # 只在 warnings / 返回值 / step_runs 标注（后续到点发布前调度器会再次尝试）。
    if capture_fn is not False:
        try:
            post_row = conn.execute(
                "SELECT * FROM posts WHERE id = ?", (int(post_id),)
            ).fetchone()
        except Exception:  # noqa: BLE001
            post_row = None
        if post_row is not None and capture_mod.needs_auto_capture(post_row, config):
            cap_res: Any
            try:
                cap_callable = (
                    capture_mod.capture_for_post if capture_fn is None else capture_fn
                )
                cap_snapshot: Any = None
                if isinstance(snapshot_override, tuple) and snapshot_override:
                    cap_snapshot = snapshot_override[0]
                elif isinstance(snapshot_override, dict):
                    cap_snapshot = snapshot_override
                cap_res = _call_capture_fn(
                    cap_callable, conn, config, int(post_id),
                    snapshot=cap_snapshot,
                    market_fetcher=market_fetcher or capture_mod.default_market_fetcher,
                )
            except Exception as e:  # noqa: BLE001
                cap_res = {
                    "ok": False,
                    "paths": [],
                    "errors": [f"{type(e).__name__}: {e}"],
                    "warnings": [],
                    "targets": [],
                }
            if not isinstance(cap_res, Mapping):
                cap_res = {
                    "ok": bool(cap_res),
                    "paths": [],
                    "errors": [] if cap_res else ["截图结果异常"],
                    "warnings": [],
                    "targets": [],
                }
            cap_info = dict(cap_res)
            steps["capture"] = cap_info
            payload["capture"] = cap_info
            cap_paths = list(cap_info.get("paths") or [])
            cap_warnings = [str(w) for w in (cap_info.get("warnings") or [])]
            cap_ok = (
                bool(cap_info.get("ok"))
                and len(cap_paths) >= capture_mod.MIN_CAPTURE_PATHS
            )
            payload["capture_failed"] = not cap_ok
            payload["capture_ok"] = cap_ok
            if cap_ok:
                payload["image_paths"] = cap_paths
                payload["warnings"] = gate_warnings + draft_warnings + review_warnings + cap_warnings
                summary = (
                    f"prepare 全流程通过，已停在 ready（未发帖，自动截图 {len(cap_paths)} 张）"
                )
            else:
                cap_errors = [str(e) for e in (cap_info.get("errors") or []) if str(e)]
                if not cap_errors and cap_paths:
                    cap_errors = [
                        f"只截到 {len(cap_paths)} 张（至少需要 "
                        f"{capture_mod.MIN_CAPTURE_PATHS} 张）"
                    ]
                reason_text = "；".join(cap_errors) if cap_errors else "未知错误"
                warn = f"自动截图失败（未写入配图路径，ready 文本保留）：{reason_text}"
                payload["warnings"] = gate_warnings + draft_warnings + review_warnings + [warn] + cap_warnings
                summary = "prepare 全流程通过，已停在 ready（未发帖；自动截图失败已记 warning）"

    if is_long and payload.get("approval_status") == "pending":
        cap_note = ""
        if payload.get("capture_ok"):
            cap_note = f"，自动截图 {len(payload.get('image_paths') or [])} 张"
        summary = (
            f"prepare 全流程通过：长文待 TG 审核（标题：{payload.get('article_title')}"
            f"{cap_note}；未发帖）"
        )

    return _finish("ok", None, payload, summary)


__all__ = [
    "PipelineError",
    "plan_day",
    "run_outline",
    "run_draft",
    "run_review",
    "run_gate",
    "detect_colon_labels",
    "format_colon_label_error",
    "derive_article_title",
    "is_long_post_day",
    "run_prepare",
    "STEP_PLAN",
    "STEP_OUTLINE",
    "STEP_DRAFT",
    "STEP_REVIEW",
    "STEP_GATE",
    "STEP_PREPARE",
]
