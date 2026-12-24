# -*- coding: utf-8 -*-
"""本地监控面板 HTTP 服务（ThreadingHTTPServer + REST JSON + 静态文件）。

安全要点：
- 默认仅绑定 Config.dashboard_host / Config.dashboard_port（127.0.0.1:8787）。
- 可选环境变量 DASHBOARD_TOKEN：设置后除 /api/ping 外所有 /api/* 均需校验
  Authorization: Bearer <token> / X-Dashboard-Token / dashboard_token Cookie。
- 写接口强制 Content-Type: application/json，请求体上限 64KB。
- 不提供任意命令执行；手动任务仅允许 health / collect / metrics 白名单。
"""

from __future__ import annotations

import hmac
import json
import logging
import mimetypes
import os
import re
import sqlite3
import threading
import time
import uuid
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlsplit

from automation import collect as collect_mod
from automation import db as dbmod
from automation import health as health_mod
from automation import metrics as metrics_mod
from automation.config import Config, load_config, now_iso, sync_orbit_env

from . import queries

logger = logging.getLogger("dashboard.server")

# 手动任务白名单（禁止任意命令执行）
TASK_WHITELIST: Tuple[str, ...] = ("health", "collect", "metrics")

MAX_BODY_BYTES = 64 * 1024  # 64KB

_STATIC_DIR = (Path(__file__).resolve().parent / "static").resolve()


# ---------------------------------------------------------------------------
# 后台任务管理（白名单任务异步执行，同一 task 防并发重入）
# ---------------------------------------------------------------------------

class TaskAlreadyRunning(Exception):
    """同一 task 已有后台任务在执行。"""

    def __init__(self, task: str, job: Mapping[str, Any]):
        super().__init__(f"任务 {task} 正在运行中")
        self.task = task
        self.job = dict(job)


def _clip_line(text: Any, n: int) -> str:
    s = str(text or "").replace("\r", " ").replace("\n", " ")
    s = re.sub(r"\s+", " ", s).strip()
    return s if len(s) <= n else s[: n - 1] + "…"


def _tail_text(text: str, n: int = 1500) -> str:
    if len(text) <= n:
        return text
    return "…" + text[-n:]


def _summarize_task(task: str, result: Any) -> Tuple[str, str]:
    """把后台任务结果整理为 (中文摘要, 输出尾部文本)。"""
    if not isinstance(result, dict):
        text = str(result)
        return _clip_line(text, 240), _tail_text(text)
    try:
        output = json.dumps(result, ensure_ascii=False, default=str, indent=2)
    except (TypeError, ValueError):
        output = str(result)
    status = str(result.get("status", "") or "未知")
    if task == "health":
        summary = f"总体 {status}：{result.get('summary') or ''}".rstrip("：")
    elif task == "collect":
        topics = result.get("topics") or {}
        market = result.get("market") or {}
        errors = result.get("errors") or []
        summary = (
            f"总体 {status}，话题 {topics.get('topics_seen', '-')} 个，"
            f"行情 {market.get('materials_upserted', '-')} 条，错误 {len(errors)} 个"
        )
    elif task == "metrics":
        summary = (
            f"总体 {status}：处理 {result.get('posts_processed', 0)} 篇，"
            f"快照 {result.get('snapshots_written', 0)} 条，"
            f"评论新增 {result.get('comments_added', 0)}，"
            f"告警 {result.get('alerts_created', 0)} 条"
        )
    else:
        summary = f"完成（状态 {status}）"
    return _clip_line(summary, 240), _tail_text(output)


def default_task_runner(task: str, cfg: Config) -> Dict[str, Any]:
    """默认任务执行器：直接复用 automation 阶段 1 的只读流程。"""
    if task not in TASK_WHITELIST:
        raise ValueError(f"不支持的任务：{task}")
    conn = dbmod.init_db(cfg.db_path)
    try:
        if task == "health":
            return health_mod.run_health(conn, cfg)
        if task == "collect":
            return collect_mod.collect_all(conn, cfg, with_search=False)
        if task == "metrics":
            return metrics_mod.run_metrics(conn, cfg)
    finally:
        conn.close()
    raise ValueError(f"不支持的任务：{task}")


class JobManager:
    """后台手动任务管理器（内存态，最多保留 max_history 条记录）。"""

    def __init__(self, config: Config, runner=None, max_history: int = 50):
        self.config = config
        self._runner = runner or default_task_runner
        self._lock = threading.Lock()
        self._jobs: List[Dict[str, Any]] = []
        self._active: Dict[str, str] = {}
        self._max_history = max(1, int(max_history))

    def start(self, task: str) -> Dict[str, Any]:
        if task not in TASK_WHITELIST:
            raise ValueError(
                "不支持的任务：" + str(task)
                + "；仅允许白名单任务：" + " / ".join(TASK_WHITELIST)
            )
        with self._lock:
            active_id = self._active.get(task)
            if active_id:
                existing = next(
                    (j for j in self._jobs if j["job_id"] == active_id), None
                )
                if existing is not None and existing.get("status") == "running":
                    raise TaskAlreadyRunning(task, existing)
                self._active.pop(task, None)
            job_id = "job-" + uuid.uuid4().hex[:12]
            job: Dict[str, Any] = {
                "job_id": job_id,
                "task": task,
                "status": "running",
                "running": True,
                "started_at": now_iso(self.config.tz),
                "finished_at": None,
                "duration_ms": None,
                "summary": "任务已提交，正在后台执行…",
                "output_tail": "",
                "error": None,
                "result": None,
            }
            self._jobs.insert(0, job)
            self._active[task] = job_id
            self._prune_locked()
            snapshot = dict(job)
        thread = threading.Thread(
            target=self._run_job,
            args=(job_id, task),
            name=f"dashboard-job-{task}",
            daemon=True,
        )
        thread.start()
        return snapshot

    def _prune_locked(self) -> None:
        while len(self._jobs) > self._max_history:
            removed = False
            for idx in range(len(self._jobs) - 1, -1, -1):
                if self._jobs[idx].get("status") != "running":
                    self._jobs.pop(idx)
                    removed = True
                    break
            if not removed:
                break

    def _run_job(self, job_id: str, task: str) -> None:
        started_mono = time.monotonic()
        status = "error"
        error: Optional[str] = None
        result_safe: Optional[Dict[str, Any]] = None
        try:
            result = self._runner(task, self.config)
            summary, output = _summarize_task(task, result)
            status = "success"
            result_safe = result if isinstance(result, dict) else {"value": result}
        except Exception as e:  # noqa: BLE001 - 后台任务失败必须落盘到 job 状态
            logger.error("后台任务 %s 执行失败：%s", task, e)
            error = f"{type(e).__name__}: {e}"
            summary = f"任务失败：{error}"
            output = error
        duration_ms = int((time.monotonic() - started_mono) * 1000)
        finished_at = now_iso(self.config.tz)
        with self._lock:
            for job in self._jobs:
                if job["job_id"] == job_id:
                    job["status"] = status
                    job["running"] = False
                    job["finished_at"] = finished_at
                    job["duration_ms"] = duration_ms
                    job["summary"] = summary
                    job["output_tail"] = output
                    job["error"] = error
                    job["result"] = result_safe
                    break
            if self._active.get(task) == job_id:
                self._active.pop(task, None)

    def list_jobs(self, limit: int = 20) -> List[Dict[str, Any]]:
        try:
            lim = max(1, int(limit))
        except (TypeError, ValueError):
            lim = 20
        with self._lock:
            return [dict(j) for j in self._jobs[:lim]]

    def active_tasks(self) -> List[str]:
        with self._lock:
            return sorted(self._active.keys())


# ---------------------------------------------------------------------------
# HTTP 服务
# ---------------------------------------------------------------------------

class HttpError(Exception):
    def __init__(self, status: int, message: str, extra: Optional[Mapping[str, Any]] = None):
        super().__init__(message)
        self.status = int(status)
        self.message = str(message)
        self.extra = dict(extra or {})


def _query_param(query: Mapping[str, List[str]], name: str, default: Optional[str] = None) -> Optional[str]:
    values = query.get(name)
    if not values:
        return default
    value = values[0]
    if value is None or value == "":
        return default
    return value


def _parse_limit(query: Mapping[str, List[str]], default: int = 100, maximum: int = 500) -> int:
    raw = _query_param(query, "limit")
    if raw is None:
        return default
    try:
        n = int(str(raw).strip())
    except (TypeError, ValueError):
        raise HttpError(400, "limit 必须为整数")
    if n < 1:
        raise HttpError(400, "limit 必须大于 0")
    return min(n, maximum)


def _parse_offset(query: Mapping[str, List[str]], default: int = 0) -> int:
    raw = _query_param(query, "offset")
    if raw is None:
        return default
    try:
        n = int(str(raw).strip())
    except (TypeError, ValueError):
        raise HttpError(400, "offset 必须为整数")
    if n < 0:
        raise HttpError(400, "offset 不能为负数")
    return n


def _parse_path_id(raw: str, label: str) -> int:
    text = unquote(str(raw)).strip()
    if not text.isdigit():
        raise HttpError(400, f"{label} ID 无效：{text}")
    return int(text)


class DashboardHandler(BaseHTTPRequestHandler):
    server_version = "OKXDashboard/1.0"
    sys_version = ""

    # -- 基础输出 ---------------------------------------------------------

    def log_message(self, fmt: str, *args: Any) -> None:
        logger.debug("%s - %s", self.address_string(), fmt % args)

    def send_error(self, code: int, message: Optional[str] = None, explain: Optional[str] = None) -> None:  # noqa: D401
        """BaseHTTPRequestHandler 默认输出 HTML；统一改成清晰中文 JSON。"""
        try:
            self._send_json(
                int(code),
                {"ok": False, "error": message or f"请求错误（HTTP {code}）"},
            )
        except Exception:  # noqa: BLE001
            pass

    def _send_bytes(self, status: int, data: bytes, headers: Mapping[str, str]) -> None:
        try:
            self.send_response(status)
            for key, value in headers.items():
                self.send_header(key, value)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            if self.command != "HEAD" and data:
                self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _send_json(self, status: int, payload: Mapping[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        self._send_bytes(
            status,
            body,
            {
                "Content-Type": "application/json; charset=utf-8",
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )

    def _send_empty(self, status: int) -> None:
        try:
            self.send_response(status)
            self.send_header("Content-Length", "0")
            self.end_headers()
        except (BrokenPipeError, ConnectionResetError):
            pass

    # -- 鉴权 -------------------------------------------------------------

    def _token_matches(self, expected: str) -> bool:
        candidates: List[str] = []

        auth = self.headers.get("Authorization", "") or ""
        parts = auth.strip().split(None, 1)
        if len(parts) == 2 and parts[0].lower() == "bearer" and parts[1].strip():
            candidates.append(parts[1].strip())

        header_token = (self.headers.get("X-Dashboard-Token", "") or "").strip()
        if header_token:
            candidates.append(header_token)

        cookie_header = self.headers.get("Cookie", "") or ""
        if cookie_header:
            try:
                jar = SimpleCookie()
                jar.load(cookie_header)
                for name in ("dashboard_token", "DASHBOARD_TOKEN", "token"):
                    if name in jar and jar[name].value:
                        candidates.append(jar[name].value.strip())
            except Exception:  # noqa: BLE001 - 非法 Cookie 头直接忽略
                pass

        expected_bytes = expected.encode("utf-8")
        for candidate in candidates:
            try:
                if hmac.compare_digest(candidate.encode("utf-8"), expected_bytes):
                    return True
            except (TypeError, ValueError):
                continue
        return False

    def _check_auth(self, path: str) -> None:
        if path == "/api/ping":
            return
        if not (path == "/api" or path.startswith("/api/")):
            return
        token = self.server.token  # type: ignore[attr-defined]
        if not token:
            return
        if self._token_matches(token):
            return
        raise HttpError(
            401,
            "未授权：缺少或无效的 Dashboard Token"
            "（请使用 Authorization: Bearer <token>、X-Dashboard-Token 或 Cookie）",
        )

    # -- 请求体读取 -------------------------------------------------------

    def _read_json_body(self) -> Dict[str, Any]:
        content_type = self.headers.get("Content-Type", "") or ""
        media_type = content_type.split(";", 1)[0].strip().lower()
        if media_type != "application/json":
            raise HttpError(415, "Content-Type 必须为 application/json")

        length_header = self.headers.get("Content-Length")
        if length_header is None:
            raise HttpError(411, "缺少 Content-Length 请求头")
        try:
            length = int(str(length_header).strip())
        except (TypeError, ValueError):
            raise HttpError(400, "Content-Length 无效")
        if length < 0:
            raise HttpError(400, "Content-Length 无效")
        if length > MAX_BODY_BYTES:
            # 丢弃一小段请求体，尽量让客户端能顺利读到 413 响应
            try:
                self.rfile.read(min(length, 1 << 20))
            except Exception:  # noqa: BLE001
                pass
            self.close_connection = True
            raise HttpError(413, f"请求体过大（上限 {MAX_BODY_BYTES} 字节）")

        raw = self.rfile.read(length) if length > 0 else b""
        if len(raw) != length:
            raise HttpError(400, "请求体读取不完整")
        if not raw:
            raise HttpError(400, "请求体不能为空，需要 JSON 对象")
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            raise HttpError(400, "请求体必须为 UTF-8 编码")
        try:
            data = json.loads(text)
        except ValueError as e:
            raise HttpError(400, f"JSON 解析失败：{e}")
        if not isinstance(data, dict):
            raise HttpError(400, "请求体必须是 JSON 对象")
        return data

    # -- 连接与静态文件 ---------------------------------------------------

    def _open_conn(self) -> sqlite3.Connection:
        return dbmod.connect(self.server.config.db_path)  # type: ignore[attr-defined]

    def _serve_static(self, rel: str) -> None:
        rel_clean = unquote(rel or "").replace("\\", "/").lstrip("/")
        if not rel_clean:
            rel_clean = "index.html"
        target = (_STATIC_DIR / rel_clean).resolve()
        try:
            target.relative_to(_STATIC_DIR)
        except ValueError:
            raise HttpError(403, "禁止访问该路径")
        if not target.is_file():
            raise HttpError(404, "静态资源不存在")
        try:
            data = target.read_bytes()
        except OSError as e:
            raise HttpError(500, f"读取静态资源失败：{e}")
        ctype = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in (
            "application/javascript", "application/json", "image/svg+xml"
        ):
            ctype += "; charset=utf-8"
        headers: Dict[str, str] = {
            "Content-Type": ctype,
            "Cache-Control": "no-cache",
            "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY",
            "Referrer-Policy": "no-referrer",
        }
        if ctype.startswith("text/html"):
            headers["Content-Security-Policy"] = (
                "default-src 'self'; script-src 'self' 'unsafe-inline'; "
                "style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
                "connect-src 'self'; font-src 'self'; object-src 'none'; "
                "base-uri 'none'; frame-ancestors 'none'"
            )
        self._send_bytes(200, data, headers)

    # -- 方法分发 ---------------------------------------------------------

    def do_GET(self) -> None:  # noqa: N802
        self._handle("GET")

    def do_HEAD(self) -> None:  # noqa: N802
        self._handle("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._handle("POST")

    def do_PUT(self) -> None:  # noqa: N802
        self._method_not_allowed()

    def do_DELETE(self) -> None:  # noqa: N802
        self._method_not_allowed()

    def do_PATCH(self) -> None:  # noqa: N802
        self._method_not_allowed()

    def do_OPTIONS(self) -> None:  # noqa: N802
        self._method_not_allowed()

    def _method_not_allowed(self) -> None:
        self._send_json(405, {"ok": False, "error": "不支持的请求方法"})

    def _handle(self, method: str) -> None:
        try:
            parsed = urlsplit(self.path)
            path = parsed.path or "/"
            query = parse_qs(parsed.query, keep_blank_values=True)
            self._check_auth(path)
            if method == "GET":
                self._route_get(path, query)
            else:
                self._route_post(path, query)
        except HttpError as e:
            payload: Dict[str, Any] = {"ok": False, "error": e.message}
            payload.update(e.extra)
            self._send_json(e.status, payload)
        except ValueError as e:
            self._send_json(400, {"ok": False, "error": str(e)})
        except sqlite3.Error as e:
            logger.exception("数据库操作失败")
            self._send_json(500, {"ok": False, "error": f"数据库错误：{e}"})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as e:  # noqa: BLE001
            logger.exception("请求处理异常")
            self._send_json(
                500,
                {"ok": False, "error": f"服务器内部错误：{type(e).__name__}: {e}"},
            )

    # -- GET 路由 ---------------------------------------------------------

    def _route_get(self, path: str, query: Mapping[str, List[str]]) -> None:
        if path in ("/", "/index.html", "/static/index.html"):
            self._serve_static("index.html")
            return
        if path.startswith("/static/"):
            self._serve_static(path[len("/static/"):])
            return
        if path == "/favicon.ico":
            self._send_empty(204)
            return

        if path == "/api/ping":
            self._send_json(200, {"ok": True})
            return

        if path == "/api/overview":
            conn = self._open_conn()
            try:
                data = queries.get_overview(conn)
            finally:
                conn.close()
            payload = {"ok": True}
            payload.update(data)
            self._send_json(200, payload)
            return

        if path == "/api/posts":
            date = _query_param(query, "date")
            status = _query_param(query, "status")
            q = _query_param(query, "q")
            limit = _parse_limit(query, default=100)
            offset = _parse_offset(query, default=0)
            conn = self._open_conn()
            try:
                items = queries.list_posts(
                    conn, date=date, status=status, q=q, limit=limit, offset=offset
                )
                total = queries.count_posts(conn, date=date, status=status, q=q)
            finally:
                conn.close()
            self._send_json(200, {
                "ok": True,
                "items": items,
                "posts": items,
                "total": total,
                "limit": limit,
                "offset": offset,
                "filters": {"date": date, "status": status, "q": q},
            })
            return

        m_post = re.fullmatch(r"/api/posts/([^/]+)", path)
        if m_post:
            pid = _parse_path_id(m_post.group(1), "帖子")
            conn = self._open_conn()
            try:
                detail = queries.get_post_detail(conn, pid)
            finally:
                conn.close()
            if detail is None:
                raise HttpError(404, f"帖子不存在：{pid}")
            payload = {"ok": True}
            payload.update(detail)
            self._send_json(200, payload)
            return

        if path == "/api/analytics":
            conn = self._open_conn()
            try:
                data = queries.get_analytics(conn)
            finally:
                conn.close()
            payload = {"ok": True}
            payload.update(data)
            self._send_json(200, payload)
            return

        if path == "/api/comments":
            bucket = _query_param(query, "bucket", "all") or "all"
            limit = _parse_limit(query, default=100)
            conn = self._open_conn()
            try:
                counts = queries.comment_bucket_counts(conn)
                items = queries.list_comments(conn, bucket=bucket, limit=limit)
            finally:
                conn.close()
            self._send_json(200, {
                "ok": True,
                "bucket": bucket,
                "items": items,
                "comments": items,
                "counts": counts,
                "total": counts.get(bucket, len(items)),
                "limit": limit,
            })
            return

        if path == "/api/logs":
            step_name = _query_param(query, "step_name")
            status = _query_param(query, "status")
            limit = _parse_limit(query, default=100)
            conn = self._open_conn()
            try:
                data = queries.list_health_and_logs(
                    conn, step_name=step_name, status=status, limit=limit
                )
            finally:
                conn.close()
            payload = {"ok": True}
            payload.update(data)
            self._send_json(200, payload)
            return

        if path == "/api/settings":
            conn = self._open_conn()
            try:
                settings_typed = queries.get_settings_typed(conn)
                settings_raw = queries.get_editable_settings(conn)
            finally:
                conn.close()
            self._send_json(200, {
                "ok": True,
                "settings": settings_typed,
                "raw": settings_raw,
            })
            return

        if path == "/api/jobs":
            manager: JobManager = self.server.job_manager  # type: ignore[attr-defined]
            jobs = manager.list_jobs()
            self._send_json(200, {
                "ok": True,
                "jobs": jobs,
                "active_tasks": manager.active_tasks(),
                "count": len(jobs),
            })
            return

        # POST-only 接口被 GET 访问
        if path == "/api/actions/run" or re.fullmatch(
            r"/api/(posts|comments)/[^/]+/action", path
        ):
            raise HttpError(405, "该接口不支持 GET 方法")

        if path.startswith("/api/"):
            raise HttpError(404, "接口不存在：" + path)
        raise HttpError(404, "资源不存在：" + path)

    # -- POST 路由 --------------------------------------------------------

    def _route_post(self, path: str, query: Mapping[str, List[str]]) -> None:
        m_post_action = re.fullmatch(r"/api/posts/([^/]+)/action", path)
        m_comment_action = re.fullmatch(r"/api/comments/([^/]+)/action", path)

        known_post = bool(m_post_action or m_comment_action) or path in (
            "/api/settings", "/api/actions/run"
        )
        if not known_post:
            if path in (
                "/api/overview", "/api/posts", "/api/analytics", "/api/comments",
                "/api/logs", "/api/jobs", "/api/ping",
            ) or re.fullmatch(r"/api/posts/[^/]+", path):
                raise HttpError(405, "该接口不支持 POST 方法")
            raise HttpError(404, "接口不存在：" + path)

        body = self._read_json_body()

        if m_post_action:
            pid = _parse_path_id(m_post_action.group(1), "帖子")
            action = body.get("action")
            if not isinstance(action, str) or not action.strip():
                raise HttpError(400, "缺少 action 字段（字符串）")
            note = body.get("note")
            if note is not None and not isinstance(note, str):
                raise HttpError(400, "note 必须为字符串")
            conn = self._open_conn()
            try:
                result = queries.update_post_action(
                    conn, pid, action.strip(), note=note
                )
            finally:
                conn.close()
            if result is None:
                raise HttpError(404, f"帖子不存在：{pid}")
            payload = {"ok": True}
            payload.update(result)
            self._send_json(200, payload)
            return

        if m_comment_action:
            comment_id = unquote(m_comment_action.group(1)).strip()
            if not comment_id:
                raise HttpError(400, "评论 ID 无效")
            action = body.get("action")
            if not isinstance(action, str) or not action.strip():
                raise HttpError(400, "缺少 action 字段（字符串）")
            reply_text = body.get("reply_text")
            if reply_text is not None and not isinstance(reply_text, str):
                raise HttpError(400, "reply_text 必须为字符串")
            conn = self._open_conn()
            try:
                result = queries.update_comment_action(
                    conn, comment_id, action.strip(), reply_text=reply_text
                )
            finally:
                conn.close()
            if result is None:
                raise HttpError(404, f"评论不存在：{comment_id}")
            payload = {"ok": True}
            payload.update(result)
            self._send_json(200, payload)
            return

        if path == "/api/settings":
            conn = self._open_conn()
            try:
                result = queries.update_settings(conn, body)
            finally:
                conn.close()
            payload = {"ok": True}
            payload.update(result)
            self._send_json(200, payload)
            return

        if path == "/api/actions/run":
            task = body.get("task")
            if not isinstance(task, str) or not task.strip():
                raise HttpError(400, "缺少 task 字段（字符串）")
            task = task.strip()
            if task not in TASK_WHITELIST:
                raise HttpError(
                    400,
                    f"不支持的任务：{task}；仅允许白名单任务："
                    + " / ".join(TASK_WHITELIST),
                )
            manager: JobManager = self.server.job_manager  # type: ignore[attr-defined]
            try:
                job = manager.start(task)
            except TaskAlreadyRunning as e:
                raise HttpError(
                    409,
                    f"任务 {task} 正在运行中，请等待完成",
                    extra={"job_id": e.job.get("job_id"), "task": task, "job": e.job},
                )
            self._send_json(200, {
                "ok": True,
                "job_id": job["job_id"],
                "task": task,
                "job": job,
            })
            return

        raise HttpError(404, "接口不存在：" + path)


class DashboardHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address: Tuple[str, int],
        RequestHandlerClass,
        *,
        config: Config,
        token: str = "",
        task_runner=None,
    ):
        self.config = config
        self.token = str(token or "")
        self.job_manager = JobManager(config, runner=task_runner)
        super().__init__(server_address, RequestHandlerClass)


def create_server(
    config: Optional[Config] = None,
    host: Optional[str] = None,
    port: Optional[int] = None,
    token: Optional[str] = None,
    task_runner=None,
) -> DashboardHTTPServer:
    """创建并绑定面板服务；自动 ensure_dirs + init_db。

    token=None 时读取环境变量 DASHBOARD_TOKEN；传入空字符串可显式关闭鉴权。
    """
    cfg = config if config is not None else load_config()
    bind_host = cfg.dashboard_host if host is None else str(host)
    bind_port = cfg.dashboard_port if port is None else int(port)
    if token is None:
        token = os.environ.get("DASHBOARD_TOKEN", "").strip()

    cfg.ensure_dirs()
    conn = dbmod.init_db(cfg.db_path)
    conn.close()
    sync_orbit_env(cfg)

    return DashboardHTTPServer(
        (bind_host, bind_port),
        DashboardHandler,
        config=cfg,
        token=str(token or ""),
        task_runner=task_runner,
    )


def run_server(
    config: Optional[Config] = None,
    host: Optional[str] = None,
    port: Optional[int] = None,
    token: Optional[str] = None,
    task_runner=None,
    print_banner: bool = True,
) -> DashboardHTTPServer:
    """启动服务并阻塞在 serve_forever()。"""
    cfg = config if config is not None else load_config()
    server = create_server(
        cfg, host=host, port=port, token=token, task_runner=task_runner
    )
    actual_host = str(server.server_address[0])
    actual_port = int(server.server_address[1])
    display_host = (
        "127.0.0.1" if actual_host in ("0.0.0.0", "::", "") else actual_host
    )
    if print_banner:
        print("OKX 星球本地监控面板已启动", flush=True)
        print(f"  访问地址: http://{display_host}:{actual_port}/", flush=True)
        if actual_host in ("0.0.0.0", "::"):
            print(
                f"  监听地址: {actual_host}:{actual_port}（已监听所有网卡，"
                "请务必设置 DASHBOARD_TOKEN）",
                flush=True,
            )
        print(f"  数据库:   {cfg.db_path}", flush=True)
        print(f"  日志目录: {cfg.log_dir}", flush=True)
        if server.token:
            print("  Token 校验: 已启用（环境变量 DASHBOARD_TOKEN）", flush=True)
        else:
            print(
                "  Token 校验: 未启用（仅建议本机 127.0.0.1 访问；"
                "需要远程访问请设置 DASHBOARD_TOKEN）",
                flush=True,
            )
        print("  按 Ctrl+C 停止", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        if print_banner:
            print("\n正在关闭监控面板…", flush=True)
    finally:
        server.server_close()
    return server


# 便于外部调用的别名
make_server = create_server


__all__ = [
    "DashboardHTTPServer",
    "DashboardHandler",
    "JobManager",
    "TaskAlreadyRunning",
    "TASK_WHITELIST",
    "MAX_BODY_BYTES",
    "create_server",
    "make_server",
    "run_server",
    "default_task_runner",
]
