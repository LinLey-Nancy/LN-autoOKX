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
from . import prompts_loader
from .config import Config, get_tz, now_iso, parse_datetime, to_iso
from .llm import extract_json
from .market import fetch_market_snapshot, format_snapshot_for_prompt
from .rules import (
    format_recent_context_for_prompt,
    get_recent_context,
    load_writing_guidelines,
    normalize_ending,
    topic_usage_count,
)
from .similarity import check_similarity

# ---------------------------------------------------------------------------
# 常量与提示词
# ---------------------------------------------------------------------------

POST_MAX_CHARS = 500  # JS UTF-16 码元上限（与 orbit.cli.POST_MAX_CHARS 一致）
MAX_CASH_TAGS = 3
MAX_TOPIC_TAGS = 1
SIMILARITY_RECENT_LIMIT = 20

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
# 这里保留模块级常量作为向后兼容别名（调用处会按 config.prompts_dir 动态加载）。
PLAN_SYSTEM = prompts_loader.load_prompt("pipeline_plan_system")
OUTLINE_SYSTEM = prompts_loader.load_prompt("pipeline_outline_system")
OUTLINE_RUBRIC = prompts_loader.load_prompt("pipeline_outline_rubric")
DRAFT_SYSTEM = prompts_loader.load_prompt("pipeline_draft_system")
DRAFT_RUBRIC = prompts_loader.load_prompt("pipeline_draft_rubric")
REVIEW_SYSTEM = prompts_loader.load_prompt("pipeline_review_system")
REWRITE_SYSTEM = prompts_loader.load_prompt("pipeline_rewrite_system")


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
    rows = conn.execute(
        "SELECT source, external_id, title, url, summary, coin_tags_json, published_at, "
        "fetched_at FROM materials ORDER BY COALESCE(fetched_at, published_at) DESC, id DESC LIMIT 200"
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
        out.append({
            "source": row["source"],
            "external_id": row["external_id"],
            "title": row["title"] or "",
            "summary": row["summary"] or "",
            "coin_tags": tags,
            "published_at": row["published_at"],
            "fetched_at": row["fetched_at"],
        })
        if len(out) >= max(1, int(limit)):
            break
    return out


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


def _repair_schedule_minutes(
    desired: Sequence[Optional[int]],
    min_interval_min: int,
    quiet_start: Any,
    quiet_end: Any,
    rng: random.Random,
) -> List[int]:
    """校验/修整一组分钟时间：避开静默时段、非整点、任意两篇间隔 ≥ min_interval。"""
    n = len(desired)
    if n <= 0:
        return []
    intervals = _allowed_intervals(quiet_start, quiet_end)
    win_start, win_end = max(intervals, key=lambda x: x[1] - x[0])
    usable_start = max(0, int(win_start))
    usable_end = min(1439, int(win_end) - 1)
    if usable_end < usable_start:
        usable_start, usable_end = 0, 1439
    min_interval = max(1, int(min_interval_min or 1))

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
        if usable_start <= mi <= usable_end:
            valid.append(mi)
        else:
            valid.append(None)

    if any(v is None for v in valid):
        slots = _even_schedule(usable_start, usable_end, n, min_interval, rng)
        for i, v in enumerate(valid):
            if v is None:
                valid[i] = slots[i]

    numbers = sorted(int(v) for v in valid if v is not None)

    for pass_no in range(4):
        changed = False
        for i in range(n):
            m = max(usable_start, min(usable_end, numbers[i]))
            if m % 60 == 0:
                m = _non_round_minute(m, usable_start, usable_end, rng)
            numbers[i] = m
        for i in range(1, n):
            if numbers[i] - numbers[i - 1] < min_interval:
                numbers[i] = numbers[i - 1] + min_interval + rng.randint(0, 5)
                changed = True
            if numbers[i] % 60 == 0:
                numbers[i] = _non_round_minute(
                    numbers[i], max(usable_start, numbers[i - 1] + min_interval), usable_end, rng
                )
            if numbers[i] > usable_end:
                return _even_schedule(usable_start, usable_end, n, min_interval, rng)
        ok_spacing = all(numbers[i] - numbers[i - 1] >= min_interval for i in range(1, n))
        ok_non_round = all(m % 60 != 0 for m in numbers)
        ok_bounds = all(usable_start <= m <= usable_end for m in numbers)
        if ok_spacing and ok_non_round and ok_bounds:
            return numbers
        if not changed and pass_no >= 1:
            break
    return _even_schedule(usable_start, usable_end, n, min_interval, rng)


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
    return {
        "index": index,
        "target_at": target,
        "format_type": str(format_type).strip() or DEFAULT_FORMATS[index % len(DEFAULT_FORMATS)],
        "ending_type_raw": ending_raw,
        "topic_id": None if topic_id in (None, "") else str(topic_id).strip(),
        "topic_title": None if topic_title in (None, "") else str(topic_title).strip().lstrip("#").strip() or None,
        "topic_source": str(raw.get("topic_source") or raw.get("source") or "常规").strip() or "常规",
        "summary": str(raw.get("summary") or raw.get("angle") or raw.get("title") or "").strip(),
        "first_hand_note": raw.get("first_hand_note") or raw.get("first_hand"),
        "has_images": 1 if _is_truthy(has_images_raw) else 0,
        "column_tag": raw.get("column_tag") or None,
    }


def _load_topic_pool(conn: sqlite3.Connection) -> List[Dict[str, Any]]:
    rows = conn.execute(
        "SELECT topic_id, title, description, post_count, is_alive FROM topics "
        "WHERE is_alive = 1 ORDER BY COALESCE(post_count, 0) DESC, id ASC LIMIT 60"
    ).fetchall()
    out: List[Dict[str, Any]] = []
    for row in rows:
        out.append({
            "topic_id": str(row["topic_id"]).strip() if row["topic_id"] is not None else None,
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


def _topic_usage_for(conn: sqlite3.Connection, ctx: Dict[str, Any], topic_id: Any, topic_title: Any) -> int:
    usage_by_id = ctx.get("topic_usage_by_id") or {}
    usage_by_title = ctx.get("topic_usage_by_title") or {}
    counts: List[int] = []
    if topic_id not in (None, ""):
        counts.append(int(usage_by_id.get(str(topic_id).strip(), 0)))
    if topic_title not in (None, ""):
        counts.append(int(usage_by_title.get(str(topic_title).strip(), 0)))
    if not counts:
        return 0
    return max(counts)


def _repair_plan_topics(
    conn: sqlite3.Connection,
    items: List[Dict[str, Any]],
    ctx: Dict[str, Any],
    warnings: List[str],
) -> None:
    """规避累计已用 ≥2 次或已下架的话题；必要时替换为可用话题或清空。"""
    by_id, by_title = _topic_lookup(conn)
    usage_all = ctx.get("topic_usage_all") or {}
    usage_by_id = ctx.get("topic_usage_by_id") or {}
    usage_by_title = ctx.get("topic_usage_by_title") or {}

    def _usage(tid: Optional[str], title: Optional[str]) -> int:
        vals: List[int] = []
        if tid:
            vals.append(max(int(usage_by_id.get(tid, 0)), int(usage_all.get(f"id:{tid}", 0))))
        if title:
            vals.append(max(int(usage_by_title.get(title, 0)), int(usage_all.get(f"title:{title}", 0))))
        return max(vals) if vals else 0

    def _usable(candidate: Dict[str, Any]) -> bool:
        return _usage(candidate.get("topic_id"), candidate.get("title")) < 2

    # 可用备选话题池
    pool = [t for t in _load_topic_pool(conn) if _usable(t)]
    pool_idx = 0

    for item in items:
        tid = item.get("topic_id")
        title = item.get("topic_title")
        # 用本地 topics 表补全缺失字段，并检查是否下架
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
        overused = _usage(tid, title) >= 2
        if tid is None and title is None:
            # 没给话题：如果还有可用话题，顺手补一个，提升每条挂贴合话题的概率
            if pool:
                cand = pool[pool_idx % len(pool)]
                pool_idx += 1
                tid, title = cand.get("topic_id"), cand.get("title")
            item["topic_id"] = tid
            item["topic_title"] = title
            continue
        if dead or overused:
            reason = "已下架" if dead else "累计已用 ≥2 次"
            replacement = None
            for _ in range(len(pool)):
                cand = pool[pool_idx % len(pool)]
                pool_idx += 1
                if cand.get("topic_id") != tid or cand.get("title") != title:
                    replacement = cand
                    break
            if replacement is not None:
                warnings.append(
                    f"话题「{title or tid}」{reason}，已替换为「{replacement.get('title') or replacement.get('topic_id')}」"
                )
                tid, title = replacement.get("topic_id"), replacement.get("title")
            else:
                warnings.append(f"话题「{title or tid}」{reason}，已清空话题标签")
                tid, title = None, None
        item["topic_id"] = tid
        item["topic_title"] = title


def _repair_plan_endings(items: List[Dict[str, Any]], ctx: Dict[str, Any]) -> None:
    """最近 2 条内不重复结尾（问句/陈述），并在计划内滚动避免重复。"""
    recent = [e for e in reversed(ctx.get("recent_endings") or []) if e in ("question", "statement")]
    history: List[str] = recent[-2:]
    for item in items:
        raw = item.get("ending_type_raw")
        if raw in (None, ""):
            last = history[-1] if history else None
            chosen = "question" if last == "statement" else "statement"
        else:
            chosen = normalize_ending(raw)
        forbidden = set(history[-2:])
        if chosen in forbidden:
            if chosen == "question" and "statement" not in forbidden:
                chosen = "statement"
            elif chosen == "statement" and "question" not in forbidden:
                chosen = "question"
            else:
                last = history[-1] if history else None
                chosen = "statement" if last == "question" else "question"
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
) -> Dict[str, Any]:
    """生成某天的轻量发帖日计划并写入 posts（status='planned'）。"""
    started_iso = _now(config)
    started_mono = time.monotonic()
    tz_name = getattr(config, "tz", "Asia/Shanghai") or "Asia/Shanghai"
    if post_date in (None, ""):
        post_date = datetime.now(get_tz(tz_name)).strftime("%Y-%m-%d")
    post_date = str(post_date).strip()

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

    ctx = get_recent_context(conn, limit=12)
    alive_topics = _load_topic_pool(conn)
    now_dt = datetime.now(get_tz(tz_name)).replace(tzinfo=None)
    materials = _recent_materials(conn, limit=12, hours=24, now_dt=now_dt)
    guidelines = load_writing_guidelines(config)

    topic_lines = []
    for t in alive_topics[:25]:
        usage = max(
            int((ctx.get("topic_usage_by_id") or {}).get(str(t.get("topic_id") or ""), 0)),
            int((ctx.get("topic_usage_by_title") or {}).get(str(t.get("title") or ""), 0)),
        )
        topic_lines.append(
            f"- id={t.get('topic_id')}｜{t.get('title')}｜累计已用={usage}"
            + ("（已满，不可再用）" if usage >= 2 else "")
            + (f"｜简介：{_clip(t.get('description'), 60)}" if t.get("description") else "")
        )

    material_lines = []
    for m in materials:
        material_lines.append(
            f"- [{m.get('source')}] {_clip(m.get('title'), 80)}｜{_clip(m.get('summary'), 100)}"
            f"｜币种={','.join(m.get('coin_tags') or [])}"
        )

    prompt = prompts_loader.render_prompt(
        "pipeline_plan_user",
        {
            "post_date": post_date,
            "min_posts": min_posts,
            "max_posts": max_posts,
            "min_interval": min_interval,
            "quiet_start": quiet_start,
            "quiet_end": quiet_end,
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

    # 4) 数量修剪 / 补齐到 [min_posts, max_posts]
    if len(items) > max_posts:
        warnings.append(f"LLM 返回 {len(items)} 条，已截断到上限 {max_posts} 条")
        items = items[:max_posts]
    while len(items) < min_posts:
        idx = len(items)
        fmt = DEFAULT_FORMATS[idx % len(DEFAULT_FORMATS)]
        items.append(_normalize_plan_item({
            "format_type": fmt,
            "topic_id": "",
            "topic_title": "",
            "topic_source": "常规",
            "has_images": idx % 2,
            "summary": "补充候选：结合当下行情/热点确认角度后再写",
            "first_hand_note": "",
        }, idx))
        warnings.append(f"LLM 返回不足 {min_posts} 条，已补齐到 {min_posts} 条")

    # 5) 话题校验 / 替换（规避已用 ≥2 次、已下架）
    _repair_plan_topics(conn, items, ctx, warnings)

    # 6) 时间排期修整（静默时段 / 最小间隔 / 非整点抖动）
    rng_obj = rng if rng is not None else random.Random()
    desired_minutes = [_parse_plan_minute(it.get("target_at"), tz_name) for it in items]
    final_minutes = _repair_schedule_minutes(
        desired_minutes, min_interval, quiet_start, quiet_end, rng_obj
    )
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
            cur = conn.execute(
                "INSERT INTO posts("
                "post_date, seq_no, status, target_at, format_type, column_tag, topic_id, "
                "topic_title, ending_type, has_images, topic_source, first_hand_note, "
                "summary, source_origin, created_at, updated_at"
                ") VALUES (?, ?, 'planned', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'auto', ?, ?)",
                (
                    post_date, seq, item.get("target_at"), item.get("format_type"),
                    item.get("column_tag"), item.get("topic_id"), item.get("topic_title"),
                    item.get("ending_type"), int(item.get("has_images") or 0),
                    item.get("topic_source"), item.get("first_hand_note"),
                    item.get("summary"), now_s, now_s,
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
                "ending_type": item.get("ending_type"),
                "topic_id": item.get("topic_id"),
                "topic_title": item.get("topic_title"),
                "has_images": int(item.get("has_images") or 0),
                "summary": item.get("summary"),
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
    lines = [
        f"发布日期：{post['post_date'] or ''}",
        f"目标发布时间：{post['target_at'] or '未定'}",
        f"格式/类型：{post['format_type'] or '未定'}",
        f"话题：{post['topic_title'] or '无'}"
        + (f"（topic_id={post['topic_id']}）" if post["topic_id"] else ""),
        f"结尾要求：{post['ending_type'] or '未指定'}",
        f"是否配图：{'是（计划配图）' if int(post['has_images'] or 0) else '否'}",
        f"选题摘要/角度：{post['summary'] or '无'}",
    ]
    if post["first_hand_note"]:
        lines.append(f"一手素材/数据切入点：{post['first_hand_note']}")
    return "\n".join(lines)


def run_outline(
    conn: sqlite3.Connection,
    config: Config,
    llm: Any,
    post_id: int,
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

    ctx = get_recent_context(conn, limit=8)
    topic = _topic_context(conn, post)
    now_dt = datetime.now(get_tz(config.tz)).replace(tzinfo=None)
    materials = _recent_materials(conn, limit=8, hours=72, now_dt=now_dt)
    guidelines = load_writing_guidelines(config)

    material_lines = []
    for m in materials:
        material_lines.append(
            f"- [{m.get('source')}] {_clip(m.get('title'), 80)}｜{_clip(m.get('summary'), 120)}"
            f"｜币种={','.join(m.get('coin_tags') or [])}"
        )
    topic_line = "无指定话题"
    if topic:
        topic_line = (
            f"{topic.get('title')}（id={topic.get('topic_id')}，存活={topic.get('is_alive')}）"
            f" 简介：{_clip(topic.get('description'), 150)}"
        )

    task_prompt = prompts_loader.render_prompt(
        "pipeline_outline_user",
        {
            "post_meta": _format_post_meta(post),
            "topic_line": topic_line,
            "materials_block": (
                "\n".join(material_lines)
                if material_lines
                else "（暂无素材；可基于公开行情数据与个人判断，不要编造经历）"
            ),
            "recent_context": format_recent_context_for_prompt(ctx),
            "guidelines_summary": guidelines.get("summary", ""),
        },
        config=config,
    )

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
        )
    except Exception as e:  # noqa: BLE001
        _update_post(conn, int(post["id"]), config, last_error=str(e))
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
    outline_data["_meta"] = {
        "generated_at": _now(config),
        "chosen_index": (picked or {}).get("chosen_index") if isinstance(picked, Mapping) else None,
        "score": (picked or {}).get("score") if isinstance(picked, Mapping) else None,
        "reason": (picked or {}).get("reason") if isinstance(picked, Mapping) else None,
        "candidates_count": len((picked or {}).get("candidates") or []) if isinstance(picked, Mapping) else 0,
    }

    try:
        _update_post(
            conn, int(post["id"]), config,
            outline_json=_json_dumps(outline_data),
            status="outlined",
            last_error=None,
        )
    except Exception as e:  # noqa: BLE001
        _record_step(
            conn, config, STEP_OUTLINE, post_id=int(post["id"]), started_iso=started_iso,
            start_monotonic=started_mono, status="error", summary="写入骨架失败", error_text=str(e),
        )
        return {"status": "error", "post_id": int(post["id"]), "error": str(e)}

    meta = outline_data["_meta"]
    summary = f"生成3个骨架并盲评选中 #{meta.get('chosen_index')}（score={meta.get('score')}）"
    _record_step(
        conn, config, STEP_OUTLINE, post_id=int(post["id"]), started_iso=started_iso,
        start_monotonic=started_mono, status="ok", summary=summary,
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
) -> str:
    outline_text = _json_dumps(outline) if not isinstance(outline, str) else outline
    if len(outline_text) > 2500:
        outline_text = outline_text[:2499] + "…"
    ending_raw = str(post["ending_type"] or "").strip()
    ending_hint = "陈述句自然收住"
    if "问" in ending_raw or ending_raw.lower() == "question":
        ending_hint = "以一句具体可回答的问句收尾（问号结尾）"
    elif ending_raw:
        ending_hint = "陈述句自然收住（不要以问号结尾）"
    topic_title = (post["topic_title"] or "").strip()
    tag_hint = f"正文必须原样包含话题标签 #{topic_title}（只能有这 1 个 # 话题）" if topic_title else "如无指定话题则不硬挂话题标签"

    return prompts_loader.render_prompt(
        "pipeline_draft_user",
        {
            "post_meta": _format_post_meta(post),
            "outline_text": outline_text,
            "snapshot_text": snapshot_text,
            "recent_ctx_text": recent_ctx_text,
            "guidelines_summary": guidelines_summary,
            "ending_hint": ending_hint,
            "tag_hint": tag_hint,
        },
        config=config,
    )


def run_draft(
    conn: sqlite3.Connection,
    config: Config,
    llm: Any,
    post_id: int,
    market_fetcher: Optional[Callable[..., Any]] = None,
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

    snap, market_error = _safe_market_snapshot(config, market_fetcher)
    snapshot_text = format_snapshot_for_prompt(snap)
    if market_error:
        snapshot_text += f"\n注意：实时行情获取失败（{market_error}），请避免写死具体行情数字或明确注明缺失。"

    ctx = get_recent_context(conn, limit=8)
    guidelines = load_writing_guidelines(config)
    task_prompt = _draft_prompt(
        post, outline, snapshot_text, guidelines.get("summary", ""),
        format_recent_context_for_prompt(ctx),
        config=config,
    )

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
        )
    except Exception as e:  # noqa: BLE001
        _update_post(conn, int(post["id"]), config, last_error=str(e))
        _record_step(
            conn, config, STEP_DRAFT, post_id=int(post["id"]), started_iso=started_iso,
            start_monotonic=started_mono, status="error", summary="生成初稿失败", error_text=str(e),
        )
        return {"status": "error", "post_id": int(post["id"]), "error": str(e)}

    draft_text = _strip_fences((picked or {}).get("chosen", "") if isinstance(picked, Mapping) else "")
    if not draft_text.strip():
        err = "LLM 返回空初稿"
        _update_post(conn, int(post["id"]), config, last_error=err)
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
        _record_step(
            conn, config, STEP_DRAFT, post_id=int(post["id"]), started_iso=started_iso,
            start_monotonic=started_mono, status="error", summary="写入初稿失败", error_text=str(e),
        )
        return {"status": "error", "post_id": int(post["id"]), "error": str(e)}

    warnings: List[str] = []
    if market_error:
        warnings.append(f"行情快照获取失败：{market_error}")
    step_status = "warn" if warnings else "ok"
    score = (picked or {}).get("score") if isinstance(picked, Mapping) else None
    chosen_index = (picked or {}).get("chosen_index") if isinstance(picked, Mapping) else None
    _record_step(
        conn, config, STEP_DRAFT, post_id=int(post["id"]), started_iso=started_iso,
        start_monotonic=started_mono, status=step_status,
        summary=f"生成2篇初稿并盲评选中 #{chosen_index}（score={score}），{_js_len(draft_text)}字",
        error_text="; ".join(warnings) if warnings else None,
    )
    return {
        "status": "ok",
        "post_id": int(post["id"]),
        "post_status": "drafted",
        "draft_text": draft_text,
        "chars": _js_len(draft_text),
        "chosen_index": chosen_index,
        "score": score,
        "reason": (picked or {}).get("reason") if isinstance(picked, Mapping) else None,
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
    recent_texts: List[Dict[str, Any]],
    config: Optional[Config] = None,
) -> str:
    recent_lines = []
    for i, item in enumerate(recent_texts[:10], start=1):
        recent_lines.append(
            f"--- 近期帖子 #{item.get('id')}（{item.get('post_date') or ''}）开始 ---\n"
            f"{_clip(item.get('text'), 400)}\n"
            f"--- 近期帖子 #{item.get('id')} 结束 ---"
        )
    return prompts_loader.render_prompt(
        "pipeline_review_user",
        {
            "post_date": post["post_date"] or "",
            "target_at": post["target_at"] or "未定",
            "post_meta": _format_post_meta(post),
            "draft_text": draft_text,
            "snapshot_text": snapshot_text,
            "recent_block": "\n".join(recent_lines) if recent_lines else "（暂无历史帖子）",
            "guidelines_summary": guidelines_summary,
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
    pass_raw = raw.get("pass")
    if isinstance(pass_raw, str):
        passed = pass_raw.strip().lower() in ("true", "yes", "pass", "通过", "是", "1")
    else:
        passed = bool(pass_raw)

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
    if passed and any(i.get("severity") == "error" for i in issues):
        passed = False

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
                else "（无具体意见，请整体提升自然度与合规性）"
            ),
            "snapshot_text": snapshot_text,
            "guidelines_summary": guidelines_summary,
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
) -> Dict[str, Any]:
    """独立审稿；未通过且还有轮次时按 issues 定向重写后复审，最多 max_rounds 轮。"""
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

    ctx = get_recent_context(conn, limit=10)
    guidelines = load_writing_guidelines(config)
    recent_texts = _recent_post_texts(conn, limit=10, exclude_post_id=int(post["id"]))
    snap, market_error = _safe_market_snapshot(config, market_fetcher)
    snapshot_text = format_snapshot_for_prompt(snap)
    if market_error:
        snapshot_text += (
            f"\n注意：实时行情获取失败（{market_error}），无法核对实时数字；"
            "请重点检查正文是否编造行情数字/是否含糊，并保留这一提醒。"
        )

    rounds: List[Dict[str, Any]] = []
    final_verdict: Optional[Dict[str, Any]] = None
    try:
        for round_no in range(1, rounds_max + 1):
            review_prompt = _review_prompt(
                post, current_text, snapshot_text, guidelines.get("summary", ""), recent_texts,
                config=config,
            )
            review_system = prompts_loader.load_prompt("pipeline_review_system", config)
            verdict_raw = llm.generate_json(review_prompt, system=review_system, effort="max")
            verdict = _normalize_review_verdict(verdict_raw)
            final_verdict = verdict
            rounds.append({
                "round": round_no,
                "pass": verdict["pass"],
                "issues": verdict["issues"],
                "scores": verdict["scores"],
                "summary": verdict["summary"],
                "draft_text": current_text,
            })
            if verdict["pass"] or round_no >= rounds_max:
                break
            rewrite = _rewrite_prompt(
                post, current_text, verdict["issues"], snapshot_text, guidelines.get("summary", ""),
                config=config,
            )
            rewrite_system = prompts_loader.load_prompt("pipeline_rewrite_system", config)
            rewrite_res = llm.generate_text(rewrite, system=rewrite_system, effort="max")
            new_text = _strip_fences(_llm_text(rewrite_res)).strip()
            if not new_text:
                raise PipelineError("重写返回空文本")
            current_text = new_text
    except Exception as e:  # noqa: BLE001
        _update_post(conn, int(post["id"]), config, last_error=str(e))
        _record_step(
            conn, config, STEP_REVIEW, post_id=int(post["id"]), started_iso=started_iso,
            start_monotonic=started_mono, status="error", summary="审稿/重写失败", error_text=str(e),
        )
        return {"status": "error", "post_id": int(post["id"]), "error": str(e)}

    final_verdict = final_verdict or {"pass": False, "issues": [], "scores": {}, "summary": ""}
    passed = bool(final_verdict.get("pass"))
    notes: Dict[str, Any] = {
        "reviewed_at": _now(config),
        "pass": passed,
        "rounds_count": len(rounds),
        "max_rounds": rounds_max,
        "issues": final_verdict.get("issues") or [],
        "scores": final_verdict.get("scores") or {},
        "summary": final_verdict.get("summary") or "",
        "rounds": rounds,
    }
    if market_error:
        notes["market_error"] = market_error

    try:
        _update_post(
            conn, int(post["id"]), config,
            draft_text=current_text,
            review_notes_json=_json_dumps(notes),
            status="reviewed",
            last_error=None,
        )
    except Exception as e:  # noqa: BLE001
        _record_step(
            conn, config, STEP_REVIEW, post_id=int(post["id"]), started_iso=started_iso,
            start_monotonic=started_mono, status="error", summary="写入审稿结果失败", error_text=str(e),
        )
        return {"status": "error", "post_id": int(post["id"]), "error": str(e)}

    issue_count = len(final_verdict.get("issues") or [])
    step_status = "ok" if passed else "warn"
    summary = f"审稿 {len(rounds)}/{rounds_max} 轮，pass={passed}，问题 {issue_count} 个"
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
        "issues": final_verdict.get("issues") or [],
        "scores": final_verdict.get("scores") or {},
        "summary": final_verdict.get("summary") or "",
        "draft_text": current_text,
        "review_notes": notes,
        "warnings": [f"行情快照获取失败：{market_error}"] if market_error else [],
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


def run_gate(
    conn: sqlite3.Connection,
    config: Config,
    post_id: int,
    api_client: Any = None,
    check_topic_online: bool = True,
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

    # 1) 复用 orbit.cli.lint_text
    lint_res: Dict[str, Any] = {"errors": [], "warnings": [], "infos": [], "stats": {}}
    try:
        lint_res = _run_lint(text) or lint_res
    except Exception as e:  # noqa: BLE001
        errors.append(f"lint 执行失败：{e}")
    errors.extend(str(x) for x in (lint_res.get("errors") or []))
    warnings.extend(str(x) for x in (lint_res.get("warnings") or []))
    infos.extend(str(x) for x in (lint_res.get("infos") or []))
    stats = dict(lint_res.get("stats") or {})

    # 2) 字数 ≤500（JS UTF-16 码元）
    js_len = _js_len(text)
    if js_len > POST_MAX_CHARS and not any("过长" in e or "超长" in e for e in errors):
        errors.append(f"字数超限：{js_len} 字（上限 {POST_MAX_CHARS}，JS UTF-16 码元）")
    if not text:
        if not any("正文为空" in e for e in errors):
            errors.append("正文为空")

    # 3) 合规风险提示句
    has_risk = ("不构成投资建议" in text) and ("盈亏自负" in text)
    if not has_risk and not any("风险提示" in e for e in errors):
        errors.append("缺少合规风险提示句：需包含「不构成投资建议」与「盈亏自负」")

    # 4) $币种 ≤3；#话题 ≤1 且正文原样包含登记话题
    cash_tags = list(dict.fromkeys(re.findall(r"\$[A-Za-z][A-Za-z0-9]{1,11}", text)))
    if len(cash_tags) > MAX_CASH_TAGS and not any("币种标签过多" in e for e in errors):
        errors.append(f"币种标签过多：{len(cash_tags)} 个（最多 {MAX_CASH_TAGS}）：{', '.join(cash_tags)}")
    hash_tags = re.findall(r"#[^\s#]+", text)
    if len(hash_tags) > MAX_TOPIC_TAGS and not any("话题标签过多" in e for e in errors):
        errors.append(f"话题标签过多：{len(hash_tags)} 个（最多 {MAX_TOPIC_TAGS}）：{', '.join(hash_tags)}")

    topic_id = str(post["topic_id"]).strip() if post["topic_id"] not in (None, "") else None
    topic_title = str(post["topic_title"]).strip() if post["topic_title"] not in (None, "") else None
    topic_title_clean = topic_title.lstrip("#").strip() if topic_title else None
    if topic_title_clean:
        expected_tag = f"#{topic_title_clean}"
        if expected_tag not in text:
            errors.append(f"正文未原样包含登记话题标签：{expected_tag}")
        for ht in hash_tags:
            if ht != expected_tag:
                errors.append(f"正文话题标签与登记话题不一致：{ht}（应为 {expected_tag}）")
    elif hash_tags:
        warnings.append("正文含 #话题 但帖子未登记 topic_title，请确认话题标题与 topic_id")

    # 5) 话题累计使用次数 < 2（查 SQLite，排除本篇）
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
            "cash_count": len(cash_tags),
            "cash_tags": cash_tags,
            "hash_count": len(hash_tags),
            "hash_tags": hash_tags,
            "has_risk_disclaimer": has_risk,
        },
        "checks": {
            "lint": {
                "errors": list(lint_res.get("errors") or []),
                "warnings": list(lint_res.get("warnings") or []),
                "infos": list(lint_res.get("infos") or []),
                "stats": stats,
            },
            "length": {"chars": js_len, "max": POST_MAX_CHARS, "ok": js_len <= POST_MAX_CHARS},
            "compliance": {"risk_disclaimer_ok": has_risk},
            "tags": {
                "cash_tags": cash_tags,
                "cash_count": len(cash_tags),
                "hash_tags": hash_tags,
                "hash_count": len(hash_tags),
                "expected_topic_tag": f"#{topic_title_clean}" if topic_title_clean else None,
            },
            "topic": {
                "topic_id": topic_id,
                "topic_title": topic_title_clean,
                "usage_count": usage_count,
                "alive": topic_alive,
                "online_checked": online_checked,
                "db_record": bool(db_topic is not None),
            },
            "similarity": sim,
        },
    }

    report_json = _json_dumps(report)
    try:
        if passed:
            _update_post(
                conn, pid, config,
                final_text=text,
                status="ready",
                gate_report_json=report_json,
                last_error=None,
            )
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


# ---------------------------------------------------------------------------
# run_prepare
# ---------------------------------------------------------------------------

def _call_capture_fn(
    fn: Callable[..., Any],
    conn: sqlite3.Connection,
    config: Config,
    post_id: int,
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
    extras = {"post_id": int(post_id), "now": _now(config)}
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

    res = run_outline(conn, config, llm, post_id)
    steps["outline"] = res
    if res.get("status") != "ok":
        return _finish("error", "outline", {"error": res.get("error") or "outline 失败"}, "prepare 在 outline 中止")

    res = run_draft(conn, config, llm, post_id, market_fetcher=market_fetcher)
    steps["draft"] = res
    if res.get("status") != "ok":
        return _finish("error", "draft", {"error": res.get("error") or "draft 失败"}, "prepare 在 draft 中止")

    res = run_review(
        conn, config, llm, post_id,
        max_rounds=max_review_rounds,
        market_fetcher=market_fetcher,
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
    payload: Dict[str, Any] = {"final_text": res.get("final_text"), "warnings": gate_warnings}
    summary = "prepare 全流程通过，已停在 ready（未发帖）"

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
                cap_res = _call_capture_fn(cap_callable, conn, config, int(post_id))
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
            if cap_ok:
                payload["image_paths"] = cap_paths
                payload["warnings"] = gate_warnings + cap_warnings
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
                payload["warnings"] = gate_warnings + [warn] + cap_warnings
                summary = "prepare 全流程通过，已停在 ready（未发帖；自动截图失败已记 warning）"

    return _finish("ok", None, payload, summary)


__all__ = [
    "PipelineError",
    "plan_day",
    "run_outline",
    "run_draft",
    "run_review",
    "run_gate",
    "run_prepare",
    "STEP_PLAN",
    "STEP_OUTLINE",
    "STEP_DRAFT",
    "STEP_REVIEW",
    "STEP_GATE",
    "STEP_PREPARE",
]
