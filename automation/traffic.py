# -*- coding: utf-8 -*-
"""每日流量晚报：汇总当天已发布帖子的流量（阅读 / 点赞 / 评论 / 转发），推送到 TG。

- 调度：`scheduler` 每天 22:30 后跑一次 `default_traffic_step`（`notify=True` 写入 alerts 的
  telegram 通道，由 tg 步骤 flush 到 TG）；
- 版式：`text`/alerts.body 是 TG HTML 排版（标题 + 截至时间 + 合计 + 按阅读排序的单篇明细），
  `notify_tg.flush_alerts` 识别 `traffic_daily:*` 告警后按 parse_mode=HTML 直接发送；
- 数据：优先实时回采 `orbit.api.content_detail`（只读）；失败时回退到最近一条
  `post_metrics` 快照（并标注「最近快照」）；都没有则显示 —；
- 只统计 `actual_at` 落在当天（配置时区）的已发布帖子（无 actual_at 时退回 created_at）。
"""

from __future__ import annotations

import html
import sqlite3
import time
from datetime import datetime
from typing import Any, Dict, List, Optional

from orbit import api as orbit_api

from . import db as dbmod
from . import metrics as metrics_mod
from .config import Config, get_tz, now_iso, parse_datetime, to_iso

TRAFFIC_DEDUPE_PREFIX = "traffic_daily"
TRAFFIC_STEP = "traffic_daily"


def _clip_text(value: Any, limit: int) -> str:
    s = " ".join(str(value or "").split())
    if len(s) <= limit:
        return s
    return s[: max(0, limit - 1)] + "…"


def _to_int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _fmt_num(value: Any) -> str:
    """数字加千分位（如 36,050），None/非法值显示 —。"""
    if value is None:
        return "—"
    try:
        return f"{int(value):,}"
    except (TypeError, ValueError):
        return str(value)


def _render_report_html(
    today: str,
    run_hhmm: str,
    items: List[Dict[str, Any]],
    totals: Dict[str, Any],
) -> str:
    """生成 TG HTML 版流量日报（Telegram parse_mode=HTML）。

    版式：标题行 → 截至时间 + 篇数 → 合计（加粗）→ 分隔线 → 单篇明细（按阅读降序，
    每篇之间空一行）。所有动态文本（摘要等）都经 html.escape，避免标题里的 & < > 破坏解析。
    """
    esc = html.escape
    lines: List[str] = [f"📊 <b>每日流量 · {esc(today)}</b>"]
    if not items:
        lines.append("今天还没有已发布帖子。")
        return "\n".join(lines)
    lines.append(f"截至 {esc(run_hhmm)} ｜ 今日已发 <b>{len(items)}</b> 篇")
    lines.append(
        f"<b>合计</b>：阅读 <b>{_fmt_num(totals['view_count'])}</b>"
        f" ｜ 赞 {_fmt_num(totals['like_count'])}"
        f" ｜ 评论 {_fmt_num(totals['comment_num'])}"
        f" ｜ 转发 {_fmt_num(totals['quote_num'])}"
    )
    lines.append("────────────")
    lines.append("<b>单篇明细（按阅读排序）</b>")
    # 按阅读量降序；无数据的排最后；阅读相同保持发布先后顺序（sorted 稳定 + 原下标兜底）
    ranked = sorted(
        enumerate(items),
        key=lambda pair: (
            pair[1]["view_count"] is None,
            -(pair[1]["view_count"] or 0),
            pair[0],
        ),
    )
    for rank, (_idx, it) in enumerate(ranked, start=1):
        head = f"<b>{rank}.</b> #{it['post_id']} · {esc(it['time'])}"
        if it["summary"]:
            head += f" · {esc(it['summary'])}"
        lines.append(head)
        if it["source"] == "none":
            lines.append("  阅读 — · 赞 — · 评论 — · 转发 —（暂无数据）")
        else:
            suffix = "（最近快照）" if it["source"] == "snapshot" else ""
            lines.append(
                f"  阅读 <b>{_fmt_num(it['view_count'])}</b> · 赞 {_fmt_num(it['like_count'])} · "
                f"评论 {_fmt_num(it['comment_num'])} · 转发 {_fmt_num(it['quote_num'])}{suffix}"
            )
        if rank < len(ranked):
            lines.append("")  # 每篇之间空一行，避免多篇挤在一起
    return "\n".join(lines)


def _post_local_date(row: Any, tz_name: Optional[str]) -> str:
    """帖子实际发布日（本地日期字符串）；无时间返回空串。"""
    raw = row["actual_at"] if "actual_at" in row.keys() else None
    if not raw:
        raw = row["created_at"] if "created_at" in row.keys() else None
    dt = parse_datetime(raw, tz_name)
    if dt is None:
        return str(row["post_date"] or "") if "post_date" in row.keys() else ""
    try:
        return dt.astimezone(get_tz(tz_name)).strftime("%Y-%m-%d")
    except Exception:  # noqa: BLE001
        return dt.strftime("%Y-%m-%d")


def _post_hhmm(row: Any, tz_name: Optional[str]) -> str:
    raw = row["actual_at"] if "actual_at" in row.keys() else None
    dt = parse_datetime(raw, tz_name)
    if dt is None:
        return "-"
    try:
        return dt.astimezone(get_tz(tz_name)).strftime("%H:%M")
    except Exception:  # noqa: BLE001
        return dt.strftime("%H:%M")


def _latest_snapshot(conn: sqlite3.Connection, content_id: str) -> Optional[Dict[str, Any]]:
    try:
        r = conn.execute(
            "SELECT * FROM post_metrics WHERE content_id = ? "
            "ORDER BY captured_at DESC, id DESC LIMIT 1",
            (str(content_id),),
        ).fetchone()
    except Exception:  # noqa: BLE001
        return None
    if r is None:
        return None
    return {k: r[k] for k in r.keys()}


def build_daily_traffic(
    conn: sqlite3.Connection,
    config: Config,
    *,
    now: Any = None,
    api_client: Any = None,
    notify: bool = False,
) -> Dict[str, Any]:
    """汇总当天已发布帖子的流量并生成晚报文本；notify=True 时写入 TG 告警队列。"""
    started_iso = now_iso(getattr(config, "tz", None))
    started_mono = time.monotonic()
    tz_name = getattr(config, "tz", None)
    now_dt = parse_datetime(now, tz_name) if now is not None else None
    if now_dt is None:
        now_dt = datetime.now(get_tz(tz_name))
    try:
        now_local = now_dt.astimezone(get_tz(tz_name))
    except Exception:  # noqa: BLE001
        now_local = now_dt
    now_s = to_iso(now_local, tz_name) or now_iso(tz_name)
    today = now_local.strftime("%Y-%m-%d")

    rows = conn.execute(
        "SELECT * FROM posts WHERE status = 'published' AND content_id IS NOT NULL "
        "AND TRIM(content_id) != '' ORDER BY COALESCE(actual_at, created_at) ASC, id ASC"
    ).fetchall()
    today_rows: List[Any] = [
        r for r in rows if _post_local_date(r, tz_name) == today
    ]

    client = api_client or orbit_api
    items: List[Dict[str, Any]] = []
    errors: List[str] = []
    for r in today_rows:
        cid = str(r["content_id"]).strip()
        views = likes = comments = quotes = 0
        source = "none"
        captured_at: Optional[str] = None
        try:
            raw_detail = client.content_detail(cid)
            info = metrics_mod.extract_detail(raw_detail)
            if info and info.get("has_content"):
                views = _to_int(info.get("view_count"))
                likes = _to_int(info.get("like_count"))
                comments = _to_int(info.get("comment_num"))
                quotes = _to_int(info.get("quote_num"))
                source = "live"
            else:
                raise ValueError("detail 无内容")
        except Exception as e:  # noqa: BLE001
            errors.append(f"{cid}: {type(e).__name__}: {e}")
            snap = _latest_snapshot(conn, cid)
            if snap is not None:
                views = _to_int(snap.get("view_count"))
                likes = _to_int(snap.get("like_count"))
                comments = _to_int(snap.get("comment_num"))
                quotes = _to_int(snap.get("quote_num"))
                captured_at = str(snap.get("captured_at") or "") or None
                source = "snapshot"
        items.append({
            "post_id": int(r["id"]),
            "time": _post_hhmm(r, tz_name),
            "summary": _clip_text(r["summary"] or "", 26),
            "content_id": cid,
            "view_count": views if source != "none" else None,
            "like_count": likes if source != "none" else None,
            "comment_num": comments if source != "none" else None,
            "quote_num": quotes if source != "none" else None,
            "source": source,
            "captured_at": captured_at,
        })

    totals = {
        "posts": len(items),
        "view_count": sum(_to_int(it["view_count"]) for it in items),
        "like_count": sum(_to_int(it["like_count"]) for it in items),
        "comment_num": sum(_to_int(it["comment_num"]) for it in items),
        "quote_num": sum(_to_int(it["quote_num"]) for it in items),
    }

    body = _render_report_html(today, now_local.strftime("%H:%M"), items, totals)

    alert_id = None
    if notify:
        try:
            alert_id = dbmod.enqueue_alert(
                conn,
                f"{TRAFFIC_DEDUPE_PREFIX}:{today}",
                level="info",
                title=f"每日流量 {today}",
                body=body,
                channel="telegram",
                now=now_s,
            )
        except Exception as e:  # noqa: BLE001
            errors.append(f"写入告警失败：{type(e).__name__}: {e}")

    step_status = "warn" if errors else "ok"
    try:
        dbmod.record_step_run(
            conn,
            TRAFFIC_STEP,
            started_at=started_iso,
            finished_at=now_iso(tz_name),
            duration_ms=max(0, int((time.monotonic() - started_mono) * 1000)),
            status=step_status,
            summary=f"今日流量日报：{len(items)} 篇，合计阅读 {totals['view_count']}",
            error_text="; ".join(errors)[:1000] if errors else None,
        )
    except Exception:  # noqa: BLE001
        pass

    return {
        "status": step_status,
        "date": today,
        "items": items,
        "totals": totals,
        "text": body,
        "alert_id": alert_id,
        "errors": errors,
    }


__all__ = ["TRAFFIC_DEDUPE_PREFIX", "TRAFFIC_STEP", "build_daily_traffic"]
