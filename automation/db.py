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

# 阶段 7 增量扩展：幂等建表 + PRAGMA table_info 检查后安全 ALTER TABLE。
# 不改变既有 schema_version 编号（旧库/旧测试保持兼容），每次 migrate() 都会补齐缺失对象。
_SCHEMA_V3_EXTRA = """
CREATE TABLE IF NOT EXISTS user_notes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    text TEXT NOT NULL,
    scope TEXT NOT NULL DEFAULT 'general'
        CHECK (scope IN ('price','event','evergreen','general')),
    symbols_json TEXT,
    price_anchors_json TEXT,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active'
        CHECK (status IN ('active','used','expired','deleted')),
    used_post_id INTEGER REFERENCES posts(id) ON DELETE SET NULL,
    used_at TEXT,
    last_check_at TEXT,
    last_check_note TEXT,
    source TEXT NOT NULL DEFAULT 'cli',
    meta_json TEXT
);

CREATE INDEX IF NOT EXISTS idx_user_notes_status ON user_notes(status);
CREATE INDEX IF NOT EXISTS idx_user_notes_expires_at ON user_notes(expires_at);
CREATE INDEX IF NOT EXISTS idx_user_notes_created_at ON user_notes(created_at);
"""

# 安全增量列：(表, 列名, 列定义)
_EXTRA_COLUMNS = [
    ("posts", "post_kind", "TEXT NOT NULL DEFAULT 'short'"),
    ("posts", "user_note_ids_json", "TEXT"),
    # 长文 TG 审核：article_title 为长文标题；approval_status 为空=无需审核 /
    # 'pending'=待人工审核（prepare 完停在 ready 但不自动发布）/
    # 'approved'=已通过 / 'rejected'=已拒绝
    ("posts", "article_title", "TEXT"),
    ("posts", "approval_status", "TEXT NOT NULL DEFAULT ''"),
    ("materials", "topic_tags_json", "TEXT"),
    ("materials", "meta_json", "TEXT"),
]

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


def _table_columns(conn: sqlite3.Connection, table: str) -> set:
    """读取表的现有列名集合（用于安全增量 ALTER TABLE）。"""
    try:
        rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    except sqlite3.Error:
        return set()
    return {str(r[1]) for r in rows}


def _add_column_if_missing(conn: sqlite3.Connection, table: str, column: str, ddl: str) -> bool:
    """幂等补列：列已存在则跳过。返回是否实际执行了 ALTER TABLE。"""
    if column in _table_columns(conn, table):
        return False
    conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")
    return True


def ensure_schema_extensions(conn: sqlite3.Connection) -> None:
    """幂等应用阶段 7 扩展（user_notes 表 / posts.post_kind / materials 标签列等）。

    不写 schema_version，兼容旧库与既有 schema_version 断言；重复调用安全。
    """
    conn.executescript(_SCHEMA_V3_EXTRA)
    for table, column, ddl in _EXTRA_COLUMNS:
        try:
            _add_column_if_missing(conn, table, column, ddl)
        except sqlite3.Error:
            # 表不存在等极端情况不阻塞主迁移
            continue
    conn.commit()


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
    # 阶段 7 增量扩展（建 user_notes、补 posts.post_kind 等），幂等且不改版本号
    ensure_schema_extensions(conn)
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

def _merge_json_list(raw: Any, extra: Optional[Iterable[str]] = None, *, upper: bool = False) -> str:
    out: List[str] = []
    try:
        if isinstance(raw, str) and raw.strip():
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                out.extend(str(x) for x in parsed)
        elif isinstance(raw, (list, tuple)):
            out.extend(str(x) for x in raw)
    except (ValueError, TypeError):
        out = []
    for t in extra or []:
        ts = str(t).strip()
        if upper:
            ts = ts.upper()
        if ts and ts not in out:
            out.append(ts)
    return json.dumps(out, ensure_ascii=False)


def _merge_json_obj(raw: Any, extra: Any) -> Optional[str]:
    if extra is None:
        return raw if isinstance(raw, str) else _raw(raw)
    base: Dict[str, Any] = {}
    try:
        if isinstance(raw, str) and raw.strip():
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                base = dict(parsed)
        elif isinstance(raw, dict):
            base = dict(raw)
    except (ValueError, TypeError):
        base = {}
    if isinstance(extra, Mapping):
        base.update(extra)
    else:
        base["value"] = extra
    return json.dumps(base, ensure_ascii=False, separators=(",", ":"))


def upsert_material(
    conn: sqlite3.Connection,
    source: str,
    external_id: Union[str, int],
    *,
    title: Optional[str] = None,
    url: Optional[str] = None,
    summary: Optional[str] = None,
    coin_tags: Optional[Iterable[str]] = None,
    topic_tags: Optional[Iterable[str]] = None,
    published_at: Any = None,
    fetched_at: Any = None,
    raw: Any = None,
    meta: Any = None,
) -> int:
    """按 (source, external_id) 幂等写入素材；已存在时合并 coin/topic 标签与 meta。"""
    ext = str(external_id)
    fetched_s = _ts(fetched_at)
    pub_s = _ts(published_at) if published_at is not None else None
    raw_s = _raw(raw)
    existing = conn.execute(
        "SELECT id, coin_tags_json, topic_tags_json, meta_json FROM materials "
        "WHERE source = ? AND external_id = ?",
        (source, ext),
    ).fetchone()
    if existing is not None:
        merged_coins = _merge_json_list(existing["coin_tags_json"], coin_tags, upper=True)
        merged_topics = _merge_json_list(existing["topic_tags_json"], topic_tags, upper=False)
        merged_meta = _merge_json_obj(existing["meta_json"], meta)
        conn.execute(
            "UPDATE materials SET title = COALESCE(?, title), url = COALESCE(?, url), "
            "summary = COALESCE(?, summary), coin_tags_json = ?, topic_tags_json = ?, "
            "published_at = COALESCE(?, published_at), fetched_at = ?, "
            "raw_json = COALESCE(?, raw_json), meta_json = COALESCE(?, meta_json) WHERE id = ?",
            (
                title, url, summary, merged_coins, merged_topics,
                pub_s, fetched_s, raw_s, merged_meta, existing["id"],
            ),
        )
        conn.commit()
        return int(existing["id"])
    coins_s = _merge_json_list("[]", coin_tags, upper=True)
    topics_s = _merge_json_list("[]", topic_tags, upper=False)
    meta_s = _merge_json_obj(None, meta) if meta is not None else None
    cur = conn.execute(
        "INSERT INTO materials(source, external_id, title, url, summary, coin_tags_json, "
        "topic_tags_json, published_at, fetched_at, raw_json, meta_json) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            source, ext, title, url, summary, coins_s, topics_s,
            pub_s, fetched_s, raw_s, meta_s,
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


# ---------------------------------------------------------------------------
# user_notes（个人观点投喂）安全 CRUD / 状态更新 / 过期清理
# ---------------------------------------------------------------------------

USER_NOTE_SCOPES = ("price", "event", "evergreen", "general")
USER_NOTE_STATUSES = ("active", "used", "expired", "deleted")

_USER_NOTE_WRITABLE = {
    "text", "scope", "symbols_json", "price_anchors_json", "created_at", "expires_at",
    "status", "used_post_id", "used_at", "last_check_at", "last_check_note",
    "source", "meta_json",
}


def create_user_note(
    conn: sqlite3.Connection,
    text: str,
    *,
    scope: str = "general",
    symbols: Optional[Iterable[str]] = None,
    price_anchors: Optional[Iterable[Mapping[str, Any]]] = None,
    created_at: Any = None,
    expires_at: Any = None,
    status: str = "active",
    source: str = "cli",
    meta: Any = None,
    tz_name: Optional[str] = None,
) -> int:
    """写入一条个人观点，返回 user_notes.id。scope/status 做白名单校验。"""
    body = str(text or "").strip()
    if not body:
        raise ValueError("观点内容不能为空")
    scope_s = str(scope or "general").strip().lower()
    if scope_s not in USER_NOTE_SCOPES:
        scope_s = "general"
    status_s = str(status or "active").strip().lower()
    if status_s not in USER_NOTE_STATUSES:
        status_s = "active"
    created_s = _ts(created_at, tz_name)
    expires_s = _ts(expires_at, tz_name) if expires_at is not None else created_s
    cur = conn.execute(
        "INSERT INTO user_notes(text, scope, symbols_json, price_anchors_json, created_at, "
        "expires_at, status, source, meta_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            body,
            scope_s,
            _merge_json_list("[]", symbols, upper=True),
            json.dumps(list(price_anchors or []), ensure_ascii=False, separators=(",", ":")),
            created_s,
            expires_s,
            status_s,
            str(source or "cli").strip() or "cli",
            _raw(meta),
        ),
    )
    conn.commit()
    return int(cur.lastrowid)


def get_user_note(conn: sqlite3.Connection, note_id: Any) -> Optional[sqlite3.Row]:
    """按 id 读取个人观点；ID 非法/不存在返回 None（不抛异常）。"""
    try:
        nid = int(note_id)
    except (TypeError, ValueError):
        return None
    try:
        return conn.execute("SELECT * FROM user_notes WHERE id = ?", (nid,)).fetchone()
    except sqlite3.Error:
        return None


def list_user_notes(
    conn: sqlite3.Connection,
    *,
    status: Optional[str] = None,
    statuses: Optional[Iterable[str]] = None,
    limit: int = 50,
    newest_first: bool = True,
) -> List[sqlite3.Row]:
    """列出个人观点（可按状态过滤，默认按 id 倒序）。"""
    where = ""
    params: List[Any] = []
    if statuses is not None:
        vals = [str(s) for s in statuses if str(s).strip()]
        if vals:
            where = "WHERE status IN (" + ",".join("?" for _ in vals) + ")"
            params.extend(vals)
    elif status is not None:
        where = "WHERE status = ?"
        params.append(str(status))
    order = "DESC" if newest_first else "ASC"
    try:
        lim = max(1, int(limit))
    except (TypeError, ValueError):
        lim = 50
    rows = conn.execute(
        f"SELECT * FROM user_notes {where} ORDER BY id {order} LIMIT ?",
        params + [lim],
    ).fetchall()
    return list(rows)


def update_user_note(conn: sqlite3.Connection, note_id: Any, **fields: Any) -> bool:
    """受控更新 user_notes 字段（白名单过滤），返回是否有行被更新。"""
    try:
        nid = int(note_id)
    except (TypeError, ValueError):
        return False
    updates: Dict[str, Any] = {}
    for key, value in fields.items():
        if key not in _USER_NOTE_WRITABLE:
            continue
        if key == "symbols_json" and isinstance(value, (list, tuple)):
            updates[key] = _merge_json_list("[]", value, upper=True)
        elif key == "price_anchors_json" and isinstance(value, (list, tuple)):
            updates[key] = json.dumps(list(value), ensure_ascii=False, separators=(",", ":"))
        elif key == "meta_json" and isinstance(value, Mapping):
            row = get_user_note(conn, nid)
            updates[key] = _merge_json_obj(row["meta_json"] if row is not None else None, value)
        elif key == "meta_json" and isinstance(value, (list, tuple)):
            updates[key] = _raw(value)
        else:
            updates[key] = value
    if not updates:
        return False
    cols = ", ".join(f"{k} = ?" for k in updates)
    cur = conn.execute(
        f"UPDATE user_notes SET {cols} WHERE id = ?",
        list(updates.values()) + [nid],
    )
    conn.commit()
    return int(cur.rowcount or 0) > 0


def set_user_note_status(
    conn: sqlite3.Connection,
    note_id: Any,
    status: str,
    *,
    check_note: Optional[str] = None,
    checked_at: Any = None,
    used_post_id: Optional[int] = None,
    used_at: Any = None,
    meta: Any = None,
    clear_used: bool = False,
    tz_name: Optional[str] = None,
) -> bool:
    """安全更新个人观点状态（active/used/expired/deleted）并记录校验/使用信息。"""
    status_s = str(status or "").strip().lower()
    if status_s not in USER_NOTE_STATUSES:
        raise ValueError(f"非法 user_notes 状态：{status!r}")
    try:
        nid = int(note_id)
    except (TypeError, ValueError):
        return False
    row = get_user_note(conn, nid)
    if row is None:
        return False
    now_s = _ts(checked_at if checked_at is not None else None, tz_name)
    sets = ["status = ?"]
    params: List[Any] = [status_s]
    if check_note is not None:
        sets.append("last_check_note = ?")
        params.append(str(check_note))
    if checked_at is not None or status_s in ("expired", "used") or check_note is not None:
        sets.append("last_check_at = ?")
        params.append(now_s)
    if used_post_id is not None:
        sets.append("used_post_id = ?")
        params.append(int(used_post_id))
    if used_at is not None:
        sets.append("used_at = ?")
        params.append(_ts(used_at, tz_name))
    elif status_s == "used":
        sets.append("used_at = COALESCE(used_at, ?)")
        params.append(now_s)
    if clear_used:
        sets.append("used_post_id = NULL")
        sets.append("used_at = NULL")
    if meta is not None:
        sets.append("meta_json = ?")
        params.append(_merge_json_obj(row["meta_json"], meta))
    params.append(nid)
    conn.execute(f"UPDATE user_notes SET {', '.join(sets)} WHERE id = ?", params)
    conn.commit()
    return True


def delete_user_note(
    conn: sqlite3.Connection,
    note_id: Any,
    *,
    when: Any = None,
    reason: Optional[str] = None,
    tz_name: Optional[str] = None,
) -> bool:
    """软删除个人观点（status='deleted'）；已删除时返回 False。"""
    row = get_user_note(conn, note_id)
    if row is None or str(row["status"] or "") == "deleted":
        return False
    return set_user_note_status(
        conn, note_id, "deleted",
        check_note=reason or "用户删除",
        checked_at=when or now_iso(tz_name),
        tz_name=tz_name,
    )


def mark_user_note_used(
    conn: sqlite3.Connection,
    note_id: Any,
    post_id: Any,
    *,
    now: Any = None,
    tz_name: Optional[str] = None,
) -> bool:
    """把个人观点标记为已使用（进入 ready / published 后调用，幂等）。"""
    row = get_user_note(conn, note_id)
    if row is None:
        return False
    if str(row["status"] or "") in ("deleted", "expired"):
        return False
    try:
        pid = int(post_id)
    except (TypeError, ValueError):
        return False
    if str(row["status"] or "") == "used" and row["used_post_id"] not in (None, pid):
        return False
    return set_user_note_status(
        conn, note_id, "used",
        used_post_id=pid,
        used_at=now if now is not None else now_iso(tz_name),
        checked_at=now if now is not None else now_iso(tz_name),
        tz_name=tz_name,
    )


def expire_user_notes_due(
    conn: sqlite3.Connection,
    now: Any = None,
    *,
    tz_name: Optional[str] = None,
) -> int:
    """把已超过 expires_at 的 active 观点标记为 expired，返回更新条数。"""
    now_s = _ts(now, tz_name)
    now_dt = parse_datetime(now_s, tz_name)
    rows = conn.execute("SELECT id, expires_at FROM user_notes WHERE status = 'active'").fetchall()
    expired_ids: List[int] = []
    for row in rows:
        exp = parse_datetime(row["expires_at"], tz_name)
        if exp is None:
            continue
        if now_dt is not None and now_dt >= exp:
            expired_ids.append(int(row["id"]))
    for nid in expired_ids:
        conn.execute(
            "UPDATE user_notes SET status = 'expired', last_check_at = ?, "
            "last_check_note = COALESCE(last_check_note, '已超过预计有效期') WHERE id = ?",
            (now_s, nid),
        )
    if expired_ids:
        conn.commit()
    return len(expired_ids)
