# -*- coding: utf-8 -*-
"""监控面板数据层：面向 dashboard 的 SQLite 只读聚合与受控写入函数。

设计约束：
- 只读查询不修改数据；写入仅限白名单动作 / 白名单设置键，绝不接受任意 SQL。
- 所有文本字段原样返回（不做 HTML 转义，JSON 接口交由前端 textContent 安全渲染）。
- 与 automation.db 的 schema 保持兼容，不依赖任何第三方包。
"""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime, timedelta
from statistics import median
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from automation import db as dbmod
from automation.config import get_tz, now_iso, parse_datetime, to_iso

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

POST_STATUSES: Tuple[str, ...] = (
    "candidate", "planned", "outlined", "drafted", "reviewed",
    "ready", "publishing", "published", "skipped", "failed",
)

# 允许的面板动作 -> 目标状态（明确不允许直接置为 published）
POST_ACTION_MAP: Dict[str, str] = {
    "skip": "skipped",
    "reset_planned": "planned",
    "mark_ready": "ready",
}
POST_ACTIONS: Tuple[str, ...] = tuple(POST_ACTION_MAP.keys())

# 待发状态（用于“今日待发”统计）
PENDING_POST_STATUSES: Tuple[str, ...] = (
    "planned", "outlined", "drafted", "reviewed", "ready", "publishing",
)

# 评论动作白名单
COMMENT_ACTIONS: Tuple[str, ...] = ("ignore", "needs_human", "queue_reply", "save_draft")

# 评论分组 -> 对应 comments.action 取值（None 表示全部）
COMMENT_BUCKETS: Dict[str, Optional[Tuple[str, ...]]] = {
    "all": None,
    "human": ("new", "needs_human"),
    "queue": ("pending_reply",),
    "done": ("replied", "ignored"),
}

COMMENT_ACTION_VALUES: Tuple[str, ...] = (
    "new", "pending_reply", "replied", "ignored", "needs_human",
)

# 设置白名单（只允许改这些键）
SETTINGS_WHITELIST: Tuple[str, ...] = (
    "paused",
    "publish_mode",
    "auto_reply_enabled",
    "daily_min_posts",
    "daily_max_posts",
    "min_interval_min",
    "quiet_start",
    "quiet_end",
)

PUBLISH_MODE_ALIASES: Dict[str, str] = {
    "draft_only": "draft_only",
    "auto_publish": "auto_publish",
    "auto": "auto_publish",
    "full_auto": "auto_publish",
}

# 排队自动回复的默认延迟（秒）；留出缓冲，避免机器人式秒回
QUEUE_REPLY_DELAY_SEC = 180

MAX_NOTE_LEN = 1000
MAX_REPLY_LEN = 4000

SNAPSHOT_LABELS: Tuple[str, ...] = ("15m", "1h", "6h", "24h", "72h", "import", "manual")

_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_HHMM_RE = re.compile(r"^(\d{1,2}):(\d{2})$")


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------

def _ensure_row_factory(conn: sqlite3.Connection) -> None:
    """兼容外部直接传入的连接：没有 row_factory 时补上 sqlite3.Row。"""
    if conn.row_factory is None:
        conn.row_factory = sqlite3.Row


def _parse_json_safe(value: Any, default: Any = None) -> Any:
    """安全解析 JSON 字段；空值 / 非法 JSON 返回 default，不抛异常。"""
    if value is None or value == "":
        return default
    if isinstance(value, (dict, list, int, float, bool)):
        return value
    if not isinstance(value, str):
        return default
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


def _clamp_limit(limit: Any, default: int = 100, maximum: int = 500) -> int:
    try:
        n = int(limit)
    except (TypeError, ValueError):
        n = default
    if n <= 0:
        n = default
    return min(n, maximum)


def _clamp_offset(offset: Any) -> int:
    try:
        n = int(offset)
    except (TypeError, ValueError):
        return 0
    return max(0, n)


def _mean(values: Iterable[Optional[float]]) -> Optional[float]:
    vals = [v for v in values if v is not None]
    if not vals:
        return None
    return sum(vals) / len(vals)


def _median(values: Iterable[Optional[float]]) -> Optional[float]:
    vals = [v for v in values if v is not None]
    if not vals:
        return None
    return median(vals)


def _escape_like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _worst_status(statuses: Iterable[Optional[str]]) -> str:
    order = {"error": 0, "warn": 1, "ok": 2, "skipped": 3}
    valid = [str(s) for s in statuses if s in order]
    if not valid:
        return "unknown"
    return min(valid, key=lambda s: order[s])


# ---------------------------------------------------------------------------
# 设置辅助
# ---------------------------------------------------------------------------

def get_editable_settings(conn: sqlite3.Connection) -> Dict[str, str]:
    """返回白名单内的设置项原始字符串值（缺失键用默认值补齐）。"""
    _ensure_row_factory(conn)
    all_settings = dbmod.get_settings(conn)
    return {
        key: str(all_settings.get(key, dbmod.DEFAULT_SETTINGS.get(key, "")))
        for key in SETTINGS_WHITELIST
    }


def _typed_settings(raw: Mapping[str, Any]) -> Dict[str, Any]:
    def _as_int(value: Any, default: int) -> int:
        try:
            return int(str(value).strip())
        except (TypeError, ValueError):
            return default

    def _as_bool(value: Any) -> bool:
        return str(value).strip().lower() in ("1", "true", "yes", "on")

    defaults = dbmod.DEFAULT_SETTINGS
    return {
        "paused": _as_bool(raw.get("paused", defaults.get("paused", "0"))),
        "publish_mode": str(raw.get("publish_mode", defaults.get("publish_mode", "draft_only"))),
        "auto_reply_enabled": _as_bool(
            raw.get("auto_reply_enabled", defaults.get("auto_reply_enabled", "0"))
        ),
        "daily_min_posts": _as_int(
            raw.get("daily_min_posts"), int(defaults.get("daily_min_posts", "3"))
        ),
        "daily_max_posts": _as_int(
            raw.get("daily_max_posts"), int(defaults.get("daily_max_posts", "6"))
        ),
        "min_interval_min": _as_int(
            raw.get("min_interval_min"), int(defaults.get("min_interval_min", "25"))
        ),
        "quiet_start": str(raw.get("quiet_start", defaults.get("quiet_start", "00:00"))),
        "quiet_end": str(raw.get("quiet_end", defaults.get("quiet_end", "07:30"))),
    }


def get_settings_typed(conn: sqlite3.Connection) -> Dict[str, Any]:
    """返回适合 JSON 面板展示的类型化设置（bool / int / str）。"""
    return _typed_settings(get_editable_settings(conn))


def _norm_bool(value: Any, key: str) -> str:
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, int) and value in (0, 1):
        return "1" if value else "0"
    if isinstance(value, str):
        v = value.strip().lower()
        if v in ("1", "true", "yes", "on"):
            return "1"
        if v in ("0", "false", "no", "off"):
            return "0"
    raise ValueError(f"{key} 必须为布尔值（true/false 或 1/0）")


def _norm_int(value: Any, key: str, lo: int, hi: int) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{key} 必须为整数")
    if isinstance(value, int):
        n = value
    elif isinstance(value, float) and value.is_integer():
        n = int(value)
    elif isinstance(value, str) and re.fullmatch(r"-?\d+", value.strip()):
        n = int(value.strip())
    else:
        raise ValueError(f"{key} 必须为整数")
    if n < lo or n > hi:
        raise ValueError(f"{key} 超出范围（允许 {lo} ~ {hi}）")
    return n


def _norm_hhmm(value: Any, key: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{key} 必须为 HH:MM 格式字符串")
    m = _HHMM_RE.match(value.strip())
    if not m:
        raise ValueError(f"{key} 必须为 HH:MM 格式（例如 07:30）")
    hh, mm = int(m.group(1)), int(m.group(2))
    if hh > 23 or mm > 59:
        raise ValueError(f"{key} 时间超出范围（00:00 ~ 23:59）")
    return f"{hh:02d}:{mm:02d}"


def update_settings(conn: sqlite3.Connection, patch: Mapping[str, Any]) -> Dict[str, Any]:
    """校验并更新白名单设置项；先全量校验再写入，避免部分生效。"""
    _ensure_row_factory(conn)
    if not isinstance(patch, Mapping):
        raise ValueError("设置更新内容必须是 JSON 对象")
    if not patch:
        raise ValueError("没有提供需要更新的设置项")

    unknown = [str(k) for k in patch.keys() if str(k) not in SETTINGS_WHITELIST]
    if unknown:
        raise ValueError(
            "不支持的设置项：" + ", ".join(unknown)
            + "；仅允许：" + ", ".join(SETTINGS_WHITELIST)
        )

    normalized: Dict[str, str] = {}
    for raw_key, value in patch.items():
        key = str(raw_key)
        if key in ("paused", "auto_reply_enabled"):
            normalized[key] = _norm_bool(value, key)
        elif key == "publish_mode":
            if not isinstance(value, str):
                raise ValueError("publish_mode 必须为字符串")
            v = value.strip().lower()
            if v not in PUBLISH_MODE_ALIASES:
                raise ValueError("publish_mode 仅支持 draft_only（仅草稿）或 auto_publish（自动发帖）")
            normalized[key] = PUBLISH_MODE_ALIASES[v]
        elif key == "daily_min_posts":
            normalized[key] = str(_norm_int(value, key, 0, 50))
        elif key == "daily_max_posts":
            normalized[key] = str(_norm_int(value, key, 1, 100))
        elif key == "min_interval_min":
            normalized[key] = str(_norm_int(value, key, 0, 1440))
        elif key in ("quiet_start", "quiet_end"):
            normalized[key] = _norm_hhmm(value, key)

    # 跨字段校验：每日最少不能大于最多（基于合并后的值）
    merged = get_editable_settings(conn)
    merged.update(normalized)
    try:
        min_posts = int(merged["daily_min_posts"])
        max_posts = int(merged["daily_max_posts"])
    except (TypeError, ValueError):
        min_posts, max_posts = 0, 1
    if min_posts > max_posts:
        raise ValueError("daily_min_posts 不能大于 daily_max_posts")

    dbmod.upsert_settings(conn, normalized, overwrite=True)
    return {
        "settings": get_settings_typed(conn),
        "raw": get_editable_settings(conn),
        "updated": list(normalized.keys()),
    }


# ---------------------------------------------------------------------------
# health 辅助
# ---------------------------------------------------------------------------

def _latest_health_map(conn: sqlite3.Connection) -> Dict[str, Dict[str, Any]]:
    """返回每个 check_name 最新一条健康检查记录。"""
    rows = conn.execute(
        "SELECT h.* FROM system_health h "
        "WHERE h.id = ("
        "  SELECT h2.id FROM system_health h2 "
        "  WHERE h2.check_name = h.check_name "
        "  ORDER BY h2.checked_at DESC, h2.id DESC LIMIT 1"
        ") "
        "ORDER BY h.check_name"
    ).fetchall()
    result: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        item = dict(row)
        item["raw"] = _parse_json_safe(item.get("raw_json"))
        result[item["check_name"]] = item
    return result


def _indicator_from_health(row: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    if row is None:
        return {
            "status": "unknown",
            "detail": "暂无检查记录",
            "checked_at": None,
        }
    return {
        "status": row.get("status") or "unknown",
        "detail": row.get("detail") or "",
        "checked_at": row.get("checked_at"),
    }


def _login_indicator(row: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    indicator = _indicator_from_health(row)
    token_invalid = False
    if row is not None:
        raw = row.get("raw")
        if isinstance(raw, Mapping) and raw.get("token_invalid_805"):
            token_invalid = True
        detail = str(row.get("detail") or "")
        lower = detail.lower()
        if "805" in detail or "token verification failed" in lower or "未登录" in detail:
            token_invalid = True
    indicator["token_invalid_805"] = token_invalid
    return indicator


# ---------------------------------------------------------------------------
# 总览
# ---------------------------------------------------------------------------

def get_overview(conn: sqlite3.Connection) -> Dict[str, Any]:
    """总览：状态计数、今日统计、健康指示、关键设置、待处理数、最近心跳。"""
    _ensure_row_factory(conn)
    tz = get_tz()
    now_dt = datetime.now(tz)
    now_s = to_iso(now_dt, None) or now_iso()
    today = now_dt.strftime("%Y-%m-%d")

    # 帖子总状态计数
    status_counts: Dict[str, int] = {s: 0 for s in POST_STATUSES}
    for row in conn.execute("SELECT status, COUNT(*) AS c FROM posts GROUP BY status"):
        status_counts[str(row["status"])] = int(row["c"])
    total_posts = sum(status_counts.values())

    # 今日统计（按 post_date / actual_at / target_at 任一命中今天）
    date_cond = (
        "(post_date = ? OR substr(COALESCE(actual_at, ''), 1, 10) = ? "
        "OR substr(COALESCE(target_at, ''), 1, 10) = ?)"
    )
    today_counts: Dict[str, int] = {s: 0 for s in POST_STATUSES}
    for row in conn.execute(
        f"SELECT status, COUNT(*) AS c FROM posts WHERE {date_cond} GROUP BY status",
        (today, today, today),
    ):
        today_counts[str(row["status"])] = int(row["c"])
    today_planned = sum(today_counts[s] for s in PENDING_POST_STATUSES)
    today_info = {
        "date": today,
        "total": sum(today_counts.values()),
        "published": today_counts["published"],
        "planned": today_planned,
        "failed": today_counts["failed"],
        "skipped": today_counts["skipped"],
        "status_counts": today_counts,
    }

    # 评论计数
    comments_by_action: Dict[str, int] = {a: 0 for a in COMMENT_ACTION_VALUES}
    for row in conn.execute("SELECT action, COUNT(*) AS c FROM comments GROUP BY action"):
        comments_by_action[str(row["action"])] = int(row["c"])
    comment_buckets = {
        "all": sum(comments_by_action.values()),
        "human": comments_by_action.get("new", 0) + comments_by_action.get("needs_human", 0),
        "queue": comments_by_action.get("pending_reply", 0),
        "done": comments_by_action.get("replied", 0) + comments_by_action.get("ignored", 0),
    }
    pending_comments = comment_buckets["human"]

    # 告警计数
    alert_counts: Dict[str, int] = {s: 0 for s in ("pending", "sent", "failed", "suppressed")}
    for row in conn.execute("SELECT sent_status, COUNT(*) AS c FROM alerts GROUP BY sent_status"):
        alert_counts[str(row["sent_status"])] = int(row["c"])
    pending_alerts = alert_counts["pending"]

    # 健康检查
    health_map = _latest_health_map(conn)
    latest_health = list(health_map.values())
    health_overall = _worst_status([r.get("status") for r in latest_health])

    db_path = ""
    try:
        db_row = conn.execute("PRAGMA database_list").fetchone()
        if db_row is not None:
            db_path = str(db_row["file"] or "")
    except (sqlite3.Error, IndexError, KeyError):
        db_path = ""

    health_indicators = {
        "database": {
            "status": "ok",
            "detail": "SQLite 已连接" + (f"：{db_path}" if db_path else ""),
            "checked_at": now_s,
            "path": db_path,
        },
        "proxy": _indicator_from_health(health_map.get("proxy_api")),
        "cdp": _indicator_from_health(health_map.get("chrome_cdp") or health_map.get("cdp")),
        "login": _login_indicator(health_map.get("orbit_login")),
    }

    # 最近心跳（step_runs 或 system_health 中更新的一条）
    heartbeat_candidates: List[Dict[str, Any]] = []
    latest_step = conn.execute(
        "SELECT * FROM step_runs ORDER BY started_at DESC, id DESC LIMIT 1"
    ).fetchone()
    if latest_step is not None:
        s = dict(latest_step)
        heartbeat_candidates.append({
            "source": "step_runs",
            "name": s.get("step_name"),
            "status": s.get("status"),
            "at": s.get("finished_at") or s.get("started_at"),
            "summary": s.get("summary"),
            "error_text": s.get("error_text"),
            "post_id": s.get("post_id"),
            "duration_ms": s.get("duration_ms"),
        })
    latest_health_row = conn.execute(
        "SELECT * FROM system_health ORDER BY checked_at DESC, id DESC LIMIT 1"
    ).fetchone()
    if latest_health_row is not None:
        h = dict(latest_health_row)
        heartbeat_candidates.append({
            "source": "system_health",
            "name": h.get("check_name"),
            "status": h.get("status"),
            "at": h.get("checked_at"),
            "summary": h.get("detail"),
            "error_text": None,
            "post_id": None,
            "duration_ms": None,
        })

    def _heartbeat_key(c: Mapping[str, Any]) -> float:
        dt = parse_datetime(c.get("at"))
        return dt.timestamp() if dt is not None else float("-inf")

    last_heartbeat: Optional[Dict[str, Any]] = None
    if heartbeat_candidates:
        chosen = dict(max(heartbeat_candidates, key=_heartbeat_key))
        dt = parse_datetime(chosen.get("at"))
        chosen["age_seconds"] = (
            max(0, int((now_dt - dt).total_seconds())) if dt is not None else None
        )
        last_heartbeat = chosen

    recent_steps = [
        dict(r)
        for r in conn.execute(
            "SELECT id, step_name, post_id, started_at, finished_at, duration_ms, "
            "status, retry_count, summary, error_text, log_path "
            "FROM step_runs ORDER BY started_at DESC, id DESC LIMIT 5"
        ).fetchall()
    ]

    raw_settings = get_editable_settings(conn)
    settings_typed = _typed_settings(raw_settings)

    return {
        "generated_at": now_s,
        "status_counts": status_counts,
        "total_posts": total_posts,
        "today": today_info,
        "pending_comments": pending_comments,
        "comment_buckets": comment_buckets,
        "comments_by_action": comments_by_action,
        "pending_alerts": pending_alerts,
        "alert_counts": alert_counts,
        "health_indicators": health_indicators,
        "health_overall": health_overall,
        "latest_health": latest_health,
        "last_heartbeat": last_heartbeat,
        "recent_steps": recent_steps,
        "settings": settings_typed,
        "settings_raw": raw_settings,
    }


# ---------------------------------------------------------------------------
# 帖子列表 / 详情 / 受控动作
# ---------------------------------------------------------------------------

def _build_post_filters(
    date: Optional[str] = None,
    status: Optional[str] = None,
    q: Optional[str] = None,
) -> Tuple[str, List[Any]]:
    clauses: List[str] = []
    params: List[Any] = []

    if date is not None and str(date).strip() != "":
        date_s = str(date).strip()
        if not _ISO_DATE_RE.match(date_s):
            raise ValueError("date 参数格式应为 YYYY-MM-DD")
        clauses.append(
            "(p.post_date = ? OR substr(COALESCE(p.actual_at, ''), 1, 10) = ? "
            "OR substr(COALESCE(p.target_at, ''), 1, 10) = ?)"
        )
        params.extend([date_s, date_s, date_s])

    if status is not None and str(status).strip() != "":
        status_s = str(status).strip()
        if status_s not in POST_STATUSES:
            raise ValueError(
                "无效的帖子状态：" + status_s + "；允许：" + ", ".join(POST_STATUSES)
            )
        clauses.append("p.status = ?")
        params.append(status_s)

    if q is not None and str(q).strip() != "":
        pattern = "%" + _escape_like(str(q).strip()) + "%"
        like_cols = (
            "p.summary", "p.final_text", "p.draft_text", "p.topic_title",
            "p.format_type", "p.column_tag", "p.content_id", "p.last_error",
            "p.first_hand_note",
        )
        clauses.append(
            "(" + " OR ".join(f"{col} LIKE ? ESCAPE '\\'" for col in like_cols) + ")"
        )
        params.extend([pattern] * len(like_cols))

    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    return where, params


def count_posts(
    conn: sqlite3.Connection,
    date: Optional[str] = None,
    status: Optional[str] = None,
    q: Optional[str] = None,
) -> int:
    """按与 list_posts 相同的筛选条件统计总数。"""
    _ensure_row_factory(conn)
    where, params = _build_post_filters(date=date, status=status, q=q)
    row = conn.execute(f"SELECT COUNT(*) AS c FROM posts p {where}", params).fetchone()
    return int(row["c"]) if row is not None else 0


def list_posts(
    conn: sqlite3.Connection,
    date: Optional[str] = None,
    status: Optional[str] = None,
    q: Optional[str] = None,
    limit: int = 100,
    offset: int = 0,
) -> List[Dict[str, Any]]:
    """帖子列表：附带最新一条流量快照与快照条数。"""
    _ensure_row_factory(conn)
    where, params = _build_post_filters(date=date, status=status, q=q)
    lim = _clamp_limit(limit)
    off = _clamp_offset(offset)

    metric_match = (
        "(m.post_id = p.id OR "
        "(p.content_id IS NOT NULL AND p.content_id != '' AND m.content_id = p.content_id))"
    )
    sql = f"""
        SELECT p.id, p.post_date, p.seq_no, p.status, p.target_at, p.actual_at,
               p.format_type, p.column_tag, p.topic_id, p.topic_title, p.topic_alive,
               p.ending_type, p.has_images, p.image_paths_json, p.prediction_event_id,
               p.topic_source, p.first_hand_note, p.summary, p.content_id, p.publish_id,
               p.review_state, p.last_error, p.source_origin, p.created_at, p.updated_at,
               (SELECT COUNT(*) FROM post_metrics m WHERE {metric_match}) AS metrics_count,
               (SELECT m.id FROM post_metrics m WHERE {metric_match}
                ORDER BY m.captured_at DESC, m.id DESC LIMIT 1) AS latest_metric_id
        FROM posts p
        {where}
        ORDER BY COALESCE(p.post_date, substr(COALESCE(p.actual_at, p.target_at, p.created_at), 1, 10), '') DESC,
                 COALESCE(p.seq_no, 999999) ASC,
                 p.id DESC
        LIMIT ? OFFSET ?
    """
    rows = conn.execute(sql, params + [lim, off]).fetchall()

    metric_ids = [r["latest_metric_id"] for r in rows if r["latest_metric_id"] is not None]
    metric_map: Dict[int, Dict[str, Any]] = {}
    if metric_ids:
        placeholders = ",".join("?" for _ in metric_ids)
        for m in conn.execute(
            f"SELECT * FROM post_metrics WHERE id IN ({placeholders})", metric_ids
        ).fetchall():
            d = dict(m)
            d.pop("raw_json", None)
            metric_map[int(d["id"])] = d

    items: List[Dict[str, Any]] = []
    for row in rows:
        d = dict(row)
        mid = d.pop("latest_metric_id", None)
        d["metrics_count"] = int(d.get("metrics_count") or 0)
        paths = _parse_json_safe(d.get("image_paths_json"), [])
        d["image_paths"] = paths if isinstance(paths, list) else []
        d.pop("image_paths_json", None)
        d["latest_metric"] = metric_map.get(int(mid)) if mid is not None else None
        items.append(d)
    return items


def get_post_detail(conn: sqlite3.Connection, post_id: int) -> Optional[Dict[str, Any]]:
    """帖子完整档案：JSON 字段安全解析 + 流量快照时间序列 + step_runs + comments。"""
    _ensure_row_factory(conn)
    try:
        pid = int(post_id)
    except (TypeError, ValueError):
        raise ValueError("帖子 ID 无效")
    row = conn.execute("SELECT * FROM posts WHERE id = ?", (pid,)).fetchone()
    if row is None:
        return None

    post = dict(row)
    # JSON 字段安全解析为对象（同时保留 *_json_raw 原始字符串便于排查）
    paths = _parse_json_safe(post.get("image_paths_json"), [])
    post["image_paths_json_raw"] = post.get("image_paths_json")
    post["image_paths"] = paths if isinstance(paths, list) else []
    post["image_paths_json"] = post["image_paths"]

    for json_col, parsed_name in (
        ("outline_json", "outline"),
        ("review_notes_json", "review_notes"),
        ("gate_report_json", "gate_report"),
    ):
        parsed = _parse_json_safe(post.get(json_col))
        post[json_col + "_raw"] = post.get(json_col)
        post[parsed_name] = parsed
        post[json_col] = parsed

    content_id = post.get("content_id") or ""
    metrics_rows = conn.execute(
        "SELECT * FROM post_metrics "
        "WHERE post_id = ? OR (content_id IS NOT NULL AND content_id != '' AND content_id = ?) "
        "ORDER BY captured_at ASC, id ASC",
        (pid, str(content_id)),
    ).fetchall()
    metrics: List[Dict[str, Any]] = []
    for m in metrics_rows:
        item = dict(m)
        item["raw"] = _parse_json_safe(item.get("raw_json"))
        metrics.append(item)

    step_runs = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM step_runs WHERE post_id = ? "
            "ORDER BY started_at DESC, id DESC LIMIT 100",
            (pid,),
        ).fetchall()
    ]

    comments: List[Dict[str, Any]] = []
    if content_id:
        comments = [
            dict(r)
            for r in conn.execute(
                "SELECT id, content_id, comment_id, parent_id, author_name, author_id, "
                "text, comment_time, classification, action, planned_reply_at, reply_text, "
                "reply_status, created_at, updated_at "
                "FROM comments WHERE content_id = ? "
                "ORDER BY COALESCE(comment_time, created_at) DESC, id DESC LIMIT 200",
                (str(content_id),),
            ).fetchall()
        ]

    result = dict(post)
    result["post"] = post
    result["metrics"] = metrics
    result["step_runs"] = step_runs
    result["comments"] = comments
    return result


def update_post_action(
    conn: sqlite3.Connection,
    post_id: int,
    action: str,
    note: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """受控修改帖子状态：仅允许 skip / reset_planned / mark_ready。"""
    _ensure_row_factory(conn)
    try:
        pid = int(post_id)
    except (TypeError, ValueError):
        raise ValueError("帖子 ID 无效")

    if not isinstance(action, str) or action not in POST_ACTION_MAP:
        raise ValueError(
            "不支持的帖子动作：" + str(action)
            + "；仅允许：" + " / ".join(POST_ACTIONS) + "（不允许直接置为 published）"
        )

    note_clean: Optional[str] = None
    if note is not None:
        if not isinstance(note, str):
            raise ValueError("note 必须为字符串")
        note_clean = note.strip()
        if len(note_clean) > MAX_NOTE_LEN:
            raise ValueError(f"note 过长（上限 {MAX_NOTE_LEN} 字）")
        if note_clean == "":
            note_clean = None

    row = conn.execute("SELECT * FROM posts WHERE id = ?", (pid,)).fetchone()
    if row is None:
        return None

    previous_status = row["status"]
    new_status = POST_ACTION_MAP[action]
    now_s = now_iso()

    sets = ["status = ?", "updated_at = ?"]
    params: List[Any] = [new_status, now_s]
    if action in ("reset_planned", "mark_ready"):
        sets.append("last_error = NULL")

    if note_clean is not None:
        parsed_notes = _parse_json_safe(row["review_notes_json"])
        if isinstance(parsed_notes, dict):
            notes_obj = dict(parsed_notes)
        elif parsed_notes is None:
            notes_obj = {}
        else:
            notes_obj = {"previous": parsed_notes}
        notes_obj["manual_action"] = action
        notes_obj["manual_note"] = note_clean
        notes_obj["manual_action_at"] = now_s
        sets.append("review_notes_json = ?")
        params.append(json.dumps(notes_obj, ensure_ascii=False))

    params.append(pid)
    conn.execute(f"UPDATE posts SET {', '.join(sets)} WHERE id = ?", params)
    conn.commit()

    return {
        "post_id": pid,
        "action": action,
        "previous_status": previous_status,
        "status": new_status,
        "note": note_clean,
        "updated_at": now_s,
    }


# ---------------------------------------------------------------------------
# 流量与复盘分析
# ---------------------------------------------------------------------------

def _metric_stats(rows: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    views = [r["view_count"] for r in rows if r.get("view_count") is not None]
    likes = [r["like_count"] for r in rows if r.get("like_count") is not None]
    comments = [r["comment_num"] for r in rows if r.get("comment_num") is not None]
    return {
        "count": len(rows),
        "avg_view_count": _mean(views),
        "median_view_count": _median(views),
        "avg_like_count": _mean(likes),
        "median_like_count": _median(likes),
        "avg_comment_num": _mean(comments),
        "median_comment_num": _median(comments),
    }


def _latest_metric_for_post(
    conn: sqlite3.Connection, post_id: int, content_id: Optional[str]
) -> Optional[Dict[str, Any]]:
    cid = str(content_id or "")
    if cid:
        row = conn.execute(
            "SELECT * FROM post_metrics WHERE post_id = ? OR content_id = ? "
            "ORDER BY captured_at DESC, id DESC LIMIT 1",
            (post_id, cid),
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT * FROM post_metrics WHERE post_id = ? "
            "ORDER BY captured_at DESC, id DESC LIMIT 1",
            (post_id,),
        ).fetchone()
    return dict(row) if row is not None else None


def _latest_metric_published_rows(conn: sqlite3.Connection) -> List[Dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT p.id AS post_id, p.format_type, p.has_images, p.topic_alive,
               m.view_count, m.like_count, m.comment_num,
               m.topic_alive AS metric_topic_alive
        FROM posts p
        JOIN post_metrics m ON m.id = (
            SELECT m2.id FROM post_metrics m2
            WHERE m2.post_id = p.id
               OR (p.content_id IS NOT NULL AND p.content_id != ''
                   AND m2.content_id = p.content_id)
            ORDER BY m2.captured_at DESC, m2.id DESC LIMIT 1
        )
        WHERE p.status = 'published'
        """
    ).fetchall()
    return [dict(r) for r in rows]


def get_analytics(conn: sqlite3.Connection) -> Dict[str, Any]:
    """流量复盘：按快照标签 / 格式 / 配图 / 话题存活分组 + 防机器人提醒指标。"""
    _ensure_row_factory(conn)

    # 1) 按快照标签统计平均值 / 中位数
    label_buckets: Dict[str, List[Dict[str, Any]]] = {lbl: [] for lbl in SNAPSHOT_LABELS}
    extra_labels: List[str] = []
    for row in conn.execute(
        "SELECT snapshot_label, view_count, like_count, comment_num, quote_num "
        "FROM post_metrics"
    ).fetchall():
        item = dict(row)
        lbl = str(item.get("snapshot_label") or "unknown")
        if lbl not in label_buckets:
            label_buckets[lbl] = []
            extra_labels.append(lbl)
        label_buckets[lbl].append(item)

    by_label: List[Dict[str, Any]] = []
    for lbl in list(SNAPSHOT_LABELS) + extra_labels:
        entry = {"snapshot_label": lbl}
        entry.update(_metric_stats(label_buckets[lbl]))
        by_label.append(entry)

    # 2) 按 format_type / has_images / topic_alive 分组（每篇已发帖取最新快照）
    per_post = _latest_metric_published_rows(conn)

    def _group(rows: Sequence[Mapping[str, Any]], key_fn) -> Dict[Any, List[Mapping[str, Any]]]:
        out: Dict[Any, List[Mapping[str, Any]]] = {}
        for r in rows:
            out.setdefault(key_fn(r), []).append(r)
        return out

    groups_format = _group(per_post, lambda r: r.get("format_type"))
    by_format_type: List[Dict[str, Any]] = []
    for fmt, rs in sorted(
        groups_format.items(), key=lambda kv: (-len(kv[1]), str(kv[0] or ""))
    ):
        entry = {
            "format_type": fmt,
            "label": fmt if fmt not in (None, "") else "未分类",
        }
        entry.update(_metric_stats(rs))
        by_format_type.append(entry)

    groups_images = _group(per_post, lambda r: 1 if int(r.get("has_images") or 0) else 0)
    by_has_images: List[Dict[str, Any]] = []
    for key, label in ((1, "有图"), (0, "无图")):
        rs = groups_images.get(key, [])
        entry = {"has_images": key, "label": label}
        entry.update(_metric_stats(rs))
        by_has_images.append(entry)

    def _topic_key(r: Mapping[str, Any]) -> Optional[int]:
        ta = r.get("topic_alive")
        if ta is None:
            ta = r.get("metric_topic_alive")
        if ta is None:
            return None
        return 1 if int(ta) else 0

    groups_topic = _group(per_post, _topic_key)
    by_topic_alive: List[Dict[str, Any]] = []
    for key, label in ((1, "存活"), (0, "下架"), (None, "未知")):
        rs = groups_topic.get(key, [])
        entry = {"topic_alive": key, "label": label}
        entry.update(_metric_stats(rs))
        by_topic_alive.append(entry)

    # 3) 防机器人 / 重复度提醒：最近 10 篇（跳过 skipped）
    recent_rows = conn.execute(
        "SELECT id, content_id, post_date, status, actual_at, target_at, format_type, "
        "ending_type, topic_id, topic_title, summary, has_images "
        "FROM posts WHERE status != 'skipped' "
        "ORDER BY COALESCE(actual_at, target_at, post_date, created_at) DESC, id DESC "
        "LIMIT 10"
    ).fetchall()
    recent: List[Dict[str, Any]] = [dict(r) for r in recent_rows]
    recent_count = len(recent)

    # 3.1 连续同结尾类型（按时间正序计算最长连续段与末尾连续段）
    chronological = list(reversed(recent))
    best_len, best_type = 0, None
    cur_len, cur_type = 0, None
    for r in chronological:
        et = str(r.get("ending_type") or "").strip()
        if not et:
            cur_len, cur_type = 0, None
            continue
        if et == cur_type:
            cur_len += 1
        else:
            cur_type, cur_len = et, 1
        if cur_len > best_len:
            best_len, best_type = cur_len, et

    trail_len, trail_type = 0, None
    for r in reversed(chronological):
        et = str(r.get("ending_type") or "").strip()
        if not et:
            break
        if trail_type is None:
            trail_type, trail_len = et, 1
        elif et == trail_type:
            trail_len += 1
        else:
            break
    same_ending_warn = best_len >= 3

    # 3.2 同一话题出现次数
    topic_counts: Dict[str, Dict[str, Any]] = {}
    for r in recent:
        tid = r.get("topic_id")
        title = r.get("topic_title")
        if not tid and not title:
            continue
        key = str(tid) if tid else f"title:{title}"
        entry = topic_counts.setdefault(
            key, {"topic_id": tid, "topic_title": title, "count": 0}
        )
        entry["count"] += 1
    topic_list = sorted(
        topic_counts.values(),
        key=lambda x: (-int(x["count"]), str(x.get("topic_title") or "")),
    )
    max_topic_count = int(topic_list[0]["count"]) if topic_list else 0
    repeated_topics = [t for t in topic_list if int(t["count"]) >= 2]
    topic_reuse_warn = max_topic_count >= 2

    # 3.3 摘要包含「空仓」的比例
    empty_count = sum(
        1 for r in recent if "空仓" in str(r.get("summary") or "")
    )
    empty_ratio = (empty_count / recent_count) if recent_count else 0.0
    empty_position_warn = recent_count > 0 and empty_ratio >= 0.5

    # 3.4 平均发帖间隔（分钟）
    post_times: List[datetime] = []
    for r in recent:
        raw_time = r.get("actual_at") or r.get("target_at") or r.get("post_date")
        dt = parse_datetime(raw_time)
        if dt is not None:
            post_times.append(dt)
    post_times.sort()
    intervals = [
        (b - a).total_seconds() / 60.0
        for a, b in zip(post_times, post_times[1:])
        if b >= a
    ]
    avg_interval_min = _mean(intervals)

    # 3.5 近 10 篇平均点赞 / 评论（取各自最新快照）
    likes_vals: List[Optional[int]] = []
    comments_vals: List[Optional[int]] = []
    for r in recent:
        latest = _latest_metric_for_post(conn, int(r["id"]), r.get("content_id"))
        if latest is None:
            continue
        likes_vals.append(latest.get("like_count"))
        comments_vals.append(latest.get("comment_num"))
    avg_like_count = _mean(likes_vals)
    avg_comment_num = _mean(comments_vals)
    low_engagement = (
        (avg_like_count is not None and avg_like_count < 1.0)
        or (avg_comment_num is not None and avg_comment_num < 0.5)
    )

    warnings: List[Dict[str, str]] = []
    if same_ending_warn:
        display_type = trail_type if trail_len == best_len else best_type
        warnings.append({
            "key": "same_ending",
            "level": "warn",
            "message": (
                f"最近 {recent_count} 篇里有连续 {best_len} 篇结尾类型相同"
                f"（{display_type or '未知'}），建议换换结尾方式"
            ),
        })
    if topic_reuse_warn:
        top_topic = topic_list[0]
        top_label = top_topic.get("topic_title") or top_topic.get("topic_id") or "某话题"
        warnings.append({
            "key": "topic_reuse",
            "level": "warn",
            "message": (
                f"最近 {recent_count} 篇里话题「{top_label}」出现 {max_topic_count} 次，"
                "注意话题复用"
            ),
        })
    if empty_position_warn:
        warnings.append({
            "key": "empty_position",
            "level": "warn",
            "message": (
                f"最近 {recent_count} 篇中 {empty_count} 篇摘要包含「空仓」"
                f"（{empty_ratio * 100:.0f}%），注意表达多样性"
            ),
        })
    if low_engagement:
        like_txt = "—" if avg_like_count is None else f"{avg_like_count:.1f}"
        comment_txt = "—" if avg_comment_num is None else f"{avg_comment_num:.1f}"
        warnings.append({
            "key": "low_engagement",
            "level": "warn",
            "message": (
                f"近 {recent_count} 篇平均点赞 {like_txt}、评论 {comment_txt}，"
                "互动偏低，注意复盘内容质量"
            ),
        })

    recent_items = [
        {
            "id": r.get("id"),
            "post_date": r.get("post_date"),
            "status": r.get("status"),
            "format_type": r.get("format_type"),
            "ending_type": r.get("ending_type"),
            "topic_id": r.get("topic_id"),
            "topic_title": r.get("topic_title"),
            "summary": r.get("summary"),
            "has_images": r.get("has_images"),
        }
        for r in recent
    ]

    anti_bot = {
        "recent_count": recent_count,
        "same_ending_type": trail_type if trail_len == best_len else best_type,
        "same_ending_streak": best_len,
        "same_ending": {
            "ending_type": trail_type if trail_len == best_len else best_type,
            "max_streak": best_len,
            "trailing_streak": trail_len,
            "trailing_type": trail_type,
            "warn": same_ending_warn,
        },
        "topic_max_count": max_topic_count,
        "topic_reuse": {
            "max_count": max_topic_count,
            "topics": topic_list,
            "repeated": repeated_topics,
            "warn": topic_reuse_warn,
        },
        "empty_position_count": empty_count,
        "empty_position_total": recent_count,
        "empty_position_ratio": empty_ratio,
        "empty_position": {
            "count": empty_count,
            "total": recent_count,
            "ratio": empty_ratio,
            "warn": empty_position_warn,
        },
        "avg_interval_min": avg_interval_min,
        "avg_like_count": avg_like_count,
        "avg_comment_num": avg_comment_num,
        "low_engagement": low_engagement,
        "low_engagement_threshold": {"avg_like_count": 1.0, "avg_comment_num": 0.5},
        "warnings": warnings,
        "recent_posts": recent_items,
    }

    return {
        "generated_at": now_iso(),
        "by_label": by_label,
        "by_format_type": by_format_type,
        "by_has_images": by_has_images,
        "by_topic_alive": by_topic_alive,
        "anti_bot": anti_bot,
        "reminders": warnings,
    }


# ---------------------------------------------------------------------------
# 评论列表 / 受控动作
# ---------------------------------------------------------------------------

def _comment_action_counts(conn: sqlite3.Connection) -> Dict[str, int]:
    counts: Dict[str, int] = {a: 0 for a in COMMENT_ACTION_VALUES}
    for row in conn.execute("SELECT action, COUNT(*) AS c FROM comments GROUP BY action"):
        counts[str(row["action"])] = int(row["c"])
    return counts


def comment_bucket_counts(conn: sqlite3.Connection) -> Dict[str, int]:
    """返回 all / human / queue / done 四个分组的评论数量。"""
    _ensure_row_factory(conn)
    by_action = _comment_action_counts(conn)
    return {
        "all": sum(by_action.values()),
        "human": by_action.get("new", 0) + by_action.get("needs_human", 0),
        "queue": by_action.get("pending_reply", 0),
        "done": by_action.get("replied", 0) + by_action.get("ignored", 0),
    }


def list_comments(
    conn: sqlite3.Connection,
    bucket: str = "all",
    limit: int = 100,
) -> List[Dict[str, Any]]:
    """评论列表（含关联帖子摘要与排队倒计时秒数）。"""
    _ensure_row_factory(conn)
    if bucket not in COMMENT_BUCKETS:
        raise ValueError(
            "无效的评论分组：" + str(bucket) + "；仅支持 " + " / ".join(COMMENT_BUCKETS.keys())
        )
    lim = _clamp_limit(limit)
    actions = COMMENT_BUCKETS[bucket]
    where = ""
    params: List[Any] = []
    if actions:
        placeholders = ",".join("?" for _ in actions)
        where = f"WHERE c.action IN ({placeholders})"
        params.extend(actions)

    if bucket == "queue":
        order = "ORDER BY c.planned_reply_at ASC, c.id ASC"
    else:
        order = "ORDER BY COALESCE(c.comment_time, c.created_at) DESC, c.id DESC"

    sql = f"""
        SELECT c.id, c.content_id, c.comment_id, c.parent_id, c.author_name, c.author_id,
               c.text, c.comment_time, c.classification, c.action, c.planned_reply_at,
               c.reply_text, c.reply_status, c.created_at, c.updated_at,
               p.id AS post_id, p.post_date AS post_date, p.status AS post_status,
               p.summary AS post_summary, p.topic_title AS post_topic_title
        FROM comments c
        LEFT JOIN posts p ON p.content_id = c.content_id
        {where}
        {order}
        LIMIT ?
    """
    rows = conn.execute(sql, params + [lim]).fetchall()
    now_dt = datetime.now(get_tz())
    items: List[Dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        planned = item.get("planned_reply_at")
        if planned:
            dt = parse_datetime(planned)
            item["seconds_until_reply"] = (
                int((dt - now_dt).total_seconds()) if dt is not None else None
            )
        else:
            item["seconds_until_reply"] = None
        items.append(item)
    return items


def _find_comment_row(conn: sqlite3.Connection, comment_id: Any) -> Optional[sqlite3.Row]:
    if isinstance(comment_id, int) and not isinstance(comment_id, bool):
        return conn.execute(
            "SELECT * FROM comments WHERE id = ?", (comment_id,)
        ).fetchone()
    cid = str(comment_id)
    row = conn.execute(
        "SELECT * FROM comments WHERE comment_id = ?", (cid,)
    ).fetchone()
    if row is not None:
        return row
    if cid.strip().isdigit():
        return conn.execute(
            "SELECT * FROM comments WHERE id = ?", (int(cid.strip()),)
        ).fetchone()
    return None


def update_comment_action(
    conn: sqlite3.Connection,
    comment_id: Any,
    action: str,
    reply_text: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """受控处理评论：ignore | needs_human | queue_reply | save_draft。"""
    _ensure_row_factory(conn)
    if not isinstance(action, str) or action not in COMMENT_ACTIONS:
        raise ValueError(
            "不支持的评论动作：" + str(action)
            + "；仅允许：" + " / ".join(COMMENT_ACTIONS)
        )
    if reply_text is not None and not isinstance(reply_text, str):
        raise ValueError("reply_text 必须为字符串")
    if reply_text is not None and len(reply_text) > MAX_REPLY_LEN:
        raise ValueError(f"回复内容过长（上限 {MAX_REPLY_LEN} 字）")

    row = _find_comment_row(conn, comment_id)
    if row is None:
        return None

    now_dt = datetime.now(get_tz())
    now_s = to_iso(now_dt, None) or now_iso()
    existing_action = row["action"]
    sets: List[str] = []
    params: List[Any] = []

    if action == "ignore":
        sets = ["action = 'ignored'", "planned_reply_at = NULL", "updated_at = ?"]
        params = [now_s]
    elif action == "needs_human":
        sets = ["action = 'needs_human'", "planned_reply_at = NULL", "updated_at = ?"]
        params = [now_s]
    elif action == "queue_reply":
        text = reply_text if (reply_text is not None and reply_text.strip()) else row["reply_text"]
        if text is None or not str(text).strip():
            raise ValueError("加入回复队列前请先填写回复内容")
        planned = to_iso(now_dt + timedelta(seconds=QUEUE_REPLY_DELAY_SEC), None)
        sets = [
            "action = 'pending_reply'",
            "reply_text = ?",
            "planned_reply_at = ?",
            "reply_status = 'queued'",
            "updated_at = ?",
        ]
        params = [text, planned, now_s]
    elif action == "save_draft":
        text = reply_text if reply_text is not None else row["reply_text"]
        if text is None or not str(text).strip():
            raise ValueError("保存草稿需要填写回复内容")
        new_action = "needs_human" if existing_action == "new" else existing_action
        sets = [
            "action = ?",
            "reply_text = ?",
            "reply_status = 'draft'",
            "updated_at = ?",
        ]
        params = [new_action, text, now_s]

    params.append(int(row["id"]))
    conn.execute(f"UPDATE comments SET {', '.join(sets)} WHERE id = ?", params)
    conn.commit()

    updated = conn.execute(
        "SELECT * FROM comments WHERE id = ?", (int(row["id"]),)
    ).fetchone()
    result: Dict[str, Any] = {
        "id": int(updated["id"]),
        "comment_id": updated["comment_id"],
        "content_id": updated["content_id"],
        "action": action,
        "db_action": updated["action"],
        "reply_text": updated["reply_text"],
        "planned_reply_at": updated["planned_reply_at"],
        "reply_status": updated["reply_status"],
        "updated_at": updated["updated_at"],
        "seconds_until_reply": None,
    }
    if updated["planned_reply_at"]:
        dt = parse_datetime(updated["planned_reply_at"])
        if dt is not None:
            result["seconds_until_reply"] = int((dt - now_dt).total_seconds())
    return result


# ---------------------------------------------------------------------------
# 健康 / 日志 / 话题 / 告警
# ---------------------------------------------------------------------------

def list_health_and_logs(
    conn: sqlite3.Connection,
    step_name: Optional[str] = None,
    status: Optional[str] = None,
    limit: int = 100,
) -> Dict[str, Any]:
    """健康检查（最新 + 历史）、step_runs、alerts、topics（含下架高亮）。"""
    _ensure_row_factory(conn)
    lim = _clamp_limit(limit)

    if status is not None and str(status).strip() != "":
        status = str(status).strip()
        if status not in ("ok", "warn", "error", "skipped"):
            raise ValueError(
                "无效的步骤状态：" + status + "；仅支持 ok / warn / error / skipped"
            )
    else:
        status = None
    if step_name is not None:
        step_name = str(step_name).strip() or None

    health_map = _latest_health_map(conn)
    health_latest = list(health_map.values())
    health_overall = _worst_status([r.get("status") for r in health_latest])

    health_history: List[Dict[str, Any]] = []
    for row in conn.execute(
        "SELECT * FROM system_health ORDER BY checked_at DESC, id DESC LIMIT ?", (lim,)
    ).fetchall():
        item = dict(row)
        item["raw"] = _parse_json_safe(item.get("raw_json"))
        health_history.append(item)

    clauses: List[str] = []
    params: List[Any] = []
    if step_name:
        clauses.append("step_name = ?")
        params.append(step_name)
    if status:
        clauses.append("status = ?")
        params.append(status)
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    step_runs = [
        dict(r)
        for r in conn.execute(
            f"SELECT * FROM step_runs {where} ORDER BY started_at DESC, id DESC LIMIT ?",
            params + [lim],
        ).fetchall()
    ]
    step_names = [
        str(r["step_name"])
        for r in conn.execute(
            "SELECT DISTINCT step_name FROM step_runs ORDER BY step_name"
        ).fetchall()
    ]

    alerts = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM alerts ORDER BY created_at DESC, id DESC LIMIT ?",
            (min(lim, 200),),
        ).fetchall()
    ]
    alert_counts: Dict[str, int] = {s: 0 for s in ("pending", "sent", "failed", "suppressed")}
    for row in conn.execute("SELECT sent_status, COUNT(*) AS c FROM alerts GROUP BY sent_status"):
        alert_counts[str(row["sent_status"])] = int(row["c"])

    dead_rows = conn.execute(
        "SELECT * FROM topics WHERE is_alive = 0 "
        "ORDER BY COALESCE(last_missing_at, last_seen_at, first_seen_at, '') DESC, id DESC"
    ).fetchall()
    dead_topics: List[Dict[str, Any]] = []
    for r in dead_rows:
        item = dict(r)
        item["is_dead"] = True
        dead_topics.append(item)

    topic_rows = conn.execute(
        "SELECT * FROM topics ORDER BY is_alive ASC, "
        "COALESCE(last_missing_at, last_seen_at, first_seen_at, '') DESC, id DESC LIMIT ?",
        (lim,),
    ).fetchall()
    topics: List[Dict[str, Any]] = []
    for r in topic_rows:
        item = dict(r)
        item["is_dead"] = item.get("is_alive") == 0
        topics.append(item)

    topic_counts_row = conn.execute(
        "SELECT "
        "COALESCE(SUM(CASE WHEN is_alive = 0 THEN 1 ELSE 0 END), 0) AS dead, "
        "COALESCE(SUM(CASE WHEN is_alive = 1 THEN 1 ELSE 0 END), 0) AS alive "
        "FROM topics"
    ).fetchone()
    alive_n = int(topic_counts_row["alive"]) if topic_counts_row is not None else 0
    dead_n = int(topic_counts_row["dead"]) if topic_counts_row is not None else 0

    return {
        "generated_at": now_iso(),
        "health_overall": health_overall,
        "health_latest": health_latest,
        "health_history": health_history,
        "step_runs": step_runs,
        "step_names": step_names,
        "alerts": alerts,
        "alert_counts": alert_counts,
        "pending_alerts": alert_counts["pending"],
        "topics": topics,
        "dead_topics": dead_topics,
        "topic_counts": {"alive": alive_n, "dead": dead_n, "total": alive_n + dead_n},
        "filters": {"step_name": step_name, "status": status, "limit": lim},
    }
