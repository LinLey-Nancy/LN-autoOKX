# -*- coding: utf-8 -*-
"""评论分类、建议回复草稿与延迟自动回复执行。

流程：
1. classify_and_queue_comments(conn, config, llm, *, limit=20, rng=None)
   - 取 comments 中 classification='unclassified' 且 action='new'（按时间升序）
   - 规则预筛（明显辱骂 / 广告灌水直接忽略）+ LLM 分类（normal | correction | abuse | spam | risk）
   - abuse / spam -> action='ignored'
   - correction / risk -> action='needs_human' 并写入 alerts（提醒人工，不自动顶嘴/删帖）
   - normal -> auto_reply_enabled='1' 时生成自然简短回复草稿并写入 pending_reply，
     planned_reply_at = now + random(8..45 分钟)；关闭时写入草稿并置 needs_human 供人工批准
2. execute_due_replies(conn, config, *, dry_run=False, runner=None, limit=5)
   - 严格检查 paused / auto_reply_enabled / publish_mode / 静默时段
   - 取 action='pending_reply' 且 planned_reply_at <= now 的评论按时间升序执行
   - 调起 `python -m orbit comment <content_id> --text <reply_text> --reply-to <comment_id> --yes`
   - 成功 action='replied'/reply_status='sent'；失败 reply_status='failed' + alert
"""

from __future__ import annotations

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
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from . import db as dbmod
from . import publisher as publisher_mod
from .config import Config, get_tz, now_iso, parse_datetime, to_iso

logger = logging.getLogger(__name__)

STEP_CLASSIFY = "replies_classify"
STEP_SEND_REPLIES = "replies_execute"

CLASSIFICATIONS = ("normal", "correction", "abuse", "spam", "risk")
REPLY_DELAY_MIN_MIN = 8
REPLY_DELAY_MAX_MIN = 45
DEFAULT_REPLY_TIMEOUT_SEC = 120.0

REPLY_CLASSIFY_SYSTEM = (
    "你是 OKX 星球账号的评论区值守助手。请对用户评论做单标签分类，只输出合法 JSON，"
    "不要 markdown 代码围栏或解释文字：\n"
    "normal=正常提问/讨论/反对；correction=指出正文数据或事实错误；"
    "abuse=辱骂/挑衅/人身攻击；spam=广告/引流/灌水/联系方式；"
    "risk=可能涉及维权、举报、被骗、法律、隐私、自残等需要人工处理的风险。\n"
    "返回格式：{\"classification\":\"normal|correction|abuse|spam|risk\",\"reason\":\"简短中文理由\"}"
)

REPLY_DRAFT_SYSTEM = (
    "你是 OKX 星球上一位 4 年实盘交易者，正在回复评论区。用简体中文写一条简短自然的回复草稿："
    "像真人在评论区聊天，20~80 字，回应对方具体观点或数据，不敷衍、不套话；"
    "不要每条都反问，不嘲讽不挑衅，不承诺收益，不荐单，不写联系方式/链接/引流，"
    "不复制模板。只输出回复正文，不要解释、不要引号、不要 markdown。"
)

# ---------------------------------------------------------------------------
# 规则预筛 / 兜底分类
# ---------------------------------------------------------------------------

_SPAM_PATTERNS: Tuple[re.Pattern, ...] = (
    re.compile(r"https?://|www\.|t\.me/", re.I),
    re.compile(r"(?:vx|wx|wechat|qq|微信|威信|v信)\s*[:：]?\s*[A-Za-z0-9_-]{4,}", re.I),
    re.compile(r"加(?:我|群|好友|微信|vx|v信|微)\b|加我(?:微信|vx|好友)?|私信我|私聊我", re.I),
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


def _classify_with_llm(llm: Any, text: str, post_text: str) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """调用 LLM 分类，返回 (label, reason, error)。

    label 为五类之一或 None；error 非空表示 LLM 调用/解析彻底失败。
    """
    prompt = (
        "【帖子正文】\n"
        + (post_text or "（无）")[:400]
        + "\n\n【待分类评论】\n"
        + (text or "")[:500]
        + "\n\n请只输出 JSON：{\"classification\":\"normal|correction|abuse|spam|risk\",\"reason\":\"...\"}"
    )
    try:
        if hasattr(llm, "generate_json"):
            res = _call_llm_method(llm.generate_json, prompt, REPLY_CLASSIFY_SYSTEM, "max")
        else:
            raw = _llm_text(_call_llm_method(llm.generate_text, prompt, REPLY_CLASSIFY_SYSTEM, "max"))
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


def _generate_reply_draft(
    llm: Any,
    post_text: str,
    comment_text: str,
    author: str,
) -> Tuple[str, Optional[str]]:
    """生成简短自然的回复草稿，返回 (reply_text, error)。"""
    prompt = (
        "【帖子正文】\n"
        + (post_text or "（无）")[:400]
        + "\n\n【评论者】\n"
        + (author or "匿名")
        + "\n【评论内容】\n"
        + (comment_text or "")[:500]
        + "\n\n请写一条可以直接发在评论区的简短回复（20~80 字），回应对方具体观点，"
        "像真人聊天，不要每条都反问，不要套话。"
    )
    try:
        res = _call_llm_method(llm.generate_text, prompt, REPLY_DRAFT_SYSTEM, "max")
    except Exception as e:  # noqa: BLE001
        return "", f"{type(e).__name__}: {e}"
    text = _strip_fences(_llm_text(res)).strip()
    # 去掉模型偶尔加的整段引号
    if len(text) >= 2 and text[0] in ('"', "“", "'") and text[-1] in ('"', "”", "'"):
        text = text[1:-1].strip()
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > 220:
        text = text[:219].rstrip() + "…"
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
            channel="dashboard", now=now_s,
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
            label, reason, err = _classify_with_llm(llm, text, post_text)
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
                    if _enqueue_comment_alert(
                        conn, f"comment_classify_failed:{comment_id}", "warn",
                        f"评论分类失败，已转人工：{comment_id}",
                        f"content_id={content_id}；{_clip(text, 120)}；{err or ''}",
                        now_s,
                    ):
                        stats["alerts_created"] += 1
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
            key = f"comment_{classification}:{comment_id}"
            level = "error" if classification == "risk" else "warn"
            title = (
                f"高风险评论需人工处理：{author}（{comment_id}）"
                if classification == "risk"
                else f"评论可能指出错误，需人工确认：{author}（{comment_id}）"
            )
            body = (
                f"content_id={content_id}；评论：{_clip(text, 200)}"
                + (f"；用户：{author}" if author else "")
            )
            if _enqueue_comment_alert(conn, key, level, title, body, now_s):
                stats["alerts_created"] += 1
            item.update({"classification": classification, "action": "needs_human", "source": source})
            stats["items"].append(item)
            continue

        # classification == normal
        reply_text = ""
        draft_err: Optional[str] = None
        if llm is not None:
            reply_text, draft_err = _generate_reply_draft(llm, post_text, text, author)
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
            if _enqueue_comment_alert(
                conn, f"reply_draft_failed:{comment_id}", "warn",
                f"回复草稿生成失败，已转人工：{comment_id}",
                f"content_id={content_id}；{_clip(text, 120)}；{draft_err or ''}",
                now_s,
            ):
                stats["alerts_created"] += 1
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
) -> Dict[str, Any]:
    """发送到期的 pending_reply 评论回复；严格遵守开关与静默时段。"""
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


__all__ = [
    "STEP_CLASSIFY",
    "STEP_SEND_REPLIES",
    "CLASSIFICATIONS",
    "REPLY_DELAY_MIN_MIN",
    "REPLY_DELAY_MAX_MIN",
    "rule_classify",
    "rule_prefilter",
    "normalize_classification",
    "classify_and_queue_comments",
    "execute_due_replies",
]
