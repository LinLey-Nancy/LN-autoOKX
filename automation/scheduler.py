# -*- coding: utf-8 -*-
"""可迁移单次心跳调度器（Windows 计划任务 / Linux cron 每 1–2 分钟唤起一次）。

tick(conn, config, *, dry_run=False, now=None, llm=None, ...)：
- SQLite 租约锁（settings['scheduler_lock_until']）防并发重叠运行；
- 写心跳 system_health('scheduler_heartbeat','ok',...)；
- 按 settings 里 last_run_* 时间戳调度到期任务：
  health 每 20 分钟 / collect 每 90 分钟 / metrics 每 15 分钟 /
  plan 每天过 quiet_end+15 分钟且今日尚无计划、未暂停时一次 /
  prepare 对 planned 且距 target_at ≤25 分钟帖子跑一次 prepare（每次最多 1 篇）/
  publish 对 ready 且 target_at <= now 的帖子调用 publish_post（内部仍有全部门禁）/
  replies 每 10 分钟分类 + 执行到期回复 /
  digest 每天 22:15 后一次（含 notify=True）/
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
from .config import Config, get_tz, now_iso, parse_datetime, to_iso

logger = logging.getLogger(__name__)

HEARTBEAT_CHECK = "scheduler_heartbeat"
LOCK_KEY = "scheduler_lock_until"
DEFAULT_LEASE_SEC = 900
DEFAULT_INTERVAL_SEC = 60

INTERVAL_TASKS: Dict[str, int] = {
    "health": 20 * 60,
    "collect": 90 * 60,
    "metrics": 15 * 60,
    "replies": 10 * 60,
}
TASK_ORDER: Tuple[str, ...] = (
    "health", "collect", "metrics", "plan", "prepare",
    "publish", "replies", "digest", "tg",
)
PREPARE_LOOKAHEAD_MIN = 25
DIGEST_AFTER_MIN = 22 * 60 + 15  # 22:15
PLAN_AFTER_QUIET_END_MIN = 15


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


def _now_dt(now: Any, config: Optional[Config]) -> datetime:
    tz_name = getattr(config, "tz", None) if config is not None else None
    if now is None:
        return datetime.now(get_tz(tz_name))
    dt = parse_datetime(now, tz_name)
    return dt if dt is not None else datetime.now(get_tz(tz_name))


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
        target = parse_datetime(_row_get(row, "target_at"), tz_name)
        if target is None:
            continue
        if target <= deadline:
            candidates.append((target, int(row["id"]), row))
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
    return pipeline_mod.run_prepare(
        conn, config, llm, int(post_id),
        market_fetcher=ctx.get("market_fetcher"),
        api_client=ctx.get("api_client"),
    )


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
            bot_res = tg_bot_mod.run_once(conn, short_cfg, llm=ctx.get("llm"))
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
    "plan": default_plan_step,
    "prepare": default_prepare_step,
    "publish": default_publish_step,
    "replies": default_replies_step,
    "digest": default_digest_step,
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
# tick
# ---------------------------------------------------------------------------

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
    readback_delay_sec: float = 12.0,
    with_search: bool = False,
    lease_sec: int = DEFAULT_LEASE_SEC,
    steps: Optional[Mapping[str, Callable[..., Any]]] = None,
    health_fn: Optional[Callable[..., Any]] = None,
    collect_fn: Optional[Callable[..., Any]] = None,
    metrics_fn: Optional[Callable[..., Any]] = None,
    plan_fn: Optional[Callable[..., Any]] = None,
    prepare_fn: Optional[Callable[..., Any]] = None,
    publish_fn: Optional[Callable[..., Any]] = None,
    replies_fn: Optional[Callable[..., Any]] = None,
    digest_fn: Optional[Callable[..., Any]] = None,
    tg_fn: Optional[Callable[..., Any]] = None,
    **step_aliases: Any,
) -> Dict[str, Any]:
    """运行一次调度心跳。返回 {status, now, dry_run, executed, due, results, skipped, errors, heartbeat_id}。"""
    now_dt = _now_dt(now, config)
    now_s = _iso(now_dt, config)
    tz_name = getattr(config, "tz", None)

    # 1) 租约锁
    acquired, lock_until, prev_lock = _acquire_lock(conn, now_dt, lease_sec, now_s, tz_name)
    if not acquired:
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
            "plan": plan_fn, "prepare": prepare_fn, "publish": publish_fn,
            "replies": replies_fn, "digest": digest_fn, "tg": tg_fn,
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
        "readback_delay_sec": readback_delay_sec,
        "with_search": with_search,
    }

    executed: List[str] = []
    due: List[str] = []
    results: Dict[str, Any] = {}
    skipped: Dict[str, str] = {}
    errors: List[str] = []
    heartbeat_id: Optional[int] = None

    def _decide_and_run(task: str, extra_ctx: Optional[Dict[str, Any]] = None) -> None:
        nonlocal heartbeat_id
        fn = custom.get(task) or _DEFAULT_STEPS[task]
        extras = dict(base_extras)
        if extra_ctx:
            extras.update(extra_ctx)
        if dry_run:
            return
        executed.append(task)
        try:
            res = _call_step(fn, conn, config, extras)
        except Exception as e:  # noqa: BLE001
            res = {"status": "error", "error": f"{type(e).__name__}: {e}"}
            errors.append(f"{task}: {type(e).__name__}: {e}")
            logger.warning("调度任务 %s 异常：%s", task, e)
        if not isinstance(res, dict):
            res = {"status": "ok", "result": res}
        results[task] = res
        try:
            dbmod.set_setting(conn, f"last_run_{task}", now_s)
        except Exception:  # noqa: BLE001
            pass

    try:
        # --- 定时区间任务 --------------------------------------------------
        for task in ("health", "collect", "metrics"):
            is_due, reason = _interval_due(conn, task, INTERVAL_TASKS[task], now_dt)
            if is_due:
                due.append(task)
                _decide_and_run(task)
            else:
                skipped[task] = reason

        # --- plan（每天 quiet_end+15 后一次，且今日尚无计划、未暂停） -------
        plan_is_due, plan_reason = _plan_due(conn, config, now_dt)
        if plan_is_due:
            due.append("plan")
            _decide_and_run("plan")
        else:
            skipped["plan"] = plan_reason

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
                fn = custom.get("publish") or _DEFAULT_STEPS["publish"]
                executed.append("publish")
                for row in pub_rows[:10]:
                    extras = dict(base_extras)
                    extras["post_id"] = int(row["id"])
                    try:
                        res = _call_step(fn, conn, config, extras)
                    except Exception as e:  # noqa: BLE001
                        res = {"status": "error", "post_id": int(row["id"]),
                               "error": f"{type(e).__name__}: {e}"}
                        errors.append(f"publish#{row['id']}: {type(e).__name__}: {e}")
                    if not isinstance(res, dict):
                        res = {"status": "ok", "result": res}
                    pub_items.append(res)
                if len(pub_items) == 1:
                    results["publish"] = pub_items[0]
                else:
                    succeeded = sum(1 for r in pub_items if r.get("status") == "published")
                    failed = sum(1 for r in pub_items if r.get("status") in ("failed", "error"))
                    results["publish"] = {
                        "status": "ok" if failed == 0 else ("warn" if succeeded else "error"),
                        "items": pub_items,
                        "published": succeeded,
                        "failed": failed,
                    }
                try:
                    dbmod.set_setting(conn, "last_run_publish", now_s)
                except Exception:  # noqa: BLE001
                    pass
        else:
            skipped["publish"] = "no_due_ready_post"

        # --- replies（每 10 分钟：分类 + 到期回复） -------------------------
        replies_due, replies_reason = _interval_due(conn, "replies", INTERVAL_TASKS["replies"], now_dt)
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

    return {
        "status": "warn" if errors else "ok",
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
