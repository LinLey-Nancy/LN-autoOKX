# -*- coding: utf-8 -*-
"""历史已发帖导入：幂等解析 _research/style/published.md 的主表。

- 导入到 posts：status='published'、source_origin='history_import'，按 contentId 去重，
  不覆盖已存在帖子的字段（保留后续自动化 / 人工更新的值）。
- 把主表里的浏览 / 赞 / 评快照导入 post_metrics（snapshot_label='import'）。
"""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

from . import db as dbmod
from .config import DEFAULT_ROOT_DIR, get_tz, parse_datetime, to_iso

DEFAULT_PUBLISHED_MD = DEFAULT_ROOT_DIR / "_research" / "style" / "published.md"


# ---------------------------------------------------------------------------
# 表格解析小工具
# ---------------------------------------------------------------------------

def _split_row(line: str) -> List[str]:
    """切分一行 Markdown 表格（| a | b |）。"""
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|"):
        s = s[:-1]
    return [c.strip() for c in s.split("|")]


def _is_separator_row(cells: List[str]) -> bool:
    if not cells:
        return False
    return all(re.fullmatch(r":?-{2,}:?", c.replace(" ", "")) is not None for c in cells if c != "")


def _norm_header(text: str) -> str:
    return re.sub(r"\s+", "", str(text or "")).replace("`", "").lower()


def _find_col(headers: List[str], *preds) -> Optional[int]:
    for idx, raw in enumerate(headers):
        h = _norm_header(raw)
        for pred in preds:
            if callable(pred):
                if pred(h, raw):
                    return idx
            elif pred in h:
                return idx
    return None


def _cell(cells: List[str], idx: Optional[int]) -> str:
    if idx is None or idx < 0 or idx >= len(cells):
        return ""
    return cells[idx].strip()


def _clean_text(raw: str) -> Optional[str]:
    s = (raw or "").strip()
    if s in ("", "—", "-", "–"):
        return None
    return s


def _parse_int(raw: Any) -> Optional[int]:
    if raw is None:
        return None
    s = str(raw).strip()
    if s in ("", "—", "-", "–", "无"):
        return None
    m = re.search(r"-?\d[\d,]*", s.replace("，", ","))
    if not m:
        return None
    try:
        return int(m.group(0).replace(",", ""))
    except ValueError:
        return None


def _parse_review_state(raw: str) -> Optional[int]:
    s = (raw or "").strip()
    if s in ("", "—", "-"):
        return None
    m = re.match(r"\s*(\d+)", s)
    return int(m.group(1)) if m else None


def _parse_time_cell(raw: str, tz_name: str) -> Tuple[Optional[str], Optional[str]]:
    """解析「2026-12-19 18:37」-> (post_date, actual_at)。"""
    s = (raw or "").strip()
    m = re.search(
        r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})(?:[ T]+(\d{1,2}):(\d{2})(?::(\d{2}))?)?",
        s,
    )
    if not m:
        return None, None
    y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
    post_date = f"{y:04d}-{mo:02d}-{d:02d}"
    if m.group(4) is None:
        return post_date, None
    hh, mm = int(m.group(4)), int(m.group(5))
    ss = int(m.group(6)) if m.group(6) else 0
    try:
        dt = datetime(y, mo, d, hh, mm, ss, tzinfo=get_tz(tz_name))
    except ValueError:
        return post_date, None
    return post_date, to_iso(dt, tz_name)


def _parse_topic(raw: str) -> Tuple[Optional[str], Optional[str]]:
    """从话题标签单元格解析 (topic_id, topic_title)。"""
    s = (raw or "").strip()
    if s in ("", "—", "-", "–"):
        return None, None
    m = re.search(r"activityKey\s*=\s*['\"]?(\d+)", s)
    topic_id = m.group(1) if m else None
    if s.startswith("无"):
        return topic_id, None
    base = re.split(r"[（(]", s, maxsplit=1)[0].strip()
    base = base.strip("*` ").lstrip("#").strip()
    if base in ("", "无", "—", "-", "–"):
        return topic_id, None
    return topic_id, base


def _parse_column_tag(*texts: str) -> Optional[str]:
    for text in texts:
        m = re.search(r"【([^】]+)】", text or "")
        if m:
            tag = m.group(1).strip()
            if tag:
                return tag
    return None


def _parse_ending(raw: str) -> Optional[str]:
    s = (raw or "").strip()
    if s in ("", "—", "-", "–"):
        return None
    prefix = re.split(r"[（(]", s, maxsplit=1)[0].strip()
    return prefix or s


def _parse_prediction_event_id(raw: str) -> Optional[str]:
    s = (raw or "").strip()
    if s in ("", "—", "-", "无") or s.startswith("无"):
        return None
    m = re.search(r"(\d{8,})", s)
    return m.group(1) if m else None


def _parse_images(raw: str) -> Tuple[int, List[str]]:
    s = (raw or "").strip()
    paths: List[str] = []
    for p in re.findall(r"`([^`]+)`", s):
        p = p.strip()
        if not p:
            continue
        low = p.lower()
        if "/" in p or re.search(r"\.(png|jpe?g|webp|gif|bmp)$", low):
            paths.append(p)
    has_images = 1 if paths or (
        s not in ("", "无", "—", "-", "–") and ("张" in s or "图" in s)
    ) else 0
    return has_images, paths


# ---------------------------------------------------------------------------
# 主表解析
# ---------------------------------------------------------------------------

def parse_published_md(
    path: Union[str, Path, None] = None,
    *,
    tz_name: str = "Asia/Shanghai",
) -> List[Dict[str, Any]]:
    """解析 published.md 的「主表」，返回按行整理的字典列表。"""
    p = Path(path) if path is not None else DEFAULT_PUBLISHED_MD
    if not p.is_file():
        raise FileNotFoundError(f"找不到已发布台账：{p}")
    lines = p.read_text(encoding="utf-8-sig").splitlines()

    # 定位「## 主表」段落
    start = None
    for i, line in enumerate(lines):
        if line.strip().startswith("## 主表"):
            start = i + 1
            break
    if start is None:
        # 兜底：找含 contentId 表头的第一张表
        start = 0
        for i, line in enumerate(lines):
            if line.strip().startswith("|") and "contentid" in _norm_header(line):
                start = i
                break

    section: List[str] = []
    for line in lines[start:]:
        stripped = line.strip()
        if section and stripped.startswith("## "):
            break
        section.append(line)

    table_lines = [ln for ln in section if ln.strip().startswith("|")]
    if len(table_lines) < 2:
        return []

    headers = _split_row(table_lines[0])
    cols = {
        "seq_no": _find_col(headers, lambda h, r: h in ("#", "序号")),
        "time": _find_col(headers, lambda h, r: "时间" in h),
        "content_id": _find_col(headers, lambda h, r: "contentid" in h),
        "format_type": _find_col(headers, lambda h, r: "变体" in h or "格式" in h),
        "summary": _find_col(headers, lambda h, r: "正文摘要" in h or h == "摘要"),
        "topic": _find_col(headers, lambda h, r: "话题标签" in h or h == "话题"),
        "ending_type": _find_col(headers, lambda h, r: "结尾类型" in h or h == "结尾"),
        "topic_source": _find_col(headers, lambda h, r: "话题来源" in h),
        "first_hand_note": _find_col(headers, lambda h, r: "一手素材" in h),
        "ai_use": _find_col(headers, lambda h, r: "ai用途" in h),
        "manual_edit": _find_col(headers, lambda h, r: "人工改动" in h),
        "prediction": _find_col(headers, lambda h, r: "预测卡" in h),
        "review_state": _find_col(headers, lambda h, r: "reviewstate" in h or "审核" in h),
        "images": _find_col(headers, lambda h, r: "配图" in h or "图片" in h),
        "views": _find_col(headers, lambda h, r: "浏览" in h),
        "likes": _find_col(headers, lambda h, r: "点赞" in h or h == "赞"),
        "comments": _find_col(headers, lambda h, r: "评论" in h or h == "评"),
    }

    rows: List[Dict[str, Any]] = []
    for line in table_lines[1:]:
        cells = _split_row(line)
        if _is_separator_row(cells):
            continue
        content_id = _cell(cells, cols["content_id"])
        if content_id in ("", "—", "-", "contentId"):
            continue
        if cells and _norm_header(cells[0]) == "#":
            continue  # 重复表头

        post_date, actual_at = _parse_time_cell(_cell(cells, cols["time"]), tz_name)
        topic_id, topic_title = _parse_topic(_cell(cells, cols["topic"]))
        format_type = _clean_text(_cell(cells, cols["format_type"]))
        summary = _clean_text(_cell(cells, cols["summary"]))
        has_images, image_paths = _parse_images(_cell(cells, cols["images"]))
        review_state = _parse_review_state(_cell(cells, cols["review_state"]))

        notes: Dict[str, Any] = {}
        ai_use = _clean_text(_cell(cells, cols["ai_use"]))
        manual_edit = _clean_text(_cell(cells, cols["manual_edit"]))
        if ai_use is not None:
            notes["ai_use"] = ai_use
        if manual_edit is not None:
            notes["manual_edit"] = manual_edit

        rows.append({
            "seq_no": _parse_int(_cell(cells, cols["seq_no"])),
            "post_date": post_date,
            "actual_at": actual_at,
            "content_id": content_id,
            "format_type": format_type,
            "column_tag": _parse_column_tag(format_type or "", summary or ""),
            "summary": summary,
            "topic_id": topic_id,
            "topic_title": topic_title,
            "ending_type": _parse_ending(_cell(cells, cols["ending_type"])),
            "topic_source": _clean_text(_cell(cells, cols["topic_source"])),
            "first_hand_note": _clean_text(_cell(cells, cols["first_hand_note"])),
            "prediction_event_id": _parse_prediction_event_id(_cell(cells, cols["prediction"])),
            "review_state": review_state,
            "has_images": has_images,
            "image_paths_json": json.dumps(image_paths, ensure_ascii=False),
            "review_notes_json": json.dumps(notes, ensure_ascii=False) if notes else None,
            "view_count": _parse_int(_cell(cells, cols["views"])),
            "like_count": _parse_int(_cell(cells, cols["likes"])),
            "comment_num": _parse_int(_cell(cells, cols["comments"])),
            "_raw_cells": cells,
        })
    return rows


# ---------------------------------------------------------------------------
# 导入
# ---------------------------------------------------------------------------

def import_history(
    conn: sqlite3.Connection,
    md_path: Union[str, Path, None] = None,
    *,
    tz_name: str = "Asia/Shanghai",
    now: Any = None,
) -> Dict[str, Any]:
    """幂等导入 published.md 主表到 posts / post_metrics。"""
    path = Path(md_path) if md_path is not None else DEFAULT_PUBLISHED_MD
    rows = parse_published_md(path, tz_name=tz_name)
    now_dt = parse_datetime(now, tz_name) if now is not None else datetime.now(get_tz(tz_name))
    now_s = to_iso(now_dt, tz_name)

    stats: Dict[str, Any] = {
        "source_path": str(path),
        "rows_parsed": len(rows),
        "posts_inserted": 0,
        "posts_existing": 0,
        "metrics_inserted": 0,
        "metrics_existing": 0,
    }

    for row in rows:
        content_id = row["content_id"]
        existing = conn.execute(
            "SELECT id FROM posts WHERE content_id = ?", (content_id,)
        ).fetchone()
        if existing is not None:
            post_id = int(existing["id"])
            stats["posts_existing"] += 1
        else:
            cur = conn.execute(
                "INSERT INTO posts("
                "post_date, seq_no, status, actual_at, format_type, column_tag, topic_id, "
                "topic_title, ending_type, has_images, image_paths_json, prediction_event_id, "
                "topic_source, first_hand_note, summary, review_notes_json, review_state, "
                "content_id, source_origin, created_at, updated_at"
                ") VALUES (?, ?, 'published', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
                "'history_import', ?, ?)",
                (
                    row["post_date"], row["seq_no"], row["actual_at"], row["format_type"],
                    row["column_tag"], row["topic_id"], row["topic_title"], row["ending_type"],
                    row["has_images"], row["image_paths_json"], row["prediction_event_id"],
                    row["topic_source"], row["first_hand_note"], row["summary"],
                    row["review_notes_json"], row["review_state"], content_id,
                    now_s, now_s,
                ),
            )
            post_id = int(cur.lastrowid)
            stats["posts_inserted"] += 1

        has_snapshot = any(
            row.get(k) is not None for k in ("view_count", "like_count", "comment_num")
        )
        if not has_snapshot:
            continue
        metric_existing = conn.execute(
            "SELECT id FROM post_metrics WHERE content_id = ? AND snapshot_label = 'import'",
            (content_id,),
        ).fetchone()
        if metric_existing is not None:
            stats["metrics_existing"] += 1
            continue
        raw_meta = {
            "source": "published.md",
            "seq_no": row["seq_no"],
            "actual_at": row["actual_at"],
            "review_state": row["review_state"],
            "topic_id": row["topic_id"],
            "topic_title": row["topic_title"],
        }
        dbmod.add_metric(
            conn,
            content_id,
            "import",
            post_id=post_id,
            captured_at=now_s,
            view_count=row["view_count"],
            like_count=row["like_count"],
            comment_num=row["comment_num"],
            quote_num=None,
            review_state=row["review_state"],
            topic_alive=None,
            raw=raw_meta,
        )
        stats["metrics_inserted"] += 1

    conn.commit()
    return stats
