# -*- coding: utf-8 -*-
"""自动截图模块：优先本地数据图卡片（2 张互补 PNG），失败回退公开网页截图。

安全约束：
- 只允许截取公开页面（``is_safe_public_url`` 黑名单拦截 OKX 账户 / 资产 /
  持仓 / 交易 / 订单 / 设置 / 钱包 / 登录等页面以及非 http(s) URL）；
- 绝不伪造截图；每张图都过 ``automation.media.validate_images`` 与
  ``is_blank_png``（纯白/纯黑/近似单色空白检测）；
- 截图统一存到 ``<data_dir>/captures/<post_date>/post_<id>_<idx>_<kind>.png``，
  不污染 ``drafts/img/``；写入 ``posts.image_paths_json`` 的是相对仓库根目录的
  路径（如 ``data/captures/...``），方便迁移；
- 至少需要 ``MIN_CAPTURE_PATHS``（2）张合格图片才写入 ``image_paths_json``；
  只截到 1 张视为失败，不写入配图路径，调度器会跳过本次发布并告警。

主入口：
- ``is_safe_public_url(url) -> bool``
- ``select_capture_targets(conn, post_row) -> List[dict]``：最多 2 个互补目标
  （1 张行情图 + 1 张话题页或白名单新闻页），每个目标含 ``url`` 与 ``fallbacks``；
- ``is_blank_png(path) -> bool``
- ``needs_auto_capture(post_row, config=None) -> bool``
- ``capture_for_post(conn, config, post_id, *, keep_chrome=False, runner=None,
  chrome_checker=None, chrome_starter=None, chrome_stopper=None) -> dict``
  返回 ``{ok, paths, errors, warnings, targets, ...}``。

离线单测可注入 ``runner`` / ``chrome_checker`` / ``chrome_starter`` /
``chrome_stopper``，无需真实 Chrome 与 browser-harness。
"""

from __future__ import annotations

import inspect
import ipaddress
import json
import os
import re
import shutil
import sqlite3
import struct
import subprocess
import time
import urllib.parse
import urllib.request
import zlib
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from . import db as dbmod
from . import media as media_mod
from .config import Config, now_iso, parse_datetime
from .rules import extract_hook, strip_tail_tags_and_disclaimer

STEP_CAPTURE = "capture"
MAX_CAPTURE_TARGETS = 2
# 至少截到这么多张合格图片才写入 image_paths_json（不足则视为失败，不发布）
MIN_CAPTURE_PATHS = 2
CDP_WAIT_SEC = 15.0
CDP_POLL_INTERVAL_SEC = 0.5
HARNESS_TIMEOUT_SEC = 90.0

# 首页/图表公开地址（TradingView + CoinGecko 备选）
TV_ETH_URL = "https://www.tradingview.com/symbols/ETHUSD/"
TV_SPX_URL = "https://www.tradingview.com/symbols/SPX/"
TV_OIL_URL = "https://www.tradingview.com/symbols/UKOIL/"
TV_GOLD_URL = "https://www.tradingview.com/symbols/XAUUSD/"
TV_BTC_URL = "https://www.tradingview.com/symbols/BTCUSD/"
CG_ETH_URL = "https://www.coingecko.com/en/coins/ethereum"
CG_BTC_URL = "https://www.coingecko.com/en/coins/bitcoin"

# 可信媒体白名单（只允许这些域名的公开新闻页）
MEDIA_WHITELIST: Tuple[str, ...] = (
    "cointelegraph.com",
    "theblock.co",
    "decrypt.co",
    "coindesk.com",
    "farside.co.uk",
)

# 黑名单路径段（小写；按 / 分段精确匹配）
_BLOCKED_SEGMENTS = {
    "account", "accounts", "balance", "balances", "asset", "assets",
    "wallet", "wallets", "order", "orders", "portfolio", "portfolios",
    "my", "login", "signin", "sign-in", "signup", "sign-up", "register",
    "registration", "setting", "settings", "preferences", "withdraw",
    "withdrawal", "withdrawals", "deposit", "deposits", "position",
    "positions", "security", "verify", "verification", "kyc", "subaccount",
    "subaccounts", "api", "oauth", "logout", "profile", "trade", "trading",
    "futures", "margin", "swap", "earn", "finance", "convert", "invite",
    "referral", "payment", "payments", "fiat", "p2p", "copy-trading",
    "bots", "grid", "history", "funding", "bill", "bills", "transfer",
    "transfers", "staking", "loan", "loans", "vip", "affiliate", "rebate",
    "rebates", "commission",
}

# 以这些前缀开头的路径段同样禁止（如 trade-spot / trade-swap）
_BLOCKED_SEGMENT_PREFIXES = (
    "trade-", "trade_", "account-", "order-", "asset-", "wallet-",
    "position-", "portfolio-", "setting-",
)

# 图片空白检测参数
BLANK_TOLERANCE = 10
BLANK_RATIO = 0.98

_PNG_SIG = b"\x89PNG\r\n\x1a\n"

# 关键词正则（大小写不敏感；中文直接包含）
_BTC_RE = re.compile(r"(?<![A-Za-z])(BTC|Bitcoin)(?![A-Za-z])|比特币|大饼", re.I)
_ETH_RE = re.compile(r"(?<![A-Za-z])ETH(?![A-Za-z])|以太坊|以太币|以太", re.I)
_SPX_RE = re.compile(
    r"(?<![A-Za-z])(SPX|SPX500|S&P\s?500|NASDAQ|NDX|DOW)(?![A-Za-z])|标普|纳指|纳斯达克|美股|道指|道琼斯",
    re.I,
)
_OIL_RE = re.compile(
    r"(?<![A-Za-z])(WTI|Brent|UKOIL|OIL|Crude)(?![A-Za-z])|原油|油价|布伦特", re.I
)
_GOLD_RE = re.compile(r"(?<![A-Za-z])(XAU|XAUUSD|Gold)(?![A-Za-z])|黄金|金价", re.I)


# ---------------------------------------------------------------------------
# 小工具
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


def _hostname(url: str) -> str:
    try:
        host = urllib.parse.urlsplit(str(url)).hostname or ""
    except ValueError:
        return ""
    return host.lower().rstrip(".")


def _is_okx_host(host: str) -> bool:
    host = (host or "").lower().rstrip(".")
    return host == "okx.com" or host.endswith(".okx.com")


def _host_in_whitelist(host: str) -> bool:
    host = (host or "").lower().rstrip(".")
    for domain in MEDIA_WHITELIST:
        if host == domain or host.endswith("." + domain):
            return True
    return False


# ---------------------------------------------------------------------------
# 1) 公开页面安全白名单 / 黑名单
# ---------------------------------------------------------------------------

def is_safe_public_url(url: Any) -> bool:
    """判断 URL 是否为可截取的公开页面；非 http(s) 或命中黑名单直接拒绝。"""
    if not isinstance(url, str):
        return False
    s = url.strip()
    if not s or any(ch.isspace() for ch in s):
        return False
    try:
        parts = urllib.parse.urlsplit(s)
    except ValueError:
        return False
    scheme = (parts.scheme or "").lower()
    if scheme not in ("http", "https"):
        return False
    if not parts.netloc or not parts.hostname:
        return False
    if parts.username is not None or parts.password is not None:
        return False

    host = (parts.hostname or "").lower().rstrip(".")
    if not host:
        return False
    if host in ("localhost", "0.0.0.0", "::1") or host.endswith(".local") or host.endswith(".internal"):
        return False
    # 拒绝纯数字 / 0x 十六进制 etc. 的 IP 变体（如 2130706433、0x7f000001、127.1），
    # 浏览器会把它们解析成回环/私网地址，不能只依赖 ipaddress.ip_address。
    host_labels = host.split(".")
    if host_labels and all(
        re.fullmatch(r"(?:0x[0-9a-f]+|[0-9]+)", lab) for lab in host_labels
    ):
        return False
    # 拒绝私有 / 回环 / 链路本地等 IP 字面量
    try:
        ip = ipaddress.ip_address(host)
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_reserved
            or ip.is_multicast
            or ip.is_unspecified
        ):
            return False
    except ValueError:
        pass

    try:
        raw_path = urllib.parse.unquote(parts.path or "/")
    except Exception:  # noqa: BLE001
        raw_path = parts.path or "/"
    path = raw_path.lower().replace("\\", "/")
    segments = [seg for seg in path.split("/") if seg]
    for seg in segments:
        if seg in _BLOCKED_SEGMENTS:
            return False
        if seg.startswith(_BLOCKED_SEGMENT_PREFIXES):
            return False
    # 兜底：任何位置出现 /trade- 或 /my/ 都拒绝
    if "/trade-" in path or "/my/" in path:
        return False
    return True


# ---------------------------------------------------------------------------
# 2) 目标 URL 智能选择
# ---------------------------------------------------------------------------

def _post_text_blob(post_row: Any) -> str:
    fields = (
        "final_text", "draft_text", "summary", "topic_title",
        "first_hand_note", "title", "post_title",
    )
    parts: List[str] = []
    for key in fields:
        val = _row_get(post_row, key)
        if val:
            parts.append(str(val))
    return "\n".join(parts)


def _chart_target(text: str) -> Dict[str, Any]:
    """按正文（先剥离末尾 $/# 标签行与免责声明）的主资产选行情图目标。

    根据 BTC / ETH / SPX / OIL / GOLD 在正文中的出现次数 + 首句钩子加权（钩子权重 ×2）
    选主资产，避免被尾部 ``$BTC $ETH`` 标签带偏；同分按 BTC → ETH → SPX → OIL → GOLD
    的顺序稳定取舍（默认 BTC）。
    """
    body = strip_tail_tags_and_disclaimer(text)
    if not body.strip():
        body = str(text or "")
    hook = extract_hook(body, 30)
    specs: Tuple[Tuple[str, re.Pattern, Dict[str, Any]], ...] = (
        ("BTC", _BTC_RE, {
            "kind": "chart", "symbol": "BTC", "label": "BTC 行情图",
            "url": TV_BTC_URL, "fallbacks": [CG_BTC_URL],
        }),
        ("ETH", _ETH_RE, {
            "kind": "chart", "symbol": "ETH", "label": "ETH 行情图",
            "url": TV_ETH_URL, "fallbacks": [CG_ETH_URL],
        }),
        ("SPX", _SPX_RE, {
            "kind": "chart", "symbol": "SPX", "label": "标普/美股行情图",
            "url": TV_SPX_URL, "fallbacks": [],
        }),
        ("OIL", _OIL_RE, {
            "kind": "chart", "symbol": "UKOIL", "label": "原油行情图",
            "url": TV_OIL_URL, "fallbacks": [],
        }),
        ("GOLD", _GOLD_RE, {
            "kind": "chart", "symbol": "XAUUSD", "label": "黄金行情图",
            "url": TV_GOLD_URL, "fallbacks": [],
        }),
    )
    best_target: Optional[Dict[str, Any]] = None
    best_score = 0
    for _name, regex, target in specs:
        score = len(regex.findall(body)) + 2 * len(regex.findall(hook))
        if score > best_score:
            best_score = score
            best_target = target
    if best_target is not None:
        return dict(best_target)
    # 没有任何资产关键词命中：默认 BTC
    return {
        "kind": "chart",
        "symbol": "BTC",
        "label": "BTC 行情图",
        "url": TV_BTC_URL,
        "fallbacks": [CG_BTC_URL],
    }


def _find_key_recursive(obj: Any, keys: Sequence[str], depth: int = 0) -> Optional[str]:
    if depth > 6:
        return None
    if isinstance(obj, Mapping):
        for key in keys:
            val = obj.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        for val in obj.values():
            found = _find_key_recursive(val, keys, depth + 1)
            if found:
                return found
    elif isinstance(obj, list):
        for item in obj:
            found = _find_key_recursive(item, keys, depth + 1)
            if found:
                return found
    return None


def _select_topic_target(conn: sqlite3.Connection, post_row: Any) -> Optional[Dict[str, Any]]:
    """取安全公开的 okx.com 话题页：优先 raw_json.shareUrl，缺失时按 topic_id 拼标准路由。"""
    tid = _row_get(post_row, "topic_id")
    title = _row_get(post_row, "topic_title")
    row = None
    try:
        if tid not in (None, ""):
            row = conn.execute(
                "SELECT topic_id, title, raw_json FROM topics WHERE topic_id = ?",
                (str(tid),),
            ).fetchone()
        if row is None and title not in (None, ""):
            row = conn.execute(
                "SELECT topic_id, title, raw_json FROM topics WHERE title = ?",
                (str(title),),
            ).fetchone()
    except Exception:  # noqa: BLE001
        row = None
    if row is None:
        return None
    raw_text = _row_get(row, "raw_json")
    raw: Any = None
    if isinstance(raw_text, str) and raw_text.strip():
        try:
            raw = json.loads(raw_text)
        except (ValueError, TypeError):
            raw = None
    elif isinstance(raw_text, (dict, list)):
        raw = raw_text
    share_url = ""
    if raw is not None:
        share_url = _find_key_recursive(raw, ("shareUrl", "share_url", "shareURL")) or ""
    if not share_url:
        # 话题榜接口的单个话题不带 shareUrl；Orbit 前端路由为 /orbit/topic/<id>（实测可访问）。
        row_tid = _row_get(row, "topic_id") or tid
        if row_tid not in (None, ""):
            safe_tid = urllib.parse.quote(str(row_tid).strip(), safe="")
            share_url = f"https://www.okx.com/zh-hans/orbit/topic/{safe_tid}"
    if not share_url or not is_safe_public_url(share_url):
        return None
    if not _is_okx_host(_hostname(share_url)):
        return None
    topic_title = _row_get(row, "title") or title or tid or ""
    return {
        "kind": "topic",
        "label": f"话题页：{str(topic_title)[:60]}" if topic_title else "OKX 话题页",
        "url": share_url,
        "fallbacks": [],
    }


def _select_news_target(
    conn: sqlite3.Connection,
    post_row: Any,
    text: str,
) -> Optional[Dict[str, Any]]:
    """从关联 materials 挑白名单媒体域且 URL 安全的新闻页（优先与帖子关键词/币种相关）。"""
    try:
        rows = conn.execute(
            "SELECT source, external_id, title, url, summary, coin_tags_json, "
            "published_at, fetched_at FROM materials "
            "WHERE url IS NOT NULL AND TRIM(url) != '' "
            "ORDER BY COALESCE(fetched_at, published_at) DESC, id DESC LIMIT 300"
        ).fetchall()
    except Exception:  # noqa: BLE001
        return None
    post_upper = (text or "").upper()
    post_lower = (text or "").lower()
    best_row: Any = None
    best_url = ""
    # 至少要有 1 个关键词/币种命中（得分 > 0）才把新闻页当作配图目标，
    # 避免话题页不可用时配上一张与正文无关的最新新闻截图。
    best_score = 0
    for row in rows:
        url = str(_row_get(row, "url") or "").strip()
        if not url or not is_safe_public_url(url):
            continue
        host = _hostname(url)
        if not _host_in_whitelist(host):
            continue
        score = 0
        tags_raw = _row_get(row, "coin_tags_json")
        tags: List[str] = []
        if isinstance(tags_raw, str) and tags_raw.strip():
            try:
                parsed = json.loads(tags_raw)
                if isinstance(parsed, list):
                    tags = [str(t) for t in parsed]
            except (ValueError, TypeError):
                tags = []
        for tag in tags:
            token = str(tag).strip().upper()
            if token and re.search(r"(?<![A-Z0-9])" + re.escape(token) + r"(?![A-Z0-9])", post_upper):
                score += 2
        title = str(_row_get(row, "title") or "").strip()
        if title:
            if title.lower() in post_lower:
                score += 3
            else:
                for word in re.findall(r"[A-Za-z0-9]{4,}", title):
                    if word.upper() in post_upper:
                        score += 1
        if score > best_score:
            best_score = score
            best_row = row
            best_url = url
    if best_row is None:
        return None
    title = str(_row_get(best_row, "title") or "").strip()
    return {
        "kind": "news",
        "label": f"新闻页：{title[:60]}" if title else "可信媒体新闻页",
        "url": best_url,
        "fallbacks": [],
    }


def select_capture_targets(conn: sqlite3.Connection, post_row: Any) -> List[Dict[str, Any]]:
    """为帖子选择最多 2 个互补公开目标：行情图 + 话题页（或白名单新闻页）。"""
    text = _post_text_blob(post_row)
    targets: List[Dict[str, Any]] = [_chart_target(text)]
    second: Optional[Dict[str, Any]] = _select_topic_target(conn, post_row)
    if second is None:
        second = _select_news_target(conn, post_row, text)
    if second is not None:
        targets.append(second)
    # 安全兜底：只保留公开安全 URL
    safe_targets: List[Dict[str, Any]] = []
    for t in targets[:MAX_CAPTURE_TARGETS]:
        url = str(t.get("url") or "")
        if not is_safe_public_url(url):
            continue
        safe_targets.append(t)
    return safe_targets


# ---------------------------------------------------------------------------
# 3) PNG 空白图 / 纯色检测（纯标准库 zlib + struct）
# ---------------------------------------------------------------------------

def _paeth(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa = abs(p - a)
    pb = abs(p - b)
    pc = abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    if pb <= pc:
        return b
    return c


def _get_bits(line: Sequence[int], x: int, bit_depth: int) -> int:
    bit_pos = x * bit_depth
    byte_idx = bit_pos // 8
    shift = 8 - bit_depth - (bit_pos % 8)
    return (line[byte_idx] >> shift) & ((1 << bit_depth) - 1)


def _extract_png_samples(data: bytes) -> Optional[List[Tuple[int, int, int, int]]]:
    """解析 PNG 并采样 RGBA 像素；不支持/损坏时返回 None（绝不抛异常）。"""
    try:
        if len(data) < 33 or data[:8] != _PNG_SIG:
            return None
        pos = 8
        ihdr: Optional[Tuple[int, int, int, int, int, int, int]] = None
        idat = bytearray()
        plte: Optional[bytes] = None
        if len(data) < 8:
            return None
        while pos + 8 <= len(data):
            length = int.from_bytes(data[pos:pos + 4], "big")
            ctype = data[pos + 4:pos + 8]
            if length < 0 or pos + 12 + length > len(data):
                return None
            chunk = data[pos + 8:pos + 8 + length]
            if ctype == b"IHDR":
                if length < 13:
                    return None
                width, height, bit_depth, color_type, compression, filter_method, interlace = (
                    struct.unpack(">IIBBBBB", chunk[:13])
                )
                ihdr = (width, height, bit_depth, color_type, compression, filter_method, interlace)
            elif ctype == b"PLTE":
                plte = bytes(chunk)
            elif ctype == b"IDAT":
                idat.extend(chunk)
            elif ctype == b"IEND":
                break
            pos += 12 + length
        if ihdr is None or not idat:
            return None
        width, height, bit_depth, color_type, compression, filter_method, interlace = ihdr
        if width <= 0 or height <= 0:
            return None
        if compression != 0 or filter_method != 0 or interlace != 0:
            return None
        if color_type not in (0, 2, 3, 4, 6):
            return None
        if color_type == 0:
            if bit_depth not in (1, 2, 4, 8, 16):
                return None
        elif color_type == 3:
            if bit_depth not in (1, 2, 4, 8):
                return None
        else:
            if bit_depth not in (8, 16):
                return None
        if width * height > 64_000_000:
            return None

        channels = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}[color_type]
        bits_per_pixel = channels * bit_depth
        bpp = max(1, (bits_per_pixel + 7) // 8)
        row_bytes = (width * bits_per_pixel + 7) // 8
        try:
            raw = zlib.decompress(bytes(idat))
        except Exception:  # noqa: BLE001
            return None
        expected = (row_bytes + 1) * height
        if len(raw) < expected:
            return None

        # 采样坐标（最多 64x64 个点）
        if width <= 64:
            xs = list(range(width))
        else:
            xs = sorted({int(i * (width - 1) / 63) for i in range(64)})
        if height <= 64:
            ys = list(range(height))
        else:
            ys = sorted({int(i * (height - 1) / 63) for i in range(64)})
        ys_set = set(ys)

        samples: List[Tuple[int, int, int, int]] = []
        prev = bytearray(row_bytes)
        offset = 0
        for y in range(height):
            ft = raw[offset]
            line = bytearray(raw[offset + 1: offset + 1 + row_bytes])
            offset += 1 + row_bytes
            if ft == 0:
                pass
            elif ft == 1:
                for i in range(bpp, row_bytes):
                    line[i] = (line[i] + line[i - bpp]) & 0xFF
            elif ft == 2:
                for i in range(row_bytes):
                    line[i] = (line[i] + prev[i]) & 0xFF
            elif ft == 3:
                for i in range(row_bytes):
                    left = line[i - bpp] if i >= bpp else 0
                    line[i] = (line[i] + ((left + prev[i]) >> 1)) & 0xFF
            elif ft == 4:
                for i in range(row_bytes):
                    left = line[i - bpp] if i >= bpp else 0
                    up = prev[i]
                    up_left = prev[i - bpp] if i >= bpp else 0
                    line[i] = (line[i] + _paeth(left, up, up_left)) & 0xFF
            else:
                return None
            prev = line

            if y not in ys_set:
                continue
            for x in xs:
                if color_type == 3:
                    if plte is None:
                        return None
                    if bit_depth == 8:
                        idx = line[x]
                    else:
                        idx = _get_bits(line, x, bit_depth)
                    if idx * 3 + 2 >= len(plte):
                        return None
                    samples.append((plte[idx * 3], plte[idx * 3 + 1], plte[idx * 3 + 2], 255))
                elif color_type == 0:
                    if bit_depth == 16:
                        v = line[2 * x]
                    elif bit_depth == 8:
                        v = line[x]
                    else:
                        raw_v = _get_bits(line, x, bit_depth)
                        max_v = (1 << bit_depth) - 1
                        v = raw_v * 255 // max_v
                    samples.append((v, v, v, 255))
                elif color_type == 4:
                    if bit_depth == 16:
                        v = line[4 * x]
                        a = line[4 * x + 2]
                    else:
                        v = line[2 * x]
                        a = line[2 * x + 1]
                    samples.append((v, v, v, a))
                elif color_type == 2:
                    if bit_depth == 16:
                        o = 6 * x
                        samples.append((line[o], line[o + 2], line[o + 4], 255))
                    else:
                        o = 3 * x
                        samples.append((line[o], line[o + 1], line[o + 2], 255))
                else:  # color_type == 6
                    if bit_depth == 16:
                        o = 8 * x
                        samples.append((line[o], line[o + 2], line[o + 4], line[o + 6]))
                    else:
                        o = 4 * x
                        samples.append((line[o], line[o + 1], line[o + 2], line[o + 3]))
        return samples
    except Exception:  # noqa: BLE001
        return None


def is_blank_png(path: Any, *, tolerance: int = BLANK_TOLERANCE, ratio: float = BLANK_RATIO) -> bool:
    """检测 PNG 是否近似单色（纯白/纯黑/白屏）；非 PNG 或无法解析时安全返回 False。"""
    try:
        p = Path(str(path))
        data = p.read_bytes()
    except Exception:  # noqa: BLE001
        return False
    samples = _extract_png_samples(data)
    if not samples:
        return False
    n = len(samples)
    ref = [sorted(s[c] for s in samples)[n // 2] for c in range(4)]
    within = 0
    for s in samples:
        if (
            abs(s[0] - ref[0]) <= tolerance
            and abs(s[1] - ref[1]) <= tolerance
            and abs(s[2] - ref[2]) <= tolerance
            and abs(s[3] - ref[3]) <= tolerance
        ):
            within += 1
    return (within / float(n)) >= float(ratio)


# ---------------------------------------------------------------------------
# 4) browser-harness / Chrome 驱动
# ---------------------------------------------------------------------------

def needs_auto_capture(post_row: Any, config: Optional[Config] = None) -> bool:
    """是否满足自动截图条件：has_images=1、image_paths_json 为空、功能开启。"""
    try:
        if int(_row_get(post_row, "has_images") or 0) != 1:
            return False
    except (TypeError, ValueError):
        return False
    try:
        if media_mod.parse_image_paths(post_row):
            return False
    except Exception:  # noqa: BLE001
        pass
    if config is not None and not _is_truthy(getattr(config, "capture_enabled", "1")):
        return False
    return True


def _find_executable(names: Sequence[str]) -> Optional[str]:
    local_bin = Path.home() / ".local" / "bin"

    def _variants(name: str) -> Sequence[str]:
        if name.lower().endswith((".exe", ".cmd", ".bat", ".sh")):
            return (name,)
        if os.name == "nt":
            # Windows 不选无扩展名文件：可能是 Git Bash 脚本，CreateProcess 无法直接执行，
            # 经 shutil.which("bash") 启动时还可能落到 WSL bash 上静默失败。
            return (name + ".exe", name + ".cmd", name + ".bat")
        return (name, name + ".sh")

    if os.name == "nt":
        for name in names:
            for variant in _variants(name):
                try:
                    found = shutil.which(variant)
                except Exception:  # noqa: BLE001
                    found = None
                if found and Path(found).suffix.lower() in (".exe", ".cmd", ".bat"):
                    return found
        for name in names:
            for variant in _variants(name):
                candidate = local_bin / variant
                if candidate.is_file():
                    return str(candidate)
        return None

    for name in names:
        try:
            found = shutil.which(name)
        except Exception:  # noqa: BLE001
            found = None
        if found:
            return found
    for name in names:
        for variant in _variants(name):
            candidate = local_bin / variant
            if candidate.is_file():
                return str(candidate)
    return None


def _run_named_helper(names: Sequence[str], config: Optional[Config], timeout: float = 15.0) -> bool:
    exe = _find_executable(names)
    if not exe:
        return False
    try:
        lower = exe.lower()
        cwd = str(getattr(config, "root_dir", "") or "") or None
        head = b""
        try:
            with open(exe, "rb") as f:
                head = f.read(256)
        except OSError:
            head = b""
        is_binary = head.startswith(b"MZ") or head.startswith(b"\x7fELF")
        is_shell_text = bool(head) and not is_binary and b"\x00" not in head
        if lower.endswith((".cmd", ".bat")):
            cmd: Any = exe
            shell = True
        elif lower.endswith(".sh") or (is_shell_text and not lower.endswith(".exe")):
            bash = shutil.which("bash")
            cmd = [bash, exe] if bash else [exe]
            shell = False
        else:
            cmd = [exe]
            shell = False
        subprocess.run(
            cmd,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            shell=shell,
        )
        return True
    except Exception:  # noqa: BLE001
        return False


def _chrome_profile_dir() -> Path:
    raw = os.environ.get("BH_AGENT_CHROME_PROFILE") or ""
    if raw.strip():
        return Path(raw).expanduser()
    return Path.home() / ".chrome-harness-profile"


def _find_chrome_exe() -> Optional[str]:
    env_bin = os.environ.get("BH_CHROME_BIN") or os.environ.get("OKX_CHROME_BIN") or ""
    candidates: List[str] = []
    if env_bin.strip():
        candidates.append(env_bin.strip())
    if os.name == "nt":
        candidates.extend([
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        ])
    for cand in candidates:
        if cand and Path(cand).is_file():
            return cand
    for name in ("google-chrome", "google-chrome-stable", "chrome", "chrome.exe"):
        try:
            found = shutil.which(name)
        except Exception:  # noqa: BLE001
            found = None
        if found:
            return found
    return None


def _windows_start_chrome(config: Optional[Config]) -> bool:
    """Windows 原生启动 Agent Chrome（最小化、无控制台、不阻塞等待）。"""
    exe = _find_chrome_exe()
    if not exe:
        return False
    cdp_url = str(getattr(config, "cdp_url", "") or "http://127.0.0.1:9333")
    try:
        port = int(urllib.parse.urlsplit(cdp_url).port or 9333)
    except Exception:  # noqa: BLE001
        port = 9333
    profile = _chrome_profile_dir()
    try:
        profile.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    args = [
        exe,
        f"--remote-debugging-port={port}",
        f"--user-data-dir={profile}",
        "--no-first-run",
        "--no-default-browser-check",
    ]
    try:
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 6  # SW_MINIMIZE：最小化启动，不打断当前工作
        creationflags = (
            getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        )
        subprocess.Popen(
            args,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            startupinfo=si,
            creationflags=creationflags,
        )
        return True
    except Exception:  # noqa: BLE001
        return False


_PS_STOP_CHROME = r"""
$ErrorActionPreference = 'SilentlyContinue'
function Get-Targets { @(Get-CimInstance Win32_Process -Filter "name='chrome.exe'" | Where-Object { $_.CommandLine -and $_.CommandLine -like '*__TAG__*' }) }
$procs = Get-Targets
if ($procs.Count -eq 0) { exit 0 }
foreach ($p in $procs) { try { (Get-Process -Id $p.ProcessId -ErrorAction SilentlyContinue).CloseMainWindow() | Out-Null } catch {} }
Start-Sleep -Milliseconds 1200
$left = Get-Targets
foreach ($p in $left) { & taskkill /PID $p.ProcessId /T /F | Out-Null }
exit 0
"""


def _windows_stop_chrome(config: Optional[Config] = None) -> bool:
    """Windows 原生关闭 Agent Chrome（按专用 profile 标签匹配，幂等）。"""
    tag = _chrome_profile_dir().name or "chrome-harness-profile"
    script = _PS_STOP_CHROME.replace("__TAG__", tag.replace("'", "''"))
    try:
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-Command", script],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=12,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return proc.returncode == 0
    except Exception:  # noqa: BLE001
        return False


def default_chrome_checker(config: Optional[Config]) -> bool:
    """检查 CDP 的 /json/version 是否可达（本地直连，不走代理）。"""
    cdp_url = str(getattr(config, "cdp_url", "") or "http://127.0.0.1:9333").rstrip("/")
    target = cdp_url + "/json/version"
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        req = urllib.request.Request(target, method="GET")
        with opener.open(req, timeout=1.5) as resp:
            status = getattr(resp, "status", 200)
            return 200 <= int(status) < 300
    except Exception:  # noqa: BLE001
        return False


def default_chrome_starter(config: Optional[Config]) -> bool:
    if os.name == "nt":
        return _windows_start_chrome(config)
    return _run_named_helper(("browser-harness-chrome",), config, timeout=20.0)


def default_chrome_stopper(config: Optional[Config]) -> bool:
    if os.name == "nt":
        return _windows_stop_chrome(config)
    return _run_named_helper(("browser-harness-chrome-stop",), config, timeout=10.0)


def _call_hook(fn: Callable[..., Any], config: Optional[Config]) -> Any:
    """调用兼容 (config) / () 写法的 Chrome 钩子。"""
    try:
        sig = inspect.signature(fn)
        params = sig.parameters
        has_var_pos = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params.values())
        positional = [
            p for p in params.values()
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        if has_var_pos or positional:
            return fn(config)
        return fn()
    except (TypeError, ValueError):
        return fn(config)


def _resolve_harness_exe() -> Optional[str]:
    return _find_executable(("browser-harness.exe", "browser-harness"))


def _capture_env(config: Optional[Config]) -> Dict[str, str]:
    env = dict(os.environ)
    owner = str(getattr(config, "capture_owner", "claude") or "claude").strip() or "claude"
    env["BH_OWNER"] = owner
    env["PYTHONIOENCODING"] = "utf-8"
    return env


_COOKIE_JS = r"""
(function() {
  const selectors = [
    '#onetrust-accept-btn-handler',
    'button[data-testid="accept-cookies"]',
    'button[aria-label*="Accept"]',
    'button[aria-label*="accept"]',
    'button[id*="cookie"]',
    'button[class*="cookie"]'
  ];
  for (const sel of selectors) {
    const el = document.querySelector(sel);
    if (el) { try { el.click(); return; } catch (e) {} }
  }
  const texts = ['Accept all', 'Accept All', 'Accept cookies', 'I accept', 'Accept', '同意', '接受', '我知道了', 'Got it'];
  const btns = Array.from(document.querySelectorAll('button, [role="button"]'));
  for (const b of btns) {
    const t = ((b.innerText || b.textContent || '') + '').trim();
    if (texts.some(x => t === x || t.indexOf(x) >= 0)) {
      try { b.click(); return; } catch (e) {}
    }
  }
})()
"""

_JS_POLL_CHARTS = (
    "(function(){try{return document.querySelectorAll('svg, canvas').length;}catch(e){return 0;}})()"
)


def build_capture_script(url: str, out_path: str, *, kind: str = "shot") -> str:
    """生成喂给 browser-harness.exe stdin 的 Python 片段。"""
    lines = [
        "# -*- coding: utf-8 -*-",
        "import time",
        "url = " + repr(str(url)),
        "out_path = " + repr(str(out_path)),
        "try:",
        "    new_tab(url)",
        "except Exception:",
        "    try:",
        "        goto_url(url)",
        "    except Exception:",
        "        pass",
        "try:",
        "    wait_for_load()",
        "except Exception:",
        "    pass",
        "time.sleep(0.8)",
        "try:",
        "    js(" + repr(_COOKIE_JS) + ")",
        "except Exception:",
        "    pass",
        "time.sleep(0.5)",
        "if 'coingecko.com' in url:",
        "    try:",
        "        js('window.scrollTo(0, 520)')",
        "    except Exception:",
        "        pass",
        "    time.sleep(1.5)",
        "deadline = time.time() + 12.0",
        "while time.time() < deadline:",
        "    try:",
        "        n = js(" + repr(_JS_POLL_CHARTS) + ")",
        "        if n and str(n).strip() not in ('0', 'None', 'null', '', '[]'):",
        "            break",
        "    except Exception:",
        "        pass",
        "    time.sleep(0.5)",
        "time.sleep(1.2)",
        "capture_screenshot(out_path)",
    ]
    return "\n".join(lines) + "\n"


def _run_browser_harness(script: str, *, env: Mapping[str, str], timeout: float,
                         config: Optional[Config]) -> Dict[str, Any]:
    exe = _resolve_harness_exe()
    if not exe:
        raise RuntimeError(
            "未找到 browser-harness 可执行文件（请确认 ~/.local/bin 在 PATH 或存在 browser-harness.exe）"
        )
    lower = exe.lower()
    shell = lower.endswith((".cmd", ".bat"))
    cmd: Any = exe if shell else [exe]
    cwd = str(getattr(config, "root_dir", "") or "") or None
    proc = subprocess.run(
        cmd,
        input=script,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        timeout=timeout,
        env=dict(env),
        cwd=cwd,
        shell=shell,
    )
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout or "").strip()[-500:]
        raise RuntimeError(f"browser-harness 退出码 {proc.returncode}：{tail}")
    return {
        "ok": True,
        "stdout": (proc.stdout or "")[-500:],
        "stderr": (proc.stderr or "")[-500:],
    }


def _invoke_runner(
    runner: Optional[Callable[..., Any]],
    script: str,
    *,
    env: Mapping[str, str],
    timeout: float,
    url: str,
    path: str,
    config: Optional[Config],
) -> Any:
    if runner is None:
        return _run_browser_harness(script, env=env, timeout=timeout, config=config)
    try:
        sig = inspect.signature(runner)
    except (TypeError, ValueError):
        return runner(script, env=env, timeout=timeout, url=url, path=path)
    params = sig.parameters
    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    has_var_pos = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params.values())
    positional = [
        p for p in params.values()
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    args: List[Any] = [script] if (positional or has_var_pos) else []
    consumed = {p.name for p in positional[: len(args)]}
    extras: Dict[str, Any] = {
        "env": env,
        "timeout": timeout,
        "url": url,
        "path": path,
        "out_path": path,
        "config": config,
        "script": script,
    }
    kwargs: Dict[str, Any] = {}
    for key, value in extras.items():
        if key in consumed:
            continue
        if has_var_kw or key in params:
            kwargs[key] = value
    return runner(*args, **kwargs)


def _ensure_chrome(
    config: Config,
    *,
    runner: Optional[Callable[..., Any]],
    chrome_checker: Optional[Callable[..., Any]],
    chrome_starter: Optional[Callable[..., Any]],
) -> Tuple[bool, Optional[str]]:
    # 离线注入 runner 且未注入 chrome_checker 时，视为 Chrome 已就绪，避免测试触碰真实浏览器
    if runner is not None and chrome_checker is None:
        return True, None

    checker = chrome_checker or default_chrome_checker

    def _check() -> bool:
        try:
            return bool(_call_hook(checker, config))
        except Exception:  # noqa: BLE001
            return False

    if _check():
        return True, None

    if chrome_starter is not None:
        try:
            _call_hook(chrome_starter, config)
        except Exception as e:  # noqa: BLE001
            return False, f"调起 Chrome 失败：{type(e).__name__}: {e}"
    elif chrome_checker is None:
        try:
            _call_hook(default_chrome_starter, config)
        except Exception:  # noqa: BLE001
            pass
    else:
        # 注入了 chrome_checker 但没给 starter：不擅自启动真实浏览器，直接失败
        return False, "CDP 不可达（且未提供 chrome_starter）"

    max_wait = CDP_WAIT_SEC if chrome_checker is None else 2.0
    deadline = time.monotonic() + max_wait
    while True:
        if _check():
            return True, None
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(CDP_POLL_INTERVAL_SEC, remaining))
    return False, (
        f"CDP 不可达（{getattr(config, 'cdp_url', '') or 'http://127.0.0.1:9333'}"
        f" /json/version 等待 {max_wait:.0f}s 超时）"
    )


def _safe_date(post_date: Any, config: Config) -> str:
    raw = str(post_date or "").strip()
    if not raw:
        try:
            raw = now_iso(getattr(config, "tz", None))[:10]
        except Exception:  # noqa: BLE001
            raw = time.strftime("%Y-%m-%d")
    safe = re.sub(r"[^0-9A-Za-z_-]", "_", raw)
    return safe or "undated"


def _validate_capture_file(path: Path, config: Config) -> Tuple[bool, str]:
    if not path.is_file():
        return False, "截图文件未生成"
    res = media_mod.validate_images([str(path)], base_dir=getattr(config, "root_dir", None))
    if not res.get("ok"):
        errs = "; ".join(str(e) for e in (res.get("errors") or [])) or "图片校验失败"
        return False, errs
    if is_blank_png(path):
        return False, "图片近似空白（单色/白屏/黑屏）"
    return True, ""


# ---------------------------------------------------------------------------
# 5) 主入口：capture_for_post
# ---------------------------------------------------------------------------

def _now_str(now: Any, config: Optional[Config] = None) -> str:
    """把注入的 now（ISO 字符串 / datetime / None）统一成 ISO 字符串。"""
    if isinstance(now, str) and now.strip():
        return now.strip()
    if now is not None and hasattr(now, "isoformat"):
        try:
            return str(now.isoformat())
        except Exception:  # noqa: BLE001
            pass
    return now_iso(getattr(config, "tz", None))


def _stored_image_path(path: Path, config: Optional[Config] = None) -> str:
    """入库路径：优先相对仓库根目录（POSIX 风格），跨盘等无法相对时回退绝对路径。"""
    root = getattr(config, "root_dir", None) if config is not None else None
    if root:
        try:
            return Path(path).resolve().relative_to(Path(root).resolve()).as_posix()
        except Exception:  # noqa: BLE001
            pass
        try:
            return Path(os.path.relpath(str(path), str(root))).as_posix()
        except Exception:  # noqa: BLE001
            pass
    return str(path)


def default_market_fetcher(config: Optional[Config] = None) -> Dict[str, Any]:
    """默认行情快照抓取（供本地数据图卡片使用）；任何失败由调用方降级处理。"""
    from .market import fetch_market_snapshot
    return fetch_market_snapshot(config)


def _is_truthy_flag(value: Any) -> bool:
    return _is_truthy(value)


def _chart_materials_for_post(
    conn: sqlite3.Connection,
    post_row: Any,
    *,
    limit: int = 8,
) -> List[Dict[str, Any]]:
    """为数据图时间线/要点卡挑选与帖子相关的近期素材（含标签与权重）。"""
    try:
        rows = conn.execute(
            "SELECT source, external_id, title, url, summary, coin_tags_json, "
            "COALESCE(topic_tags_json, '[]') AS topic_tags_json, "
            "COALESCE(meta_json, '{}') AS meta_json, published_at, fetched_at "
            "FROM materials ORDER BY COALESCE(fetched_at, published_at) DESC, id DESC LIMIT 80"
        ).fetchall()
    except Exception:  # noqa: BLE001
        return []
    blob = _post_text_blob(post_row)
    blob_upper = blob.upper()
    tokens = {w.upper() for w in re.findall(r"[A-Za-z]{3,}", blob)}
    cn = re.sub(r"[^\u4e00-\u9fff]", "", blob)
    bigrams = {cn[i:i + 2] for i in range(max(0, len(cn) - 1))}
    scored: List[Tuple[float, str, Dict[str, Any]]] = []
    for row in rows:
        tags: List[str] = []
        topics: List[str] = []
        meta: Dict[str, Any] = {}
        try:
            parsed_tags = json.loads(row["coin_tags_json"]) if row["coin_tags_json"] else []
            if isinstance(parsed_tags, list):
                tags = [str(t) for t in parsed_tags]
        except (ValueError, TypeError):
            tags = []
        try:
            parsed_topics = json.loads(row["topic_tags_json"]) if row["topic_tags_json"] else []
            if isinstance(parsed_topics, list):
                topics = [str(t) for t in parsed_topics]
        except (ValueError, TypeError):
            topics = []
        try:
            parsed_meta = json.loads(row["meta_json"]) if row["meta_json"] else {}
            if isinstance(parsed_meta, dict):
                meta = parsed_meta
        except (ValueError, TypeError):
            meta = {}
        score = 0.0
        for tag in tags:
            if str(tag).upper() in blob_upper:
                score += 2.0
        for tp in topics:
            if str(tp) in blob:
                score += 1.0
        title = str(row["title"] or "")
        summary = str(row["summary"] or "")
        title_tokens = {w.upper() for w in re.findall(r"[A-Za-z]{3,}", title + " " + summary)}
        score += min(3.0, float(len(tokens & title_tokens)) * 0.8)
        text_cn = re.sub(r"[^\u4e00-\u9fff]", "", title + summary)
        if text_cn:
            bg_overlap = len(bigrams & {text_cn[i:i + 2] for i in range(max(0, len(text_cn) - 1))})
            score += min(3.0, float(bg_overlap) * 0.35)
        try:
            score += float(meta.get("weight") or 0) * 1.5
        except (TypeError, ValueError):
            pass
        scored.append((score, str(row["published_at"] or row["fetched_at"] or ""), {
            "source": row["source"],
            "external_id": row["external_id"],
            "title": title,
            "summary": summary,
            "url": row["url"] or "",
            "coin_tags": tags,
            "topic_tags": topics,
            "weight": meta.get("weight"),
            "published_at": row["published_at"],
            "fetched_at": row["fetched_at"],
        }))
    scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return [item for _s, _t, item in scored[: max(1, int(limit))]]


def _capture_local_charts(
    conn: sqlite3.Connection,
    config: Config,
    pid: int,
    post_row: Any,
    *,
    snapshot: Any = None,
    market_fetcher: Any = None,
    chart_renderer: Any = None,
    warnings: Optional[List[str]] = None,
    now: Any = None,
) -> Optional[Dict[str, Any]]:
    """用本地数据图卡片优先产出 2 张互补 PNG；成功返回结果 dict，失败返回 None 交给网页截图回退。"""
    from . import charts as charts_mod

    warn_list = warnings if warnings is not None else []
    snap: Any = snapshot if isinstance(snapshot, dict) and snapshot else None
    if snap is None and callable(market_fetcher):
        try:
            try:
                candidate = market_fetcher(config)
            except TypeError:
                candidate = market_fetcher()  # type: ignore[call-arg]
            if isinstance(candidate, dict) and candidate:
                snap = candidate
            else:
                warn_list.append("本地数据图获取行情快照失败（返回为空，将回退网页截图）")
                return None
        except Exception as e:  # noqa: BLE001
            warn_list.append(f"本地数据图获取行情快照失败（将回退网页截图）：{type(e).__name__}: {e}")
            return None
    if snap is None:
        # 仅在显式注入 snapshot/chart_renderer 或 use_local_charts=True 且无 fetcher 时使用空快照
        snap = {"fetched_at": now_iso(getattr(config, "tz", None)), "status": "error", "coins": {}, "errors": ["无行情快照"]}
    outline: Any = None
    try:
        raw_outline = _row_get(post_row, "outline_json")
        if raw_outline:
            outline = json.loads(raw_outline) if isinstance(raw_outline, str) else raw_outline
    except (ValueError, TypeError):
        outline = None
    materials = _chart_materials_for_post(conn, post_row)
    try:
        cards = charts_mod.plan_cards_for_post(post_row, snap, materials=materials, outline=outline)
    except Exception as e:  # noqa: BLE001
        warn_list.append(f"本地数据图规划失败（回退网页截图）：{type(e).__name__}: {e}")
        return None
    if len(cards) < MIN_CAPTURE_PATHS:
        warn_list.append("本地数据图卡片不足 2 张，回退网页截图")
        return None
    post_date_safe = _safe_date(_row_get(post_row, "post_date"), config)
    base_dir = Path(config.data_dir) / "captures" / post_date_safe
    try:
        base_dir.mkdir(parents=True, exist_ok=True)
    except Exception as e:  # noqa: BLE001
        warn_list.append(f"本地数据图目录创建失败（回退网页截图）：{e}")
        return None
    renderer = chart_renderer or charts_mod.render_html_to_png
    paths: List[str] = []
    reports: List[Dict[str, Any]] = []
    local_errors: List[str] = []
    for idx, card in enumerate(cards[:MAX_CAPTURE_TARGETS], start=1):
        kind = re.sub(r"[^0-9A-Za-z_-]", "_", str(card.get("kind") or "chart")) or "chart"
        out_path = base_dir / f"post_{pid}_{idx}_{kind}.png"
        # 先渲染到临时文件，校验通过后再原子替换，避免渲染失败时误删已有合格旧图
        tmp_path = out_path.with_name(out_path.name + ".rendering.png")
        report: Dict[str, Any] = {
            "kind": kind,
            "label": card.get("title") or kind,
            "source": "local_chart",
            "captured": False,
            "path": None,
            "attempts": [f"local_chart:{kind}"],
        }
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        try:
            render_res = renderer(card.get("html") or "", str(tmp_path))
        except Exception as e:  # noqa: BLE001
            render_res = {"ok": False, "error": f"{type(e).__name__}: {e}"}
        ok_render = True
        if isinstance(render_res, dict):
            ok_render = bool(render_res.get("ok"))
            if not ok_render:
                local_errors.append(f"卡片{idx}({kind})渲染失败：{render_res.get('error') or '未知错误'}")
        elif render_res is False:
            ok_render = False
            local_errors.append(f"卡片{idx}({kind})渲染返回失败")
        if ok_render:
            valid, reason = _validate_capture_file(tmp_path, config)
            if valid:
                try:
                    os.replace(str(tmp_path), str(out_path))
                    stored = _stored_image_path(out_path, config)
                    paths.append(stored)
                    report["captured"] = True
                    report["path"] = stored
                except OSError as e:
                    ok_render = False
                    local_errors.append(f"卡片{idx}({kind})落盘失败：{type(e).__name__}: {e}")
            else:
                ok_render = False
                local_errors.append(f"卡片{idx}({kind})未通过校验：{reason}")
        if not ok_render:
            try:
                if tmp_path.exists():
                    tmp_path.unlink()
            except OSError:
                pass
        reports.append(report)
    if len(paths) >= MIN_CAPTURE_PATHS:
        try:
            conn.execute(
                "UPDATE posts SET image_paths_json = ?, updated_at = ? WHERE id = ?",
                (json.dumps(paths, ensure_ascii=False), _now_str(now, config), pid),
            )
            conn.commit()
        except Exception as e:  # noqa: BLE001
            local_errors.append(f"写入 image_paths_json 失败：{type(e).__name__}: {e}")
            try:
                conn.rollback()
            except Exception:  # noqa: BLE001
                pass
            return None
        return {
            "ok": True,
            "post_id": pid,
            "status": "ok",
            "paths": paths,
            "errors": [],
            "warnings": list(warn_list),
            "targets": reports,
            "local_charts": True,
        }
    for e in local_errors:
        warn_list.append(f"{e}（回退网页截图）")
    return None


# 与 health.LOGIN_WAIT_KEY 保持一致（capture 不反向依赖 health，避免循环导入）
_LOGIN_WAIT_KEY = "login_wait_state"


def login_wait_active(config: Optional[Config]) -> bool:
    """当前是否处于「等待用户登录」状态（未过截止时间）。

    为 True 时 stop_chrome 会跳过关闭，避免把用户正在登录的 Agent Chrome 关掉。
    读取失败 / 状态过期 / 没有状态 → False（照常关闭）。
    """
    try:
        db_path = getattr(config, "db_path", None)
        if db_path is None or not Path(db_path).exists():
            return False
        conn = dbmod.connect(db_path)
        try:
            raw = dbmod.get_setting(conn, _LOGIN_WAIT_KEY, "") or ""
        finally:
            conn.close()
        if not raw.strip():
            return False
        data = json.loads(raw)
        if not isinstance(data, dict) or not data.get("since"):
            return False
        deadline = parse_datetime(data.get("deadline"))
        if deadline is None:
            return True  # 无截止时间：保守视为仍在等待
        now_iso_s = now_iso(getattr(config, "tz", None))
        now_dt = parse_datetime(now_iso_s)
        if now_dt is None:
            return True
        return now_dt < deadline
    except Exception:  # noqa: BLE001
        return False


def stop_chrome(
    config: Optional[Config],
    *,
    chrome_stopper: Optional[Callable[..., Any]] = None,
    force: bool = False,
) -> bool:
    """best-effort 关闭 Agent Chrome（受 capture_auto_stop_chrome 开关控制，可重复调用）。

    等待用户登录期间（settings.login_wait_state 未过期）跳过关闭，除非 force=True。
    """
    try:
        if not _is_truthy(getattr(config, "capture_auto_stop_chrome", "1")):
            return False
        if not force and login_wait_active(config):
            return False
        if chrome_stopper is not None:
            _call_hook(chrome_stopper, config)
            return True
        _call_hook(default_chrome_stopper, config)
        return True
    except Exception:  # noqa: BLE001
        return False


def ensure_chrome(
    config: Config,
    *,
    runner: Optional[Callable[..., Any]] = None,
    chrome_checker: Optional[Callable[..., Any]] = None,
    chrome_starter: Optional[Callable[..., Any]] = None,
) -> Tuple[bool, Optional[str]]:
    """公开包装：确保 Agent Chrome（CDP）可达，不可达时尝试启动（供发布等流程复用）。"""
    return _ensure_chrome(
        config, runner=runner, chrome_checker=chrome_checker, chrome_starter=chrome_starter
    )


def capture_for_post(
    conn: sqlite3.Connection,
    config: Config,
    post_id: Any,
    *,
    keep_chrome: bool = False,
    runner: Optional[Callable[..., Any]] = None,
    chrome_checker: Optional[Callable[..., Any]] = None,
    chrome_starter: Optional[Callable[..., Any]] = None,
    chrome_stopper: Optional[Callable[..., Any]] = None,
    chrome_launcher: Optional[Callable[..., Any]] = None,
    now: Any = None,
    market_fetcher: Optional[Callable[..., Any]] = None,
    snapshot: Any = None,
    chart_renderer: Optional[Callable[..., Any]] = None,
    use_local_charts: Optional[bool] = None,
) -> Dict[str, Any]:
    """为指定帖子自动截取 2 张公开配图并写入 posts.image_paths_json。

    返回 {ok, paths, errors, warnings, targets, post_id, status, step_id}。
    至少需要 MIN_CAPTURE_PATHS（2）张合格图片才算成功；不足 2 张
    （全部失败 / 只截到 1 张 / 可用目标不足 2 个）返回 ok=False，
    且不写入 image_paths_json（保留原值）。
    """
    started_iso = _now_str(now, config)
    started_mono = time.monotonic()
    if chrome_starter is None and chrome_launcher is not None:
        chrome_starter = chrome_launcher

    errors: List[str] = []
    warnings: List[str] = []
    paths: List[str] = []
    target_reports: List[Dict[str, Any]] = []
    pid: Optional[int] = None

    def _record_step(status: str, summary: str, error_text: Optional[str] = None) -> Optional[int]:
        try:
            return dbmod.record_step_run(
                conn,
                STEP_CAPTURE,
                post_id=pid,
                started_at=started_iso,
                finished_at=_now_str(now, config),
                duration_ms=max(0, int((time.monotonic() - started_mono) * 1000)),
                status=status if status in ("ok", "warn", "error", "skipped") else "ok",
                summary=summary,
                error_text=error_text,
            )
        except Exception:  # noqa: BLE001
            return None

    def _fail(extra_errors: Sequence[str], summary: str) -> Dict[str, Any]:
        for e in extra_errors:
            if e:
                errors.append(str(e))
        step_id = _record_step("error", summary, "; ".join(errors) if errors else summary)
        return {
            "ok": False,
            "post_id": post_id if pid is None else pid,
            "status": "error",
            "paths": [],
            "errors": errors,
            "warnings": warnings,
            "targets": target_reports,
            "step_id": step_id,
        }

    try:
        pid = int(post_id)
    except (TypeError, ValueError):
        return _fail([f"无效的帖子 ID：{post_id}"], "自动截图失败：无效帖子 ID")

    try:
        post_row = conn.execute("SELECT * FROM posts WHERE id = ?", (pid,)).fetchone()
    except Exception as e:  # noqa: BLE001
        return _fail([f"读取帖子失败：{type(e).__name__}: {e}"], "自动截图失败：读取帖子失败")
    if post_row is None:
        return _fail([f"帖子不存在：{post_id}"], "自动截图失败：帖子不存在")

    # 优先尝试本地数据图卡片（纯离线 HTML -> headless PNG），不依赖 Chrome/CDP；
    # 只有调用方提供了 snapshot / market_fetcher / chart_renderer（或显式开启）才启用，
    # 旧调用方（如离线单测直接调用）保持原有网页截图路径不变。
    local_enabled = (
        bool(use_local_charts)
        if use_local_charts is not None
        else (snapshot is not None or market_fetcher is not None or chart_renderer is not None)
    )
    if local_enabled and _is_truthy_flag(getattr(config, "capture_local_charts", "1")):
        local_res = _capture_local_charts(
            conn, config, pid, post_row,
            snapshot=snapshot, market_fetcher=market_fetcher,
            chart_renderer=chart_renderer, warnings=warnings, now=now,
        )
        if local_res is not None:
            step_status = "warn" if local_res.get("warnings") else "ok"
            step_summary = f"本地数据图 {len(local_res.get('paths') or [])}/2 张"
            step_id = _record_step(step_status, step_summary, None)
            local_res["status"] = step_status
            local_res["step_id"] = step_id
            local_res["errors"] = list(errors)
            return local_res

    try:
        targets = select_capture_targets(conn, post_row)
    except Exception as e:  # noqa: BLE001
        return _fail([f"选择截图目标失败：{type(e).__name__}: {e}"], "自动截图失败：目标选择异常")
    if not targets:
        return _fail(["没有可用的安全公开截图目标"], "自动截图失败：无可用目标")
    if len(targets) < MIN_CAPTURE_PATHS:
        warnings.append(
            f"可用截图目标仅 {len(targets)} 个（需要 {MIN_CAPTURE_PATHS} 个互补目标："
            "行情图 + 话题页/白名单新闻页）；可补充贴合话题或关联新闻素材后重试"
        )
        return _fail(
            [
                f"可用截图目标仅 {len(targets)} 个（至少需要 {MIN_CAPTURE_PATHS} 张："
                "行情图 + 话题页/新闻页），不截图"
            ],
            f"自动截图失败：可用目标不足 {MIN_CAPTURE_PATHS} 个",
        )

    chrome_ok, chrome_err = _ensure_chrome(
        config, runner=runner, chrome_checker=chrome_checker, chrome_starter=chrome_starter
    )
    if not chrome_ok:
        return _fail([chrome_err or "CDP 不可达"], "自动截图失败：CDP / Chrome 不可用")

    post_date_safe = _safe_date(_row_get(post_row, "post_date"), config)
    base_dir = Path(config.data_dir) / "captures" / post_date_safe
    try:
        base_dir.mkdir(parents=True, exist_ok=True)
    except Exception as e:  # noqa: BLE001
        return _fail([f"创建截图目录失败：{type(e).__name__}: {e}"], "自动截图失败：目录不可写")

    env = _capture_env(config)
    timeout = HARNESS_TIMEOUT_SEC

    try:
        for idx, target in enumerate(targets, start=1):
            kind = re.sub(r"[^0-9A-Za-z_-]", "_", str(target.get("kind") or "shot")) or "shot"
            out_path = base_dir / f"post_{pid}_{idx}_{kind}.png"
            urls: List[str] = []
            primary = str(target.get("url") or "").strip()
            if primary:
                urls.append(primary)
            for fb in target.get("fallbacks") or []:
                fb_s = str(fb or "").strip()
                if fb_s and fb_s not in urls:
                    urls.append(fb_s)
            report: Dict[str, Any] = dict(target)
            report.update({"captured": False, "path": None, "attempts": []})
            captured = False
            if not urls:
                errors.append(f"目标 {idx}({kind}) 没有可用 URL")
                target_reports.append(report)
                continue
            target_errors_before = len(errors)

            for attempt_i, url in enumerate(urls):
                report["attempts"].append(url)
                last_attempt = attempt_i >= len(urls) - 1
                if not is_safe_public_url(url):
                    msg = f"目标 {idx}({kind}) URL 不安全，已拒绝：{url}"
                    errors.append(msg)
                    continue
                try:
                    if out_path.exists():
                        out_path.unlink()
                except OSError:
                    pass
                script = build_capture_script(url, str(out_path), kind=kind)
                try:
                    runner_res = _invoke_runner(
                        runner,
                        script,
                        env=env,
                        timeout=timeout,
                        url=url,
                        path=str(out_path),
                        config=config,
                    )
                except Exception as e:  # noqa: BLE001
                    msg = f"目标 {idx}({kind}) 截图失败（{url}）：{type(e).__name__}: {e}"
                    if last_attempt:
                        errors.append(msg)
                    else:
                        warnings.append(msg + "，尝试备选 URL")
                    continue
                if isinstance(runner_res, Mapping) and runner_res.get("ok") is False:
                    msg = (
                        f"目标 {idx}({kind}) runner 返回失败（{url}）："
                        f"{runner_res.get('error') or runner_res.get('errors') or '未知错误'}"
                    )
                    if last_attempt:
                        errors.append(msg)
                    else:
                        warnings.append(msg + "，尝试备选 URL")
                    continue

                valid, reason = _validate_capture_file(out_path, config)
                if valid:
                    stored = _stored_image_path(out_path, config)
                    paths.append(stored)
                    report["captured"] = True
                    report["path"] = stored
                    captured = True
                    break
                msg = f"目标 {idx}({kind}) 截图未通过校验（{url}）：{reason}"
                if not last_attempt:
                    warnings.append(msg + "，尝试备选 URL")
                else:
                    errors.append(msg)
                try:
                    if out_path.exists():
                        out_path.unlink()
                except OSError:
                    pass

            if not captured and len(errors) == target_errors_before:
                errors.append(f"目标 {idx}({kind}) 未截到合格图片")
            target_reports.append(report)

        if len(paths) >= MIN_CAPTURE_PATHS:
            try:
                conn.execute(
                    "UPDATE posts SET image_paths_json = ?, updated_at = ? WHERE id = ?",
                    (json.dumps(paths, ensure_ascii=False), _now_str(now, config), pid),
                )
                conn.commit()
            except Exception as e:  # noqa: BLE001
                errors.append(f"写入 image_paths_json 失败：{type(e).__name__}: {e}")
                paths = []
                try:
                    conn.rollback()
                except Exception:  # noqa: BLE001
                    pass
        elif paths:
            errors.append(
                f"仅截到 {len(paths)} 张合格图片（至少需要 {MIN_CAPTURE_PATHS} 张），"
                "不写入配图路径"
            )
    finally:
        # 收尾：best-effort 关闭 Agent Chrome（仅未 keep_chrome 且配置开启时）
        try:
            auto_stop = _is_truthy(getattr(config, "capture_auto_stop_chrome", "1"))
            if not keep_chrome and auto_stop:
                if chrome_stopper is not None:
                    try:
                        _call_hook(chrome_stopper, config)
                    except Exception as e:  # noqa: BLE001
                        warnings.append(f"关闭 Chrome 失败：{type(e).__name__}: {e}")
                elif runner is None:
                    stop_chrome(config)
        except Exception:  # noqa: BLE001
            pass

    ok = len(paths) >= MIN_CAPTURE_PATHS
    if ok:
        step_status = "warn" if errors else "ok"
        summary = f"自动截图 {len(paths)}/{len(targets)} 张"
        if errors:
            summary += f"，失败 {len(errors)} 项"
        step_id = _record_step(step_status, summary, "; ".join(errors) if errors else None)
        return {
            "ok": True,
            "post_id": pid,
            "status": step_status,
            "paths": paths,
            "errors": errors,
            "warnings": warnings,
            "targets": target_reports,
            "step_id": step_id,
        }

    step_id = _record_step(
        "error",
        f"自动截图失败：{len(paths)}/{len(targets)} 张合格（至少需要 {MIN_CAPTURE_PATHS} 张）",
        "; ".join(errors) if errors else "全部目标截图失败",
    )
    return {
        "ok": False,
        "post_id": pid,
        "status": "error",
        "paths": [],
        "errors": errors or ["全部目标截图失败"],
        "warnings": warnings,
        "targets": target_reports,
        "step_id": step_id,
    }


__all__ = [
    "STEP_CAPTURE",
    "MAX_CAPTURE_TARGETS",
    "MIN_CAPTURE_PATHS",
    "MEDIA_WHITELIST",
    "is_safe_public_url",
    "select_capture_targets",
    "is_blank_png",
    "needs_auto_capture",
    "default_chrome_checker",
    "default_chrome_starter",
    "default_chrome_stopper",
    "stop_chrome",
    "ensure_chrome",
    "build_capture_script",
    "default_market_fetcher",
    "capture_for_post",
]
