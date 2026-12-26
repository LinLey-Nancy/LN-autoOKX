# -*- coding: utf-8 -*-
"""受控读写动作层：供 Telegram Bot 等自动化入口调用的只读聚合与白名单写入。

设计约束：
- 只读查询不修改数据；写入仅限白名单动作 / 白名单设置键，绝不接受任意 SQL。
- 所有文本字段原样返回（不做 HTML 转义）。
- 与 automation.db 的 schema 保持兼容，纯 Python 3.9+ 标准库，不依赖任何第三方包。
- 本模块由原面板数据层中与面板无关的受控动作提取而来，
  不包含任何 HTML / HTTP 面板代码。
"""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime, timedelta
from typing import Any, Dict, List, Mapping, Optional, Tuple

from . import db as dbmod
from .config import get_tz, now_iso, parse_datetime, to_iso

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

POST_STATUSES: Tuple[str, ...] = (
    "candidate", "planned", "outlined", "drafted", "reviewed",
    "ready", "publishing", "published", "skipped", "failed",
)

# 允许的动作 -> 目标状态（明确不允许直接置为 published）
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


def _escape_like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _worst_status(statuses: Any) -> str:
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
    """返回类型化设置（bool / int / str）。"""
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
# 帖子列表 / 受控动作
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
               p.post_kind, p.article_title, p.approval_status,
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
    if action == "reset_planned":
        # 人工重置为计划中：清掉 prepare 自动重试计数/耗尽标记，允许重新被 scheduler 选中
        try:
            dbmod.set_setting(conn, f"prepare_retry_count:{pid}", "0")
            dbmod.set_setting(conn, f"prepare_retry_exhausted:{pid}", "")
        except Exception:  # noqa: BLE001
            pass
    # 跳过 / 重置为计划中时释放对个人观点的预留；重置时把已 used 的观点恢复可用
    if action in ("skip", "reset_planned"):
        try:
            from . import user_notes as user_notes_mod
            user_notes_mod.release_notes_for_post(
                conn, pid, reopen_used=(action == "reset_planned"),
            )
        except Exception:  # noqa: BLE001
            pass

    return {
        "post_id": pid,
        "action": action,
        "previous_status": previous_status,
        "status": new_status,
        "note": note_clean,
        "updated_at": now_s,
    }


# ---------------------------------------------------------------------------
# 评论列表 / 受控动作
# ---------------------------------------------------------------------------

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
