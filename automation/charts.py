# -*- coding: utf-8 -*-
"""本地数据图卡片：统一深色金融风 HTML/SVG 模板 + 无头浏览器高清 PNG 渲染。

设计目标（纯标准库、零强制 pip 依赖）：
- 3 类互补卡片：
  1) ``market_snapshot`` / ``cross_market``：核心盘面卡或跨市场对比卡；
  2) ``sentiment_macro``：恐惧贪婪仪表盘 + BTC 市占率 + 稳定币 + 跨市场涨跌对照；
  3) ``timeline_or_angles``：事件时间线 / 核心要点（最多 3–4 个节点，防文字堆砌）。
- 固定 1080×1080 手机信息流一屏可读；中文字体优先 Microsoft YaHei / PingFang SC /
  Noto Sans CJK SC；全部动态文本 ``html.escape`` 转义；纯离线渲染（CSP default-src 'none'，
  无外链/外网字体/图片）。
- HTML -> PNG：自动探测本机 Chrome/Edge/Chromium headless，临时 HTML 文件 +
  ``--headless=new --screenshot=<out> --window-size=1080,1080``，并复用
  ``automation.media`` 与 ``automation.capture.is_blank_png`` 做非空/尺寸/非空白校验；
  失败时返回结构化错误，由 ``capture.capture_for_post`` 自动回退网页截图。

对外入口：
- ``plan_cards_for_post(post_row, snapshot, materials=..., outline=...)`` -> 2 张互补卡片
- ``render_card_html(kind, snapshot, post=None, ...)``
- ``find_headless_browser()``
- ``render_html_to_png(html_text, out_path, ...)``
"""

from __future__ import annotations

import html as _html
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from . import media as media_mod
from .market import CROSS_MARKET_LABELS, CROSS_MARKET_ORDER
from .rules import detect_primary_asset, extract_topic_tags

CARD_WIDTH = 1080
CARD_HEIGHT = 1080
DEFAULT_RENDER_TIMEOUT = 30.0
MIN_CARD_WIDTH = 600
MIN_CARD_HEIGHT = 400

CROSS_ASSETS = frozenset({"SPX", "NDX", "GOLD", "OIL", "DXY", "US10Y"})

UP_COLOR = "#4ade80"
DOWN_COLOR = "#f87171"
FLAT_COLOR = "#94a3b8"
AMBER = "#fbbf24"
CYAN = "#38bdf8"
VIOLET = "#a78bfa"


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------

def _e(value: Any) -> str:
    """HTML 转义（所有动态文本必须经过这里，防止注入不可信 HTML）。"""
    return _html.escape("" if value is None else str(value), quote=True)


def _clip(value: Any, limit: int) -> str:
    s = re.sub(r"\s+", " ", "" if value is None else str(value)).strip()
    if len(s) <= limit:
        return s
    return s[: max(0, limit - 1)] + "…"


def _f(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            v = float(value)
            return v if v == v and abs(v) != float("inf") else None
        except (TypeError, ValueError):
            return None
    s = str(value).strip().replace(",", "").replace("%", "").replace("+", "")
    if not s or s.upper() in ("UNCH", "N/A", "--", "NONE"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _fmt_price(value: Any, decimals: Optional[int] = None) -> str:
    v = _f(value)
    if v is None:
        return "未获取"
    av = abs(v)
    if decimals is None:
        if av >= 10000:
            decimals = 0
        elif av >= 1000:
            decimals = 1
        elif av >= 10:
            decimals = 2
        else:
            decimals = 4
    return f"{v:,.{decimals}f}"


def _fmt_pct(value: Any, decimals: int = 2) -> str:
    v = _f(value)
    if v is None:
        return "—"
    return f"{v:+.{decimals}f}%"


def _chg_class(value: Any) -> str:
    v = _f(value)
    if v is None:
        return "flat"
    if v > 0:
        return "up"
    if v < 0:
        return "down"
    return "flat"


def _chg_color(value: Any) -> str:
    v = _f(value)
    if v is None:
        return FLAT_COLOR
    return UP_COLOR if v > 0 else (DOWN_COLOR if v < 0 else FLAT_COLOR)


def _row_val(row: Any, key: str, default: Any = None) -> Any:
    if row is None:
        return default
    if isinstance(row, Mapping):
        return row.get(key, default)
    try:
        return row[key]
    except (KeyError, IndexError, TypeError):
        return default


def _post_blob(post: Any) -> str:
    parts: List[str] = []
    for key in ("final_text", "draft_text", "summary", "format_type", "topic_title", "first_hand_note"):
        val = _row_val(post, key)
        if val:
            parts.append(str(val))
    return "\n".join(parts)


def _coins(snapshot: Any) -> Dict[str, Any]:
    if not isinstance(snapshot, Mapping):
        return {}
    coins = snapshot.get("coins")
    return dict(coins) if isinstance(coins, Mapping) else {}


def _ext_data(snapshot: Any) -> Dict[str, Any]:
    if not isinstance(snapshot, Mapping):
        return {}
    ext = snapshot.get("extended")
    if isinstance(ext, Mapping) and isinstance(ext.get("data"), Mapping):
        return dict(ext["data"])
    if isinstance(ext, Mapping):
        return dict(ext)
    return {}


def _cross(snapshot: Any) -> Dict[str, Any]:
    data = _ext_data(snapshot)
    cross = data.get("cross_market")
    return dict(cross) if isinstance(cross, Mapping) else {}


def _snapshot_time(snapshot: Any) -> str:
    if not isinstance(snapshot, Mapping):
        return "时间未知"
    raw = str(snapshot.get("fetched_at") or "")
    return raw.replace("T", " ")[:16] if raw else "时间未知"


def _change_pill(value: Any) -> str:
    v = _f(value)
    cls = _chg_class(v)
    arrow = "▲" if v is not None and v > 0 else ("▼" if v is not None and v < 0 else "•")
    return f'<span class="chg {cls}">{arrow} {_e(_fmt_pct(v, 2))}</span>'


# ---------------------------------------------------------------------------
# 统一 CSS
# ---------------------------------------------------------------------------

_BASE_CSS = """
*{box-sizing:border-box;}
html,body{margin:0;padding:0;width:1080px;height:1080px;overflow:hidden;background:#070d1a;}
body{
  font-family:"Microsoft YaHei","PingFang SC","Noto Sans CJK SC","Hiragino Sans GB","Segoe UI",Arial,sans-serif;
  color:#e8eefc;-webkit-font-smoothing:antialiased;
}
.canvas{
  position:relative;width:1080px;height:1080px;padding:44px 50px 32px;
  background:
    radial-gradient(circle at 86% 8%, rgba(56,189,248,.18), transparent 34%),
    radial-gradient(circle at 8% 96%, rgba(167,139,250,.14), transparent 36%),
    linear-gradient(155deg,#0a1224 0%,#0c1730 52%,#09111f 100%);
  display:flex;flex-direction:column;gap:16px;overflow:hidden;
}
.canvas:before{
  content:"";position:absolute;inset:0;pointer-events:none;
  background-image:linear-gradient(rgba(148,163,184,.045) 1px,transparent 1px),
    linear-gradient(90deg,rgba(148,163,184,.045) 1px,transparent 1px);
  background-size:60px 60px;
}
.topbar{display:flex;justify-content:space-between;align-items:center;position:relative;z-index:1;}
.brand{display:flex;align-items:center;gap:14px;font-size:22px;letter-spacing:1px;color:#b8c7e6;font-weight:700;}
.brand .dot{width:14px;height:14px;border-radius:50%;background:linear-gradient(135deg,#38bdf8,#818cf8);box-shadow:0 0 18px rgba(56,189,248,.75);}
.ts{font-size:19px;color:#8ea3c8;letter-spacing:.4px;}
.title-row{display:flex;align-items:flex-end;justify-content:space-between;gap:18px;position:relative;z-index:1;}
.h1{font-size:46px;line-height:1.08;font-weight:800;letter-spacing:1px;}
.h1 small{font-size:22px;color:#9fb2d6;font-weight:600;margin-left:14px;letter-spacing:.5px;}
.subline{font-size:20px;color:#9fb2d6;margin-top:6px;max-width:860px;line-height:1.35;
  display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;}
.pill{display:inline-flex;align-items:center;gap:8px;padding:8px 16px;border-radius:999px;font-size:19px;font-weight:700;
  background:rgba(56,189,248,.12);border:1px solid rgba(56,189,248,.35);color:#7dd3fc;white-space:nowrap;}
.panel{
  position:relative;z-index:1;background:rgba(15,26,48,.78);border:1px solid rgba(148,163,184,.2);
  border-radius:24px;padding:22px 26px;box-shadow:0 18px 50px rgba(2,6,18,.35);
}
.hero{display:flex;justify-content:space-between;gap:28px;align-items:center;}
.hero-left{flex:0 0 auto;}
.asset-name{font-size:25px;color:#a9bbdd;font-weight:700;letter-spacing:.5px;}
.price{font-size:96px;font-weight:900;line-height:1.02;letter-spacing:-1px;margin-top:2px;font-variant-numeric:tabular-nums;}
.chg{display:inline-block;padding:8px 16px;border-radius:14px;font-size:26px;font-weight:800;font-variant-numeric:tabular-nums;}
.chg.up{color:#052e16;background:linear-gradient(135deg,#86efac,#4ade80);}
.chg.down{color:#450a0a;background:linear-gradient(135deg,#fca5a5,#f87171);}
.chg.flat{color:#dbe7ff;background:rgba(148,163,184,.25);}
.hero-right{flex:1;min-width:0;}
.range-head{display:flex;justify-content:space-between;font-size:20px;color:#93a7cc;margin-bottom:10px;}
.range-track{position:relative;height:20px;border-radius:999px;background:rgba(148,163,184,.18);overflow:visible;}
.range-fill{position:absolute;left:0;top:0;bottom:0;border-radius:999px;background:linear-gradient(90deg,rgba(248,113,113,.55),rgba(251,191,36,.55),rgba(74,222,128,.55));}
.range-marker{position:absolute;top:50%;width:30px;height:30px;border-radius:50%;transform:translate(-50%,-50%);
  background:#e8f2ff;border:5px solid #38bdf8;box-shadow:0 0 0 6px rgba(56,189,248,.22),0 0 24px rgba(56,189,248,.6);}
.range-labels{display:flex;justify-content:space-between;margin-top:14px;font-size:21px;color:#a9bbdd;font-variant-numeric:tabular-nums;}
.range-note{font-size:19px;color:#7f93b8;margin-top:12px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;}
.grid{display:grid;grid-template-columns:repeat(3,1fr);gap:14px;position:relative;z-index:1;}
.grid>*{min-width:0;}
.grid.two{grid-template-columns:repeat(2,1fr);}
.grid.four{grid-template-columns:repeat(4,1fr);gap:12px;}
.tile{background:rgba(15,26,48,.76);border:1px solid rgba(148,163,184,.18);border-radius:20px;padding:16px 20px;min-width:0;}
.tile-label{font-size:18px;color:#8ea3c8;font-weight:600;letter-spacing:.3px;}
.tile-val{font-size:30px;font-weight:800;margin-top:5px;font-variant-numeric:tabular-nums;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;}
.tile-val.sm{font-size:28px;}
.tile-sub{font-size:17px;color:#8ea3c8;margin-top:4px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;}
.up{color:#4ade80;} .down{color:#f87171;} .flat{color:#94a3b8;} .amber{color:#fbbf24;} .cyan{color:#38bdf8;}
.rows{display:flex;flex-direction:column;gap:9px;}
.rows-compact .row{font-size:19px;gap:12px;}
.row{display:flex;align-items:center;justify-content:space-between;gap:16px;font-size:22px;}
.row-label{color:#a9bbdd;white-space:nowrap;}
.row-val{font-weight:700;font-variant-numeric:tabular-nums;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;}
.gauge-wrap{display:flex;align-items:center;gap:30px;}
.gauge-num{font-size:76px;font-weight:900;line-height:1;font-variant-numeric:tabular-nums;}
.gauge-num small{font-size:26px;color:#93a7cc;font-weight:600;margin-left:6px;}
.gauge-side{flex:1;min-width:0;}
.gauge-cls{font-size:26px;font-weight:800;margin-bottom:10px;}
.gauge{position:relative;height:22px;border-radius:999px;overflow:visible;
  background:linear-gradient(90deg,#ef4444 0%,#f97316 22%,#eab308 42%,#64748b 52%,#84cc16 66%,#22c55e 86%,#16a34a 100%);}
.gauge-mark{position:absolute;top:50%;width:30px;height:30px;border-radius:50%;transform:translate(-50%,-50%);
  background:#fff;border:5px solid #0b1220;box-shadow:0 0 0 4px rgba(255,255,255,.28),0 4px 18px rgba(0,0,0,.5);}
.gauge-labels{display:flex;justify-content:space-between;margin-top:9px;font-size:17px;color:#8ea3c8;}
.ring-wrap{display:flex;align-items:center;gap:24px;}
.ring-wrap svg{flex:0 0 auto;}
.ring-center{font-size:30px;font-weight:900;fill:#e8eefc;}
.ring-center-sub{font-size:16px;fill:#8ea3c8;}
.mini-grid{display:grid;grid-template-columns:repeat(4,1fr);gap:10px;}
.mini{background:rgba(15,26,48,.76);border:1px solid rgba(148,163,184,.16);border-radius:16px;padding:11px 14px;min-width:0;}
.mini-label{font-size:16px;color:#8ea3c8;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;}
.mini-val{font-size:22px;font-weight:800;margin-top:4px;font-variant-numeric:tabular-nums;white-space:nowrap;}
.mini-chg{font-size:17px;font-weight:700;margin-top:2px;font-variant-numeric:tabular-nums;}
.cross-tile{background:rgba(15,26,48,.78);border:1px solid rgba(148,163,184,.18);border-radius:22px;padding:18px 20px;min-width:0;}
.cross-name{font-size:19px;color:#9fb2d6;font-weight:700;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;}
.cross-price{font-size:32px;font-weight:800;margin-top:6px;font-variant-numeric:tabular-nums;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;}
.cross-chg{font-size:21px;font-weight:700;margin-top:4px;font-variant-numeric:tabular-nums;}
.timeline{display:flex;flex-direction:column;gap:14px;position:relative;z-index:1;flex:1;}
.node{display:flex;gap:22px;align-items:stretch;background:rgba(15,26,48,.76);border:1px solid rgba(148,163,184,.18);
  border-radius:22px;padding:20px 24px;min-height:0;}
.node-idx{flex:0 0 46px;height:46px;border-radius:16px;display:flex;align-items:center;justify-content:center;
  font-size:25px;font-weight:900;color:#061124;background:linear-gradient(135deg,#7dd3fc,#818cf8);}
.node-body{flex:1;min-width:0;}
.node-time{font-size:18px;color:#7dd3fc;font-weight:700;letter-spacing:.3px;margin-bottom:4px;}
.node-title{font-size:25px;font-weight:800;line-height:1.25;overflow:hidden;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;}
.node-sub{font-size:19px;color:#9fb2d6;margin-top:6px;line-height:1.35;overflow:hidden;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;}
.footer{margin-top:auto;display:flex;justify-content:space-between;align-items:center;gap:20px;
  font-size:17px;color:#7186ab;position:relative;z-index:1;padding-top:4px;}
.footer .right{white-space:nowrap;}
.note-bar{position:relative;z-index:1;font-size:19px;color:#9fb2d6;background:rgba(56,189,248,.08);
  border:1px solid rgba(56,189,248,.22);border-radius:16px;padding:11px 18px;line-height:1.35;}
.spacer{flex:1;}
"""


def _page(title: str, body_html: str, footer_right: str = "") -> str:
    """包裹成 1080×1080 离线 HTML 文档（CSP 禁止任何网络资源加载）。"""
    return (
        "<!DOCTYPE html>\n"
        '<html lang="zh-CN"><head><meta charset="utf-8">'
        '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; style-src \'unsafe-inline\'; img-src data:">'
        f"<title>{_e(title)}</title><style>{_BASE_CSS}</style></head><body>"
        f'<div class="canvas">{body_html}'
        '<div class="footer"><div>OKX 星球 · 数据卡片（自动生成，仅作信息参考）</div>'
        f'<div class="right">{_e(footer_right)}</div></div>'
        "</div></body></html>"
    )


def _topbar(subtitle: str = "") -> str:
    return (
        '<div class="topbar">'
        '<div class="brand"><span class="dot"></span>OKX 星球 · 盘面数据</div>'
        f'<div class="ts">{_e(subtitle)}</div>'
        "</div>"
    )


def _coin_snap(coins: Mapping[str, Any], symbol: str) -> Dict[str, Any]:
    item = coins.get(symbol)
    return dict(item) if isinstance(item, Mapping) else {}


def _ticker(coin: Mapping[str, Any]) -> Dict[str, Any]:
    t = coin.get("ticker") if isinstance(coin, Mapping) else None
    return dict(t) if isinstance(t, Mapping) else {}


def _ind(coin: Mapping[str, Any]) -> Dict[str, Any]:
    t = coin.get("indicators_4h") if isinstance(coin, Mapping) else None
    return dict(t) if isinstance(t, Mapping) else {}


# ---------------------------------------------------------------------------
# 1) 核心盘面卡 / 跨市场对比卡
# ---------------------------------------------------------------------------

def _build_crypto_market_html(snapshot: Any, post: Any, primary: str) -> str:
    coins = _coins(snapshot)
    if primary not in ("BTC", "ETH"):
        primary = "BTC" if "BTC" in coins else ("ETH" if "ETH" in coins else primary)
    other = "ETH" if primary == "BTC" else "BTC"
    coin = _coin_snap(coins, primary)
    ticker = _ticker(coin)
    ind = _ind(coin)
    last = _f(ticker.get("last"))
    change = _f(ticker.get("change_24h_pct"))
    high = _f(ticker.get("high24h"))
    low = _f(ticker.get("low24h"))
    ok = bool(coin.get("ok")) and last is not None

    pos_pct = 50.0
    if ok and high is not None and low is not None and high > low:
        pos_pct = max(0.0, min(100.0, (last - low) / (high - low) * 100.0))

    fmt = str(_row_val(post, "format_type") or "").strip()
    subtitle = _clip(_row_val(post, "summary") or fmt or "", 58)
    title_line = f'{_e(primary)} 盘面速览<small>{_e(_clip(fmt, 18) or "核心指标")}</small>'

    price_html = _fmt_price(last, 0 if (last is not None and last >= 10000) else (1 if last is not None and last >= 1000 else 2)) if ok else "未获取"
    chg_html = (
        _change_pill(change) if ok and change is not None
        else '<span class="chg flat">• 涨跌未获取</span>'
    )
    range_html = ""
    if ok and high is not None and low is not None:
        range_html = (
            '<div class="range-head"><span>24h 区间</span>'
            f'<span>当前位置 {pos_pct:.0f}%</span></div>'
            '<div class="range-track"><div class="range-fill" style="width:100%"></div>'
            f'<div class="range-marker" style="left:{pos_pct:.1f}%"></div></div>'
            f'<div class="range-labels"><span>低 {_e(_fmt_price(low))}</span>'
            f'<span>高 {_e(_fmt_price(high))}</span></div>'
        )
    else:
        range_html = '<div class="range-head"><span>24h 区间</span><span>未获取</span></div>'

    fr = coin.get("funding_rate") if isinstance(coin.get("funding_rate"), Mapping) else {}
    oi = coin.get("open_interest") if isinstance(coin.get("open_interest"), Mapping) else {}
    vol = coin.get("volume_1h") if isinstance(coin.get("volume_1h"), Mapping) else {}
    oi_ccy = _f(oi.get("oi_ccy")) if oi else None
    oi_usd = None
    if oi_ccy is not None and last is not None and last > 0:
        oi_usd = oi_ccy * last
    rsi_val = _f(ind.get("rsi14"))
    rsi_cls = "down" if (rsi_val is not None and rsi_val >= 70) else ("up" if (rsi_val is not None and rsi_val <= 30) else "cyan")
    funding_pct = _f(fr.get("rate_pct")) if fr else None
    funding_cls = "up" if (funding_pct is not None and funding_pct > 0) else ("down" if (funding_pct is not None and funding_pct < 0) else "flat")

    tiles = [
        ("4h MA20", _fmt_price(ind.get("ma20")), "短期均线", "cyan"),
        ("4h MA60", _fmt_price(ind.get("ma60")), "中期均线", "amber"),
        ("RSI14", f"{rsi_val:.1f}" if rsi_val is not None else "未获取",
         "超买≥70 / 超卖≤30" if rsi_val is not None else "数据缺失", rsi_cls),
        ("资金费率", _fmt_pct(funding_pct, 4) if funding_pct is not None else "未获取",
         "永续合约" if funding_pct is not None else "数据缺失", funding_cls),
        ("持仓量", f"{oi_ccy:,.0f} 枚" if oi_ccy is not None else "未获取",
         f"约 {oi_usd / 1e8:,.2f} 亿美元" if oi_usd else "名义价值未获取", "amber"),
        ("24h 成交量变化", _fmt_pct(vol.get("change_pct"), 1) if vol.get("change_pct") is not None else "未获取",
         "近24h vs 前24h", _chg_class(vol.get("change_pct"))),
    ]
    tiles_html = "".join(
        f'<div class="tile"><div class="tile-label">{_e(label)}</div>'
        f'<div class="tile-val {_e(cls)}">{_e(val)}</div>'
        f'<div class="tile-sub">{_e(sub)}</div></div>'
        for label, val, sub, cls in tiles
    )

    other_coin = _coin_snap(coins, other)
    other_t = _ticker(other_coin)
    other_ok = bool(other_coin.get("ok")) and _f(other_t.get("last")) is not None
    other_html = ""
    if other_ok:
        other_html = (
            '<div class="panel" style="padding:18px 24px;display:flex;align-items:center;justify-content:space-between;gap:18px;">'
            f'<div class="row-label" style="font-size:22px;">{_e(other)} 现价 '
            f'<b style="color:#e8eefc;font-size:27px;">{_e(_fmt_price(other_t.get("last")))}</b></div>'
            f'<div>{_change_pill(other_t.get("change_24h_pct"))}</div>'
            "</div>"
        )
    # 底部信息栏：不再重复副标题/角度，改为展示与顶部互补的资金面速览；无可用数据则隐藏
    note = ""
    note_bits: List[str] = []
    if funding_pct is not None:
        if funding_pct < 0:
            fr_dir = "空头付费"
        elif funding_pct > 0:
            fr_dir = "多头付费"
        else:
            fr_dir = "持平"
        note_bits.append(f"费率 {_fmt_pct(funding_pct, 4)}（{fr_dir}）")
    vol_chg = _f(vol.get("change_pct"))
    if vol_chg is not None:
        note_bits.append(f"24h 量能 {_fmt_pct(vol_chg, 1)}")
    if rsi_val is not None:
        note_bits.append(f"RSI {rsi_val:.1f}")
    if note_bits:
        note = f'<div class="note-bar">资金面速览：{_e(" · ".join(note_bits))}</div>'

    body = (
        _topbar(_snapshot_time(snapshot))
        + f'<div class="title-row"><div><div class="h1">{title_line}</div>'
          f'<div class="subline">{_e(subtitle or "BTC/ETH 核心盘面与资金指标")}</div></div>'
          f'<span class="pill">主资产 {_e(primary)}</span></div>'
        + '<div class="panel hero"><div class="hero-left">'
          f'<div class="asset-name">{_e(primary)} / USDT 现价</div>'
          f'<div class="price">{_e(price_html)}</div>{chg_html}</div>'
          f'<div class="hero-right">{range_html}'
          f'<div class="range-note">数据源：OKX 公开行情 · {_e(_snapshot_time(snapshot))}</div></div></div>'
        + f'<div class="grid">{tiles_html}</div>'
        + other_html
        + ('<div class="spacer"></div>' if not note else "")
        + note
    )
    return _page(f"{primary} 盘面速览", body, _snapshot_time(snapshot))


def _build_cross_market_html(snapshot: Any, post: Any) -> str:
    cross = _cross(snapshot)
    coins = _coins(snapshot)
    fmt = str(_row_val(post, "format_type") or "").strip()
    subtitle = _clip(_row_val(post, "summary") or fmt or "跨市场联动与加密影响", 58)
    tiles: List[str] = []
    for key in CROSS_MARKET_ORDER:
        label = CROSS_MARKET_LABELS.get(key, key)
        item = cross.get(key) if isinstance(cross, Mapping) else None
        if not isinstance(item, Mapping):
            tiles.append(
                f'<div class="cross-tile"><div class="cross-name">{_e(label)} · {_e(key)}</div>'
                f'<div class="cross-price flat">未获取</div>'
                f'<div class="cross-chg flat">数据缺失</div></div>'
            )
            continue
        price = _f(item.get("price"))
        chg = _f(item.get("change_1d_pct"))
        if key == "US10Y":
            price_txt = f"{price:.3f}%" if price is not None else "未获取"
        elif key == "DXY":
            price_txt = f"{price:,.3f}" if price is not None else "未获取"
        else:
            price_txt = _fmt_price(price)
        color = _chg_color(chg)
        chg_txt = ("24h " + _fmt_pct(chg, 2)) if chg is not None else "24h —"
        tiles.append(
            f'<div class="cross-tile"><div class="cross-name">{_e(label)} · {_e(key)}</div>'
            f'<div class="cross-price">{_e(price_txt)}</div>'
            f'<div class="cross-chg" style="color:{color};">{_e(chg_txt)}</div></div>'
        )
    # 填充到 8 格（7 个跨市场 + BTC/ETH 合并卡）
    btc = _coin_snap(coins, "BTC")
    eth = _coin_snap(coins, "ETH")
    bt, et = _ticker(btc), _ticker(eth)
    btc_txt = f'{_fmt_price(bt.get("last"))} {_fmt_pct(bt.get("change_24h_pct"), 2)}' if _f(bt.get("last")) is not None else "未获取"
    eth_txt = f'{_fmt_price(et.get("last"))} {_fmt_pct(et.get("change_24h_pct"), 2)}' if _f(et.get("last")) is not None else "未获取"
    tiles.append(
        '<div class="cross-tile" style="border-color:rgba(56,189,248,.35);">'
        '<div class="cross-name">加密基准 · BTC / ETH</div>'
        f'<div class="cross-price" style="font-size:25px;">BTC {_e(btc_txt)}</div>'
        f'<div class="cross-chg" style="color:#9fb2d6;font-size:19px;">ETH {_e(eth_txt)}</div></div>'
    )
    grid = f'<div class="grid two" style="gap:16px;">{"".join(tiles)}</div>'
    # 去重后的简洁来源标注（避免把同一 provider 重复打印 7 遍并截断）
    providers: List[str] = []
    for key in CROSS_MARKET_ORDER:
        item = cross.get(key) if isinstance(cross, Mapping) else None
        if not isinstance(item, Mapping):
            continue
        raw_prov = str(item.get("provider") or "").strip().lower()
        prov_label = {"cnbc": "CNBC", "yahoo": "Yahoo Finance"}.get(
            raw_prov, _clip(raw_prov.upper(), 20) if raw_prov else "公开"
        )
        if prov_label and prov_label not in providers:
            providers.append(prov_label)
    if providers:
        source_line = f"数据来源：{' / '.join(providers[:3])} 公开报价 · 仅供参考"
    else:
        source_line = "跨市场数据未获取，勿编造 · 仅供参考"
    note = f'<div class="note-bar">{_e(source_line)}</div>'
    body = (
        _topbar(_snapshot_time(snapshot))
        + f'<div class="title-row"><div><div class="h1">跨市场联动<small>{_e(_clip(fmt, 18) or "宏观与风险资产")}</small></div>'
          f'<div class="subline">{_e(subtitle)}</div></div><span class="pill">跨市场对比</span></div>'
        + grid
        + '<div class="spacer"></div>'
        + note
    )
    return _page("跨市场联动", body, _snapshot_time(snapshot))


def build_market_snapshot_card(
    snapshot: Any,
    post: Any = None,
    *,
    force_cross: bool = False,
) -> str:
    """核心盘面卡（BTC/ETH）或跨市场对比卡。"""
    blob = _post_blob(post)
    primary = detect_primary_asset(blob) or "BTC"
    if force_cross or primary in CROSS_ASSETS:
        return _build_cross_market_html(snapshot, post)
    return _build_crypto_market_html(snapshot, post, primary)


# ---------------------------------------------------------------------------
# 2) 情绪与宏观卡
# ---------------------------------------------------------------------------

def build_sentiment_macro_card(snapshot: Any, post: Any = None) -> str:
    data = _ext_data(snapshot)
    fng = data.get("fear_greed") if isinstance(data, Mapping) else None
    glob = data.get("global") if isinstance(data, Mapping) else None
    stable = data.get("stablecoins") if isinstance(data, Mapping) else None
    cross = data.get("cross_market") if isinstance(data, Mapping) else {}
    if not isinstance(cross, Mapping):
        cross = {}

    title_small = _clip(_row_val(post, "format_type") or "情绪与资金", 16)
    subtitle = _clip(_row_val(post, "summary") or "恐惧贪婪、资金面与跨市场风险偏好", 58)

    # F&G 仪表盘
    if isinstance(fng, Mapping) and _f(fng.get("value")) is not None:
        fng_val = max(0, min(100, int(round(_f(fng.get("value")) or 0))))
        cls_cn = str(fng.get("classification_cn") or fng.get("classification") or "未知")
        if fng_val <= 25:
            fng_color, fng_word = "#f87171", "极度恐惧"
        elif fng_val <= 45:
            fng_color, fng_word = "#fb923c", "恐惧"
        elif fng_val < 55:
            fng_color, fng_word = "#cbd5e1", "中性"
        elif fng_val < 75:
            fng_color, fng_word = "#a3e635", "贪婪"
        else:
            fng_color, fng_word = "#4ade80", "极度贪婪"
        prev = _f(fng.get("prev_value"))
        prev_txt = f"（前值 {int(prev)}）" if prev is not None else ""
        fng_html = (
            '<div class="panel"><div class="gauge-wrap"><div class="gauge-num" style="color:'
            + fng_color + f';">{fng_val}<small>/100</small></div><div class="gauge-side">'
            f'<div class="gauge-cls" style="color:{fng_color};">恐惧贪婪指数 · {_e(cls_cn)} {_e(prev_txt)}</div>'
            '<div class="gauge"><div class="gauge-mark" style="left:'
            + f'{fng_val}%;"></div></div>'
            '<div class="gauge-labels"><span>0 极度恐惧</span><span>50 中性</span><span>100 极度贪婪</span></div>'
            "</div></div></div>"
        )
    else:
        fng_html = (
            '<div class="panel"><div class="gauge-wrap"><div class="gauge-num flat">—</div>'
            '<div class="gauge-side"><div class="gauge-cls flat">恐惧贪婪指数：未获取，勿编造</div>'
            '<div class="gauge" style="opacity:.28;"></div>'
            '<div class="gauge-labels"><span>0</span><span>50</span><span>100</span></div></div></div></div>'
        )

    # BTC 市占率环形
    btc_dom = _f(glob.get("btc_dominance_pct")) if isinstance(glob, Mapping) else None
    eth_dom = _f(glob.get("eth_dominance_pct")) if isinstance(glob, Mapping) else None
    ring_r = 58
    circ = 2 * 3.141592653589793 * ring_r
    dom_pct = max(0.0, min(100.0, btc_dom if btc_dom is not None else 0.0))
    dash = circ * dom_pct / 100.0
    ring_svg = (
        f'<svg width="132" height="132" viewBox="0 0 146 146">'
        f'<circle cx="73" cy="73" r="{ring_r}" fill="none" stroke="rgba(148,163,184,.18)" stroke-width="15"/>'
        f'<circle cx="73" cy="73" r="{ring_r}" fill="none" stroke="url(#domGrad)" stroke-width="15" '
        f'stroke-linecap="round" stroke-dasharray="{dash:.1f} {circ:.1f}" transform="rotate(-90 73 73)"/>'
        '<defs><linearGradient id="domGrad" x1="0" y1="0" x2="1" y2="1">'
        '<stop offset="0%" stop-color="#38bdf8"/><stop offset="100%" stop-color="#818cf8"/>'
        "</linearGradient></defs>"
        f'<text x="73" y="80" text-anchor="middle" class="ring-center">'
        f'{"未获取" if btc_dom is None else f"{btc_dom:.1f}%"}</text>'
        '<text x="73" y="99" text-anchor="middle" class="ring-center-sub">BTC 市占率</text></svg>'
    )
    eth_txt = f"{eth_dom:.1f}%" if eth_dom is not None else "未获取"
    dom_html = (
        '<div class="panel" style="display:flex;align-items:center;gap:20px;">'
        f'<div class="ring-wrap" style="flex:0 0 auto;">{ring_svg}</div>'
        '<div style="flex:1;min-width:0;" class="rows rows-compact">'
        f'<div class="row"><span class="row-label">ETH 市占率</span>'
        f'<span class="row-val" style="color:#a78bfa;">{_e(eth_txt)}</span></div>'
        f'<div class="row"><span class="row-label">加密总市值</span>'
        f'<span class="row-val cyan">{_fmt_big_usd(glob.get("total_market_cap_usd") if isinstance(glob, Mapping) else None)}</span></div>'
        f'<div class="row"><span class="row-label">24h 成交额</span>'
        f'<span class="row-val">{_fmt_big_usd(glob.get("total_volume_24h_usd") if isinstance(glob, Mapping) else None)}</span></div>'
        f'<div class="row"><span class="row-label">总市值 24h 变化</span>'
        f'<span class="row-val" style="color:{_chg_color(glob.get("market_cap_change_24h_pct") if isinstance(glob, Mapping) else None)};">'
        f'{_e(_fmt_pct(glob.get("market_cap_change_24h_pct") if isinstance(glob, Mapping) else None, 2))}</span></div>'
        "</div></div>"
    )

    # 稳定币
    if isinstance(stable, Mapping) and _f(stable.get("total_usd")) is not None:
        top = stable.get("top") if isinstance(stable.get("top"), list) else []
        top_txt = " · ".join(
            f"{x.get('symbol')} {_fmt_big_usd_short(x.get('usd'))}" for x in top[:2] if isinstance(x, Mapping)
        )
        stable_html = (
            '<div class="panel"><div class="tile-label">稳定币总市值（流动性池）</div>'
            f'<div class="tile-val cyan" style="font-size:38px;">{_e(_fmt_big_usd(stable.get("total_usd")))}</div>'
            '<div class="rows" style="margin-top:10px;">'
            f'<div class="row"><span class="row-label">24h 变化 <b style="color:{_chg_color(stable.get("change_1d_pct"))};">'
            f'{_e(_fmt_pct(stable.get("change_1d_pct"), 2))}</b></span>'
            f'<span class="row-val">7d <b style="color:{_chg_color(stable.get("change_7d_pct"))};">{_e(_fmt_pct(stable.get("change_7d_pct"), 2))}</b></span></div>'
            f'<div class="tile-sub">{_e(top_txt or "头部稳定币数据缺失")}</div>'
            '<div class="tile-sub" style="white-space:normal;line-height:1.35;">'
            '数据源：Alternative.me/CoinGecko/DefiLlama</div></div></div>'
        )
    else:
        stable_html = (
            '<div class="panel"><div class="tile-label">稳定币总市值</div>'
            '<div class="tile-val flat" style="font-size:32px;">未获取，勿编造</div>'
            '<div class="tile-sub">稳定币数据不可用</div></div>'
        )

    mini_html = []
    for key in ("SPX", "GOLD", "WTI", "US10Y", "DXY", "NDX", "BRENT", "BTC"):
        if key == "BTC":
            coin = _coin_snap(_coins(snapshot), "BTC")
            t = _ticker(coin)
            if bool(coin.get("ok")) and _f(t.get("last")) is not None:
                mini_html.append(
                    '<div class="mini" style="border-color:rgba(56,189,248,.32);">'
                    '<div class="mini-label">BTC 24h</div>'
                    f'<div class="mini-val">{_e(_fmt_price(t.get("last")))}</div>'
                    f'<div class="mini-chg" style="color:{_chg_color(t.get("change_24h_pct"))};">{_e(_fmt_pct(t.get("change_24h_pct"), 2))}</div></div>'
                )
            else:
                mini_html.append(
                    '<div class="mini"><div class="mini-label">BTC 24h</div>'
                    '<div class="mini-val flat" style="font-size:20px;">未获取</div>'
                    '<div class="mini-chg flat">勿编造</div></div>'
                )
            continue
        label = CROSS_MARKET_LABELS.get(key, key)
        item = cross.get(key)
        if isinstance(item, Mapping) and _f(item.get("price")) is not None:
            price = _f(item.get("price"))
            if key == "US10Y":
                p_txt = f"{price:.3f}%"
            elif key == "DXY":
                p_txt = f"{price:,.2f}"
            else:
                p_txt = _fmt_price(price)
            chg = _f(item.get("change_1d_pct"))
            mini_html.append(
                f'<div class="mini"><div class="mini-label">{_e(label)}</div>'
                f'<div class="mini-val">{_e(p_txt)}</div>'
                f'<div class="mini-chg" style="color:{_chg_color(chg)};">{_e(_fmt_pct(chg, 2)) if chg is not None else "—"}</div></div>'
            )
        else:
            mini_html.append(
                f'<div class="mini"><div class="mini-label">{_e(label)}</div>'
                '<div class="mini-val flat" style="font-size:20px;">未获取</div>'
                '<div class="mini-chg flat">勿编造</div></div>'
            )

    body = (
        _topbar(_snapshot_time(snapshot))
        + f'<div class="title-row"><div><div class="h1">情绪与宏观<small>{_e(title_small)}</small></div>'
          f'<div class="subline">{_e(subtitle)}</div></div><span class="pill">资金与风险偏好</span></div>'
        + fng_html
        + '<div class="grid two">' + dom_html + stable_html + "</div>"
        + '<div class="panel" style="padding:18px 22px;"><div class="tile-label" style="margin-bottom:11px;">跨市场风险偏好速览（24h）</div>'
        + f'<div class="mini-grid">{"".join(mini_html[:8])}</div></div>'
        + '<div class="spacer"></div>'
    )
    return _page("情绪与宏观", body, _snapshot_time(snapshot))


def _fmt_big_usd(value: Any) -> str:
    v = _f(value)
    if v is None:
        return "未获取"
    av = abs(v)
    if av >= 1e12:
        return f"{v / 1e12:,.2f} 万亿美元"
    if av >= 1e8:
        return f"{v / 1e8:,.1f} 亿美元"
    if av >= 1e4:
        return f"{v / 1e4:,.1f} 万美元"
    return f"{v:,.0f} 美元"


def _fmt_big_usd_short(value: Any) -> str:
    """紧凑金额（用于卡片窄栏，避免长单位被截断）。"""
    v = _f(value)
    if v is None:
        return "未获取"
    av = abs(v)
    if av >= 1e12:
        return f"{v / 1e12:,.2f} 万亿"
    if av >= 1e8:
        return f"{v / 1e8:,.1f} 亿"
    if av >= 1e4:
        return f"{v / 1e4:,.1f} 万"
    return f"{v:,.0f}"


# ---------------------------------------------------------------------------
# 3) 时间线 / 核心要点卡
# ---------------------------------------------------------------------------

def _node_text(value: Any) -> str:
    """把大纲字段（字符串或列表）整理成单行文本，避免列表被 str() 成 ['...']。"""
    if isinstance(value, (list, tuple)):
        return "；".join(str(x).strip() for x in value if str(x).strip())
    return str(value or "").strip()


def _outline_nodes(outline: Any) -> List[Dict[str, str]]:
    if isinstance(outline, (list, tuple)):
        outline = {"sections": list(outline)}
    if not isinstance(outline, Mapping):
        return []
    sections = outline.get("sections")
    nodes: List[Dict[str, str]] = []
    if isinstance(sections, list):
        for idx, sec in enumerate(sections, start=1):
            if not isinstance(sec, Mapping):
                continue
            role = _node_text(sec.get("role")) or f"第 {idx} 段"
            points = _node_text(sec.get("points") or sec.get("text"))
            data = _node_text(sec.get("data"))
            sub = points if not data else f"{points}｜数据：{data}" if points else f"数据：{data}"
            if not sub.strip():
                continue
            # 左侧数字圆标已表达顺序，不再重复英文 STEP 1/2/3/4
            nodes.append({
                "time": "",
                "title": _clip(role, 34),
                "sub": _clip(sub, 62),
            })
            if len(nodes) >= 4:
                break
    if not nodes:
        hook = _node_text(outline.get("opening_hook"))
        angles = outline.get("data_angles") if isinstance(outline.get("data_angles"), list) else []
        if hook:
            nodes.append({"time": "钩子", "title": _clip(hook, 34), "sub": "开篇判断"})
        for idx, ang in enumerate(angles[:3], start=1):
            nodes.append({"time": f"角度 {idx}", "title": _clip(_node_text(ang), 34), "sub": "数据切入点"})
    return nodes[:4]


def _material_nodes(materials: Any) -> List[Dict[str, str]]:
    nodes: List[Dict[str, str]] = []
    items = list(materials) if isinstance(materials, (list, tuple)) else []

    # 按发布时间/评分优先，最多 4 个
    def _sort_key(m: Any) -> Tuple[str, float]:
        if not isinstance(m, Mapping):
            return ("", 0.0)
        when = str(m.get("published_at") or m.get("fetched_at") or "")
        meta = m.get("meta") if isinstance(m.get("meta"), Mapping) else {}
        raw_weight = m.get("weight") if m.get("weight") is not None else meta.get("weight")
        score = _f(raw_weight) or 0.0
        return (when, score)

    ordered = sorted([m for m in items if isinstance(m, Mapping)], key=_sort_key, reverse=True)
    for m in ordered:
        title = _node_text(m.get("title"))
        summary = _node_text(m.get("summary"))
        if not title and not summary:
            continue
        when = str(m.get("published_at") or m.get("fetched_at") or "")[:16].replace("T", " ")
        nodes.append({
            "time": when or "素材",
            "title": _clip(title or summary, 34),
            "sub": _clip(summary if title else "", 62),
        })
        if len(nodes) >= 4:
            break
    return nodes


def _fallback_nodes(post: Any, snapshot: Any) -> List[Dict[str, str]]:
    nodes: List[Dict[str, str]] = []
    summary = str(_row_val(post, "summary") or "").strip()
    fmt = str(_row_val(post, "format_type") or "").strip()
    if summary:
        nodes.append({"time": "选题", "title": _clip(summary, 34), "sub": _clip(fmt or "本篇角度", 40)})
    coins = _coins(snapshot)
    for sym in ("BTC", "ETH"):
        coin = _coin_snap(coins, sym)
        t = _ticker(coin)
        if bool(coin.get("ok")) and _f(t.get("last")) is not None:
            nodes.append({
                "time": "快照",
                "title": f"{sym} {_fmt_price(t.get('last'))}",
                "sub": f"24h {_fmt_pct(t.get('change_24h_pct'), 2)}",
            })
            break
    if not nodes:
        nodes.append({"time": "提示", "title": "暂无可用大纲与素材", "sub": "等待内容生成后补充要点"})
    return nodes[:4]


def build_timeline_or_angles_card(
    post: Any = None,
    outline: Any = None,
    materials: Optional[Sequence[Any]] = None,
    snapshot: Any = None,
) -> str:
    """事件时间线 / 核心要点卡（最多 3–4 个简洁节点）。"""
    nodes = _outline_nodes(outline)
    source_label = "大纲要点"
    if not nodes:
        nodes = _material_nodes(materials)
        source_label = "最新素材时间线"
    if not nodes:
        nodes = _fallback_nodes(post, snapshot)
        source_label = "要点速览"
    fmt = str(_row_val(post, "format_type") or "").strip()
    subtitle = _clip(_row_val(post, "summary") or fmt or "本篇关键节点与判断顺序", 58)
    heading = "事件时间线" if source_label == "最新素材时间线" else ("本篇要点" if source_label == "大纲要点" else "要点速览")
    nodes_html = ""
    for idx, n in enumerate(nodes[:4], start=1):
        time_val = str(n.get("time") or "").strip()
        nodes_html += (
            '<div class="node">'
            f'<div class="node-idx">{idx}</div>'
            '<div class="node-body">'
            + (f'<div class="node-time">{_e(time_val)}</div>' if time_val else "")
            + f'<div class="node-title">{_e(n.get("title") or "")}</div>'
            + (f'<div class="node-sub">{_e(n.get("sub") or "")}</div>' if n.get("sub") else "")
            + "</div></div>"
        )
    body = (
        _topbar(_snapshot_time(snapshot) if snapshot else "内容自动抽取")
        + f'<div class="title-row"><div><div class="h1">{_e(heading)}<small>{_e(_clip(fmt, 18) or "结构摘要")}</small></div>'
          f'<div class="subline">{_e(subtitle)}</div></div><span class="pill">{_e(source_label)}</span></div>'
        + f'<div class="timeline">{nodes_html}</div>'
    )
    # 右下角与其他 3 张卡片统一显示快照时间戳，不再重复右上角来源标签
    return _page(heading, body, _snapshot_time(snapshot) if snapshot else "内容自动抽取")


# ---------------------------------------------------------------------------
# 卡片规划 / 路由
# ---------------------------------------------------------------------------

def render_card_html(
    kind: str,
    snapshot: Any,
    post: Any = None,
    *,
    materials: Optional[Sequence[Any]] = None,
    outline: Any = None,
) -> str:
    k = str(kind or "").strip().lower()
    if k in ("market_snapshot", "market", "盘面"):
        return build_market_snapshot_card(snapshot, post)
    if k in ("cross_market", "cross", "跨市场"):
        return build_market_snapshot_card(snapshot, post, force_cross=True)
    if k in ("sentiment_macro", "sentiment", "情绪"):
        return build_sentiment_macro_card(snapshot, post)
    if k in ("timeline_or_angles", "timeline", "angles", "时间线"):
        return build_timeline_or_angles_card(post, outline=outline, materials=materials, snapshot=snapshot)
    raise ValueError(f"未知的数据图卡片类型：{kind!r}")


def _is_cross_or_event_post(post: Any) -> bool:
    blob = _post_blob(post)
    primary = detect_primary_asset(blob)
    if primary in CROSS_ASSETS:
        return True
    fmt = str(_row_val(post, "format_type") or "")
    summary = str(_row_val(post, "summary") or "")
    if re.search(r"事件|时间线|宏观|跨市场|美股|黄金|原油|复盘|数据解读", fmt + " " + summary):
        return True
    topics = extract_topic_tags(blob)
    return any(t in ("宏观", "美股", "黄金", "原油") for t in topics)


def plan_cards_for_post(
    post: Any,
    snapshot: Any,
    *,
    materials: Optional[Sequence[Any]] = None,
    outline: Any = None,
) -> List[Dict[str, Any]]:
    """为帖子规划 2 张内容互补的数据卡片。

    - 盘面/情绪类：核心行情卡（market_snapshot）+ 情绪/宏观卡（sentiment_macro）
    - 跨市场/事件/复盘类：跨市场对比卡（cross_market）+ 事件时间线/要点卡（timeline_or_angles）
    """
    if _is_cross_or_event_post(post):
        specs = [
            ("cross_market", "跨市场对比"),
            ("timeline_or_angles", "事件时间线 / 要点"),
        ]
    else:
        specs = [
            ("market_snapshot", "核心盘面"),
            ("sentiment_macro", "情绪与宏观"),
        ]
    cards: List[Dict[str, Any]] = []
    for kind, title in specs:
        html_text = render_card_html(kind, snapshot, post, materials=materials, outline=outline)
        cards.append({
            "kind": kind,
            "title": title,
            "html": html_text,
            "width": CARD_WIDTH,
            "height": CARD_HEIGHT,
        })
    return cards


# ---------------------------------------------------------------------------
# 无头浏览器探测与 HTML -> PNG
# ---------------------------------------------------------------------------

_BROWSER_ENV_KEYS = (
    "OKX_HEADLESS_BROWSER", "HEADLESS_BROWSER", "OKX_CHROME_BIN", "CHROME_BIN", "BH_CHROME_BIN",
)


def find_headless_browser(env: Optional[Mapping[str, str]] = None) -> Optional[str]:
    """探测本机可用 Chrome / Edge / Chromium 可执行文件；找不到返回 None。"""
    env_map = os.environ if env is None else env
    for key in _BROWSER_ENV_KEYS:
        raw = str(env_map.get(key) or "").strip()
        if not raw:
            continue
        p = Path(os.path.expanduser(raw))
        if p.is_file():
            return str(p)
        found = shutil.which(raw)
        if found and Path(found).is_file():
            return found
    candidates: List[str] = []
    local_app = env_map.get("LOCALAPPDATA") or os.environ.get("LOCALAPPDATA") or ""
    if os.name == "nt":
        candidates.extend([
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
            (str(Path(local_app) / "Google" / "Chrome" / "Application" / "chrome.exe") if local_app else ""),
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        ])
    elif os.name == "posix":
        candidates.extend([
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
            "/Applications/Chromium.app/Contents/MacOS/Chromium",
            "/usr/bin/google-chrome", "/usr/bin/google-chrome-stable",
            "/usr/bin/chromium", "/usr/bin/chromium-browser",
            "/usr/bin/microsoft-edge",
        ])
    for cand in candidates:
        if cand and Path(cand).is_file():
            return cand
    for name in (
        "chrome", "chrome.exe", "google-chrome", "google-chrome-stable",
        "msedge", "msedge.exe", "microsoft-edge", "chromium", "chromium-browser", "chromium.exe",
    ):
        try:
            found = shutil.which(name)
        except Exception:  # noqa: BLE001
            found = None
        if found and Path(found).is_file():
            return found
    return None


def _validate_card_png(path: Path) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
    if not path.is_file():
        return False, "截图文件未生成", None
    res = media_mod.validate_images(
        [str(path)], min_width=MIN_CARD_WIDTH, min_height=MIN_CARD_HEIGHT,
    )
    info = res.get("items", [{}])[0] if res.get("items") else {}
    if not res.get("ok"):
        errs = "; ".join(str(e) for e in (res.get("errors") or [])) or "图片校验失败"
        return False, errs, info if isinstance(info, dict) else None
    # 复用空白图检测（纯标准库 PNG 解码）；延迟导入避免与 capture 循环依赖
    try:
        from .capture import is_blank_png
        if is_blank_png(path):
            return False, "图片近似空白（单色/白屏/黑屏）", info if isinstance(info, dict) else None
    except Exception:  # noqa: BLE001
        pass
    return True, "", info if isinstance(info, dict) else None


def _browser_cmd(
    exe: str,
    html_uri: str,
    out_abs: str,
    profile_dir: Path,
    width: int,
    height: int,
    headless_flag: str,
) -> List[str]:
    return [
        exe,
        headless_flag,
        "--disable-gpu",
        "--hide-scrollbars",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-extensions",
        "--disable-sync",
        "--disable-background-networking",
        "--disable-component-update",
        "--metrics-recording-only",
        "--mute-audio",
        "--disable-remote-fonts",
        "--disable-features=Translate,BackForwardCache",
        f"--user-data-dir={profile_dir}",
        "--host-resolver-rules=MAP * ~NOTFOUND",
        f"--window-size={int(width)},{int(height)}",
        "--force-device-scale-factor=1",
        f"--screenshot={out_abs}",
        html_uri,
    ]


def render_html_to_png(
    html_text: str,
    out_path: Any,
    *,
    browser: Optional[str] = None,
    width: int = CARD_WIDTH,
    height: int = CARD_HEIGHT,
    timeout: float = DEFAULT_RENDER_TIMEOUT,
    runner: Optional[Any] = None,
) -> Dict[str, Any]:
    """把离线 HTML 渲染成高清 PNG（Chrome/Edge headless），校验非空/尺寸/非空白。

    ``runner`` 可注入用于离线单测：签名 ``runner(cmd, timeout=...)``，需按 cmd 里的
    ``--screenshot=<out>`` 写出测试 PNG。失败不抛异常，返回结构化结果。
    """
    out = Path(str(out_path))
    result: Dict[str, Any] = {
        "ok": False,
        "path": None,
        "width": None,
        "height": None,
        "size": None,
        "error": None,
        "browser": None,
        "attempts": 0,
    }
    if not isinstance(html_text, str) or not html_text.strip():
        result["error"] = "HTML 内容为空"
        return result
    exe = browser or find_headless_browser()
    result["browser"] = exe
    if not exe:
        result["error"] = "未找到可用的无头浏览器（Chrome/Edge/Chromium）"
        return result
    if not Path(str(exe)).is_file():
        result["error"] = f"无头浏览器路径不存在：{exe}"
        return result
    try:
        out.parent.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        result["error"] = f"创建输出目录失败：{e}"
        return result
    last_error = ""
    with tempfile.TemporaryDirectory(prefix="okx_chart_") as td:
        tmp_dir = Path(td)
        html_path = tmp_dir / "card.html"
        profile_dir = tmp_dir / "profile"
        try:
            html_path.write_text(html_text, encoding="utf-8")
        except OSError as e:
            result["error"] = f"写入临时 HTML 失败：{e}"
            return result
        uri = html_path.resolve().as_uri()
        out_abs = str(out.resolve())
        for attempt, flag in enumerate(("--headless=new", "--headless"), start=1):
            result["attempts"] = attempt
            try:
                if out.exists():
                    out.unlink()
            except OSError:
                pass
            cmd = _browser_cmd(str(exe), uri, out_abs, profile_dir, width, height, flag)
            try:
                if runner is not None:
                    runner(cmd, timeout=timeout)
                else:
                    creationflags = 0
                    if os.name == "nt":
                        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                    subprocess.run(
                        cmd,
                        timeout=timeout,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        creationflags=creationflags,
                        check=False,
                    )
            except Exception as e:  # noqa: BLE001
                last_error = f"{type(e).__name__}: {e}"
                continue
            valid, reason, info = _validate_card_png(out)
            if valid:
                size = 0
                try:
                    size = int(out.stat().st_size)
                except OSError:
                    pass
                result.update({
                    "ok": True,
                    "path": str(out),
                    "width": (info or {}).get("width"),
                    "height": (info or {}).get("height"),
                    "size": size,
                    "error": None,
                })
                return result
            last_error = reason or "输出 PNG 校验未通过"
    result["error"] = last_error or "无头浏览器渲染失败"
    return result


__all__ = [
    "CARD_WIDTH",
    "CARD_HEIGHT",
    "MIN_CARD_WIDTH",
    "MIN_CARD_HEIGHT",
    "build_market_snapshot_card",
    "build_sentiment_macro_card",
    "build_timeline_or_angles_card",
    "render_card_html",
    "plan_cards_for_post",
    "find_headless_browser",
    "render_html_to_png",
]
