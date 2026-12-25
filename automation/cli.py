# -*- coding: utf-8 -*-
"""命令行入口：python -m automation <init|import-history|health|collect|metrics|status|...>。"""

from __future__ import annotations

import argparse
import json
import sys
import time
from typing import Any, List, Mapping, Optional

from . import capture as capture_mod
from . import collect as collect_mod
from . import db as dbmod
from . import digest as digest_mod
from . import health as health_mod
from . import history as history_mod
from . import media as media_mod
from . import metrics as metrics_mod
from . import notify_tg as notify_tg_mod
from . import pipeline as pipeline_mod
from . import predictions as predictions_mod
from . import publisher as publisher_mod
from . import replies as replies_mod
from . import scheduler as scheduler_mod
from . import tg_bot as tg_bot_mod
from .config import Config, load_config, now_iso, setup_file_logging, sync_orbit_env


def _print_kv(title: str, stats: Any) -> None:
    print(title)
    try:
        print(json.dumps(stats, ensure_ascii=False, indent=2, default=str))
    except TypeError:
        print(str(stats))


def cmd_init(cfg: Config) -> int:
    cfg.ensure_dirs()
    conn = dbmod.init_db(cfg.db_path)
    try:
        settings = dbmod.get_settings(conn)
        version = conn.execute("SELECT COALESCE(MAX(version), 0) AS v FROM schema_version").fetchone()["v"]
    finally:
        conn.close()
    print("初始化完成")
    print(f"  根目录: {cfg.root_dir}")
    print(f"  数据目录: {cfg.data_dir}")
    print(f"  数据库: {cfg.db_path}（schema v{version}）")
    print(f"  日志目录: {cfg.log_dir}")
    print(f"  默认设置: {len(settings)} 项 -> " + ", ".join(f"{k}={v}" for k, v in settings.items()))
    return 0


def cmd_import_history(cfg: Config, md_path: Optional[str] = None) -> int:
    cfg.ensure_dirs()
    conn = dbmod.init_db(cfg.db_path)
    try:
        stats = history_mod.import_history(
            conn,
            md_path or history_mod.DEFAULT_PUBLISHED_MD,
            tz_name=cfg.tz,
        )
    finally:
        conn.close()
    _print_kv("历史帖子导入完成：", stats)
    return 0


def cmd_health(cfg: Config, skip_chrome: bool = False) -> int:
    cfg.ensure_dirs()
    conn = dbmod.init_db(cfg.db_path)
    try:
        res = health_mod.run_health(conn, cfg, skip_chrome=skip_chrome)
    finally:
        conn.close()
    print("健康检查结果：")
    for check in res["checks"]:
        print(f"  [{check.get('status')}] {check.get('name')}: {check.get('detail')}")
    print(f"总体：{res['status']}")
    return 0 if res["status"] != "error" else 1


def cmd_collect(cfg: Config, with_search: bool = False) -> int:
    cfg.ensure_dirs()
    conn = dbmod.init_db(cfg.db_path)
    try:
        res = collect_mod.collect_all(conn, cfg, with_search=with_search)
    finally:
        conn.close()
    print(f"采集完成，总体：{res['status']}")
    _print_kv("  话题：", res.get("topics"))
    if with_search:
        _print_kv("  搜索：", res.get("search"))
    _print_kv("  行情：", res.get("market"))
    if res.get("errors"):
        print("  错误：")
        for err in res["errors"]:
            print(f"    - {err}")
    return 0 if res["status"] != "error" else 1


def cmd_metrics(cfg: Config, all_posts: bool = False, limit: Optional[int] = None) -> int:
    cfg.ensure_dirs()
    conn = dbmod.init_db(cfg.db_path)
    try:
        res = metrics_mod.run_metrics(conn, cfg, all_posts=all_posts, limit=limit)
    finally:
        conn.close()
    print(f"回采完成，总体：{res['status']}")
    print(
        f"  处理 {res['posts_processed']} 篇，快照 {res['snapshots_written']} 条"
        f"（标签 {res.get('labels')}），评论见 {res['comments_seen']} / 新增 {res['comments_added']}，"
        f"告警 {res['alerts_created']} 条，未到期跳过 {res['skipped_not_due']} 篇"
    )
    if res.get("errors"):
        print("  错误：")
        for err in res["errors"]:
            print(f"    - {err}")
    return 0 if res["status"] != "error" else 1


def _table_counts(conn) -> list:
    tables = [
        ("posts", "帖子"),
        ("post_metrics", "流量快照"),
        ("comments", "评论"),
        ("topics", "话题"),
        ("materials", "素材"),
        ("step_runs", "步骤记录"),
        ("system_health", "健康记录"),
        ("alerts", "告警"),
    ]
    out = []
    for table, label in tables:
        try:
            n = conn.execute(f"SELECT COUNT(*) AS c FROM {table}").fetchone()["c"]
        except Exception:  # noqa: BLE001
            n = "-"
        out.append((table, label, n))
    return out


def cmd_status(cfg: Config) -> int:
    cfg.ensure_dirs()
    conn = dbmod.init_db(cfg.db_path)
    try:
        print(f"OKX Orbit 自动化状态（{cfg.db_path}）")
        print("== 各表统计 ==")
        for table, label, n in _table_counts(conn):
            print(f"  {label:<6} {table:<14} {n}")

        status_rows = conn.execute(
            "SELECT status, COUNT(*) AS c FROM posts GROUP BY status ORDER BY status"
        ).fetchall()
        if status_rows:
            print("  帖子状态：" + ", ".join(f"{r['status']}={r['c']}" for r in status_rows))

        print("== 关键设置 ==")
        for key, value in dbmod.get_settings(conn).items():
            print(f"  {key} = {value}")

        print("== 最新健康检查 ==")
        rows = conn.execute(
            "SELECT check_name, status, detail, checked_at FROM system_health "
            "ORDER BY id DESC LIMIT 8"
        ).fetchall()
        if not rows:
            print("  （暂无）")
        for r in rows:
            print(f"  {r['checked_at']} [{r['status']}] {r['check_name']}: {r['detail']}")

        pending = conn.execute(
            "SELECT COUNT(*) AS c FROM alerts WHERE sent_status = 'pending'"
        ).fetchone()["c"]
        print(f"== 待发送告警：{pending} 条 ==")
        alert_rows = conn.execute(
            "SELECT level, title, created_at FROM alerts ORDER BY id DESC LIMIT 5"
        ).fetchall()
        for r in alert_rows:
            print(f"  {r['created_at']} [{r['level']}] {r['title']}")

        print("== 最近步骤记录 ==")
        steps = conn.execute(
            "SELECT step_name, status, duration_ms, summary, started_at FROM step_runs "
            "ORDER BY id DESC LIMIT 8"
        ).fetchall()
        if not steps:
            print("  （暂无）")
        for r in steps:
            dur = f"{r['duration_ms']}ms" if r["duration_ms"] is not None else "-"
            print(f"  {r['started_at']} [{r['status']}] {r['step_name']} ({dur}) {r['summary'] or ''}")
    finally:
        conn.close()
    return 0


def cmd_llm_test(
    cfg: Config,
    prompt: Optional[str] = None,
    effort: Optional[str] = None,
    system: str = "",
) -> int:
    from .llm import LLMClient
    client = LLMClient(cfg)
    text_prompt = prompt or "请只回复：PONG"
    try:
        res = client.generate_text(text_prompt, system=system, effort=effort)
    except Exception as e:  # noqa: BLE001
        print(f"[LLM 测试失败] {e}", file=sys.stderr)
        return 1
    print(f"LLM 通道正常：backend={res.backend}，effort={res.effort}，耗时={res.duration_ms}ms")
    print("回复：")
    print(res.text)
    return 0


def cmd_tg_test(cfg: Config) -> int:
    client = notify_tg_mod.TelegramClient.from_config(cfg)
    if not client.is_configured():
        print("Telegram 未配置：请在 .env 设置 TG_BOT_TOKEN 与 TG_CHAT_ID", file=sys.stderr)
        return 1
    try:
        me = client.get_me()
        print(f"Bot：@{me.get('username', '?')}（id={me.get('id', '?')}）")
        res = client.send_message(f"OKX Orbit 自动化测试消息（{now_iso(cfg.tz)}）")
    except Exception as e:  # noqa: BLE001
        print(f"[Telegram 测试失败] {e}", file=sys.stderr)
        return 1
    print("测试消息已发送：")
    _print_kv("", res)
    return 0


def cmd_tg_flush(cfg: Config) -> int:
    cfg.ensure_dirs()
    conn = dbmod.init_db(cfg.db_path)
    try:
        res = notify_tg_mod.flush_alerts(conn, cfg)
    finally:
        conn.close()
    if res.get("status") == "skipped":
        print("Telegram 未配置（TG_BOT_TOKEN / TG_CHAT_ID），已跳过告警推送。")
        return 0
    print(f"告警推送完成，总体：{res.get('status')}")
    _print_kv("结果：", res)
    return 0 if res.get("status") != "error" else 1


def cmd_tg_bot(cfg: Config, once: bool = False) -> int:
    cfg.ensure_dirs()
    try:
        setup_file_logging(cfg, "automation")
    except Exception:  # noqa: BLE001
        pass
    if not once:
        return tg_bot_mod.run_forever(cfg)
    from .llm import LLMClient
    conn = dbmod.init_db(cfg.db_path)
    try:
        llm = LLMClient(cfg)
        res = tg_bot_mod.run_once(conn, cfg, llm=llm)
    finally:
        conn.close()
    print("tg-bot 单轮处理结果：")
    _print_kv("", res)
    return 0 if res.get("status") != "error" else 1


def cmd_tg_find_chat(cfg: Config, client: Any = None) -> int:
    """只读拉取最近更新，找出最近给 Bot 发消息的 chat_id（仅需 TG_BOT_TOKEN）。"""
    token = str(getattr(cfg, "tg_bot_token", "") or "").strip()
    if client is None:
        if not token:
            print(
                "Telegram 未配置：请先在 .env 设置 TG_BOT_TOKEN（TG_CHAT_ID 可留空）",
                file=sys.stderr,
            )
            return 1
        client = notify_tg_mod.TelegramClient.from_config(cfg)
    else:
        token = token or str(getattr(client, "token", "") or "")
    try:
        updates = client.get_updates(timeout=3)
    except Exception as e:  # noqa: BLE001
        msg = notify_tg_mod.mask_token(f"{type(e).__name__}: {e}", token)
        print(f"[tg-find-chat 失败] {msg}", file=sys.stderr)
        return 1

    order: List[str] = []
    by_chat: dict = {}
    for upd in updates or []:
        if not isinstance(upd, Mapping):
            continue
        msg = None
        for key in ("message", "edited_message", "channel_post"):
            candidate = upd.get(key)
            if isinstance(candidate, Mapping):
                msg = candidate
                break
        if msg is None:
            continue
        chat = msg.get("chat") if isinstance(msg.get("chat"), Mapping) else {}
        cid = chat.get("id")
        if cid is None:
            continue
        chat_key = str(cid)
        text = msg.get("text") or msg.get("caption") or ""
        text_s = " ".join(str(text).split())
        if len(text_s) > 60:
            text_s = text_s[:59] + "…"
        text_s = notify_tg_mod.mask_token(text_s, token)
        username = str(chat.get("username") or "").strip()
        first_name = str(chat.get("first_name") or chat.get("title") or "").strip()
        if chat_key in by_chat:
            try:
                order.remove(chat_key)
            except ValueError:
                pass
        order.append(chat_key)
        by_chat[chat_key] = {
            "chat_id": cid,
            "username": username,
            "first_name": first_name,
            "text": text_s,
        }

    if not order:
        print("最近没有收到消息。请先在 Telegram 给 Bot 发任意一条消息，再重新运行 tg-find-chat。")
        print("拿到 chat_id 后填到 .env 的 TG_CHAT_ID=<chat_id> 即可。")
        return 0

    lines = [f"最近给该 Bot 发过消息的 chat（共 {len(order)} 个，按最近活跃排序）："]
    for chat_key in reversed(order):
        item = by_chat[chat_key]
        username = f"@{item['username']}" if item["username"] else "-"
        first_name = item["first_name"] or "-"
        text_s = item["text"] or "-"
        lines.append(
            f"  chat_id={item['chat_id']}  username={username}  "
            f"first_name={first_name}  text={text_s}"
        )
    lines.append("提示：把上面的 chat_id 填到 .env 的 TG_CHAT_ID=<chat_id> 即可（不要分享 Bot token）。")
    print(notify_tg_mod.mask_token("\n".join(lines), token))
    return 0


def cmd_capture(cfg: Config, post_id: int, keep_chrome: bool = False) -> int:
    cfg.ensure_dirs()
    conn = dbmod.init_db(cfg.db_path)
    try:
        res = capture_mod.capture_for_post(
            conn, cfg, post_id, keep_chrome=keep_chrome,
            market_fetcher=capture_mod.default_market_fetcher,
        )
    finally:
        conn.close()
    print(
        f"自动截图结果：{'成功' if res.get('ok') else '失败'}"
        f"（post_id={post_id}，{len(res.get('paths') or [])} 张）"
    )
    _print_kv("", res)
    return 0 if res.get("ok") else 1


# ---------------------------------------------------------------------------
# 阶段 4：内容流水线（plan -> outline -> draft -> review -> gate，停在 ready）
# ---------------------------------------------------------------------------

def _exit_code_for(res: Any) -> int:
    if not isinstance(res, dict):
        return 1
    status = str(res.get("status") or "")
    return 0 if status in ("ok", "skipped") else 1


def cmd_plan(cfg: Config, date: Optional[str] = None, force: bool = False) -> int:
    cfg.ensure_dirs()
    conn = dbmod.init_db(cfg.db_path)
    try:
        from .llm import LLMClient
        llm = LLMClient(cfg)
        res = pipeline_mod.plan_day(conn, cfg, llm, post_date=date, force=force)
    finally:
        conn.close()
    print(f"排期结果：{res.get('status')}（{res.get('post_date')}）")
    _print_kv("", res)
    return _exit_code_for(res)


def cmd_outline(cfg: Config, post_id: int) -> int:
    cfg.ensure_dirs()
    conn = dbmod.init_db(cfg.db_path)
    try:
        from .llm import LLMClient
        res = pipeline_mod.run_outline(conn, cfg, LLMClient(cfg), post_id)
    finally:
        conn.close()
    print(f"大纲结果：{res.get('status')}（post_id={post_id}）")
    _print_kv("", res)
    return _exit_code_for(res)


def cmd_draft(cfg: Config, post_id: int) -> int:
    cfg.ensure_dirs()
    conn = dbmod.init_db(cfg.db_path)
    try:
        from .llm import LLMClient
        res = pipeline_mod.run_draft(conn, cfg, LLMClient(cfg), post_id)
    finally:
        conn.close()
    print(f"初稿结果：{res.get('status')}（post_id={post_id}）")
    _print_kv("", res)
    return _exit_code_for(res)


def cmd_review(cfg: Config, post_id: int, rounds: int = 3) -> int:
    cfg.ensure_dirs()
    conn = dbmod.init_db(cfg.db_path)
    try:
        from .llm import LLMClient
        res = pipeline_mod.run_review(conn, cfg, LLMClient(cfg), post_id, max_rounds=rounds)
    finally:
        conn.close()
    print(f"审稿结果：{res.get('status')}（post_id={post_id}，rounds={res.get('rounds', '-')}，pass={res.get('pass')}）")
    _print_kv("", res)
    return _exit_code_for(res)


def cmd_gate(cfg: Config, post_id: int, offline: bool = False) -> int:
    cfg.ensure_dirs()
    conn = dbmod.init_db(cfg.db_path)
    try:
        res = pipeline_mod.run_gate(
            conn, cfg, post_id, check_topic_online=not offline
        )
    finally:
        conn.close()
    print(
        f"gate 结果：{res.get('status')}（post_id={post_id}，passed={res.get('passed')}，"
        f"post_status={res.get('post_status')}）"
    )
    _print_kv("", res)
    return _exit_code_for(res)


def cmd_prepare(cfg: Config, post_id: int) -> int:
    cfg.ensure_dirs()
    conn = dbmod.init_db(cfg.db_path)
    try:
        from .llm import LLMClient
        res = pipeline_mod.run_prepare(conn, cfg, LLMClient(cfg), post_id)
    finally:
        conn.close()
    print(
        f"prepare 结果：{res.get('status')}（post_id={post_id}，"
        f"post_status={res.get('post_status')}，failed_step={res.get('failed_step')}）"
    )
    _print_kv("", res)
    return _exit_code_for(res)


# ---------------------------------------------------------------------------
# 阶段 5：图片校验 / 安全发布 / 评论分类与延迟回复 / 复盘 / 调度器
# ---------------------------------------------------------------------------

def cmd_media_check(cfg: Config, paths: List[str]) -> int:
    res = media_mod.validate_images(paths)
    _print_kv("图片校验结果：", res)
    return 0 if res.get("ok") else 1


def cmd_publish(cfg: Config, post_id: int, force_publish: bool = False) -> int:
    cfg.ensure_dirs()
    conn = dbmod.init_db(cfg.db_path)
    try:
        res = publisher_mod.publish_post(conn, cfg, post_id, force_publish=force_publish)
    finally:
        conn.close()
    print(
        f"发布结果：{res.get('status')}（post_id={post_id}，reason={res.get('reason')}，"
        f"content_id={res.get('content_id')}）"
    )
    _print_kv("", res)
    return 0 if res.get("status") == "published" else 1


def cmd_classify_comments(cfg: Config, limit: int = 20) -> int:
    cfg.ensure_dirs()
    conn = dbmod.init_db(cfg.db_path)
    try:
        from .llm import LLMClient
        res = replies_mod.classify_and_queue_comments(conn, cfg, LLMClient(cfg), limit=limit)
    finally:
        conn.close()
    print(
        f"评论分类结果：{res.get('status')}（处理 {res.get('processed', 0)} 条，"
        f"排队 {res.get('queued', 0)}，待人工 {res.get('needs_human', 0)}，忽略 {res.get('ignored', 0)}）"
    )
    _print_kv("", res)
    return _exit_code_for(res)


def cmd_send_replies(cfg: Config, dry_run: bool = False, limit: int = 5) -> int:
    cfg.ensure_dirs()
    conn = dbmod.init_db(cfg.db_path)
    try:
        res = replies_mod.execute_due_replies(conn, cfg, dry_run=dry_run, limit=limit)
    finally:
        conn.close()
    print(
        f"到期回复执行：{res.get('status')}（due={res.get('due', 0)}，sent={res.get('sent', 0)}，"
        f"failed={res.get('failed', 0)}，reason={res.get('reason')}）"
    )
    _print_kv("", res)
    return _exit_code_for(res)


def cmd_digest(cfg: Config, days: int = 7, notify: bool = False, no_llm: bool = False) -> int:
    cfg.ensure_dirs()
    conn = dbmod.init_db(cfg.db_path)
    try:
        llm = None
        if not no_llm:
            from .llm import LLMClient
            llm = LLMClient(cfg)
        res = digest_mod.build_digest(conn, cfg, llm=llm, days=days, notify=notify)
    finally:
        conn.close()
    print(
        f"复盘摘要完成：{res.get('date')}（样本 {res.get('posts_analyzed', 0)} 篇，"
        f"来源 {res.get('memo_source')}，通知 {res.get('notified')}）"
    )
    _print_kv("", res)
    return _exit_code_for(res)


def cmd_cards(cfg: Config, remote: bool = False, as_json: bool = False) -> int:
    """只读列出本地（可选匿名只读远端）预测卡候选。"""
    listing = predictions_mod.list_available_cards(cfg, include_remote=remote)
    if as_json:
        print(json.dumps(listing, ensure_ascii=False, indent=2, default=str))
        return 0
    print(predictions_mod.format_cards_text(listing))
    return 0


def cmd_tick(cfg: Config, dry_run: bool = False) -> int:
    cfg.ensure_dirs()
    conn = dbmod.init_db(cfg.db_path)
    try:
        llm = None
        if not dry_run:
            try:
                from .llm import LLMClient
                llm = LLMClient(cfg)
            except Exception:  # noqa: BLE001
                llm = None
        res = scheduler_mod.tick(conn, cfg, dry_run=dry_run, llm=llm)
    finally:
        conn.close()
    print(
        f"调度心跳：{res.get('status')}（执行 {len(res.get('executed') or [])} 项："
        f"{', '.join(res.get('executed') or []) or '-'}）"
    )
    _print_kv("", res)
    return 0 if res.get("status") in ("ok", "skipped") else 1


def cmd_run_loop(cfg: Config, interval: float = 60) -> int:
    return scheduler_mod.run_loop(cfg, interval_sec=interval)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m automation",
        description="OKX Orbit 自动化（阶段 1-6：配置 / SQLite / 采集 / LLM / 内容流水线 / 发布与调度 / 提示词与自动截图）",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init", help="建库并初始化默认 settings")
    p_history = sub.add_parser("import-history", help="导入 published.md 主表历史帖子")
    p_history.add_argument("--file", default=None, help="published.md 路径（默认仓库内台账）")

    p_health = sub.add_parser("health", help="只读健康检查")
    p_health.add_argument("--skip-chrome", action="store_true", help="跳过 Agent Chrome CDP 检查")

    p_collect = sub.add_parser("collect", help="只读采集话题榜、行情（可选搜索）")
    p_collect.add_argument("--with-search", action="store_true", help="同时拉取 BTC/ETH 搜索摘要")

    p_metrics = sub.add_parser("metrics", help="回采已发帖流量与评论")
    p_metrics.add_argument("--all", dest="all_posts", action="store_true",
                           help="忽略到期判定，强制全部拉一次 manual 快照")
    p_metrics.add_argument("--limit", type=int, default=None, help="最多处理多少篇帖子")

    sub.add_parser("status", help="打印各表统计、最新健康检查与最近步骤记录")

    p_llm = sub.add_parser("llm-test", help="测试 LLM 通道（默认 claude_cli）")
    p_llm.add_argument("--prompt", default=None, help="自定义测试 prompt")
    p_llm.add_argument("--effort", default=None, help="覆盖 CLAUDE_EFFORT（low/medium/high/xhigh/max）")
    p_llm.add_argument("--system", default="", help="可选 system prompt")

    sub.add_parser("tg-test", help="测试 Telegram 机器人配置与发送测试消息")
    sub.add_parser("tg-flush", help="把 pending 告警推送到 Telegram")

    p_tg_bot = sub.add_parser("tg-bot", help="运行 Telegram 双向 Bot")
    p_tg_bot.add_argument("--once", action="store_true", help="只拉取处理一轮更新后退出")

    sub.add_parser(
        "tg-find-chat",
        help="只读拉取最近消息，找出 chat_id（仅需 TG_BOT_TOKEN，TG_CHAT_ID 可先留空）",
    )

    # 阶段 4：内容流水线（gate 通过后仅停在 ready，不执行真实发帖）
    p_plan = sub.add_parser("plan", help="生成某天轻量发帖日计划（写入 planned）")
    p_plan.add_argument("--date", default=None, help="日期 YYYY-MM-DD（默认今天，按配置时区）")
    p_plan.add_argument("--force", action="store_true", help="当天已有计划时也强制重新排期")

    p_outline = sub.add_parser("outline", help="为指定帖子生成 3 个结构骨架并盲评选优")
    p_outline.add_argument("post_id", type=int, help="posts.id")

    p_draft = sub.add_parser("draft", help="拉取实时行情并生成 2 篇初稿、盲评选优")
    p_draft.add_argument("post_id", type=int, help="posts.id")

    p_review = sub.add_parser("review", help="独立审稿 + 定向返修（最多 N 轮）")
    p_review.add_argument("post_id", type=int, help="posts.id")
    p_review.add_argument("--rounds", type=int, default=3, help="最多审稿轮数（默认 3）")

    p_gate = sub.add_parser("gate", help="纯 Python 硬校验（lint/字数/合规/话题/相似度）")
    p_gate.add_argument("post_id", type=int, help="posts.id")
    p_gate.add_argument("--offline", action="store_true", help="跳过线上话题存活校验，仅查本地 topics")

    p_prepare = sub.add_parser("prepare", help="串联 outline -> draft -> review -> gate（停在 ready）")
    p_prepare.add_argument("post_id", type=int, help="posts.id")

    # 阶段 5：图片校验 / 安全发布 / 评论分类与延迟回复 / 复盘 / 调度器
    p_media = sub.add_parser("media-check", help="校验图片文件格式、大小与分辨率")
    p_media.add_argument("paths", nargs="+", help="图片路径（可多个）")

    p_capture = sub.add_parser("capture", help="为指定帖子自动截取 1-2 张公开配图")
    p_capture.add_argument("post_id", type=int, help="posts.id")
    p_capture.add_argument("--keep-chrome", action="store_true", help="截完不关闭 Agent Chrome")

    p_publish = sub.add_parser("publish", help="按全部门禁安全发布指定 ready 帖子")
    p_publish.add_argument("post_id", type=int, help="posts.id")
    p_publish.add_argument("--force-publish", action="store_true",
                           help="忽略 publish_mode=draft_only 限制（其余门禁仍生效）")

    p_classify = sub.add_parser("classify-comments", help="分类未处理评论并生成回复草稿/延迟队列")
    p_classify.add_argument("--limit", type=int, default=20, help="最多处理多少条评论（默认 20）")

    p_send = sub.add_parser("send-replies", help="发送到期的待回复评论")
    p_send.add_argument("--dry-run", action="store_true", help="只列出将发送的回复，不实际发送")
    p_send.add_argument("--limit", type=int, default=5, help="最多发送多少条（默认 5）")

    p_digest = sub.add_parser("digest", help="生成近 N 天复盘摘要并写入 latest_digest_memo")
    p_digest.add_argument("--days", type=int, default=7, help="统计最近多少天（默认 7）")
    p_digest.add_argument("--notify", action="store_true", help="写入 alerts 推送到 Telegram")
    p_digest.add_argument("--no-llm", action="store_true", help="不调用 LLM，仅生成纯统计摘要")

    on_action = sub.add_parser("cards", help="只读查看预测卡候选（本地 drafts/plugin_prediction_*.json）")
    on_action.add_argument("--remote", action="store_true", help="尝试匿名只读远端发现活跃活动（不可用则安全跳过）")
    on_action.add_argument("--json", action="store_true", help="输出 JSON")

    p_tick = sub.add_parser("tick", help="执行一次调度心跳（供 Windows 计划任务 / cron 唤起）")
    p_tick.add_argument("--dry-run", action="store_true", help="只检查到期任务，不执行")

    p_loop = sub.add_parser("run-loop", help="前台常驻循环调度（Ctrl+C 退出）")
    p_loop.add_argument("--interval", type=float, default=60, help="循环间隔秒数（默认 60）")
    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    cfg = load_config()
    sync_orbit_env(cfg)
    try:
        if args.command == "init":
            return cmd_init(cfg)
        if args.command == "import-history":
            return cmd_import_history(cfg, args.file)
        if args.command == "health":
            return cmd_health(cfg, skip_chrome=args.skip_chrome)
        if args.command == "collect":
            return cmd_collect(cfg, with_search=args.with_search)
        if args.command == "metrics":
            return cmd_metrics(cfg, all_posts=args.all_posts, limit=args.limit)
        if args.command == "status":
            return cmd_status(cfg)
        if args.command == "llm-test":
            return cmd_llm_test(cfg, prompt=args.prompt, effort=args.effort, system=args.system)
        if args.command == "tg-test":
            return cmd_tg_test(cfg)
        if args.command == "tg-flush":
            return cmd_tg_flush(cfg)
        if args.command == "tg-bot":
            return cmd_tg_bot(cfg, once=args.once)
        if args.command == "tg-find-chat":
            return cmd_tg_find_chat(cfg)
        if args.command == "plan":
            return cmd_plan(cfg, date=args.date, force=args.force)
        if args.command == "outline":
            return cmd_outline(cfg, args.post_id)
        if args.command == "draft":
            return cmd_draft(cfg, args.post_id)
        if args.command == "review":
            return cmd_review(cfg, args.post_id, rounds=args.rounds)
        if args.command == "gate":
            return cmd_gate(cfg, args.post_id, offline=args.offline)
        if args.command == "prepare":
            return cmd_prepare(cfg, args.post_id)
        if args.command == "media-check":
            return cmd_media_check(cfg, args.paths)
        if args.command == "capture":
            return cmd_capture(cfg, args.post_id, keep_chrome=args.keep_chrome)
        if args.command == "publish":
            return cmd_publish(cfg, args.post_id, force_publish=args.force_publish)
        if args.command == "classify-comments":
            return cmd_classify_comments(cfg, limit=args.limit)
        if args.command == "send-replies":
            return cmd_send_replies(cfg, dry_run=args.dry_run, limit=args.limit)
        if args.command == "digest":
            return cmd_digest(cfg, days=args.days, notify=args.notify, no_llm=args.no_llm)
        if args.command == "cards":
            return cmd_cards(cfg, remote=bool(getattr(args, "remote", False)), as_json=bool(getattr(args, "json", False)))
        if args.command == "tick":
            return cmd_tick(cfg, dry_run=args.dry_run)
        if args.command == "run-loop":
            return cmd_run_loop(cfg, interval=args.interval)
    except Exception as e:  # noqa: BLE001
        print(f"[错误] {type(e).__name__}: {e}", file=sys.stderr)
        return 1
    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
