# -*- coding: utf-8 -*-
"""SQLite 连接管理与幂等 schema 迁移，以及常用读写辅助函数。

连接默认开启：WAL、foreign_keys=ON、busy_timeout=5000、row_factory=sqlite3.Row。
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Union

from .config import now_iso, parse_datetime, to_iso

SCHEMA_VERSION = 1


# ---------------------------------------------------------------------------
# 默认配置项
# ---------------------------------------------------------------------------

DEFAULT_SETTINGS: Dict[str, str] = {
    "paused": "0",
    "publish_mode": "draft_only",
    "auto_reply_enabled": "0",
    "daily_min_posts": "3",
    "daily_max_posts": "6",
    "min_interval_min": "25",
    "quiet_start": "00:00",
    "quiet_end": "07:30",
}


# ---------------------------------------------------------------------------
# Schema（v1）
# ---------------------------------------------------------------------------

_SCHEMA_V1 = r"""
CREATE TABLE IF NOT EXISTS posts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    post_date TEXT,
    seq_no INTEGER,
    status TEXT NOT NULL DEFAULT 'candidate'
        CHECK (status IN ('candidate','planned','outlined','drafted','reviewed','ready',
                          'publishing','published','skipped','failed')),
    target_at TEXT,
    actual_at TEXT,
    format_type TEXT,
    column_tag TEXT,
    topic_id TEXT,
    topic_title TEXT,
    topic_alive INTEGER CHECK (topic_alive IS NULL OR topic_alive IN (0, 1)),
    ending_type TEXT,
    has_images INTEGER NOT NULL DEFAULT 0 CHECK (has_images IN (0, 1)),
    image_paths_json TEXT,
    prediction_event_id TEXT,
    topic_source TEXT,
    first_hand_note TEXT,
    summary TEXT,
    outline_json TEXT,
    draft_text TEXT,
    review_notes_json TEXT,
    gate_report_json TEXT,
    final_text TEXT,
    publish_id TEXT,
    content_id TEXT UNIQUE,
    review_state INTEGER,
    last_error TEXT,
    source_origin TEXT NOT NULL DEFAULT 'auto'
        CHECK (source_origin IN ('auto','history_import','manual')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_posts_status ON posts(status);
CREATE INDEX IF NOT EXISTS idx_posts_post_date ON posts(post_date);
CREATE INDEX IF NOT EXISTS idx_posts_content_id ON posts(content_id);

CREATE TABLE IF NOT EXISTS step_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    step_name TEXT NOT NULL,
    post_id INTEGER REFERENCES posts(id) ON DELETE SET NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    duration_ms INTEGER,
    status TEXT NOT NULL DEFAULT 'ok'
        CHECK (status IN ('ok','warn','error','skipped')),
    retry_count INTEGER NOT NULL DEFAULT 0,
    summary TEXT,
    error_text TEXT,
    log_path TEXT
);

CREATE INDEX IF NOT EXISTS idx_step_runs_step_name ON step_runs(step_name);
CREATE INDEX IF NOT EXISTS idx_step_runs_started_at ON step_runs(started_at);

CREATE TABLE IF NOT EXISTS post_metrics (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    content_id TEXT NOT NULL,
    post_id INTEGER REFERENCES posts(id) ON DELETE SET NULL,
    snapshot_label TEXT NOT NULL
        CHECK (snapshot_label IN ('15m','1h','6h','24h','72h','manual','import')),
    captured_at TEXT NOT NULL,
    view_count INTEGER,
    like_count INTEGER,
    comment_num INTEGER,
    quote_num INTEGER,
    review_state INTEGER,
    topic_alive INTEGER CHECK (topic_alive IS NULL OR topic_alive IN (0, 1)),
    raw_json TEXT
);

CREATE INDEX IF NOT EXISTS idx_post_metrics_content_id ON post_metrics(content_id);
-- 自动快照与 import 每个 content_id 同标签只保留一条；manual 允许重复
CREATE UNIQUE INDEX IF NOT EXISTS idx_post_metrics_unique_label
    ON post_metrics(content_id, snapshot_label)
    WHERE snapshot_label IN ('15m','1h','6h','24h','72h','import');

CREATE TABLE IF NOT EXISTS comments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    content_id TEXT NOT NULL,
    comment_id TEXT NOT NULL UNIQUE,
    parent_id TEXT,
    author_name TEXT,
    author_id TEXT,
    text TEXT,
    comment_time TEXT,
    classification TEXT NOT NULL DEFAULT 'unclassified'
        CHECK (classification IN ('normal','correction','abuse','spam','risk','unclassified')),
    action TEXT NOT NULL DEFAULT 'new'
        CHECK (action IN ('new','pending_reply','replied','ignored','needs_human')),
    planned_reply_at TEXT,
    reply_text TEXT,
    reply_status TEXT,
    raw_json TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_comments_content_id ON comments(content_id);
CREATE INDEX IF NOT EXISTS idx_comments_action ON comments(action);

CREATE TABLE IF NOT EXISTS topics (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    topic_id TEXT NOT NULL UNIQUE,
    title TEXT,
    description TEXT,
    post_count INTEGER,
    read_count INTEGER,
    is_alive INTEGER NOT NULL DEFAULT 1 CHECK (is_alive IN (0, 1)),
    first_seen_at TEXT,
    last_seen_at TEXT,
    last_missing_at TEXT,
    raw_json TEXT
);

CREATE INDEX IF NOT EXISTS idx_topics_is_alive ON topics(is_alive);

CREATE TABLE IF NOT EXISTS materials (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    external_id TEXT NOT NULL,
    title TEXT,
    url TEXT,
    summary TEXT,
    coin_tags_json TEXT,
    published_at TEXT,
    fetched_at TEXT NOT NULL,
    raw_json TEXT,
    UNIQUE (source, external_id)
);

CREATE INDEX IF NOT EXISTS idx_materials_source ON materials(source);
CREATE INDEX IF NOT EXISTS idx_materials_fetched_at ON materials(fetched_at);

CREATE TABLE IF NOT EXISTS system_health (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    check_name TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('ok','warn','error')),
    detail TEXT,
    checked_at TEXT NOT NULL,
    raw_json TEXT
);

CREATE INDEX IF NOT EXISTS idx_system_health_check_name ON system_health(check_name);
CREATE INDEX IF NOT EXISTS idx_system_health_checked_at ON system_health(checked_at);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    dedupe_key TEXT,
    level TEXT NOT NULL CHECK (level IN ('info','warn','error')),
    title TEXT,
    body TEXT,
    channel TEXT,
    sent_status TEXT NOT NULL DEFAULT 'pending'
        CHECK (sent_status IN ('pending','sent','failed','suppressed')),
    created_at TEXT NOT NULL,
    sent_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_alerts_dedupe_key ON alerts(dedupe_key, created_at);
CREATE INDEX IF NOT EXISTS idx_alerts_sent_status ON alerts(sent_status);
"""

_SCHEMA_V2 = """
CREATE TABLE IF NOT EXISTS comment_syncs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    content_id TEXT NOT NULL,
    age_label TEXT NOT NULL,
    synced_at TEXT NOT NULL,
    UNIQUE (content_id, age_label)
);

CREATE INDEX IF NOT EXISTS idx_comment_syncs_content ON comment_syncs(content_id);
"""

MIGRATIONS = [
    (1, _SCHEMA_V1),
    (2, _SCHEMA_V2),
]


# ---------------------------------------------------------------------------
# 连接与迁移
# ---------------------------------------------------------------------------

def connect(db_path: Union[str, Path]) -> sqlite3.Connection:
    """打开 SQLite 连接并设置 WAL / 外键 / busy_timeout / Row 工厂。"""
    path_str = str(db_path)
    if path_str == ":memory:":
        target = ":memory:"
    else:
        p = Path(path_str)
        p.parent.mkdir(parents=True, exist_ok=True)
        target = str(p)
    conn = sqlite3.connect(target, timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def migrate(conn: sqlite3.Connection) -> int:
    """幂等执行 schema 迁移，返回当前 schema 版本号。"""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_version ("
        "version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
    )
    row = conn.execute("SELECT COALESCE(MAX(version), 0) AS v FROM schema_version").fetchone()
    current = int(row["v"]) if row is not None else 0
    for version, sql in MIGRATIONS:
        if version <= current:
            continue
        conn.executescript(sql)
        conn.execute(
            "INSERT OR IGNORE INTO schema_version(version, applied_at) VALUES (?, ?)",
            (version, now_iso()),
        )
        conn.commit()
        current = version
    return current


def init_db(db_path: Union[str, Path]) -> sqlite3.Connection:
    """建库 + 迁移 + 初始化默认 settings，返回已打开的连接。"""
    conn = connect(db_path)
    migrate(conn)
    ensure_default_settings(conn)
    conn.commit()
    return conn


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------

def _ts(value: Any = None, tz_name: Optional[str] = None) -> str:
    """把时间值规范成带时区偏移的 ISO 字符串；None 表示当前时间。"""
    if value is None:
        return now_iso(tz_name)
    dt = parse_datetime(value, tz_name)
    if dt is not None:
        return to_iso(dt, tz_name)
    return str(value)


def _raw(raw: Any) -> Optional[str]:
    if raw is None:
        return None
    if isinstance(raw, str):
        return raw
    return json.dumps(raw, ensure_ascii=False, separators=(",", ":"))


def _int_or_none(value: Any) -> Optional[int]:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# settings 辅助
# ---------------------------------------------------------------------------

def upsert_settings(
    conn: sqlite3.Connection,
    values: Optional[Mapping[str, Any]] = None,
    *,
    overwrite: bool = True,
    **kwargs: Any,
) -> int:
    """写入 / 更新多条 settings。overwrite=False 时只补缺失键。"""
    data: Dict[str, Any] = dict(values or {})
    data.update(kwargs)
    if not data:
        return 0
    now = now_iso()
    count = 0
    for key, value in data.items():
        sv = "" if value is None else str(value)
        if overwrite:
            conn.execute(
                "INSERT INTO settings(key, value, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                (str(key), sv, now),
            )
        else:
            conn.execute(
                "INSERT OR IGNORE INTO settings(key, value, updated_at) VALUES (?, ?, ?)",
                (str(key), sv, now),
            )
        count += 1
    conn.commit()
    return count


def ensure_default_settings(conn: sqlite3.Connection) -> None:
    """初始化默认 settings（已存在的键不覆盖）。"""
    upsert_settings(conn, DEFAULT_SETTINGS, overwrite=False)


def set_setting(conn: sqlite3.Connection, key: str, value: Any) -> None:
    upsert_settings(conn, {key: value}, overwrite=True)


def get_setting(conn: sqlite3.Connection, key: str, default: Optional[str] = None) -> Optional[str]:
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (str(key),)).fetchone()
    return row["value"] if row is not None else default


def get_settings(conn: sqlite3.Connection) -> Dict[str, str]:
    rows = conn.execute("SELECT key, value FROM settings ORDER BY key").fetchall()
    return {r["key"]: r["value"] for r in rows}


# ---------------------------------------------------------------------------
# step_runs / system_health
# ---------------------------------------------------------------------------

def record_step_run(
    conn: sqlite3.Connection,
    step_name: str,
    *,
    post_id: Optional[int] = None,
    started_at: Any = None,
    finished_at: Any = None,
    duration_ms: Optional[int] = None,
    status: str = "ok",
    retry_count: int = 0,
    summary: Optional[str] = None,
    error_text: Optional[str] = None,
    log_path: Optional[str] = None,
) -> int:
    """记录一次步骤运行，返回 step_runs.id。"""
    started_s = _ts(started_at)
    finished_s = _ts(finished_at)
    if duration_ms is None:
        s_dt = parse_datetime(started_s)
        f_dt = parse_datetime(finished_s)
        if s_dt is not None and f_dt is not None:
            duration_ms = max(0, int((f_dt - s_dt).total_seconds() * 1000))
    cur = conn.execute(
        "INSERT INTO step_runs(step_name, post_id, started_at, finished_at, duration_ms, "
        "status, retry_count, summary, error_text, log_path) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            step_name, post_id, started_s, finished_s, duration_ms, status,
            int(retry_count or 0), summary, error_text, log_path,
        ),
    )
    conn.commit()
    return int(cur.lastrowid)


def record_health(
    conn: sqlite3.Connection,
    check_name: str,
    status: str,
    detail: str = "",
    *,
    raw: Any = None,
    checked_at: Any = None,
) -> int:
    """写入一条 system_health 记录，返回 id。"""
    cur = conn.execute(
        "INSERT INTO system_health(check_name, status, detail, checked_at, raw_json) "
        "VALUES (?, ?, ?, ?, ?)",
        (check_name, status, detail, _ts(checked_at), _raw(raw)),
    )
    conn.commit()
    return int(cur.lastrowid)


# ---------------------------------------------------------------------------
# topics
# ---------------------------------------------------------------------------

def _normalize_topic(topic: Mapping[str, Any]) -> Dict[str, Any]:
    topic_id = topic.get("topic_id")
    if topic_id in (None, ""):
        topic_id = topic.get("id")
    if topic_id in (None, ""):
        topic_id = topic.get("activityKey")
    topic_id_s = "" if topic_id is None else str(topic_id).strip()
    if not topic_id_s:
        raise ValueError("upsert_topic 需要 topic_id 或 id")

    post_count = topic.get("post_count", topic.get("postCount"))
    read_count = topic.get("read_count", topic.get("readCount", topic.get("viewCount")))
    raw = topic.get("raw_json", topic.get("raw"))
    if raw is None:
        raw = {k: v for k, v in topic.items() if k not in ("raw_json", "raw")}
    return {
        "topic_id": topic_id_s,
        "title": topic.get("title"),
        "description": topic.get("description"),
        "post_count": _int_or_none(post_count),
        "read_count": _int_or_none(read_count),
        "raw_json": _raw(raw),
    }


def upsert_topic(
    conn: sqlite3.Connection,
    topic: Mapping[str, Any],
    *,
    seen_at: Any = None,
) -> int:
    """按 topic_id 幂等写入 / 更新话题，并置 is_alive=1。返回 topics.id。"""
    data = _normalize_topic(topic)
    now = _ts(seen_at)
    conn.execute(
        "INSERT INTO topics(topic_id, title, description, post_count, read_count, is_alive, "
        "first_seen_at, last_seen_at, last_missing_at, raw_json) "
        "VALUES (?, ?, ?, ?, ?, 1, ?, ?, NULL, ?) "
        "ON CONFLICT(topic_id) DO UPDATE SET "
        "  title = COALESCE(excluded.title, topics.title), "
        "  description = COALESCE(excluded.description, topics.description), "
        "  post_count = COALESCE(excluded.post_count, topics.post_count), "
        "  read_count = COALESCE(excluded.read_count, topics.read_count), "
        "  is_alive = 1, "
        "  last_seen_at = excluded.last_seen_at, "
        "  raw_json = COALESCE(excluded.raw_json, topics.raw_json)",
        (
            data["topic_id"], data["title"], data["description"], data["post_count"],
            data["read_count"], now, now, data["raw_json"],
        ),
    )
    conn.commit()
    row = conn.execute("SELECT id FROM topics WHERE topic_id = ?", (data["topic_id"],)).fetchone()
    return int(row["id"])


def mark_topic_missing(
    conn: sqlite3.Connection,
    topic_id: Union[str, int],
    missing_at: Any = None,
) -> None:
    """把话题标记为已下架（is_alive=0）并记录 last_missing_at。"""
    conn.execute(
        "UPDATE topics SET is_alive = 0, last_missing_at = ? WHERE topic_id = ?",
        (_ts(missing_at), str(topic_id)),
    )
    conn.commit()


# ---------------------------------------------------------------------------
# post_metrics
# ---------------------------------------------------------------------------

def add_metric(
    conn: sqlite3.Connection,
    content_id: Union[str, int],
    snapshot_label: str,
    *,
    post_id: Optional[int] = None,
    captured_at: Any = None,
    view_count: Optional[int] = None,
    like_count: Optional[int] = None,
    comment_num: Optional[int] = None,
    quote_num: Optional[int] = None,
    review_state: Optional[int] = None,
    topic_alive: Optional[int] = None,
    raw: Any = None,
) -> int:
    """写入一条流量快照，返回 id。

    非 manual 标签按 (content_id, snapshot_label) 幂等更新（不产生重复行）；
    manual 每次新增一行。
    """
    cid = str(content_id)
    captured_s = _ts(captured_at)
    raw_s = _raw(raw)
    if snapshot_label != "manual":
        existing = conn.execute(
            "SELECT id FROM post_metrics WHERE content_id = ? AND snapshot_label = ? "
            "ORDER BY id LIMIT 1",
            (cid, snapshot_label),
        ).fetchone()
        if existing is not None:
            conn.execute(
                "UPDATE post_metrics SET post_id = COALESCE(?, post_id), captured_at = ?, "
                "view_count = ?, like_count = ?, comment_num = ?, quote_num = ?, "
                "review_state = ?, topic_alive = ?, raw_json = ? WHERE id = ?",
                (
                    post_id, captured_s, view_count, like_count, comment_num, quote_num,
                    review_state, topic_alive, raw_s, existing["id"],
                ),
            )
            conn.commit()
            return int(existing["id"])
    cur = conn.execute(
        "INSERT INTO post_metrics(content_id, post_id, snapshot_label, captured_at, "
        "view_count, like_count, comment_num, quote_num, review_state, topic_alive, raw_json) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            cid, post_id, snapshot_label, captured_s, view_count, like_count,
            comment_num, quote_num, review_state, topic_alive, raw_s,
        ),
    )
    conn.commit()
    return int(cur.lastrowid)


def get_metric_labels(conn: sqlite3.Connection, content_id: Union[str, int]) -> List[str]:
    """返回某帖子已采集过的速照标签列表。"""
    rows = conn.execute(
        "SELECT DISTINCT snapshot_label FROM post_metrics WHERE content_id = ?",
        (str(content_id),),
    ).fetchall()
    return [r["snapshot_label"] for r in rows]


def get_comment_sync_labels(conn: sqlite3.Connection, content_id: Union[str, int]) -> List[str]:
    """返回某帖子已完成过的评论同步档位（10m/20m/1h/2h/5h/8h/24h）。"""
    rows = conn.execute(
        "SELECT age_label FROM comment_syncs WHERE content_id = ?",
        (str(content_id),),
    ).fetchall()
    return [r["age_label"] for r in rows]


def add_comment_sync(
    conn: sqlite3.Connection,
    content_id: Union[str, int],
    age_label: str,
    *,
    synced_at: Any = None,
    tz_name: Optional[str] = None,
) -> None:
    """记录某帖子已完成某个评论同步档位（幂等）。"""
    conn.execute(
        "INSERT OR IGNORE INTO comment_syncs(content_id, age_label, synced_at) VALUES (?, ?, ?)",
        (str(content_id), str(age_label), _ts(synced_at, tz_name)),
    )
    conn.commit()


# ---------------------------------------------------------------------------
# materials
# ---------------------------------------------------------------------------

def upsert_material(
    conn: sqlite3.Connection,
    source: str,
    external_id: Union[str, int],
    *,
    title: Optional[str] = None,
    url: Optional[str] = None,
    summary: Optional[str] = None,
    coin_tags: Optional[Iterable[str]] = None,
    published_at: Any = None,
    fetched_at: Any = None,
    raw: Any = None,
) -> int:
    """按 (source, external_id) 幂等写入素材；已存在时合并 coin_tags。"""
    ext = str(external_id)
    fetched_s = _ts(fetched_at)
    pub_s = _ts(published_at) if published_at is not None else None
    raw_s = _raw(raw)
    existing = conn.execute(
        "SELECT id, coin_tags_json FROM materials WHERE source = ? AND external_id = ?",
        (source, ext),
    ).fetchone()
    if existing is not None:
        tags: List[str] = []
        try:
            old_tags = json.loads(existing["coin_tags_json"]) if existing["coin_tags_json"] else []
            if isinstance(old_tags, list):
                tags.extend(str(x) for x in old_tags)
        except (ValueError, TypeError):
            pass
        for t in coin_tags or []:
            ts = str(t).upper()
            if ts not in tags:
                tags.append(ts)
        conn.execute(
            "UPDATE materials SET title = COALESCE(?, title), url = COALESCE(?, url), "
            "summary = COALESCE(?, summary), coin_tags_json = ?, "
            "published_at = COALESCE(?, published_at), fetched_at = ?, "
            "raw_json = COALESCE(?, raw_json) WHERE id = ?",
            (
                title, url, summary,
                json.dumps(tags, ensure_ascii=False),
                pub_s, fetched_s, raw_s, existing["id"],
            ),
        )
        conn.commit()
        return int(existing["id"])
    tags_new: List[str] = []
    for t in coin_tags or []:
        ts = str(t).upper()
        if ts not in tags_new:
            tags_new.append(ts)
    cur = conn.execute(
        "INSERT INTO materials(source, external_id, title, url, summary, coin_tags_json, "
        "published_at, fetched_at, raw_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            source, ext, title, url, summary,
            json.dumps(tags_new, ensure_ascii=False),
            pub_s, fetched_s, raw_s,
        ),
    )
    conn.commit()
    return int(cur.lastrowid)


# ---------------------------------------------------------------------------
# alerts
# ---------------------------------------------------------------------------

def enqueue_alert(
    conn: sqlite3.Connection,
    dedupe_key: str,
    level: str = "warn",
    title: str = "",
    body: str = "",
    channel: str = "",
    *,
    cooldown_sec: int = 3600,
    now: Any = None,
) -> Optional[int]:
    """写入一条待发送告警；相同 dedupe_key 在冷却期内返回 None（抑制刷屏）。"""
    now_s = _ts(now)
    now_dt = parse_datetime(now_s)
    if cooldown_sec and cooldown_sec > 0 and dedupe_key:
        row = conn.execute(
            "SELECT created_at FROM alerts WHERE dedupe_key = ? AND sent_status != 'suppressed' "
            "ORDER BY id DESC LIMIT 1",
            (dedupe_key,),
        ).fetchone()
        if row is not None and now_dt is not None:
            created_dt = parse_datetime(row["created_at"])
            if created_dt is not None:
                elapsed = (now_dt - created_dt).total_seconds()
                if 0 <= elapsed < float(cooldown_sec):
                    return None
    cur = conn.execute(
        "INSERT INTO alerts(dedupe_key, level, title, body, channel, sent_status, created_at) "
        "VALUES (?, ?, ?, ?, ?, 'pending', ?)",
        (dedupe_key, level, title, body, channel, now_s),
    )
    conn.commit()
    return int(cur.lastrowid)
