# -*- coding: utf-8 -*-
"""极简双向 Telegram Bot：命令控制 + 自由文本问答（可选 LLM）。

- run_once(conn, config, client=None, llm=None)：供调度器每轮调用一次。
- run_forever(config)：独立常驻长轮询模式。
- 严格白名单：仅处理 chat.id == config.tg_chat_id 的消息，陌生人忽略并记 warn。
- 持久化 tg_last_update_id 到 settings 表，重启不重放历史命令。
- 写操作全部复用 dashboard.queries 的受控动作（不直接改 published 等状态）。
"""

from __future__ import annotations

import logging
import sqlite3
import time
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional

from . import db as dbmod
from . import health as health_mod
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
}

LLM_SYSTEM_PROMPT = (
    "你是 OKX 星球自动化值守助手。只依据提供的数据库摘要回答用户问题，"
    "不知道的信息明确说不知道，不要编造数据；用简体中文简短回答（尽量 150 字以内）。"
)


def _queries():
    """延迟导入面板数据层，避免 automation 模块单独使用时强依赖 dashboard。"""
    from dashboard import queries
    return queries


def _clip(text: Any, limit: int = 80) -> str:
    s = "" if text is None else str(text)
    s = " ".join(s.split())
    if len(s) <= limit:
        return s
    return s[: max(0, limit - 1)] + "…"


def _safe_error(exc: Any, config: Config) -> str:
    return mask_token(f"{type(exc).__name__}: {exc}", getattr(config, "tg_bot_token", ""))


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


# ---------------------------------------------------------------------------
# 各命令的消息构造
# ---------------------------------------------------------------------------

def _build_status_text(conn: sqlite3.Connection, config: Config) -> str:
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

    lines = [
        "自动化状态",
        f"暂停：{paused}（paused={paused_raw}）",
        f"发布模式：{mode_label}（publish_mode={mode}）",
        f"自动回复：{auto_reply}（auto_reply_enabled={auto_raw}）",
        f"今日（{today.get('date', '')}）状态计数：{counts_line}",
        (
            f"  已发布 {today.get('published', 0)} / 待发 {today.get('planned', 0)}"
            f" / 失败 {today.get('failed', 0)} / 跳过 {today.get('skipped', 0)}"
            f"（合计 {today.get('total', 0)}）"
        ),
    ]

    anomalies = [
        h for h in (overview.get("latest_health") or [])
        if str(h.get("status")) in ("warn", "error")
    ]
    overall = overview.get("health_overall") or "unknown"
    if anomalies:
        lines.append(f"最新健康异常（总体 {overall}）：")
        for h in anomalies[:5]:
            lines.append(f"  [{h.get('status')}] {h.get('check_name')}: {_clip(h.get('detail'), 100)}")
    else:
        lines.append(f"最新健康异常：无（总体 {overall}）")
    lines.append(f"待人工评论：{overview.get('pending_comments', 0)} 条")
    lines.append(f"待发告警：{overview.get('pending_alerts', 0)} 条")
    return "\n".join(lines)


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


def _build_today_text(conn: sqlite3.Connection, config: Config) -> str:
    q = _queries()
    tz_name = getattr(config, "tz", None)
    today = datetime.now(get_tz(tz_name)).strftime("%Y-%m-%d")
    posts = q.list_posts(conn, date=today, limit=200)
    pending_statuses = set(q.PENDING_POST_STATUSES)
    planned = [p for p in posts if p.get("status") in pending_statuses]
    published = [p for p in posts if p.get("status") == "published"]

    def _line(post: Dict[str, Any]) -> str:
        status = post.get("status")
        when = post.get("actual_at") if status == "published" else (post.get("target_at") or post.get("actual_at"))
        summary = _clip(post.get("summary") or post.get("topic_title") or "（无摘要）", 40)
        suffix = f" · contentId={post.get('content_id')}" if post.get("content_id") else ""
        return f"  #{post.get('id')} [{status}] {_fmt_hhmm(when, tz_name)} · {summary}{suffix}"

    lines = [f"今日 {today}"]
    lines.append(f"已排期（{len(planned)}）：")
    if planned:
        lines.extend(_line(p) for p in planned)
    else:
        lines.append("  （无）")
    lines.append(f"已发布（{len(published)}）：")
    if published:
        lines.extend(_line(p) for p in published)
    else:
        lines.append("  （无）")
    return "\n".join(lines)


def _run_health_command(
    conn: sqlite3.Connection,
    config: Config,
    health_runner: Optional[Callable[..., Dict[str, Any]]] = None,
) -> str:
    try:
        runner = health_runner or health_mod.run_health
        result = runner(conn, config)
    except Exception as e:  # noqa: BLE001
        return f"健康检查执行失败：{_safe_error(e, config)}"
    if not isinstance(result, dict):
        return "健康检查已执行，但未返回有效结果。"
    lines = [f"健康检查结果：{result.get('status', 'unknown')}"]
    for check in result.get("checks") or []:
        if not isinstance(check, dict):
            continue
        lines.append(
            f"[{check.get('status')}] {check.get('name')}: {_clip(check.get('detail'), 150)}"
        )
    return "\n".join(lines)


def _build_comments_text(conn: sqlite3.Connection, limit: int = 20) -> str:
    q = _queries()
    items = q.list_comments(conn, bucket="human", limit=limit)
    if not items:
        return "暂无待人工处理的评论。"
    lines = [f"待人工处理的评论（显示 {len(items)} 条）："]
    for idx, item in enumerate(items, 1):
        author = item.get("author_name") or "匿名"
        lines.append(
            f"{idx}. comment_id={item.get('comment_id')}（记录 ID {item.get('id')}）"
            f"[{item.get('action')}/{item.get('classification')}] {author}"
        )
        lines.append(f"   内容：{_clip(item.get('text'), MAX_MESSAGE_SNIPPET)}")
        if item.get("post_id"):
            post_ref = f"帖子 #{item.get('post_id')}"
        else:
            post_ref = f"contentId={item.get('content_id')}"
        post_summary = item.get("post_summary") or item.get("post_topic_title")
        if post_summary:
            post_ref += f" · {_clip(post_summary, 30)}"
        lines.append(f"   {post_ref}")
    lines.append("操作：/ignore <comment_id> 或 /reply <comment_id> <回复文本>")
    return "\n".join(lines)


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
        result = llm.generate_text(prompt, system=LLM_SYSTEM_PROMPT)
    except Exception as e:  # noqa: BLE001
        return f"LLM 回答失败：{_safe_error(e, config)}"
    text = getattr(result, "text", None)
    if text is None and isinstance(result, str):
        text = result
    reply = str(text or "").strip()
    return reply or "（模型没有返回内容）"


# ---------------------------------------------------------------------------
# 消息路由
# ---------------------------------------------------------------------------

def _route_message(
    conn: sqlite3.Connection,
    config: Config,
    text: str,
    llm: Any = None,
    health_runner: Optional[Callable[..., Dict[str, Any]]] = None,
) -> str:
    raw = (text or "").strip()
    if not raw:
        return "目前只支持文本消息。"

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

    try:
        if cmd == "help":
            return HELP_TEXT

        if cmd == "status":
            return _build_status_text(conn, config)

        if cmd == "today":
            return _build_today_text(conn, config)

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
            return _build_comments_text(conn)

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
                )
            except Exception as e:  # noqa: BLE001
                logger.warning("处理消息异常：%s", _safe_error(e, config))
                reply = f"处理消息时出错：{type(e).__name__}"

        stats["handled"] += 1
        try:
            tg.send_message(reply, chat_id=chat_id)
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
        conn.close()
    return 0
