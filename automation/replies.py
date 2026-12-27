# -*- coding: utf-8 -*-
"""评论分类、建议回复草稿与延迟自动回复执行。

流程：
1. classify_and_queue_comments(conn, config, llm, *, limit=20, rng=None)
   - 取 comments 中 classification='unclassified' 且 action='new'（按时间升序）
   - 规则预筛（明显辱骂 / 广告灌水直接忽略）+ LLM 分类（normal | correction | abuse | spam | risk）
   - abuse / spam -> action='ignored'
   - correction / risk -> action='needs_human' 并随新评论汇总 TG 消息提醒人工（不单独写 alerts，
     也不自动顶嘴/删帖）
   - normal -> auto_reply_enabled='1' 时生成自然简短回复草稿并写入 pending_reply，
     planned_reply_at = now + random(8..45 分钟)；关闭时写入草稿并置 needs_human 供人工批准
2. execute_due_replies(conn, config, *, dry_run=False, runner=None, limit=5)
   - 严格检查 paused / auto_reply_enabled / publish_mode / 静默时段
   - 取 action='pending_reply' 且 planned_reply_at <= now 的评论按时间升序执行
   - 调起 `python -m orbit comment <content_id> --text <reply_text> --reply-to <comment_id> --yes`
   - 成功 action='replied'/reply_status='sent'；失败 reply_status='failed' + alert
"""

from __future__ import annotations

import difflib as _difflib
import html as _html
import inspect
import json
import logging
import os
import random
import re
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from orbit import api as orbit_api

from . import capture as capture_mod
from . import db as dbmod
from . import prompts_loader
from . import publisher as publisher_mod
from .config import Config, get_tz, now_iso, parse_datetime, to_iso

logger = logging.getLogger(__name__)

STEP_CLASSIFY = "replies_classify"
STEP_SEND_REPLIES = "replies_execute"

CLASSIFICATIONS = ("normal", "correction", "abuse", "spam", "risk")
REPLY_DELAY_MIN_MIN = 8
REPLY_DELAY_MAX_MIN = 45
DEFAULT_REPLY_TIMEOUT_SEC = 120.0

# 提示词已拆到 automation/prompts/*.md；仅保留有测试直接引用的向后兼容别名。
REPLY_DRAFT_SYSTEM = prompts_loader.load_prompt("replies_draft_system")  # 向后兼容别名（测试引用）

# ---------------------------------------------------------------------------
# 规则预筛 / 兜底分类
# ---------------------------------------------------------------------------

_SPAM_PATTERNS: Tuple[re.Pattern, ...] = (
    re.compile(r"https?://|www\.|t\.me/", re.I),
    re.compile(r"(?:vx|wx|wechat|qq|微信|威信|v信)\s*[:：]?\s*[A-Za-z0-9_-]{4,}", re.I),
    # 加我/加群等引流：排除「增加/追加/附加/添加」等正常动词前缀，避免误杀正常评论
    re.compile(r"(?<![增追附添])加(?:我|群|好友|微信|vx|v信|微)|(?<![增追附添])加我(?:微信|vx|v信|好友)?|私信我|私聊我", re.I),
    re.compile(r"邀请码|返佣|注册链接|推广链接|拉新|带单|免费带|跟单群|收徒", re.I),
    re.compile(r"互关|互粉|关注我|求关注|点赞关注|刷单|兼职|日入|月入\d|躺赚", re.I),
    re.compile(r"0x[a-fA-F0-9]{20,}|合约地址|钱包地址", re.I),
)

_RISK_PATTERNS: Tuple[re.Pattern, ...] = (
    re.compile(r"报警|报案|举报你|起诉|律师函|找律师|维权|索赔|投诉你|曝光你", re.I),
    re.compile(r"被骗|诈骗|欺诈|割韭菜.*骗|卷钱|跑路", re.I),
    re.compile(r"自杀|轻生|不想活|活着没意思|伤害自己", re.I),
    re.compile(r"人肉|开盒|泄露隐私|隐私|删帖|删掉|道歉", re.I),
)

_ABUSE_PATTERNS: Tuple[re.Pattern, ...] = (
    re.compile(r"傻[逼b叉比]|煞笔|沙比|sb(?:吧)?(?![A-Za-z])|脑残|智障|弱智|白痴|蠢货|废物|狗东西|畜生", re.I),
    re.compile(r"垃圾(?![A-Za-z])|滚(?:蛋|开|粗)?(?:吧|啊)?|闭嘴|去死|你妈|草泥马|他妈|tmd|fuck|fck|shit", re.I),
    re.compile(r"(?:你是|你个?|一群)(?:骗子|垃圾|傻|废物)|什么玩意|狗屁不通", re.I),
)

_CORRECTION_PATTERNS: Tuple[re.Pattern, ...] = (
    re.compile(r"写错|打错|算错|搞错|说错|看错|有误|数据错|数字错|不对吧|错了|纠正|更正|应该是|实际是|事实是|说反了|漏了", re.I),
)

_NORMAL_SYNONYMS = {
    "normal": "normal", "正常": "normal", "正常讨论": "normal", "正常提问": "normal",
    "correction": "correction", "纠错": "correction", "纠正": "correction", "指错": "correction",
    "abuse": "abuse", "辱骂": "abuse", "攻击": "abuse", "挑衅": "abuse",
    "spam": "spam", "广告": "spam", "灌水": "spam", "引流": "spam",
    "risk": "risk", "风险": "risk", "高危": "risk", "敏感": "risk",
}


def rule_classify(text: Any) -> str:
    """纯规则兜底分类（顺序：空/广告 -> 风险 -> 辱骂 -> 纠错 -> normal）。"""
    s = str(text or "").strip()
    if not s:
        return "spam"
    for pat in _SPAM_PATTERNS:
        if pat.search(s):
            return "spam"
    for pat in _RISK_PATTERNS:
        if pat.search(s):
            return "risk"
    for pat in _ABUSE_PATTERNS:
        if pat.search(s):
            return "abuse"
    for pat in _CORRECTION_PATTERNS:
        if pat.search(s):
            return "correction"
    return "normal"


def rule_prefilter(text: Any) -> Optional[str]:
    """高置信度规则预筛：仅对明显 abuse / spam 直接拦截（不调用 LLM）。"""
    label = rule_classify(text)
    if label in ("abuse", "spam"):
        return label
    return None


def normalize_classification(value: Any) -> Optional[str]:
    """把 LLM / 规则返回值归一化为五类之一；无法识别返回 None。"""
    if value is None:
        return None
    if isinstance(value, Mapping):
        for key in ("classification", "category", "label", "type", "class"):
            if key in value and value.get(key) is not None:
                return normalize_classification(value.get(key))
        return None
    s = str(value).strip().strip('"\'`').lower()
    if not s:
        return None
    if s in _NORMAL_SYNONYMS:
        return _NORMAL_SYNONYMS[s]
    for key, label in _NORMAL_SYNONYMS.items():
        if key in s:
            return label
    return None


# ---------------------------------------------------------------------------
# LLM 调用辅助
# ---------------------------------------------------------------------------

def _llm_text(result: Any) -> str:
    if result is None:
        return ""
    if isinstance(result, str):
        return result
    text = getattr(result, "text", None)
    return "" if text is None else str(text)


def _strip_fences(text: Any) -> str:
    s = str(text or "").strip()
    m = re.match(r"^```[A-Za-z0-9_-]*\s*\r?\n(.*?)\r?\n```\s*$", s, re.S)
    if m:
        s = m.group(1).strip()
    return s


def _extract_json_loose(text: str) -> Any:
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        return None


def _call_llm_method(fn: Callable[..., Any], prompt: str, system: str, effort: str = "max") -> Any:
    """按 llm 方法签名适配调用（只传其接受的 system / effort 参数）。"""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return fn(prompt, system=system, effort=effort)
    params = sig.parameters
    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    kwargs: Dict[str, Any] = {}
    if has_var_kw or "system" in params:
        kwargs["system"] = system
    if has_var_kw or "effort" in params:
        kwargs["effort"] = effort
    return fn(prompt, **kwargs)


def _classify_with_llm(
    llm: Any,
    text: str,
    post_text: str,
    config: Optional[Config] = None,
) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """调用 LLM 分类，返回 (label, reason, error)。

    label 为五类之一或 None；error 非空表示 LLM 调用/解析彻底失败。
    """
    prompt = prompts_loader.render_prompt(
        "replies_classify_user",
        {
            "post_text": (post_text or "（无）")[:600],
            "comment_text": (text or "")[:600],
        },
        config=config,
    )
    try:
        classify_system = prompts_loader.load_prompt("replies_classify_system", config)
        if hasattr(llm, "generate_json"):
            res = _call_llm_method(llm.generate_json, prompt, classify_system, "max")
        else:
            raw = _llm_text(_call_llm_method(llm.generate_text, prompt, classify_system, "max"))
            res = _extract_json_loose(_strip_fences(raw))
            if res is None:
                res = raw
    except Exception as e:  # noqa: BLE001
        return None, None, f"{type(e).__name__}: {e}"

    reason = None
    if isinstance(res, Mapping):
        for key in ("reason", "explanation", "note"):
            if res.get(key):
                reason = str(res.get(key))[:200]
                break
    label = normalize_classification(res)
    if label is None and isinstance(res, str):
        label = normalize_classification(_strip_fences(res))
    if label is None:
        return None, reason, "无法从 LLM 输出解析分类标签"
    return label, reason, None


def _trim_reply_text(text: Any, *, soft: int = 80, hard: int = 120) -> str:
    """把回复草稿收紧到自然长度：≤80 字原样；80–120 字优先裁到 ≤80 的句末/逗号；
    >120 字裁到 ≤120 的句末（尽量不留半句，不等到 220 字才截）。"""
    s = re.sub(r"\s+", " ", str(text or "")).strip()
    if not s:
        return ""
    if len(s) <= soft:
        return s
    limit = hard if len(s) > hard else soft
    seg = s[:limit]
    for punct in ("。", "！", "？", "!", "?", "；", ";"):
        idx = seg.rfind(punct)
        if idx >= 9:
            return seg[: idx + 1].strip()
    for punct in ("，", ",", "、"):
        idx = seg.rfind(punct)
        if idx >= 12:
            return seg[:idx].rstrip() + "…"
    return seg[: max(1, limit - 1)].rstrip() + "…"


def _generate_reply_draft(
    llm: Any,
    post_text: str,
    comment_text: str,
    author: str,
    config: Optional[Config] = None,
) -> Tuple[str, Optional[str]]:
    """生成简短自然的回复草稿，返回 (reply_text, error)。"""
    prompt = prompts_loader.render_prompt(
        "replies_draft_user",
        {
            "post_text": (post_text or "（无）")[:600],
            "author": author or "匿名",
            "comment_text": (comment_text or "")[:600],
        },
        config=config,
    )
    try:
        draft_system = prompts_loader.load_prompt("replies_draft_system", config)
        res = _call_llm_method(llm.generate_text, prompt, draft_system, "max")
    except Exception as e:  # noqa: BLE001
        return "", f"{type(e).__name__}: {e}"
    text = _strip_fences(_llm_text(res)).strip()
    # 去掉模型偶尔加的整段引号
    if len(text) >= 2 and text[0] in ('"', "“", "'") and text[-1] in ('"', "”", "'"):
        text = text[1:-1].strip()
    text = _trim_reply_text(text)
    if not text:
        return "", "LLM 返回空回复"
    return text, None


# ---------------------------------------------------------------------------
# 辅助
# ---------------------------------------------------------------------------

def _row_get(row: Any, key: str, default: Any = None) -> Any:
    if row is None:
        return default
    if isinstance(row, Mapping):
        return row.get(key, default)
    try:
        return row[key]
    except (KeyError, IndexError, TypeError):
        return default


def _is_truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    return str(value or "").strip().lower() in ("1", "true", "yes", "on", "y")


def _now_dt(now: Any, config: Optional[Config]) -> datetime:
    tz_name = getattr(config, "tz", None) if config is not None else None
    if now is None:
        return datetime.now(get_tz(tz_name))
    dt = parse_datetime(now, tz_name)
    return dt if dt is not None else datetime.now(get_tz(tz_name))


def _iso(dt: datetime, config: Optional[Config]) -> str:
    tz_name = getattr(config, "tz", None) if config is not None else None
    return to_iso(dt, tz_name) or now_iso(tz_name)


def _clip(text: Any, limit: int = 200) -> str:
    s = re.sub(r"\s+", " ", "" if text is None else str(text)).strip()
    if len(s) <= limit:
        return s
    return s[: max(0, limit - 1)] + "…"


def _update_comment(conn: sqlite3.Connection, row_id: int, **fields: Any) -> None:
    if not fields:
        return
    cols = ", ".join(f"{k} = ?" for k in fields.keys())
    conn.execute(
        f"UPDATE comments SET {cols} WHERE id = ?",
        list(fields.values()) + [int(row_id)],
    )
    conn.commit()


def _enqueue_comment_alert(
    conn: sqlite3.Connection,
    dedupe_key: str,
    level: str,
    title: str,
    body: str,
    now_s: str,
) -> bool:
    try:
        aid = dbmod.enqueue_alert(
            conn, dedupe_key, level=level, title=title, body=body,
            channel="telegram", now=now_s,
        )
    except Exception:  # noqa: BLE001
        return False
    return aid is not None


# ---------------------------------------------------------------------------
# 1. 分类并排队
# ---------------------------------------------------------------------------

def classify_and_queue_comments(
    conn: sqlite3.Connection,
    config: Config,
    llm: Any,
    *,
    limit: int = 20,
    rng: Optional[random.Random] = None,
    now: Any = None,
    notify_client: Optional[Any] = None,
) -> Dict[str, Any]:
    """分类未处理评论并写入动作/回复草稿/延迟队列，返回统计。"""
    started_iso = now_iso(getattr(config, "tz", None))
    start_mono = time.monotonic()
    now_dt = _now_dt(now, config)
    now_s = _iso(now_dt, config)
    try:
        lim = max(1, int(limit))
    except (TypeError, ValueError):
        lim = 20
    rand = rng if rng is not None else random.Random()

    auto_reply = str(dbmod.get_setting(conn, "auto_reply_enabled", "0") or "0").strip().lower() in (
        "1", "true", "yes", "on"
    )

    rows = conn.execute(
        "SELECT c.*, p.final_text AS post_text, p.summary AS post_summary, "
        "p.topic_title AS post_topic_title "
        "FROM comments c LEFT JOIN posts p ON p.content_id = c.content_id "
        "WHERE c.classification = 'unclassified' AND c.action = 'new' "
        "ORDER BY COALESCE(c.comment_time, c.created_at) ASC, c.id ASC LIMIT ?",
        (lim,),
    ).fetchall()

    stats: Dict[str, Any] = {
        "status": "ok",
        "processed": 0,
        "queued": 0,
        "needs_human": 0,
        "ignored": 0,
        "alerts_created": 0,
        "by_classification": {k: 0 for k in CLASSIFICATIONS},
        "items": [],
        "errors": [],
    }

    for row in rows:
        row_id = int(row["id"])
        comment_id = str(row["comment_id"])
        content_id = str(row["content_id"])
        text = str(row["text"] or "")
        author = str(row["author_name"] or "匿名")
        post_text = str(_row_get(row, "post_text") or _row_get(row, "post_summary") or "")
        stats["processed"] += 1
        item: Dict[str, Any] = {
            "id": row_id,
            "comment_id": comment_id,
            "content_id": content_id,
            "classification": None,
            "action": None,
        }

        # 1) 规则预筛：明显 abuse / spam 直接忽略，不调用 LLM
        pre = rule_prefilter(text)
        if pre is not None:
            classification = pre
            source = "rules"
        elif llm is None:
            classification = rule_classify(text)
            source = "rules"
        else:
            label, reason, err = _classify_with_llm(llm, text, post_text, config=config)
            if label is None:
                fallback = rule_classify(text)
                if fallback in ("abuse", "spam", "correction", "risk"):
                    classification = fallback
                    source = "rules_fallback"
                else:
                    # LLM 不可用且无规则命中：转人工，不自动回复
                    stats["errors"].append(f"{comment_id}: {err or '分类失败'}")
                    stats["needs_human"] += 1
                    _update_comment(
                        conn, row_id, action="needs_human", planned_reply_at=None,
                        reply_status="classify_failed", updated_at=now_s,
                    )
                    item.update({"classification": None, "action": "needs_human"})
                    stats["items"].append(item)
                    continue
            else:
                classification = label
                source = "llm"
                if reason:
                    item["reason"] = reason

        stats["by_classification"][classification] = stats["by_classification"].get(classification, 0) + 1

        if classification in ("abuse", "spam"):
            _update_comment(
                conn, row_id,
                classification=classification, action="ignored",
                planned_reply_at=None, updated_at=now_s,
            )
            stats["ignored"] += 1
            item.update({"classification": classification, "action": "ignored", "source": source})
            stats["items"].append(item)
            continue

        if classification in ("correction", "risk"):
            _update_comment(
                conn, row_id,
                classification=classification, action="needs_human",
                planned_reply_at=None, updated_at=now_s,
            )
            stats["needs_human"] += 1
            item.update({"classification": classification, "action": "needs_human", "source": source})
            stats["items"].append(item)
            continue

        # classification == normal
        reply_text = ""
        draft_err: Optional[str] = None
        if llm is not None:
            reply_text, draft_err = _generate_reply_draft(
                llm, post_text, text, author, config=config
            )
        else:
            draft_err = "未提供 LLM，无法生成回复草稿"

        if not reply_text:
            stats["needs_human"] += 1
            stats["errors"].append(f"{comment_id}: 回复草稿生成失败：{draft_err}")
            _update_comment(
                conn, row_id,
                classification="normal", action="needs_human",
                reply_text=None, planned_reply_at=None,
                reply_status="draft_failed", updated_at=now_s,
            )
            item.update({
                "classification": "normal", "action": "needs_human", "source": source,
            })
            stats["items"].append(item)
            continue

        if auto_reply:
            delay_min = rand.randint(REPLY_DELAY_MIN_MIN, REPLY_DELAY_MAX_MIN)
            planned_dt = now_dt + timedelta(minutes=delay_min)
            planned_s = _iso(planned_dt, config)
            _update_comment(
                conn, row_id,
                classification="normal", action="pending_reply",
                reply_text=reply_text, planned_reply_at=planned_s,
                reply_status="queued", updated_at=now_s,
            )
            stats["queued"] += 1
            item.update({
                "classification": "normal", "action": "pending_reply", "source": source,
                "delay_minutes": delay_min, "planned_reply_at": planned_s,
            })
        else:
            _update_comment(
                conn, row_id,
                classification="normal", action="needs_human",
                reply_text=reply_text, planned_reply_at=None,
                reply_status="draft", updated_at=now_s,
            )
            stats["needs_human"] += 1
            item.update({
                "classification": "normal", "action": "needs_human", "source": source,
            })
        stats["items"].append(item)

    # 所有新处理且非 abuse/spam 的评论合并成一条 TG 消息（分块 + 底部按钮）
    notifiable_ids = [
        int(it["id"])
        for it in stats["items"]
        if it.get("id") is not None and it.get("classification") not in ("abuse", "spam")
    ]
    if notifiable_ids:
        notify_res = send_comment_notifications(
            conn, config, notifiable_ids, client=notify_client, now=now_s
        )
        stats["notify"] = notify_res
        if notify_res.get("status") == "error":
            logger.warning("新评论 TG 推送失败：%s", notify_res.get("error"))

    if stats["processed"] > 0:
        try:
            dbmod.record_step_run(
                conn, STEP_CLASSIFY,
                started_at=started_iso, finished_at=now_iso(getattr(config, "tz", None)),
                duration_ms=max(0, int((time.monotonic() - start_mono) * 1000)),
                status="warn" if stats["errors"] else "ok",
                summary=(
                    f"处理 {stats['processed']} 条：排队 {stats['queued']}，"
                    f"待人工 {stats['needs_human']}，忽略 {stats['ignored']}，"
                    f"告警 {stats['alerts_created']}"
                ),
                error_text="; ".join(stats["errors"]) if stats["errors"] else None,
            )
        except Exception:  # noqa: BLE001
            pass
    return stats


# ---------------------------------------------------------------------------
# 2. 执行到期回复
# ---------------------------------------------------------------------------

def _reply_gates(conn: sqlite3.Connection, config: Config, now_dt: datetime) -> Optional[Tuple[str, str]]:
    """检查自动回复执行门禁；返回 (reason, detail) 或 None 表示全部通过。"""
    paused_raw = dbmod.get_setting(conn, "paused", dbmod.DEFAULT_SETTINGS.get("paused", "0"))
    if _is_truthy(paused_raw):
        return "paused", f"自动化已暂停（paused={paused_raw}）"
    auto_raw = dbmod.get_setting(
        conn, "auto_reply_enabled", dbmod.DEFAULT_SETTINGS.get("auto_reply_enabled", "0")
    )
    if not _is_truthy(auto_raw):
        return "auto_reply_disabled", f"自动回复未开启（auto_reply_enabled={auto_raw}）"
    mode_raw = dbmod.get_setting(conn, "publish_mode", dbmod.DEFAULT_SETTINGS.get("publish_mode", "draft_only"))
    mode = str(mode_raw or "draft_only").strip().lower()
    if mode not in publisher_mod.AUTO_PUBLISH_MODES:
        return "publish_mode", f"当前发布模式为 {mode_raw}（非自动发布）"
    quiet_start = dbmod.get_setting(conn, "quiet_start", dbmod.DEFAULT_SETTINGS.get("quiet_start", "00:00"))
    quiet_end = dbmod.get_setting(conn, "quiet_end", dbmod.DEFAULT_SETTINGS.get("quiet_end", "07:30"))
    if publisher_mod.is_quiet_hours(now_dt, quiet_start, quiet_end):
        return "quiet_hours", f"当前处于静默时段 {quiet_start}–{quiet_end}"
    return None


def _local_default_runner(cmd: List[str], *, cwd: Optional[str] = None,
                          env: Optional[Dict[str, str]] = None,
                          timeout: Optional[float] = None) -> Any:
    """默认子进程运行器（使用本模块的 subprocess 引用，便于测试 patch）。"""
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


def _reply_ok(res: Mapping[str, Any]) -> bool:
    if res.get("error") and res.get("returncode") is None:
        return False
    if res.get("timed_out"):
        return False
    if res.get("returncode") != 0:
        return False
    if re.search(r'"ok"\s*:\s*false', str(res.get("output") or ""), re.I):
        return False
    return True


def execute_due_replies(
    conn: sqlite3.Connection,
    config: Config,
    *,
    dry_run: bool = False,
    runner: Optional[Callable[..., Any]] = None,
    limit: int = 5,
    now: Any = None,
    timeout: float = DEFAULT_REPLY_TIMEOUT_SEC,
    api_client: Any = None,
) -> Dict[str, Any]:
    """发送到期的 pending_reply 评论回复；严格遵守开关与静默时段。

    发送命令报错（超时/回执异常）时会回读评论区核对：若其实已发出，按成功入账，
    避免下一次调度重发造成重复回复。
    """
    started_iso = now_iso(getattr(config, "tz", None))
    start_mono = time.monotonic()
    now_dt = _now_dt(now, config)
    now_s = _iso(now_dt, config)
    try:
        lim = max(1, int(limit))
    except (TypeError, ValueError):
        lim = 5

    base: Dict[str, Any] = {
        "status": "skipped",
        "dry_run": bool(dry_run),
        "processed": 0,
        "due": 0,
        "sent": 0,
        "failed": 0,
        "skipped": 0,
        "alerts_created": 0,
        "items": [],
        "errors": [],
    }

    gate = _reply_gates(conn, config, now_dt)
    if gate is not None:
        base["reason"] = gate[0]
        base["detail"] = gate[1]
        return base

    rows = conn.execute(
        "SELECT * FROM comments WHERE action = 'pending_reply' "
        "ORDER BY COALESCE(planned_reply_at, created_at) ASC, id ASC"
    ).fetchall()

    due: List[Tuple[datetime, sqlite3.Row]] = []
    for row in rows:
        planned_raw = row["planned_reply_at"]
        if planned_raw in (None, ""):
            continue
        planned_dt = parse_datetime(planned_raw, getattr(config, "tz", None))
        if planned_dt is None:
            continue
        if planned_dt <= now_dt:
            due.append((planned_dt, row))
    due.sort(key=lambda item: (item[0], int(item[1]["id"])))
    due = due[:lim]
    base["due"] = len(due)

    if not due:
        base["status"] = "ok"
        return base

    if dry_run:
        base["status"] = "ok"
        for planned_dt, row in due:
            item = {
                "id": int(row["id"]),
                "comment_id": str(row["comment_id"]),
                "content_id": str(row["content_id"]),
                "planned_reply_at": _iso(planned_dt, config),
                "reply_text": str(row["reply_text"] or ""),
                "action": "would_send",
            }
            base["items"].append(item)
            logger.info(
                "[dry_run] 将回复评论 %s（content_id=%s）：%s",
                item["comment_id"], item["content_id"], _clip(item["reply_text"], 80),
            )
        return base

    alerts_created = 0
    for _planned_dt, row in due:
        row_id = int(row["id"])
        comment_id = str(row["comment_id"])
        content_id = str(row["content_id"])
        reply_text = str(row["reply_text"] or "").strip()
        base["processed"] += 1
        item: Dict[str, Any] = {
            "id": row_id,
            "comment_id": comment_id,
            "content_id": content_id,
            "ok": False,
        }
        if not reply_text or not comment_id or not content_id:
            base["failed"] += 1
            base["skipped"] += 1
            item["error"] = "缺少 content_id / comment_id / reply_text"
            base["items"].append(item)
            continue

        cmd = [
            sys.executable, "-m", "orbit", "comment", content_id,
            "--text", reply_text,
            "--reply-to", comment_id,
            "--yes",
        ]
        running_runner = runner if runner is not None else _local_default_runner
        res = publisher_mod.run_orbit_command(running_runner, cmd, config, timeout=timeout)
        if _reply_ok(res):
            _update_comment(
                conn, row_id,
                action="replied", reply_status="sent", updated_at=now_s,
            )
            base["sent"] += 1
            item["ok"] = True
            item["status"] = "sent"
        else:
            err = res.get("error") or _clip(res.get("output"), 300) or f"退出码 {res.get('returncode')}"
            # 真实发送路径：先回读评论区核对是否其实已发出（超时可能只是没收到回执）
            verified_id = None
            if runner is None or api_client is not None:
                client = api_client if api_client is not None else orbit_api
                try:
                    verified_id = find_existing_reply(client, content_id, comment_id, reply_text)
                except Exception as e:  # noqa: BLE001
                    logger.warning("自动回复失败后回读核对异常：%s", e)
            if verified_id:
                logger.warning(
                    "自动回复命令报错但回读确认已发出 comment_id=%s reply_comment_id=%s：%s",
                    comment_id, verified_id, err,
                )
                _update_comment(
                    conn, row_id,
                    action="replied", reply_status="sent", updated_at=now_s,
                )
                base["sent"] += 1
                item["ok"] = True
                item["status"] = "sent"
                item["verified_after_error"] = True
                base["items"].append(item)
                continue
            _update_comment(
                conn, row_id,
                reply_status="failed", updated_at=now_s,
            )
            base["failed"] += 1
            base["errors"].append(f"{comment_id}: {err}")
            item["error"] = str(err)
            if _enqueue_comment_alert(
                conn, f"reply_failed:{comment_id}", "error",
                f"评论回复发送失败：{comment_id}",
                f"content_id={content_id}；reply={_clip(reply_text, 120)}；{err}",
                now_s,
            ):
                alerts_created += 1
        base["items"].append(item)

    base["alerts_created"] = alerts_created
    if base["failed"] == 0:
        base["status"] = "ok"
    elif base["sent"] > 0:
        base["status"] = "warn"
    else:
        base["status"] = "error"

    if base["processed"] > 0:
        try:
            dbmod.record_step_run(
                conn, STEP_SEND_REPLIES,
                started_at=started_iso, finished_at=now_iso(getattr(config, "tz", None)),
                duration_ms=max(0, int((time.monotonic() - start_mono) * 1000)),
                status=base["status"],
                summary=(
                    f"到期 {base['due']} 条：发送成功 {base['sent']}，失败 {base['failed']}，"
                    f"告警 {base['alerts_created']}"
                ),
                error_text="; ".join(base["errors"]) if base["errors"] else None,
            )
        except Exception:  # noqa: BLE001
            pass
    return base


# ---------------------------------------------------------------------------
# 3. 新评论统一推送（一条消息、分块、底部每条评论三个按钮）
# ---------------------------------------------------------------------------

_COMMENT_CLASS_LABELS: Dict[str, str] = {
    "normal": "普通",
    "correction": "可能指出错误",
    "risk": "高风险",
    "unclassified": "未分类",
    "abuse": "辱骂",
    "spam": "广告/灌水",
}
_NUM_MARKS = "①②③④⑤⑥⑦⑧⑨⑩⑪⑫⑬⑭⑮⑯⑰⑱⑲⑳"


def _tg_configured(config: Config) -> bool:
    return bool(
        str(getattr(config, "tg_bot_token", "") or "").strip()
        and str(getattr(config, "tg_chat_id", "") or "").strip()
    )


def _hh_esc(value: Any) -> str:
    return _html.escape("" if value is None else str(value), quote=False)


def build_comment_notification(
    conn: sqlite3.Connection,
    comment_row_ids: List[int],
) -> Tuple[str, Optional[Dict[str, Any]]]:
    """把一批新评论拼成一条 TG（HTML）消息文本 + 底部 inline 按钮（每条评论三个按钮）。"""
    if conn.row_factory is None:
        conn.row_factory = sqlite3.Row
    ids = [int(x) for x in (comment_row_ids or [])]
    if not ids:
        return "", None
    marks = ",".join("?" for _ in ids)
    rows = conn.execute(
        "SELECT c.*, p.id AS post_id, p.summary AS post_summary, p.topic_title AS post_topic_title "
        "FROM comments c LEFT JOIN posts p ON p.content_id = c.content_id "
        f"WHERE c.id IN ({marks})",
        ids,
    ).fetchall()
    by_id = {int(r["id"]): r for r in rows}
    ordered = [by_id[i] for i in ids if i in by_id]
    if not ordered:
        return "", None

    lines = [f"💬 <b>新评论（{len(ordered)} 条）</b>"]
    keyboard: List[List[Dict[str, str]]] = []
    for idx, row in enumerate(ordered, 1):
        mark = _NUM_MARKS[idx - 1] if idx <= len(_NUM_MARKS) else f"{idx}."
        cls = str(row["classification"] or "unclassified")
        cls_label = _COMMENT_CLASS_LABELS.get(cls, cls)
        author = str(row["author_name"] or "匿名")
        lines.append("━━━━━━━━━━━━")
        lines.append(f"<b>{mark} {_hh_esc(author)}</b> · {_hh_esc(cls_label)}（{_hh_esc(cls)}）")
        lines.append(f"comment_id=<code>{_hh_esc(row['comment_id'])}</code>")
        post_id = _row_get(row, "post_id")
        ref = f"帖子 #{post_id}" if post_id else f"content_id={row['content_id']}"
        summary = _row_get(row, "post_summary") or _row_get(row, "post_topic_title")
        if summary:
            ref += f" · {_clip(summary, 40)}"
        lines.append(_hh_esc(ref))
        lines.append(f"内容：{_hh_esc(_clip(row['text'], 200))}")
        rid = int(row["id"])
        keyboard.append([
            {"text": f"{mark} AI回复", "callback_data": f"cmt:ai:{rid}"},
            {"text": f"{mark} 忽略", "callback_data": f"cmt:ignore:{rid}"},
            {"text": f"{mark} 评论", "callback_data": f"cmt:reply:{rid}"},
        ])
    return "\n".join(lines), {"inline_keyboard": keyboard}


def send_comment_notifications(
    conn: sqlite3.Connection,
    config: Config,
    comment_row_ids: List[int],
    *,
    client: Optional[Any] = None,
    now: Any = None,
) -> Dict[str, Any]:
    """发送新评论汇总消息（HTML + 每评论按钮）；未配置 TG 时安全跳过。"""
    ids = [int(x) for x in (comment_row_ids or [])]
    if not ids:
        return {"status": "skipped", "reason": "no_comments", "count": 0}
    if client is None and not _tg_configured(config):
        return {"status": "skipped", "reason": "telegram_not_configured", "count": len(ids)}
    text, markup = build_comment_notification(conn, ids)
    if not text:
        return {"status": "skipped", "reason": "no_rows", "count": 0}
    if client is None:
        from .notify_tg import TelegramClient
        client = TelegramClient.from_config(config)
    try:
        try:
            res = client.send_message(text, reply_markup=markup, parse_mode="HTML")
        except TypeError:
            res = client.send_message(text, reply_markup=markup)
    except Exception as e:  # noqa: BLE001
        return {"status": "error", "error": f"{type(e).__name__}: {e}", "count": len(ids)}
    message_id = res.get("message_id") if isinstance(res, Mapping) else None
    return {"status": "ok", "count": len(ids), "message_id": message_id}


# ---------------------------------------------------------------------------
# 4. 人工确认式 AI 回复（/ai -> /accept / /cancel）
# ---------------------------------------------------------------------------

MAX_APPROVED_REPLY_LEN = 500
_SUGGEST_CLASS_INFO: Dict[str, Tuple[str, str]] = {
    "normal": ("正常提问/讨论", "回应对方具体观点或数据，像真人聊天，可补充数据但要克制，不确定就说不确定；不要每条都反问"),
    "correction": ("可能指出错误", "先核对对方指出的数据或事实；无法核实就克制承认不确定，不要硬杠、不承认未核实的错误、不编造数据"),
    "risk": ("高风险/需人工", "保持克制、不争辩不承诺，不编造事实，必要时建议对方走官方渠道并留给人工处理"),
    "abuse": ("辱骂/挑衅", "克制、不反击不嘲讽，必要时忽略或交给人工"),
    "spam": ("广告/灌水", "不互动、不导流，交由人工处理"),
    "unclassified": ("未分类", "先按正常评论核实后回应；不确定就克制"),
}


def _load_comment_for_ai(conn: sqlite3.Connection, comment_ref: Any) -> Any:
    if conn.row_factory is None:
        conn.row_factory = sqlite3.Row
    if isinstance(comment_ref, int) and not isinstance(comment_ref, bool):
        return conn.execute("SELECT * FROM comments WHERE id = ?", (comment_ref,)).fetchone()
    s = str(comment_ref or "").strip()
    if not s:
        return None
    row = conn.execute("SELECT * FROM comments WHERE comment_id = ?", (s,)).fetchone()
    if row is None and s.isdigit():
        row = conn.execute("SELECT * FROM comments WHERE id = ?", (int(s),)).fetchone()
    return row


def suggest_comment_reply(
    conn: sqlite3.Connection,
    config: Config,
    llm: Any,
    comment_ref: Any,
) -> Dict[str, Any]:
    """让 AI 结合帖子上下文与读者评论生成「分析 + 回复建议」（不发送，仅供人工确认）。"""
    if conn.row_factory is None:
        conn.row_factory = sqlite3.Row
    row = _load_comment_for_ai(conn, comment_ref)
    if row is None:
        return {"ok": False, "error": f"未找到评论：{comment_ref}"}
    if str(row["action"] or "") == "replied" and str(row["reply_status"] or "") == "sent":
        return {"ok": False, "error": "该评论已回复过，如确需再回复请用 /reply <comment_id> <文本>"}
    if llm is None:
        return {"ok": False, "error": "未启用 LLM，无法生成 AI 回复"}

    content_id = str(row["content_id"] or "")
    post_row = None
    try:
        post_row = conn.execute(
            "SELECT * FROM posts WHERE content_id = ? ORDER BY id DESC LIMIT 1",
            (content_id,),
        ).fetchone()
    except Exception:  # noqa: BLE001
        post_row = None

    post_parts: List[str] = []
    if post_row is not None:
        if post_row["topic_title"]:
            post_parts.append(f"话题：{post_row['topic_title']}")
        if post_row["summary"]:
            post_parts.append(f"摘要：{post_row['summary']}")
        body = str(post_row["final_text"] or post_row["draft_text"] or "").strip()
        if body:
            post_parts.append("正文：\n" + body[:800])
    post_context = "\n".join(post_parts) or "（未找到关联帖子的上下文）"
    author = str(row["author_name"] or "匿名")
    comment_text = str(row["text"] or "")
    classification = str(row["classification"] or "unclassified")
    cls_label, cls_strategy = _SUGGEST_CLASS_INFO.get(
        classification, _SUGGEST_CLASS_INFO["unclassified"]
    )
    classification_text = f"{cls_label}（{classification}；建议策略：{cls_strategy}）"

    try:
        prompt = prompts_loader.render_prompt(
            "replies_suggest_user",
            {
                "post_context": post_context,
                "comment_author": author,
                "comment_text": comment_text[:600],
                "comment_classification": classification_text,
            },
            config=config,
        )
        system = prompts_loader.load_prompt("replies_suggest_system", config)
        if hasattr(llm, "generate_json"):
            raw = _call_llm_method(llm.generate_json, prompt, system, "max")
        else:
            raw = _llm_text(_call_llm_method(llm.generate_text, prompt, system, "max"))
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}

    data: Any = raw if isinstance(raw, Mapping) else _extract_json_loose(_strip_fences(raw))
    if not isinstance(data, Mapping):
        return {"ok": False, "error": "AI 返回格式异常（不是 JSON 对象）"}
    analysis = str(data.get("analysis") or data.get("reason") or "").strip()
    reply_raw = data.get("reply")
    if reply_raw is None:
        reply_raw = data.get("reply_text")
    reply = _strip_fences(str(reply_raw or "")).strip().strip('"').strip()
    if not reply:
        return {"ok": False, "error": "AI 返回格式异常（缺少 reply）"}
    reply = reply[:MAX_APPROVED_REPLY_LEN].strip()

    return {
        "ok": True,
        "comment_row_id": int(row["id"]),
        "comment_id": str(row["comment_id"]),
        "content_id": content_id,
        "author": author,
        "analysis": analysis,
        "reply": reply,
        "previous_action": str(row["action"] or ""),
    }


def _norm_reply_text(value: Any) -> str:
    """比对回复文本时忽略空白差异。"""
    return re.sub(r"\s+", "", str(value or ""))


def find_existing_reply(
    api_client: Any,
    content_id: Any,
    comment_id: Any,
    reply_text: Any,
) -> Optional[str]:
    """只读回读评论区：若目标评论下已有作者本人的同文回复，返回该回复 commentId，否则 None。

    用于「发送命令报超时/回执异常」后确认回复是否其实已经发出，避免把已发出的回复
    记成失败、用户再点一次确认造成重复回复。回读接口异常会向上抛出，由调用方兜底。
    """
    d = api_client.comments(content_id, size=50) or {}
    target = _norm_reply_text(reply_text)
    if not target:
        return None
    for c in d.get("commentList") or []:
        if not isinstance(c, Mapping) or str(c.get("commentId")) != str(comment_id):
            continue
        reps = c.get("replies") or {}
        if isinstance(reps, Mapping):
            reps = reps.get("replyList") or []
        for r in reps or []:
            if not isinstance(r, Mapping):
                continue
            if str(r.get("isAuthorSelf") or "") != "1":
                continue
            if _norm_reply_text(r.get("comment") or r.get("content")) == target:
                return str(r.get("commentId") or "") or "1"
    return None


def send_approved_reply(
    conn: sqlite3.Connection,
    config: Config,
    comment_row_id: Any,
    reply_text: Optional[str] = None,
    *,
    runner: Optional[Callable[..., Any]] = None,
    now: Any = None,
    timeout: float = DEFAULT_REPLY_TIMEOUT_SEC,
    api_client: Any = None,
) -> Dict[str, Any]:
    """发送用户已确认的评论回复（绕开自动回复开关；真实发送前确保 Agent Chrome 可用）。

    发送命令报错（超时 / 回执异常 / 非 0 退出）时，真实路径会回读评论区核对：
    若作者本人的同文回复其实已经发出，则按成功入账（verified_after_error=True），
    避免用户再点「确认发送」造成重复回复。
    """
    if conn.row_factory is None:
        conn.row_factory = sqlite3.Row
    try:
        row_id = int(comment_row_id)
    except (TypeError, ValueError):
        return {"ok": False, "error": "评论记录 ID 无效"}
    row = conn.execute("SELECT * FROM comments WHERE id = ?", (row_id,)).fetchone()
    if row is None:
        return {"ok": False, "error": "未找到评论"}
    comment_id = str(row["comment_id"] or "")
    content_id = str(row["content_id"] or "")
    author = str(row["author_name"] or "匿名")
    text = str(reply_text if reply_text is not None else (row["reply_text"] or "")).strip()
    if not text:
        return {"ok": False, "error": "回复内容为空"}
    if str(row["action"] or "") == "replied" and str(row["reply_status"] or "") == "sent":
        return {"ok": False, "error": "该评论已回复过（避免重复发送）"}
    if not comment_id or not content_id:
        return {"ok": False, "error": "缺少 content_id / comment_id"}

    now_s = to_iso(_now_dt(now, getattr(config, "tz", None)), getattr(config, "tz", None))
    chrome_used = False
    if runner is None:
        try:
            chrome_ok, chrome_err = capture_mod.ensure_chrome(config)
        except Exception as e:  # noqa: BLE001
            chrome_ok, chrome_err = False, f"{type(e).__name__}: {e}"
        if not chrome_ok:
            return {"ok": False, "error": f"Agent Chrome 未就绪：{chrome_err or 'CDP 不可达'}"}
        chrome_used = True
    try:
        cmd = [
            sys.executable, "-m", "orbit", "comment", content_id,
            "--text", text,
            "--reply-to", comment_id,
            "--yes",
        ]
        res = publisher_mod.run_orbit_command(runner, cmd, config, timeout=timeout)
        if _reply_ok(res):
            _update_comment(
                conn, row_id,
                action="replied", reply_text=text, reply_status="sent",
                planned_reply_at=None, updated_at=now_s,
            )
            return {"ok": True, "comment_id": comment_id, "author": author, "reply": text}
        err = res.get("error") or _clip(res.get("output"), 300) or f"退出码 {res.get('returncode')}"
        logger.warning(
            "评论回复发送失败 content_id=%s comment_id=%s：%s", content_id, comment_id, err
        )
        verified_absent = False
        verify_note = ""
        # 真实发布（runner=None）或显式注入 api_client：回读评论区核对是否其实已发出
        if runner is None or api_client is not None:
            client = api_client if api_client is not None else orbit_api
            try:
                existing_id = find_existing_reply(client, content_id, comment_id, text)
            except Exception as e:  # noqa: BLE001
                logger.warning("回复失败后回读核对异常：%s", e)
                existing_id = None
                verify_note = "；回读核对失败，无法确认是否已发出，重试前请先到帖子评论区看一眼"
            if existing_id:
                _update_comment(
                    conn, row_id,
                    action="replied", reply_text=text, reply_status="sent",
                    planned_reply_at=None, updated_at=now_s,
                )
                return {
                    "ok": True, "comment_id": comment_id, "author": author, "reply": text,
                    "verified_after_error": True, "reply_comment_id": existing_id,
                    "note": (
                        f"发送命令报错（{_clip(err, 120)}），但回读确认回复已经发出"
                        f"（commentId={existing_id}），未重复发送"
                    ),
                }
            if not verify_note:
                verified_absent = True
        _update_comment(conn, row_id, reply_text=text, reply_status="failed", updated_at=now_s)
        return {"ok": False, "error": str(err) + verify_note, "verified_absent": verified_absent}
    finally:
        if chrome_used:
            try:
                capture_mod.stop_chrome(config)
            except Exception:  # noqa: BLE001
                pass


# ---------------------------------------------------------------------------
# 评论区反哺选题：从真实有效评论中提取脱敏讨论种子
# ---------------------------------------------------------------------------

COMMENT_SEED_DEFAULT_DAYS = 7
COMMENT_SEED_DEFAULT_LIMIT = 5
_COMMENT_SEED_QUESTION_RE = re.compile(
    r"[?？]|吗|呢|怎么|为什么|为何|如何|能不能|是不是|会不会|请问|觉得|怎么看|哪个|多少|要不要|有没有|是否"
)
_COMMENT_SEED_CORRECTION_RE = re.compile(
    r"写错|打错|算错|搞错|说错|看错|有误|数据错|数字错|不对|错了|纠正|更正|应该是|实际是|事实是|说反了|漏了"
)
_COMMENT_SEED_NUMBER_RE = re.compile(r"\d+(?:[.,]\d+)?\s*(?:%|％|美元|亿|万|倍|个|张|枚|刀)?")
_COMMENT_SEED_LIKE_KEYS = ("likeNum", "likeCount", "likes", "like_count", "praiseNum")


def sanitize_comment_seed_text(text: Any, limit: int = 120) -> str:
    """脱敏评论文本：去除 @、链接、邮箱、联系方式、钱包地址、长数字 ID/手机号，并截断。"""
    s = str(text or "").replace("\r", " ").replace("\n", " ")
    s = re.sub(r"https?://\S+|www\.\S+|t\.me/\S+", "[链接已省略]", s, flags=re.I)
    s = re.sub(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}", "[邮箱已打码]", s)
    s = re.sub(r"[@＠][A-Za-z0-9_\u4e00-\u9fff.\-]{1,30}", "[@已打码]", s)
    s = re.sub(r"0x[a-fA-F0-9]{16,}", "[地址已打码]", s)
    s = re.sub(r"(?<!\d)1[3-9]\d{9}(?!\d)", "[手机号已打码]", s)
    s = re.sub(
        r"(?<![A-Za-z])(?:vx|wx|wechat|qq|telegram|tg)(?![A-Za-z])\s*(?:号|群)?\s*[:：]?\s*[A-Za-z0-9_\-]{3,}",
        "[联系方式已省略]", s, flags=re.I,
    )
    s = re.sub(
        r"(微信号?|威信|v信|加我|私信我|私聊我|手机号|电话|企鹅号?|扣扣)\s*[:：]?\s*[A-Za-z0-9_\-]{3,}",
        "[联系方式已省略]", s,
    )
    s = re.sub(r"(?<!\d)\d{8,}(?!\d)", "[数字ID已打码]", s)
    s = re.sub(r"\s+", " ", s).strip()
    if len(s) <= limit:
        return s
    return s[: max(0, limit - 1)] + "…"


def _seed_like_count(raw_json: Any) -> int:
    if not raw_json:
        return 0
    try:
        data = json.loads(raw_json) if isinstance(raw_json, str) else raw_json
    except (ValueError, TypeError):
        return 0
    if not isinstance(data, dict):
        return 0
    for key in _COMMENT_SEED_LIKE_KEYS:
        val = data.get(key)
        if val is None:
            continue
        try:
            return max(0, int(float(val)))
        except (TypeError, ValueError):
            continue
    return 0


def extract_comment_topic_seeds(
    conn: sqlite3.Connection,
    days: int = COMMENT_SEED_DEFAULT_DAYS,
    limit: int = COMMENT_SEED_DEFAULT_LIMIT,
    *,
    now: Any = None,
    tz_name: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """从近 days 天真实有效评论中提取可作选题的讨论种子（脱敏、去重、不泄露账号）。

    严格只取 classification IN ('normal', 'correction')；spam/abuse/risk/unclassified 一律排除；
    即使分类为 normal/correction，也会再过一遍规则预筛剔除垃圾/辱骂/风险内容。
    """
    try:
        days_int = max(1, int(days))
    except (TypeError, ValueError):
        days_int = COMMENT_SEED_DEFAULT_DAYS
    try:
        limit_int = max(1, int(limit))
    except (TypeError, ValueError):
        limit_int = COMMENT_SEED_DEFAULT_LIMIT
    now_dt = parse_datetime(now, tz_name) if now is not None else None
    if now_dt is None:
        now_dt = datetime.now(get_tz(tz_name))
    cutoff = now_dt - timedelta(days=days_int)
    try:
        rows = conn.execute(
            "SELECT c.id AS id, c.text AS text, c.classification AS classification, "
            "c.comment_time AS comment_time, c.created_at AS created_at, c.raw_json AS raw_json, "
            "p.id AS post_id, p.summary AS post_summary, p.topic_title AS post_topic_title, "
            "p.post_date AS post_date "
            "FROM comments c LEFT JOIN posts p ON p.content_id = c.content_id "
            "WHERE c.classification IN ('normal', 'correction') "
            "ORDER BY COALESCE(c.comment_time, c.created_at) DESC, c.id DESC LIMIT 500"
        ).fetchall()
    except Exception:  # noqa: BLE001
        return []

    candidates: List[Dict[str, Any]] = []
    seen_norm: List[str] = []
    per_post: Dict[str, int] = {}
    for row in rows:
        text_raw = str(row["text"] or "").strip()
        if not text_raw:
            continue
        # 二次规则兜底：垃圾/辱骂/风险（哪怕分类误标为 normal）绝不进入选题
        if rule_classify(text_raw) in ("spam", "abuse", "risk"):
            continue
        ref = row["comment_time"] or row["created_at"]
        ref_dt = parse_datetime(ref, tz_name) if ref else None
        if ref_dt is not None:
            try:
                if ref_dt < cutoff:
                    continue
                if ref_dt > now_dt + timedelta(days=1):
                    continue
            except Exception:  # noqa: BLE001
                pass
        elif row["created_at"]:
            ref_dt = parse_datetime(row["created_at"], tz_name)
            if ref_dt is not None and ref_dt < cutoff:
                continue
        elif not row["created_at"]:
            # 没有可判断时间的历史评论不强纳
            continue
        sanitized = sanitize_comment_seed_text(text_raw, limit=120)
        norm = re.sub(r"[\s\W_]+", "", sanitized.lower())
        if len(norm) < 6:
            continue
        # 去重：完全相同或高度相似（≥0.82）只保留先出现（时间最新）的一条
        dup = False
        for prev in seen_norm:
            if norm == prev:
                dup = True
                break
            if len(norm) >= 8 and len(prev) >= 8:
                if _difflib.SequenceMatcher(None, norm, prev).ratio() >= 0.82:
                    dup = True
                    break
        if dup:
            continue
        classification = str(row["classification"] or "normal")
        signals: List[str] = []
        score = 0.0
        if _COMMENT_SEED_QUESTION_RE.search(text_raw):
            signals.append("提问")
            score += 3.0
        if classification == "correction" or _COMMENT_SEED_CORRECTION_RE.search(text_raw):
            signals.append("纠错")
            score += 4.0
        num_hits = _COMMENT_SEED_NUMBER_RE.findall(text_raw)
        if num_hits:
            signals.append("含具体数据")
            score += 2.0
        likes = _seed_like_count(row["raw_json"])
        if likes > 0:
            signals.append(f"点赞{likes}")
            score += min(float(likes), 5.0)
        length = len(sanitized)
        if 12 <= length <= 200:
            signals.append("有信息量")
            score += 2.0
        elif length < 8:
            score -= 2.0
        if row["post_id"] is not None:
            score += 0.5
        if score < 2.0:
            continue
        post_key = str(row["post_id"]) if row["post_id"] is not None else f"c:{row['id']}"
        if per_post.get(post_key, 0) >= 2:
            continue
        per_post[post_key] = per_post.get(post_key, 0) + 1
        seen_norm.append(norm)
        prefix = "读者纠错" if "纠错" in signals else ("读者提问" if "提问" in signals else "读者讨论")
        post_summary = sanitize_comment_seed_text(row["post_summary"] or "", limit=60)
        time_iso = to_iso(ref_dt, tz_name) if ref_dt is not None else str(ref or "")
        candidates.append({
            "seed_id": int(row["id"]),
            "discussion_focus": f"{prefix}：{sanitize_comment_seed_text(text_raw, limit=80)}",
            "comment_excerpt": sanitized,
            "post_id": int(row["post_id"]) if row["post_id"] is not None else None,
            "post_summary": post_summary,
            "post_topic_title": sanitize_comment_seed_text(row["post_topic_title"] or "", limit=40),
            "comment_time": time_iso,
            "classification": classification,
            "signals": signals,
            "score": round(score, 2),
        })
    candidates.sort(
        key=lambda x: (float(x.get("score") or 0), str(x.get("comment_time") or "")),
        reverse=True,
    )
    return candidates[:limit_int]


def format_comment_seeds_for_prompt(seeds: Optional[Sequence[Mapping[str, Any]]]) -> str:
    """把评论种子格式化成 plan prompt 片段（为空返回明确的「无」提示）。"""
    items = [s for s in (seeds or []) if isinstance(s, Mapping)]
    if not items:
        return "无（本期没有可用的读者讨论种子；不要编造读者提问、评论或账号）"
    lines = [
        "以下是近 7 天真实读者评论中筛出的讨论种子（已脱敏，不含账号 ID / 联系方式 / @；"
        "每天最多酌情吸纳 0–1 条作选题，不要求全用）："
    ]
    for i, s in enumerate(items, start=1):
        when = str(s.get("comment_time") or "")[:16]
        post_ref = f"帖子#{s.get('post_id')}" if s.get("post_id") is not None else "无关联帖"
        post_summary = str(s.get("post_summary") or "").strip()
        signals = ",".join(str(x) for x in (s.get("signals") or []))
        lines.append(
            f"{i}. [{s.get('classification') or 'normal'}｜{when}｜{post_ref}"
            + (f"｜原帖摘要：{post_summary[:40]}" if post_summary else "")
            + f"｜信号：{signals}] {str(s.get('discussion_focus') or s.get('comment_excerpt') or '')[:100]}"
        )
    return "\n".join(lines)


__all__ = [
    "STEP_CLASSIFY",
    "STEP_SEND_REPLIES",
    "CLASSIFICATIONS",
    "REPLY_DELAY_MIN_MIN",
    "REPLY_DELAY_MAX_MIN",
    "COMMENT_SEED_DEFAULT_DAYS",
    "COMMENT_SEED_DEFAULT_LIMIT",
    "rule_classify",
    "rule_prefilter",
    "normalize_classification",
    "classify_and_queue_comments",
    "execute_due_replies",
    "build_comment_notification",
    "send_comment_notifications",
    "suggest_comment_reply",
    "send_approved_reply",
    "sanitize_comment_seed_text",
    "extract_comment_topic_seeds",
    "format_comment_seeds_for_prompt",
]
