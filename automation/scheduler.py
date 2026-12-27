# -*- coding: utf-8 -*-
"""可迁移单次心跳调度器（Windows 计划任务 / Linux cron 每 1–2 分钟唤起一次）。

tick(conn, config, *, dry_run=False, now=None, llm=None, ...)：
- SQLite 租约锁（settings['scheduler_lock_until']）防并发重叠运行；
- 写心跳 system_health('scheduler_heartbeat','ok',...)；
- 按 settings 里 last_run_* 时间戳调度到期任务：
  health 每 20 分钟 / collect 每 90 分钟 / metrics 每 15 分钟 /
  comments_sync 每 2 分钟心跳时检查：已发帖按 10m/20m/1h/2h/5h/8h/24h 档位抓评论（最多 24 小时）/
  plan 每天过 quiet_end+15 分钟且今日尚无计划、未暂停时一次 /
  morning 每天 08:00 后一次（TG 已配置时）：推送今日排期/已发布列表，并主动巡检
    登录态（必要时启动 Agent Chrome；已登录则巡检后关闭；未登录则保留 Chrome 并
    进入等待登录状态，之后每个 tick 轮询一次：检测到登录成功 → 补发恢复通知并
    关闭 Chrome，后续任务照常调度；超时或 Chrome 被关 → 关闭并告警）/
  prepare 对 planned 且距 target_at ≤25 分钟帖子跑一次 prepare（每次最多 1 篇；
    长文 post_kind=long 通过后停在待人工审核：推 TG 全文 + 通过并发布/不发/改短帖按钮，
    不入自动发布循环）/
  publish 对 ready 且 target_at <= now 的帖子调用 publish_post（内部仍有全部门禁）；
    若到期 ready 帖 has_images=1 且 image_paths_json 为空，会先尝试 capture_for_post 自动截图
    （至少 2 张合格才生效；截图期间不关 Chrome，供紧随其后的发布复用），
    截图失败或不足 2 张则跳过本次发布并写告警；
  replies 每 10 分钟分类 + 执行到期回复 /
  digest 每天 22:15 后一次（含 notify=True）/
  traffic 每天 22:30 后一次：汇总当天已发帖子的流量（阅读/赞/评论/转发）写入 TG 告警队列 /
  tg 已配置时每次 tick flush_alerts，tg_bot_enabled='1' 时短轮询 run_once。

run_loop(config, interval_sec=60, max_iterations=None) 提供前台常驻循环
（Linux systemd 或临时调试用）。
"""

from __future__ import annotations

import inspect
import logging
import sqlite3
import sys
import time
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from . import capture as capture_mod
from . import collect as collect_mod
from . import db as dbmod
from . import digest as digest_mod
from . import health as health_mod
from . import metrics as metrics_mod
from . import notify_tg as notify_tg_mod
from . import pipeline as pipeline_mod
from . import publisher as publisher_mod
from . import replies as replies_mod
from . import tg_bot as tg_bot_mod
from . import traffic as traffic_mod
from .config import (
    Config,
    get_tz,
    now_iso,
    parse_datetime,
    setup_file_logging,
    to_iso,
)

logger = logging.getLogger(__name__)

HEARTBEAT_CHECK = "scheduler_heartbeat"
LOCK_KEY = "scheduler_lock_until"
# 长 prepare（LLM outline+draft+review 可达 800s+）后紧接 publish，900s 租约过于贴边；
# 默认放宽到 1800s，并在长 tick 内按步骤续租。
DEFAULT_LEASE_SEC = 1800
DEFAULT_INTERVAL_SEC = 60

INTERVAL_TASKS: Dict[str, int] = {
    "health": 20 * 60,
    "collect": 90 * 60,
    "metrics": 15 * 60,
    "replies": 10 * 60,
}
TASK_ORDER: Tuple[str, ...] = (
    "health", "collect", "metrics", "comments_sync", "plan", "morning", "prepare",
    "publish", "replies", "digest", "traffic", "tg",
)
PREPARE_LOOKAHEAD_MIN = 25
DIGEST_AFTER_MIN = 22 * 60 + 15  # 22:15
TRAFFIC_REPORT_AFTER_MIN = 22 * 60 + 30  # 22:30 每日流量晚报（发 TG）
MORNING_REPORT_AFTER_MIN = 8 * 60  # 08:00
PLAN_AFTER_QUIET_END_MIN = 15
PLAN_RETRY_COOLDOWN_SEC = 30 * 60  # 排期失败后冷却 30 分钟再自动重试
COLLECT_RETRY_COOLDOWN_SEC = 15 * 60  # collect 失败后冷却 15 分钟再重试，不占满 90 分钟周期


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------

def _is_truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    return str(value or "").strip().lower() in ("1", "true", "yes", "on", "y")


def _row_get(row: Any, key: str, default: Any = None) -> Any:
    if row is None:
        return default
    if isinstance(row, Mapping):
        return row.get(key, default)
    try:
        return row[key]
    except (KeyError, IndexError, TypeError):
        return default


def _wall_now(config: Optional[Config]) -> datetime:
    """当前真实时钟（测试可 patch 此函数模拟 tick 内的时钟推进）。"""
    tz_name = getattr(config, "tz", None) if config is not None else None
    return datetime.now(get_tz(tz_name))


def _now_dt(now: Any, config: Optional[Config]) -> datetime:
    tz_name = getattr(config, "tz", None) if config is not None else None
    if now is None:
        return _wall_now(config)
    dt = parse_datetime(now, tz_name)
    return dt if dt is not None else _wall_now(config)


def _iso(dt: datetime, config: Optional[Config]) -> str:
    tz_name = getattr(config, "tz", None) if config is not None else None
    return to_iso(dt, tz_name) or now_iso(tz_name)


def _parse_hhmm(value: Any) -> Optional[Tuple[int, int]]:
    import re
    m = re.match(r"^\s*(\d{1,2})[:：](\d{2})(?::\d{2})?\s*$", str(value or ""))
    if not m:
        return None
    hh, mm = int(m.group(1)), int(m.group(2))
    if hh > 23 or mm > 59:
        return None
    return hh, mm


# ---------------------------------------------------------------------------
# 租约锁与心跳
# ---------------------------------------------------------------------------

def _acquire_lock(conn: sqlite3.Connection, now_dt: datetime, lease_sec: int, now_s: str,
                  tz_name: Optional[str] = None) -> Tuple[bool, Optional[str], Optional[str]]:
    """尝试获取 SQLite 租约锁，返回 (acquired, lock_until_value, previous_lock)。"""
    started_tx = False
    try:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
            started_tx = True
    except sqlite3.OperationalError:
        pass
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (LOCK_KEY,)).fetchone()
    lock_raw = str(row["value"] or "") if row is not None else ""
    lock_dt = parse_datetime(lock_raw) if lock_raw else None
    if lock_dt is not None and lock_dt > now_dt:
        if started_tx:
            try:
                conn.rollback()
            except Exception:  # noqa: BLE001
                pass
        return False, lock_raw, lock_raw
    until_dt = now_dt + timedelta(seconds=max(1, int(lease_sec)))
    until = to_iso(until_dt, tz_name) or _iso(until_dt, None)
    conn.execute(
        "INSERT INTO settings(key, value, updated_at) VALUES (?, ?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
        (LOCK_KEY, until, now_s),
    )
    conn.commit()
    return True, until, lock_raw or None


def _release_lock(conn: sqlite3.Connection, now_s: str) -> None:
    try:
        conn.execute(
            "UPDATE settings SET value = '', updated_at = ? WHERE key = ?",
            (now_s, LOCK_KEY),
        )
        conn.commit()
    except Exception:  # noqa: BLE001
        try:
            conn.rollback()
        except Exception:  # noqa: BLE001
            pass


def _renew_lock(
    conn: sqlite3.Connection,
    config: Config,
    lease_sec: int,
    now_dt: Optional[datetime] = None,
) -> Optional[str]:
    """把租约截止时间从当前时刻起重新延长 lease_sec 秒（长 tick 步骤间续租）。"""
    try:
        base_dt = now_dt if now_dt is not None else _wall_now(config)
        tz_name = getattr(config, "tz", None)
        until = to_iso(base_dt + timedelta(seconds=max(1, int(lease_sec))), tz_name) or _iso(base_dt, config)
        conn.execute(
            "UPDATE settings SET value = ?, updated_at = ? WHERE key = ?",
            (until, _iso(base_dt, config), LOCK_KEY),
        )
        conn.commit()
        return until
    except Exception:  # noqa: BLE001
        try:
            conn.rollback()
        except Exception:  # noqa: BLE001
            pass
        return None


# ---------------------------------------------------------------------------
# 各任务到期判定
# ---------------------------------------------------------------------------

def _last_run(conn: sqlite3.Connection, task: str) -> Optional[datetime]:
    raw = dbmod.get_setting(conn, f"last_run_{task}")
    if not raw:
        return None
    return parse_datetime(raw)


def _interval_due(conn: sqlite3.Connection, task: str, interval_sec: int, now_dt: datetime) -> Tuple[bool, str]:
    last = _last_run(conn, task)
    if last is None:
        return True, "never_run"
    elapsed = (now_dt - last).total_seconds()
    if elapsed >= float(interval_sec):
        return True, f"elapsed={int(elapsed)}s"
    return False, f"not_due（{int(elapsed)}s / {int(interval_sec)}s）"


def _collect_due(conn: sqlite3.Connection, now_dt: datetime) -> Tuple[bool, str]:
    """collect 到期判定：失败后按 15 分钟冷却重试，不占用完整 90 分钟周期。"""
    is_due, reason = _interval_due(conn, "collect", INTERVAL_TASKS["collect"], now_dt)
    if not is_due:
        return is_due, reason
    err_raw = dbmod.get_setting(conn, "last_collect_error_at") or ""
    err_dt = parse_datetime(err_raw) if err_raw else None
    if err_dt is not None:
        try:
            elapsed_err = (now_dt - err_dt).total_seconds()
        except TypeError:
            elapsed_err = COLLECT_RETRY_COOLDOWN_SEC
        if 0 <= elapsed_err < COLLECT_RETRY_COOLDOWN_SEC:
            return False, f"collect_retry_wait（{int(elapsed_err)}s / {COLLECT_RETRY_COOLDOWN_SEC}s）"
    return True, reason


def _plan_due(conn: sqlite3.Connection, config: Config, now_dt: datetime) -> Tuple[bool, str]:
    paused_raw = dbmod.get_setting(conn, "paused", dbmod.DEFAULT_SETTINGS.get("paused", "0"))
    if _is_truthy(paused_raw):
        return False, "paused"
    quiet_end = dbmod.get_setting(conn, "quiet_end", dbmod.DEFAULT_SETTINGS.get("quiet_end", "07:30"))
    parsed = _parse_hhmm(quiet_end) or (7, 30)
    threshold = parsed[0] * 60 + parsed[1] + PLAN_AFTER_QUIET_END_MIN
    minute_of_day = now_dt.hour * 60 + now_dt.minute
    if minute_of_day < threshold:
        return False, f"before_quiet_end+{PLAN_AFTER_QUIET_END_MIN}m"
    today = now_dt.strftime("%Y-%m-%d")
    last = _last_run(conn, "plan")
    if last is not None:
        try:
            last_local = last.astimezone(get_tz(getattr(config, "tz", None)))
        except Exception:  # noqa: BLE001
            last_local = last
        if last_local.strftime("%Y-%m-%d") == today:
            return False, "already_ran_today"
    # 今天排期失败过：冷却期（默认 30 分钟）内不重试，过了就自动重试
    err_raw = dbmod.get_setting(conn, "last_plan_error_at") or ""
    err_dt = parse_datetime(err_raw) if err_raw else None
    if err_dt is not None:
        try:
            elapsed_err = (now_dt - err_dt).total_seconds()
        except TypeError:
            elapsed_err = PLAN_RETRY_COOLDOWN_SEC
        if 0 <= elapsed_err < PLAN_RETRY_COOLDOWN_SEC:
            return False, f"plan_retry_wait（{int(elapsed_err)}s / {PLAN_RETRY_COOLDOWN_SEC}s）"
    row = conn.execute(
        "SELECT COUNT(*) AS c FROM posts WHERE post_date = ? "
        "AND status NOT IN ('skipped', 'failed', 'candidate')",
        (today,),
    ).fetchone()
    if row is not None and int(row["c"] or 0) > 0:
        return False, "already_planned"
    return True, "due"


def _select_prepare_post(conn: sqlite3.Connection, config: Config, now_dt: datetime) -> Optional[sqlite3.Row]:
    tz_name = getattr(config, "tz", None)
    rows = conn.execute(
        "SELECT * FROM posts WHERE status = 'planned' ORDER BY id ASC"
    ).fetchall()
    candidates: List[Tuple[datetime, int, sqlite3.Row]] = []
    deadline = now_dt + timedelta(minutes=PREPARE_LOOKAHEAD_MIN)
    for row in rows:
        pid = int(row["id"])
        # 自动重试用完/被判定不可自动重试的帖子不再被选中，避免告警说“不再重试”下一轮又跑
        try:
            exhausted = str(dbmod.get_setting(conn, _prepare_exhausted_key(pid), "") or "").strip()
        except Exception:  # noqa: BLE001
            exhausted = ""
        if exhausted:
            continue
        target = parse_datetime(_row_get(row, "target_at"), tz_name)
        if target is None:
            continue
        if target <= deadline:
            candidates.append((target, pid, row))
    if not candidates:
        return None
    candidates.sort(key=lambda x: (x[0], x[1]))
    return candidates[0][2]


def _select_publish_posts(conn: sqlite3.Connection, config: Config, now_dt: datetime) -> List[sqlite3.Row]:
    tz_name = getattr(config, "tz", None)
    rows = conn.execute(
        "SELECT * FROM posts WHERE status = 'ready' ORDER BY id ASC"
    ).fetchall()
    due: List[Tuple[datetime, int, sqlite3.Row]] = []
    for row in rows:
        # 长文待人工审核（approval_status=pending）：不在自动发布循环里处理，
        # 由 TG 审核按钮「通过并发布」走 orbit article 通道。
        if (
            str(_row_get(row, "post_kind") or "short").strip().lower() == "long"
            and str(_row_get(row, "approval_status") or "").strip().lower() == "pending"
        ):
            continue
        target = parse_datetime(_row_get(row, "target_at"), tz_name)
        if target is None:
            continue
        if target <= now_dt:
            due.append((target, int(row["id"]), row))
    due.sort(key=lambda x: (x[0], x[1]))
    return [r for _t, _id, r in due]


def _digest_due(conn: sqlite3.Connection, config: Config, now_dt: datetime) -> Tuple[bool, str]:
    minute_of_day = now_dt.hour * 60 + now_dt.minute
    if minute_of_day < DIGEST_AFTER_MIN:
        return False, "before_22:15"
    today = now_dt.strftime("%Y-%m-%d")
    last = _last_run(conn, "digest")
    if last is not None:
        try:
            last_local = last.astimezone(get_tz(getattr(config, "tz", None)))
        except Exception:  # noqa: BLE001
            last_local = last
        if last_local.strftime("%Y-%m-%d") == today:
            return False, "already_ran_today"
    return True, "due"


def _traffic_due(conn: sqlite3.Connection, config: Config, now_dt: datetime) -> Tuple[bool, str]:
    """每日流量晚报：每天 22:30 后一次（发 TG）。"""
    minute_of_day = now_dt.hour * 60 + now_dt.minute
    if minute_of_day < TRAFFIC_REPORT_AFTER_MIN:
        return False, "before_22:30"
    today = now_dt.strftime("%Y-%m-%d")
    last = _last_run(conn, "traffic")
    if last is not None:
        try:
            last_local = last.astimezone(get_tz(getattr(config, "tz", None)))
        except Exception:  # noqa: BLE001
            last_local = last
        if last_local.strftime("%Y-%m-%d") == today:
            return False, "already_ran_today"
    return True, "due"


def _comments_sync_due(conn: sqlite3.Connection, config: Config, now_dt: datetime) -> Tuple[bool, str]:
    """是否有已发帖到达评论扫描档位（10m/20m/1h/2h/5h/8h/24h）且尚未同步。"""
    tz_name = getattr(config, "tz", None)
    try:
        rows = conn.execute(
            "SELECT content_id, actual_at, post_date, created_at FROM posts "
            "WHERE status = 'published' AND content_id IS NOT NULL AND TRIM(content_id) != ''"
        ).fetchall()
    except Exception:  # noqa: BLE001
        rows = []
    for row in rows:
        content_id = str(_row_get(row, "content_id") or "")
        if not content_id:
            continue
        published_at = (
            _row_get(row, "actual_at") or _row_get(row, "post_date") or _row_get(row, "created_at")
        )
        existing = dbmod.get_comment_sync_labels(conn, content_id)
        label = metrics_mod.pick_due_comment_sync_label(
            published_at, now_dt, existing, tz_name=tz_name
        )
        if label:
            return True, f"due:{content_id}:{label}"
    return False, "not_due"


def _morning_due(conn: sqlite3.Connection, config: Config, now_dt: datetime) -> Tuple[bool, str]:
    """每日 08:00 后推送一次今日安排（仅 TG 已配置时）。"""
    if not _tg_configured(config):
        return False, "telegram_not_configured"
    minute_of_day = now_dt.hour * 60 + now_dt.minute
    if minute_of_day < MORNING_REPORT_AFTER_MIN:
        return False, "before_08:00"
    today = now_dt.strftime("%Y-%m-%d")
    last = _last_run(conn, "morning")
    if last is not None:
        try:
            last_local = last.astimezone(get_tz(getattr(config, "tz", None)))
        except Exception:  # noqa: BLE001
            last_local = last
        if last_local.strftime("%Y-%m-%d") == today:
            return False, "already_ran_today"
    return True, "due"


def _tg_configured(config: Config) -> bool:
    return bool(
        str(getattr(config, "tg_bot_token", "") or "").strip()
        and str(getattr(config, "tg_chat_id", "") or "").strip()
    )


# ---------------------------------------------------------------------------
# 默认 step 实现（可被注入替换）
# ---------------------------------------------------------------------------

def default_health_step(conn: sqlite3.Connection, config: Config, **ctx: Any) -> Dict[str, Any]:
    return health_mod.run_health(
        conn, config,
        api_client=ctx.get("api_client"),
        whoami_runner=ctx.get("whoami_runner"),
    )


def default_collect_step(conn: sqlite3.Connection, config: Config, **ctx: Any) -> Dict[str, Any]:
    return collect_mod.collect_all(
        conn, config,
        with_search=bool(ctx.get("with_search", False)),
        api_client=ctx.get("api_client"),
        now=ctx.get("now"),
    )


def default_metrics_step(conn: sqlite3.Connection, config: Config, **ctx: Any) -> Dict[str, Any]:
    return metrics_mod.run_metrics(
        conn, config,
        api_client=ctx.get("api_client"),
        now=ctx.get("now"),
        include_comments=False,  # 评论改由 comments_sync 按独立档位抓取
    )


def default_comment_sync_step(conn: sqlite3.Connection, config: Config, **ctx: Any) -> Dict[str, Any]:
    return metrics_mod.run_comment_sync(
        conn, config,
        api_client=ctx.get("api_client"),
        now=ctx.get("now"),
        limit=20,
    )


def default_plan_step(conn: sqlite3.Connection, config: Config, **ctx: Any) -> Dict[str, Any]:
    llm = ctx.get("llm")
    if llm is None:
        return {"status": "skipped", "reason": "no_llm", "created": 0}
    return pipeline_mod.plan_day(
        conn, config, llm, post_date=ctx.get("post_date"), force=False,
    )


def default_prepare_step(conn: sqlite3.Connection, config: Config, **ctx: Any) -> Dict[str, Any]:
    llm = ctx.get("llm")
    post_id = ctx.get("post_id")
    if llm is None:
        return {"status": "skipped", "reason": "no_llm", "post_id": post_id}
    if post_id is None:
        return {"status": "skipped", "reason": "no_post", "post_id": None}
    res = pipeline_mod.run_prepare(
        conn, config, llm, int(post_id),
        market_fetcher=ctx.get("market_fetcher"),
        api_client=ctx.get("api_client"),
    )
    # 长文（post_kind=long）：prepare 通过后停在「待审核」，推 TG 全文 + 通过/不发/改短帖按钮；
    # 不点按钮就不会发（发布循环也会跳过 pending 长文）。
    if (
        isinstance(res, Mapping)
        and res.get("status") == "ok"
        and str(res.get("approval_status") or "") == "pending"
    ):
        try:
            notify = tg_bot_mod.send_long_review_notification(conn, config, res.get("post_id") or post_id)
        except Exception as e:  # noqa: BLE001
            notify = {"status": "error", "error": f"{type(e).__name__}: {e}"}
        res = dict(res)
        res["review_notification"] = notify
        # 审核消息推送失败兜底：走普通告警提醒去 /today → 查看正文（详情里有同样的审核按钮）
        if isinstance(notify, Mapping) and notify.get("status") == "error":
            try:
                pid_val = int(res.get("post_id") or post_id)
                dbmod.enqueue_alert(
                    conn,
                    f"long_review_notify_failed:{pid_val}",
                    level="warn",
                    title=f"长文待审核（TG 审核消息未送达）：post #{pid_val}",
                    body=(
                        f"长文 #{pid_val} 已写好并停在待审核，但审核消息推送失败："
                        f"{notify.get('error')}。请发 /today → 查看正文 → 点「通过并发布 / 不发」。"
                    ),
                    channel="telegram",
                    now=ctx.get("now") or None,
                )
            except Exception:  # noqa: BLE001
                pass
    return res


def default_publish_step(conn: sqlite3.Connection, config: Config, **ctx: Any) -> Dict[str, Any]:
    post_id = ctx.get("post_id")
    if post_id is None:
        return {"status": "skipped", "reason": "no_post", "post_id": None}
    return publisher_mod.publish_post(
        conn,
        config,
        int(post_id),
        force_publish=False,
        runner=ctx.get("runner"),
        api_client=ctx.get("api_client"),
        health_checker=ctx.get("health_checker"),
        readback_delay_sec=float(ctx.get("readback_delay_sec", 12.0) or 0.0),
        now=ctx.get("now"),
    )


def default_replies_step(conn: sqlite3.Connection, config: Config, **ctx: Any) -> Dict[str, Any]:
    llm = ctx.get("llm")
    classify_res = replies_mod.classify_and_queue_comments(
        conn, config, llm, limit=20, now=ctx.get("now"),
    )
    execute_res = replies_mod.execute_due_replies(
        conn, config,
        dry_run=bool(ctx.get("dry_run", False)),
        runner=ctx.get("runner"),
        limit=5,
        now=ctx.get("now"),
        api_client=ctx.get("api_client"),
    )
    statuses = [classify_res.get("status"), execute_res.get("status")]
    if "error" in statuses:
        status = "error"
    elif "warn" in statuses:
        status = "warn"
    else:
        status = "ok"
    return {"status": status, "classify": classify_res, "execute": execute_res}


def default_digest_step(conn: sqlite3.Connection, config: Config, **ctx: Any) -> Dict[str, Any]:
    return digest_mod.build_digest(
        conn, config, ctx.get("llm"),
        days=7, notify=True, now=ctx.get("now"),
    )


def default_traffic_step(conn: sqlite3.Connection, config: Config, **ctx: Any) -> Dict[str, Any]:
    """每日 22:30 流量晚报：汇总当天已发帖子的实时流量并写入 TG 告警队列。"""
    return traffic_mod.build_daily_traffic(
        conn, config,
        now=ctx.get("now"),
        api_client=ctx.get("api_client"),
        notify=True,
    )


def default_morning_step(conn: sqlite3.Connection, config: Config, **ctx: Any) -> Dict[str, Any]:
    """每日 08:00 早报：推送今日排期/已发布 + 主动巡检登录态（失效单独告警）。

    未登录时 Chrome 保留打开并进入等待登录状态（由 `_poll_login_wait` 每 tick 轮询）。
    """
    if not _tg_configured(config):
        return {"status": "skipped", "reason": "telegram_not_configured"}
    now_dt = ctx.get("now_dt")
    now_s = ctx.get("now") or _iso(_now_dt(now_dt, config), config)
    if isinstance(now_dt, datetime):
        today = now_dt.strftime("%Y-%m-%d")
    else:
        today = str(ctx.get("date") or now_s[:10])
    try:
        report = tg_bot_mod.build_today_report(
            conn, config, now_dt=now_dt if isinstance(now_dt, datetime) else None
        )
    except Exception as e:  # noqa: BLE001
        report = f"今日安排读取失败：{type(e).__name__}: {e}"

    probe = health_mod.probe_login_state(
        conn, config,
        chrome_checker=ctx.get("chrome_checker"),
        chrome_starter=ctx.get("chrome_starter"),
        chrome_stopper=ctx.get("chrome_stopper"),
        login_checker=ctx.get("login_checker"),
        now=now_s,
        source="morning",
    )
    login_ok = probe.get("login_ok")
    detail = str(probe.get("detail") or "")[:200]
    chrome_kept = bool(probe.get("chrome_kept"))
    keep_hint = (
        "Chrome 已保留打开，请到任务栏点开自动化 Chrome 窗口，在 okx.com 登录；"
        "登录成功后会自动检测并补发通知。"
    )
    if login_ok is True:
        login_line = "登录态：✅ 正常"
    elif probe.get("chrome_ok") is False:
        login_line = f"登录态：⚠️ 未能检测（{detail}）"
    else:
        login_line = (
            f"登录态：❌ 失效/未登录（{detail}）\n"
            + (keep_hint if chrome_kept else "请到 Agent Chrome 重新登录 OKX，否则发帖/自动发布会被拦截。")
        )
    body = report + "\n\n" + login_line
    alert_id = dbmod.enqueue_alert(
        conn, f"morning_report:{today}", level="info",
        title=f"今日发帖安排 {today}", body=body, channel="telegram", now=now_s,
    )
    login_alert_id = None
    if login_ok is not True:
        chrome_issue = probe.get("chrome_ok") is False
        login_alert_body = detail or "登录态检查未通过"
        if chrome_kept:
            login_alert_body = f"{login_alert_body}\n{keep_hint}"
        login_alert_id = dbmod.enqueue_alert(
            conn, f"login_probe_failed:{today}",
            level="warn" if chrome_issue else "error",
            title=("登录态巡检未完成：Agent Chrome 不可用" if chrome_issue
                   else "OKX 登录态失效：请重新登录 Agent Chrome"),
            body=login_alert_body,
            channel="telegram", now=now_s,
        )
    return {
        "status": "ok",
        "date": today,
        "alert_id": alert_id,
        "login_ok": login_ok,
        "login_alert_id": login_alert_id,
        "probe_status": probe.get("status"),
        "chrome_kept": chrome_kept,
        "login_wait": probe.get("login_wait"),
    }


def _poll_login_wait(
    conn: sqlite3.Connection,
    config: Config,
    now_dt: datetime,
    *,
    chrome_checker: Optional[Callable[..., Any]] = None,
    chrome_stopper: Optional[Callable[..., Any]] = None,
    login_checker: Optional[Callable[..., Any]] = None,
    whoami_runner: Optional[Callable[..., Any]] = None,
) -> Optional[Dict[str, Any]]:
    """「等待登录」状态的跨 tick 轮询（详见 health.LOGIN_WAIT_KEY 说明）。

    - 没有等待状态 → 返回 None；
    - 等待中：Chrome 在 且 未超时 且 仍未登录 → 保持窗口打开，不重复告警（status=waiting）；
    - 登录成功 → 清状态、关闭我们启动的 Chrome、发恢复通知（status=recovered）；
    - 超时 / Chrome 被关 → 清状态、关闭我们启动的 Chrome、发告警（status=timeout / chrome_closed）。
    只在发现状态变化（recovered / timeout / chrome_closed）时写 system_health。
    """
    state = health_mod.get_login_wait(conn)
    if not state:
        return None
    now_s = _iso(now_dt, config)
    since = str(state.get("since") or "")
    source = str(state.get("source") or "")
    started_by_us = bool(state.get("started_by_us"))
    deadline_raw = str(state.get("deadline") or "")
    deadline = parse_datetime(deadline_raw)

    def _stop_own_chrome() -> None:
        if not started_by_us:
            return
        try:
            capture_mod.stop_chrome(config, chrome_stopper=chrome_stopper)
        except Exception:  # noqa: BLE001
            pass

    def _finish(status: str, *, level: str, title: str, body: str, dedupe: str,
                health_status: str) -> Dict[str, Any]:
        # 先清等待状态再关 Chrome：等待状态会挡住 stop_chrome
        health_mod.clear_login_wait(conn)
        _stop_own_chrome()
        alert_id = None
        try:
            alert_id = dbmod.enqueue_alert(
                conn, f"{dedupe}:{since}", level=level, title=title, body=body,
                channel="telegram", now=now_s,
            )
        except Exception:  # noqa: BLE001
            alert_id = None
        try:
            dbmod.record_health(
                conn, "orbit_login_wait", health_status, body[:300],
                raw={"status": status, "since": since, "source": source,
                     "deadline": deadline_raw},
                checked_at=now_s,
            )
        except Exception:  # noqa: BLE001
            pass
        return {
            "status": status,
            "since": since,
            "deadline": deadline_raw,
            "source": source,
            "detail": body,
            "alert_id": alert_id,
        }

    # 1) Chrome 还在吗？（用户可能自己把窗口关了）
    checker = chrome_checker or capture_mod.default_chrome_checker
    chrome_running = False
    try:
        chrome_running = bool(capture_mod._call_hook(checker, config))
    except Exception:  # noqa: BLE001
        chrome_running = False
    if not chrome_running:
        return _finish(
            "chrome_closed",
            level="warn",
            title="等待登录中断：Agent Chrome 已关闭",
            body=(
                "等待登录期间自动化 Chrome 已退出/被关闭，已停止等待登录。"
                "如需登录，请在 TG 中点「启动 Chrome 并恢复登录」。"
            ),
            dedupe="login_wait_chrome_closed",
            health_status="warn",
        )

    # 2) 超时了吗？（没登录一直挂着不能无限等）
    if deadline is None or now_dt >= deadline:
        timeout_min = health_mod.login_wait_timeout_min(conn)
        return _finish(
            "timeout",
            level="warn",
            title="等待登录超时：已关闭 Agent Chrome",
            body=(
                f"等待登录已超过 {timeout_min} 分钟仍未检测到登录成功（自 {since} 起等待），"
                "已关闭自动化 Chrome。需要登录请在 TG 中点「启动 Chrome 并恢复登录」。"
            ),
            dedupe="login_wait_timeout",
            health_status="warn",
        )

    # 3) 登录成功了吗？
    try:
        if login_checker is not None:
            res = capture_mod._call_hook(login_checker, config)
        else:
            res = health_mod.check_login(config, runner=whoami_runner)
    except Exception as e:  # noqa: BLE001
        res = {"status": "error", "detail": f"登录态检查异常：{type(e).__name__}: {e}", "raw": {}}
    verdict = health_mod.login_probe_verdict(res)
    if verdict["login_ok"]:
        return _finish(
            "recovered",
            level="info",
            title="OKX 登录已恢复",
            body=(
                f"已检测到登录成功：{verdict['detail']}。"
                "自动化 Chrome 已关闭，后续任务照常调度。"
            ),
            dedupe="login_wait_recovered",
            health_status="ok",
        )
    # 4) 仍在等待：保持窗口打开，不重复告警
    return {
        "status": "waiting",
        "since": since,
        "deadline": deadline_raw,
        "source": source,
        "detail": verdict["detail"],
        "alert_id": None,
    }


def default_tg_step(conn: sqlite3.Connection, config: Config, **ctx: Any) -> Dict[str, Any]:
    if not _tg_configured(config):
        return {"status": "skipped", "reason": "telegram_not_configured"}
    try:
        flush_res = notify_tg_mod.flush_alerts(conn, config)
    except Exception as e:  # noqa: BLE001
        flush_res = {"status": "error", "error": f"{type(e).__name__}: {e}"}
        logger.warning("TG flush_alerts 异常：%s", e)
    out: Dict[str, Any] = {"status": "ok", "flush": flush_res}
    if str(getattr(config, "tg_bot_enabled", "0") or "0").strip() == "1":
        short_cfg = config
        try:
            current_poll = int(getattr(config, "tg_poll_timeout_sec", 2) or 2)
            short_cfg = replace(config, tg_poll_timeout_sec=max(1, min(current_poll, 2)))
        except Exception:  # noqa: BLE001
            short_cfg = config
        try:
            bot_res = tg_bot_mod.run_once(
                conn, short_cfg, llm=ctx.get("llm"), runner=ctx.get("runner")
            )
        except Exception as e:  # noqa: BLE001
            bot_res = {"status": "error", "error": f"{type(e).__name__}: {e}"}
        out["bot"] = bot_res
        if isinstance(bot_res, Mapping) and bot_res.get("status") == "error":
            out["status"] = "warn"
    if isinstance(flush_res, Mapping) and flush_res.get("status") == "error":
        out["status"] = "error"
    return out


_DEFAULT_STEPS: Dict[str, Callable[..., Any]] = {
    "health": default_health_step,
    "collect": default_collect_step,
    "metrics": default_metrics_step,
    "comments_sync": default_comment_sync_step,
    "plan": default_plan_step,
    "morning": default_morning_step,
    "prepare": default_prepare_step,
    "publish": default_publish_step,
    "replies": default_replies_step,
    "digest": default_digest_step,
    "traffic": default_traffic_step,
    "tg": default_tg_step,
}


# ---------------------------------------------------------------------------
# 注入 step 调用适配
# ---------------------------------------------------------------------------

def _call_step(fn: Callable[..., Any], conn: sqlite3.Connection, config: Config,
               extras: Mapping[str, Any]) -> Any:
    """调用注入的 step 函数：兼容 (conn, config, **ctx) / (conn, config) / () 等写法。"""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return fn(conn, config)
    params = list(sig.parameters.values())
    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params)
    has_var_pos = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params)
    positional = [
        p for p in params
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    if has_var_pos or len(positional) >= 2:
        args: List[Any] = [conn, config]
    elif len(positional) == 1:
        args = [conn]
    else:
        args = []
    consumed = {p.name for p in positional[:len(args)]}
    kwargs: Dict[str, Any] = {}
    for key, value in extras.items():
        if key in consumed:
            continue
        if has_var_kw or key in sig.parameters:
            kwargs[key] = value
    return fn(*args, **kwargs)


def _resolve_custom_steps(
    steps: Optional[Mapping[str, Callable[..., Any]]],
    explicit: Mapping[str, Optional[Callable[..., Any]]],
    aliases: Mapping[str, Callable[..., Any]],
) -> Dict[str, Callable[..., Any]]:
    custom: Dict[str, Callable[..., Any]] = {}
    if steps:
        for key, val in steps.items():
            if str(key) in _DEFAULT_STEPS and callable(val):
                custom[str(key)] = val
    for task, fn in explicit.items():
        if callable(fn):
            custom[task] = fn
    for raw_key, fn in aliases.items():
        if not callable(fn):
            continue
        base = str(raw_key)
        if base.startswith("run_"):
            base = base[4:]
        if base.endswith("_fn"):
            base = base[:-3]
        elif base.endswith("_step"):
            base = base[:-5]
        elif base.endswith("_runner"):
            base = base[:-7]
        if base in _DEFAULT_STEPS:
            custom.setdefault(base, fn)
    return custom


# ---------------------------------------------------------------------------
# prepare 失败告警 / 受控重试
# ---------------------------------------------------------------------------

PREPARE_RETRY_MAX = 1
PREPARE_RETRY_MIN_LEFT_MIN = 10
PREPARE_RETRY_EXHAUSTED_PREFIX = "prepare_retry_exhausted:"


def _prepare_exhausted_key(pid: Any) -> str:
    return f"{PREPARE_RETRY_EXHAUSTED_PREFIX}{int(pid)}"


def _prepare_failure_reason(res: Mapping[str, Any]) -> str:
    """提取 prepare 失败的关键原因（post_id/status/错误/issues/截图失败）。"""
    parts: List[str] = []
    if res.get("error"):
        parts.append(str(res.get("error"))[:200])
    errors = res.get("errors") or []
    if isinstance(errors, list) and errors:
        parts.append("；".join(str(x)[:120] for x in errors[:3]))
    issues = res.get("issues") or []
    if isinstance(issues, list) and issues:
        brief = []
        for it in issues[:3]:
            if isinstance(it, Mapping):
                brief.append(f"[{it.get('type') or 'issue'}] {str(it.get('problem') or '')[:100]}")
        if brief:
            parts.append("审稿问题：" + "；".join(brief))
    warnings = res.get("warnings") or []
    if isinstance(warnings, list):
        cap_warn = [str(w) for w in warnings if "截图" in str(w)]
        if cap_warn:
            parts.append(cap_warn[0][:200])
    return "；".join(p for p in parts if p) or "未知原因"


def _handle_prepare_failure(
    conn: sqlite3.Connection,
    config: Config,
    now_dt: datetime,
    now_s: str,
    res: Mapping[str, Any],
    extra_ctx: Optional[Mapping[str, Any]],
) -> Dict[str, Any]:
    """prepare 返回 warn/blocked/error 或截图失败时推一条简洁 TG 告警，并对瞬时 error 受控重试 1 次。"""
    tz_name = getattr(config, "tz", None)
    post_id = res.get("post_id")
    if post_id is None and extra_ctx:
        post_id = extra_ctx.get("post_id")
    step_status = str(res.get("status") or "").strip().lower()
    steps = res.get("steps") if isinstance(res.get("steps"), Mapping) else {}
    capture_info = steps.get("capture") if isinstance(steps, Mapping) else None
    cap_failed = bool(res.get("capture_failed"))
    if isinstance(capture_info, Mapping) and capture_info.get("ok") is False:
        cap_failed = True
    if not cap_failed:
        warnings = res.get("warnings") or []
        if isinstance(warnings, list) and any("自动截图失败" in str(w) for w in warnings):
            cap_failed = True

    prep_failed = step_status in ("warn", "blocked", "error")
    if not (prep_failed or cap_failed):
        return {"alert": False, "retried": False}

    post_status = res.get("post_status") or res.get("failed_step") or step_status
    reason = _prepare_failure_reason(res) if prep_failed else "自动截图失败"
    retried = False
    retry_note = ""
    if step_status == "error" and post_id not in (None, ""):
        try:
            pid = int(post_id)
            row = conn.execute(
                "SELECT status, target_at FROM posts WHERE id = ?", (pid,)
            ).fetchone()
            target_dt = parse_datetime(_row_get(row, "target_at"), tz_name) if row is not None else None
            minutes_left = (
                (target_dt - now_dt).total_seconds() / 60.0 if target_dt is not None else 0.0
            )
            retry_key = f"prepare_retry_count:{pid}"
            exhausted_key = _prepare_exhausted_key(pid)
            try:
                retry_count = int(str(dbmod.get_setting(conn, retry_key, "0") or "0").strip() or 0)
            except (TypeError, ValueError):
                retry_count = 0
            status_now = str(_row_get(row, "status") or "") if row is not None else ""
            # status_now 为 planned 时也必须计入重试次数：否则 prepare 早期报错（状态还没变）
            # 会每 2 分钟被反复选中，且告警说“不再自动重试”却下一轮又跑。
            can_retry = (
                minutes_left > PREPARE_RETRY_MIN_LEFT_MIN
                and retry_count < PREPARE_RETRY_MAX
                and status_now in ("planned", "outlined", "drafted")
            )
            if can_retry:
                dbmod.set_setting(conn, retry_key, str(retry_count + 1))
                dbmod.set_setting(conn, exhausted_key, "")
                if status_now != "planned":
                    conn.execute(
                        "UPDATE posts SET status = 'planned', updated_at = ? WHERE id = ?",
                        (now_s, pid),
                    )
                    conn.commit()
                    retry_note = "\n已重置为 planned，下次 tick 自动重试 1 次（仅 1 次，避免烧额度）。"
                else:
                    retry_note = "\n下次 tick 自动重试 1 次（仅 1 次，避免烧额度）。"
                retried = True
            elif retry_count >= PREPARE_RETRY_MAX:
                # 标记“自动重试已用尽”：_select_prepare_post 不再选中，与告警文案保持一致。
                dbmod.set_setting(conn, exhausted_key, now_s)
                retry_note = "\n该帖已用过 1 次自动重试，不再自动重试（可手动 reset 后重跑）。"
            else:
                if status_now == "planned":
                    # 距 target_at 不足 10 分钟等不可自动重试情形：同样停止自动选中
                    dbmod.set_setting(conn, exhausted_key, now_s)
                retry_note = "\n距 target_at 不足 10 分钟或状态不可自动重试，请人工处理。"
        except Exception:  # noqa: BLE001
            retried = False

    level = "error" if step_status == "error" else "warn"
    title_kind = "自动截图失败" if (cap_failed and not prep_failed) else f"prepare 未通过（{step_status or 'warn'}）"
    title = f"post #{post_id if post_id is not None else '?'} {title_kind}"
    body = (
        f"post_id={post_id if post_id is not None else '-'}\n"
        f"状态：{post_status}\n"
        f"原因：{reason[:400]}\n"
        f"当前时间：{now_s}"
        + retry_note
        + f"\n可手动查看/重跑：python -m automation prepare {post_id if post_id is not None else '<post_id>'}"
    )
    try:
        dbmod.enqueue_alert(
            conn,
            f"prepare_failed:{post_id}:{step_status}:{now_s[:13]}",
            level=level,
            title=title,
            body=body,
            channel="telegram",
            cooldown_sec=300,
            now=now_s,
        )
    except Exception as e:  # noqa: BLE001
        logger.warning("写入 prepare 失败告警异常：%s", e)
    return {"alert": True, "retried": retried}


# ---------------------------------------------------------------------------
# tick
# ---------------------------------------------------------------------------

def _call_capture_fn(
    fn: Callable[..., Any],
    conn: sqlite3.Connection,
    config: Config,
    post_id: int,
    now_s: str,
    *,
    keep_chrome: bool = False,
    market_fetcher: Optional[Callable[..., Any]] = None,
) -> Any:
    """调用截图回调：兼容 capture_for_post / (conn, config, **ctx) / (post_id) 等写法。"""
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
        pname = positional[0].name
        if pname in ("post_id", "pid", "id"):
            args = [int(post_id)]
        else:
            args = [conn]
    else:
        args = []
    consumed = {p.name for p in positional[: len(args)]}
    kwargs: Dict[str, Any] = {}
    extras = {"post_id": int(post_id), "now": now_s, "keep_chrome": bool(keep_chrome)}
    if market_fetcher is not None:
        extras["market_fetcher"] = market_fetcher
    for key, value in extras.items():
        if key in consumed:
            continue
        if has_var_kw or key in params:
            kwargs[key] = value
    return fn(*args, **kwargs)


def tick(
    conn: sqlite3.Connection,
    config: Config,
    *,
    dry_run: bool = False,
    now: Any = None,
    llm: Any = None,
    api_client: Any = None,
    health_checker: Any = None,
    runner: Optional[Callable[..., Any]] = None,
    whoami_runner: Optional[Callable[..., Any]] = None,
    market_fetcher: Optional[Callable[..., Any]] = None,
    chrome_checker: Optional[Callable[..., Any]] = None,
    chrome_starter: Optional[Callable[..., Any]] = None,
    chrome_stopper: Optional[Callable[..., Any]] = None,
    login_checker: Optional[Callable[..., Any]] = None,
    readback_delay_sec: float = 12.0,
    with_search: bool = False,
    lease_sec: int = DEFAULT_LEASE_SEC,
    steps: Optional[Mapping[str, Callable[..., Any]]] = None,
    health_fn: Optional[Callable[..., Any]] = None,
    collect_fn: Optional[Callable[..., Any]] = None,
    metrics_fn: Optional[Callable[..., Any]] = None,
    comments_sync_fn: Optional[Callable[..., Any]] = None,
    plan_fn: Optional[Callable[..., Any]] = None,
    morning_fn: Optional[Callable[..., Any]] = None,
    prepare_fn: Optional[Callable[..., Any]] = None,
    publish_fn: Optional[Callable[..., Any]] = None,
    capture_fn: Optional[Callable[..., Any]] = None,
    replies_fn: Optional[Callable[..., Any]] = None,
    digest_fn: Optional[Callable[..., Any]] = None,
    traffic_fn: Optional[Callable[..., Any]] = None,
    tg_fn: Optional[Callable[..., Any]] = None,
    **step_aliases: Any,
) -> Dict[str, Any]:
    """运行一次调度心跳。返回 {status, now, dry_run, executed, due, results, skipped, errors, heartbeat_id}。"""
    try:
        setup_file_logging(config, "automation")
    except Exception:  # noqa: BLE001
        pass
    now_dt = _now_dt(now, config)
    now_s = _iso(now_dt, config)
    tz_name = getattr(config, "tz", None)
    logger.info("tick 开始：now=%s dry_run=%s lease=%ss", now_s, bool(dry_run), lease_sec)

    # 1) 租约锁
    acquired, lock_until, prev_lock = _acquire_lock(conn, now_dt, lease_sec, now_s, tz_name)
    if not acquired:
        logger.info("tick 跳过：scheduler_locked（lock_until=%s）", lock_until or "-")
        heartbeat_id = None
        try:
            heartbeat_id = dbmod.record_health(
                conn,
                HEARTBEAT_CHECK,
                "ok",
                f"tick 跳过：scheduler_locked（lock_until={lock_until or '-'}）",
                raw={
                    "now": now_s,
                    "dry_run": bool(dry_run),
                    "due": [],
                    "executed": [],
                    "skipped": {"scheduler": "scheduler_locked"},
                    "errors": [],
                },
                checked_at=now_s,
            )
        except Exception:  # noqa: BLE001
            heartbeat_id = None
        return {
            "status": "skipped",
            "reason": "scheduler_locked",
            "now": now_s,
            "dry_run": bool(dry_run),
            "lock_until": lock_until,
            "executed": [],
            "due": [],
            "results": {},
            "skipped": {"scheduler": "scheduler_locked"},
            "errors": [],
            "heartbeat_id": heartbeat_id,
        }

    custom = _resolve_custom_steps(
        steps,
        {
            "health": health_fn, "collect": collect_fn, "metrics": metrics_fn,
            "comments_sync": comments_sync_fn,
            "plan": plan_fn, "morning": morning_fn, "prepare": prepare_fn,
            "publish": publish_fn, "replies": replies_fn, "digest": digest_fn,
            "traffic": traffic_fn,
            "tg": tg_fn,
        },
        step_aliases,
    )

    today = now_dt.strftime("%Y-%m-%d")
    base_extras: Dict[str, Any] = {
        "now": now_s,
        "now_dt": now_dt,
        "date": today,
        "post_date": today,
        "dry_run": bool(dry_run),
        "llm": llm,
        "api_client": api_client,
        "health_checker": health_checker,
        "runner": runner,
        "whoami_runner": whoami_runner,
        "market_fetcher": market_fetcher,
        "chrome_checker": chrome_checker,
        "chrome_starter": chrome_starter,
        "chrome_stopper": chrome_stopper,
        "login_checker": login_checker,
        "readback_delay_sec": readback_delay_sec,
        "with_search": with_search,
    }

    executed: List[str] = []
    due: List[str] = []
    results: Dict[str, Any] = {}
    skipped: Dict[str, str] = {}
    errors: List[str] = []
    heartbeat_id: Optional[int] = None

    def _renew_lease() -> None:
        """长 tick 中每个任务结束后续租，避免 prepare 800s+ 后租约到期被并发抢占。"""
        try:
            base_dt = _wall_now(config) if now is None else now_dt
            _renew_lock(conn, config, lease_sec, base_dt)
        except Exception:  # noqa: BLE001
            pass

    def _fresh_now_values() -> Tuple[datetime, str]:
        """发布/截图前重新取当前时间，不沿用 tick 入口的 now_s（长 prepare 后可能偏差 10+ 分钟）。"""
        fresh_dt = _wall_now(config) if now is None else now_dt
        return fresh_dt, _iso(fresh_dt, config)

    def _decide_and_run(task: str, extra_ctx: Optional[Dict[str, Any]] = None) -> None:
        nonlocal heartbeat_id
        fn = custom.get(task) or _DEFAULT_STEPS[task]
        extras = dict(base_extras)
        if extra_ctx:
            extras.update(extra_ctx)
        if dry_run:
            return
        executed.append(task)
        task_started = time.monotonic()
        logger.info("任务开始：%s", task)
        try:
            res = _call_step(fn, conn, config, extras)
        except Exception as e:  # noqa: BLE001
            res = {"status": "error", "error": f"{type(e).__name__}: {e}"}
            errors.append(f"{task}: {type(e).__name__}: {e}")
            logger.warning("调度任务 %s 异常：%s", task, e)
        if not isinstance(res, dict):
            res = {"status": "ok", "result": res}
        results[task] = res
        step_status = str(res.get("status") or "").strip().lower()
        logger.info(
            "任务结束：%s status=%s 耗时=%.1fs",
            task, step_status or "-", time.monotonic() - task_started,
        )
        _renew_lease()
        if task == "prepare":
            try:
                _handle_prepare_failure(
                    conn, config, now_dt, now_s, res, extra_ctx,
                )
            except Exception as e:  # noqa: BLE001
                logger.warning("处理 prepare 失败告警异常：%s", e)
            if step_status == "ok":
                try:
                    pid_val = res.get("post_id")
                    if pid_val is None and extra_ctx:
                        pid_val = extra_ctx.get("post_id")
                    if pid_val is not None:
                        dbmod.set_setting(conn, f"prepare_retry_count:{int(pid_val)}", "0")
                        dbmod.set_setting(conn, _prepare_exhausted_key(pid_val), "")
                except Exception:  # noqa: BLE001
                    pass
        try:
            if task == "plan" and step_status == "error":
                # 排期失败（常见：LLM 网关没起来/网络抖动）：不写 last_run_plan，
                # 冷却 PLAN_RETRY_COOLDOWN_SEC 后自动重试，并推 TG 告警让用户知道。
                dbmod.set_setting(conn, "last_plan_error_at", now_s)
                err_msg = str(res.get("error") or res.get("error_text") or "未知错误")
                dbmod.enqueue_alert(
                    conn,
                    f"plan_failed:{today}",
                    level="warn",
                    title=f"今日排期失败 {today}",
                    body=(
                        f"自动排期（plan）失败：{err_msg[:300]}\n"
                        f"将在约 {PLAN_RETRY_COOLDOWN_SEC // 60} 分钟后自动重试；"
                        "重试成功前今日不会自动写稿/发帖。"
                    ),
                    channel="telegram",
                    cooldown_sec=PLAN_RETRY_COOLDOWN_SEC,
                    now=now_s,
                )
            elif task == "collect" and step_status == "error":
                # collect 失败（代理/网络抖动）：不写 last_run_collect，不占满 90 分钟周期；
                # 记录失败时刻，冷却 COLLECT_RETRY_COOLDOWN_SEC 后自动重试。
                dbmod.set_setting(conn, "last_collect_error_at", now_s)
                err_msg = str(res.get("error") or res.get("errors") or "未知错误")
                logger.warning("collect 失败（%d 分钟后重试）：%s", COLLECT_RETRY_COOLDOWN_SEC // 60, err_msg[:300])
            else:
                dbmod.set_setting(conn, f"last_run_{task}", now_s)
                if task == "collect":
                    dbmod.set_setting(conn, "last_collect_error_at", "")
        except Exception:  # noqa: BLE001
            pass

    try:
        # --- 等待登录轮询（未登录时保留 Chrome；每个 tick 检查一次） ----------
        if not dry_run:
            try:
                poll = _poll_login_wait(
                    conn, config, now_dt,
                    chrome_checker=chrome_checker,
                    chrome_stopper=chrome_stopper,
                    login_checker=login_checker,
                    whoami_runner=whoami_runner,
                )
            except Exception as e:  # noqa: BLE001
                logger.warning("等待登录轮询异常：%s", e)
                poll = None
            if poll is not None:
                results["login_wait"] = poll
                logger.info(
                    "等待登录轮询：status=%s since=%s", poll.get("status"), poll.get("since"),
                )

        # --- 定时区间任务 --------------------------------------------------
        for task in ("health", "collect", "metrics"):
            if task == "collect":
                is_due, reason = _collect_due(conn, now_dt)
            else:
                is_due, reason = _interval_due(conn, task, INTERVAL_TASKS[task], now_dt)
            if is_due:
                due.append(task)
                _decide_and_run(task)
            else:
                skipped[task] = reason

        # --- comments_sync（发帖后 10m/20m/1h/2h/5h/8h/24h 档位抓评论） ------
        comments_due, comments_reason = _comments_sync_due(conn, config, now_dt)
        if comments_due:
            due.append("comments_sync")
            _decide_and_run("comments_sync")
        else:
            skipped["comments_sync"] = comments_reason

        # --- plan（每天 quiet_end+15 后一次，且今日尚无计划、未暂停） -------
        plan_is_due, plan_reason = _plan_due(conn, config, now_dt)
        if plan_is_due:
            due.append("plan")
            _decide_and_run("plan")
        else:
            skipped["plan"] = plan_reason

        # --- morning（每天 08:00 后一次：推送今日安排 + 登录态巡检） --------
        morning_is_due, morning_reason = _morning_due(conn, config, now_dt)
        if morning_is_due:
            due.append("morning")
            _decide_and_run("morning")
        else:
            skipped["morning"] = morning_reason

        # --- prepare（最多 1 篇） ------------------------------------------
        prep_row = _select_prepare_post(conn, config, now_dt)
        if prep_row is not None:
            due.append("prepare")
            _decide_and_run("prepare", {"post_id": int(prep_row["id"])})
        else:
            skipped["prepare"] = "no_due_planned_post"

        # --- publish（ready 且 target_at <= now） --------------------------
        pub_rows = _select_publish_posts(conn, config, now_dt)
        if pub_rows:
            due.append("publish")
            if dry_run:
                pass
            else:
                pub_items: List[Dict[str, Any]] = []
                capture_items: List[Dict[str, Any]] = []
                fn = custom.get("publish") or _DEFAULT_STEPS["publish"]
                capture_started = False
                publish_started = False
                blocked_count = 0
                for row in pub_rows[:10]:
                    pid = int(row["id"])
                    extras = dict(base_extras)
                    extras["post_id"] = pid
                    # 长 prepare 可能刚跑完 10+ 分钟：发布前重新取当前时间，不沿用 tick 入口的 now_s
                    fresh_dt, fresh_s = _fresh_now_values()
                    extras["now"] = fresh_s
                    extras["now_dt"] = fresh_dt
                    # 到期 ready 帖需要配图但没有路径：先自动截图（至少 2 张），
                    # 截图期间 keep_chrome=True（发布紧接着还要用 Chrome），
                    # 不足 2 张 / 失败则跳过本次发布并告警。
                    if capture_mod.needs_auto_capture(row, config):
                        cap_fn = capture_fn if capture_fn is not None else capture_mod.capture_for_post
                        try:
                            logger.info("自动截图开始：post #%s", pid)
                            cap_res = _call_capture_fn(
                                cap_fn, conn, config, pid, fresh_s, keep_chrome=True,
                                market_fetcher=(
                                    market_fetcher
                                    if market_fetcher is not None
                                    else (capture_mod.default_market_fetcher if capture_fn is None else None)
                                ),
                            )
                        except Exception as e:  # noqa: BLE001
                            cap_res = {
                                "ok": False, "post_id": pid, "status": "error",
                                "paths": [], "errors": [f"{type(e).__name__}: {e}"],
                                "warnings": [], "targets": [],
                            }
                        if not isinstance(cap_res, dict):
                            cap_res = {
                                "ok": bool(cap_res), "post_id": pid,
                                "paths": [],
                                "errors": [] if cap_res else ["自动截图失败"],
                                "warnings": [], "targets": [],
                            }
                        cap_paths = list(cap_res.get("paths") or [])
                        cap_ok = (
                            bool(cap_res.get("ok"))
                            and len(cap_paths) >= capture_mod.MIN_CAPTURE_PATHS
                        )
                        if not capture_started:
                            executed.append("capture")
                            capture_started = True
                        cap_record = dict(cap_res)
                        cap_record["ok"] = cap_ok
                        if not cap_ok and cap_record.get("status") in (None, "ok", "warn"):
                            cap_record["status"] = "error"
                        capture_items.append(cap_record)
                        if not cap_ok:
                            err_msg = "; ".join(
                                str(e) for e in (cap_res.get("errors") or []) if str(e)
                            )
                            if not err_msg:
                                err_msg = (
                                    f"自动截图仅 {len(cap_paths)} 张"
                                    f"（至少需要 {capture_mod.MIN_CAPTURE_PATHS} 张）"
                                )
                            blocked_count += 1
                            errors.append(f"capture#{pid}: {err_msg}")
                            pub_items.append({
                                "status": "skipped",
                                "post_id": pid,
                                "reason": "capture_failed",
                                "error": err_msg,
                            })
                            try:
                                dbmod.enqueue_alert(
                                    conn,
                                    f"capture_failed:{pid}",
                                    level="warn",
                                    title=f"自动截图失败，已跳过发布：post #{pid}",
                                    body=f"post_id={pid}；{err_msg}",
                                    channel="telegram",
                                    now=fresh_s,
                                )
                            except Exception as e:  # noqa: BLE001
                                logger.warning("写入截图失败告警异常：%s", e)
                            continue
                        # 截图成功：重新读取 posts 行，确保后续 publish 看到最新字段
                        try:
                            refreshed = conn.execute(
                                "SELECT * FROM posts WHERE id = ?", (pid,)
                            ).fetchone()
                            if refreshed is not None:
                                row = refreshed
                        except Exception:  # noqa: BLE001
                            pass
                    if not publish_started:
                        executed.append("publish")
                        publish_started = True
                    # 截图可能耗时 1–2 分钟：调用 publish 前再次刷新当前时间
                    fresh_dt, fresh_s = _fresh_now_values()
                    extras["now"] = fresh_s
                    extras["now_dt"] = fresh_dt
                    _renew_lease()
                    try:
                        logger.info("发布开始：post #%s now=%s", pid, extras.get("now"))
                        res = _call_step(fn, conn, config, extras)
                    except Exception as e:  # noqa: BLE001
                        res = {"status": "error", "post_id": pid,
                               "error": f"{type(e).__name__}: {e}"}
                        errors.append(f"publish#{pid}: {type(e).__name__}: {e}")
                    if not isinstance(res, dict):
                        res = {"status": "ok", "result": res}
                    logger.info(
                        "发布结束：post #%s status=%s actual_at=%s",
                        pid, res.get("status"), res.get("actual_at"),
                    )
                    pub_items.append(res)
                    _renew_lease()

                # 截图时保留了 Chrome（供紧接着的发布使用）；循环结束后统一收尾关闭，
                # 避免发布被门禁拦截（未真正执行发布）时 Chrome 常驻。关闭脚本幂等。
                if capture_items and capture_fn is None:
                    try:
                        capture_mod.stop_chrome(config)
                    except Exception as e:  # noqa: BLE001
                        logger.warning("关闭 Agent Chrome 异常：%s", e)

                if capture_items:
                    if len(capture_items) == 1:
                        results["capture"] = capture_items[0]
                    else:
                        any_ok = any(bool(c.get("ok")) for c in capture_items)
                        all_ok = all(bool(c.get("ok")) for c in capture_items)
                        results["capture"] = {
                            "status": "ok" if all_ok else ("warn" if any_ok else "error"),
                            "ok": all_ok,
                            "items": capture_items,
                        }
                if not publish_started and capture_items:
                    skipped["publish"] = "capture_failed"
                if len(pub_items) == 1:
                    results["publish"] = pub_items[0]
                else:
                    succeeded = sum(1 for r in pub_items if r.get("status") == "published")
                    failed = sum(1 for r in pub_items if r.get("status") in ("failed", "error"))
                    blocked = sum(
                        1 for r in pub_items if r.get("status") in ("skipped", "blocked")
                    )
                    if failed == 0 and blocked == 0:
                        pub_status = "ok"
                    elif succeeded > 0:
                        pub_status = "warn"
                    elif failed > 0:
                        pub_status = "error"
                    else:
                        pub_status = "warn"
                    results["publish"] = {
                        "status": pub_status,
                        "items": pub_items,
                        "published": succeeded,
                        "failed": failed,
                        "blocked": blocked,
                    }
                try:
                    dbmod.set_setting(conn, "last_run_publish", _fresh_now_values()[1])
                except Exception:  # noqa: BLE001
                    pass
        else:
            skipped["publish"] = "no_due_ready_post"

        # --- replies（每 10 分钟；有刚抓到的新评论时也会立刻跑一轮） --------
        replies_due, replies_reason = _interval_due(conn, "replies", INTERVAL_TASKS["replies"], now_dt)
        if not replies_due:
            try:
                new_unclassified = conn.execute(
                    "SELECT COUNT(*) FROM comments WHERE classification = 'unclassified' AND action = 'new'"
                ).fetchone()[0]
            except Exception:  # noqa: BLE001
                new_unclassified = 0
            if new_unclassified:
                replies_due, replies_reason = True, f"new_unclassified={new_unclassified}"
        if replies_due:
            due.append("replies")
            _decide_and_run("replies")
        else:
            skipped["replies"] = replies_reason

        # --- digest（每天 22:15 后一次） -----------------------------------
        digest_is_due, digest_reason = _digest_due(conn, config, now_dt)
        if digest_is_due:
            due.append("digest")
            _decide_and_run("digest")
        else:
            skipped["digest"] = digest_reason

        # --- traffic（每天 22:30 后一次：今日流量晚报，发 TG） ----------------
        traffic_is_due, traffic_reason = _traffic_due(conn, config, now_dt)
        if traffic_is_due:
            due.append("traffic")
            _decide_and_run("traffic")
        else:
            skipped["traffic"] = traffic_reason

        # --- tg（每次 tick；仅 TG 已配置时） ---------------------------------
        if _tg_configured(config):
            due.append("tg")
            _decide_and_run("tg")
        else:
            skipped["tg"] = "telegram_not_configured"

    finally:
        _release_lock(conn, now_s)
        # 心跳：始终记录本次 tick 结果
        detail = (
            f"tick {'dry_run ' if dry_run else ''}完成：到期 {len(due)} 项，"
            f"执行 {len(executed)} 项"
        )
        if errors:
            detail += f"，异常 {len(errors)} 项"
        try:
            heartbeat_id = dbmod.record_health(
                conn,
                HEARTBEAT_CHECK,
                "ok",
                detail,
                raw={
                    "now": now_s,
                    "dry_run": bool(dry_run),
                    "due": due,
                    "executed": executed,
                    "skipped": skipped,
                    "errors": errors,
                },
                checked_at=now_s,
            )
        except Exception:  # noqa: BLE001
            heartbeat_id = None

    final_status = "warn" if errors else "ok"
    logger.info(
        "tick 结束：status=%s due=%s executed=%s errors=%d",
        final_status, due, executed, len(errors),
    )
    return {
        "status": final_status,
        "now": now_s,
        "dry_run": bool(dry_run),
        "executed": executed,
        "due": due,
        "results": results,
        "skipped": skipped,
        "errors": errors,
        "lock_released": True,
        "heartbeat_id": heartbeat_id,
    }


# ---------------------------------------------------------------------------
# 前台常驻循环
# ---------------------------------------------------------------------------

def run_loop(
    config: Config,
    interval_sec: float = DEFAULT_INTERVAL_SEC,
    max_iterations: Optional[int] = None,
    *,
    llm: Any = None,
    tick_kwargs: Optional[Mapping[str, Any]] = None,
    sleep_fn: Optional[Callable[[float], Any]] = None,
) -> int:
    """前台常驻循环：每隔 interval_sec 调一次 tick（Ctrl+C 退出）。"""
    config.ensure_dirs()
    try:
        setup_file_logging(config, "automation")
    except Exception:  # noqa: BLE001
        pass
    logger.info("run_loop 启动：interval=%ss max_iterations=%s", interval_sec, max_iterations)
    conn = dbmod.init_db(config.db_path)
    llm_client = llm
    if llm_client is None:
        try:
            from .llm import LLMClient
            llm_client = LLMClient(config)
        except Exception as e:  # noqa: BLE001
            logger.warning("LLM 客户端初始化失败，计划/写稿类任务将跳过：%s", e)
            llm_client = None
    sleep = sleep_fn or time.sleep
    extra = dict(tick_kwargs or {})
    iterations = 0
    try:
        while True:
            if max_iterations is not None and iterations >= int(max_iterations):
                break
            iterations += 1
            try:
                res = tick(conn, config, llm=llm_client, **extra)
                print(
                    f"[scheduler] #{iterations} status={res.get('status')} "
                    f"executed={','.join(res.get('executed') or []) or '-'}",
                    flush=True,
                )
            except KeyboardInterrupt:
                raise
            except Exception as e:  # noqa: BLE001
                logger.warning("scheduler tick 异常：%s", e)
            if max_iterations is not None and iterations >= int(max_iterations):
                break
            try:
                delay = float(interval_sec)
            except (TypeError, ValueError):
                delay = float(DEFAULT_INTERVAL_SEC)
            if delay > 0:
                sleep(delay)
    except KeyboardInterrupt:
        print("[scheduler] 已停止", flush=True)
        logger.info("run_loop 已停止（Ctrl+C）")
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass
    return 0


__all__ = [
    "HEARTBEAT_CHECK",
    "LOCK_KEY",
    "DEFAULT_LEASE_SEC",
    "INTERVAL_TASKS",
    "PREPARE_LOOKAHEAD_MIN",
    "DIGEST_AFTER_MIN",
    "tick",
    "run_loop",
    "default_health_step",
    "default_collect_step",
    "default_metrics_step",
    "default_plan_step",
    "default_prepare_step",
    "default_publish_step",
    "default_replies_step",
    "default_digest_step",
    "default_tg_step",
]
