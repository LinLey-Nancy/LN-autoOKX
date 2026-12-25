# -*- coding: utf-8 -*-
"""只读回采：已发帖流量快照、评论同步、异常告警。

复用 orbit.api.content_detail / comments / user_timeline（只读 HTTP）。
快照节奏：15m / 1h / 6h / 24h / 72h；同一 content_id 同一标签只采一次。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from orbit import api

from . import db as dbmod
from .config import Config, get_tz, now_iso, parse_datetime, to_iso

SNAPSHOT_SCHEDULE: Tuple[Tuple[str, int], ...] = (
    ("15m", 15 * 60),
    ("1h", 60 * 60),
    ("6h", 6 * 60 * 60),
    ("24h", 24 * 60 * 60),
    ("72h", 72 * 60 * 60),
)
AUTO_SNAPSHOT_LABELS = tuple(label for label, _ in SNAPSHOT_SCHEDULE)

# 评论独立同步节奏：发帖后 10m / 20m / 1h / 2h / 5h / 8h / 24h 各扫一次（最多 24 小时）
STEP_COMMENTS_SYNC = "comments_sync"
COMMENT_SYNC_SCHEDULE: Tuple[Tuple[str, int], ...] = (
    ("10m", 10 * 60),
    ("20m", 20 * 60),
    ("1h", 60 * 60),
    ("2h", 2 * 60 * 60),
    ("5h", 5 * 60 * 60),
    ("8h", 8 * 60 * 60),
    ("24h", 24 * 60 * 60),
)
# 24h 档留 1 小时宽限，避免 2 分钟 tick 抖动错过最后一次扫描
COMMENT_SYNC_MAX_AGE_SEC = 24 * 60 * 60 + 3600

# 发布后首轮回读遇到「帖子发布中」会写进 posts.last_error；后续 metrics 成功回采即证明
# 帖子已可正常读取，这类临时提示应自动清掉，避免假报错长期残留。
_TRANSIENT_READBACK_MARKERS: Tuple[str, ...] = ("52001", "帖子发布中")


def _is_transient_readback_error(err: Any) -> bool:
    s = str(err or "").strip()
    if not s or "回读失败" not in s:
        return False
    return any(marker in s for marker in _TRANSIENT_READBACK_MARKERS)


# ---------------------------------------------------------------------------
# 快照到期判定
# ---------------------------------------------------------------------------

def _now_dt(now: Any, tz_name: str) -> datetime:
    if now is None:
        return datetime.now(get_tz(tz_name))
    dt = parse_datetime(now, tz_name)
    return dt if dt is not None else datetime.now(get_tz(tz_name))


def due_snapshot_labels(
    published_at: Any,
    now: Any = None,
    existing_labels: Iterable[str] = (),
    *,
    tz_name: str = "Asia/Shanghai",
) -> List[str]:
    """返回到期且尚未采集的自动快照标签列表（按时间顺序）。"""
    pub_dt = parse_datetime(published_at, tz_name)
    if pub_dt is None:
        return []
    now_dt = _now_dt(now, tz_name)
    elapsed = (now_dt - pub_dt).total_seconds()
    if elapsed < 0:
        return []
    existing = {str(x) for x in existing_labels}
    return [
        label for label, offset in SNAPSHOT_SCHEDULE
        if elapsed >= offset and label not in existing
    ]


def pick_due_snapshot_label(
    published_at: Any,
    now: Any = None,
    existing_labels: Iterable[str] = (),
    *,
    tz_name: str = "Asia/Shanghai",
) -> Optional[str]:
    """返回当前应采集的快照标签，无则返回 None。

    只取「当前已到达的最大档位」；该档位已采过则不再重复（更早漏采的档位不回补，
    避免把滞后数据错记成早期快照）。
    """
    pub_dt = parse_datetime(published_at, tz_name)
    if pub_dt is None:
        return None
    now_dt = _now_dt(now, tz_name)
    elapsed = (now_dt - pub_dt).total_seconds()
    if elapsed < 0:
        return None
    reached: List[str] = [label for label, offset in SNAPSHOT_SCHEDULE if elapsed >= offset]
    if not reached:
        return None
    latest = reached[-1]
    existing = {str(x) for x in existing_labels}
    if latest in existing:
        return None
    return latest


# ---------------------------------------------------------------------------
# detail / topics 解析
# ---------------------------------------------------------------------------

def _to_int(value: Any) -> Optional[int]:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return int(value)
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def extract_detail(detail: Any) -> Dict[str, Any]:
    """兼容 detail 接口顶层 / contentList[0] 两种字段位置，提取核心指标。"""
    if isinstance(detail, list):
        detail = detail[0] if detail and isinstance(detail[0], dict) else {}
    top = detail if isinstance(detail, dict) else {}
    content_list = top.get("contentList")
    first: Dict[str, Any] = {}
    if isinstance(content_list, list) and content_list and isinstance(content_list[0], dict):
        first = content_list[0]

    def pick(key: str) -> Any:
        if top.get(key) is not None:
            return top.get(key)
        if first.get(key) is not None:
            return first.get(key)
        return None

    topics = top.get("topics") if top.get("topics") is not None else first.get("topics")
    return {
        "content_id": first.get("contentId") or top.get("contentId"),
        "view_count": _to_int(pick("viewCount")),
        "like_count": _to_int(pick("likeCount")),
        "comment_num": _to_int(pick("commentNum")),
        "quote_num": _to_int(pick("quoteCount")),
        "review_state": _to_int(pick("reviewState")),
        "topics": topics,
        "publish_time": pick("publishTime"),
        "has_content": bool(first) or top.get("category") is not None,
    }


def _collect_topic_keys(topics: Any) -> Tuple[set, set]:
    ids: set = set()
    titles: set = set()
    if not isinstance(topics, list):
        if isinstance(topics, dict):
            topics = [topics]
        elif topics not in (None, ""):
            ids.add(str(topics))
            return ids, titles
        else:
            return ids, titles
    for t in topics:
        if isinstance(t, dict):
            for key in ("id", "topicId", "activityKey", "topic_id"):
                v = t.get(key)
                if v not in (None, ""):
                    ids.add(str(v))
            for key in ("title", "name"):
                v = t.get(key)
                if v:
                    titles.add(str(v).strip())
        elif t not in (None, ""):
            ids.add(str(t))
    return ids, titles


def topic_alive_from_detail(
    detail_topics: Any,
    post_topic_id: Any,
    post_topic_title: Optional[str] = None,
    conn: Optional[sqlite3.Connection] = None,
) -> Optional[int]:
    """根据 detail.topics 判断帖子话题是否仍存在（1/0；无法判断返回 None）。"""
    if post_topic_id in (None, ""):
        return None
    if detail_topics is None:
        if conn is not None:
            row = conn.execute(
                "SELECT is_alive FROM topics WHERE topic_id = ?", (str(post_topic_id),)
            ).fetchone()
            if row is not None:
                return int(row["is_alive"])
        return None
    ids, titles = _collect_topic_keys(detail_topics)
    if str(post_topic_id) in ids:
        return 1
    if post_topic_title and str(post_topic_title).strip() in titles:
        return 1
    return 0


# ---------------------------------------------------------------------------
# 评论同步
# ---------------------------------------------------------------------------

def _raw_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str, separators=(",", ":"))


def _fallback_comment_id(content_id: str, parent_id: Optional[str], raw: Dict[str, Any]) -> str:
    payload = _raw_json({"content_id": content_id, "parent_id": parent_id, "raw": raw})
    digest = hashlib.sha1(payload.encode("utf-8")).hexdigest()[:20]
    return "fb_" + digest


def _comment_time_iso(value: Any, tz_name: str) -> Optional[str]:
    if value in (None, ""):
        return None
    dt = parse_datetime(value, tz_name)
    if dt is not None and not isinstance(value, str):
        return to_iso(dt, tz_name)
    if isinstance(value, str) and value.strip().isdigit() and len(value.strip()) >= 10:
        if dt is not None:
            return to_iso(dt, tz_name)
    return str(value)


def _insert_comment(
    conn: sqlite3.Connection,
    content_id: str,
    c: Dict[str, Any],
    parent_id: Optional[str],
    now_s: str,
    tz_name: str,
) -> Tuple[str, bool]:
    """幂等插入单条评论，返回 (comment_id, 是否新增)。"""
    raw_cid = c.get("commentId")
    if raw_cid in (None, ""):
        raw_cid = c.get("id")
    if raw_cid in (None, ""):
        raw_cid = c.get("comment_id")
    cid = str(raw_cid) if raw_cid not in (None, "") else _fallback_comment_id(content_id, parent_id, c)

    existing = conn.execute(
        "SELECT id FROM comments WHERE comment_id = ?", (cid,)
    ).fetchone()
    if existing is not None:
        return cid, False

    user = c.get("user") if isinstance(c.get("user"), dict) else {}
    author_name = (
        c.get("userName") or c.get("nickName") or c.get("authorName")
        or user.get("nickName") or user.get("userName")
    )
    author_id = (
        c.get("authorId") or c.get("userId")
        or user.get("authorId") or user.get("userId")
    )
    text = c.get("comment")
    if text is None:
        text = c.get("content")
    if text is None:
        text = c.get("text")
    ctime = (
        c.get("commentTime") or c.get("publishTime")
        or c.get("createTime") or c.get("time")
    )
    conn.execute(
        "INSERT INTO comments(content_id, comment_id, parent_id, author_name, author_id, "
        "text, comment_time, classification, action, raw_json, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, 'unclassified', 'new', ?, ?, ?)",
        (
            content_id,
            cid,
            str(parent_id) if parent_id not in (None, "") else None,
            str(author_name) if author_name is not None else None,
            str(author_id) if author_id is not None else None,
            str(text) if text is not None else None,
            _comment_time_iso(ctime, tz_name),
            _raw_json(c),
            now_s,
            now_s,
        ),
    )
    conn.commit()
    return cid, True


def _walk_comment(
    conn: sqlite3.Connection,
    content_id: str,
    c: Dict[str, Any],
    parent_id: Optional[str],
    now_s: str,
    tz_name: str,
    depth: int = 0,
) -> Tuple[int, int]:
    """递归处理评论及其 replies，返回 (seen, added)。"""
    cid, added = _insert_comment(conn, content_id, c, parent_id, now_s, tz_name)
    seen = 1
    added_count = 1 if added else 0
    if depth < 3:
        for reply in c.get("replies") or []:
            if isinstance(reply, dict):
                r_parent = reply.get("parentId")
                r_parent_s = str(r_parent) if r_parent not in (None, "") else cid
                r_seen, r_added = _walk_comment(
                    conn, content_id, reply, r_parent_s, now_s, tz_name, depth + 1
                )
                seen += r_seen
                added_count += r_added
    return seen, added_count


def sync_comments(
    conn: sqlite3.Connection,
    content_id: Any,
    *,
    api_client: Any = None,
    now: Any = None,
    tz_name: str = "Asia/Shanghai",
    page_size: int = 50,
    max_pages: int = 5,
    post_id: Optional[int] = None,
) -> Dict[str, int]:
    """拉取某帖评论并幂等写入 comments 表。"""
    client = api_client or api
    now_s = to_iso(_now_dt(now, tz_name), tz_name) if now is not None else now_iso(tz_name)
    cid_s = str(content_id)
    cursor = None
    seen = 0
    added = 0
    pages = 0
    while pages < max_pages:
        kwargs: Dict[str, Any] = {"size": page_size}
        if cursor is not None:
            kwargs["cursor"] = cursor
        data = client.comments(cid_s, **kwargs) or {}
        rows = data.get("commentList") or []
        for c in rows:
            if isinstance(c, dict):
                s, a = _walk_comment(conn, cid_s, c, None, now_s, tz_name)
                seen += s
                added += a
        pages += 1
        next_cursor = data.get("nextCursor")
        if next_cursor in (None, "", "0", "-1", "null", "None"):
            break
        if cursor is not None and str(next_cursor) == str(cursor):
            break
        cursor = next_cursor
    return {"seen": seen, "added": added, "pages": pages}


# ---------------------------------------------------------------------------
# 回采主流程
# ---------------------------------------------------------------------------

def _post_time(row: sqlite3.Row) -> Any:
    for key in ("actual_at", "post_date", "created_at"):
        try:
            v = row[key]
        except (IndexError, KeyError):
            v = None
        if v not in (None, ""):
            return v
    return None


def pick_due_comment_sync_label(
    published_at: Any,
    now: Any = None,
    existing_labels: Iterable[str] = (),
    *,
    tz_name: str = "Asia/Shanghai",
) -> Optional[str]:
    """返回到期且尚未同步过的评论扫描档位（10m/20m/1h/2h/5h/8h/24h），无则 None。

    只取当前已到达的最大档位；超过 24h 档（+1h 宽限）后不再抓评论。
    """
    pub_dt = parse_datetime(published_at, tz_name)
    if pub_dt is None:
        return None
    now_dt = _now_dt(now, tz_name)
    elapsed = (now_dt - pub_dt).total_seconds()
    if elapsed < 0 or elapsed > COMMENT_SYNC_MAX_AGE_SEC:
        return None
    reached = [label for label, offset in COMMENT_SYNC_SCHEDULE if elapsed >= offset]
    if not reached:
        return None
    latest = reached[-1]
    if latest in {str(x) for x in existing_labels}:
        return None
    return latest


def run_comment_sync(
    conn: sqlite3.Connection,
    config: Optional[Config] = None,
    *,
    api_client: Any = None,
    now: Any = None,
    limit: Optional[int] = None,
) -> Dict[str, Any]:
    """按 10m/20m/1h/2h/5h/8h/24h 档位独立同步已发帖评论（只读；最多 24 小时）。"""
    client = api_client or api
    tz_name = config.tz if config is not None else "Asia/Shanghai"
    now_dt = _now_dt(now, tz_name)
    now_s = to_iso(now_dt, tz_name)
    started_iso = now_iso(tz_name)
    stats: Dict[str, Any] = {
        "status": "ok",
        "posts_checked": 0,
        "synced": 0,
        "comments_seen": 0,
        "comments_added": 0,
        "labels": {},
        "errors": [],
    }
    rows = conn.execute(
        "SELECT * FROM posts WHERE status = 'published' AND content_id IS NOT NULL "
        "AND TRIM(content_id) != '' "
        "ORDER BY COALESCE(actual_at, post_date, created_at) DESC, id DESC"
    ).fetchall()
    for row in rows:
        content_id = str(row["content_id"])
        existing = dbmod.get_comment_sync_labels(conn, content_id)
        label = pick_due_comment_sync_label(
            _post_time(row), now_dt, existing, tz_name=tz_name
        )
        if label is None:
            continue
        stats["posts_checked"] += 1
        try:
            cstats = sync_comments(
                conn,
                content_id,
                api_client=client,
                now=now_s,
                tz_name=tz_name,
                post_id=int(row["id"]),
            )
        except Exception as e:  # noqa: BLE001
            stats["errors"].append(f"{content_id} comments: {e}")
            continue
        dbmod.add_comment_sync(conn, content_id, label, synced_at=now_s, tz_name=tz_name)
        stats["synced"] += 1
        stats["comments_seen"] += int(cstats.get("seen") or 0)
        stats["comments_added"] += int(cstats.get("added") or 0)
        stats["labels"][label] = stats["labels"].get(label, 0) + 1
        if limit is not None and limit > 0 and stats["synced"] >= int(limit):
            break
    if stats["errors"]:
        stats["status"] = "warn" if stats["synced"] > 0 else "error"
    try:
        dbmod.record_step_run(
            conn,
            STEP_COMMENTS_SYNC,
            started_at=started_iso,
            finished_at=now_iso(tz_name),
            status=stats["status"],
            summary=(
                f"评论同步 {stats['synced']} 帖（档位 {stats['labels']}），"
                f"见 {stats['comments_seen']} 新增 {stats['comments_added']}"
            ),
            error_text="; ".join(stats["errors"]) if stats["errors"] else None,
        )
    except Exception:  # noqa: BLE001
        pass
    return stats


def _update_post_metrics_state(
    conn: sqlite3.Connection,
    post_id: int,
    review_state: Optional[int],
    topic_alive: Optional[int],
    now_s: str,
) -> None:
    conn.execute(
        "UPDATE posts SET review_state = COALESCE(?, review_state), "
        "topic_alive = COALESCE(?, topic_alive), updated_at = ? WHERE id = ?",
        (review_state, topic_alive, now_s, post_id),
    )
    conn.commit()


def run_metrics(
    conn: sqlite3.Connection,
    config: Optional[Config] = None,
    *,
    all_posts: bool = False,
    limit: Optional[int] = None,
    now: Any = None,
    api_client: Any = None,
    include_comments: bool = True,
) -> Dict[str, Any]:
    """回采到期快照与评论；all_posts=True 时强制全部拉一次 manual 快照。"""
    client = api_client or api
    tz_name = config.tz if config is not None else "Asia/Shanghai"
    now_dt = _now_dt(now, tz_name)
    now_s = to_iso(now_dt, tz_name)
    started_at = now_s

    stats: Dict[str, Any] = {
        "posts_processed": 0,
        "snapshots_written": 0,
        "comments_seen": 0,
        "comments_added": 0,
        "alerts_created": 0,
        "labels": {},
        "skipped_not_due": 0,
        "errors": [],
        "status": "ok",
    }

    rows = conn.execute(
        "SELECT * FROM posts WHERE status = 'published' AND content_id IS NOT NULL "
        "AND TRIM(content_id) != '' "
        "ORDER BY COALESCE(actual_at, post_date, created_at) DESC, id DESC"
    ).fetchall()

    candidates: List[Tuple[sqlite3.Row, str]] = []
    for row in rows:
        content_id = str(row["content_id"])
        if all_posts:
            label = "manual"
        else:
            existing_labels = dbmod.get_metric_labels(conn, content_id)
            label = pick_due_snapshot_label(
                _post_time(row), now_dt, existing_labels, tz_name=tz_name
            )
        if label is None:
            stats["skipped_not_due"] += 1
            continue
        candidates.append((row, label))
        if limit is not None and limit > 0 and len(candidates) >= int(limit):
            break

    for row, label in candidates:
        post_id = int(row["id"])
        content_id = str(row["content_id"])
        stats["posts_processed"] += 1

        try:
            raw_detail = client.content_detail(content_id)
        except Exception as e:  # noqa: BLE001
            stats["errors"].append(f"{content_id} detail: {e}")
            continue

        info = extract_detail(raw_detail)
        prev_review = row["review_state"] if "review_state" in row.keys() else None
        prev_topic_alive = row["topic_alive"] if "topic_alive" in row.keys() else None
        new_topic_alive = topic_alive_from_detail(
            info.get("topics"), row["topic_id"], row["topic_title"], conn
        )

        try:
            dbmod.add_metric(
                conn,
                content_id,
                label,
                post_id=post_id,
                captured_at=now_s,
                view_count=info["view_count"],
                like_count=info["like_count"],
                comment_num=info["comment_num"],
                quote_num=info["quote_num"],
                review_state=info["review_state"],
                topic_alive=new_topic_alive,
                raw=raw_detail,
            )
            _update_post_metrics_state(
                conn, post_id, info["review_state"], new_topic_alive, now_s
            )
            # 本次 content_detail 回采成功：清理发布当日「回读失败：52001 帖子发布中」假报错
            last_err = row["last_error"] if "last_error" in row.keys() else None
            if _is_transient_readback_error(last_err):
                conn.execute(
                    "UPDATE posts SET last_error = NULL, updated_at = ? WHERE id = ?",
                    (now_s, post_id),
                )
                conn.commit()
        except Exception as e:  # noqa: BLE001
            stats["errors"].append(f"{content_id} metric: {e}")
            continue

        stats["snapshots_written"] += 1
        stats["labels"][label] = stats["labels"].get(label, 0) + 1

        # 告警：拒审 / 话题从有到无
        if info["review_state"] == 3:
            alert_id = dbmod.enqueue_alert(
                conn,
                f"review_state_3:{content_id}",
                level="error",
                title=f"帖子审核被拒：{content_id}",
                body=f"reviewState=3（post_id={post_id}）",
                channel="telegram",
                now=now_s,
            )
            if alert_id is not None:
                stats["alerts_created"] += 1
        if prev_topic_alive == 1 and new_topic_alive == 0:
            alert_id = dbmod.enqueue_alert(
                conn,
                f"topic_removed:{content_id}",
                level="warn",
                title=f"帖子话题已下架：{content_id}",
                body=(
                    f"topic_alive 1→0（topic_id={row['topic_id']}，"
                    f"topic_title={row['topic_title'] or ''}）"
                ),
                channel="telegram",
                now=now_s,
            )
            if alert_id is not None:
                stats["alerts_created"] += 1

        # 评论同步
        if include_comments:
            try:
                cstats = sync_comments(
                    conn,
                    content_id,
                    api_client=client,
                    now=now_s,
                    tz_name=tz_name,
                    post_id=post_id,
                )
                stats["comments_seen"] += cstats["seen"]
                stats["comments_added"] += cstats["added"]
            except Exception as e:  # noqa: BLE001
                stats["errors"].append(f"{content_id} comments: {e}")

    if stats["errors"]:
        stats["status"] = "warn" if stats["snapshots_written"] > 0 else "error"
    else:
        stats["status"] = "ok"

    summary = (
        f"处理 {stats['posts_processed']} 篇（跳过未到期 {stats['skipped_not_due']}），"
        f"写入快照 {stats['snapshots_written']} 条，"
        f"评论见 {stats['comments_seen']} 新增 {stats['comments_added']}，"
        f"告警 {stats['alerts_created']} 条"
    )
    dbmod.record_step_run(
        conn,
        "metrics",
        started_at=started_at,
        finished_at=now_s,
        status=stats["status"],
        summary=summary,
        error_text="; ".join(stats["errors"]) if stats["errors"] else None,
    )
    return stats
