# -*- coding: utf-8 -*-
"""OKX 公开只读行情快照（纯标准库，零第三方依赖）。

拉取 BTC-USDT / ETH-USDT 的 ticker、4h K 线（MA20 / MA60 / Wilder RSI14）、
1h K 线（最近 24 根 vs 前 24 根成交量变化率）、SWAP 资金费率与持仓量。
代理走 ``config.okx_proxy``（``direct``/``none``/``off``/空 强制直连）。
单币失败不影响整体：结果里逐项标注缺失与错误。
"""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence

from .config import Config, now_iso

OKX_API_BASE = "https://www.okx.com"
OKX_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_DEFAULT_COINS = ("BTC", "ETH")
_DIRECT_PROXY_VALUES = ("direct", "none", "off", "")


class MarketError(RuntimeError):
    """行情接口调用 / 解析错误。"""


# ---------------------------------------------------------------------------
# HTTP（代理直连切换）
# ---------------------------------------------------------------------------

def _build_opener(config: Optional[Config]):
    proxy = ""
    if config is not None:
        proxy = str(getattr(config, "okx_proxy", "") or "").strip()
    if proxy.lower() in _DIRECT_PROXY_VALUES:
        handler = urllib.request.ProxyHandler({})
    else:
        handler = urllib.request.ProxyHandler({"http": proxy, "https": proxy})
    return urllib.request.build_opener(handler)


def _http_get_json(
    config: Optional[Config],
    path: str,
    params: Optional[Dict[str, Any]] = None,
    *,
    timeout: float = 10.0,
) -> Any:
    url = path if str(path).startswith("http") else OKX_API_BASE + path
    if params:
        clean = {k: str(v) for k, v in params.items() if v is not None and v != ""}
        if clean:
            sep = "&" if "?" in url else "?"
            url += sep + urllib.parse.urlencode(clean)
    req = urllib.request.Request(
        url,
        headers={"accept": "application/json", "user-agent": OKX_USER_AGENT},
        method="GET",
    )
    try:
        with _build_opener(config).open(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        raise MarketError(f"HTTP {e.code}：{path}") from None
    except urllib.error.URLError as e:
        raise MarketError(f"网络错误：{getattr(e, 'reason', e)}") from None
    except Exception as e:  # noqa: BLE001
        raise MarketError(f"请求失败：{type(e).__name__}: {e}") from None
    try:
        data = json.loads(body)
    except ValueError:
        raise MarketError(f"返回非 JSON：{path}") from None
    if not isinstance(data, dict) or str(data.get("code")) != "0":
        code = data.get("code") if isinstance(data, dict) else "?"
        msg = data.get("msg") if isinstance(data, dict) else ""
        raise MarketError(f"OKX 接口错误：code={code} msg={msg}")
    return data.get("data")


# ---------------------------------------------------------------------------
# 纯函数指标计算（可离线单测）
# ---------------------------------------------------------------------------

def _to_float(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    s = str(value).strip()
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def compute_sma(closes: Sequence[Any], n: int) -> Optional[float]:
    """返回最近 n 个收盘价的简单移动平均；数据不足 / n 非法返回 None。"""
    try:
        n_int = int(n)
    except (TypeError, ValueError):
        return None
    if n_int <= 0:
        return None
    vals = [_to_float(v) for v in (closes or [])]
    if len(vals) < n_int:
        return None
    window = vals[-n_int:]
    if any(v is None for v in window):
        return None
    return float(sum(window) / n_int)


def compute_rsi_wilder(closes: Sequence[Any], n: int = 14) -> Optional[float]:
    """Wilder RSI（n 默认 14）。

    - 前 n 个涨跌幅用简单平均初始化，之后用 Wilder 平滑：
      avg = (prev_avg * (n - 1) + current) / n。
    - 数据不足（len(closes) < n + 1）或 n 非法返回 None。
    - 无下跌：有上涨返回 100.0，完全走平返回 50.0。
    """
    try:
        n_int = int(n)
    except (TypeError, ValueError):
        return None
    if n_int <= 0:
        return None
    vals = [_to_float(v) for v in (closes or [])]
    if len(vals) < n_int + 1:
        return None
    if any(v is None for v in vals):
        return None
    deltas = [vals[i] - vals[i - 1] for i in range(1, len(vals))]
    gains = [d if d > 0 else 0.0 for d in deltas]
    losses = [-d if d < 0 else 0.0 for d in deltas]

    avg_gain = sum(gains[:n_int]) / n_int
    avg_loss = sum(losses[:n_int]) / n_int
    for i in range(n_int, len(deltas)):
        avg_gain = (avg_gain * (n_int - 1) + gains[i]) / n_int
        avg_loss = (avg_loss * (n_int - 1) + losses[i]) / n_int

    if avg_loss == 0:
        return 100.0 if avg_gain > 0 else 50.0
    rs = avg_gain / avg_loss
    return 100.0 - 100.0 / (1.0 + rs)


def compute_volume_change_pct(volumes_1h: Sequence[Any]) -> Optional[float]:
    """滚动 24h 成交量变化率：最近 24 根 1h 成交量 vs 前 24 根。

    需要至少 48 根数据；前期成交量为 0 或数据不足返回 None。
    返回百分比数值（如 50.0 表示 +50%）。
    """
    vals = [_to_float(v) for v in (volumes_1h or [])]
    vals = [v for v in vals if v is not None]
    if len(vals) < 48:
        return None
    last48 = vals[-48:]
    prior = sum(last48[:24])
    recent = sum(last48[24:])
    if prior <= 0:
        return None
    return (recent - prior) / prior * 100.0


# ---------------------------------------------------------------------------
# K 线解析
# ---------------------------------------------------------------------------

def _sorted_candle_rows(rows: Any) -> List[List[Any]]:
    """把 OKX K 线（默认最新在前）按时间戳升序排列。"""
    if not isinstance(rows, list):
        return []
    valid = [r for r in rows if isinstance(r, (list, tuple)) and len(r) >= 6]
    try:
        valid.sort(key=lambda r: int(float(r[0])))
    except (TypeError, ValueError):
        pass
    return valid


def _extract_closes(rows: Any) -> List[float]:
    out: List[float] = []
    for row in _sorted_candle_rows(rows):
        val = _to_float(row[4])
        if val is not None:
            out.append(val)
    return out


def _extract_volumes(rows: Any) -> List[float]:
    out: List[float] = []
    for row in _sorted_candle_rows(rows):
        val = _to_float(row[5])
        if val is not None:
            out.append(val)
    return out


# ---------------------------------------------------------------------------
# 单币快照
# ---------------------------------------------------------------------------

def _first_row(data: Any) -> Optional[Dict[str, Any]]:
    if isinstance(data, list) and data and isinstance(data[0], dict):
        return data[0]
    return None


def _fetch_coin_snapshot(
    coin: str,
    getter: Callable[[str, Dict[str, Any]], Any],
) -> Dict[str, Any]:
    symbol = str(coin or "").strip().upper()
    inst_id = f"{symbol}-USDT"
    swap_id = f"{inst_id}-SWAP"
    result: Dict[str, Any] = {
        "symbol": symbol,
        "inst_id": inst_id,
        "swap_inst_id": swap_id,
        "ok": False,
        "ticker": None,
        "indicators_4h": None,
        "volume_1h": None,
        "funding_rate": None,
        "open_interest": None,
        "errors": [],
    }

    # 1) ticker
    try:
        data = getter("/api/v5/market/ticker", {"instId": inst_id})
        row = _first_row(data)
        if row is None:
            raise MarketError("ticker 返回空数据")
        last = _to_float(row.get("last"))
        open24 = _to_float(row.get("open24h"))
        change = None
        if last is not None and open24 not in (None, 0):
            change = (last - open24) / open24 * 100.0
        result["ticker"] = {
            "last": last,
            "open24h": open24,
            "high24h": _to_float(row.get("high24h")),
            "low24h": _to_float(row.get("low24h")),
            "vol24h": _to_float(row.get("vol24h") if row.get("vol24h") is not None else row.get("volCcy24h")),
            "change_24h_pct": change,
            "ts": row.get("ts"),
        }
    except Exception as e:  # noqa: BLE001
        result["errors"].append(f"ticker 失败：{e}")

    # 2) 4h K 线 → MA20 / MA60 / Wilder RSI14
    try:
        data = getter("/api/v5/market/candles", {"instId": inst_id, "bar": "4H", "limit": "100"})
        closes = _extract_closes(data)
        if not closes:
            raise MarketError("4H K 线返回空数据")
        result["indicators_4h"] = {
            "count": len(closes),
            "last_close": closes[-1],
            "ma20": compute_sma(closes, 20),
            "ma60": compute_sma(closes, 60),
            "rsi14": compute_rsi_wilder(closes, 14),
        }
    except Exception as e:  # noqa: BLE001
        result["errors"].append(f"4H K 线失败：{e}")

    # 3) 1h K 线 → 最近 24h vs 前 24h 成交量变化率
    try:
        data = getter("/api/v5/market/candles", {"instId": inst_id, "bar": "1H", "limit": "48"})
        volumes = _extract_volumes(data)
        if not volumes:
            raise MarketError("1H K 线返回空数据")
        prior_sum = sum(volumes[-48:-24]) if len(volumes) >= 48 else None
        recent_sum = sum(volumes[-24:]) if len(volumes) >= 24 else None
        result["volume_1h"] = {
            "bars": len(volumes),
            "change_pct": compute_volume_change_pct(volumes),
            "prior_24h_vol": prior_sum,
            "recent_24h_vol": recent_sum,
        }
    except Exception as e:  # noqa: BLE001
        result["errors"].append(f"1H K 线失败：{e}")

    # 4) SWAP 资金费率
    try:
        data = getter("/api/v5/public/funding-rate", {"instId": swap_id})
        row = _first_row(data)
        if row is None:
            raise MarketError("funding-rate 返回空数据")
        rate = _to_float(row.get("fundingRate"))
        result["funding_rate"] = {
            "rate": rate,
            "rate_pct": rate * 100.0 if rate is not None else None,
            "next_funding_time": row.get("nextFundingTime") or row.get("fundingTime"),
        }
    except Exception as e:  # noqa: BLE001
        result["errors"].append(f"资金费率失败：{e}")

    # 5) SWAP 持仓量
    try:
        data = getter(
            "/api/v5/public/open-interest",
            {"instType": "SWAP", "instId": swap_id},
        )
        row = _first_row(data)
        if row is None:
            raise MarketError("open-interest 返回空数据")
        oi = _to_float(row.get("oi"))
        oi_ccy = _to_float(row.get("oiCcy"))
        result["open_interest"] = {
            "oi": oi,
            "oi_ccy": oi_ccy,
            "oi_usd": oi,
            "ts": row.get("ts"),
        }
    except Exception as e:  # noqa: BLE001
        result["errors"].append(f"持仓量失败：{e}")

    result["ok"] = result["ticker"] is not None
    return result


def fetch_market_snapshot(
    config: Optional[Config],
    coins: Sequence[str] = _DEFAULT_COINS,
    *,
    http_getter: Optional[Callable[[str, Dict[str, Any]], Any]] = None,
    timeout: float = 10.0,
) -> Dict[str, Any]:
    """拉取多币种行情快照。

    ``http_getter(path, params) -> data`` 可注入（离线测试 mock）；默认走 OKX 公开接口。
    单个币种或单个子接口失败只会在对应项标注错误，不影响其余币种。
    """
    getter = http_getter or (lambda path, params: _http_get_json(config, path, params, timeout=timeout))
    coin_list: List[str] = []
    for c in coins or _DEFAULT_COINS:
        sym = str(c or "").strip().upper()
        if sym and sym not in coin_list:
            coin_list.append(sym)

    coins_data: Dict[str, Dict[str, Any]] = {}
    all_errors: List[str] = []
    ok_count = 0
    for sym in coin_list:
        snap = _fetch_coin_snapshot(sym, getter)
        coins_data[sym] = snap
        if snap.get("ok"):
            ok_count += 1
        for err in snap.get("errors") or []:
            all_errors.append(f"{sym}: {err}")

    tz_name = getattr(config, "tz", None) if config is not None else None
    fetched_at = now_iso(tz_name)
    if ok_count == len(coin_list) and not all_errors:
        status = "ok"
    elif ok_count > 0:
        status = "warn"
    else:
        status = "error"

    return {
        "fetched_at": fetched_at,
        "status": status,
        "coins": coins_data,
        "errors": all_errors,
    }


# ---------------------------------------------------------------------------
# 格式化（给 prompt）
# ---------------------------------------------------------------------------

def _fmt_num(value: Any, decimals: int = 1) -> str:
    v = _to_float(value)
    if v is None:
        return "缺失"
    return f"{v:,.{decimals}f}"


def _fmt_pct(value: Any, decimals: int = 2, signed: bool = True) -> str:
    v = _to_float(value)
    if v is None:
        return "缺失"
    if signed:
        return f"{v:+.{decimals}f}%"
    return f"{v:.{decimals}f}%"


def _format_coin_line(symbol: str, snap: Dict[str, Any]) -> List[str]:
    lines: List[str] = []
    inst = snap.get("inst_id") or f"{symbol}-USDT"
    if not snap.get("ok"):
        errs = "；".join(str(x) for x in (snap.get("errors") or [])) or "未知错误"
        lines.append(f"{symbol}（{inst}）：数据缺失（{errs}）")
        return lines

    ticker = snap.get("ticker") or {}
    price = _fmt_num(ticker.get("last"), 1)
    change = _fmt_pct(ticker.get("change_24h_pct"), 2)
    high = _fmt_num(ticker.get("high24h"), 1)
    low = _fmt_num(ticker.get("low24h"), 1)
    lines.append(
        f"{symbol}（{inst}）：现价 {price}，24h {change}（高 {high} / 低 {low}）"
    )

    detail_parts: List[str] = []
    ind = snap.get("indicators_4h")
    if isinstance(ind, dict):
        detail_parts.append(
            f"4h MA20 {_fmt_num(ind.get('ma20'), 1)} / MA60 {_fmt_num(ind.get('ma60'), 1)}"
            f" / RSI14 {_fmt_num(ind.get('rsi14'), 1)}（{ind.get('count')} 根4h）"
        )
    else:
        detail_parts.append("4h 指标缺失")

    vol = snap.get("volume_1h")
    if isinstance(vol, dict) and vol.get("change_pct") is not None:
        detail_parts.append(f"24h 成交量变化 {_fmt_pct(vol.get('change_pct'), 1)}")
    else:
        detail_parts.append("24h 成交量变化缺失")

    fr = snap.get("funding_rate")
    if isinstance(fr, dict) and fr.get("rate_pct") is not None:
        detail_parts.append(f"资金费率 {_fmt_pct(fr.get('rate_pct'), 4)}")
    else:
        detail_parts.append("资金费率缺失")

    oi = snap.get("open_interest")
    if isinstance(oi, dict):
        oi_ccy = oi.get("oi_ccy")
        oi_val = oi.get("oi")
        if oi_ccy is not None:
            oi_text = f"持仓量 {_fmt_num(oi_ccy, 0)} 枚"
            last_price = _to_float(ticker.get("last"))
            if last_price is not None and last_price > 0:
                usd = oi_ccy * last_price / 1e8
                oi_text += f"（约 {usd:,.2f} 亿美元）"
            detail_parts.append(oi_text)
        elif oi_val is not None:
            detail_parts.append(f"持仓量 {_fmt_num(oi_val, 0)} 张")
        else:
            detail_parts.append("持仓量缺失")
    else:
        detail_parts.append("持仓量缺失")

    lines.append("  " + "；".join(detail_parts))
    errs = snap.get("errors") or []
    if errs:
        lines.append("  部分数据缺失：" + "；".join(str(e) for e in errs))
    return lines


def format_snapshot_for_prompt(snap: Any) -> str:
    """把 fetch_market_snapshot 的结果格式化成简洁中文摘要（供 LLM prompt 使用）。"""
    if not isinstance(snap, dict) or not snap:
        return "行情快照不可用（未获取到数据）。"
    lines: List[str] = [f"行情快照（{snap.get('fetched_at') or '时间未知'}）："]
    coins = snap.get("coins")
    if isinstance(coins, dict) and coins:
        for symbol, coin_snap in coins.items():
            if isinstance(coin_snap, dict):
                lines.extend(_format_coin_line(str(symbol), coin_snap))
    else:
        lines.append("各币种行情均缺失。")
    top_errors = snap.get("errors") or []
    if top_errors:
        lines.append("数据缺失/错误汇总：" + "；".join(str(e) for e in top_errors))
    return "\n".join(lines)


__all__ = [
    "MarketError",
    "compute_sma",
    "compute_rsi_wilder",
    "compute_volume_change_pct",
    "fetch_market_snapshot",
    "format_snapshot_for_prompt",
]
