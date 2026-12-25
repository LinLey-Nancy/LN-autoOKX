# -*- coding: utf-8 -*-
"""Telegram 个人观点「随手投喂」与严格时效性判定（纯标准库，零第三方依赖）。

核心流程：
1. 录入：``add_note()`` 自动识别币种/资产、价位锚点、短时效词与心态/纪律词，
   落到 ``user_notes`` 表并给出默认有效期（price 8h / event 18h / evergreen 7d / general 24h）。
2. 用前双层核验：``select_fresh_notes_for_post()``
   - 硬规则（零 LLM 成本）：过期、已用、已删直接跳过；含价位锚点的观点与最新行情
     快照现价对比，偏离超过阈值（默认 3.5%，可用环境变量覆盖）自动标 expired。
   - LLM 复核（可选注入 llm）：只对通过硬规则且与本篇相关的前几条候选，结合
     now_local / target_at / 最新快照 / 帖子主题判断是否仍有效，失效则标 expired。
3. 落稿后消费：仅在帖子进入 ``ready`` 或 ``published`` 后调用 ``mark_post_notes_used()``
   标记 used / used_post_id / used_at；draft 失败只释放预留，绝不提前消费。
4. 防重复消费：选中后会在 note meta 记录 ``reserved_post_id``，同一观点不会在
   多篇并行帖子中反复使用。

环境变量（均可选）：
- ``OKX_NOTE_TTL_PRICE_HOURS`` / ``OKX_NOTE_TTL_EVENT_HOURS`` /
  ``OKX_NOTE_TTL_EVERGREEN_HOURS`` / ``OKX_NOTE_TTL_GENERAL_HOURS``
- ``OKX_NOTE_MAX_DEVIATION_PCT``（通用偏离阈值，默认 3.5）
- ``OKX_NOTE_PRICE_MAX_DEVIATION_PCT``（price 类专用覆盖）
"""

from __future__ import annotations

import inspect
import json
import os
import re
import sqlite3
from datetime import datetime, timedelta
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from . import db as dbmod
from . import prompts_loader
from .config import Config, get_tz, now_iso, parse_datetime, to_iso
from .llm import extract_json
from .rules import ASSET_ALIASES, extract_asset_symbols

SCOPE_LABELS: Dict[str, str] = {
    "price": "点位/价位观点",
    "event": "当天事件/短时观点",
    "evergreen": "心态/纪律原则",
    "general": "一般观点",
}

DEFAULT_TTL_HOURS: Dict[str, float] = {
    "price": 8.0,
    "event": 18.0,
    "evergreen": 168.0,  # 7 天
    "general": 24.0,
}

TTL_ENV_KEYS: Dict[str, str] = {
    "price": "OKX_NOTE_TTL_PRICE_HOURS",
    "event": "OKX_NOTE_TTL_EVENT_HOURS",
    "evergreen": "OKX_NOTE_TTL_EVERGREEN_HOURS",
    "general": "OKX_NOTE_TTL_GENERAL_HOURS",
}

DEFAULT_DEVIATION_PCT = 3.5
DEVIATION_ENV_GENERAL = "OKX_NOTE_MAX_DEVIATION_PCT"
DEVIATION_ENV_PRICE = "OKX_NOTE_PRICE_MAX_DEVIATION_PCT"

# 同一观点被某篇帖子预留后，多久内不给其他帖子复用（draft 失败会主动释放）
RESERVATION_TTL_HOURS = 12.0

# 活跃流水线状态：被这些状态的帖子预留的 note 不与别的帖子共享
ACTIVE_PIPELINE_STATUSES: Tuple[str, ...] = (
    "planned", "outlined", "drafted", "reviewed", "ready", "publishing",
)

NOTE_BLOCK_HEADER = (
    "以下是用户本人真实看盘原话，已通过时效核验；只允许理顺表达、核对最新客观数字，"
    "严禁歪曲立场或编造没说过的新持仓/经历："
)

# 短时 / 当天事件词（命中即按 event 处理，除非同时含点位→price 优先）
_SHORT_TIME_RE = re.compile(
    r"刚刚|刚才|今晚|今天|今早|明天|明早|昨晚|昨天|夜里|凌晨|早上|上午|中午|下午|"
    r"傍晚|晚上|现在|眼下|此刻|目前|这会儿|马上|待会|稍后|盘前|盘中|收盘|本周|周内|日内|隔夜"
)
_EVENT_TERMS_RE = re.compile(
    r"费率|资金费率|期权|交割|行权|非农|CPI|PPI|PCE|FOMC|议息|美联储|公布|发布|"
    r"结算|财报|会议|峰会|解锁|上线|升级|听证|表决|开盘|数据",
    re.I,
)
_PRICE_TERMS_RE = re.compile(
    r"现价|价位|支撑|阻力|站稳|跌破|突破|站上|冲到|回到|回踩|"
    r"反弹到|开仓|平仓|买入|卖出|做多|做空|加仓|减仓|挂单|目标价|压力位|关键位|"
    r"关键点|见顶|见底|(?:止损|止盈)(?!纪律|原则|习惯|规则|计划)"
)
_EVERGREEN_TERMS_RE = re.compile(
    r"心态|纪律|复盘|原则|经验|教训|记住|永远|长期|习惯|认知|耐心|不追高|不追涨|"
    r"别追高|别追涨|别急|梭哈|仓位管理|持仓管理|风控|敬畏|情绪管理|交易系统|"
    r"少亏|别上头|不要频繁交易|别盯盘|不满仓|活着"
)

# 数字 + 可选中文/英文量级单位
_NUM_RE = re.compile(r"(?<![A-Za-z0-9_.])\$?(\d[\d,]*(?:\.\d+)?)\s*(万|w|W|k|K)?")
_NON_PRICE_UNITS = (
    "%", "％", "年", "个月", "月", "日", "号", "时", "小时", "分", "分钟", "秒", "天", "周",
    "倍", "个", "条", "次",
)
_DATE_PATTERN_RE = re.compile(
    r"(?<!\d)\d{2,4}[-/.年]\d{1,2}[-/.月]\d{1,4}(?!\d)|(?<!\d)\d{1,2}月\d{1,2}[日号]"
)
_TIME_UNIT_ASCII_RE = re.compile(r"^[hHdDwWsSmM](?![A-Za-z])")
_CURRENCY_SUFFIX_RE = re.compile(r"^\s*(?:美元|美金|刀|USDT|USDC|U(?![A-Za-z])|块钱|元)")
_PRICE_CONTEXT_WORDS = (
    "支撑", "阻力", "站稳", "跌破", "突破", "站上", "冲到", "回到", "现价", "止损",
    "止盈", "目标", "压力", "关键", "附近", "开仓", "平仓", "挂单", "看到", "看向",
)

_SCOPE_PRIORITY = {"price": 3.0, "event": 2.5, "general": 2.0, "evergreen": 1.5}


# ---------------------------------------------------------------------------
# 环境变量配置
# ---------------------------------------------------------------------------

def _env_float(names: Sequence[str], default: float) -> float:
    for name in names:
        raw = os.environ.get(name)
        if raw is None or str(raw).strip() == "":
            continue
        try:
            val = float(str(raw).strip())
            if val > 0:
                return val
        except (TypeError, ValueError):
            continue
    return float(default)


def ttl_hours_for_scope(scope: Any, overrides: Optional[Mapping[str, Any]] = None) -> float:
    """返回某类观点的默认有效期（小时），支持环境变量/显式 overrides 覆盖。"""
    key = str(scope or "general").strip().lower()
    if key not in DEFAULT_TTL_HOURS:
        key = "general"
    if overrides and key in overrides:
        try:
            val = float(overrides[key])
            if val > 0:
                return val
        except (TypeError, ValueError):
            pass
    env_key = TTL_ENV_KEYS.get(key)
    names = (env_key,) if env_key else ()
    return _env_float(names, DEFAULT_TTL_HOURS[key])


def deviation_threshold_pct(scope: Any = "general", override: Optional[float] = None) -> float:
    """价位偏离阈值（百分比）。price 类可用专用环境变量覆盖，通用环境变量次之。"""
    if override is not None:
        try:
            val = float(override)
            if val > 0:
                return val
        except (TypeError, ValueError):
            pass
    key = str(scope or "general").strip().lower()
    if key == "price":
        return _env_float((DEVIATION_ENV_PRICE, DEVIATION_ENV_GENERAL), DEFAULT_DEVIATION_PCT)
    return _env_float((DEVIATION_ENV_GENERAL,), DEFAULT_DEVIATION_PCT)


# ---------------------------------------------------------------------------
# 文本解析：币种 / 价位锚点 / 类别初判
# ---------------------------------------------------------------------------

def _find_asset_mentions(text: str) -> List[Tuple[int, int, str]]:
    """返回文本中所有资产别名出现位置 [(start, end, symbol)]，按位置排序并去重叠。"""
    raw = str(text or "")
    found: List[Tuple[int, int, str]] = []
    for symbol, aliases in ASSET_ALIASES.items():
        for alias in aliases:
            if alias.startswith("(?<") or "\\" in alias:
                for m in re.finditer(alias, raw, re.I):
                    found.append((m.start(), m.end(), symbol))
            else:
                pos = raw.find(alias)
                while pos >= 0:
                    found.append((pos, pos + len(alias), symbol))
                    pos = raw.find(alias, pos + max(1, len(alias)))
    if not found:
        return []
    # 同一位置优先更长的别名（如「以太坊」胜过「以太」），重叠的丢弃
    found.sort(key=lambda x: (x[0], -(x[1] - x[0])))
    kept: List[Tuple[int, int, str]] = []
    for item in found:
        if kept and item[0] < kept[-1][1]:
            continue
        kept.append(item)
    return kept


def _nearest_symbol_for_anchor(
    mentions: Sequence[Tuple[int, int, str]],
    start: int,
    end: int,
    unique_symbols: Sequence[str],
) -> Optional[str]:
    # 1) 前面 16 字符内最近的资产提及（如 BTC 48000 / 以太坊 1536）
    before = [m for m in mentions if m[1] <= start and start - m[1] <= 16]
    if before:
        return before[-1][2]
    # 2) 后面 10 字符内（如 48000 的 BTC 支撑）
    after = [m for m in mentions if m[0] >= end and m[0] - end <= 10]
    if after:
        return after[0][2]
    # 3) 全文只有一个资产时归属该资产
    if len(unique_symbols) == 1:
        return unique_symbols[0]
    return None


def extract_price_anchors(text: Any, *, symbols: Optional[Iterable[str]] = None) -> List[Dict[str, Any]]:
    """从个人观点原话中提取价位锚点（如 BTC 48000 / ETH 1536 / $48,000 / 4.8万）。"""
    raw = str(text or "")
    if not raw.strip():
        return []
    mentions = _find_asset_mentions(raw)
    unique_symbols = list(dict.fromkeys([m[2] for m in mentions] + [str(s).upper() for s in (symbols or [])]))
    anchors: List[Dict[str, Any]] = []
    seen = set()
    for m in _NUM_RE.finditer(raw):
        num_text = m.group(1).replace(",", "")
        unit = m.group(2) or ""
        try:
            value = float(num_text)
        except (TypeError, ValueError):
            continue
        if unit in ("万", "w", "W"):
            value *= 10000.0
        elif unit in ("k", "K"):
            value *= 1000.0
        start, end = m.start(), m.end()
        if value <= 0:
            continue
        tail = raw[end:]
        has_dollar = raw[start:start + 1] == "$"
        # 紧接着的非价格单位（百分比/日期/时间/杠杆/数量）→ 不是价位
        tail_stripped = tail.lstrip()
        if any(tail_stripped.startswith(u) for u in _NON_PRICE_UNITS):
            continue
        if tail_stripped.startswith(":"):
            continue
        # 24h / 7d / 15m 等时间单位
        if _TIME_UNIT_ASCII_RE.match(tail_stripped[:2]):
            continue
        # 小整数 + 「点」按时间（如「3 点」「21 点」）排除；大数如「47000 点」可视为指数点位
        if tail_stripped.startswith("点") and value <= 24 and not has_dollar:
            continue
        # 10x 杠杆
        if re.match(r"^\s*[xX×倍]", tail) or re.match(r"^[xX×]", tail_stripped[:1]):
            continue
        if re.match(r"^\s*[:：]\s*\d", tail):
            continue
        # 时间 HH:MM 的分钟部分（如 21:30 里的 30）；「BTC: 48000」不受影响
        prev_char = raw[max(0, start - 1):start]
        if prev_char in (":", "：") and re.search(r"(?<!\d)\d{1,2}[:：]\s*$", raw[:start]):
            continue
        if prev_char.isdigit():
            continue
        # 日期（2026-12-25 / 2026年12月25日 / 12月25日）里的数字不当作价位
        date_ctx = raw[max(0, start - 6):min(len(raw), end + 8)]
        if _DATE_PATTERN_RE.search(date_ctx):
            continue
        # 年份（1990–2100 四位数，且没有 $ 前缀 / 货币后缀 / 价位词）通常不是价位
        sym = _nearest_symbol_for_anchor(mentions, start, end, unique_symbols)
        window = raw[max(0, start - 10):start] + " " + raw[end:end + 10]
        has_currency = has_dollar or bool(_CURRENCY_SUFFIX_RE.match(tail))
        has_price_word = any(w in window for w in _PRICE_CONTEXT_WORDS)
        if (not has_dollar) and 1990 <= value <= 2100 and float(value).is_integer():
            if not has_currency and not has_price_word:
                continue
        # 上下文判断：币种符号 / $ / 货币后缀 / 价位词
        if sym is None and not has_currency and not has_price_word:
            continue
        if sym is None and value < 1:
            continue
        if not has_dollar and not has_currency and not has_price_word and value < 1:
            continue
        if sym is None and not has_currency and 0 < value < 10:
            # 没有资产/货币标记的小整数（如「看 5 次」已被单位过滤，这里兜底）不当作价位
            continue
        key = (sym or "", round(value, 8))
        if key in seen:
            continue
        seen.add(key)
        anchors.append({
            "symbol": sym,
            "price": value,
            "raw": m.group(0).strip(),
        })
        if len(anchors) >= 6:
            break
    return anchors


def classify_note(text: Any, *, symbols: Optional[Iterable[str]] = None) -> Dict[str, Any]:
    """智能初判观点类别（price / event / evergreen / general）并提取标的与价位锚点。"""
    raw = str(text or "").strip()
    syms = extract_asset_symbols(raw)
    for s in symbols or []:
        ss = str(s or "").strip().upper()
        if ss and ss not in syms:
            syms.append(ss)
    anchors = extract_price_anchors(raw, symbols=syms)
    for a in anchors:
        sym = a.get("symbol")
        if sym and sym not in syms:
            syms.append(sym)
    short_hints = _SHORT_TIME_RE.findall(raw)
    event_hits = _EVENT_TERMS_RE.findall(raw)
    price_hits = _PRICE_TERMS_RE.findall(raw)
    evergreen_hits = _EVERGREEN_TERMS_RE.findall(raw)

    if anchors or price_hits:
        scope = "price"
        reasons = [f"含价位/点位{'锚点' if anchors else '词'}"]
    elif short_hints or event_hits:
        scope = "event"
        reasons = [f"含短时/事件词：{'、'.join(list(dict.fromkeys(short_hints + event_hits))[:3])}"]
    elif evergreen_hits:
        scope = "evergreen"
        reasons = [f"含心态/纪律/复盘词：{'、'.join(list(dict.fromkeys(evergreen_hits))[:3])}"]
    else:
        scope = "general"
        reasons = ["未命中点位/短时/心态词，按一般观点处理"]
    return {
        "scope": scope,
        "scope_label": SCOPE_LABELS.get(scope, scope),
        "symbols": syms,
        "price_anchors": anchors,
        "time_hints": list(dict.fromkeys(short_hints)),
        "event_hits": list(dict.fromkeys(event_hits)),
        "reasons": reasons,
    }


# ---------------------------------------------------------------------------
# 录入 / 读取 / 展示
# ---------------------------------------------------------------------------

def note_row_to_dict(row: Any) -> Optional[Dict[str, Any]]:
    """把 user_notes 行转成结构化 dict（解析 JSON 字段，绝不抛异常）。"""
    if row is None:
        return None
    def _get(key: str, default: Any = None) -> Any:
        if isinstance(row, Mapping):
            return row.get(key, default)
        try:
            return row[key]
        except (KeyError, IndexError, TypeError):
            return default

    def _load_list(key: str) -> List[Any]:
        raw = _get(key)
        if isinstance(raw, list):
            return raw
        try:
            val = json.loads(raw) if raw else []
            return val if isinstance(val, list) else []
        except (ValueError, TypeError):
            return []

    def _load_meta() -> Dict[str, Any]:
        raw = _get("meta_json")
        if isinstance(raw, dict):
            return dict(raw)
        try:
            val = json.loads(raw) if raw else {}
            return val if isinstance(val, dict) else {}
        except (ValueError, TypeError):
            return {}

    scope = str(_get("scope") or "general")
    return {
        "id": int(_get("id") or 0),
        "text": str(_get("text") or ""),
        "scope": scope,
        "scope_label": SCOPE_LABELS.get(scope, scope),
        "symbols": [str(s) for s in _load_list("symbols_json")],
        "price_anchors": [a for a in _load_list("price_anchors_json") if isinstance(a, dict)],
        "created_at": _get("created_at"),
        "expires_at": _get("expires_at"),
        "status": str(_get("status") or "active"),
        "used_post_id": _get("used_post_id"),
        "used_at": _get("used_at"),
        "last_check_at": _get("last_check_at"),
        "last_check_note": _get("last_check_note"),
        "source": str(_get("source") or "cli"),
        "meta": _load_meta(),
    }


def _resolve_now(now: Any, tz_name: Optional[str]) -> datetime:
    dt = parse_datetime(now, tz_name) if now is not None else None
    return dt if dt is not None else datetime.now(get_tz(tz_name))


def _resolve_tz(config: Optional[Config]) -> Optional[str]:
    return getattr(config, "tz", None) if config is not None else None


def add_note(
    conn: sqlite3.Connection,
    text: str,
    *,
    scope: Optional[str] = None,
    source: str = "cli",
    config: Optional[Config] = None,
    now: Any = None,
    ttl_hours: Optional[float] = None,
    ttl_overrides: Optional[Mapping[str, Any]] = None,
    symbols: Optional[Iterable[str]] = None,
    price_anchors: Optional[Iterable[Mapping[str, Any]]] = None,
    meta: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """录入一条个人观点：自动分类/提取锚点、计算有效期并返回完整 note dict。"""
    body = str(text or "").strip()
    if not body:
        raise ValueError("观点内容不能为空")
    if len(body) > 1000:
        body = body[:1000]
    tz_name = _resolve_tz(config)
    now_dt = _resolve_now(now, tz_name)
    cls = classify_note(body, symbols=symbols)
    scope_s = str(scope or cls["scope"] or "general").strip().lower()
    if scope_s not in DEFAULT_TTL_HOURS:
        scope_s = cls["scope"]
    ttl = ttl_hours_for_scope(scope_s, ttl_overrides)
    if ttl_hours is not None:
        try:
            ttl_override = float(ttl_hours)
            if ttl_override > 0:
                ttl = ttl_override
        except (TypeError, ValueError):
            pass
    created_s = to_iso(now_dt, tz_name) or now_iso(tz_name)
    expires_s = to_iso(now_dt + timedelta(hours=ttl), tz_name) or created_s
    note_symbols = list(cls["symbols"])
    note_anchors = list(price_anchors) if price_anchors is not None else list(cls["price_anchors"])
    note_meta: Dict[str, Any] = {
        "auto_scope": cls["scope"],
        "ttl_hours": ttl,
        "time_hints": cls["time_hints"],
        "event_hits": cls["event_hits"],
        "classify_reasons": cls["reasons"],
    }
    if meta:
        note_meta.update(dict(meta))
    nid = dbmod.create_user_note(
        conn,
        body,
        scope=scope_s,
        symbols=note_symbols,
        price_anchors=note_anchors,
        created_at=created_s,
        expires_at=expires_s,
        source=source,
        meta=note_meta,
        tz_name=tz_name,
    )
    row = dbmod.get_user_note(conn, nid)
    note = note_row_to_dict(row) or {}
    note["ttl_hours"] = ttl
    note["classify"] = cls
    return note


def get_note(conn: sqlite3.Connection, note_id: Any) -> Optional[Dict[str, Any]]:
    return note_row_to_dict(dbmod.get_user_note(conn, note_id))


def list_notes(
    conn: sqlite3.Connection,
    *,
    status: Optional[str] = None,
    statuses: Optional[Iterable[str]] = None,
    limit: int = 50,
) -> List[Dict[str, Any]]:
    rows = dbmod.list_user_notes(conn, status=status, statuses=statuses, limit=limit)
    out: List[Dict[str, Any]] = []
    for r in rows:
        d = note_row_to_dict(r)
        if d is not None:
            out.append(d)
    return out


def delete_note(
    conn: sqlite3.Connection,
    note_id: Any,
    *,
    config: Optional[Config] = None,
    now: Any = None,
    reason: Optional[str] = None,
) -> bool:
    tz_name = _resolve_tz(config)
    now_s = to_iso(_resolve_now(now, tz_name), tz_name) or now_iso(tz_name)
    return dbmod.delete_user_note(conn, note_id, when=now_s, reason=reason or "用户删除", tz_name=tz_name)


def expire_due_notes(conn: sqlite3.Connection, *, config: Optional[Config] = None, now: Any = None) -> int:
    tz_name = _resolve_tz(config)
    now_s = to_iso(_resolve_now(now, tz_name), tz_name) or now_iso(tz_name)
    return dbmod.expire_user_notes_due(conn, now=now_s, tz_name=tz_name)


# ---------------------------------------------------------------------------
# 行情价格读取（支持 coins 与 extended 跨市场）
# ---------------------------------------------------------------------------

def find_market_price(snapshot: Any, symbol: Any) -> Optional[float]:
    """从行情快照中读取某资产的现价；没有对应数据返回 None（绝不编造）。"""
    if not isinstance(snapshot, Mapping):
        return None
    sym = str(symbol or "").strip().upper()
    if not sym:
        return None
    coins = snapshot.get("coins")
    if isinstance(coins, Mapping) and sym in coins and isinstance(coins.get(sym), Mapping):
        ticker = coins[sym].get("ticker")
        if isinstance(ticker, Mapping):
            try:
                val = float(ticker.get("last"))
                if val > 0:
                    return val
            except (TypeError, ValueError):
                pass
    ext = snapshot.get("extended")
    data = ext.get("data") if isinstance(ext, Mapping) else None
    cross = None
    if isinstance(data, Mapping):
        cross = data.get("cross_market")
    if not isinstance(cross, Mapping) and isinstance(ext, Mapping):
        cross = ext.get("cross_market")
    if not isinstance(cross, Mapping):
        cross = snapshot.get("cross_market")
    if not isinstance(cross, Mapping):
        cross = {}
    mapping: Dict[str, Tuple[str, ...]] = {
        "SPX": ("SPX",),
        "NDX": ("NDX",),
        "GOLD": ("GOLD", "XAU"),
        "XAU": ("GOLD", "XAU"),
        "OIL": ("WTI", "BRENT", "OIL"),
        "WTI": ("WTI", "OIL"),
        "BRENT": ("BRENT", "OIL"),
        "DXY": ("DXY",),
        "US10Y": ("US10Y",),
    }
    for key in mapping.get(sym, (sym,)):
        item = cross.get(key)
        if isinstance(item, Mapping):
            for field in ("price", "last", "value"):
                try:
                    val = float(item.get(field))
                    if val > 0:
                        return val
                except (TypeError, ValueError):
                    continue
    # 兼容直接传 prices 字典的测试/离线快照
    prices = snapshot.get("prices")
    if isinstance(prices, Mapping) and sym in prices:
        try:
            val = float(prices[sym])
            if val > 0:
                return val
        except (TypeError, ValueError):
            pass
    return None


def _fmt_anchor_price(value: Any) -> str:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return str(value)
    if abs(v - round(v)) < 1e-9:
        return f"{int(round(v))}"
    return f"{v:.10g}"


# ---------------------------------------------------------------------------
# 硬规则时效校验
# ---------------------------------------------------------------------------

def check_note_hard_freshness(
    note: Mapping[str, Any],
    *,
    snapshot: Any = None,
    now: Any = None,
    config: Optional[Config] = None,
    deviation_pct: Optional[float] = None,
) -> Dict[str, Any]:
    """硬规则时效校验（零 LLM 成本）：过期 / 价格锚点偏离。

    返回 {fresh, should_expire, reason, checks}；fresh=False 时 should_expire=True 表示
    应标记为 expired（可用于写 last_check_note）。
    """
    tz_name = _resolve_tz(config)
    now_dt = _resolve_now(now, tz_name)
    checks: List[Dict[str, Any]] = []
    expires_raw = note.get("expires_at")
    exp_dt = parse_datetime(expires_raw, tz_name) if expires_raw else None
    if exp_dt is not None and now_dt >= exp_dt:
        return {
            "fresh": False,
            "should_expire": True,
            "reason": f"已超过预计有效期（expires_at={expires_raw}）",
            "checks": checks,
        }
    scope = str(note.get("scope") or "general")
    threshold = deviation_threshold_pct(scope, deviation_pct)
    anchors = note.get("price_anchors") or []
    for anchor in anchors:
        if not isinstance(anchor, Mapping):
            continue
        sym = anchor.get("symbol")
        try:
            anchor_price = float(anchor.get("price"))
        except (TypeError, ValueError):
            continue
        if not sym or anchor_price <= 0:
            continue
        current = find_market_price(snapshot, sym)
        if current is None or current <= 0:
            checks.append({
                "symbol": str(sym), "anchor": anchor_price, "current": None,
                "deviation_pct": None, "ok": True,
                "note": "无对应现价，跳过偏离校验",
            })
            continue
        dev = abs(current - anchor_price) / anchor_price * 100.0
        ok = dev <= threshold
        checks.append({
            "symbol": str(sym), "anchor": anchor_price, "current": current,
            "deviation_pct": round(dev, 2), "ok": ok,
            "threshold_pct": threshold,
        })
        if not ok:
            return {
                "fresh": False,
                "should_expire": True,
                "reason": (
                    f"{str(sym).upper()} 现价偏离锚点 {_fmt_anchor_price(anchor_price)} "
                    f"达 {dev:.1f}%（阈值 {threshold:.1f}%），点位观点已过时"
                ),
                "checks": checks,
            }
    return {"fresh": True, "should_expire": False, "reason": "", "checks": checks}


# ---------------------------------------------------------------------------
# 相关性匹配与 LLM 复核
# ---------------------------------------------------------------------------

_STOP_BIGRAMS = {"的是", "了在", "和与", "我们", "这个", "一个", "但是", "因为", "所以", "就是", "还是", "可以"}


def _post_blob(post: Any) -> str:
    if post is None:
        return ""
    parts: List[str] = []
    keys = ("summary", "format_type", "topic_title", "first_hand_note", "title", "draft_text", "final_text")
    for key in keys:
        if isinstance(post, Mapping):
            val = post.get(key)
        else:
            try:
                val = post[key]
            except (KeyError, IndexError, TypeError):
                val = None
        if val:
            parts.append(str(val))
    return "\n".join(parts)


def _tokenize(text: Any) -> set:
    s = str(text or "")
    tokens = {t.lower() for t in re.findall(r"[A-Za-z]{2,}[0-9]*|\d+(?:\.\d+)?%?", s)}
    cn = re.sub(r"[^\u4e00-\u9fff]", "", s)
    for i in range(max(0, len(cn) - 1)):
        bg = cn[i:i + 2]
        if bg not in _STOP_BIGRAMS:
            tokens.add(bg)
    return tokens


def _note_relevance(note: Mapping[str, Any], post: Any) -> float:
    """观点与帖子的匹配分：标的命中权重最高，其次关键词重合；evergreen 有基础分。"""
    score = 0.0
    scope = str(note.get("scope") or "general")
    note_syms = {str(s).upper() for s in (note.get("symbols") or [])}
    for a in note.get("price_anchors") or []:
        if isinstance(a, Mapping) and a.get("symbol"):
            note_syms.add(str(a.get("symbol")).upper())
    post_text = _post_blob(post)
    post_syms = {s.upper() for s in extract_asset_symbols(post_text)}
    for s in note_syms:
        if s in post_syms:
            score += 5.0
    overlap = _tokenize(post_text) & _tokenize(note.get("text"))
    if overlap:
        score += min(float(len(overlap)), 6.0) * 0.8
    if scope == "evergreen":
        score += 1.5
    return score


def _call_llm_method(fn: Callable[..., Any], prompt: str, system: str, effort: str = "max") -> Any:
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


def _llm_json(llm: Any, prompt: str, system: str, effort: str = "max") -> Any:
    if llm is None:
        raise ValueError("未提供 LLM")
    if hasattr(llm, "generate_json"):
        return _call_llm_method(llm.generate_json, prompt, system, effort)
    res = _call_llm_method(llm.generate_text, prompt, system, effort)
    text = res if isinstance(res, str) else getattr(res, "text", "")
    return extract_json(str(text or ""))


def _llm_cache_hit(meta: Mapping[str, Any], snapshot_ref: str, now_dt: datetime, tz_name: Optional[str] = None) -> Optional[Dict[str, Any]]:
    cached = meta.get("llm_check")
    if not isinstance(cached, Mapping):
        return None
    cached_ref = str(cached.get("snapshot_ref") or "")
    if cached_ref and snapshot_ref and cached_ref == snapshot_ref:
        return dict(cached)
    checked_at = parse_datetime(cached.get("checked_at"), tz_name)
    if checked_at is not None and cached_ref == snapshot_ref:
        try:
            if abs((now_dt - checked_at).total_seconds()) <= 600:
                return dict(cached)
        except Exception:  # noqa: BLE001
            return None
    return None


def _format_note_anchors(note: Mapping[str, Any]) -> str:
    parts: List[str] = []
    for a in note.get("price_anchors") or []:
        if not isinstance(a, Mapping):
            continue
        sym = str(a.get("symbol") or "?")
        parts.append(f"{sym} {_fmt_anchor_price(a.get('price'))}")
    return "；".join(parts) if parts else "无"


def _llm_check_note_freshness(
    conn: sqlite3.Connection,
    note: Mapping[str, Any],
    post: Any,
    snapshot: Any,
    llm: Any,
    *,
    config: Optional[Config] = None,
    now_dt: Optional[datetime] = None,
) -> Dict[str, Any]:
    """LLM 时效复核，返回 {ok, valid, reason, adaptation_hint, cached, error}。"""
    tz_name = _resolve_tz(config)
    now_s = now_dt or _resolve_now(None, tz_name)
    try:
        from .market import format_snapshot_for_prompt
        snapshot_text = format_snapshot_for_prompt(snapshot) if snapshot else "（未获取到行情快照）"
    except Exception:  # noqa: BLE001
        snapshot_text = "（行情快照格式化失败）"
    if len(snapshot_text) > 2200:
        snapshot_text = snapshot_text[:2199] + "…"
    post_theme_parts: List[str] = []
    if post is not None:
        if isinstance(post, Mapping):
            for k in ("summary", "format_type", "topic_title", "post_date", "target_at"):
                if post.get(k):
                    post_theme_parts.append(f"{k}={post.get(k)}")
        else:
            for k in ("summary", "format_type", "topic_title", "post_date", "target_at"):
                try:
                    val = post[k]
                except (KeyError, IndexError, TypeError):
                    val = None
                if val:
                    post_theme_parts.append(f"{k}={val}")
    post_theme = "；".join(post_theme_parts) or "（计划阶段：通用选题参考）"
    target_at = ""
    if post is not None:
        try:
            target_at = str(post["target_at"] or "") if not isinstance(post, Mapping) else str(post.get("target_at") or "")
        except (KeyError, IndexError, TypeError):
            target_at = ""
    snapshot_ref = ""
    if isinstance(snapshot, Mapping):
        snapshot_ref = str(snapshot.get("fetched_at") or "")
    meta = note.get("meta") if isinstance(note.get("meta"), Mapping) else {}
    cached = _llm_cache_hit(meta, snapshot_ref, now_s, tz_name)
    if cached is not None:
        return {
            "ok": True,
            "valid": bool(cached.get("valid")),
            "reason": str(cached.get("reason") or ""),
            "adaptation_hint": str(cached.get("adaptation_hint") or ""),
            "cached": True,
            "error": None,
        }
    prompt = prompts_loader.render_prompt(
        "user_note_freshness_user",
        {
            "now_local": now_s.strftime("%Y-%m-%d %H:%M:%S %Z") if now_s.tzinfo is not None else str(now_s),
            "target_at": target_at or "未定",
            "post_theme": post_theme,
            "snapshot_text": snapshot_text,
            "note_text": str(note.get("text") or ""),
            "note_created_at": str(note.get("created_at") or ""),
            "note_scope": f"{note.get('scope_label') or note.get('scope')}（{note.get('scope')}）",
            "note_expires_at": str(note.get("expires_at") or ""),
            "note_anchors": _format_note_anchors(note),
        },
        config=config,
    )
    try:
        system = prompts_loader.load_prompt("user_note_freshness_system", config)
        raw = _llm_json(llm, prompt, system, "max")
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "valid": None, "reason": "", "adaptation_hint": "", "cached": False,
                "error": f"{type(e).__name__}: {e}"}
    if not isinstance(raw, Mapping) or "valid" not in raw:
        return {"ok": False, "valid": None, "reason": "", "adaptation_hint": "", "cached": False,
                "error": "LLM 返回缺少 valid 字段"}
    v_raw = raw.get("valid")
    if isinstance(v_raw, bool):
        valid = v_raw
    elif isinstance(v_raw, (int, float)):
        valid = bool(v_raw)
    else:
        s = str(v_raw).strip().lower()
        if s in ("true", "1", "yes", "valid", "有效", "是"):
            valid = True
        elif s in ("false", "0", "no", "invalid", "已过期", "过期", "否"):
            valid = False
        else:
            return {"ok": False, "valid": None, "reason": "", "adaptation_hint": "", "cached": False,
                    "error": f"LLM valid 字段无法解析：{v_raw!r}"}
    reason = str(raw.get("reason") or "").strip()[:300]
    hint = str(raw.get("adaptation_hint") or raw.get("hint") or "").strip()[:300]
    # 写入 meta 缓存，避免同一份快照在 outline/draft/review/rewrite 反复调用 LLM
    try:
        dbmod.update_user_note(
            conn,
            note.get("id"),
            meta_json={
                "llm_check": {
                    "snapshot_ref": snapshot_ref,
                    "checked_at": to_iso(now_s, tz_name) or now_s.isoformat(timespec="seconds"),
                    "valid": valid,
                    "reason": reason,
                    "adaptation_hint": hint,
                }
            },
        )
    except Exception:  # noqa: BLE001
        pass
    return {"ok": True, "valid": valid, "reason": reason, "adaptation_hint": hint,
            "cached": False, "error": None}


# ---------------------------------------------------------------------------
# 预留 / 防重复消费
# ---------------------------------------------------------------------------

def _parse_meta(row: Any) -> Dict[str, Any]:
    if row is None:
        return {}
    try:
        raw = row["meta_json"] if not isinstance(row, Mapping) else row.get("meta_json")
    except (KeyError, IndexError, TypeError):
        raw = None
    if isinstance(raw, dict):
        return dict(raw)
    try:
        val = json.loads(raw) if raw else {}
        return val if isinstance(val, dict) else {}
    except (ValueError, TypeError):
        return {}


def _reservation_active(conn: sqlite3.Connection, reserved_post_id: Any, reserved_at: Any, now_dt: datetime) -> bool:
    try:
        rp = int(reserved_post_id)
    except (TypeError, ValueError):
        return False
    row = conn.execute("SELECT status FROM posts WHERE id = ?", (rp,)).fetchone()
    if row is None:
        return False
    if str(row["status"] or "") not in ACTIVE_PIPELINE_STATUSES:
        return False
    rat = parse_datetime(reserved_at) if reserved_at else None
    if rat is not None:
        try:
            if (now_dt - rat).total_seconds() > RESERVATION_TTL_HOURS * 3600:
                return False
        except Exception:  # noqa: BLE001
            return False
    return True


def _reserve_note(conn: sqlite3.Connection, note_id: Any, post_id: int, now_s: str) -> None:
    try:
        dbmod.update_user_note(
            conn,
            note_id,
            meta_json={"reserved_post_id": int(post_id), "reserved_at": now_s},
        )
    except Exception:  # noqa: BLE001
        pass


def record_note_ids_for_post(conn: sqlite3.Connection, post_id: Any, note_ids: Iterable[Any]) -> List[int]:
    """把本篇引用的 note id 合并写入 posts.user_note_ids_json（去重保序）。"""
    try:
        pid = int(post_id)
    except (TypeError, ValueError):
        return []
    row = conn.execute("SELECT user_note_ids_json FROM posts WHERE id = ?", (pid,)).fetchone()
    if row is None:
        return []
    existing: List[int] = []
    raw = row["user_note_ids_json"] if not isinstance(row, Mapping) else row.get("user_note_ids_json")
    try:
        parsed = json.loads(raw) if raw else []
        if isinstance(parsed, list):
            existing = [int(x) for x in parsed if str(x).isdigit()]
    except (ValueError, TypeError):
        existing = []
    for nid in note_ids or []:
        try:
            n_int = int(nid)
        except (TypeError, ValueError):
            continue
        if n_int not in existing:
            existing.append(n_int)
    conn.execute(
        "UPDATE posts SET user_note_ids_json = ? WHERE id = ?",
        (json.dumps(existing, ensure_ascii=False), pid),
    )
    conn.commit()
    return existing


def note_ids_for_post(post: Any) -> List[int]:
    """读取帖子已记录的 user_note_ids_json。"""
    if post is None:
        return []
    raw: Any = None
    if isinstance(post, Mapping):
        raw = post.get("user_note_ids_json")
    else:
        try:
            raw = post["user_note_ids_json"]
        except (KeyError, IndexError, TypeError):
            raw = None
    if not raw:
        return []
    if isinstance(raw, list):
        parsed = raw
    else:
        try:
            parsed = json.loads(str(raw))
        except (ValueError, TypeError):
            return []
    if not isinstance(parsed, list):
        return []
    out: List[int] = []
    for x in parsed:
        try:
            out.append(int(x))
        except (TypeError, ValueError):
            continue
    return out


def mark_notes_used(
    conn: sqlite3.Connection,
    note_ids: Iterable[Any],
    post_id: Any,
    *,
    config: Optional[Config] = None,
    now: Any = None,
) -> List[int]:
    """把一组观点标 used + used_post_id + used_at（幂等），返回成功标记的 id。"""
    tz_name = _resolve_tz(config)
    now_s = to_iso(_resolve_now(now, tz_name), tz_name) or now_iso(tz_name)
    marked: List[int] = []
    for nid in note_ids or []:
        try:
            ok = dbmod.mark_user_note_used(conn, nid, post_id, now=now_s, tz_name=tz_name)
        except Exception:  # noqa: BLE001
            ok = False
        if ok:
            try:
                marked.append(int(nid))
            except (TypeError, ValueError):
                pass
    return marked


def mark_post_notes_used(
    conn: sqlite3.Connection,
    post_id: Any,
    *,
    config: Optional[Config] = None,
    now: Any = None,
) -> List[int]:
    """帖子进入 ready / published 后标记其引用的观点为 used。

    优先读 posts.user_note_ids_json；若为空则兜底扫描 meta.reserved_post_id 指向本篇的 active 观点。
    """
    try:
        pid = int(post_id)
    except (TypeError, ValueError):
        return []
    row = conn.execute("SELECT * FROM posts WHERE id = ?", (pid,)).fetchone()
    ids = note_ids_for_post(row)
    if not ids:
        tz_name = _resolve_tz(config)
        now_dt = _resolve_now(now, tz_name)
        for nrow in dbmod.list_user_notes(conn, statuses=("active",), limit=200):
            meta = _parse_meta(nrow)
            rp = meta.get("reserved_post_id")
            try:
                if rp is not None and int(rp) == pid:
                    ids.append(int(nrow["id"]))
            except (TypeError, ValueError):
                continue
    if not ids:
        return []
    return mark_notes_used(conn, ids, pid, config=config, now=now)


def release_notes_for_post(
    conn: sqlite3.Connection,
    post_id: Any,
    *,
    config: Optional[Config] = None,
    now: Any = None,
    reopen_used: bool = False,
) -> int:
    """释放某篇帖子对观点的预留（draft 失败 / 跳过 / 重置时调用，不消费观点）。

    reopen_used=True 时把已 used 且 used_post_id=本篇 的观点恢复为 active。
    """
    try:
        pid = int(post_id)
    except (TypeError, ValueError):
        return 0
    tz_name = _resolve_tz(config)
    now_s = to_iso(_resolve_now(now, tz_name), tz_name) or now_iso(tz_name)
    changed = 0
    rows = conn.execute("SELECT id, status, used_post_id, meta_json FROM user_notes").fetchall()
    for row in rows:
        meta = _parse_meta(row)
        rp = meta.get("reserved_post_id")
        reserved_here = False
        try:
            reserved_here = rp is not None and int(rp) == pid
        except (TypeError, ValueError):
            reserved_here = False
        if reserved_here:
            new_meta = dict(meta)
            new_meta.pop("reserved_post_id", None)
            new_meta.pop("reserved_at", None)
            dbmod.update_user_note(conn, row["id"], meta_json=json.dumps(new_meta, ensure_ascii=False))
            changed += 1
        if reopen_used and str(row["status"] or "") == "used":
            try:
                used_here = row["used_post_id"] is not None and int(row["used_post_id"]) == pid
            except (TypeError, ValueError):
                used_here = False
            if used_here:
                dbmod.set_user_note_status(
                    conn, row["id"], "active",
                    check_note="帖子重置为计划中，观点已恢复可用",
                    checked_at=now_s, clear_used=True, tz_name=tz_name,
                )
                changed += 1
    return changed


# ---------------------------------------------------------------------------
# 主入口：选择可用于某篇帖子的 fresh notes（硬规则 + LLM 双层校验）
# ---------------------------------------------------------------------------

def select_fresh_notes_for_post(
    conn: sqlite3.Connection,
    post: Any = None,
    *,
    snapshot: Any = None,
    llm: Any = None,
    config: Optional[Config] = None,
    now: Any = None,
    max_notes: int = 2,
    post_id: Optional[Any] = None,
    use_llm: bool = True,
    plan_mode: bool = False,
    mark_expired: bool = True,
    reserve: bool = True,
    deviation_pct: Optional[float] = None,
) -> Dict[str, Any]:
    """为帖子挑选 freshest 且相关的个人观点。

    双层校验：
    1. 硬规则（过期 / 价格锚点偏离）失败 → 标 expired 并排除；
    2. LLM 复核（仅当注入 llm 且 use_llm=True）失败 → 标 expired 并排除。

    返回 {notes, expired, skipped, checked, llm_checked, llm_rejected, warnings}。
    """
    tz_name = _resolve_tz(config)
    now_dt = _resolve_now(now, tz_name)
    now_s = to_iso(now_dt, tz_name) or now_iso(tz_name)
    try:
        max_n = max(1, int(max_notes))
    except (TypeError, ValueError):
        max_n = 2
    if post_id is None and post is not None:
        try:
            post_id = post["id"] if not isinstance(post, Mapping) else post.get("id")
        except (KeyError, IndexError, TypeError):
            post_id = None
    try:
        pid_int = int(post_id) if post_id is not None else None
    except (TypeError, ValueError):
        pid_int = None

    result: Dict[str, Any] = {
        "notes": [],
        "expired": [],
        "skipped": [],
        "checked": 0,
        "llm_checked": 0,
        "llm_rejected": [],
        "warnings": [],
    }
    rows = dbmod.list_user_notes(conn, statuses=("active",), limit=200)
    if not rows:
        return result

    candidates: List[Tuple[float, Dict[str, Any], str]] = []
    for row in rows:
        result["checked"] += 1
        note = note_row_to_dict(row)
        if note is None:
            continue
        nid = int(note["id"])
        hard = check_note_hard_freshness(
            note, snapshot=snapshot, now=now_dt, config=config, deviation_pct=deviation_pct,
        )
        if not hard.get("fresh"):
            reason = str(hard.get("reason") or "时效校验未通过")
            if mark_expired and hard.get("should_expire"):
                dbmod.set_user_note_status(
                    conn, nid, "expired", check_note=reason, checked_at=now_s, tz_name=tz_name,
                )
            result["expired"].append({"id": nid, "reason": reason})
            continue
        # 防重复消费：已预留给别的活跃帖子则跳过（计划阶段也只拿未被占用的观点）
        meta = note.get("meta") or {}
        reserved_pid = meta.get("reserved_post_id")
        if reserved_pid not in (None, ""):
            try:
                same_post = pid_int is not None and int(reserved_pid) == pid_int
            except (TypeError, ValueError):
                same_post = False
            if not same_post and _reservation_active(conn, reserved_pid, meta.get("reserved_at"), now_dt):
                result["skipped"].append({
                    "id": nid,
                    "reason": f"已预留给帖子 #{reserved_pid}，避免同一观点在多篇重复使用",
                })
                continue
        if plan_mode or post is None:
            score = _SCOPE_PRIORITY.get(str(note.get("scope") or "general"), 1.0)
            eligible = True
        else:
            score = _note_relevance(note, post)
            eligible = score > 0 or str(note.get("scope") or "") == "evergreen"
        if not eligible:
            result["skipped"].append({"id": nid, "reason": "与本篇主题/标的无关"})
            continue
        hard_reason = "通过硬规则校验"
        checks = hard.get("checks") or []
        if checks:
            notes_txt = []
            for c in checks:
                if c.get("current") is None:
                    notes_txt.append(f"{c.get('symbol')} 无现价跳过偏离校验")
                else:
                    notes_txt.append(
                        f"{c.get('symbol')} 偏离 {c.get('deviation_pct')}%（阈值 {c.get('threshold_pct', '')}%）"
                    )
            hard_reason += "；" + "；".join(notes_txt)
        candidates.append((score, note, hard_reason))

    if not candidates:
        return result

    # 计划阶段只看硬规则（不消费、不逐条调 LLM）
    candidates.sort(key=lambda x: (-x[0], -int(x[1].get("id") or 0)))
    selected: List[Dict[str, Any]] = []
    for score, note, hard_reason in candidates:
        if len(selected) >= max_n:
            result["skipped"].append({"id": note.get("id"), "reason": f"超过本篇最多引用 {max_n} 条"})
            continue
        nid = int(note["id"])
        adaptation_hint = ""
        llm_reason = ""
        check_reason = hard_reason
        if use_llm and llm is not None and not plan_mode:
            llm_res = _llm_check_note_freshness(
                conn, note, post, snapshot, llm, config=config, now_dt=now_dt,
            )
            if llm_res.get("ok"):
                result["llm_checked"] += 1
                llm_reason = str(llm_res.get("reason") or "")
                adaptation_hint = str(llm_res.get("adaptation_hint") or "")
                if not llm_res.get("valid"):
                    reason = f"LLM 时效复核判定已过期：{llm_reason or '观点不再适用当前行情'}"
                    if mark_expired:
                        dbmod.set_user_note_status(
                            conn, nid, "expired", check_note=reason, checked_at=now_s, tz_name=tz_name,
                        )
                    result["expired"].append({"id": nid, "reason": reason})
                    result["llm_rejected"].append({"id": nid, "reason": reason})
                    continue
                check_reason = (hard_reason + "；LLM 复核有效" + (f"：{llm_reason}" if llm_reason else ""))
            else:
                # LLM 不可用/解析失败：硬规则已通过，降级使用并记录 warning
                result["warnings"].append(
                    f"note#{nid} LLM 时效复核失败，已按硬规则放行：{llm_res.get('error')}"
                )
        if pid_int is not None and reserve and not plan_mode:
            _reserve_note(conn, nid, pid_int, now_s)
        try:
            dbmod.update_user_note(
                conn, nid, last_check_at=now_s, last_check_note=check_reason[:300],
            )
        except Exception:  # noqa: BLE001
            pass
        out_note = dict(note)
        out_note["match_score"] = round(float(score), 2)
        out_note["adaptation_hint"] = adaptation_hint
        out_note["llm_reason"] = llm_reason
        out_note["check_reason"] = check_reason
        selected.append(out_note)
    result["notes"] = selected
    return result


def select_fresh_notes_for_plan(
    conn: sqlite3.Connection,
    *,
    snapshot: Any = None,
    config: Optional[Config] = None,
    now: Any = None,
    limit: int = 4,
) -> Dict[str, Any]:
    """plan_day 用：只做硬规则核验（不消费、不调 LLM），返回可作为选题灵感的新鲜观点。"""
    return select_fresh_notes_for_post(
        conn, None, snapshot=snapshot, llm=None, config=config, now=now,
        max_notes=limit, plan_mode=True, use_llm=False, reserve=False,
    )


# ---------------------------------------------------------------------------
# 提示词文本
# ---------------------------------------------------------------------------

def format_user_notes_block(notes: Optional[Sequence[Mapping[str, Any]]]) -> str:
    """把选中的个人观点格式化为 prompt 片段；为空返回「无」。"""
    items = [n for n in (notes or []) if isinstance(n, Mapping)]
    if not items:
        return "无"
    lines: List[str] = [NOTE_BLOCK_HEADER]
    for n in items:
        nid = n.get("id")
        scope = str(n.get("scope") or "general")
        scope_cn = str(n.get("scope_label") or SCOPE_LABELS.get(scope, scope))
        syms = ",".join(str(s) for s in (n.get("symbols") or [])) or "未指定"
        created = str(n.get("created_at") or "")[:16]
        expires = str(n.get("expires_at") or "")[:16]
        text = re.sub(r"\s+", " ", str(n.get("text") or "")).strip()
        if len(text) > 240:
            text = text[:239] + "…"
        extra_bits: List[str] = []
        anchors = n.get("price_anchors") or []
        if anchors:
            anchor_txt = "、".join(
                f"{a.get('symbol') or '?'} {_fmt_anchor_price(a.get('price'))}"
                for a in anchors if isinstance(a, Mapping)
            )
            if anchor_txt:
                extra_bits.append("点位锚点=" + anchor_txt)
        if n.get("adaptation_hint"):
            extra_bits.append("时效适配提示=" + str(n.get("adaptation_hint")))
        elif n.get("llm_reason"):
            extra_bits.append("时效复核=" + str(n.get("llm_reason")))
        lines.append(
            f"- [note#{nid}｜类别={scope_cn}({scope})｜标的={syms}｜录入={created}｜到期={expires}] "
            f"原文：「{text}」"
            + ("｜" + "；".join(extra_bits) if extra_bits else "")
        )
    return "\n".join(lines)


__all__ = [
    "SCOPE_LABELS",
    "DEFAULT_TTL_HOURS",
    "TTL_ENV_KEYS",
    "DEFAULT_DEVIATION_PCT",
    "NOTE_BLOCK_HEADER",
    "ttl_hours_for_scope",
    "deviation_threshold_pct",
    "extract_price_anchors",
    "classify_note",
    "note_row_to_dict",
    "add_note",
    "get_note",
    "list_notes",
    "delete_note",
    "expire_due_notes",
    "find_market_price",
    "check_note_hard_freshness",
    "select_fresh_notes_for_post",
    "select_fresh_notes_for_plan",
    "format_user_notes_block",
    "record_note_ids_for_post",
    "note_ids_for_post",
    "mark_notes_used",
    "mark_post_notes_used",
    "release_notes_for_post",
]
