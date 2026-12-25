# -*- coding: utf-8 -*-
"""OKX 公开只读行情快照（纯标准库，零第三方依赖）。

拉取 BTC-USDT / ETH-USDT 的 ticker、4h K 线（MA20 / MA60 / Wilder RSI14）、
1h K 线（最近 24 根 vs 前 24 根成交量变化率）、SWAP 资金费率与持仓量。
代理走 ``config.okx_proxy``（``direct``/``none``/``off``/空 强制直连）。
单币失败不影响整体：结果里逐项标注缺失与错误。
"""

from __future__ import annotations

import copy
import json
import math
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from .config import Config, get_tz, now_iso, parse_datetime, to_iso

OKX_API_BASE = "https://www.okx.com"
OKX_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_DEFAULT_COINS = ("BTC", "ETH")
_DIRECT_PROXY_VALUES = ("direct", "none", "off", "")

# ---------------------------------------------------------------------------
# 扩展公开数据源（免 Key，单源独立失败 / 超时 / 磁盘短期缓存）
# ---------------------------------------------------------------------------

FNG_URL = "https://api.alternative.me/fng/?limit=2"
COINGECKO_GLOBAL_URL = "https://api.coingecko.com/api/v3/global"
DEFILLAMA_STABLECOINS_URL = "https://stablecoins.llama.fi/stablecoins?includePrices=false"
DERIBIT_OPTIONS_URL = (
    "https://www.deribit.com/api/v2/public/get_book_summary_by_currency"
    "?currency={currency}&kind=option"
)
# CNBC 公开报价接口（一次请求取全部跨市场标的，实测稳定；Yahoo 会 429 限流 → 仅作备选）
CNBC_QUOTES_URL = (
    "https://quote.cnbc.com/quote-html-webservice/restQuote/symbolType/symbol"
    "?symbols={symbols}&requestMethod=itv&noform=1&partnerId=2&fund=1&exthrs=1"
    "&output=json&events=1"
)
YAHOO_SPARK_URL = (
    "https://query1.finance.yahoo.com/v7/finance/spark"
    "?symbols={symbols}&range=5d&interval=1d"
)

# 跨市场标的：(规范 key, CNBC symbol, Yahoo symbol, 中文名)
CROSS_MARKET_SPECS: Tuple[Tuple[str, str, str, str], ...] = (
    ("SPX", ".SPX", "^GSPC", "标普500"),
    ("NDX", ".NDX", "^NDX", "纳斯达克100"),
    ("GOLD", "@GC.1", "GC=F", "黄金"),
    ("WTI", "@CL.1", "CL=F", "WTI原油"),
    ("BRENT", "@LCO.1", "BZ=F", "布伦特原油"),
    ("US10Y", "US10Y", "^TNX", "美债10Y收益率"),
    ("DXY", ".DXY", "DX-Y.NYB", "美元指数"),
)
CROSS_MARKET_LABELS: Dict[str, str] = {k: label for k, _c, _y, label in CROSS_MARKET_SPECS}
CROSS_MARKET_ORDER: Tuple[str, ...] = tuple(k for k, _c, _y, _l in CROSS_MARKET_SPECS)

_FNG_CN = {
    "extreme fear": "极度恐惧",
    "fear": "恐惧",
    "neutral": "中性",
    "greed": "贪婪",
    "extreme greed": "极度贪婪",
}

DEFAULT_EXTENDED_TIMEOUT_SEC = 8.0
DEFAULT_EXTENDED_CACHE_TTL_SEC = 600.0
_EXTENDED_CACHE_FILENAME = "market_extended.json"

_MONTH_MAP = {
    "JAN": 1, "FEB": 2, "MAR": 3, "APR": 4, "MAY": 5, "JUN": 6,
    "JUL": 7, "AUG": 8, "SEP": 9, "OCT": 10, "NOV": 11, "DEC": 12,
}
_DERIBIT_INST_RE = re.compile(r"^([A-Z]+)-(\d{1,2})([A-Z]{3})(\d{2})-(\d+(?:\.\d+)?)-([CP])$")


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
    extended: Any = "auto",
    extended_fetcher: Optional[Callable[[Config], Dict[str, Any]]] = None,
    extended_timeout: Optional[float] = None,
) -> Dict[str, Any]:
    """拉取多币种行情快照（可附带情绪/资金/跨市场扩展快照）。

    ``http_getter(path, params) -> data`` 可注入（离线测试 mock）；默认走 OKX 公开接口。
    单个币种或单个子接口失败只会在对应项标注错误，不影响其余币种。

    ``extended``：
    - ``"auto"``（默认）：真实调用（未注入 http_getter）时附带扩展快照；离线 mock 时跳过，
      保证旧测试零网络请求；也可显式传 True/False。
    - 扩展快照任一数据源失败都在 ``extended`` 里独立标注，绝不影响 BTC/ETH 主快照。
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

    want_extended = bool(extended) if extended in (True, False) else (
        str(extended).strip().lower() == "auto" and http_getter is None
    )
    ext_snap: Optional[Dict[str, Any]] = None
    if want_extended:
        try:
            if extended_fetcher is not None:
                ext_snap = extended_fetcher(config)  # type: ignore[misc]
            else:
                ext_snap = fetch_extended_snapshot(
                    config, timeout=extended_timeout,
                )
            if not isinstance(ext_snap, dict):
                raise MarketError("扩展快照返回格式异常（非 dict）")
        except Exception as e:  # noqa: BLE001
            ext_snap = {
                "fetched_at": fetched_at,
                "status": "error",
                "cached": False,
                "sources": {},
                "data": {},
                "errors": [f"扩展行情获取失败：{e}"],
            }
        for err in ext_snap.get("errors") or []:
            all_errors.append(f"extended: {err}")
        if ext_snap.get("status") == "error" and not ext_snap.get("errors"):
            all_errors.append("extended: 扩展行情全部不可用")

    if ok_count == len(coin_list) and not all_errors:
        status = "ok"
    elif ok_count > 0:
        status = "warn"
    else:
        status = "error"

    result: Dict[str, Any] = {
        "fetched_at": fetched_at,
        "status": status,
        "coins": coins_data,
        "errors": all_errors,
    }
    if ext_snap is not None:
        result["extended"] = ext_snap
    return result


# ---------------------------------------------------------------------------
# 通用公开 GET（扩展数据源用，代理走 config.okx_proxy）
# ---------------------------------------------------------------------------

def _http_get_json_any(
    config: Optional[Config],
    url: str,
    *,
    timeout: float = 8.0,
) -> Any:
    """GET 任意公开 JSON（不做 OKX code 校验），错误统一抛 MarketError。"""
    req = urllib.request.Request(
        url,
        headers={
            "accept": "application/json, text/plain, */*",
            "user-agent": OKX_USER_AGENT,
            "accept-language": "zh-CN,zh;q=0.9,en;q=0.8",
        },
        method="GET",
    )
    try:
        with _build_opener(config).open(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        raise MarketError(f"HTTP {e.code}：{url.split('?', 1)[0]}") from None
    except urllib.error.URLError as e:
        raise MarketError(f"网络错误：{getattr(e, 'reason', e)}") from None
    except Exception as e:  # noqa: BLE001
        raise MarketError(f"请求失败：{type(e).__name__}: {e}") from None
    try:
        return json.loads(body)
    except ValueError:
        raise MarketError(f"返回非 JSON：{url.split('?', 1)[0]}") from None


def _ext_timeout(timeout: Optional[float]) -> float:
    if timeout is not None:
        try:
            val = float(timeout)
            if val > 0:
                return val
        except (TypeError, ValueError):
            pass
    try:
        env = float(os.environ.get("OKX_EXTENDED_TIMEOUT_SEC", "") or 0)
        if env > 0:
            return env
    except ValueError:
        pass
    return DEFAULT_EXTENDED_TIMEOUT_SEC


def _ext_cache_ttl(cache_ttl_sec: Optional[float]) -> float:
    if cache_ttl_sec is not None:
        try:
            val = float(cache_ttl_sec)
            if val >= 0:
                return val
        except (TypeError, ValueError):
            pass
    try:
        env = float(os.environ.get("OKX_EXTENDED_CACHE_TTL_SEC", "") or 0)
        if env >= 0 and os.environ.get("OKX_EXTENDED_CACHE_TTL_SEC", "") != "":
            return env
    except ValueError:
        pass
    return DEFAULT_EXTENDED_CACHE_TTL_SEC


def _ext_cache_path(config: Optional[Config], cache_dir: Any = None) -> Optional[Path]:
    if cache_dir is not None and str(cache_dir).strip():
        return Path(str(cache_dir)) / _EXTENDED_CACHE_FILENAME
    if config is None:
        return None
    data_dir = getattr(config, "data_dir", None)
    if not data_dir:
        return None
    return Path(data_dir) / "cache" / _EXTENDED_CACHE_FILENAME


def _load_ext_cache(path: Optional[Path]) -> Optional[Dict[str, Any]]:
    if path is None:
        return None
    try:
        if not path.is_file():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:  # noqa: BLE001
        return None


def _save_ext_cache(path: Optional[Path], payload: Dict[str, Any]) -> None:
    if path is None:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        os.replace(str(tmp), str(path))
    except Exception:  # noqa: BLE001
        pass


def _to_float_safe(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        f = float(value)
        return f if math.isfinite(f) else None
    s = str(value).strip().replace(",", "").replace("%", "")
    if not s or s.upper() in ("UNCH", "N/A", "--"):
        return None
    try:
        f = float(s)
        return f if math.isfinite(f) else None
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# 扩展数据解析纯函数（离线可测）
# ---------------------------------------------------------------------------

def parse_fear_greed(raw: Any) -> Dict[str, Any]:
    rows = raw.get("data") if isinstance(raw, dict) else raw
    if not isinstance(rows, list) or not rows or not isinstance(rows[0], dict):
        raise MarketError("恐惧贪婪指数返回为空")
    first = rows[0]
    value = _to_float_safe(first.get("value"))
    if value is None:
        raise MarketError("恐惧贪婪指数缺少 value")
    cls_en = str(first.get("value_classification") or "").strip()
    prev_value = None
    if len(rows) > 1 and isinstance(rows[1], dict):
        prev_value = _to_float_safe(rows[1].get("value"))
    ts = _to_float_safe(first.get("timestamp"))
    return {
        "value": int(round(value)),
        "classification": cls_en,
        "classification_cn": _FNG_CN.get(cls_en.lower(), cls_en or "未知"),
        "prev_value": int(round(prev_value)) if prev_value is not None else None,
        "timestamp": int(ts) if ts is not None else None,
    }


def parse_global(raw: Any) -> Dict[str, Any]:
    data = raw.get("data") if isinstance(raw, dict) and isinstance(raw.get("data"), dict) else raw
    if not isinstance(data, dict):
        raise MarketError("CoinGecko global 返回格式异常")
    mcap = data.get("total_market_cap")
    vol = data.get("total_volume")
    pct = data.get("market_cap_percentage")
    if not isinstance(mcap, dict) or not isinstance(vol, dict):
        raise MarketError("CoinGecko global 缺少 total_market_cap / total_volume")
    total_mcap = _to_float_safe(mcap.get("usd"))
    total_vol = _to_float_safe(vol.get("usd"))
    if total_mcap is None or total_vol is None:
        raise MarketError("CoinGecko global 缺少 usd 字段")
    out: Dict[str, Any] = {
        "total_market_cap_usd": total_mcap,
        "total_volume_24h_usd": total_vol,
        "btc_dominance_pct": _to_float_safe(pct.get("btc")) if isinstance(pct, dict) else None,
        "eth_dominance_pct": _to_float_safe(pct.get("eth")) if isinstance(pct, dict) else None,
        "market_cap_change_24h_pct": _to_float_safe(data.get("market_cap_change_percentage_24h_usd")),
        "updated_at": None,
    }
    upd = _to_float_safe(data.get("updated_at"))
    if upd is not None:
        try:
            out["updated_at"] = to_iso(datetime.fromtimestamp(upd, tz=timezone.utc))
        except Exception:  # noqa: BLE001
            out["updated_at"] = int(upd)
    return out


def parse_stablecoins(raw: Any) -> Dict[str, Any]:
    assets = raw.get("peggedAssets") if isinstance(raw, dict) else None
    if not isinstance(assets, list) or not assets:
        raise MarketError("DefiLlama 稳定币返回为空")

    def _circ(item: Any, key: str) -> Optional[float]:
        if not isinstance(item, dict):
            return None
        val = item.get(key)
        if isinstance(val, dict):
            # 优先 peggedUSD；否则取第一个数值
            if "peggedUSD" in val:
                return _to_float_safe(val.get("peggedUSD"))
            for v in val.values():
                f = _to_float_safe(v)
                if f is not None:
                    return f
            return None
        return _to_float_safe(val)

    total = prev_day = prev_week = prev_month = 0.0
    have_day = have_week = have_month = False
    rows: List[Dict[str, Any]] = []
    seen_symbols = set()
    for item in assets:
        if not isinstance(item, dict):
            continue
        sym = str(item.get("symbol") or "").strip().upper()
        if not sym or sym in seen_symbols:
            continue
        cur = _circ(item, "circulating")
        if cur is None:
            continue
        seen_symbols.add(sym)
        total += cur
        d = _circ(item, "circulatingPrevDay")
        w = _circ(item, "circulatingPrevWeek")
        m = _circ(item, "circulatingPrevMonth")
        if d is not None:
            prev_day += d
            have_day = True
        if w is not None:
            prev_week += w
            have_week = True
        if m is not None:
            prev_month += m
            have_month = True
        rows.append({"symbol": sym, "name": str(item.get("name") or sym), "usd": cur})
    if total <= 0:
        raise MarketError("稳定币总市值为 0 或无法解析")
    rows.sort(key=lambda x: -x["usd"])
    return {
        "total_usd": total,
        "change_1d_pct": ((total - prev_day) / prev_day * 100.0) if have_day and prev_day > 0 else None,
        "change_7d_pct": ((total - prev_week) / prev_week * 100.0) if have_week and prev_week > 0 else None,
        "change_30d_pct": ((total - prev_month) / prev_month * 100.0) if have_month and prev_month > 0 else None,
        "top": rows[:4],
    }


def parse_deribit_options(raw: Any, currency: str = "BTC") -> Dict[str, Any]:
    rows = raw.get("result") if isinstance(raw, dict) else None
    if not isinstance(rows, list) or not rows:
        raise MarketError(f"Deribit {currency} 期权返回为空")
    cur = str(currency or "BTC").upper()
    by_expiry: Dict[str, List[Dict[str, Any]]] = {}
    total_oi = 0.0
    call_oi = 0.0
    put_oi = 0.0
    oi_usd = 0.0
    iv_weighted = 0.0
    iv_weight = 0.0
    underlying_vals: List[float] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        inst = str(row.get("instrument_name") or "")
        m = _DERIBIT_INST_RE.match(inst)
        if not m:
            continue
        inst_cur, day_s, mon_s, yr_s, strike_s, cp = m.groups()
        if inst_cur != cur:
            continue
        oi = _to_float_safe(row.get("open_interest")) or 0.0
        if oi < 0:
            oi = 0.0
        strike = _to_float_safe(strike_s) or 0.0
        expiry_key = f"{day_s}{mon_s}{yr_s}"
        try:
            exp = date(2000 + int(yr_s), _MONTH_MAP[mon_s.upper()], int(day_s))
        except Exception:  # noqa: BLE001
            exp = None
        underlying = _to_float_safe(row.get("underlying_price"))
        if underlying and underlying > 0:
            underlying_vals.append(underlying)
        iv = _to_float_safe(row.get("mark_iv"))
        total_oi += oi
        if cp == "C":
            call_oi += oi
        else:
            put_oi += oi
        if underlying and underlying > 0:
            oi_usd += oi * underlying
        if iv is not None and oi > 0:
            iv_weighted += iv * oi
            iv_weight += oi
        by_expiry.setdefault(expiry_key, []).append({
            "strike": strike, "cp": cp, "oi": oi, "exp": exp,
        })
    if total_oi <= 0:
        raise MarketError(f"Deribit {cur} 期权未平仓量为 0")
    # 最近到期：优先今天及以后的最近日期，否则取全部里最小的
    today = date.today()
    expiries: List[Tuple[Any, str]] = []
    for key, items in by_expiry.items():
        exp = next((it["exp"] for it in items if it.get("exp") is not None), None)
        if exp is not None:
            expiries.append((exp, key))
    future = [e for e in expiries if e[0] >= today]
    nearest_exp, nearest_key = (min(future) if future else (min(expiries) if expiries else (None, "")))
    max_pain: Optional[float] = None
    if nearest_key and by_expiry.get(nearest_key):
        legs = by_expiry[nearest_key]
        strikes = sorted({it["strike"] for it in legs if it["strike"] > 0})
        if strikes:
            best_strike = strikes[0]
            best_loss: Optional[float] = None
            for s in strikes:
                loss = 0.0
                for it in legs:
                    k = it["strike"]
                    oi = it["oi"]
                    if it["cp"] == "C":
                        loss += oi * max(0.0, s - k)
                    else:
                        loss += oi * max(0.0, k - s)
                if best_loss is None or loss < best_loss - 1e-9:
                    best_loss = loss
                    best_strike = s
            max_pain = best_strike
    underlying_median: Optional[float] = None
    if underlying_vals:
        underlying_vals.sort()
        underlying_median = underlying_vals[len(underlying_vals) // 2]
    return {
        "currency": cur,
        "total_open_interest": total_oi,
        "total_open_interest_usd": oi_usd if oi_usd > 0 else None,
        "put_call_ratio": (put_oi / call_oi) if call_oi > 0 else None,
        "avg_iv_pct": (iv_weighted / iv_weight) if iv_weight > 0 else None,
        "nearest_expiry": nearest_key or None,
        "max_pain": max_pain,
        "underlying_price": underlying_median,
        "contracts_count": len(rows),
    }


def _parse_change_pct(value: Any) -> Optional[float]:
    """解析 CNBC 涨跌百分比。

    CNBC 对美债收益率 / 美元指数等未提供涨跌或报价未变时会返回 ``UNCH``，
    此时必须返回 None（由图表显示「—」），不能伪造为 ``+0.00%``。
    """
    if value is None:
        return None
    s = str(value).strip()
    if not s or s.upper() in ("UNCH", "N/A", "--", "NONE"):
        return None
    return _to_float_safe(s.replace("+", ""))


def parse_cross_market_cnbc(raw: Any) -> Dict[str, Any]:
    if not isinstance(raw, dict):
        raise MarketError("CNBC 报价返回格式异常")
    quotes = raw.get("FormattedQuoteResult", {}).get("FormattedQuote") if isinstance(raw.get("FormattedQuoteResult"), dict) else None
    if not isinstance(quotes, list) or not quotes:
        raise MarketError("CNBC 报价返回为空")
    by_symbol: Dict[str, Dict[str, Any]] = {}
    for q in quotes:
        if isinstance(q, dict) and q.get("symbol"):
            by_symbol[str(q.get("symbol"))] = q
    out: Dict[str, Any] = {}
    for key, cnbc_sym, _ysym, label in CROSS_MARKET_SPECS:
        q = by_symbol.get(cnbc_sym)
        if not q:
            continue
        price = _to_float_safe(q.get("last"))
        if price is None:
            continue
        out[key] = {
            "price": price,
            "change_1d_pct": _parse_change_pct(q.get("change_pct")),
            "change_abs": _to_float_safe(q.get("change")),
            "name": str(q.get("name") or label),
            "label": label,
            "provider": "cnbc",
        }
    if not out:
        raise MarketError("CNBC 报价未包含任何可用跨市场标的")
    return out


def parse_cross_market_yahoo(raw: Any) -> Dict[str, Any]:
    if not isinstance(raw, dict):
        raise MarketError("Yahoo spark 返回格式异常")
    spark = raw.get("spark") if isinstance(raw.get("spark"), dict) else raw
    results = spark.get("result") if isinstance(spark, dict) else None
    if not isinstance(results, list) or not results:
        raise MarketError("Yahoo spark 返回为空")
    by_symbol: Dict[str, Dict[str, Any]] = {}
    for item in results:
        if isinstance(item, dict) and item.get("symbol"):
            by_symbol[str(item.get("symbol"))] = item
    out: Dict[str, Any] = {}
    for key, _cnbc_sym, ysym, label in CROSS_MARKET_SPECS:
        item = by_symbol.get(ysym)
        if not item:
            continue
        resp = item.get("response")
        node = resp[0] if isinstance(resp, list) and resp else resp
        if not isinstance(node, dict):
            continue
        meta = node.get("meta") if isinstance(node.get("meta"), dict) else {}
        price = _to_float_safe(meta.get("regularMarketPrice"))
        prev = _to_float_safe(meta.get("chartPreviousClose")) or _to_float_safe(meta.get("previousClose"))
        closes = None
        try:
            closes = node.get("indicators", {}).get("quote", [{}])[0].get("close")
        except Exception:  # noqa: BLE001
            closes = None
        if price is None and isinstance(closes, list):
            valid = [_to_float_safe(c) for c in closes if _to_float_safe(c) is not None]
            if valid:
                price = valid[-1]
                if prev is None and len(valid) >= 2:
                    prev = valid[-2]
        if price is None:
            continue
        change_pct = ((price - prev) / prev * 100.0) if prev and prev > 0 else None
        out[key] = {
            "price": price,
            "change_1d_pct": change_pct,
            "name": str(meta.get("shortName") or label),
            "label": label,
            "provider": "yahoo",
        }
    if not out:
        raise MarketError("Yahoo spark 未包含任何可用跨市场标的")
    return out


# ---------------------------------------------------------------------------
# 扩展快照抓取（并行、独立失败、磁盘短期缓存）
# ---------------------------------------------------------------------------

def _fetch_one_unit(fetch_json: Callable[[str, float], Any], url: str, timeout: float) -> Dict[str, Any]:
    try:
        return {"ok": True, "raw": fetch_json(url, timeout), "error": None}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "raw": None, "error": f"{type(e).__name__}: {e}"}


def _fetch_cross_unit(
    fetch_json: Callable[[str, float], Any],
    timeout: float,
    now_dt: Any,
) -> Dict[str, Any]:
    """跨市场：CNBC 一次请求为主，失败时回退 Yahoo spark。"""
    cnbc_syms = "|".join(c for _k, c, _y, _l in CROSS_MARKET_SPECS)
    errors: List[str] = []
    try:
        raw = fetch_json(CNBC_QUOTES_URL.format(symbols=urllib.parse.quote(cnbc_syms, safe="|.,@")), timeout)
        parsed = parse_cross_market_cnbc(raw)
        if len(parsed) >= 4:
            return {"ok": True, "parsed": parsed, "provider": "cnbc", "error": None}
        errors.append(f"CNBC 返回标的不足（{len(parsed)}/7）")
    except Exception as e:  # noqa: BLE001
        errors.append(f"CNBC 失败：{type(e).__name__}: {e}")
    ysym = ",".join(urllib.parse.quote(y, safe="") for _k, _c, y, _l in CROSS_MARKET_SPECS)
    try:
        raw = fetch_json(YAHOO_SPARK_URL.format(symbols=ysym), timeout)
        parsed = parse_cross_market_yahoo(raw)
        return {"ok": True, "parsed": parsed, "provider": "yahoo", "error": "；".join(errors) or None}
    except Exception as e:  # noqa: BLE001
        errors.append(f"Yahoo 失败：{type(e).__name__}: {e}")
        return {"ok": False, "parsed": None, "provider": None, "error": "；".join(errors)}


def _empty_extended_data() -> Dict[str, Any]:
    return {
        "fear_greed": None,
        "global": None,
        "stablecoins": None,
        "options": {"BTC": None, "ETH": None},
        "cross_market": {},
    }


def fetch_extended_snapshot(
    config: Optional[Config] = None,
    *,
    fetch_json: Optional[Callable[[str, float], Any]] = None,
    cache_dir: Any = None,
    cache_ttl_sec: Optional[float] = None,
    timeout: Optional[float] = None,
    now: Any = None,
    use_cache: bool = True,
) -> Dict[str, Any]:
    """抓取情绪/资金/跨市场扩展快照。

    - 每个数据源独立 try/except、独立超时；单源失败绝不影响其它源。
    - 结果按 ``cache_dir``/``data_dir/cache/market_extended.json`` 做磁盘短期缓存；
      刷新失败时可回退到最近一次成功缓存（标记 stale=True）。
    """
    tz_name = getattr(config, "tz", None) if config is not None else None
    now_dt = parse_datetime(now, tz_name) if now is not None else datetime_now(tz_name)
    now_epoch = now_dt.timestamp() if now_dt is not None else time.time()
    fetched_at = to_iso(now_dt, tz_name) if now_dt is not None else now_iso(tz_name)
    tmo = _ext_timeout(timeout)
    ttl = _ext_cache_ttl(cache_ttl_sec)
    cache_path = _ext_cache_path(config, cache_dir) if use_cache else None
    cached = _load_ext_cache(cache_path)
    if cached is not None and cache_path is not None and use_cache and ttl > 0:
        try:
            saved = float(cached.get("saved_at") or 0)
        except (TypeError, ValueError):
            saved = 0.0
        if saved > 0 and 0 <= (now_epoch - saved) < ttl:
            out = copy.deepcopy(cached)
            out["cached"] = True
            out["fetched_at"] = fetched_at
            out["cache_age_sec"] = round(now_epoch - saved, 1)
            cached_sources = out.get("sources")
            if isinstance(cached_sources, dict):
                for rep in cached_sources.values():
                    if isinstance(rep, dict):
                        rep["cached"] = True
            else:
                out["sources"] = {}
            return out

    getter = fetch_json or (lambda url, t: _http_get_json_any(config, url, timeout=t))
    units: Dict[str, Dict[str, Any]] = {}
    unit_urls: Dict[str, str] = {
        "fear_greed": FNG_URL,
        "global": COINGECKO_GLOBAL_URL,
        "stablecoins": DEFILLAMA_STABLECOINS_URL,
        "deribit_btc": DERIBIT_OPTIONS_URL.format(currency="BTC"),
        "deribit_eth": DERIBIT_OPTIONS_URL.format(currency="ETH"),
    }
    with ThreadPoolExecutor(max_workers=7) as pool:
        futs = {
            pool.submit(_fetch_one_unit, getter, url, tmo): key
            for key, url in unit_urls.items()
        }
        cross_fut = pool.submit(_fetch_cross_unit, getter, tmo, now_dt)
        for fut, key in futs.items():
            try:
                units[key] = fut.result()
            except Exception as e:  # noqa: BLE001
                units[key] = {"ok": False, "raw": None, "error": f"{type(e).__name__}: {e}"}
        try:
            cross_res = cross_fut.result()
        except Exception as e:  # noqa: BLE001
            cross_res = {"ok": False, "parsed": None, "provider": None, "error": f"{type(e).__name__}: {e}"}

    data = _empty_extended_data()
    sources: Dict[str, Dict[str, Any]] = {}
    errors: List[str] = []

    def _parse_unit(key: str, parser: Callable[[Any], Dict[str, Any]], source_key: str) -> None:
        unit = units.get(key) or {}
        if not unit.get("ok"):
            err = str(unit.get("error") or "未知错误")
            sources[source_key] = {"ok": False, "cached": False, "stale": False, "error": err,
                                   "url": unit_urls.get(key)}
            errors.append(f"{source_key}: {err}")
            return
        try:
            data[source_key] = parser(unit.get("raw"))
            sources[source_key] = {"ok": True, "cached": False, "stale": False, "error": None,
                                   "url": unit_urls.get(key)}
        except Exception as e:  # noqa: BLE001
            sources[source_key] = {"ok": False, "cached": False, "stale": False,
                                   "error": f"{type(e).__name__}: {e}", "url": unit_urls.get(key)}
            errors.append(f"{source_key}: {type(e).__name__}: {e}")

    _parse_unit("fear_greed", parse_fear_greed, "fear_greed")
    _parse_unit("global", parse_global, "global")
    _parse_unit("stablecoins", parse_stablecoins, "stablecoins")
    # options 两个币种合并：BTC/ETH 独立解析，任一成功即可用
    opt_errors: List[str] = []
    opt_ok = False
    for key, cur in (("deribit_btc", "BTC"), ("deribit_eth", "ETH")):
        unit = units.get(key) or {}
        if unit.get("ok"):
            try:
                data["options"][cur] = parse_deribit_options(unit.get("raw"), cur)
                opt_ok = True
                continue
            except Exception as e:  # noqa: BLE001
                opt_errors.append(f"{cur}: {type(e).__name__}: {e}")
        else:
            opt_errors.append(f"{cur}: {unit.get('error') or '未知错误'}")
    sources["options"] = {
        "ok": opt_ok,
        "cached": False,
        "stale": False,
        "error": None if opt_ok else "；".join(opt_errors) or "期权数据不可用",
        "url": DERIBIT_OPTIONS_URL.format(currency="BTC/ETH"),
    }
    if not opt_ok:
        errors.append("options: " + (sources["options"]["error"] or "不可用"))
    else:
        # 移除前面逐币种写入的错误/源，统一以合并后的为准
        errors[:] = [e for e in errors if not e.startswith("options:")]
        if opt_errors:
            sources["options"]["error"] = "；".join(opt_errors)

    if cross_res.get("ok") and isinstance(cross_res.get("parsed"), dict):
        data["cross_market"] = cross_res["parsed"]
        sources["cross_market"] = {
            "ok": True, "cached": False, "stale": False,
            "error": cross_res.get("error"), "provider": cross_res.get("provider"),
            "url": CNBC_QUOTES_URL if cross_res.get("provider") == "cnbc" else YAHOO_SPARK_URL,
        }
        if cross_res.get("error"):
            errors.append(f"cross_market: {cross_res.get('error')}")
    else:
        err = str(cross_res.get("error") or "跨市场数据不可用")
        sources["cross_market"] = {"ok": False, "cached": False, "stale": False,
                                   "error": err, "provider": None, "url": CNBC_QUOTES_URL}
        errors.append(f"cross_market: {err}")

    # 刷新失败的源回退到最近一次成功缓存（标记 stale）
    prev_data = cached.get("data") if isinstance(cached, dict) and isinstance(cached.get("data"), dict) else {}
    prev_sources = cached.get("sources") if isinstance(cached, dict) and isinstance(cached.get("sources"), dict) else {}
    for key, rep in sources.items():
        if rep.get("ok"):
            continue
        prev_item = prev_data.get(key)
        has_prev = False
        if key == "options":
            has_prev = isinstance(prev_item, dict) and any(v for v in prev_item.values())
        elif key == "cross_market":
            has_prev = isinstance(prev_item, dict) and bool(prev_item)
        else:
            has_prev = prev_item is not None
        if has_prev:
            data[key] = copy.deepcopy(prev_item)
            prev_rep = prev_sources.get(key) if isinstance(prev_sources.get(key), dict) else {}
            sources[key] = {
                "ok": True, "cached": True, "stale": True,
                "error": rep.get("error"),
                "provider": prev_rep.get("provider"),
                "url": prev_rep.get("url") or rep.get("url"),
            }
            errors = [e for e in errors if not e.startswith(f"{key}:")]
            errors.append(f"{key}: 刷新失败，已回退到最近缓存（stale）")

    ok_groups = sum(1 for rep in sources.values() if rep.get("ok"))
    if ok_groups == len(sources) and not errors:
        status = "ok"
    elif ok_groups > 0:
        status = "warn"
    else:
        status = "error"

    result: Dict[str, Any] = {
        "fetched_at": fetched_at,
        "status": status,
        "cached": False,
        "sources": sources,
        "data": data,
        "errors": errors,
    }
    if use_cache and cache_path is not None and ok_groups > 0:
        _save_ext_cache(cache_path, {
            "saved_at": now_epoch,
            "fetched_at": fetched_at,
            "status": status,
            "sources": sources,
            "data": data,
            "errors": errors,
        })
    return result


def datetime_now(tz_name: Optional[str] = None) -> datetime:
    """当前时间（带项目时区），供扩展快照测试/时间对齐使用。"""
    try:
        return datetime.now(get_tz(tz_name))
    except Exception:  # noqa: BLE001
        return datetime.now()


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


def _fmt_usd_big(value: Any) -> str:
    v = _to_float(value)
    if v is None:
        return "缺失"
    av = abs(v)
    if av >= 1e12:
        return f"{v / 1e12:,.2f} 万亿美元"
    if av >= 1e8:
        return f"{v / 1e8:,.1f} 亿美元"
    if av >= 1e4:
        return f"{v / 1e4:,.1f} 万美元"
    return f"{v:,.0f} 美元"


def _fmt_price_plain(value: Any) -> str:
    v = _to_float(value)
    if v is None:
        return "未获取"
    if abs(v) < 10:
        return f"{v:,.3f}"
    return f"{v:,.2f}"


def _format_extended_lines(ext: Any) -> Tuple[List[str], List[str]]:
    """把扩展快照格式化成【情绪与资金】与【宏观与跨市场】两组文本行。"""
    data = ext.get("data") if isinstance(ext, dict) and isinstance(ext.get("data"), dict) else {}
    senti: List[str] = []
    macro: List[str] = []
    fng = data.get("fear_greed")
    if isinstance(fng, dict):
        prev = fng.get("prev_value")
        senti.append(
            f"- 恐惧贪婪指数：{fng.get('value')}/100（{fng.get('classification_cn') or fng.get('classification') or '未知'}"
            + (f"，前值 {prev}" if prev is not None else "")
            + "）"
        )
    else:
        senti.append("- 恐惧贪婪指数：未获取，勿编造")
    glob = data.get("global")
    if isinstance(glob, dict):
        chg = glob.get("market_cap_change_24h_pct")
        senti.append(
            f"- 全球加密总市值：{_fmt_usd_big(glob.get('total_market_cap_usd'))}"
            + (f"（24h {_fmt_pct(chg, 2)}）" if chg is not None else "")
            + f"，24h 成交额：{_fmt_usd_big(glob.get('total_volume_24h_usd'))}"
        )
        btc_dom = glob.get("btc_dominance_pct")
        eth_dom = glob.get("eth_dominance_pct")
        senti.append(
            f"- BTC 市占率：{_fmt_pct(btc_dom, 1, signed=False)}"
            f"，ETH 市占率：{_fmt_pct(eth_dom, 1, signed=False)}"
        )
    else:
        senti.append("- 全球加密总市值 / BTC 市占率：未获取，勿编造")
        senti.append("- ETH 市占率：未获取，勿编造")
    stable = data.get("stablecoins")
    if isinstance(stable, dict):
        top = stable.get("top") or []
        top_txt = ""
        if isinstance(top, list) and top:
            top_txt = "；头部：" + "、".join(
                f"{x.get('symbol')} {_fmt_usd_big(x.get('usd'))}" for x in top[:3] if isinstance(x, dict)
            )
        senti.append(
            f"- 稳定币总市值：{_fmt_usd_big(stable.get('total_usd'))}"
            f"（24h {_fmt_pct(stable.get('change_1d_pct'), 2)}，7d {_fmt_pct(stable.get('change_7d_pct'), 2)}）"
            + top_txt
        )
    else:
        senti.append("- 稳定币总市值：未获取，勿编造")
    options = data.get("options") if isinstance(data.get("options"), dict) else {}
    for cur in ("BTC", "ETH"):
        opt = options.get(cur)
        if isinstance(opt, dict):
            bits = [f"未平仓 {_fmt_num(opt.get('total_open_interest'), 0)} 张"]
            if opt.get("total_open_interest_usd"):
                bits.append(f"名义约 {_fmt_usd_big(opt.get('total_open_interest_usd'))}")
            if opt.get("put_call_ratio") is not None:
                bits.append(f"Put/Call {float(opt.get('put_call_ratio')):.2f}")
            if opt.get("avg_iv_pct") is not None:
                bits.append(f"平均 IV {float(opt.get('avg_iv_pct')):.1f}%")
            if opt.get("max_pain") is not None:
                bits.append(
                    f"最近到期（{opt.get('nearest_expiry') or '未知'}）最大痛点 {_fmt_num(opt.get('max_pain'), 0)}"
                )
            senti.append(f"- {cur} 期权：" + "，".join(bits))
        else:
            senti.append(f"- {cur} 期权：未获取，勿编造")

    cross = data.get("cross_market") if isinstance(data.get("cross_market"), dict) else {}
    for key in CROSS_MARKET_ORDER:
        label = CROSS_MARKET_LABELS.get(key, key)
        item = cross.get(key)
        if not isinstance(item, dict):
            macro.append(f"- {label}（{key}）：未获取，勿编造")
            continue
        price = _to_float(item.get("price"))
        if key == "US10Y":
            price_txt = f"{price:.3f}%" if price is not None else "未获取"
        elif key == "DXY":
            price_txt = f"{price:,.3f}" if price is not None else "未获取"
        else:
            price_txt = _fmt_price_plain(price)
        chg = item.get("change_1d_pct")
        chg_txt = _fmt_pct(chg, 2) if chg is not None else "涨跌未获取"
        macro.append(f"- {label}（{key}）：{price_txt}（24h {chg_txt}）")
    return senti, macro


def format_snapshot_for_prompt(snap: Any) -> str:
    """把 fetch_market_snapshot 的结果格式化成简洁中文摘要（供 LLM prompt 使用）。

    按【加密盘面】【情绪与资金】【宏观与跨市场】分组；缺失项明确标「未获取，勿编造」。
    """
    if not isinstance(snap, dict) or not snap:
        return "行情快照不可用（未获取到数据）。"
    lines: List[str] = [f"行情快照（{snap.get('fetched_at') or '时间未知'}）："]
    lines.append("【加密盘面】")
    coins = snap.get("coins")
    if isinstance(coins, dict) and coins:
        for symbol, coin_snap in coins.items():
            if isinstance(coin_snap, dict):
                lines.extend(_format_coin_line(str(symbol), coin_snap))
    else:
        lines.append("各币种行情均缺失。")
    ext = snap.get("extended")
    senti, macro = _format_extended_lines(ext if isinstance(ext, dict) else None)
    lines.append("【情绪与资金】")
    lines.extend(senti)
    lines.append("【宏观与跨市场】")
    lines.extend(macro)
    top_errors = snap.get("errors") or []
    if top_errors:
        lines.append("数据缺失/错误汇总：" + "；".join(str(e) for e in top_errors))
    return "\n".join(lines)


__all__ = [
    "MarketError",
    "compute_sma",
    "compute_rsi_wilder",
    "compute_volume_change_pct",
    "parse_fear_greed",
    "parse_global",
    "parse_stablecoins",
    "parse_deribit_options",
    "parse_cross_market_cnbc",
    "parse_cross_market_yahoo",
    "fetch_market_snapshot",
    "fetch_extended_snapshot",
    "format_snapshot_for_prompt",
]
