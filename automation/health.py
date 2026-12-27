# -*- coding: utf-8 -*-
"""只读健康检查（结果写入 system_health / step_runs）。

检查项：
1. 代理 / 匿名只读 API 连通性（orbit.api.topic_list(size=1)）
2. Agent Chrome CDP（GET <cdp_url>/json/version，短超时，不抛异常）
3. 登录态（只读子进程调用 python -m orbit whoami，解析输出）
4. 最近已发帖是否有 review_state=3 或 topic_alive=0
5. probe_login_state：每日早报用的主动登录态巡检（必要时启动 Agent Chrome；
   未登录时保留 Agent Chrome 并进入「等待登录」状态，由调度器每 tick 轮询，
   直到检测到登录成功或超时，详见 LOGIN_WAIT_KEY 相关函数）
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
import urllib.request
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, List, Mapping, Optional

from orbit import api

from . import db as dbmod
from .config import Config, get_tz, now_iso, parse_datetime


def _clip(text: Any, n: int = 300) -> str:
    s = str(text or "").replace("\r", " ").replace("\n", " ")
    s = re.sub(r"\s+", " ", s)
    return s if len(s) <= n else s[: n - 1] + "…"


# ---------------------------------------------------------------------------
# 1) 代理 / API
# ---------------------------------------------------------------------------

def check_proxy(api_client: Any = None, *, proxy_label: str = "") -> Dict[str, Any]:
    client = api_client or api
    try:
        data = client.topic_list(size=1)
        rows = (data or {}).get("contentTopicList") or []
        title = rows[0].get("title") if rows and isinstance(rows[0], dict) else ""
        suffix = f"（代理 {proxy_label}）" if proxy_label else ""
        return {
            "name": "proxy_api",
            "status": "ok",
            "detail": f"话题榜返回 {len(rows)} 条{suffix}" + (f"，例：{_clip(title, 40)}" if title else ""),
            "raw": {"topics": len(rows), "first_title": title},
        }
    except Exception as e:  # noqa: BLE001
        return {
            "name": "proxy_api",
            "status": "error",
            "detail": f"代理/API 不可达：{_clip(e, 200)}",
            "raw": {"error": str(e)},
        }


# ---------------------------------------------------------------------------
# 2) Agent Chrome CDP
# ---------------------------------------------------------------------------

def check_chrome(config: Config, *, timeout: float = 2.0) -> Dict[str, Any]:
    url = str(config.cdp_url or "").rstrip("/") + "/json/version"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        req = urllib.request.Request(url, headers={"accept": "application/json"}, method="GET")
        with opener.open(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", "replace")
        data = json.loads(body) if body.strip() else {}
        browser = data.get("Browser") or data.get("browser") or ""
        return {
            "name": "chrome_cdp",
            "status": "ok",
            "detail": f"CDP 可用：{browser or url}",
            "raw": data if isinstance(data, dict) else {"raw": body[:200]},
        }
    except Exception as e:  # noqa: BLE001
        # Chrome 在无任务时段按需自动关闭（截图/发布前会由 ensure_chrome 拉起），
        # CDP 不可达通常不是故障；降为 info 并写明原因，避免全天持续 warn 刷屏。
        return {
            "name": "chrome_cdp",
            "status": "info",
            "detail": (
                "Agent Chrome 未在运行（按需启动：自动截图/发布前会自动拉起，属正常状态）"
                f"；探测：{type(e).__name__}: {_clip(e, 120)}"
            ),
            "raw": {
                "url": url,
                "error": str(e),
                "on_demand": True,
                "running": False,
                "detail_hint": "Chrome 无任务时会自动关闭，截图/发布前 ensure_chrome 会重新启动",
            },
        }


# ---------------------------------------------------------------------------
# 3) orbit whoami 登录态
# ---------------------------------------------------------------------------

def parse_whoami_output(output: str, returncode: int = 0) -> Dict[str, Any]:
    """解析 python -m orbit whoami 的文本输出。"""
    text = output or ""
    lower = text.lower()
    token_invalid = bool(
        re.search(r"(?<!\d)805(?!\d)", text)
        or "token verification failed" in lower
        or "userlogout=1" in lower
    )
    if "未登录 OKX" in text or re.search(r"^\s*未登录", text, re.M):
        logged_in = False
    elif "已登录" in text or "uid=" in text or "== modify-info" in text:
        logged_in = True
    else:
        logged_in = False

    # whoami 通过 browser-harness → CDP 访问 Agent Chrome；Chrome 没开时输出“浏览器桥错误”
    chrome_unavailable = bool(
        re.search(
            r"浏览器桥错误|BU_CDP_URL=\S*\s*unreachable|CDP.*?unreachable|ConnectionRefusedError",
            text,
            re.IGNORECASE,
        )
    )
    block_reason: Optional[str] = None
    m = re.search(r"被门禁拦截\s*❌?\s*([A-Za-z0-9_\-]+)?", text)
    if m:
        block_reason = m.group(1) or "UNKNOWN"

    can_post: Optional[bool]
    if "可发帖" in text or "可通过 OrbitGuard 门禁" in text:
        can_post = True
    elif "被门禁拦截" in text:
        can_post = False
    else:
        can_post = None

    uid = None
    m_uid = re.search(r"uid=(\d+)", text)
    if m_uid:
        uid = m_uid.group(1)
    author_id = None
    m_author = re.search(r"authorId=(\d+)", text)
    if m_author:
        author_id = m_author.group(1)

    return {
        "returncode": returncode,
        "logged_in": logged_in,
        "chrome_unavailable": chrome_unavailable,
        "token_invalid_805": token_invalid,
        "can_post": can_post,
        "block_reason": block_reason,
        "uid": uid,
        "author_id": author_id,
    }


def _run_whoami(config: Config, timeout: float = 60.0) -> Dict[str, Any]:
    """只读调用 python -m orbit whoami 子进程。不修改 orbit/。"""
    cmd = [sys.executable, "-m", "orbit", "whoami"]
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(config.root_dir),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=env,
        )
        output = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")
        return {"returncode": proc.returncode, "output": output, "error": None}
    except subprocess.TimeoutExpired:
        return {"returncode": None, "output": "", "error": f"whoami 超时（{timeout}s）"}
    except Exception as e:  # noqa: BLE001
        return {"returncode": None, "output": "", "error": f"whoami 执行失败：{e}"}


def check_login(
    config: Config,
    *,
    runner: Optional[Callable[[Config], Dict[str, Any]]] = None,
    timeout: float = 60.0,
) -> Dict[str, Any]:
    run = runner or (lambda cfg: _run_whoami(cfg, timeout=timeout))
    try:
        res = run(config) or {}
    except Exception as e:  # noqa: BLE001
        res = {"returncode": None, "output": "", "error": f"whoami 执行异常：{e}"}

    output = res.get("output") or ""
    returncode = res.get("returncode")
    error = res.get("error")
    parsed = parse_whoami_output(output, returncode=returncode if isinstance(returncode, int) else -1)

    raw = dict(parsed)
    raw["output_tail"] = output[-1500:]

    if error and not output:
        return {
            "name": "orbit_login",
            "status": "error",
            "detail": _clip(error, 200),
            "raw": raw,
        }

    if not parsed["logged_in"]:
        if parsed.get("chrome_unavailable"):
            # Chrome 没开导致 whoami 走不通，不代表登录失效，也不是故障：
            # 按需启动的 Chrome 无任务时会自动关闭，降级为 info 避免全天持续 warn。
            return {
                "name": "orbit_login",
                "status": "info",
                "detail": "Agent Chrome 未启动，无法检查登录态（按需启动，属正常）",
                "raw": raw,
            }
        extra = "（805 Token verification failed）" if parsed["token_invalid_805"] else ""
        return {
            "name": "orbit_login",
            "status": "error",
            "detail": f"未登录 OKX{extra}" + (f"；{_clip(error, 120)}" if error else ""),
            "raw": raw,
        }
    if parsed["token_invalid_805"]:
        return {
            "name": "orbit_login",
            "status": "error",
            "detail": "登录态 805 Token verification failed 失效",
            "raw": raw,
        }
    if parsed["can_post"] is True:
        who = ""
        if parsed.get("author_id") or parsed.get("uid"):
            who = f"（uid={parsed.get('uid') or '-'}，authorId={parsed.get('author_id') or '-'}）"
        return {
            "name": "orbit_login",
            "status": "ok",
            "detail": f"已登录，可发帖（canPost=True）{who}",
            "raw": raw,
        }
    if parsed["can_post"] is False:
        reason = parsed.get("block_reason") or "UNKNOWN"
        return {
            "name": "orbit_login",
            "status": "warn",
            "detail": f"已登录但被 OrbitGuard 门禁拦截：{reason}",
            "raw": raw,
        }
    if re.search(r"ERR_TIMEOUT|网络连接超时|连接超时", output or "", re.I):
        return {
            "name": "orbit_login",
            "status": "warn",
            "detail": "已登录，但门禁接口读取超时（网络/代理较慢，属暂时性问题，稍后自动重试）",
            "raw": raw,
        }
    return {
        "name": "orbit_login",
        "status": "warn",
        "detail": "已登录，但未解析到可发帖结论（whoami 可能查询失败）",
        "raw": raw,
    }


# ---------------------------------------------------------------------------
# 3.5) 等待登录状态（跨 tick 轮询状态机）
# ---------------------------------------------------------------------------
# 设计：检测到未登录 / token 失效时，不关闭 Agent Chrome，而在 settings 写入
# login_wait_state（含 since / deadline / source / started_by_us / detail）。
# 之后每个调度 tick 检查一次：
#   - 登录成功  → 清状态、关闭「我们启动的」Chrome、发恢复通知，后续任务照常调度；
#   - 仍未登录  → 保持窗口打开，什么都不做（不重复告警）；
#   - Chrome 被关 / 超时 → 清状态、发提醒/告警，停止等待。
# 等待期间 capture.stop_chrome 会跳过关闭，防止其他流程把窗口关掉。

LOGIN_WAIT_KEY = "login_wait_state"
DEFAULT_LOGIN_WAIT_TIMEOUT_MIN = 120

# 明确是登录态问题的措辞（未登录 / token 失效 / 被踢下线）；
# 「whoami 超时 / 执行失败」这类运行异常不算，避免误把检查失败当成未登录。
_LOGIN_FAILED_RE = re.compile(
    r"未登录|登录失败|登录已过期|登录失效|(?<!\d)805(?!\d)|token verification failed|userlogout=1",
    re.IGNORECASE,
)


def login_wait_timeout_min(conn: Optional[sqlite3.Connection]) -> int:
    """等待登录的最长时间（分钟），可由 settings.login_wait_timeout_min 覆盖，默认 120。"""
    if conn is None:
        return DEFAULT_LOGIN_WAIT_TIMEOUT_MIN
    try:
        raw = dbmod.get_setting(conn, "login_wait_timeout_min", "") or ""
        val = int(str(raw).strip())
        if val > 0:
            return val
    except Exception:  # noqa: BLE001
        pass
    return DEFAULT_LOGIN_WAIT_TIMEOUT_MIN


def get_login_wait(conn: sqlite3.Connection) -> Optional[Dict[str, Any]]:
    """读取当前「等待登录」状态；没有 / 损坏时返回 None。"""
    try:
        raw = dbmod.get_setting(conn, LOGIN_WAIT_KEY, "") or ""
    except Exception:  # noqa: BLE001
        return None
    if not raw.strip():
        return None
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict) or not data.get("since"):
        return None
    return data


def clear_login_wait(conn: sqlite3.Connection) -> None:
    """清除「等待登录」状态（幂等）。"""
    try:
        dbmod.set_setting(conn, LOGIN_WAIT_KEY, "")
    except Exception:  # noqa: BLE001
        pass


def set_login_wait(
    conn: sqlite3.Connection,
    *,
    now_s: str,
    timeout_min: int = DEFAULT_LOGIN_WAIT_TIMEOUT_MIN,
    source: str = "",
    started_by_us: bool = False,
    detail: str = "",
) -> Optional[Dict[str, Any]]:
    """写入「等待登录」状态，返回写入的状态 dict（失败返回 None）。"""
    now_dt = parse_datetime(now_s)
    if now_dt is None:
        return None
    deadline_s = (now_dt + timedelta(minutes=max(1, int(timeout_min)))).isoformat(
        timespec="seconds"
    )
    state = {
        "since": now_dt.isoformat(timespec="seconds"),
        "deadline": deadline_s,
        "source": str(source or ""),
        "started_by_us": bool(started_by_us),
        "detail": _clip(detail, 200),
    }
    try:
        dbmod.set_setting(conn, LOGIN_WAIT_KEY, json.dumps(state, ensure_ascii=False))
    except Exception:  # noqa: BLE001
        return None
    return state


def login_probe_verdict(res: Any) -> Dict[str, Any]:
    """把 check_login / 注入 login_checker / _normalize_login_result 的结果归一化。

    返回 {login_ok, needs_login, detail, logged_in, token_invalid_805, can_post}：
    - login_ok：已登录且可发帖（与 probe_login_state 原判定一致）；
    - needs_login：明确是登录态问题（未登录 / token 失效），需要用户重新登录；
      门禁拦截（can_post=False）、Chrome 不可用、whoami 运行异常都不算。
    """
    norm = res if isinstance(res, Mapping) else {}
    raw = norm.get("raw") if isinstance(norm.get("raw"), Mapping) else {}
    logged_in = norm.get("logged_in", raw.get("logged_in"))
    token_bad = bool(norm.get("token_invalid_805", raw.get("token_invalid_805", False)))
    can_post = norm.get("can_post", raw.get("can_post"))
    status_s = str(norm.get("status") or "").strip().lower()
    login_ok = (
        status_s == "ok"
        and logged_in is not False
        and not token_bad
        and can_post is not False
    )
    detail = str(norm.get("detail") or "").strip() or (
        "已登录，可发帖" if login_ok else "登录态异常"
    )
    chrome_unavailable = bool(raw.get("chrome_unavailable"))
    looks_login_issue = bool(_LOGIN_FAILED_RE.search(detail))
    needs_login = (
        not login_ok
        and not chrome_unavailable
        and (token_bad or (logged_in is False and looks_login_issue))
    )
    return {
        "login_ok": login_ok,
        "needs_login": needs_login,
        "detail": detail,
        "logged_in": logged_in,
        "token_invalid_805": token_bad,
        "can_post": can_post,
    }


def probe_login_state(
    conn: Optional[sqlite3.Connection],
    config: Config,
    *,
    chrome_checker: Optional[Callable[..., Any]] = None,
    chrome_starter: Optional[Callable[..., Any]] = None,
    chrome_stopper: Optional[Callable[..., Any]] = None,
    login_checker: Optional[Callable[..., Any]] = None,
    timeout: float = 60.0,
    now: Any = None,
    source: str = "login_probe",
) -> Dict[str, Any]:
    """主动巡检 OKX 登录态：必要时启动 Agent Chrome。

    用于每日早报里的登录态检查，避免用户每天手动 /health 才发现登录失效。
    返回 {status, login_ok, logged_in, chrome_ok, chrome_started, detail}：
    - login_ok=True：已登录且可发帖（自己启动的 Chrome 照常关闭，并清掉等待登录状态）；
    - login_ok=False：明确未登录 / token 失效 / 被门禁拦截；
    - login_ok=None：Agent Chrome 不可用或检查异常，无法判定。

    未登录且是登录态问题（needs_login）时：**不关闭 Chrome**（chrome_kept=True），
    并在 settings 写入 login_wait_state，交给调度器 tick 轮询直到用户登录成功或超时。
    """
    from . import capture as capture_mod

    checker = chrome_checker or capture_mod.default_chrome_checker

    def _check_chrome() -> bool:
        try:
            return bool(capture_mod._call_hook(checker, config))
        except Exception:  # noqa: BLE001
            return False

    now_dt = parse_datetime(now) if now is not None else None
    if now_dt is None:
        now_dt = datetime.now(get_tz(getattr(config, "tz", None)))
    now_s = now_dt.isoformat(timespec="seconds")

    was_running = _check_chrome()
    chrome_started = False
    chrome_ok = True
    chrome_err: Optional[str] = None
    if not was_running:
        chrome_started = True
        try:
            chrome_ok, chrome_err = capture_mod.ensure_chrome(
                config,
                runner=None,
                chrome_checker=chrome_checker,
                chrome_starter=chrome_starter,
            )
        except Exception as e:  # noqa: BLE001
            chrome_ok, chrome_err = False, f"{type(e).__name__}: {e}"

    result: Dict[str, Any] = {
        "status": "warn",
        "login_ok": None,
        "logged_in": None,
        "chrome_ok": False,
        "chrome_started": chrome_started,
        "detail": f"Agent Chrome 不可用：{chrome_err or 'CDP 不可达'}",
        "needs_login": False,
    }
    try:
        if chrome_ok:
            try:
                if login_checker is not None:
                    res = capture_mod._call_hook(login_checker, config)
                else:
                    res = check_login(config, timeout=timeout)
            except Exception as e:  # noqa: BLE001
                res = {
                    "status": "error",
                    "detail": f"登录态检查异常：{type(e).__name__}: {e}",
                    "raw": {},
                }
            verdict = login_probe_verdict(res)
            login_ok = verdict["login_ok"]
            result = {
                "status": "ok" if login_ok else "warn",
                "login_ok": login_ok,
                "logged_in": verdict["logged_in"],
                "needs_login": verdict["needs_login"],
                "chrome_ok": True,
                "chrome_started": chrome_started,
                "detail": verdict["detail"],
            }
    finally:
        try:
            # 未登录（明确是登录态问题）→ 保留 Chrome 给用户登录，写等待登录状态；
            # 已登录 → 清掉等待状态；其余情况照旧：自己启动的 Chrome 关掉。
            keep_chrome = bool(
                result.get("chrome_ok")
                and result.get("login_ok") is False
                and result.get("needs_login")
            )
            if keep_chrome:
                kept = False
                if conn is not None:
                    prev = get_login_wait(conn)
                    started_by_us = bool(chrome_started) or bool(
                        (prev or {}).get("started_by_us")
                    )
                    state = set_login_wait(
                        conn,
                        now_s=now_s,
                        timeout_min=login_wait_timeout_min(conn),
                        source=source,
                        started_by_us=started_by_us,
                        detail=str(result.get("detail") or ""),
                    )
                    if state is not None:
                        result["login_wait"] = state
                        kept = True
                else:
                    kept = True
                if kept:
                    result["chrome_kept"] = True
                elif chrome_started:
                    # 等待状态写入失败：退回旧行为关闭 Chrome，避免窗口失控常驻
                    capture_mod.stop_chrome(config, chrome_stopper=chrome_stopper, force=True)
            else:
                # 先清等待状态再关 Chrome：等待状态会挡住 stop_chrome
                if result.get("login_ok") is True and conn is not None:
                    clear_login_wait(conn)
                if chrome_started:
                    capture_mod.stop_chrome(config, chrome_stopper=chrome_stopper)
        except Exception:  # noqa: BLE001
            pass

    if conn is not None:
        try:
            dbmod.record_health(
                conn,
                "orbit_login_probe",
                "ok" if result.get("login_ok") else "warn",
                _clip(result.get("detail"), 300),
                raw={k: v for k, v in result.items() if k != "detail"},
                checked_at=now_s,
            )
        except Exception:  # noqa: BLE001
            pass
    return result


# ---------------------------------------------------------------------------
# 4) 最近已发帖状态
# ---------------------------------------------------------------------------

def check_recent_posts(conn: sqlite3.Connection, *, limit: int = 20) -> Dict[str, Any]:
    rows = conn.execute(
        "SELECT id, content_id, post_date, actual_at, review_state, topic_alive, summary "
        "FROM posts WHERE status = 'published' AND content_id IS NOT NULL "
        "AND TRIM(content_id) != '' "
        "ORDER BY COALESCE(actual_at, post_date, created_at) DESC, id DESC LIMIT ?",
        (int(limit),),
    ).fetchall()
    bad_review = [r for r in rows if r["review_state"] == 3]
    bad_topic = [r for r in rows if r["topic_alive"] == 0]

    parts: List[str] = []
    if bad_review:
        parts.append("reviewState=3: " + ",".join(str(r["content_id"]) for r in bad_review))
    if bad_topic:
        parts.append("topic_alive=0: " + ",".join(str(r["content_id"]) for r in bad_topic))
    status = "warn" if (bad_review or bad_topic) else "ok"
    detail = f"最近 {len(rows)} 篇：reviewState=3 {len(bad_review)} 篇，topic_alive=0 {len(bad_topic)} 篇"
    if parts:
        detail += "（" + "；".join(parts) + "）"
    return {
        "name": "recent_posts",
        "status": status,
        "detail": detail,
        "raw": {
            "checked": len(rows),
            "review_state_3": [str(r["content_id"]) for r in bad_review],
            "topic_alive_0": [str(r["content_id"]) for r in bad_topic],
        },
    }


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------

def run_health(
    conn: sqlite3.Connection,
    config: Config,
    *,
    skip_chrome: bool = False,
    api_client: Any = None,
    whoami_runner: Optional[Callable[[Config], Dict[str, Any]]] = None,
    timeout_chrome: float = 2.0,
) -> Dict[str, Any]:
    """依次运行健康检查，写入 system_health 与 step_runs，返回汇总。"""
    started_at = now_iso(config.tz)
    checks: List[Dict[str, Any]] = []

    def _record(check: Dict[str, Any]) -> None:
        checks.append(check)
        status = check.get("status")
        if status in ("ok", "warn", "error"):
            dbmod.record_health(
                conn,
                check["name"],
                status,
                check.get("detail", ""),
                raw=check.get("raw"),
                checked_at=now_iso(config.tz),
            )
        elif status == "info":
            # system_health 表 status 约束仅允许 ok/warn/error：info 按 ok 落库，
            # 具体“按需启动”语义保留在 detail / raw.on_demand 里。
            dbmod.record_health(
                conn,
                check["name"],
                "ok",
                check.get("detail", ""),
                raw=check.get("raw"),
                checked_at=now_iso(config.tz),
            )

    _record(check_proxy(api_client, proxy_label=config.okx_proxy or "direct"))

    chrome_checked = False
    chrome_ok = True
    if skip_chrome:
        checks.append({"name": "chrome_cdp", "status": "skipped", "detail": "已跳过（--skip-chrome）"})
    else:
        chrome_check = check_chrome(config, timeout=timeout_chrome)
        _record(chrome_check)
        chrome_checked = True
        chrome_ok = chrome_check.get("status") == "ok"

    if chrome_checked and not chrome_ok and whoami_runner is None:
        # Chrome CDP 不可达时 whoami 走 browser-harness 要傻等 30~60s 才报桥错误；
        # 直接跳过子进程，按“按需未启动、无法检查登录态”记 info（有 whoami_runner 注入时除外，方便测试）。
        _record({
            "name": "orbit_login",
            "status": "info",
            "detail": "Agent Chrome 未启动，无法检查登录态（按需启动，属正常）",
            "raw": {"logged_in": False, "chrome_unavailable": True, "on_demand": True},
        })
    else:
        _record(check_login(config, runner=whoami_runner))

    try:
        _record(check_recent_posts(conn))
    except Exception as e:  # noqa: BLE001
        _record({
            "name": "recent_posts",
            "status": "error",
            "detail": f"检查失败：{_clip(e, 200)}",
            "raw": {"error": str(e)},
        })

    statuses = [c.get("status") for c in checks]
    if "error" in statuses:
        overall = "error"
    elif "warn" in statuses:
        overall = "warn"
    else:
        overall = "ok"

    summary = "；".join(
        f"{c['name']}:{c.get('status')}" for c in checks
    )
    errors = [f"{c['name']}: {c.get('detail')}" for c in checks if c.get("status") == "error"]
    finished_at = now_iso(config.tz)
    dbmod.record_step_run(
        conn,
        "health",
        started_at=started_at,
        finished_at=finished_at,
        status=overall,
        summary=summary,
        error_text="; ".join(errors) if errors else None,
    )
    return {"status": overall, "checks": checks, "summary": summary}
