# -*- coding: utf-8 -*-
"""Telegram 通知（纯标准库 urllib）：发送消息、拉取更新、批量推送告警。

- API 基址：``https://api.telegram.org/bot<token>/<method>``
- 代理：读取 config.tg_proxy（TG_PROXY，未配置时已回退 OKX_PROXY）；
  值为 direct / none / off 等时强制直连（忽略系统环境代理）。
- 所有异常统一为 :class:`TelegramError`，错误信息自动脱敏 token。
"""

from __future__ import annotations

import json
import re
import sqlite3
import urllib.error
import urllib.request
from typing import Any, Dict, Iterable, List, Mapping, Optional

from . import db as dbmod
from .config import Config, now_iso

TG_API_BASE = "https://api.telegram.org"
TG_MAX_MESSAGE_LEN = 4000  # 略小于 Telegram 4096 上限，留出安全余量

# 表示“强制直连”的代理取值
_DIRECT_PROXY_VALUES = ("", "direct", "none", "off", "no", "false", "0")


class TelegramError(RuntimeError):
    """Telegram 调用 / 解析错误（消息已脱敏）。"""


def normalize_proxy(proxy: Optional[str]) -> Optional[str]:
    """归一化代理配置：direct/none/off 等返回 None（强制直连）。"""
    if proxy is None:
        return None
    value = str(proxy).strip()
    if not value or value.lower() in _DIRECT_PROXY_VALUES:
        return None
    return value


def _clip(text: Any, limit: int = 300) -> str:
    s = "" if text is None else str(text)
    s = s.replace("\r", " ").replace("\n", " ")
    s = re.sub(r"\s+", " ", s).strip()
    if len(s) <= limit:
        return s
    return s[: max(0, limit - 1)] + "…"


def mask_token(text: Any, token: str = "") -> str:
    """遮蔽文本中的 bot token（用于所有报错与日志）。"""
    s = "" if text is None else str(text)
    if token:
        s = s.replace(str(token), "***")
    s = re.sub(r"(?i)(bot)\d+:[A-Za-z0-9_-]+", r"\1***", s)
    return s


def split_message(text: str, limit: int = TG_MAX_MESSAGE_LEN) -> List[str]:
    """按段落优先切分长文本，保证每片长度不超过 limit 且尽量保留原文。"""
    raw = "" if text is None else str(text)
    if limit <= 0:
        limit = TG_MAX_MESSAGE_LEN
    if len(raw) <= limit:
        return [raw]

    # 先按段落边界切分（保留分隔符），再对超长段落按行 / 硬长度切分
    parts = re.split(r"(\n\s*\n)", raw)
    units: List[str] = []
    for part in parts:
        if not part:
            continue
        if len(part) <= limit:
            units.append(part)
            continue
        for line_part in re.split(r"(\n)", part):
            if not line_part:
                continue
            if len(line_part) <= limit:
                units.append(line_part)
                continue
            for i in range(0, len(line_part), limit):
                units.append(line_part[i:i + limit])

    chunks: List[str] = []
    current = ""
    for unit in units:
        if not current:
            current = unit
        elif len(current) + len(unit) <= limit:
            current += unit
        else:
            chunks.append(current)
            current = unit
    if current:
        chunks.append(current)
    chunks = [c for c in chunks if c.strip()]
    if not chunks:
        return [raw[:limit]]
    return chunks


class TelegramClient:
    """极简 Telegram Bot API 客户端。"""

    def __init__(
        self,
        token: Any = "",
        chat_id: str = "",
        proxy: Optional[str] = None,
        *,
        timeout: float = 30.0,
    ) -> None:
        # 容错：也允许直接传入 Config 作为第一个参数
        if not isinstance(token, str) and hasattr(token, "tg_bot_token"):
            config = token
            token = getattr(config, "tg_bot_token", "") or ""
            if not chat_id:
                chat_id = getattr(config, "tg_chat_id", "") or ""
            if proxy is None:
                proxy = getattr(config, "tg_proxy", None)
        self.token = str(token or "").strip()
        self.chat_id = str(chat_id or "").strip()
        self.proxy = normalize_proxy(proxy)
        self.timeout = float(timeout) if timeout and float(timeout) > 0 else 30.0

    @classmethod
    def from_config(cls, config: Config, *, timeout: float = 30.0) -> "TelegramClient":
        return cls(
            token=getattr(config, "tg_bot_token", "") or "",
            chat_id=getattr(config, "tg_chat_id", "") or "",
            proxy=getattr(config, "tg_proxy", None),
            timeout=timeout,
        )

    # -- 配置 / 脱敏 -------------------------------------------------------

    def is_configured(self) -> bool:
        """token 与 chat_id 均非空才视为已配置。"""
        return bool(self.token and self.chat_id)

    def _redact(self, text: Any) -> str:
        return mask_token(text, self.token)

    def _api_url(self, method: str) -> str:
        return f"{TG_API_BASE}/bot{self.token}/{method}"

    def _build_opener(self) -> urllib.request.OpenerDirector:
        if self.proxy is None:
            # 强制直连：空 ProxyHandler 会忽略环境变量代理
            return urllib.request.build_opener(urllib.request.ProxyHandler({}))
        if self.proxy.lower().startswith("socks"):
            raise TelegramError(
                "标准库 urllib 不支持 SOCKS 代理，请将 TG_PROXY / OKX_PROXY 设为 http:// 代理或 direct"
            )
        return urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": self.proxy, "https": self.proxy})
        )

    # -- 底层调用 ---------------------------------------------------------

    def _call(
        self,
        method: str,
        payload: Optional[Mapping[str, Any]] = None,
        *,
        timeout: Optional[float] = None,
    ) -> Any:
        if not self.token:
            raise TelegramError("Telegram 未配置：缺少 TG_BOT_TOKEN")
        url = self._api_url(method)
        data = json.dumps(dict(payload or {}), ensure_ascii=False).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        req = urllib.request.Request(url, data=data, headers=headers, method="POST")
        req_timeout = float(timeout) if timeout is not None else self.timeout
        try:
            opener = self._build_opener()
            with opener.open(req, timeout=req_timeout) as resp:
                body = resp.read().decode("utf-8", "replace")
        except TelegramError:
            raise
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = e.read().decode("utf-8", "replace")
            except Exception:  # noqa: BLE001
                detail = ""
            reason = detail or getattr(e, "reason", "") or ""
            err = TelegramError(self._redact(f"Telegram API HTTP {e.code}：{_clip(reason, 400)}"))
            err.non_retryable = 400 <= int(e.code) < 500 and int(e.code) != 429  # type: ignore[attr-defined]
            raise err
        except urllib.error.URLError as e:
            raise TelegramError(
                self._redact(f"Telegram 网络错误：{_clip(getattr(e, 'reason', e), 300)}")
            )
        except Exception as e:  # noqa: BLE001
            raise TelegramError(
                self._redact(f"Telegram 请求失败：{type(e).__name__}: {_clip(e, 300)}")
            )

        try:
            parsed = json.loads(body)
        except ValueError:
            raise TelegramError(self._redact(f"Telegram 返回非 JSON：{_clip(body, 300)}"))
        if not isinstance(parsed, dict):
            raise TelegramError(self._redact(f"Telegram 返回格式异常：{_clip(body, 300)}"))
        if parsed.get("ok") is False:
            desc = parsed.get("description") or parsed.get("error_code") or "unknown"
            raise TelegramError(self._redact(f"Telegram API 错误：{_clip(desc, 400)}"))
        return parsed.get("result")

    def _call_with_retries(
        self,
        method: str,
        payload: Optional[Mapping[str, Any]] = None,
        *,
        retries: int = 2,
        timeout: Optional[float] = None,
    ) -> Any:
        try:
            attempts = max(0, int(retries)) + 1
        except (TypeError, ValueError):
            attempts = 3
        last_err: Optional[TelegramError] = None
        for _attempt in range(attempts):
            try:
                return self._call(method, payload, timeout=timeout)
            except TelegramError as e:
                last_err = e
                if getattr(e, "non_retryable", False):
                    break
        if last_err is not None:
            raise last_err
        raise TelegramError("Telegram 请求失败")

    # -- 公开 API ----------------------------------------------------------

    def get_me(self) -> Dict[str, Any]:
        """获取 bot 自身信息（仅需 token）。"""
        if not self.token:
            raise TelegramError("Telegram 未配置：缺少 TG_BOT_TOKEN")
        result = self._call("getMe")
        return result if isinstance(result, dict) else {}

    def get_updates(self, offset: Optional[int] = None, timeout: int = 25) -> List[Dict[str, Any]]:
        """长轮询拉取更新。timeout 为 Telegram 服务端等待秒数。"""
        if not self.token:
            raise TelegramError("Telegram 未配置：缺少 TG_BOT_TOKEN")
        try:
            poll_timeout = int(timeout)
        except (TypeError, ValueError):
            poll_timeout = 25
        if poll_timeout < 0:
            poll_timeout = 0
        payload: Dict[str, Any] = {
            "timeout": poll_timeout,
            "allowed_updates": ["message", "callback_query"],
        }
        if offset is not None:
            try:
                payload["offset"] = int(offset)
            except (TypeError, ValueError):
                pass
        # HTTP 超时需大于服务端长轮询时间
        result = self._call_with_retries(
            "getUpdates",
            payload,
            retries=1,
            timeout=max(5.0, float(poll_timeout) + 10.0),
        )
        return result if isinstance(result, list) else []

    def answer_callback_query(
        self,
        callback_query_id: Any,
        text: Optional[str] = None,
        show_alert: bool = False,
    ) -> bool:
        """回应 inline 按钮回调（停止 Telegram 按钮转圈）；失败不抛异常。"""
        payload: Dict[str, Any] = {"callback_query_id": str(callback_query_id or "")}
        if text:
            payload["text"] = str(text)
        if show_alert:
            payload["show_alert"] = True
        try:
            self._call("answerCallbackQuery", payload, timeout=10.0)
            return True
        except Exception:  # noqa: BLE001
            return False

    def edit_message_reply_markup(
        self,
        chat_id: Any,
        message_id: Any,
        reply_markup: Optional[Mapping[str, Any]] = None,
    ) -> bool:
        """移除/替换消息的 inline 按钮（失败不抛异常）。"""
        payload: Dict[str, Any] = {
            "chat_id": str(chat_id),
            "message_id": int(message_id),
            "reply_markup": dict(reply_markup) if reply_markup is not None else {"inline_keyboard": []},
        }
        try:
            self._call("editMessageReplyMarkup", payload, timeout=10.0)
            return True
        except Exception:  # noqa: BLE001
            return False

    def send_message(
        self,
        text: str,
        chat_id: Optional[str] = None,
        disable_notification: bool = False,
        reply_markup: Optional[Mapping[str, Any]] = None,
        parse_mode: Optional[str] = None,
        retries: int = 2,
    ) -> Dict[str, Any]:
        """发送消息；超过 4000 字符按段落自动分片。返回最后一片的 API 结果。"""
        if not self.token:
            raise TelegramError("Telegram 未配置：缺少 TG_BOT_TOKEN")
        target = str(chat_id if chat_id is not None else self.chat_id or "").strip()
        if not target:
            raise TelegramError("Telegram 未配置：缺少 TG_CHAT_ID")
        raw = "" if text is None else str(text)
        if not raw.strip():
            raise TelegramError("Telegram 消息文本不能为空")

        chunks = split_message(raw, TG_MAX_MESSAGE_LEN)
        last_result: Any = {}
        for idx, chunk in enumerate(chunks):
            payload: Dict[str, Any] = {
                "chat_id": target,
                "text": chunk,
                "disable_notification": bool(disable_notification),
            }
            if parse_mode:
                payload["parse_mode"] = str(parse_mode)
            if reply_markup is not None and idx == 0:
                payload["reply_markup"] = dict(reply_markup)
            last_result = self._call_with_retries("sendMessage", payload, retries=retries)
        return last_result if isinstance(last_result, dict) else {"result": last_result}


# ---------------------------------------------------------------------------
# 告警批量推送
# ---------------------------------------------------------------------------

def _ensure_row_factory(conn: sqlite3.Connection) -> None:
    if conn.row_factory is None:
        conn.row_factory = sqlite3.Row


def format_alert_message(alert: Mapping[str, Any]) -> str:
    """把 alerts 表一行格式化为中文 TG 消息。"""
    level = str(alert.get("level") or "warn")
    title = str(alert.get("title") or "自动化告警")
    lines = [f"【告警】[{level}] {title}"]
    body = str(alert.get("body") or "").strip()
    if body:
        lines.append(body)
    meta: List[str] = []
    if alert.get("created_at"):
        meta.append(f"时间 {alert.get('created_at')}")
    if alert.get("id") is not None:
        meta.append(f"#{alert.get('id')}")
    if meta:
        lines.append("（" + "，".join(meta) + "）")
    return "\n".join(lines)


def format_alert_payload(alert: Mapping[str, Any]) -> tuple:
    """把 alerts 行转成待发送的 (文本, parse_mode)。

    「每日流量」日报（dedupe_key=traffic_daily:*）的 body 本身已是 TG HTML 排版，
    直接按 HTML 发送（不再套【告警】前缀和元信息尾注）；其余告警保持原纯文本格式。
    """
    key = str(alert.get("dedupe_key") or "")
    body = str(alert.get("body") or "").strip()
    if key.startswith("traffic_daily:") and body:
        return body, "HTML"
    return format_alert_message(alert), None


def flush_alerts(
    conn: sqlite3.Connection,
    config: Config,
    max_batch: int = 5,
    client: Optional[TelegramClient] = None,
) -> Dict[str, Any]:
    """把 alerts 表中 pending 告警按 id 升序推送到 Telegram。

    - 未配置 token/chat_id 时安全跳过，返回 status=skipped（不写 system_health）。
    - 成功：sent_status='sent' + sent_at；失败：sent_status='failed'。
    - 已配置时在 system_health 记录 telegram_bot 状态。
    """
    _ensure_row_factory(conn)
    tg = client or TelegramClient.from_config(config)
    is_configured = bool(tg.is_configured()) if hasattr(tg, "is_configured") else bool(
        getattr(config, "tg_bot_token", "") and getattr(config, "tg_chat_id", "")
    )
    if not is_configured:
        return {
            "status": "skipped",
            "reason": "telegram_not_configured",
            "processed": 0,
            "sent": 0,
            "failed": 0,
            "ids": [],
            "errors": [],
        }

    try:
        batch_size = max(0, int(max_batch))
    except (TypeError, ValueError):
        batch_size = 5

    rows = []
    if batch_size > 0:
        rows = conn.execute(
            "SELECT id, dedupe_key, level, title, body, channel, sent_status, created_at, sent_at "
            "FROM alerts WHERE sent_status = 'pending' ORDER BY id ASC LIMIT ?",
            (batch_size,),
        ).fetchall()

    processed = 0
    sent = 0
    failed = 0
    ids: List[int] = []
    errors: List[str] = []

    for row in rows:
        alert = dict(row)
        alert_id = int(alert["id"])
        ids.append(alert_id)
        processed += 1
        message, parse_mode = format_alert_payload(alert)
        try:
            if parse_mode:
                tg.send_message(message, parse_mode=parse_mode)
            else:
                tg.send_message(message)
        except Exception as e:  # noqa: BLE001
            failed += 1
            safe_err = mask_token(str(e), getattr(config, "tg_bot_token", ""))
            errors.append(f"alert#{alert_id}: {safe_err}")
            conn.execute("UPDATE alerts SET sent_status = 'failed' WHERE id = ?", (alert_id,))
            conn.commit()
        else:
            sent += 1
            conn.execute(
                "UPDATE alerts SET sent_status = 'sent', sent_at = ? WHERE id = ?",
                (now_iso(getattr(config, "tz", None)), alert_id),
            )
            conn.commit()

    if failed == 0:
        status = "ok"
        health_status = "ok"
    elif sent > 0:
        status = "warn"
        health_status = "warn"
    else:
        status = "error"
        health_status = "error"

    detail = f"TG 已配置；本次处理 {processed} 条，成功 {sent}，失败 {failed}"
    dbmod.record_health(
        conn,
        "telegram_bot",
        health_status,
        detail,
        raw={
            "processed": processed,
            "sent": sent,
            "failed": failed,
            "ids": ids,
        },
        checked_at=now_iso(getattr(config, "tz", None)),
    )
    return {
        "status": status,
        "processed": processed,
        "sent": sent,
        "failed": failed,
        "ids": ids,
        "errors": errors,
    }
