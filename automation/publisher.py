# -*- coding: utf-8 -*-
"""发帖发布器：多重安全门禁 + 幂等发布 + 发后回读入账。

安全策略（全过才允许真正执行发布）：
1. settings.paused == '0'
2. settings.publish_mode 为自动发布（auto / auto_publish / full_auto），除非 force_publish=True
3. 帖子 status == 'ready' 且 final_text 非空
4. 当前不在静默时段 quiet_start..quiet_end
5. 距上一篇已发布帖子 ≥ max(15, min_interval_min) 分钟
6. 配图（如有）通过 automation.media.validate_images
7. 登录态检查通过（已登录、无 805、canPost=True）
8. 有 topic_id 时 orbit.api.topic_info 确认话题未下架
9. `python -m orbit post ... --dry-run` 输出中 activityKey 非空（有 topic_id 时）

幂等与失败处理：
- 发布前若 posts.publish_id 为空则生成 UUID4 并持久化，重试一律复用同一个；
- 调起 `python -m orbit post <args> --publish-id <uuid> --yes`（runner 可注入便于离线单测）；
- 成功后延迟回读 content_detail，写入 status='published'/actual_at/content_id/review_state/
  topic_alive 以及首条 post_metrics（manual）；reviewState=3 或 805 写 alerts；
- 失败保留 publish_id、写 last_error 与 alert，状态置 failed；登录失效时状态保留 ready。
"""

from __future__ import annotations

import inspect
import json
import logging
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from orbit import api as orbit_api

from . import capture as capture_mod
from . import db as dbmod
from . import health as health_mod
from . import media as media_mod
from . import metrics as metrics_mod
from .config import Config, get_tz, now_iso, parse_datetime, to_iso

STEP_PUBLISH = "publish"
MIN_INTERVAL_FLOOR_MIN = 15
AUTO_PUBLISH_MODES = ("auto", "auto_publish", "full_auto")
DEFAULT_TIMEOUT_SEC = 600.0
logger = logging.getLogger(__name__)
# 发布成功后回读 content_detail 若遇到「52001 帖子发布中」等临时状态，按此间隔退避重试
READBACK_RETRY_DELAYS: Tuple[float, ...] = (5.0, 15.0, 30.0)
# 发布前校验/门禁接口暂时性超时（退出码 2，尚未提交）时的退避重试间隔
TRANSIENT_RETRY_DELAYS: Tuple[float, ...] = (1.5, 3.0)
READBACK_PUBLISHING_MARKERS: Tuple[str, ...] = ("52001", "帖子发布中")

_ACTIVITY_KEY_RE = re.compile(r'"activityKey"\s*:\s*"([^"]*)"')
_CONTENT_ID_LINE_RE = re.compile(r"(?m)^\s*contentId=([^\s]+)\s*$")
_CONTENT_ID_JSON_RE = re.compile(r'"contentI[dD]"\s*:\s*"?([A-Za-z0-9_-]+)"?')
_CASH_TAG_RE = re.compile(r"\$([A-Za-z][A-Za-z0-9]{1,11})")
_LOGIN_INVALID_RE = re.compile(
    r"(?<!\d)805(?!\d)|token verification failed|未登录\s*OKX|OKX\s*未登录|LOGIN_REQUIRED|userlogout=1",
    re.I,
)
_OK_FALSE_RE = re.compile(r'"ok"\s*:\s*false', re.I)
# 暂时性网络/接口错误（代理节点变慢、接口超时等）——应重试而不是判死
_TRANSIENT_NET_RE = re.compile(
    r"ERR_TIMEOUT|网络连接超时|连接超时|请求超时|timed?\s*out|TimeoutExpired|browser-harness 超时",
    re.I,
)


def _looks_transient_network(text: Any) -> bool:
    return bool(_TRANSIENT_NET_RE.search(str(text or "")))


# ---------------------------------------------------------------------------
# 通用小工具
# ---------------------------------------------------------------------------

def _row_get(row: Any, key: str) -> Any:
    if row is None:
        return None
    if isinstance(row, Mapping):
        return row.get(key)
    try:
        return row[key]
    except (KeyError, IndexError, TypeError):
        return None


def _is_truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    return str(value or "").strip().lower() in ("1", "true", "yes", "on", "y")


def _clip(text: Any, limit: int = 400) -> str:
    s = re.sub(r"\s+", " ", "" if text is None else str(text)).strip()
    if len(s) <= limit:
        return s
    return s[: max(0, limit - 1)] + "…"


def _wall_now(config: Optional[Config]) -> datetime:
    """当前真实时钟（测试可 patch 模拟发布耗时）。"""
    tz_name = getattr(config, "tz", None) if config is not None else None
    return datetime.now(get_tz(tz_name))


def _now_dt(now: Any, config: Optional[Config]) -> datetime:
    tz_name = getattr(config, "tz", None) if config is not None else None
    if now is None:
        return _wall_now(config)
    dt = parse_datetime(now, tz_name)
    return dt if dt is not None else _wall_now(config)


def _is_publishing_readback_error(err: Any) -> bool:
    """回读错误是否属于「帖子发布中」类临时状态（值得退避重试）。"""
    s = str(err or "")
    return any(marker in s for marker in READBACK_PUBLISHING_MARKERS)


def _iso(dt: datetime, config: Optional[Config]) -> str:
    tz_name = getattr(config, "tz", None) if config is not None else None
    return to_iso(dt, tz_name) or now_iso(tz_name)


def _parse_hhmm(value: Any) -> Optional[Tuple[int, int]]:
    m = re.match(r"^\s*(\d{1,2})[:：](\d{2})(?::\d{2})?\s*$", str(value or ""))
    if not m:
        return None
    hh, mm = int(m.group(1)), int(m.group(2))
    if hh > 23 or mm > 59:
        return None
    return hh, mm


def is_quiet_hours(now_dt: datetime, quiet_start: Any, quiet_end: Any) -> bool:
    """判断 now_dt 是否处于静默时段（支持跨零点，起止相同视为无静默）。"""
    s = _parse_hhmm(quiet_start)
    e = _parse_hhmm(quiet_end)
    if s is None or e is None or s == e:
        return False
    cur = now_dt.hour * 60 + now_dt.minute
    start = s[0] * 60 + s[1]
    end = e[0] * 60 + e[1]
    if start < end:
        return start <= cur < end
    return cur >= start or cur < end


def extract_cash_tags(text: Any) -> List[str]:
    """从正文提取 $币种 标签（去重、保持出现顺序、转大写）。"""
    tags: List[str] = []
    seen = set()
    for m in _CASH_TAG_RE.finditer(str(text or "")):
        tag = m.group(1).upper()
        if tag not in seen:
            seen.add(tag)
            tags.append(tag)
    return tags


def extract_activity_keys(output: Any) -> List[str]:
    """从 orbit post --dry-run 输出中提取所有 activityKey 值。"""
    return _ACTIVITY_KEY_RE.findall(str(output or ""))


def extract_content_id(output: Any) -> str:
    """从 orbit post 输出中解析回读用的 contentId；解析不到返回空串。"""
    text = str(output or "")
    m = _CONTENT_ID_LINE_RE.search(text)
    if m:
        cid = m.group(1).strip().strip('",')
        if cid and not cid.startswith("<"):
            return cid
    # 优先解析响应 JSON 里的 data.contentId，避免误取请求体字段
    search_text = text
    if "== 响应 ==" in text:
        search_text = text.split("== 响应 ==", 1)[1]
    for pattern in (
        r'"data"\s*:\s*\{[^{}]*?"contentId"\s*:\s*"?([A-Za-z0-9_-]+)"?',
        r'"contentId"\s*:\s*"(\d+)"',
        r'"contentId"\s*:\s*(\d+)',
        r'"data"\s*:\s*\{[^{}]*?"id"\s*:\s*"?([A-Za-z0-9_-]{4,})"?',
    ):
        m2 = re.search(pattern, search_text, re.S)
        if m2:
            cid = m2.group(1).strip()
            if cid and not cid.startswith("<"):
                return cid
    m3 = _CONTENT_ID_JSON_RE.search(search_text)
    if m3:
        cid = m3.group(1).strip()
        if cid and not cid.startswith("<"):
            return cid
    return ""


def _looks_login_invalid(text: Any) -> bool:
    return bool(_LOGIN_INVALID_RE.search(str(text or "")))


def _topic_info_alive(info: Any) -> bool:
    """判断 orbit.api.topic_info 返回值是否说明话题仍在线（与 pipeline 口径一致）。"""
    if not info:
        return False
    if isinstance(info, Mapping):
        for key in ("isAlive", "is_alive", "online", "alive", "status"):
            if key in info and info[key] is not None:
                val = info[key]
                if isinstance(val, bool):
                    return val
                if isinstance(val, (int, float)):
                    return bool(val)
                if isinstance(val, str):
                    s = val.strip().lower()
                    if s in ("1", "true", "yes", "alive", "online", "ok", "active"):
                        return True
                    if s in ("0", "false", "no", "dead", "offline", "off", "removed", "inactive"):
                        return False
        if any(info.get(k) not in (None, "") for k in ("id", "topicId", "activityKey", "title")):
            return True
        return False
    return bool(info)


# ---------------------------------------------------------------------------
# 子进程调用（支持注入 runner 便于离线单测）
# ---------------------------------------------------------------------------

def _default_runner(cmd: List[str], *, cwd: Optional[str] = None, env: Optional[Dict[str, str]] = None,
                    timeout: Optional[float] = None) -> Any:
    return subprocess.run(
        cmd,
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def _call_runner(
    runner: Optional[Callable[..., Any]],
    cmd: List[str],
    config: Config,
    *,
    timeout: float = DEFAULT_TIMEOUT_SEC,
) -> Dict[str, Any]:
    """统一调用 runner / subprocess，并把结果规范成
    {returncode, stdout, stderr, output, error, timed_out}。
    """
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    if not env.get("OKX_PROXY") and getattr(config, "okx_proxy", ""):
        env["OKX_PROXY"] = str(config.okx_proxy)
    cwd = str(config.root_dir)
    runner_fn = runner or _default_runner

    try:
        if runner is None:
            proc = _default_runner(cmd, cwd=cwd, env=env, timeout=timeout)
        else:
            # 根据注入函数的签名只传它接受的参数，兼容 (cmd) / (cmd, cwd=...) 等写法
            kwargs: Dict[str, Any] = {}
            target_for_sig = runner_fn
            side_effect = getattr(runner_fn, "side_effect", None)
            if callable(side_effect):
                target_for_sig = side_effect
            try:
                sig = inspect.signature(target_for_sig)
            except (TypeError, ValueError):
                sig = None
            if sig is None:
                proc = runner_fn(cmd, cwd=cwd, env=env, timeout=timeout)
            else:
                params = sig.parameters
                has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
                for key, value in (("cwd", cwd), ("env", env), ("timeout", timeout)):
                    if has_var_kw or key in params:
                        kwargs[key] = value
                proc = runner_fn(cmd, **kwargs)
    except subprocess.TimeoutExpired as e:
        return {
            "returncode": None,
            "stdout": "",
            "stderr": "",
            "output": f"命令超时（{timeout}s）",
            "error": f"TimeoutExpired: {e}",
            "timed_out": True,
        }
    except Exception as e:  # noqa: BLE001
        return {
            "returncode": None,
            "stdout": "",
            "stderr": "",
            "output": "",
            "error": f"{type(e).__name__}: {e}",
            "timed_out": False,
        }

    return _normalize_proc_result(proc)


def _to_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return str(value)


def _normalize_proc_result(proc: Any) -> Dict[str, Any]:
    if isinstance(proc, Mapping):
        rc = proc.get("returncode", proc.get("code", 0))
        raw_stdout = proc.get("stdout")
        if raw_stdout is None:
            raw_stdout = proc.get("output", "")
        raw_stderr = proc.get("stderr")
        stdout = _to_text(raw_stdout)
        stderr = _to_text(raw_stderr)
        error = _to_text(proc.get("error", ""))
    elif isinstance(proc, (tuple, list)):
        rc = proc[0] if len(proc) > 0 else 0
        stdout = _to_text(proc[1]) if len(proc) > 1 else ""
        stderr = _to_text(proc[2]) if len(proc) > 2 else ""
        error = ""
    elif isinstance(proc, (str, bytes)) and not hasattr(proc, "returncode"):
        rc = 0
        stdout = _to_text(proc)
        stderr = ""
        error = ""
    else:
        rc = getattr(proc, "returncode", 0)
        raw_stdout = getattr(proc, "stdout", None)
        if raw_stdout is None:
            raw_stdout = getattr(proc, "output", "")
        stdout = _to_text(raw_stdout)
        stderr = _to_text(getattr(proc, "stderr", ""))
        error = ""
    try:
        rc_int = int(rc) if rc is not None else None
    except (TypeError, ValueError):
        rc_int = None
    output = stdout
    if stderr:
        output = (stdout + ("\n" if stdout and not stdout.endswith("\n") else "") + stderr)
    return {
        "returncode": rc_int,
        "stdout": stdout,
        "stderr": stderr,
        "output": output,
        "error": error,
        "timed_out": False,
    }


def run_orbit_command(
    runner: Optional[Callable[..., Any]],
    cmd: List[str],
    config: Config,
    *,
    timeout: float = DEFAULT_TIMEOUT_SEC,
) -> Dict[str, Any]:
    """执行 orbit CLI 子进程（公开辅助，供 replies 等复用）。"""
    return _call_runner(runner, cmd, config, timeout=timeout)


def _result_ok(res: Mapping[str, Any]) -> bool:
    if res.get("error") and res.get("returncode") is None:
        return False
    if res.get("timed_out"):
        return False
    if res.get("returncode") != 0:
        return False
    if _OK_FALSE_RE.search(str(res.get("output") or "")):
        return False
    return True


def _proc_error_text(res: Mapping[str, Any]) -> str:
    if res.get("error"):
        return str(res.get("error"))
    output = _clip(res.get("output") or "", 300)
    rc = res.get("returncode")
    return f"退出码 {rc}：{output}" if output else f"退出码 {rc}"


# ---------------------------------------------------------------------------
# 命令构造与登录态检查
# ---------------------------------------------------------------------------

def _row_has_key(row: Any, key: str) -> bool:
    """安全判断行对象是否存在指定列（dict / sqlite3.Row / 其它行对象）。"""
    if row is None:
        return False
    if isinstance(row, Mapping):
        return key in row
    try:
        return key in row.keys()  # type: ignore[union-attr]
    except Exception:  # noqa: BLE001
        return False


def _resolve_plugin_file(post: Any, config: Config) -> Optional[str]:
    """解析可选插件卡文件路径：优先显式字段，其次 drafts/plugin_prediction_<eventId>.json。

    注意：``plugin_file`` / ``plugin_path`` 不是 posts 表字段，仅在行对象确实带有该键时才读取，
    避免访问不存在的列（兼容 dict / sqlite3.Row）。
    """
    for key in ("plugin_file", "plugin_path"):
        if not _row_has_key(post, key):
            continue
        val = _row_get(post, key)
        if val and str(val).strip():
            rel = Path(str(val).strip())
            full = rel if rel.is_absolute() else Path(config.root_dir) / rel
            if full.is_file():
                return rel.as_posix() if not rel.is_absolute() else str(full)
    event_id = _row_get(post, "prediction_event_id")
    if event_id is not None and str(event_id).strip():
        eid = str(event_id).strip()
        # 兼容直接存了路径的情况
        if eid.endswith(".json") or "/" in eid or "\\" in eid:
            rel = Path(eid)
            full = rel if rel.is_absolute() else Path(config.root_dir) / rel
            if full.is_file():
                return rel.as_posix() if not rel.is_absolute() else str(full)
        rel = Path("drafts") / f"plugin_prediction_{eid}.json"
        if (Path(config.root_dir) / rel).is_file():
            return rel.as_posix()
    return None


def build_post_command(
    post: Any,
    config: Config,
    text_file: Any,
    *,
    publish_id: Optional[str] = None,
    dry_run: bool = False,
) -> List[str]:
    """组装 `python -m orbit post ...` 命令参数列表。"""
    text = str(_row_get(post, "final_text") or "")
    cmd: List[str] = [sys.executable, "-m", "orbit", "post", "--text-file", str(text_file)]
    for tag in extract_cash_tags(text):
        cmd.extend(["--cash-tag", tag])

    topic_title = str(_row_get(post, "topic_title") or "").strip().lstrip("#").strip()
    topic_id = _row_get(post, "topic_id")
    topic_id_s = str(topic_id).strip() if topic_id not in (None, "") else ""
    if topic_title:
        cmd.extend(["--topic", topic_title])
    if topic_id_s:
        cmd.extend(["--topic-id", topic_id_s])

    for img in media_mod.parse_image_paths(post):
        cmd.extend(["--image", img])

    plugin = _resolve_plugin_file(post, config)
    if plugin:
        cmd.extend(["--plugin-file", plugin])

    if publish_id:
        cmd.extend(["--publish-id", str(publish_id)])
    if dry_run:
        cmd.append("--dry-run")
    else:
        cmd.append("--yes")
    return cmd


def _normalize_login_result(raw_res: Any) -> Dict[str, Any]:
    """把 health.check_login / 自定义 health_checker 的结果标准化为
    {ok, logged_in, token_invalid_805, can_post, detail}。
    """
    res: Any = raw_res
    if isinstance(res, Mapping) and isinstance(res.get("checks"), list):
        for chk in res["checks"]:
            if isinstance(chk, Mapping) and chk.get("name") == "orbit_login":
                res = chk
                break
    if not isinstance(res, Mapping):
        return {
            "ok": False, "logged_in": None, "token_invalid_805": False,
            "can_post": None, "detail": f"登录态检查返回异常：{type(res).__name__}",
        }
    raw = res.get("raw") if isinstance(res.get("raw"), Mapping) else {}
    status = str(res.get("status") or "").strip().lower()
    logged_in = res.get("logged_in", raw.get("logged_in"))
    token_805 = res.get("token_invalid_805", raw.get("token_invalid_805", False))
    can_post = res.get("can_post", raw.get("can_post"))
    detail = str(res.get("detail") or "")

    ok = True
    if res.get("ok") is False:
        ok = False
    if status and status != "ok":
        ok = False
    if logged_in is False:
        ok = False
    if token_805:
        ok = False
    if can_post is False:
        ok = False
    if can_post is None and status and status != "ok":
        ok = False
    if not detail:
        if not ok:
            detail = "登录态检查未通过"
        else:
            detail = "已登录且可发帖（canPost=True）"
    return {
        "ok": ok,
        "logged_in": logged_in,
        "token_invalid_805": bool(token_805),
        "can_post": can_post,
        "detail": detail,
        "raw_status": status,
        "name": res.get("name"),
    }


def _call_health_checker(health_checker: Callable[..., Any], conn: sqlite3.Connection,
                         config: Config) -> Any:
    try:
        sig = inspect.signature(health_checker)
    except (TypeError, ValueError):
        return health_checker(config)
    params = list(sig.parameters.values())
    has_var_pos = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params)
    positional = [
        p for p in params
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    if has_var_pos or len(positional) == 1:
        return health_checker(config)
    if len(positional) >= 2:
        return health_checker(conn, config)
    return health_checker()


def _run_login_check(
    config: Config,
    health_checker: Optional[Any],
    conn: Optional[sqlite3.Connection] = None,
) -> Dict[str, Any]:
    try:
        if health_checker is None:
            res = health_mod.check_login(config)
        elif callable(health_checker):
            res = (
                _call_health_checker(health_checker, conn, config)
                if conn is not None else health_checker(config)
            )
        else:
            res = health_checker
    except Exception as e:  # noqa: BLE001
        return {
            "ok": False, "logged_in": None, "token_invalid_805": False,
            "can_post": None, "detail": f"登录态检查异常：{type(e).__name__}: {_clip(e, 200)}",
        }
    return _normalize_login_result(res)


# ---------------------------------------------------------------------------
# 活动告警 / 回读
# ---------------------------------------------------------------------------

def _alert(
    conn: sqlite3.Connection,
    dedupe_key: str,
    level: str,
    title: str,
    body: str,
    *,
    now_s: str,
) -> Optional[int]:
    try:
        return dbmod.enqueue_alert(
            conn, dedupe_key, level=level, title=title, body=body,
            channel="telegram", now=now_s,
        )
    except Exception:  # noqa: BLE001
        return None


def _last_published_dt(conn: sqlite3.Connection, exclude_post_id: int) -> Optional[datetime]:
    rows = conn.execute(
        "SELECT id, actual_at FROM posts WHERE status = 'published' AND id != ? "
        "AND actual_at IS NOT NULL AND TRIM(actual_at) != ''",
        (int(exclude_post_id),),
    ).fetchall()
    latest: Optional[datetime] = None
    for r in rows:
        dt = parse_datetime(r["actual_at"])
        if dt is None:
            continue
        if latest is None or dt > latest:
            latest = dt
    return latest


def _read_int_setting(conn: sqlite3.Connection, key: str, default: int) -> int:
    raw = dbmod.get_setting(conn, key, str(default))
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        return default


def _maybe_stop_harness_chrome(config: Config, *, enabled: bool = True) -> None:
    """best-effort 关闭 Agent Chrome（复用 capture.stop_chrome，尊重自动关闭配置）。"""
    if not enabled:
        return
    try:
        capture_mod.stop_chrome(config)
    except Exception:  # noqa: BLE001
        pass


# ---------------------------------------------------------------------------
# 主入口
# ---------------------------------------------------------------------------

def publish_post(
    conn: sqlite3.Connection,
    config: Config,
    post_id: Any,
    *,
    force_publish: bool = False,
    runner: Optional[Callable[..., Any]] = None,
    api_client: Any = None,
    health_checker: Optional[Any] = None,
    readback_delay_sec: float = 12.0,
    now: Any = None,
    close_chrome: bool = True,
    timeout: float = DEFAULT_TIMEOUT_SEC,
    chrome_checker: Optional[Callable[..., Any]] = None,
    chrome_starter: Optional[Callable[..., Any]] = None,
    chrome_stopper: Optional[Callable[..., Any]] = None,
    sleep_fn: Optional[Callable[[float], Any]] = None,
) -> Dict[str, Any]:
    """执行一条 ready 帖子的安全发布流程，返回结构化结果。

    真实发布（未注入 runner / health_checker）时，会在登录态检查前确保
    Agent Chrome（CDP）可用：不可用则自动启动；无论后续成功或被拦截，
    本次流程结束都会 best-effort 关闭 Chrome（可用 chrome_checker /
    chrome_starter / chrome_stopper 注入离线测试）。
    """
    started_iso = now_iso(getattr(config, "tz", None))
    started_mono = time.monotonic()
    sleep = sleep_fn or time.sleep
    now_dt = _now_dt(now, config)
    now_s = _iso(now_dt, config)
    checks: List[Dict[str, Any]] = []
    gate_warnings: List[str] = []
    alerts_created = 0
    chrome_used = False
    attempted = False
    chrome_closed = False

    try:
        pid = int(post_id)
    except (TypeError, ValueError):
        return {"status": "error", "ok": False, "post_id": post_id, "reason": "invalid_post_id",
                "errors": [f"无效的帖子 ID：{post_id}"], "checks": checks}

    def _record_step(status: str, summary: str, error_text: Optional[str] = None) -> None:
        try:
            dbmod.record_step_run(
                conn, STEP_PUBLISH, post_id=pid,
                started_at=started_iso, finished_at=now_iso(getattr(config, "tz", None)),
                duration_ms=max(0, int((time.monotonic() - started_mono) * 1000)),
                status=status, summary=_clip(summary, 500),
                error_text=_clip(error_text, 1200) if error_text else None,
            )
        except Exception:  # noqa: BLE001
            pass

    def _close_chrome_once() -> None:
        """本次流程使用过/尝试过 Chrome 时，best-effort 关闭一次（幂等，所有出口都会调用）。

        等待用户登录期间（settings.login_wait_state 未过期）不关闭，窗口留给用户登录。
        """
        nonlocal chrome_closed
        if chrome_closed:
            return
        if not close_chrome or not (attempted or chrome_used):
            return
        if health_mod.get_login_wait(conn):
            # 等待登录中：Chrome 保留打开，由调度器 tick 轮询登录是否恢复
            return
        chrome_closed = True
        if chrome_stopper is not None:
            try:
                capture_mod._call_hook(chrome_stopper, config)
            except Exception:  # noqa: BLE001
                pass
        elif runner is None:
            _maybe_stop_harness_chrome(config, enabled=close_chrome)

    def _finish(status: str, ok: bool, reason: Optional[str], errors: List[str], **extra: Any) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "status": status,
            "ok": bool(ok),
            "post_id": pid,
            "reason": reason,
            "errors": errors,
            "warnings": list(gate_warnings),
            "checks": checks,
            "alerts_created": alerts_created,
            "checked_at": now_s,
        }
        out.update(extra)
        step_status = "ok" if status == "published" else ("error" if status in ("failed", "error") else "skipped")
        summary = reason or status
        if status == "published":
            summary = f"发布成功 content_id={out.get('content_id') or '-'}"
        _record_step(step_status, summary, "; ".join(errors) if errors else None)
        _close_chrome_once()
        return out

    def _check(name: str, ok: bool, detail: str) -> bool:
        checks.append({"name": name, "ok": bool(ok), "detail": detail})
        return bool(ok)

    def _block(reason: str, message: str, *, persist_error: bool = False,
               alert_key: Optional[str] = None, alert_title: Optional[str] = None,
               alert_level: str = "error", **extra: Any) -> Dict[str, Any]:
        nonlocal alerts_created
        if persist_error:
            try:
                conn.execute(
                    "UPDATE posts SET last_error = ?, updated_at = ? WHERE id = ?",
                    (_clip(message, 1000), now_s, pid),
                )
                conn.commit()
            except Exception:  # noqa: BLE001
                pass
        if alert_key:
            aid = _alert(conn, alert_key, alert_level, alert_title or message,
                         message, now_s=now_s)
            if aid is not None:
                alerts_created += 1
        return _finish("blocked", False, reason, [message], **extra)

    # --- 读取帖子 ---------------------------------------------------------
    post = conn.execute("SELECT * FROM posts WHERE id = ?", (pid,)).fetchone()
    if post is None:
        return _finish("error", False, "post_not_found", [f"帖子不存在：{pid}"])

    # --- 门禁 1：暂停开关 -------------------------------------------------
    paused_raw = dbmod.get_setting(conn, "paused", dbmod.DEFAULT_SETTINGS.get("paused", "0"))
    if not _check("paused", not _is_truthy(paused_raw), f"paused={paused_raw}"):
        return _block("paused", f"自动化已暂停（settings.paused={paused_raw}）")

    # --- 门禁 2：发布模式 -------------------------------------------------
    mode_raw = dbmod.get_setting(
        conn, "publish_mode", dbmod.DEFAULT_SETTINGS.get("publish_mode", "draft_only")
    )
    mode = str(mode_raw or "draft_only").strip().lower()
    mode_ok = force_publish or mode in AUTO_PUBLISH_MODES
    if not _check("publish_mode", mode_ok,
                  f"publish_mode={mode_raw}" + ("，force_publish=True" if force_publish else "")):
        return _block(
            "publish_mode",
            f"当前发布模式为 {mode_raw}（非自动发布）；如需强制发布请使用 --force-publish",
        )

    # --- 门禁 3：帖子状态与正文 -------------------------------------------
    status_raw = str(_row_get(post, "status") or "")
    status_ok = status_raw == "ready"
    if not _check("status_ready", status_ok, f"status={status_raw}"):
        return _block("status_not_ready", f"帖子状态为 {status_raw}，仅允许发布 ready 状态的帖子")
    final_text = str(_row_get(post, "final_text") or "").strip()
    if not _check("final_text", bool(final_text), f"final_text 长度={len(final_text)}"):
        return _block("final_text_empty", "帖子 final_text 为空，拒绝发布")
    # 长文试验帖（post_kind=long）：先看人工审核状态（TG 通过后才走 orbit article 发布）；
    # 未经审核的长文不在自动发布循环里处理。
    post_kind = str(_row_get(post, "post_kind") or "short").strip().lower()
    approval_status = str(_row_get(post, "approval_status") or "").strip().lower()
    if post_kind == "long" and approval_status == "pending":
        return _block(
            "awaiting_approval",
            "长文待人工审核：请在 TG 长文审核消息里点「通过并发布」或「不发」",
        )
    # 长文试验帖（post_kind=long）超过短帖发布器上限时提前拦截并说明原因，避免 orbit post  cryptic 失败
    long_js_len = len(final_text.encode("utf-16-le")) // 2 if final_text else 0
    if post_kind == "long" and long_js_len > 500:
        return _block(
            "long_post_requires_article",
            f"长文试验帖（post_kind=long，{long_js_len} 字）超过短帖发布器上限 500 字："
            "orbit post 仅支持短帖，请人工用 orbit article 发布或保留 ready 供审阅",
        )

    # --- 门禁 4：静默时段 -------------------------------------------------
    quiet_start = dbmod.get_setting(conn, "quiet_start", dbmod.DEFAULT_SETTINGS.get("quiet_start", "00:00"))
    quiet_end = dbmod.get_setting(conn, "quiet_end", dbmod.DEFAULT_SETTINGS.get("quiet_end", "07:30"))
    in_quiet = is_quiet_hours(now_dt, quiet_start, quiet_end)
    if not _check("quiet_hours", not in_quiet,
                  f"now={now_dt.strftime('%H:%M')} quiet={quiet_start}..{quiet_end}"):
        return _block("quiet_hours", f"当前处于静默时段 {quiet_start}–{quiet_end}（{now_dt.strftime('%H:%M')}）")

    # --- 门禁 5：距上一篇发布的间隔 ---------------------------------------
    min_interval = max(
        MIN_INTERVAL_FLOOR_MIN,
        _read_int_setting(conn, "min_interval_min", 25),
    )
    last_dt = _last_published_dt(conn, pid)
    if last_dt is None:
        interval_ok = True
        interval_detail = f"无历史已发布帖子，要求间隔 ≥{min_interval} 分钟"
    else:
        elapsed_min = (now_dt - last_dt).total_seconds() / 60.0
        interval_ok = elapsed_min >= float(min_interval)
        interval_detail = f"距上一篇 {elapsed_min:.1f} 分钟（要求 ≥{min_interval} 分钟）"
    if not _check("min_interval", interval_ok, interval_detail):
        return _block("min_interval", f"距上一篇已发布帖子不足 {min_interval} 分钟：{interval_detail}")

    # --- 门禁 6：配图校验 -------------------------------------------------
    image_paths = media_mod.parse_image_paths(post)
    has_images_flag = _is_truthy(_row_get(post, "has_images"))
    if image_paths:
        img_res = media_mod.validate_images(image_paths, base_dir=config.root_dir)
        img_ok = bool(img_res.get("ok"))
        img_errs = list(img_res.get("errors") or [])
        if not _check("images", img_ok, f"{len(image_paths)} 张" + ("" if img_ok else "：" + "; ".join(img_errs))):
            return _block("image_invalid", "配图校验未通过：" + ("; ".join(img_errs) or "未知错误"))
        if has_images_flag and len(image_paths) < 2:
            gate_warnings.append(f"has_images=1 但只配了 {len(image_paths)} 张图（规范建议 2 张互补）")
    elif has_images_flag:
        _check("images", False, "has_images=1 但无配图")
        return _block(
            "images_missing",
            "帖子标记需要配图（has_images=1）但未提供有效配图，拒绝按无配图发布（帖子保持 ready）",
        )
    else:
        _check("images", True, "无配图（has_images=0）")

    # --- 门禁 7：登录态检查 -----------------------------------------------
    # 登录态检查（orbit whoami）与后续 dry-run / 发布都依赖 Agent Chrome（CDP 9333）。
    # 自动截图后 Chrome 可能已被关闭，这里在真实发布流程里先确保 Chrome 可用
    # （不可用则自动启动，并复用 capture 的 checker/starter/stopper 钩子便于离线测试）。
    ensure_needed = chrome_checker is not None or (runner is None and health_checker is None)
    chrome_was_running = False
    if ensure_needed:
        chrome_used = True
        try:
            chrome_was_running = bool(
                capture_mod._call_hook(
                    chrome_checker or capture_mod.default_chrome_checker, config
                )
            )
        except Exception:  # noqa: BLE001
            chrome_was_running = False
        try:
            chrome_ok, chrome_err = capture_mod.ensure_chrome(
                config, runner=None,
                chrome_checker=chrome_checker, chrome_starter=chrome_starter,
            )
        except Exception as e:  # noqa: BLE001
            chrome_ok, chrome_err = False, f"{type(e).__name__}: {e}"
        if not _check(
            "chrome_cdp", chrome_ok,
            chrome_err or ("CDP 可用" if chrome_ok else "CDP 不可达"),
        ):
            return _block(
                "chrome_unavailable",
                f"Agent Chrome 未就绪，无法发帖：{chrome_err or 'CDP 不可达'}（帖子保持 ready）",
                persist_error=True,
                alert_key=f"publish_chrome_unavailable:{pid}",
                alert_title=f"发布前 Chrome 未就绪：post #{pid}（保持 ready）",
                alert_level="error",
                post_status="ready",
            )
    login = _run_login_check(config, health_checker, conn=conn)
    if not _check("login", login["ok"], login["detail"]):
        verdict = health_mod.login_probe_verdict(login)
        needs_login = bool(verdict.get("needs_login"))
        reason = "login_invalid" if (login.get("token_invalid_805") or login.get("logged_in") is False) else "cannot_post"
        msg = f"登录态检查未通过：{login['detail']}（帖子保持 ready，恢复登录后可续发）"
        if needs_login and chrome_used:
            # 明确是登录态问题：Chrome 保留打开 + 进入等待登录状态，
            # 由调度器 tick 轮询直到用户登录成功（只通知，不自动补发）。
            # 已在等待中就不重写状态（避免每次重试都重置超时截止时间）。
            existing = health_mod.get_login_wait(conn)
            existing_dl = None
            if existing:
                existing_dl = parse_datetime(str(existing.get("deadline") or ""))
            fresh_wait = bool(existing is not None and (existing_dl is None or existing_dl > now_dt))
            if not fresh_wait:
                try:
                    health_mod.set_login_wait(
                        conn,
                        now_s=now_s,
                        timeout_min=health_mod.login_wait_timeout_min(conn),
                        source=f"publish:{pid}",
                        started_by_us=bool(chrome_used and not chrome_was_running),
                        detail=str(login.get("detail") or ""),
                    )
                except Exception:  # noqa: BLE001
                    pass
            msg += (
                "\n自动化 Chrome 已保留打开，请到任务栏点开自动化 Chrome 窗口，"
                "在 okx.com 登录；登录成功后会自动检测并通知。"
            )
        return _block(
            reason, msg, persist_error=True,
            alert_key=f"publish_login_invalid:{pid}",
            alert_title=f"发帖登录态失效：post #{pid}（保持 ready）",
            alert_level="error",
            post_status="ready",
        )

    # --- 门禁 8：话题存活检查 ---------------------------------------------
    topic_id = _row_get(post, "topic_id")
    topic_id_s = str(topic_id).strip() if topic_id not in (None, "") else ""
    if topic_id_s:
        client = api_client or orbit_api
        try:
            info = client.topic_info(topic_id_s)
        except Exception as e:  # noqa: BLE001
            if not _check("topic", False, f"topic_info({topic_id_s}) 异常：{_clip(e, 160)}"):
                return _block("topic_check_failed", f"话题线上校验失败：{_clip(e, 200)}")
            info = None
        alive = _topic_info_alive(info)
        if not _check("topic", alive, f"topic_id={topic_id_s} alive={alive}"):
            return _block("topic_dead", f"话题疑似已下架：{topic_id_s}（topic_info 校验未通过）")
    else:
        topic_title_only = str(_row_get(post, "topic_title") or "").strip().lstrip("#").strip()
        if topic_title_only:
            _check(
                "topic", True,
                f"仅有 topic_title=「{topic_title_only}」（无 topic_id）：只传 --topic，activityKey 可能为空",
            )
            gate_warnings.append(
                f"话题「{topic_title_only}」只有标题没有 topic_id：dry-run 可能无法校验 activityKey，建议补 topic_id"
            )
        else:
            _check("topic", True, "无话题")

    # --- 门禁 9：dry-run 校验 activityKey ---------------------------------
    tmp_dir_obj: Optional[tempfile.TemporaryDirectory] = None
    try:
        tmp_dir_obj = tempfile.TemporaryDirectory(prefix="orbit_publish_")
        tmp_text_file = Path(tmp_dir_obj.name) / f"post_{pid}.md"
        tmp_text_file.write_bytes(final_text.encode("utf-8"))

        dry_cmd = build_post_command(post, config, tmp_text_file, publish_id=None, dry_run=True)
        dry_res = run_orbit_command(runner, dry_cmd, config, timeout=timeout)
        dry_ok = _result_ok(dry_res)
        dry_detail = "dry-run 通过" if dry_ok else _proc_error_text(dry_res)
        if not dry_ok:
            _check("dry_run", False, dry_detail)
            return _block("dry_run_failed", f"dry-run 校验失败：{dry_detail}")
        _check("dry_run", True, "dry-run 通过")
        if topic_id_s or str(_row_get(post, "topic_title") or "").strip():
            keys = extract_activity_keys(dry_res.get("output"))
            if not any(k.strip() for k in keys):
                _check("activity_key", False, "dry-run 输出中 activityKey 为空")
                return _block(
                    "activity_key_empty",
                    "dry-run 校验失败：话题 activityKey 为空（话题标签可能未生效）",
                )
            _check("activity_key", True, "activityKey 非空")

        # --- 生成/复用幂等 publish_id，并标记 publishing -------------------
        publish_id = str(_row_get(post, "publish_id") or "").strip()
        if not publish_id:
            publish_id = str(uuid.uuid4())
            conn.execute(
                "UPDATE posts SET publish_id = ?, updated_at = ? WHERE id = ?",
                (publish_id, now_s, pid),
            )
            conn.commit()
        conn.execute(
            "UPDATE posts SET status = 'publishing', last_error = NULL, updated_at = ? WHERE id = ?",
            (now_s, pid),
        )
        conn.commit()

        pub_cmd = build_post_command(post, config, tmp_text_file, publish_id=publish_id, dry_run=False)
        attempted = True
        pub_res = run_orbit_command(runner, pub_cmd, config, timeout=timeout)
        pub_ok = _result_ok(pub_res)
        output_text = str(pub_res.get("output") or "")
        if pub_ok and _looks_login_invalid(output_text):
            pub_ok = False

        if not pub_ok:
            err_text = _proc_error_text(pub_res)
            login_invalid = _looks_login_invalid(output_text) or _looks_login_invalid(err_text)
            if login_invalid:
                alert_id = _alert(
                    conn, f"publish_login_invalid:{pid}", "error",
                    f"发帖登录态失效：post #{pid}（保持 ready）",
                    f"publish_id={publish_id}；{err_text}",
                    now_s=now_s,
                )
                if alert_id is not None:
                    alerts_created += 1
                conn.execute(
                    "UPDATE posts SET status = 'ready', last_error = ?, updated_at = ? WHERE id = ?",
                    (_clip(f"登录态失效，保留 ready：{err_text}", 1000), now_s, pid),
                )
                conn.commit()
                return _finish(
                    "failed", False, "login_invalid", [f"发布失败（登录失效，保留 ready）：{err_text}"],
                    publish_id=publish_id, post_status="ready",
                )
            # 暂时性网络/接口超时（如代理节点变慢导致门禁接口 10 秒超时）：
            # orbit post 退出码 2 = 发布前校验/门禁/登录检查未通过，请求尚未提交；
            # 不能把帖子判死为 failed，保留 ready 让下一个调度 tick 自动重试。
            if pub_res.get("returncode") == 2 and _looks_transient_network(err_text):
                conn.execute(
                    "UPDATE posts SET status = 'ready', updated_at = ? WHERE id = ?",
                    (now_s, pid),
                )
                conn.commit()
                return _block(
                    "transient_network",
                    f"发布暂未成功（网络/接口超时，尚未提交，保留 ready 自动重试）：{err_text}",
                    persist_error=True,
                    alert_key=f"publish_transient:{pid}",
                    alert_title=f"发帖暂时失败（网络超时，保持 ready 稍后自动重试）：post #{pid}",
                    alert_level="warn",
                    post_status="ready",
                )
            alert_id = _alert(
                conn, f"publish_failed:{pid}", "error",
                f"发布失败：post #{pid}",
                f"publish_id={publish_id}；{err_text}",
                now_s=now_s,
            )
            if alert_id is not None:
                alerts_created += 1
            conn.execute(
                "UPDATE posts SET status = 'failed', last_error = ?, updated_at = ? WHERE id = ?",
                (_clip(err_text, 1000), now_s, pid),
            )
            conn.commit()
            return _finish(
                "failed", False, "publish_failed", [f"发布失败：{err_text}"],
                publish_id=publish_id, post_status="failed",
            )

        # --- 发布成功：解析 contentId 并延迟回读 --------------------------
        content_id = extract_content_id(output_text)
        # actual_at 以实际发布完成时刻为准：生产路径（now=None）取当前时钟；
        # 显式传入 now 的测试/回放沿用注入时间（gate/间隔判断仍用 now_s）。
        actual_at = _iso(_wall_now(config), config) if now is None else now_s
        info: Dict[str, Any] = {}
        raw_detail: Any = None
        topic_alive: Optional[int] = None
        readback_error: Optional[str] = None
        readback_retries = 0

        if content_id:
            delay = float(readback_delay_sec) if readback_delay_sec is not None else 0.0
            if delay > 0:
                sleep(delay)
            client = api_client or orbit_api
            retry_delays = list(READBACK_RETRY_DELAYS)
            while True:
                try:
                    raw_detail = client.content_detail(content_id)
                    info = metrics_mod.extract_detail(raw_detail)
                    topic_alive = metrics_mod.topic_alive_from_detail(
                        info.get("topics"), _row_get(post, "topic_id"),
                        _row_get(post, "topic_title"), conn,
                    )
                    readback_error = None
                    break
                except Exception as e:  # noqa: BLE001
                    readback_error = f"{type(e).__name__}: {e}"
                    if (
                        readback_retries < len(retry_delays)
                        and _is_publishing_readback_error(readback_error)
                    ):
                        # 52001「帖子发布中」：按 (5, 15, 30) 秒退避重试
                        wait_sec = retry_delays[readback_retries]
                        readback_retries += 1
                        logger.info(
                            "回读遇到临时状态（第 %d 次重试，等待 %.0fs）：%s",
                            readback_retries, wait_sec, _clip(readback_error, 160),
                        )
                        sleep(wait_sec)
                        continue
                    info = {}
                    if _looks_login_invalid(readback_error):
                        alert_id = _alert(
                            conn, f"publish_login_invalid:{pid}", "error",
                            f"发帖回读登录态失效：post #{pid}",
                            f"content_id={content_id}；{readback_error}",
                            now_s=now_s,
                        )
                        if alert_id is not None:
                            alerts_created += 1
                    break

        review_state = info.get("review_state") if info else None
        conn.execute(
            "UPDATE posts SET status = 'published', actual_at = ?, content_id = ?, "
            "publish_id = ?, review_state = COALESCE(?, review_state), "
            "topic_alive = COALESCE(?, topic_alive), last_error = ?, updated_at = ? WHERE id = ?",
            (
                actual_at,
                content_id if content_id else None,
                publish_id,
                review_state,
                topic_alive,
                _clip(f"回读失败：{readback_error}", 1000) if readback_error else None,
                now_s,
                pid,
            ),
        )
        conn.commit()
        # 发布成功后兜底确保引用的个人观点已标记 used（gate 阶段通常已标，幂等）
        try:
            from . import user_notes as user_notes_mod
            user_notes_mod.mark_post_notes_used(conn, pid, config=config, now=now_s)
        except Exception:  # noqa: BLE001
            pass

        if content_id and info:
            try:
                dbmod.add_metric(
                    conn,
                    content_id,
                    "manual",
                    post_id=pid,
                    captured_at=actual_at,
                    view_count=info.get("view_count"),
                    like_count=info.get("like_count"),
                    comment_num=info.get("comment_num"),
                    quote_num=info.get("quote_num"),
                    review_state=review_state,
                    topic_alive=topic_alive,
                    raw=raw_detail,
                )
            except Exception as e:  # noqa: BLE001
                readback_error = readback_error or f"写入首条指标失败：{e}"

        if review_state == 3:
            alert_id = _alert(
                conn, f"review_state_3:{content_id}", "error",
                f"帖子审核被拒：{content_id}",
                f"reviewState=3（post_id={pid}，publish_id={publish_id}）",
                now_s=now_s,
            )
            if alert_id is not None:
                alerts_created += 1

        if not content_id:
            alert_id = _alert(
                conn, f"publish_no_content_id:{pid}", "warn",
                f"发布返回成功但未解析到 contentId：post #{pid}",
                f"publish_id={publish_id}；请用 timeline 确认是否已发出，避免重复发布",
                now_s=now_s,
            )
            if alert_id is not None:
                alerts_created += 1

        return _finish(
            "published", True, None,
            [f"回读失败：{readback_error}"] if readback_error else [],
            content_id=content_id or None,
            publish_id=publish_id,
            post_status="published",
            actual_at=actual_at,
            review_state=review_state,
            topic_alive=topic_alive,
            readback_error=readback_error,
            readback_retries=readback_retries,
        )
    finally:
        if tmp_dir_obj is not None:
            try:
                tmp_dir_obj.cleanup()
            except Exception:  # noqa: BLE001
                pass
        _close_chrome_once()


STEP_PUBLISH_ARTICLE = "publish_article"


def build_article_command(
    title: str,
    md_file: Any,
    *,
    publish_id: Optional[str] = None,
    dry_run: bool = False,
) -> List[str]:
    """组装 `python -m orbit article ...` 命令参数列表（长文通道）。"""
    cmd: List[str] = [
        sys.executable, "-m", "orbit", "article",
        "--title", str(title), "--file", str(md_file),
    ]
    if publish_id:
        cmd.extend(["--publish-id", str(publish_id)])
    cmd.append("--dry-run" if dry_run else "--yes")
    return cmd


def publish_long_article(
    conn: sqlite3.Connection,
    config: Config,
    post_id: Any,
    *,
    runner: Optional[Callable[..., Any]] = None,
    api_client: Any = None,
    now: Any = None,
    timeout: float = DEFAULT_TIMEOUT_SEC,
    readback_delay_sec: float = 0.0,
    chrome_checker: Optional[Callable[..., Any]] = None,
    chrome_starter: Optional[Callable[..., Any]] = None,
    chrome_stopper: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    """TG 人工审核通过后发布长文（走 `orbit article` 长文通道）。

    仅用于 post_kind=long 且 approval_status=pending 的帖子：
    先 dry-run 校验 → --yes 发布（复用同一 publish_id 防重复）→ 解析 contentId →
    best-effort 回读 → posts 置 published / approval_status=approved。
    失败时保持 ready+pending，返回 error，可在 TG 再点一次「通过并发布」重试。
    """
    tz_name = getattr(config, "tz", None)
    now_dt = _now_dt(now, config)
    now_s = _iso(now_dt, config)
    started_iso = now_s
    started_mono = time.monotonic()

    def _record(status: str, summary: str, error_text: Optional[str] = None) -> None:
        try:
            dbmod.record_step_run(
                conn, STEP_PUBLISH_ARTICLE, post_id=pid,
                started_at=started_iso, finished_at=now_s,
                duration_ms=max(0, int((time.monotonic() - started_mono) * 1000)),
                status=status, summary=_clip(summary, 500),
                error_text=_clip(error_text, 1200) if error_text else None,
            )
        except Exception:  # noqa: BLE001
            pass

    try:
        pid = int(post_id)
    except (TypeError, ValueError):
        return {"status": "error", "ok": False, "post_id": post_id, "error": "无效的帖子 ID"}
    row = conn.execute("SELECT * FROM posts WHERE id = ?", (pid,)).fetchone()
    if row is None:
        return {"status": "error", "ok": False, "post_id": pid, "error": f"帖子不存在：{pid}"}
    post = dict(row)
    post_kind = str(post.get("post_kind") or "short").strip().lower()
    approval_status = str(post.get("approval_status") or "").strip().lower()
    post_status = str(post.get("status") or "").strip().lower()
    if post_kind != "long":
        return {"status": "blocked", "ok": False, "post_id": pid, "reason": "not_long",
                "error": "不是长文帖，不能走长文发布"}
    if post_status == "published" and post.get("content_id"):
        return {"status": "published", "ok": True, "post_id": pid,
                "content_id": post.get("content_id"), "already": True,
                "message": f"长文 #{pid} 已发布过（contentId={post.get('content_id')}）"}
    if approval_status != "pending":
        return {"status": "blocked", "ok": False, "post_id": pid, "reason": "not_pending",
                "error": f"审核状态为「{approval_status or '无'}」，不在待审核状态，不能发布"}
    final_text = str(post.get("final_text") or "").strip()
    if not final_text:
        return {"status": "blocked", "ok": False, "post_id": pid, "reason": "empty_text",
                "error": "正文为空，不能发布"}
    title = str(post.get("article_title") or "").strip()
    if not title:
        try:
            from . import pipeline as pipeline_mod
            title = pipeline_mod.derive_article_title(post)
        except Exception:  # noqa: BLE001
            title = f"LinLey 长文复盘 {post.get('post_date') or ''}".strip()
    publish_id = str(post.get("publish_id") or "").strip() or str(uuid.uuid4())
    # 先落 publish_id：失败重试复用同一个，避免重复发布
    conn.execute(
        "UPDATE posts SET publish_id = ?, updated_at = ? WHERE id = ?",
        (publish_id, now_s, pid),
    )
    conn.commit()

    # 真实发布路径需要 Agent Chrome（browser-harness 走页面上下文）
    chrome_used = False
    was_running = False
    if runner is None:
        chrome_used = True
        try:
            checker = chrome_checker or capture_mod.default_chrome_checker
            was_running = bool(capture_mod._call_hook(checker, config))
        except Exception:  # noqa: BLE001
            was_running = False
        try:
            chrome_ok, chrome_err = capture_mod.ensure_chrome(
                config, runner=None,
                chrome_checker=chrome_checker, chrome_starter=chrome_starter,
            )
        except Exception as e:  # noqa: BLE001
            chrome_ok, chrome_err = False, f"{type(e).__name__}: {e}"
        if not chrome_ok:
            _record("error", "长文发布前 Chrome 未就绪", chrome_err or "CDP 不可达")
            return {"status": "blocked", "ok": False, "post_id": pid,
                    "reason": "chrome_unavailable", "submitted": False,
                    "error": f"Agent Chrome 未就绪：{chrome_err or 'CDP 不可达'}"}

    tmp_dir_obj: Optional[tempfile.TemporaryDirectory] = None
    try:
        tmp_dir_obj = tempfile.TemporaryDirectory(prefix="orbit_article_")
        md_path = Path(tmp_dir_obj.name) / f"post_{pid}.md"
        md_path.write_text(final_text, encoding="utf-8")

        dry_cmd = build_article_command(title, md_path, publish_id=publish_id, dry_run=True)
        dry_res = run_orbit_command(runner, dry_cmd, config, timeout=timeout)
        if not _result_ok(dry_res):
            err = _proc_error_text(dry_res)
            _record("error", f"长文 dry-run 校验失败：{err}", err)
            return {"status": "error", "ok": False, "post_id": pid, "title": title,
                    "reason": "dry_run_failed", "submitted": False,
                    "error": f"dry-run 校验失败：{err}"}

        pub_cmd = build_article_command(title, md_path, publish_id=publish_id, dry_run=False)
        res: Dict[str, Any] = {}
        for attempt in range(len(TRANSIENT_RETRY_DELAYS) + 1):
            res = run_orbit_command(runner, pub_cmd, config, timeout=timeout)
            if _result_ok(res):
                break
            err = _proc_error_text(res)
            # 退出码 2 = 发布前校验/门禁/登录检查未通过（尚未提交），且是暂时性网络错误 → 退避重试
            if (
                res.get("returncode") != 2
                or not _looks_transient_network(err)
                or attempt >= len(TRANSIENT_RETRY_DELAYS)
            ):
                break
            time.sleep(TRANSIENT_RETRY_DELAYS[attempt])
        output_text = str(res.get("output") or "")
        if not _result_ok(res):
            err = _proc_error_text(res)
            err_clip = _clip(err, 1000)
            conn.execute(
                "UPDATE posts SET last_error = ?, updated_at = ? WHERE id = ?",
                (err_clip, now_s, pid),
            )
            conn.commit()
            login_invalid = _looks_login_invalid(err)
            returncode = res.get("returncode")
            # orbit article 退出码 2 = 发布前校验/门禁/登录检查未通过 → 请求尚未提交
            submitted = not (returncode == 2)
            if login_invalid:
                try:
                    health_mod.set_login_wait(
                        conn,
                        now_s=now_s,
                        timeout_min=health_mod.login_wait_timeout_min(conn),
                        source=f"publish_article:{pid}",
                        started_by_us=bool(chrome_used and not was_running),
                        detail=f"登录态失效（长文发布）：{_clip(err, 160)}",
                    )
                except Exception:  # noqa: BLE001
                    pass
            if login_invalid:
                reason = "login_invalid"
            elif returncode == 2:
                reason = "blocked_before_publish"
            else:
                reason = "publish_failed"
            _record("error", f"长文发布失败：{err}", err)
            return {"status": "error", "ok": False, "post_id": pid, "title": title,
                    "reason": reason, "submitted": submitted,
                    "login_invalid": login_invalid,
                    # 登录失效时 stop_chrome 会因等待登录状态跳过关闭，窗口留给用户登录
                    "chrome_kept": bool(login_invalid and chrome_used),
                    "error": err}
    finally:
        if tmp_dir_obj is not None:
            try:
                tmp_dir_obj.cleanup()
            except Exception:  # noqa: BLE001
                pass
        if chrome_used:
            try:
                capture_mod.stop_chrome(config, chrome_stopper=chrome_stopper)
            except Exception:  # noqa: BLE001
                pass

    content_id = extract_content_id(output_text)
    review_state = None
    readback_error: Optional[str] = None
    if content_id:
        try:
            if readback_delay_sec and float(readback_delay_sec) > 0:
                time.sleep(float(readback_delay_sec))
            client = api_client or orbit_api
            raw_detail = client.content_detail(content_id)
            info = metrics_mod.extract_detail(raw_detail)
            review_state = info.get("review_state") if info else None
        except Exception as e:  # noqa: BLE001
            readback_error = f"{type(e).__name__}: {e}"
    conn.execute(
        "UPDATE posts SET status = 'published', approval_status = 'approved', "
        "actual_at = ?, content_id = ?, publish_id = ?, "
        "review_state = COALESCE(?, review_state), last_error = ?, updated_at = ? WHERE id = ?",
        (
            now_s,
            content_id if content_id else None,
            publish_id,
            review_state,
            _clip(f"回读失败：{readback_error}", 1000) if readback_error else None,
            now_s,
            pid,
        ),
    )
    conn.commit()
    _record("ok", f"长文发布成功 content_id={content_id or '-'}（标题：{title}）")
    return {
        "status": "published",
        "ok": True,
        "post_id": pid,
        "content_id": content_id or None,
        "title": title,
        "publish_id": publish_id,
        "actual_at": now_s,
        "readback_error": readback_error,
    }


__all__ = [
    "STEP_PUBLISH",
    "STEP_PUBLISH_ARTICLE",
    "MIN_INTERVAL_FLOOR_MIN",
    "AUTO_PUBLISH_MODES",
    "READBACK_RETRY_DELAYS",
    "TRANSIENT_RETRY_DELAYS",
    "is_quiet_hours",
    "extract_cash_tags",
    "extract_activity_keys",
    "extract_content_id",
    "build_post_command",
    "build_article_command",
    "run_orbit_command",
    "publish_post",
    "publish_long_article",
]
