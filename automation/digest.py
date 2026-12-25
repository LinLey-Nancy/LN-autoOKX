# -*- coding: utf-8 -*-
"""近 N 天已发布帖子复盘摘要（真实指标聚合 + 可选 LLM 备忘）。

- 指标快照优先取 72h / 24h，否则取最新快照；
- 按 format_type、has_images、topic_alive、发布小时段统计平均 / 中位数；
- 附带防机器人指标：空仓比例、结尾连续、话题复用、互动率；
- 传入 llm 时生成 ≤600 字中文复盘备忘（--effort max），并写入
  settings['latest_digest_memo'] 供次日 plan_day 自动读取；
- notify=True 时写入 alerts（level='info'，dedupe_key 按日去重）供 Telegram 推送。
"""

from __future__ import annotations

import inspect
import json
import math
import re
import sqlite3
import statistics
import time
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from . import db as dbmod
from . import prompts_loader
from .config import Config, get_tz, now_iso, parse_datetime, to_iso
from .rules import normalize_ending

STEP_DIGEST = "digest"
MAX_MEMO_CHARS = 600
METRIC_PRIORITY_LABELS = ("72h", "24h")

# 提示词已拆到 automation/prompts/*.md；仅保留有测试直接引用的向后兼容别名。
DIGEST_SYSTEM = prompts_loader.load_prompt("digest_summary_system")  # 向后兼容别名（测试引用）

TIME_SLOTS: Tuple[Tuple[str, int, int], ...] = (
    ("00-05", 0, 5),
    ("06-11", 6, 11),
    ("12-17", 12, 17),
    ("18-23", 18, 23),
)


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------

def _row_get(row: Any, key: str, default: Any = None) -> Any:
    if row is None:
        return default
    if isinstance(row, Mapping):
        return row.get(key, default)
    try:
        return row[key]
    except (KeyError, IndexError, TypeError):
        return default


def _now_dt(now: Any, config: Optional[Config]) -> datetime:
    tz_name = getattr(config, "tz", None) if config is not None else None
    if now is None:
        return datetime.now(get_tz(tz_name))
    dt = parse_datetime(now, tz_name)
    return dt if dt is not None else datetime.now(get_tz(tz_name))


def _iso(dt: datetime, config: Optional[Config]) -> str:
    tz_name = getattr(config, "tz", None) if config is not None else None
    return to_iso(dt, tz_name) or now_iso(tz_name)


def _round(value: Optional[float], digits: int = 2) -> Optional[float]:
    if value is None:
        return None
    try:
        if math.isnan(value) or math.isinf(value):
            return None
        return round(float(value), digits)
    except (TypeError, ValueError):
        return None


def _mean(values: Sequence[float]) -> Optional[float]:
    vals = [float(v) for v in values if v is not None]
    if not vals:
        return None
    return sum(vals) / len(vals)


def _median(values: Sequence[float]) -> Optional[float]:
    vals = [float(v) for v in values if v is not None]
    if not vals:
        return None
    try:
        return float(statistics.median(vals))
    except Exception:  # noqa: BLE001
        return None


def _int_or_zero(value: Any) -> int:
    if value is None or value == "":
        return 0
    if isinstance(value, bool):
        return int(value)
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return 0


def _clip_text(value: Any, limit: int = 200) -> str:
    s = re.sub(r"\s+", " ", "" if value is None else str(value)).strip()
    if len(s) <= limit:
        return s
    return s[: max(0, limit - 1)] + "…"


def _strip_fences(text: Any) -> str:
    s = str(text or "").strip()
    m = re.match(r"^```[A-Za-z0-9_-]*\s*\r?\n(.*?)\r?\n```\s*$", s, re.S)
    if m:
        s = m.group(1).strip()
    return s


def _clip_memo(text: Any, limit: int = MAX_MEMO_CHARS) -> str:
    s = _strip_fences(text)
    s = re.sub(r"\n{3,}", "\n\n", s).strip()
    if len(s) <= limit:
        return s
    return s[: max(0, limit - 1)].rstrip() + "…"


def _post_datetime(row: Any, config: Optional[Config]) -> Optional[datetime]:
    tz_name = getattr(config, "tz", None) if config is not None else None
    for key in ("actual_at", "post_date", "created_at"):
        val = _row_get(row, key)
        if val:
            dt = parse_datetime(val, tz_name)
            if dt is not None:
                return dt
    return None


def _post_text(row: Any) -> str:
    for key in ("final_text", "draft_text", "summary"):
        val = _row_get(row, key)
        if val and str(val).strip():
            return str(val).strip()
    return ""


def _dt_epoch(dt: Optional[datetime]) -> float:
    if dt is None:
        return 0.0
    try:
        return dt.timestamp()
    except Exception:  # noqa: BLE001
        return 0.0


# ---------------------------------------------------------------------------
# 指标选择与统计
# ---------------------------------------------------------------------------

def pick_metric_snapshot(metrics: Iterable[Any]) -> Optional[Any]:
    """优先返回 72h / 24h 快照，否则返回 captured_at 最新的快照。"""
    items = list(metrics or [])
    if not items:
        return None
    for label in METRIC_PRIORITY_LABELS:
        matches = [m for m in items if str(_row_get(m, "snapshot_label") or "") == label]
        if matches:
            return max(
                matches,
                key=lambda m: (
                    _dt_epoch(parse_datetime(_row_get(m, "captured_at"))),
                    int(_row_get(m, "id") or 0),
                ),
            )
    return max(
        items,
        key=lambda m: (
            _dt_epoch(parse_datetime(_row_get(m, "captured_at"))),
            int(_row_get(m, "id") or 0),
        ),
    )


SMALL_SAMPLE_THRESHOLD = 3


def _group_stats(samples: List[Dict[str, Any]]) -> Dict[str, Any]:
    measured = [s for s in samples if s.get("has_metric")]
    views = [s["views"] for s in measured]
    likes = [s["likes"] for s in measured]
    comments = [s["comments"] for s in measured]
    quotes = [s["quotes"] for s in measured]
    rates = [s["engagement_rate"] for s in measured]
    return {
        "count": len(samples),
        "measured_count": len(measured),
        "small_sample": len(measured) < SMALL_SAMPLE_THRESHOLD,
        "avg_views": _round(_mean(views)),
        "median_views": _round(_median(views)),
        "avg_likes": _round(_mean(likes)),
        "median_likes": _round(_median(likes)),
        "avg_comments": _round(_mean(comments)),
        "median_comments": _round(_median(comments)),
        "avg_quotes": _round(_mean(quotes)),
        "median_quotes": _round(_median(quotes)),
        "avg_engagement_rate": _round(_mean(rates), 4),
        "median_engagement_rate": _round(_median(rates), 4),
    }


def _build_overall(samples: List[Dict[str, Any]]) -> Dict[str, Any]:
    stats = _group_stats(samples)
    measured = [s for s in samples if s.get("has_metric")]
    total_views = sum(s["views"] for s in measured)
    total_interactions = sum(s["likes"] + s["comments"] + s["quotes"] for s in measured)
    stats["engagement_rate"] = _round(
        (total_interactions / total_views) if total_views > 0 else 0.0, 4
    )
    stats["total_views"] = total_views
    stats["total_interactions"] = total_interactions
    return stats


def _anti_bot_metrics(samples: List[Dict[str, Any]]) -> Dict[str, Any]:
    total = len(samples)
    empty_count = sum(1 for s in samples if "空仓" in str(s.get("text") or ""))
    empty_ratio = (empty_count / total) if total else 0.0

    seq = [s.get("ending") or "statement" for s in samples]
    adjacent_same = 0
    max_run = 0
    run = 0
    prev = None
    for idx, ending in enumerate(seq):
        if idx > 0 and ending == prev:
            adjacent_same += 1
        if ending == prev:
            run += 1
        else:
            run = 1
        max_run = max(max_run, run)
        prev = ending
    ending_repeat = {
        "sequence": seq,
        "adjacent_same_count": adjacent_same,
        "adjacent_same_ratio": _round((adjacent_same / (total - 1)) if total > 1 else 0.0, 4),
        "max_consecutive_same": max_run,
    }

    topic_counts: Dict[str, Dict[str, Any]] = {}
    for s in samples:
        tid = str(s.get("topic_id") or "").strip()
        title = str(s.get("topic_title") or "").strip()
        key = f"id:{tid}" if tid else (f"title:{title}" if title else "")
        if not key:
            continue
        bucket = topic_counts.setdefault(key, {
            "topic_id": tid or None,
            "topic_title": title or None,
            "count": 0,
        })
        bucket["count"] += 1
    reused = sorted(
        [v for v in topic_counts.values() if v["count"] > 1],
        key=lambda x: (-int(x["count"]), str(x.get("topic_title") or x.get("topic_id") or "")),
    )
    posts_with_reused = sum(int(v["count"]) for v in reused)
    topic_reuse = {
        "unique_topics": len(topic_counts),
        "reused_topic_count": len(reused),
        "reused_topics": reused,
        "max_usage": max((int(v["count"]) for v in topic_counts.values()), default=0),
        "posts_with_reused_topic": posts_with_reused,
        "reuse_ratio": _round((posts_with_reused / total) if total else 0.0, 4),
    }

    measured = [s for s in samples if s.get("has_metric")]
    total_views = sum(s["views"] for s in measured)
    total_interactions = sum(s["likes"] + s["comments"] + s["quotes"] for s in measured)
    engagement_rate = (total_interactions / total_views) if total_views > 0 else 0.0

    return {
        "empty_position_count": empty_count,
        "empty_position_ratio": _round(empty_ratio, 4),
        "ending_repeat": ending_repeat,
        "topic_reuse": topic_reuse,
        "engagement_rate": _round(engagement_rate, 4),
    }


# ---------------------------------------------------------------------------
# 摘要文本
# ---------------------------------------------------------------------------

def _build_stats_summary(
    date_str: str,
    days: int,
    samples: List[Dict[str, Any]],
    overall: Dict[str, Any],
    by_format: Dict[str, Dict[str, Any]],
    by_images: Dict[str, Dict[str, Any]],
    anti_bot: Dict[str, Any],
    *,
    by_post_kind: Optional[Dict[str, Dict[str, Any]]] = None,
    by_topic_source: Optional[Dict[str, Dict[str, Any]]] = None,
) -> str:
    if not samples:
        return f"{date_str} 近 {days} 天暂无已发布帖子，暂无复盘结论。"

    lines: List[str] = []
    lines.append(
        f"{date_str} 近 {days} 天复盘（样本 {len(samples)} 篇，有指标 {overall.get('measured_count', 0)} 篇）。"
    )
    lines.append(
        f"总览：平均浏览 {overall.get('avg_views')}、中位 {overall.get('median_views')}；"
        f"平均赞 {overall.get('avg_likes')}、评 {overall.get('avg_comments')}；"
        f"互动率 {round((overall.get('engagement_rate') or 0) * 100, 2)}%。"
    )

    measured_formats = [
        (fmt, st) for fmt, st in by_format.items()
        if st.get("measured_count", 0) > 0 and st.get("avg_views") is not None
    ]
    strong_formats = [
        (fmt, st) for fmt, st in measured_formats
        if st.get("measured_count", 0) >= SMALL_SAMPLE_THRESHOLD
    ]
    if len(strong_formats) >= 2:
        best_fmt, best_st = max(strong_formats, key=lambda kv: kv[1].get("avg_views") or 0)
        worst_fmt, worst_st = min(strong_formats, key=lambda kv: kv[1].get("avg_views") or 0)
        lines.append(
            f"样本≥{SMALL_SAMPLE_THRESHOLD} 的格式里：表现较好「{best_fmt}」平均浏览 {best_st.get('avg_views')}"
            f"（{best_st.get('measured_count')} 篇）；相对偏弱「{worst_fmt}」平均 {worst_st.get('avg_views')}。"
        )
    elif len(strong_formats) == 1:
        fmt, st = strong_formats[0]
        lines.append(
            f"样本≥{SMALL_SAMPLE_THRESHOLD} 的格式只有「{fmt}」：平均浏览 {st.get('avg_views')}"
            f"（{st.get('measured_count')} 篇）；其余格式样本 <{SMALL_SAMPLE_THRESHOLD}，不下结论。"
        )
    else:
        lines.append(
            f"各格式样本均 <{SMALL_SAMPLE_THRESHOLD}（或暂无指标），暂不对格式/时段表现下结论。"
        )
    small_fmt = [
        fmt for fmt, st in by_format.items()
        if 0 < st.get("measured_count", 0) < SMALL_SAMPLE_THRESHOLD
    ]
    if small_fmt:
        lines.append("小样本提醒（<3 篇，仅作观察不形成结论）：" + "、".join(small_fmt[:5]))
    with_img = by_images.get("yes") or {}
    without_img = by_images.get("no") or {}
    if with_img.get("measured_count") and without_img.get("measured_count"):
        suffix = ""
        if min(with_img.get("measured_count") or 0, without_img.get("measured_count") or 0) < SMALL_SAMPLE_THRESHOLD:
            suffix = "（样本偏小，仅作观察）"
        lines.append(
            f"配图对比：有图平均浏览 {with_img.get('avg_views')}（{with_img.get('count')} 篇），"
            f"无图平均 {without_img.get('avg_views')}（{without_img.get('count')} 篇）{suffix}。"
        )
    if by_post_kind:
        short_st = by_post_kind.get("short") or {}
        long_st = by_post_kind.get("long") or {}
        short_n = int(short_st.get("count") or 0)
        long_n = int(long_st.get("count") or 0)
        if short_n or long_n:
            def _avg_label(st: Mapping[str, Any], n: int) -> str:
                if n <= 0:
                    return "暂无样本"
                av = st.get("avg_views")
                return str(av) if av is not None else "暂无指标"

            suffix = ""
            if long_n and long_st.get("measured_count", 0) < SMALL_SAMPLE_THRESHOLD:
                suffix = "（长文样本偏小，仅作观察）"
            lines.append(
                f"篇幅对比：短文平均浏览 {_avg_label(short_st, short_n)}（{short_n} 篇），"
                f"长文平均 {_avg_label(long_st, long_n)}（{long_n} 篇）{suffix}。"
            )
    if by_topic_source:
        reader_st = by_topic_source.get("读者提问") or {}
        reader_n = int(reader_st.get("count") or 0)
        others = [
            st for src, st in by_topic_source.items()
            if src != "读者提问" and st.get("measured_count", 0) > 0 and st.get("avg_views") is not None
        ]
        other_n = sum(int(st.get("count", 0)) for st in others)
        if reader_n or other_n:
            other_avg = _round(_mean([st.get("avg_views") for st in others if st.get("avg_views") is not None])) if others else None
            reader_avg = reader_st.get("avg_views")
            reader_txt = str(reader_avg) if reader_avg is not None else ("暂无指标" if reader_n else "暂无样本")
            other_txt = str(other_avg) if other_avg is not None else "暂无指标"
            suffix = ""
            if reader_n and reader_st.get("measured_count", 0) < SMALL_SAMPLE_THRESHOLD:
                suffix = "（读者提问样本小，仅作观察）"
            lines.append(
                f"选题来源对比：读者提问平均浏览 {reader_txt}（{reader_n} 篇），"
                f"其他来源平均 {other_txt}（{other_n} 篇）{suffix}。"
            )

    lines.append(
        f"防机器人：空仓比例 {anti_bot.get('empty_position_count', 0)}/{len(samples)}"
        f"（{round((anti_bot.get('empty_position_ratio') or 0) * 100, 1)}%）；"
        f"结尾连续相同 {anti_bot.get('ending_repeat', {}).get('adjacent_same_count', 0)} 处"
        f"（最长连续 {anti_bot.get('ending_repeat', {}).get('max_consecutive_same', 0)}）；"
        f"话题最高复用 {anti_bot.get('topic_reuse', {}).get('max_usage', 0)} 次；"
        f"整体互动率 {round((anti_bot.get('engagement_rate') or 0) * 100, 2)}%。"
    )
    lines.append(
        "明日建议（观察记录，不是硬指令）：保持格式/配图/结尾/时段轮换，减少连续相同收尾与话题复用；"
        "样本 <3 的格式/时段只当线索，别因为单篇高浏览就固定一种写法；"
        "空仓比例高时换事件或数据角度，别只写重复盘面。"
    )
    return _clip_memo("\n".join(lines))


def _call_llm_text(llm: Any, prompt: str, system: str, effort: str = "max") -> Any:
    fn = llm.generate_text
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return fn(prompt, system=system, effort=effort)
    params = sig.parameters
    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    kwargs: Dict[str, Any] = {}
    if has_var_kw or "system" in params:
        kwargs["system"] = system
    if has_var_kw or "effort" in params:
        kwargs["effort"] = effort
    return fn(prompt, **kwargs)


def _samples_for_prompt(samples: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for s in samples:
        out.append({
            "date": s.get("actual_at"),
            "format_type": s.get("format_type"),
            "post_kind": s.get("post_kind"),
            "topic_source": s.get("topic_source"),
            "has_images": s.get("has_images"),
            "topic_title": s.get("topic_title"),
            "topic_alive": s.get("topic_alive"),
            "ending": s.get("ending"),
            "hour": s.get("hour"),
            "views": s.get("views") if s.get("has_metric") else None,
            "likes": s.get("likes") if s.get("has_metric") else None,
            "comments": s.get("comments") if s.get("has_metric") else None,
            "quotes": s.get("quotes") if s.get("has_metric") else None,
            "engagement_rate": s.get("engagement_rate") if s.get("has_metric") else None,
            "summary": _clip_text(s.get("text"), 80),
        })
    return out


def _build_llm_prompt(
    date_str: str,
    days: int,
    overall: Dict[str, Any],
    by_format: Dict[str, Any],
    by_images: Dict[str, Any],
    by_hour: Dict[str, Any],
    anti_bot: Dict[str, Any],
    samples: List[Dict[str, Any]],
    config: Optional[Config] = None,
    *,
    by_topic_alive: Optional[Dict[str, Any]] = None,
    by_time_slot: Optional[Dict[str, Any]] = None,
    by_post_kind: Optional[Dict[str, Any]] = None,
    by_topic_source: Optional[Dict[str, Any]] = None,
) -> str:
    payload = {
        "date": date_str,
        "days": days,
        "window_days": days,
        "overall": overall,
        "by_format_type": by_format,
        "by_post_kind": by_post_kind or {},
        "by_topic_source": by_topic_source or {},
        "by_has_images": by_images,
        "by_topic_alive": by_topic_alive or {},
        "by_time_slot": by_time_slot or {},
        "by_hour": by_hour,
        "anti_bot": anti_bot,
        "small_sample_threshold": SMALL_SAMPLE_THRESHOLD,
        "small_sample_note": (
            f"样本数（measured_count）< {SMALL_SAMPLE_THRESHOLD} 的格式/时段不要下强结论，"
            "只作为观察线索；重点提炼有足够样本且有流量的可复用特征与轮换建议。"
        ),
        "samples": _samples_for_prompt(samples),
    }
    return prompts_loader.render_prompt(
        "digest_summary_user",
        {
            "payload_json": json.dumps(payload, ensure_ascii=False, default=str),
            "days": days,
        },
        config=config,
    )


# ---------------------------------------------------------------------------
# 主入口
# ---------------------------------------------------------------------------

def build_digest(
    conn: sqlite3.Connection,
    config: Config,
    llm: Any = None,
    *,
    days: int = 7,
    notify: bool = False,
    now: Any = None,
) -> Dict[str, Any]:
    """构建近 N 天复盘摘要，写入 settings['latest_digest_memo']，按需写 alerts。"""
    started_iso = now_iso(getattr(config, "tz", None))
    start_mono = time.monotonic()
    now_dt = _now_dt(now, config)
    now_s = _iso(now_dt, config)
    tz_name = getattr(config, "tz", None)
    try:
        days_int = max(1, int(days))
    except (TypeError, ValueError):
        days_int = 7
    date_str = now_dt.strftime("%Y-%m-%d")
    cutoff = now_dt - timedelta(days=days_int)

    # 1) 读取近 N 天已发布帖子
    post_rows = conn.execute(
        "SELECT id, post_date, status, actual_at, format_type, topic_id, topic_title, "
        "ending_type, has_images, topic_alive, topic_source, COALESCE(post_kind, 'short') AS post_kind, "
        "content_id, final_text, draft_text, summary, "
        "created_at FROM posts WHERE status = 'published'"
    ).fetchall()

    selected: List[Tuple[datetime, Any]] = []
    for row in post_rows:
        dt = _post_datetime(row, config)
        if dt is None or dt < cutoff:
            continue
        if dt > now_dt + timedelta(minutes=5):
            continue
        selected.append((dt, row))
    selected.sort(key=lambda item: (item[0], int(_row_get(item[1], "id") or 0)))

    content_ids = [
        str(_row_get(r, "content_id"))
        for _dt, r in selected
        if _row_get(r, "content_id") not in (None, "") and str(_row_get(r, "content_id")).strip()
    ]
    metrics_by_cid: Dict[str, List[Any]] = {}
    if content_ids:
        placeholders = ",".join("?" for _ in content_ids)
        mrows = conn.execute(
            f"SELECT * FROM post_metrics WHERE content_id IN ({placeholders}) ORDER BY id ASC",
            tuple(content_ids),
        ).fetchall()
        for m in mrows:
            metrics_by_cid.setdefault(str(_row_get(m, "content_id")), []).append(m)

    # 2) 组装样本
    samples: List[Dict[str, Any]] = []
    for dt, row in selected:
        cid = str(_row_get(row, "content_id") or "")
        metric = pick_metric_snapshot(metrics_by_cid.get(cid, [])) if cid else None
        has_metric = metric is not None
        views = _int_or_zero(_row_get(metric, "view_count")) if has_metric else 0
        likes = _int_or_zero(_row_get(metric, "like_count")) if has_metric else 0
        comments = _int_or_zero(_row_get(metric, "comment_num")) if has_metric else 0
        quotes = _int_or_zero(_row_get(metric, "quote_num")) if has_metric else 0
        rate = ((likes + comments + quotes) / views) if views > 0 else 0.0
        text = _post_text(row)
        ending = normalize_ending(_row_get(row, "ending_type"), text)
        topic_alive_raw = _row_get(row, "topic_alive")
        if topic_alive_raw is None and has_metric:
            topic_alive_raw = _row_get(metric, "topic_alive")
        if topic_alive_raw in (1, True, "1"):
            topic_alive_label = "alive"
        elif topic_alive_raw in (0, False, "0"):
            topic_alive_label = "removed"
        else:
            topic_alive_label = "unknown"
        fmt = str(_row_get(row, "format_type") or "").strip() or "未标注格式"
        has_images = 1 if _int_or_zero(_row_get(row, "has_images")) else 0
        post_kind = str(_row_get(row, "post_kind") or "short").strip().lower()
        if post_kind not in ("short", "long"):
            post_kind = "short"
        topic_source = str(_row_get(row, "topic_source") or "").strip() or "未标注"
        samples.append({
            "id": _row_get(row, "id"),
            "content_id": cid or None,
            "post_date": _row_get(row, "post_date"),
            "actual_at": _iso(dt, config),
            "datetime": dt,
            "format_type": fmt,
            "post_kind": post_kind,
            "topic_source": topic_source,
            "has_images": has_images,
            "topic_id": _row_get(row, "topic_id"),
            "topic_title": _row_get(row, "topic_title"),
            "topic_alive": topic_alive_label,
            "ending": ending,
            "hour": dt.hour,
            "time_slot": _time_slot_for_hour(dt.hour),
            "text": text,
            "has_metric": has_metric,
            "metric_label": str(_row_get(metric, "snapshot_label") or "") if has_metric else None,
            "views": views,
            "likes": likes,
            "comments": comments,
            "quotes": quotes,
            "engagement_rate": rate,
        })

    # 3) 聚合统计
    overall = _build_overall(samples)
    by_format: Dict[str, Dict[str, Any]] = {}
    for fmt in sorted({s["format_type"] for s in samples}):
        by_format[fmt] = _group_stats([s for s in samples if s["format_type"] == fmt])

    by_images: Dict[str, Dict[str, Any]] = {
        "yes": _group_stats([s for s in samples if s["has_images"]]),
        "no": _group_stats([s for s in samples if not s["has_images"]]),
    }
    by_topic_alive: Dict[str, Dict[str, Any]] = {}
    for state in ("alive", "removed", "unknown"):
        group = [s for s in samples if s["topic_alive"] == state]
        if group or state in ("alive", "removed"):
            by_topic_alive[state] = _group_stats(group)
    by_topic_alive.setdefault("unknown", _group_stats([s for s in samples if s["topic_alive"] == "unknown"]))

    by_hour: Dict[str, Dict[str, Any]] = {}
    for hour in sorted({s["hour"] for s in samples}):
        by_hour[f"{hour:02d}"] = _group_stats([s for s in samples if s["hour"] == hour])
    by_time_slot: Dict[str, Dict[str, Any]] = {
        label: _group_stats([s for s in samples if s["time_slot"] == label])
        for label, _lo, _hi in TIME_SLOTS
    }
    by_post_kind: Dict[str, Dict[str, Any]] = {
        "short": _group_stats([s for s in samples if s.get("post_kind") == "short"]),
        "long": _group_stats([s for s in samples if s.get("post_kind") == "long"]),
    }
    by_topic_source: Dict[str, Dict[str, Any]] = {}
    for src in sorted({str(s.get("topic_source") or "未标注") for s in samples}):
        by_topic_source[src] = _group_stats([s for s in samples if str(s.get("topic_source") or "未标注") == src])
    # 固定保留「读者提问」分组，便于后续用真实数据观察读者选题效果（没有样本时 measured_count=0）
    if "读者提问" not in by_topic_source:
        by_topic_source["读者提问"] = _group_stats([])

    anti_bot = _anti_bot_metrics(samples)
    stats_summary = _build_stats_summary(
        date_str, days_int, samples, overall, by_format, by_images, anti_bot,
        by_post_kind=by_post_kind, by_topic_source=by_topic_source,
    )

    # 4) 复盘备忘：LLM 或纯统计
    warnings: List[str] = []
    memo = stats_summary
    memo_source = "stats"
    if llm is not None:
        try:
            prompt = _build_llm_prompt(
                date_str, days_int, overall, by_format, by_images,
                by_hour, anti_bot, samples, config=config,
                by_topic_alive=by_topic_alive,
                by_time_slot=by_time_slot,
                by_post_kind=by_post_kind,
                by_topic_source=by_topic_source,
            )
            digest_system = prompts_loader.load_prompt("digest_summary_system", config)
            res = _call_llm_text(llm, prompt, digest_system, "max")
            raw_text = getattr(res, "text", res)
            candidate = _clip_memo(raw_text)
            if candidate.strip():
                memo = candidate
                memo_source = "llm"
            else:
                warnings.append("LLM 返回空复盘，已回退纯统计摘要")
        except Exception as e:  # noqa: BLE001
            warnings.append(f"LLM 复盘生成失败，已回退纯统计摘要：{type(e).__name__}: {e}")
            memo = stats_summary
            memo_source = "stats"

    memo = _clip_memo(memo)
    if not memo:
        memo = stats_summary or f"{date_str} 近 {days_int} 天复盘摘要为空。"

    # 5) 写入 settings（供次日 plan_day 自动读取；同时记录生成时间供过期判断）
    try:
        dbmod.set_setting(conn, "latest_digest_memo", memo)
        dbmod.set_setting(conn, "latest_digest_memo_at", now_s)
    except Exception as e:  # noqa: BLE001
        warnings.append(f"写入 latest_digest_memo 失败：{e}")

    # 6) 可选通知（alerts 按日期去重）
    dedupe_key = f"digest:{date_str}"
    alert_id: Optional[int] = None
    notified = False
    if notify:
        try:
            existing = conn.execute(
                "SELECT id FROM alerts WHERE dedupe_key = ? ORDER BY id DESC LIMIT 1",
                (dedupe_key,),
            ).fetchone()
            if existing is not None:
                alert_id = int(existing["id"])
                notified = False
            else:
                alert_id = dbmod.enqueue_alert(
                    conn,
                    dedupe_key,
                    level="info",
                    title=f"每日复盘摘要 {date_str}（近 {days_int} 天）",
                    body=memo,
                    channel="telegram",
                    cooldown_sec=0,
                    now=now_s,
                )
                notified = alert_id is not None
        except Exception as e:  # noqa: BLE001
            warnings.append(f"写入 digest 告警失败：{e}")

    result: Dict[str, Any] = {
        "status": "ok",
        "date": date_str,
        "generated_at": now_s,
        "days": days_int,
        "window": {"start": _iso(cutoff, config), "end": now_s},
        "posts_analyzed": len(samples),
        "posts_count": len(samples),
        "total_posts": len(samples),
        "overall": overall,
        "by_format_type": by_format,
        "by_format": by_format,
        "by_has_images": by_images,
        "by_images": by_images,
        "by_post_kind": by_post_kind,
        "by_topic_source": by_topic_source,
        "by_topic_alive": by_topic_alive,
        "by_hour": by_hour,
        "by_time_slot": by_time_slot,
        "by_hour_bucket": by_time_slot,
        "anti_bot": anti_bot,
        "samples": [
            {
                **{k: v for k, v in s.items() if k not in ("datetime", "text")},
                "summary": _clip_text(s.get("text"), 120),
            }
            for s in samples
        ],
        "memo": memo,
        "memo_source": memo_source,
        "stats_summary": stats_summary,
        "warnings": warnings,
        "notify": bool(notify),
        "notified": bool(notified),
        "alert_id": alert_id,
        "dedupe_key": dedupe_key if notify else None,
    }

    try:
        dbmod.record_step_run(
            conn,
            STEP_DIGEST,
            started_at=started_iso,
            finished_at=now_iso(tz_name),
            duration_ms=max(0, int((time.monotonic() - start_mono) * 1000)),
            status="warn" if warnings else "ok",
            summary=f"复盘 {len(samples)} 篇（近 {days_int} 天，{memo_source}，{len(memo)} 字）",
            error_text="; ".join(warnings) if warnings else None,
        )
    except Exception:  # noqa: BLE001
        pass

    return result


def _time_slot_for_hour(hour: int) -> str:
    for label, lo, hi in TIME_SLOTS:
        if lo <= hour <= hi:
            return label
    return TIME_SLOTS[-1][0]


__all__ = [
    "STEP_DIGEST",
    "MAX_MEMO_CHARS",
    "METRIC_PRIORITY_LABELS",
    "pick_metric_snapshot",
    "build_digest",
]
