# -*- coding: utf-8 -*-
"""极简双向 Telegram Bot：命令控制 + 自由文本问答（可选 LLM）。

- run_once(conn, config, client=None, llm=None)：供调度器每轮调用一次。
- run_forever(config)：独立常驻长轮询模式。
- 严格白名单：仅处理 chat.id == config.tg_chat_id 的消息，陌生人忽略并记 warn。
- 持久化 tg_last_update_id 到 settings 表，重启不重放历史命令。
- 写操作全部复用 automation.actions 的受控动作（不直接改 published 等状态）。
"""

from __future__ import annotations

import html as _html
import json
import logging
import os
import sqlite3
import sys
import time
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional

from . import db as dbmod
from . import health as health_mod
from . import prompts_loader
from .config import Config, get_tz, now_iso, parse_datetime
from .notify_tg import TelegramClient, mask_token

logger = logging.getLogger(__name__)

LAST_UPDATE_KEY = "tg_last_update_id"
MAX_MESSAGE_SNIPPET = 100

HELP_TEXT = """OKX Orbit 自动化 Bot 命令：
/help — 查看帮助
/status — 运行状态摘要（暂停/发布模式/自动回复/今日计数/健康/待处理）
/today — 今日已排期与已发布列表
/health — 立即执行只读健康检查
/pause — 暂停自动执行
/resume — 恢复自动执行
/mode draft|auto — 切换发布模式（仅草稿 / 自动发帖）
/autoreply on|off — 开关自动回复
/skip <post_id> — 跳过帖子
/ready <post_id> — 标记帖子就绪
/comments — 列出待人工处理的评论
/ignore <comment_id> — 忽略评论
/reply <comment_id> <回复文本> — 保存回复草稿并加入发送队列
/ai <comment_id> — 让 AI 结合帖子与评论生成分析+回复建议（先发给你确认，不直接发送）
/accept — 确认发送待确认的 AI 回复
/cancel — 取消待确认的 AI 回复
/menu — 显示底部常驻按钮菜单（状态/今日/评论/健康/暂停/恢复）
新评论推送消息底部按钮：AI回复 / 忽略 / 评论（手动打字，发前需点确认按钮）
中文快捷词：帮助 / 状态 / 健康 / 暂停 / 恢复 / 今日 / 评论
直接发送普通文本：可向值守助手提问（需启用 LLM）"""

CN_COMMAND_ALIASES: Dict[str, str] = {
    "帮助": "help",
    "状态": "status",
    "健康": "health",
    "暂停": "pause",
    "恢复": "resume",
    "今日": "today",
    "评论": "comments",
    "菜单": "menu",
    "开始": "menu",
}

PENDING_REPLY_KEY = "tg_pending_reply"
MANUAL_TARGET_KEY = "tg_manual_reply_target"


class BotReply(str):
    """带可选 inline 键盘 / parse_mode 的回复文本；仍是 str 子类，兼容既有字符串断言。"""

    def __new__(
        cls,
        text: Any,
        reply_markup: Optional[Dict[str, Any]] = None,
        parse_mode: Optional[str] = None,
    ):
        obj = str.__new__(cls, "" if text is None else str(text))
        obj.reply_markup = reply_markup  # type: ignore[attr-defined]
        obj.parse_mode = parse_mode  # type: ignore[attr-defined]
        return obj


def _esc(value: Any) -> str:
    """Telegram HTML parse_mode 文本转义。"""
    return _html.escape("" if value is None else str(value), quote=False)


def _confirm_keyboard(comment_row_id: Any) -> Dict[str, Any]:
    rid = int(comment_row_id)
    return {
        "inline_keyboard": [[
            {"text": "✅ 确认发送", "callback_data": f"cfm:accept:{rid}"},
            {"text": "❌ 取消", "callback_data": f"cfm:cancel:{rid}"},
        ]]
    }


def _menu_keyboard() -> Dict[str, Any]:
    """底部常驻按钮（点击等于发送对应中文快捷词，由 CN_COMMAND_ALIASES 路由）。"""
    return {
        "keyboard": [
            [{"text": "状态"}, {"text": "今日"}, {"text": "评论"}],
            [{"text": "健康"}, {"text": "暂停"}, {"text": "恢复"}],
            [{"text": "帮助"}, {"text": "菜单"}],
        ],
        "resize_keyboard": True,
        "is_persistent": True,
    }


def _send_bot_reply(tg: Any, reply: Any, chat_id: Any) -> Any:
    """发送 Bot 回复；带 inline 键盘 / parse_mode 时一并发送（兼容注入 client 的旧签名）。"""
    markup = getattr(reply, "reply_markup", None)
    parse_mode = getattr(reply, "parse_mode", None)
    kwargs: Dict[str, Any] = {}
    if markup is not None:
        kwargs["reply_markup"] = markup
    if parse_mode:
        kwargs["parse_mode"] = parse_mode
    if kwargs:
        try:
            return tg.send_message(reply, chat_id=chat_id, **kwargs)
        except TypeError:
            pass
        if "parse_mode" in kwargs:
            try:
                return tg.send_message(reply, chat_id=chat_id, reply_markup=kwargs.get("reply_markup"))
            except TypeError:
                pass
    return tg.send_message(reply, chat_id=chat_id)

# 提示词已拆到 automation/prompts/tg_bot_qa_system.md；保留常量名向后兼容。
LLM_SYSTEM_PROMPT = prompts_loader.load_prompt("tg_bot_qa_system")


def _queries():
    """延迟导入受控读写动作层（automation.actions），保持命令处理与数据层解耦。"""
    from . import actions
    return actions


def _clip(text: Any, limit: int = 80) -> str:
    s = "" if text is None else str(text)
    s = " ".join(s.split())
    if len(s) <= limit:
        return s
    return s[: max(0, limit - 1)] + "…"


def _safe_error(exc: Any, config: Config) -> str:
    return mask_token(f"{type(exc).__name__}: {exc}", getattr(config, "tg_bot_token", ""))


def _lower_process_priority() -> None:
    """Windows 下把常驻 bot 进程优先级降到 BelowNormal，尽量不和游戏抢 CPU（失败不影响运行）。"""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        BELOW_NORMAL_PRIORITY_CLASS = 0x00004000
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        kernel32.SetPriorityClass(kernel32.GetCurrentProcess(), BELOW_NORMAL_PRIORITY_CLASS)
    except Exception:  # noqa: BLE001
        pass


def _try_acquire_bot_lock(db_path: Any) -> Optional[Any]:
    """常驻 bot 单实例锁：拿不到锁（已有实例在跑）返回 None，避免重复轮询 Telegram 报 409。"""
    path = f"{db_path}.tg_bot.lock"
    fh = None
    try:
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        fh = open(path, "a+b")
        if fh.tell() == 0:
            fh.write(b"0")
            fh.flush()
        fh.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return fh
    except Exception:  # noqa: BLE001
        if fh is not None:
            try:
                fh.close()
            except Exception:  # noqa: BLE001
                pass
        return None


def _release_bot_lock(fh: Any) -> None:
    try:
        fh.close()
    except Exception:  # noqa: BLE001
        pass


# ---------------------------------------------------------------------------
# update_id 持久化
# ---------------------------------------------------------------------------

def _get_last_update_id(conn: sqlite3.Connection) -> Optional[int]:
    raw = dbmod.get_setting(conn, LAST_UPDATE_KEY)
    if raw is None or str(raw).strip() == "":
        return None
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        return None


def _set_last_update_id(conn: sqlite3.Connection, update_id: Any) -> None:
    dbmod.set_setting(conn, LAST_UPDATE_KEY, str(update_id))


def _get_pending_reply(conn: sqlite3.Connection) -> Optional[Dict[str, Any]]:
    raw = dbmod.get_setting(conn, PENDING_REPLY_KEY, "")
    if not raw or not str(raw).strip():
        return None
    try:
        data = json.loads(str(raw))
    except (TypeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _set_pending_reply(conn: sqlite3.Connection, payload: Optional[Dict[str, Any]]) -> None:
    if payload is None:
        dbmod.set_setting(conn, PENDING_REPLY_KEY, "")
        return
    dbmod.set_setting(conn, PENDING_REPLY_KEY, json.dumps(payload, ensure_ascii=False))


def _get_manual_target(conn: sqlite3.Connection) -> Optional[Dict[str, Any]]:
    raw = dbmod.get_setting(conn, MANUAL_TARGET_KEY, "")
    if not raw or not str(raw).strip():
        return None
    try:
        data = json.loads(str(raw))
    except (TypeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _set_manual_target(conn: sqlite3.Connection, payload: Optional[Dict[str, Any]]) -> None:
    if payload is None:
        dbmod.set_setting(conn, MANUAL_TARGET_KEY, "")
        return
    dbmod.set_setting(conn, MANUAL_TARGET_KEY, json.dumps(payload, ensure_ascii=False))


# ---------------------------------------------------------------------------
# 各命令的消息构造
# ---------------------------------------------------------------------------

_STATUS_EMOJI: Dict[str, str] = {
    "candidate": "💡", "planned": "⏳", "outlined": "📝", "drafted": "✏️",
    "reviewed": "🔍", "ready": "📌", "publishing": "🚀", "published": "✅",
    "skipped": "⏭️", "failed": "❌",
}
_STATUS_LABEL: Dict[str, str] = {
    "candidate": "候选", "planned": "已排期", "outlined": "已出骨架",
    "drafted": "已出初稿", "reviewed": "已审稿", "ready": "待发布",
    "publishing": "发布中", "published": "已发布", "skipped": "已跳过", "failed": "失败",
}
_HEALTH_EMOJI: Dict[str, str] = {"ok": "✅", "warn": "⚠️", "error": "❌", "skipped": "⏭️"}


def _build_status_text(conn: sqlite3.Connection, config: Config) -> Any:
    q = _queries()
    overview = q.get_overview(conn)
    settings = overview.get("settings") or {}
    paused_raw = dbmod.get_setting(conn, "paused", dbmod.DEFAULT_SETTINGS.get("paused", "0")) or "0"
    mode = str(settings.get("publish_mode") or dbmod.DEFAULT_SETTINGS.get("publish_mode", "draft_only"))
    if mode == "draft_only":
        mode_label = "仅草稿"
    elif mode == "auto_publish":
        mode_label = "自动发帖"
    else:
        mode_label = mode
    auto_raw = dbmod.get_setting(
        conn, "auto_reply_enabled", dbmod.DEFAULT_SETTINGS.get("auto_reply_enabled", "0")
    ) or "0"
    paused = "是" if settings.get("paused") else "否"
    auto_reply = "开启" if settings.get("auto_reply_enabled") else "关闭"

    today = overview.get("today") or {}
    counts = today.get("status_counts") or {}
    counts_line = "、".join(f"{k}={int(v or 0)}" for k, v in counts.items()) or "无"
    overall = overview.get("health_overall") or "unknown"

    lines = [
        "📊 <b>自动化状态</b>",
        "━━━━━━━━━━━━",
        f"暂停：{paused}（paused={_esc(paused_raw)}）",
        f"发布模式：{_esc(mode_label)}（publish_mode={_esc(mode)}）",
        f"自动回复：{auto_reply}（auto_reply_enabled={_esc(auto_raw)}）",
        "",
        f"今日（{_esc(today.get('date', ''))}）状态计数：{_esc(counts_line)}",
        (
            f"  已发布 {today.get('published', 0)} / 待发 {today.get('planned', 0)}"
            f" / 失败 {today.get('failed', 0)} / 跳过 {today.get('skipped', 0)}"
            f"（合计 {today.get('total', 0)}）"
        ),
        "",
        f"健康（总体 {_esc(overall)}）",
    ]

    anomalies = [
        h for h in (overview.get("latest_health") or [])
        if str(h.get("status")) in ("warn", "error")
    ]
    if anomalies:
        lines.append("⚠️ 最新健康异常")
        for h in anomalies[:5]:
            st = str(h.get("status") or "")
            lines.append(
                f"  [{_esc(st)}] {_esc(h.get('check_name'))}: {_esc(_clip(h.get('detail'), 100))}"
            )
    else:
        lines.append(f"最新健康异常：无（总体 {_esc(overall)}）")
    lines.extend([
        "",
        "待办",
        f"  · 待人工评论：{overview.get('pending_comments', 0)} 条",
        f"  · 待发告警：{overview.get('pending_alerts', 0)} 条",
    ])
    return BotReply("\n".join(lines), parse_mode="HTML")


def _fmt_hhmm(value: Any, tz_name: Optional[str]) -> str:
    if not value:
        return "-"
    dt = parse_datetime(value, tz_name)
    if dt is not None:
        try:
            return dt.astimezone(get_tz(tz_name)).strftime("%H:%M")
        except Exception:  # noqa: BLE001
            return dt.strftime("%H:%M")
    return str(value)


def _fmt_full_time(value: Any, tz_name: Optional[str]) -> str:
    if not value:
        return "-"
    dt = parse_datetime(value, tz_name)
    if dt is None:
        return str(value)
    try:
        return dt.astimezone(get_tz(tz_name)).strftime("%Y-%m-%d %H:%M")
    except Exception:  # noqa: BLE001
        return dt.strftime("%Y-%m-%d %H:%M")


def _today_groups(
    conn: sqlite3.Connection,
    config: Config,
    now_dt: Optional[datetime] = None,
) -> tuple:
    q = _queries()
    tz_name = getattr(config, "tz", None)
    if now_dt is None:
        now_dt = datetime.now(get_tz(tz_name))
    today = now_dt.strftime("%Y-%m-%d")
    posts = q.list_posts(conn, date=today, limit=200)
    pending_statuses = set(q.PENDING_POST_STATUSES)
    planned = [p for p in posts if p.get("status") in pending_statuses]
    published = [p for p in posts if p.get("status") == "published"]
    planned.sort(key=lambda p: (str(p.get("target_at") or p.get("actual_at") or ""), int(p.get("id") or 0)))
    published.sort(key=lambda p: (str(p.get("actual_at") or p.get("target_at") or ""), int(p.get("id") or 0)))
    return tz_name, today, planned, published


def _build_today_text(
    conn: sqlite3.Connection,
    config: Config,
    *,
    now_dt: Optional[datetime] = None,
) -> str:
    tz_name, today, planned, published = _today_groups(conn, config, now_dt)

    def _line(post: Dict[str, Any]) -> str:
        status = post.get("status")
        when = post.get("actual_at") if status == "published" else (post.get("target_at") or post.get("actual_at"))
        summary = _clip(post.get("summary") or post.get("topic_title") or "（无摘要）", 40)
        suffix = f" · contentId={post.get('content_id')}" if post.get("content_id") else ""
        return f"  #{post.get('id')} [{status}] {_fmt_hhmm(when, tz_name)} · {summary}{suffix}"

    def _append_plain(lines: List[str], items: List[Dict[str, Any]]) -> None:
        for k, p in enumerate(items):
            if k > 0:
                lines.append("  ────────────")
            lines.append(_line(p))

    lines = [f"📅 今日 {today}", "━━━━━━━━━━━━", f"⏳ 已排期（{len(planned)}）："]
    if planned:
        _append_plain(lines, planned)
    else:
        lines.append("  （无）")
    lines.append("")
    lines.append(f"✅ 已发布（{len(published)}）：")
    if published:
        _append_plain(lines, published)
    else:
        lines.append("  （无）")
    return "\n".join(lines)


def _build_today_reply(
    conn: sqlite3.Connection,
    config: Config,
    *,
    now_dt: Optional[datetime] = None,
) -> Any:
    """Bot 回复「今日」：HTML 分块排版 + 底部每个帖子一个「查看正文 N」按钮。"""
    tz_name, today, planned, published = _today_groups(conn, config, now_dt)
    ordered = [(p, "planned") for p in planned] + [(p, "published") for p in published]

    def _block(idx: int, post: Dict[str, Any]) -> List[str]:
        status = str(post.get("status") or "")
        label = _STATUS_LABEL.get(status, status)
        when = post.get("actual_at") if status == "published" else (post.get("target_at") or post.get("actual_at"))
        summary = _clip(post.get("summary") or post.get("topic_title") or "（无摘要）", 45)
        out = [f"<b>{idx} · {_esc(_fmt_hhmm(when, tz_name))} · {_esc(label)}</b>"]
        out.append(f"摘要：{_esc(summary)}")
        if post.get("format_type"):
            out.append(f"格式：{_esc(_clip(post.get('format_type'), 30))}")
        if post.get("topic_title"):
            out.append(f"话题：{_esc(_clip(post.get('topic_title'), 30))}")
        id_line = f"#{post.get('id')}"
        if status == "published" and post.get("content_id"):
            id_line += f" · contentId={_esc(post.get('content_id'))}"
        out.append(id_line)
        return out

    def _append_section(title: str, items: List[Dict[str, Any]], start_idx: int) -> None:
        lines.append(title)
        if not items:
            lines.append("   （无）")
            return
        for k, p in enumerate(items):
            if k > 0:
                lines.append("")
                lines.append("────────────────")
                lines.append("")
            lines.extend(_block(start_idx + k + 1, p))

    lines = [f"📅 <b>今日 {_esc(today)}</b>", "━━━━━━━━━━━━", ""]
    _append_section(f"⏳ <b>已排期（{len(planned)}）</b>", planned, 0)
    lines.append("")
    lines.append("━━━━━━━━━━━━")
    _append_section(f"✅ <b>已发布（{len(published)}）</b>", published, len(planned))

    buttons: List[Dict[str, str]] = []
    for i, (p, _kind) in enumerate(ordered, 1):
        buttons.append({"text": f"查看正文 {i}", "callback_data": f"post:view:{int(p.get('id'))}"})
    markup: Optional[Dict[str, Any]] = None
    if buttons:
        rows = [buttons[k:k + 3] for k in range(0, len(buttons), 3)]
        markup = {"inline_keyboard": rows}
    return BotReply("\n".join(lines), markup, parse_mode="HTML")


def _build_post_detail(conn: sqlite3.Connection, config: Config, post_id: Any) -> Any:
    """「查看正文」按钮：展示单篇帖子的完整信息与正文。"""
    try:
        pid = int(post_id)
    except (TypeError, ValueError):
        return "帖子 ID 无效。"
    row = conn.execute("SELECT * FROM posts WHERE id = ?", (pid,)).fetchone()
    if row is None:
        return f"未找到帖子 #{pid}。"
    post = dict(row)
    tz_name = getattr(config, "tz", None)
    status = str(post.get("status") or "")
    label = _STATUS_LABEL.get(status, status)
    lines = [
        f"📄 <b>帖子 #{pid}</b>",
        "━━━━━━━━━━━━",
        f"状态：<b>{_esc(label)}</b>（{_esc(status)}）",
    ]
    if post.get("target_at"):
        lines.append(f"计划时间：{_esc(_fmt_full_time(post.get('target_at'), tz_name))}")
    if post.get("actual_at"):
        lines.append(f"实际时间：{_esc(_fmt_full_time(post.get('actual_at'), tz_name))}")
    if post.get("format_type"):
        lines.append(f"格式：{_esc(post.get('format_type'))}")
    if post.get("topic_title"):
        lines.append(f"话题：{_esc(post.get('topic_title'))}")
    if post.get("content_id"):
        lines.append(f"contentId：<code>{_esc(post.get('content_id'))}</code>")
    try:
        imgs = json.loads(post.get("image_paths_json") or "[]")
        if not isinstance(imgs, list):
            imgs = []
    except (TypeError, ValueError):
        imgs = []
    lines.append(f"配图：{len(imgs)} 张" if imgs else "配图：无")
    if post.get("summary"):
        lines.append(f"摘要：{_esc(post.get('summary'))}")
    if post.get("last_error") and status in ("failed", "reviewed", "ready"):
        lines.append(f"最近错误：{_esc(_clip(post.get('last_error'), 200))}")
    body = str(post.get("final_text") or post.get("draft_text") or "").strip()
    lines.append("")
    lines.append("<b>正文</b>")
    if body:
        lines.append(_esc(body))
    else:
        lines.append("<i>（正文尚未生成，通常在目标时间前约 25 分钟自动生成）</i>")
    markup = {"inline_keyboard": [[{"text": "返回今日", "callback_data": "today:show"}]]}
    return BotReply("\n".join(lines), markup, parse_mode="HTML")


def build_today_report(
    conn: sqlite3.Connection,
    config: Config,
    *,
    now_dt: Optional[datetime] = None,
) -> str:
    """每日早报推送用文本：/today 的今日排期与已发布列表 + 待人工评论数。"""
    base = _build_today_text(conn, config, now_dt=now_dt)
    try:
        q = _queries()
        overview = q.get_overview(conn)
        pending = int(overview.get("pending_comments") or 0)
    except Exception:  # noqa: BLE001
        pending = 0
    tail = f"待人工评论：{pending} 条" + ("（发 /comments 查看）" if pending else "")
    return base + "\n\n" + tail


def _run_health_command(
    conn: sqlite3.Connection,
    config: Config,
    health_runner: Optional[Callable[..., Dict[str, Any]]] = None,
) -> Any:
    try:
        runner = health_runner or health_mod.run_health
        result = runner(conn, config)
    except Exception as e:  # noqa: BLE001
        return f"健康检查执行失败：{_safe_error(e, config)}"
    if not isinstance(result, dict):
        return "健康检查已执行，但未返回有效结果。"
    status = str(result.get("status", "unknown"))
    lines = [f"🩺 <b>健康检查结果：{_esc(status)}</b>", "━━━━━━━━━━━━"]
    for check in result.get("checks") or []:
        if not isinstance(check, dict):
            continue
        st = str(check.get("status") or "unknown")
        emoji = _HEALTH_EMOJI.get(st, "•")
        lines.append(
            f"{emoji} [{_esc(st)}] {_esc(check.get('name'))}: {_esc(_clip(check.get('detail'), 150))}"
        )
    return BotReply("\n".join(lines), parse_mode="HTML")


def _build_comments_text(conn: sqlite3.Connection, limit: int = 20) -> str:
    return str(_build_comments_reply(conn, limit=limit))


def _build_comments_reply(conn: sqlite3.Connection, limit: int = 20) -> Any:
    q = _queries()
    items = q.list_comments(conn, bucket="human", limit=limit)
    if not items:
        return "暂无待人工处理的评论。"
    lines = [f"💬 <b>待人工处理的评论（显示 {len(items)} 条）</b>", "━━━━━━━━━━━━"]
    keyboard: List[List[Dict[str, str]]] = []
    for idx, item in enumerate(items, 1):
        author = item.get("author_name") or "匿名"
        comment_id = item.get("comment_id")
        lines.append(
            f"{idx}. <b>{_esc(author)}</b> · 评论 <code>{_esc(comment_id)}</code>"
            f"（记录 ID {item.get('id')}）"
        )
        lines.append(f"   [{_esc(item.get('action'))}/{_esc(item.get('classification'))}]")
        lines.append(f"   内容：{_esc(_clip(item.get('text'), MAX_MESSAGE_SNIPPET))}")
        if item.get("post_id"):
            post_ref = f"帖子 #{item.get('post_id')}"
        else:
            post_ref = f"contentId={item.get('content_id')}"
        post_summary = item.get("post_summary") or item.get("post_topic_title")
        if post_summary:
            post_ref += f" · {_clip(post_summary, 30)}"
        lines.append(f"   {_esc(post_ref)}")
        if idx < len(items):
            lines.append("")
        rid = item.get("id")
        if rid is not None:
            keyboard.append([
                {"text": f"{idx} AI回复", "callback_data": f"cmt:ai:{int(rid)}"},
                {"text": f"{idx} 忽略", "callback_data": f"cmt:ignore:{int(rid)}"},
                {"text": f"{idx} 评论", "callback_data": f"cmt:reply:{int(rid)}"},
            ])
    lines.append("")
    lines.append(
        "操作：点下方按钮；也可用 /ignore <comment_id> · /reply <comment_id> <回复文本> · "
        "/ai <comment_id>"
    )
    markup = {"inline_keyboard": keyboard} if keyboard else None
    return BotReply("\n".join(lines), markup, parse_mode="HTML")


def _db_summary_for_llm(conn: sqlite3.Connection, config: Config) -> str:
    """只读数据库摘要（供自由文本问答使用，控制长度）。"""
    q = _queries()
    overview = q.get_overview(conn)
    settings = overview.get("settings") or {}
    today = overview.get("today") or {}
    counts = today.get("status_counts") or {}
    nonzero = "、".join(f"{k}={v}" for k, v in counts.items() if int(v or 0) > 0) or "无"
    anomalies = [
        h for h in (overview.get("latest_health") or [])
        if str(h.get("status")) in ("warn", "error")
    ]
    mode = str(settings.get("publish_mode") or "draft_only")
    parts = [
        f"当前时间：{now_iso(getattr(config, 'tz', None))}",
        (
            f"暂停：{'是' if settings.get('paused') else '否'}；发布模式：{mode}；"
            f"自动回复：{'开启' if settings.get('auto_reply_enabled') else '关闭'}"
        ),
        f"今日（{today.get('date', '')}）状态计数：{nonzero}",
        f"待人工评论：{overview.get('pending_comments', 0)} 条；待发告警：{overview.get('pending_alerts', 0)} 条",
        f"健康总体：{overview.get('health_overall', 'unknown')}",
    ]
    if anomalies:
        parts.append(
            "最新健康异常："
            + "；".join(
                f"[{h.get('status')}] {h.get('check_name')}: {_clip(h.get('detail'), 100)}"
                for h in anomalies[:5]
            )
        )
    recent_steps = overview.get("recent_steps") or []
    if recent_steps:
        parts.append(
            "最近步骤："
            + "；".join(
                f"{s.get('step_name')}[{s.get('status')}] {_clip(s.get('summary'), 60)}"
                for s in recent_steps[:3]
            )
        )
    return "\n".join(parts)


def _answer_free_text(
    conn: sqlite3.Connection,
    config: Config,
    question: str,
    llm: Any,
) -> str:
    if llm is None:
        return "未启用 LLM 问答。发送 /help 查看可用命令。"
    try:
        summary = _db_summary_for_llm(conn, config)
    except Exception as e:  # noqa: BLE001
        logger.warning("构造 LLM 摘要失败：%s", _safe_error(e, config))
        summary = "（数据库摘要读取失败）"
    prompt = f"【当前数据库摘要】\n{summary}\n\n【用户问题】\n{question}"
    try:
        qa_system = prompts_loader.load_prompt("tg_bot_qa_system", config)
        result = llm.generate_text(prompt, system=qa_system)
    except Exception as e:  # noqa: BLE001
        return f"LLM 回答失败：{_safe_error(e, config)}"
    text = getattr(result, "text", None)
    if text is None and isinstance(result, str):
        text = result
    reply = str(text or "").strip()
    return reply or "（模型没有返回内容）"


# ---------------------------------------------------------------------------
# AI 回复建议 / 手动评论输入 / 按钮回调
# ---------------------------------------------------------------------------

def _handle_ai_suggest(
    conn: sqlite3.Connection,
    config: Config,
    llm: Any,
    comment_ref: Any,
) -> str:
    """生成 AI 分析+回复建议并写入待确认状态；返回要发给用户的确认消息。"""
    if llm is None:
        return "未启用 LLM，无法生成 AI 回复；可用 /reply <comment_id> <回复文本> 手动回复。"
    from . import replies as replies_mod
    res = replies_mod.suggest_comment_reply(conn, config, llm, comment_ref)
    if not res.get("ok"):
        return f"AI 生成回复失败：{res.get('error') or '未知错误'}"
    q = _queries()
    try:
        q.update_comment_action(
            conn, res["comment_row_id"], "save_draft", reply_text=res["reply"]
        )
        if res.get("previous_action") == "pending_reply":
            # 原评论在自动回复队列里：转人工确认态，避免 AI 文案未经 /accept 被自动发出
            q.update_comment_action(conn, res["comment_row_id"], "needs_human")
    except Exception:  # noqa: BLE001
        logger.warning("保存 AI 回复草稿失败（继续保留待确认）")
    pending = {
        "comment_row_id": res["comment_row_id"],
        "comment_id": res["comment_id"],
        "content_id": res["content_id"],
        "author": res["author"],
        "analysis": res.get("analysis") or "",
        "reply": res["reply"],
        "created_at": now_iso(getattr(config, "tz", None)),
    }
    _set_pending_reply(conn, pending)
    _set_manual_target(conn, None)
    lines = ["🤖 <b>AI 回复建议</b>", "━━━━━━━━━━━━"]
    if pending["analysis"]:
        lines.append(f"AI 分析：{_esc(pending['analysis'])}")
    lines.append(f"<b>将要回复 {_esc(pending['author'])}，内容为：{_esc(pending['reply'])}</b>")
    lines.append(f"（评论 comment_id={_esc(pending['comment_id'])} · 记录 ID {pending['comment_row_id']}）")
    lines.append("确认发送吗？请点击下方按钮：")
    return BotReply("\n".join(lines), _confirm_keyboard(pending["comment_row_id"]), parse_mode="HTML")


def _handle_manual_reply_text(
    conn: sqlite3.Connection,
    config: Config,
    target: Dict[str, Any],
    text: str,
) -> str:
    """用户点了「评论」按钮后发来的下一条文字：保存为待确认回复。"""
    _set_manual_target(conn, None)
    row_id = target.get("comment_row_id")
    try:
        row = conn.execute("SELECT * FROM comments WHERE id = ?", (int(row_id),)).fetchone()
    except (TypeError, ValueError):
        row = None
    if row is None:
        return "未找到要回复的评论，手动回复已取消。"
    author = str(row["author_name"] or "匿名")
    comment_id = str(row["comment_id"])
    if str(row["action"] or "") == "replied" and str(row["reply_status"] or "") == "sent":
        return "该评论已回复过，手动回复已取消。"
    reply = str(text or "").strip()[:500]
    if not reply:
        return "回复内容为空，手动回复已取消。"
    q = _queries()
    try:
        q.update_comment_action(conn, int(row["id"]), "save_draft", reply_text=reply)
        if str(row["action"] or "") == "pending_reply":
            q.update_comment_action(conn, int(row["id"]), "needs_human")
    except Exception:  # noqa: BLE001
        logger.warning("保存手动回复草稿失败（继续保留待确认）")
    pending = {
        "comment_row_id": int(row["id"]),
        "comment_id": comment_id,
        "content_id": str(row["content_id"] or ""),
        "author": author,
        "analysis": "",
        "reply": reply,
        "created_at": now_iso(getattr(config, "tz", None)),
    }
    _set_pending_reply(conn, pending)
    return BotReply(
        (
            f"<b>将要回复 {_esc(author)}，内容为：{_esc(reply)}</b>\n"
            f"（评论 comment_id={_esc(comment_id)} · 记录 ID {int(row['id'])}）\n"
            "确认发送吗？请点击下方按钮："
        ),
        _confirm_keyboard(row["id"]),
        parse_mode="HTML",
    )


def _handle_callback_query(
    conn: sqlite3.Connection,
    config: Config,
    data: str,
    llm: Any = None,
    runner: Optional[Callable[..., Any]] = None,
) -> str:
    """处理 inline 按钮回调：cmt:ai|ignore|reply:<rid>、cfm:accept|cancel:<rid>、post:view:<id>、today:show。"""
    data_s = str(data or "")
    if data_s == "today:show":
        return _build_today_reply(conn, config)
    if data_s.startswith("post:view:"):
        return _build_post_detail(conn, config, data_s.split(":", 2)[2])
    parts = data_s.split(":")
    if len(parts) >= 2 and parts[0] == "cfm":
        cfm_action = parts[1]
        rid = parts[2] if len(parts) > 2 else ""
        pending = _get_pending_reply(conn)
        if cfm_action == "accept":
            if not pending:
                return "当前没有待确认的回复。"
            if rid and str(pending.get("comment_row_id")) != str(rid):
                return "这条确认已失效，请以最新消息为准。"
            from . import replies as replies_mod
            res = replies_mod.send_approved_reply(
                conn,
                config,
                pending.get("comment_row_id"),
                pending.get("reply") or "",
                runner=runner,
            )
            if res.get("ok"):
                _set_pending_reply(conn, None)
                _set_manual_target(conn, None)
                return (
                    f"✅ 已回复 {res.get('author') or pending.get('author')}"
                    f"（comment_id={res.get('comment_id') or pending.get('comment_id')}）："
                    f"{res.get('reply') or pending.get('reply')}"
                )
            return (
                f"❌ 回复发送失败：{res.get('error') or '未知错误'}。"
                "待确认回复已保留，可再点「确认发送」重试，或点「取消」。"
            )
        if cfm_action == "cancel":
            _set_manual_target(conn, None)
            if not pending:
                return "当前没有待确认的回复。"
            _set_pending_reply(conn, None)
            return f"已取消待发送回复（{pending.get('author')}）。"
        return "无法识别的按钮操作。"
    if len(parts) != 3 or parts[0] != "cmt":
        return "无法识别的按钮操作。"
    action, raw_id = parts[1], parts[2]
    try:
        row_id = int(raw_id)
    except (TypeError, ValueError):
        return "评论按钮参数无效。"
    if action == "ai":
        return _handle_ai_suggest(conn, config, llm, row_id)
    if action == "ignore":
        q = _queries()
        res = q.update_comment_action(conn, row_id, "ignore")
        if res is None:
            return "未找到评论。"
        pending = _get_pending_reply(conn)
        if pending and str(pending.get("comment_row_id")) == str(row_id):
            _set_pending_reply(conn, None)
        manual = _get_manual_target(conn)
        if manual and str(manual.get("comment_row_id")) == str(row_id):
            _set_manual_target(conn, None)
        return f"已忽略评论 {res['comment_id']}（记录 ID {res['id']}）。"
    if action == "reply":
        row = conn.execute("SELECT * FROM comments WHERE id = ?", (row_id,)).fetchone()
        if row is None:
            return "未找到评论。"
        if str(row["action"] or "") == "replied" and str(row["reply_status"] or "") == "sent":
            return "该评论已回复过。"
        author = str(row["author_name"] or "匿名")
        _set_pending_reply(conn, None)
        _set_manual_target(conn, {
            "comment_row_id": row_id,
            "comment_id": str(row["comment_id"]),
            "author": author,
            "created_at": now_iso(getattr(config, "tz", None)),
        })
        return (
            f"请直接发送要回复 {author} 的文字（下一条消息），"
            "发送前会先让你确认；/cancel 取消。"
        )
    return "无法识别的按钮操作。"


# ---------------------------------------------------------------------------
# 消息路由
# ---------------------------------------------------------------------------

def _route_message(
    conn: sqlite3.Connection,
    config: Config,
    text: str,
    llm: Any = None,
    health_runner: Optional[Callable[..., Dict[str, Any]]] = None,
    runner: Optional[Callable[..., Any]] = None,
) -> str:
    raw = (text or "").strip()
    if not raw:
        return "目前只支持文本消息。"

    if not raw.startswith("/") and raw not in CN_COMMAND_ALIASES:
        manual = _get_manual_target(conn)
        if manual:
            return _handle_manual_reply_text(conn, config, manual, raw)

    if raw in CN_COMMAND_ALIASES:
        cmd = CN_COMMAND_ALIASES[raw]
        args_text = ""
    elif raw.startswith("/"):
        head, _, rest = raw.partition(" ")
        cmd = head[1:].split("@", 1)[0].strip().lower()
        args_text = rest.strip()
        cmd = CN_COMMAND_ALIASES.get(cmd, cmd)
    else:
        return _answer_free_text(conn, config, raw, llm)

    # 任何斜杠命令都清掉「等待手动评论输入」状态，避免误把下一条普通文本当回复
    _set_manual_target(conn, None)
    try:
        if cmd in ("menu", "start"):
            return BotReply(
                "按钮菜单已启用：点下方按钮即可（状态 / 今日 / 评论 / 健康 / 暂停 / 恢复）。",
                _menu_keyboard(),
            )

        if cmd == "help":
            return BotReply(HELP_TEXT, _menu_keyboard())

        if cmd == "status":
            return _build_status_text(conn, config)

        if cmd == "today":
            return _build_today_reply(conn, config)

        if cmd == "health":
            return _run_health_command(conn, config, health_runner=health_runner)

        if cmd in ("pause", "resume"):
            q = _queries()
            q.update_settings(conn, {"paused": "1" if cmd == "pause" else "0"})
            return "已暂停自动执行。" if cmd == "pause" else "已恢复自动执行。"

        if cmd == "mode":
            arg = args_text.strip().lower()
            mapping = {
                "draft": "draft_only",
                "draft_only": "draft_only",
                "auto": "auto_publish",
                "auto_publish": "auto_publish",
            }
            if arg not in mapping:
                return "用法：/mode draft|auto（draft=仅草稿，auto=自动发帖）"
            target = mapping[arg]
            q = _queries()
            q.update_settings(conn, {"publish_mode": target})
            label = "仅草稿（draft_only）" if target == "draft_only" else "自动发帖（auto_publish）"
            return f"发布模式已切换为：{label}"

        if cmd == "autoreply":
            arg = args_text.strip().lower()
            if arg in ("on", "1", "true", "yes", "开启", "开"):
                value, label = "1", "开启"
            elif arg in ("off", "0", "false", "no", "关闭", "关"):
                value, label = "0", "关闭"
            else:
                return "用法：/autoreply on|off"
            q = _queries()
            q.update_settings(conn, {"auto_reply_enabled": value})
            return f"自动回复已{label}。"

        if cmd in ("skip", "ready"):
            if not args_text:
                return f"用法：/{cmd} <post_id>"
            try:
                pid = int(args_text.split()[0])
            except (TypeError, ValueError, IndexError):
                return f"帖子 ID 无效：{_clip(args_text, 40)}"
            action = "skip" if cmd == "skip" else "mark_ready"
            q = _queries()
            res = q.update_post_action(conn, pid, action)
            if res is None:
                return f"未找到帖子 #{pid}。"
            if cmd == "skip":
                return f"已跳过帖子 #{pid}（{res['previous_status']} → {res['status']}）。"
            return f"帖子 #{pid} 已标记就绪（{res['previous_status']} → {res['status']}）。"

        if cmd == "comments":
            return _build_comments_reply(conn)

        if cmd == "ignore":
            if not args_text:
                return "用法：/ignore <comment_id>"
            cid = args_text.split()[0]
            q = _queries()
            res = q.update_comment_action(conn, cid, "ignore")
            if res is None:
                return f"未找到评论：{cid}"
            return f"已忽略评论 {res['comment_id']}（记录 ID {res['id']}）。"

        if cmd == "reply":
            parts = args_text.split(None, 1)
            if len(parts) < 2 or not parts[1].strip():
                return "用法：/reply <comment_id> <回复文本>"
            cid, reply_text = parts[0], parts[1].strip()
            q = _queries()
            res = q.update_comment_action(conn, cid, "queue_reply", reply_text=reply_text)
            if res is None:
                return f"未找到评论：{cid}"
            return (
                f"已保存回复并加入发送队列：评论 {res['comment_id']}"
                f"（记录 ID {res['id']}），计划发送时间 {res.get('planned_reply_at') or '-'}。"
            )

        if cmd == "ai":
            if not args_text:
                return "用法：/ai <comment_id>（先发 /comments 查看评论 ID）"
            return _handle_ai_suggest(conn, config, llm, args_text.split()[0])

        if cmd == "accept":
            pending = _get_pending_reply(conn)
            if not pending:
                return "当前没有待确认的回复。先用 /ai <comment_id> 生成一条。"
            from . import replies as replies_mod
            res = replies_mod.send_approved_reply(
                conn,
                config,
                pending.get("comment_row_id"),
                pending.get("reply") or "",
                runner=runner,
            )
            if res.get("ok"):
                _set_pending_reply(conn, None)
                return (
                    f"✅ 已回复 {res.get('author') or pending.get('author')}"
                    f"（comment_id={res.get('comment_id') or pending.get('comment_id')}）："
                    f"{res.get('reply') or pending.get('reply')}"
                )
            return (
                f"❌ 回复发送失败：{res.get('error') or '未知错误'}。"
                "待确认回复已保留，可稍后重试 /accept，或 /cancel 取消。"
            )

        if cmd == "cancel":
            pending = _get_pending_reply(conn)
            _set_pending_reply(conn, None)
            _set_manual_target(conn, None)
            if not pending:
                return "当前没有待确认的回复。"
            return f"已取消待发送回复（{pending.get('author')}）。"

        return f"未知命令：/{cmd}。发送 /help 查看可用命令。"
    except ValueError as e:
        return f"操作失败：{e}"
    except Exception as e:  # noqa: BLE001
        logger.warning("处理 Telegram 命令失败：%s", _safe_error(e, config))
        return f"处理命令时出错：{type(e).__name__}"


# ---------------------------------------------------------------------------
# 单轮处理 / 常驻模式
# ---------------------------------------------------------------------------

def run_once(
    conn: sqlite3.Connection,
    config: Config,
    client: Optional[TelegramClient] = None,
    llm: Any = None,
    health_runner: Optional[Callable[..., Dict[str, Any]]] = None,
    runner: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    """拉取并处理一轮 Telegram 更新，返回处理统计。"""
    tg = client or TelegramClient.from_config(config)
    last_id = _get_last_update_id(conn)
    if not tg.is_configured():
        return {
            "status": "skipped",
            "reason": "telegram_not_configured",
            "processed": 0,
            "handled": 0,
            "ignored": 0,
            "replies_sent": 0,
            "last_update_id": last_id,
        }

    offset = last_id + 1 if last_id is not None else None
    try:
        poll_timeout = int(getattr(config, "tg_poll_timeout_sec", 25) or 25)
    except (TypeError, ValueError):
        poll_timeout = 25
    try:
        updates = tg.get_updates(offset=offset, timeout=poll_timeout)
    except Exception as e:  # noqa: BLE001
        safe = mask_token(str(e), getattr(config, "tg_bot_token", ""))
        logger.warning("拉取 Telegram 更新失败：%s", safe)
        return {
            "status": "error",
            "error": safe,
            "processed": 0,
            "handled": 0,
            "ignored": 0,
            "replies_sent": 0,
            "last_update_id": last_id,
        }

    if not isinstance(updates, list):
        updates = []
    clean_updates = [u for u in updates if isinstance(u, dict)]
    try:
        clean_updates.sort(key=lambda u: int(u.get("update_id") or 0))
    except (TypeError, ValueError):
        pass

    stats: Dict[str, Any] = {
        "status": "ok",
        "processed": 0,
        "handled": 0,
        "ignored": 0,
        "replies_sent": 0,
        "last_update_id": last_id,
        "errors": [],
    }
    allowed_chat = str(getattr(config, "tg_chat_id", "") or "").strip()

    for update in clean_updates:
        uid = update.get("update_id")
        stats["processed"] += 1
        callback = update.get("callback_query")
        if isinstance(callback, dict):
            cb_id = callback.get("id")
            cb_msg = callback.get("message") if isinstance(callback.get("message"), dict) else {}
            cb_chat = cb_msg.get("chat") if isinstance(cb_msg.get("chat"), dict) else {}
            cb_chat_id = cb_chat.get("id")
            if str(cb_chat_id) != allowed_chat:
                logger.warning("忽略未授权 Telegram 按钮回调 chat_id=%s", cb_chat_id)
                stats["ignored"] += 1
                if cb_id is not None and hasattr(tg, "answer_callback_query"):
                    try:
                        tg.answer_callback_query(cb_id)
                    except Exception:  # noqa: BLE001
                        pass
                if uid is not None:
                    _set_last_update_id(conn, uid)
                    stats["last_update_id"] = uid
                continue
            try:
                reply = _handle_callback_query(
                    conn, config, str(callback.get("data") or ""), llm=llm, runner=runner
                )
            except Exception as e:  # noqa: BLE001
                logger.warning("处理按钮回调异常：%s", _safe_error(e, config))
                reply = f"按钮处理出错：{type(e).__name__}"
            stats["handled"] += 1
            if cb_id is not None and hasattr(tg, "answer_callback_query"):
                try:
                    tg.answer_callback_query(cb_id)
                except Exception:  # noqa: BLE001
                    pass
            try:
                _send_bot_reply(tg, reply, cb_chat_id)
                stats["replies_sent"] += 1
                cb_data = str(callback.get("data") or "")
                if (
                    cb_data.startswith("cfm:")
                    and (str(reply).startswith("✅") or str(reply).startswith("已取消"))
                    and hasattr(tg, "edit_message_reply_markup")
                ):
                    try:
                        tg.edit_message_reply_markup(
                            chat_id=cb_chat_id, message_id=cb_msg.get("message_id")
                        )
                    except Exception:  # noqa: BLE001
                        pass
            except Exception as e:  # noqa: BLE001
                safe = mask_token(str(e), getattr(config, "tg_bot_token", ""))
                logger.warning("发送按钮回调回复失败：%s", safe)
                stats["errors"].append(safe)
            if uid is not None:
                _set_last_update_id(conn, uid)
                stats["last_update_id"] = uid
            continue
        message = update.get("message")
        if not isinstance(message, dict):
            # 非消息类更新：仅推进游标，避免重复拉取
            if uid is not None:
                _set_last_update_id(conn, uid)
                stats["last_update_id"] = uid
            continue

        chat = message.get("chat")
        chat_id = chat.get("id") if isinstance(chat, dict) else None
        if str(chat_id) != allowed_chat:
            logger.warning("忽略未授权 Telegram 会话 chat_id=%s", chat_id)
            stats["ignored"] += 1
            if uid is not None:
                _set_last_update_id(conn, uid)
                stats["last_update_id"] = uid
            continue

        text = message.get("text")
        if not isinstance(text, str) or not text.strip():
            reply = "目前只支持文本消息。"
        else:
            try:
                reply = _route_message(
                    conn,
                    config,
                    text,
                    llm=llm,
                    health_runner=health_runner,
                    runner=runner,
                )
            except Exception as e:  # noqa: BLE001
                logger.warning("处理消息异常：%s", _safe_error(e, config))
                reply = f"处理消息时出错：{type(e).__name__}"

        stats["handled"] += 1
        try:
            _send_bot_reply(tg, reply, chat_id)
            stats["replies_sent"] += 1
        except Exception as e:  # noqa: BLE001
            safe = mask_token(str(e), getattr(config, "tg_bot_token", ""))
            logger.warning("发送 Telegram 回复失败：%s", safe)
            stats["errors"].append(safe)

        if uid is not None:
            _set_last_update_id(conn, uid)
            stats["last_update_id"] = uid

    return stats


def run_forever(
    config: Config,
    *,
    llm: Any = None,
    max_iterations: Optional[int] = None,
    sleep_sec: float = 1.0,
) -> int:
    """独立常驻模式：长轮询 Telegram 更新并处理。返回进程退出码。"""
    _lower_process_priority()
    lock_fh = _try_acquire_bot_lock(getattr(config, "db_path", ""))
    if lock_fh is None:
        print("[tg-bot] 已有另一个常驻 tg-bot 在运行，本次启动退出（避免重复轮询冲突）")
        return 1
    conn = dbmod.init_db(config.db_path)
    if llm is None:
        try:
            from .llm import LLMClient
            llm = LLMClient(config)
        except Exception as e:  # noqa: BLE001
            logger.warning("LLM 客户端初始化失败，自由文本问答将不可用：%s", _safe_error(e, config))
            llm = None
    print(f"[tg-bot] 启动，轮询超时 {getattr(config, 'tg_poll_timeout_sec', 25)}s（Ctrl+C 退出）")
    iterations = 0
    try:
        while True:
            if max_iterations is not None and iterations >= max_iterations:
                break
            iterations += 1
            try:
                res = run_once(conn, config, llm=llm)
                status = res.get("status")
                if status == "skipped":
                    print("[tg-bot] Telegram 未配置（TG_BOT_TOKEN / TG_CHAT_ID），退出")
                    return 1
                if status == "error":
                    print(f"[tg-bot] 拉取失败：{res.get('error')}")
                    time.sleep(max(0.0, float(sleep_sec)))
            except KeyboardInterrupt:
                raise
            except Exception as e:  # noqa: BLE001
                print(f"[tg-bot] 运行异常：{_safe_error(e, config)}")
                time.sleep(max(0.0, float(sleep_sec)))
    except KeyboardInterrupt:
        print("[tg-bot] 已停止")
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass
        _release_bot_lock(lock_fh)
    return 0
