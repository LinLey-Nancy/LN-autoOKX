# -*- coding: utf-8 -*-
"""预测卡半自动辅助（只读、安全）。

- ``scan_local_prediction_cards(drafts_dir, now=...)``：扫描 ``drafts/plugin_prediction_*.json``，
  做格式 / 有效期校验，整理可用候选（``prediction_event_id``、标题、截止时间、选项摘要、
  是否过期 / 即将到期），供 ``plan_day`` 与 TG ``/cards`` 只读查看。
- ``discover_okx_prediction_events_readonly(...)``：可选尝试 OKX 匿名只读接口发现活跃活动；
  任何失败/不可用都安全跳过（不伪造、不碰登录态写接口）。
- ``list_available_cards(config, ...)`` / ``format_cards_text(result)`` /
  ``cards_block_for_plan(result)`` / ``validate_prediction_event_id(...)``。

纯标准库，不发起任何写请求；默认只读本地文件。
"""

from __future__ import annotations

import json
import os
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .config import Config, get_tz, now_iso, parse_datetime, to_iso

PREDICTION_FILE_GLOB = "plugin_prediction_*.json"
DEFAULT_EXPIRING_SOON_HOURS = 48.0

# 可选的 OKX 匿名只读候选端点（不强依赖；不可用就安全跳过）
_DEFAULT_REMOTE_ENDPOINTS: Tuple[str, ...] = ()

_CARD_STATUS_USABLE = ("active", "open", "ongoing", "live")


def _to_float(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    s = str(value).strip().replace(",", "")
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _parse_datetime_any(value: Any, tz_name: Optional[str] = None) -> Optional[datetime]:
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        return parse_datetime(value, tz_name)
    s = str(value).strip()
    if s.isdigit():
        try:
            return parse_datetime(int(s), tz_name)
        except (ValueError, TypeError):
            pass
    return parse_datetime(s, tz_name)


def _parse_probability_pct(value: Any) -> Optional[float]:
    v = _to_float(value)
    if v is None:
        return None
    # OKX 预测卡概率通常是万分之一为单位的整数（400=4%，5700=57%）
    if v > 100:
        v = v / 100.0
    if v < 0:
        return None
    return round(min(100.0, v), 1)


def _extract_card_item(item: Any, *, file_path: str, now_dt: datetime, soon_hours: float) -> Dict[str, Any]:
    """解析单个 plugin 列表里的 prediction 卡片项。"""
    card: Dict[str, Any] = {
        "prediction_event_id": "",
        "title": "",
        "title_en": "",
        "card_status": "",
        "category": "",
        "card_sub_type": "",
        "end_time": None,
        "end_ts_ms": None,
        "expired": False,
        "expiring_soon": False,
        "remaining_hours": None,
        "markets": [],
        "options_summary": "",
        "total_volume": None,
        "deep_link": "",
        "file": file_path,
        "usable": False,
        "reason": "",
        "error": None,
    }
    if not isinstance(item, Mapping):
        card["error"] = "卡片项不是对象"
        card["reason"] = card["error"]
        return card
    card_type = str(item.get("type") or "").strip().lower()
    if card_type and card_type != "prediction":
        card["error"] = f"插件类型不是 prediction：{card_type}"
        card["reason"] = card["error"]
        return card
    meta_raw = item.get("metaData")
    meta: Dict[str, Any] = {}
    if isinstance(meta_raw, Mapping):
        meta = dict(meta_raw)
    elif isinstance(meta_raw, str) and meta_raw.strip():
        try:
            parsed = json.loads(meta_raw)
            if isinstance(parsed, dict):
                meta = parsed
            else:
                card["error"] = "metaData 解析后不是对象"
        except (ValueError, TypeError) as e:
            card["error"] = f"metaData 不是合法 JSON：{e}"
    else:
        card["error"] = "缺少 metaData"
    if card["error"]:
        card["reason"] = card["error"]
        return card
    info = meta.get("eventInfo")
    if not isinstance(info, Mapping):
        card["error"] = "metaData 缺少 eventInfo"
        card["reason"] = card["error"]
        return card
    event_id = info.get("eventId") or meta.get("eventId") or ""
    if event_id in (None, ""):
        card["error"] = "缺少 eventInfo.eventId"
        card["reason"] = card["error"]
        return card
    card["prediction_event_id"] = str(event_id).strip()
    card["title"] = str(info.get("eventTitle") or "").strip()
    card["title_en"] = str(meta.get("enTitle") or info.get("enTitle") or "").strip()
    if not card["title"]:
        card["title"] = card["title_en"]
    card["card_status"] = str(info.get("cardStatus") or meta.get("cardStatus") or "").strip()
    card["category"] = str(info.get("category") or "").strip()
    card["card_sub_type"] = str(meta.get("cardSubType") or "").strip()
    card["deep_link"] = str(item.get("deepLink") or meta.get("deepLink") or "").strip()
    vol = _to_float(info.get("totalVolume") or meta.get("totalVolume"))
    card["total_volume"] = vol

    end_raw = info.get("tradingEndTime") or meta.get("tradingEndTime")
    end_dt = _parse_datetime_any(end_raw)
    if end_dt is None:
        card["error"] = "缺少或无法解析 tradingEndTime"
        card["reason"] = card["error"]
        return card
    card["end_ts_ms"] = int(end_dt.timestamp() * 1000)
    card["end_time"] = to_iso(end_dt) or end_dt.isoformat(timespec="seconds")
    try:
        remaining_h = (end_dt - now_dt).total_seconds() / 3600.0
    except Exception:  # noqa: BLE001
        remaining_h = None
    card["remaining_hours"] = round(remaining_h, 1) if remaining_h is not None else None
    status_lower = card["card_status"].lower()
    is_expired = (remaining_h is not None and remaining_h <= 0) or (
        bool(status_lower) and status_lower not in _CARD_STATUS_USABLE and status_lower in ("ended", "resolved", "closed", "expired", "settled")
    )
    card["expired"] = bool(is_expired)
    card["expiring_soon"] = bool((not is_expired) and remaining_h is not None and 0 < remaining_h <= soon_hours)

    markets_raw = info.get("markets")
    markets: List[Dict[str, Any]] = []
    if isinstance(markets_raw, list):
        for m in markets_raw[:6]:
            if not isinstance(m, Mapping):
                continue
            m_title = str(m.get("marketTitle") or m.get("shortQuestion") or m.get("title") or "").strip()
            prob = _parse_probability_pct(m.get("probability"))
            if not m_title and prob is None:
                continue
            markets.append({
                "market_id": str(m.get("marketId") or ""),
                "title": m_title,
                "probability_pct": prob,
                "card_status": str(m.get("cardStatus") or ""),
            })
    card["markets"] = markets
    card["options_summary"] = " / ".join(
        f"{m['title']} {m['probability_pct']:.0f}%" if m.get("probability_pct") is not None else m["title"]
        for m in markets[:4]
    )
    card["title"] = card["title"] or f"预测活动 {card['prediction_event_id']}"
    if card["expired"]:
        card["usable"] = False
        card["reason"] = "已过截止时间或活动已结束"
    elif status_lower and status_lower not in _CARD_STATUS_USABLE:
        card["usable"] = False
        card["reason"] = f"卡片状态不可用：{card['card_status']}"
    else:
        card["usable"] = True
        card["reason"] = ""
    return card


def scan_local_prediction_cards(
    drafts_dir: Any,
    *,
    now: Any = None,
    soon_hours: float = DEFAULT_EXPIRING_SOON_HOURS,
    tz_name: Optional[str] = None,
) -> Dict[str, Any]:
    """扫描本地 ``drafts/plugin_prediction_*.json`` 并返回 {cards, errors, drafts_dir, scanned}。"""
    base = Path(str(drafts_dir)) if drafts_dir not in (None, "") else None
    now_dt = parse_datetime(now, tz_name) if now is not None else None
    if now_dt is None:
        now_dt = datetime.now(get_tz(tz_name))
    try:
        soon = float(soon_hours) if float(soon_hours) >= 0 else DEFAULT_EXPIRING_SOON_HOURS
    except (TypeError, ValueError):
        soon = DEFAULT_EXPIRING_SOON_HOURS
    result: Dict[str, Any] = {
        "drafts_dir": str(base) if base is not None else "",
        "scanned": 0,
        "cards": [],
        "errors": [],
        "generated_at": to_iso(now_dt, tz_name) or now_iso(tz_name),
    }
    if base is None or not base.is_dir():
        return result
    files = sorted(base.glob(PREDICTION_FILE_GLOB))
    result["scanned"] = len(files)
    for path in files:
        try:
            text = path.read_text(encoding="utf-8-sig")
            data = json.loads(text)
        except Exception as e:  # noqa: BLE001
            result["errors"].append({"file": str(path.name), "error": f"读取/解析失败：{type(e).__name__}: {e}"})
            continue
        items = data if isinstance(data, list) else [data]
        if not items:
            result["errors"].append({"file": str(path.name), "error": "文件为空数组"})
            continue
        for item in items:
            card = _extract_card_item(item, file_path=str(path.name), now_dt=now_dt, soon_hours=soon)
            result["cards"].append(card)
            if card.get("error"):
                result["errors"].append({"file": str(path.name), "error": str(card["error"])})
    # 排序：可用（即将到期优先）→ 已过期 → 无效
    def _sort_key(c: Mapping[str, Any]) -> Tuple[int, float, str]:
        if c.get("usable"):
            layer = 0
            remain = float(c.get("remaining_hours") if c.get("remaining_hours") is not None else 1e9)
        elif c.get("expired"):
            layer = 1
            remain = float(c.get("remaining_hours") if c.get("remaining_hours") is not None else 0)
        else:
            layer = 2
            remain = 0.0
        return (layer, remain, str(c.get("prediction_event_id") or ""))

    result["cards"].sort(key=_sort_key)
    usable = [c for c in result["cards"] if c.get("usable")]
    result["usable_count"] = len(usable)
    result["expiring_soon_count"] = sum(1 for c in usable if c.get("expiring_soon"))
    result["expired_count"] = sum(1 for c in result["cards"] if c.get("expired"))
    return result


def _http_get_json(config: Optional[Config], url: str, timeout: float) -> Any:
    """只读 GET JSON（代理与 market 模块一致）；失败抛异常由调用方安全跳过。"""
    from .market import _http_get_json_any
    return _http_get_json_any(config, url, timeout=timeout)


def discover_okx_prediction_events_readonly(
    config: Optional[Config] = None,
    *,
    http_getter: Optional[Callable[[str, float], Any]] = None,
    timeout: float = 5.0,
    limit: int = 12,
    now: Any = None,
) -> Dict[str, Any]:
    """可选：尝试 OKX 匿名只读接口发现活跃预测活动。

    默认不主动猜测端点（``_DEFAULT_REMOTE_ENDPOINTS`` 为空，可用环境变量
    ``OKX_PREDICTION_EVENTS_URL`` 提供已验证的公开只读地址）。任何失败/非 JSON/无权限
    都返回 ``status='unavailable'``，绝不伪造数据、不触碰登录态写接口。
    """
    result: Dict[str, Any] = {
        "status": "unavailable",
        "provider": "okx_public_readonly",
        "cards": [],
        "errors": [],
    }
    endpoints: List[str] = []
    env_url = str(os.environ.get("OKX_PREDICTION_EVENTS_URL") or "").strip()
    if env_url:
        endpoints.append(env_url)
    endpoints.extend(_DEFAULT_REMOTE_ENDPOINTS)
    if not endpoints:
        result["errors"].append("未配置可用的 OKX 匿名只读预测活动端点，已安全跳过")
        return result
    getter = http_getter or (lambda url, t: _http_get_json(config, url, t))
    tz_name = getattr(config, "tz", None) if config is not None else None
    now_dt = parse_datetime(now, tz_name) if now is not None else datetime.now(get_tz(tz_name))
    for url in endpoints:
        try:
            raw = getter(url, timeout)
        except Exception as e:  # noqa: BLE001
            result["errors"].append(f"{url.split('?', 1)[0]}: {type(e).__name__}: {e}")
            continue
        events = None
        if isinstance(raw, Mapping):
            for key in ("events", "list", "data", "items"):
                val = raw.get(key)
                if isinstance(val, list):
                    events = val
                    break
                if isinstance(val, Mapping):
                    for sub in ("events", "list", "items"):
                        if isinstance(val.get(sub), list):
                            events = val.get(sub)
                            break
                if events is not None:
                    break
        elif isinstance(raw, list):
            events = raw
        if not isinstance(events, list):
            result["errors"].append(f"{url.split('?', 1)[0]}: 返回结构无法识别")
            continue
        cards: List[Dict[str, Any]] = []
        for ev in events[: max(1, int(limit))]:
            if not isinstance(ev, Mapping):
                continue
            eid = ev.get("eventId") or ev.get("id")
            if eid in (None, ""):
                continue
            end_raw = ev.get("tradingEndTime") or ev.get("endTime") or ev.get("end_time")
            end_dt = _parse_datetime_any(end_raw, tz_name)
            expired = bool(end_dt is not None and end_dt <= now_dt)
            status = str(ev.get("cardStatus") or ev.get("status") or "active")
            usable = (not expired) and status.lower() in _CARD_STATUS_USABLE
            remaining = round((end_dt - now_dt).total_seconds() / 3600.0, 1) if end_dt is not None else None
            cards.append({
                "prediction_event_id": str(eid).strip(),
                "title": str(ev.get("eventTitle") or ev.get("title") or f"预测活动 {eid}").strip(),
                "title_en": str(ev.get("enTitle") or "").strip(),
                "card_status": status,
                "category": str(ev.get("category") or ""),
                "card_sub_type": str(ev.get("cardSubType") or ""),
                "end_time": to_iso(end_dt, tz_name) if end_dt is not None else None,
                "end_ts_ms": int(end_dt.timestamp() * 1000) if end_dt is not None else None,
                "expired": expired,
                "expiring_soon": bool(usable and remaining is not None and 0 < remaining <= DEFAULT_EXPIRING_SOON_HOURS),
                "remaining_hours": remaining,
                "markets": [],
                "options_summary": "",
                "total_volume": _to_float(ev.get("totalVolume")),
                "deep_link": str(ev.get("deepLink") or ""),
                "file": "remote",
                "usable": usable,
                "reason": "" if usable else ("已过期" if expired else f"状态不可用：{status}"),
                "error": None,
                "source": "okx_remote",
            })
        if cards:
            result.update({
                "status": "ok",
                "cards": cards,
                "errors": result["errors"],
            })
            return result
        result["errors"].append(f"{url.split('?', 1)[0]}: 未解析到有效活动")
    return result


def list_available_cards(
    config: Optional[Config] = None,
    *,
    drafts_dir: Any = None,
    now: Any = None,
    include_remote: bool = False,
    soon_hours: float = DEFAULT_EXPIRING_SOON_HOURS,
    http_getter: Optional[Callable[[str, float], Any]] = None,
) -> Dict[str, Any]:
    """合并本地预测卡（+ 可选只读远端发现）供 /cards 与 plan_day 查看。"""
    tz_name = getattr(config, "tz", None) if config is not None else None
    root = getattr(config, "root_dir", None) if config is not None else None
    base = drafts_dir if drafts_dir not in (None, "") else (Path(root) / "drafts" if root else None)
    local = scan_local_prediction_cards(base, now=now, soon_hours=soon_hours, tz_name=tz_name)
    out: Dict[str, Any] = {
        "generated_at": local.get("generated_at"),
        "drafts_dir": local.get("drafts_dir"),
        "scanned": local.get("scanned", 0),
        "cards": list(local.get("cards") or []),
        "errors": list(local.get("errors") or []),
        "remote": None,
    }
    if include_remote:
        remote = discover_okx_prediction_events_readonly(
            config, http_getter=http_getter, now=now,
        )
        out["remote"] = remote
        seen_ids = {str(c.get("prediction_event_id")) for c in out["cards"]}
        for c in remote.get("cards") or []:
            if str(c.get("prediction_event_id")) not in seen_ids:
                c2 = dict(c)
                c2.setdefault("source", "okx_remote")
                out["cards"].append(c2)
                seen_ids.add(str(c2.get("prediction_event_id")))
        out["errors"].extend(remote.get("errors") or [])
    usable = [c for c in out["cards"] if c.get("usable")]
    out["usable_count"] = len(usable)
    out["expiring_soon_count"] = sum(1 for c in out["cards"] if c.get("expiring_soon"))
    out["expired_count"] = sum(1 for c in out["cards"] if c.get("expired"))
    return out


def validate_prediction_event_id(
    event_id: Any,
    listing: Optional[Mapping[str, Any]] = None,
    *,
    config: Optional[Config] = None,
    now: Any = None,
) -> Optional[Dict[str, Any]]:
    """校验 eventId 是否对应一张可用预测卡；可用返回卡片 dict，否则 None。"""
    eid = str(event_id or "").strip()
    if not eid:
        return None
    if listing is None:
        listing = list_available_cards(config, now=now)
    for c in listing.get("cards") or []:
        if isinstance(c, Mapping) and str(c.get("prediction_event_id") or "") == eid and c.get("usable"):
            return dict(c)
    return None


def cards_block_for_plan(listing: Mapping[str, Any]) -> str:
    """plan_day prompt 用：列出可用预测卡候选（只读，可能为空）。"""
    cards = [c for c in (listing.get("cards") or []) if isinstance(c, Mapping) and c.get("usable")]
    if not cards:
        return "（暂无可用预测卡；不要填 prediction_event_id，留空字符串）"
    lines: List[str] = []
    for c in cards[:8]:
        remain = c.get("remaining_hours")
        remain_txt = f"，剩 {remain:.1f} 小时" if isinstance(remain, (int, float)) else ""
        warn = "（即将截止，慎用）" if c.get("expiring_soon") else ""
        opts = str(c.get("options_summary") or "").strip()
        lines.append(
            f"- eventId={c.get('prediction_event_id')}｜{str(c.get('title') or '')[:60]}"
            f"｜截止 {str(c.get('end_time') or '未知')[:16]}{remain_txt}{warn}"
            + (f"｜选项：{opts[:100]}" if opts else "")
        )
    return "\n".join(lines)


def format_cards_text(listing: Mapping[str, Any], *, max_items: int = 12) -> str:
    """把候选列表格式化成手机端紧凑可读文本（TG / CLI 共用）。"""
    cards = [c for c in (listing.get("cards") or []) if isinstance(c, Mapping)]
    if not cards:
        return "🃏 暂无可用的预测卡（drafts/plugin_prediction_*.json 为空或无效）。"
    usable = [c for c in cards if c.get("usable")]
    expiring = [c for c in usable if c.get("expiring_soon")]
    expired = [c for c in cards if c.get("expired")]
    invalid = [c for c in cards if not c.get("usable") and not c.get("expired")]
    lines: List[str] = [
        f"🃏 预测卡候选（扫描 {listing.get('scanned', 0)} 个文件：可用 {len(usable)} / 即将到期 {len(expiring)} / 已过期 {len(expired)}）"
    ]
    if usable:
        lines.append("✅ 可用：")
        for i, c in enumerate(usable[:max_items], 1):
            remain = c.get("remaining_hours")
            remain_txt = f"（剩 {remain:.1f}h）" if isinstance(remain, (int, float)) else ""
            soon = " ⚠️快到期" if c.get("expiring_soon") else ""
            lines.append(
                f"{i}. {str(c.get('title') or '')[:44]}\n"
                f"   eventId={c.get('prediction_event_id')}｜截止 {str(c.get('end_time') or '未知')[:16]}{remain_txt}{soon}"
            )
            if c.get("options_summary"):
                lines.append(f"   选项：{str(c.get('options_summary'))[:90]}")
    else:
        lines.append("✅ 可用：无")
    if expiring:
        lines.append("⚠️ 48 小时内到期：" + "、".join(str(c.get("prediction_event_id")) for c in expiring[:6]))
    if expired:
        lines.append(
            "⌛ 已过期："
            + "、".join(
                f"{str(c.get('prediction_event_id'))}({str(c.get('title') or '')[:18]})" for c in expired[:6]
            )
        )
    if invalid:
        lines.append(
            "❌ 无效："
            + "；".join(f"{str(c.get('file') or '')}（{str(c.get('reason') or c.get('error') or '格式异常')[:40]}）" for c in invalid[:5])
        )
    file_errors = [
        e for e in (listing.get("errors") or [])
        if isinstance(e, Mapping) and e.get("file")
    ]
    if file_errors:
        shown_err: List[str] = []
        seen_err = set()
        for e in file_errors[:5]:
            txt = f"{str(e.get('file') or '?')}（{str(e.get('error') or '格式异常')[:50]}）"
            if txt not in seen_err:
                seen_err.add(txt)
                shown_err.append(txt)
        lines.append("❌ 文件错误：" + "；".join(shown_err))
    remote = listing.get("remote")
    if isinstance(remote, Mapping):
        if remote.get("status") == "ok":
            lines.append(f"🌐 远端只读发现：{len(remote.get('cards') or [])} 个活动")
        else:
            lines.append("🌐 远端只读发现：不可用，已安全跳过")
    lines.append("用法：仅当选题与某张卡高度匹配时才使用对应 eventId；发布需 drafts/plugin_prediction_<eventId>.json 存在。")
    return "\n".join(lines)


__all__ = [
    "PREDICTION_FILE_GLOB",
    "DEFAULT_EXPIRING_SOON_HOURS",
    "scan_local_prediction_cards",
    "discover_okx_prediction_events_readonly",
    "list_available_cards",
    "validate_prediction_event_id",
    "cards_block_for_plan",
    "format_cards_text",
]
