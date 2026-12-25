# -*- coding: utf-8 -*-
"""只读采集：话题榜存活更新、可选热门搜索摘要、OKX 公开行情 ticker。

复用 orbit.api.topic_list / orbit.api.search / orbit.api.topic_info（只读 HTTP），
行情直接抓 OKX 公开接口 /api/v5/market/ticker，写入 materials。
"""

from __future__ import annotations

import difflib
import json
import re
import sqlite3
import time
import urllib.parse
import urllib.request
from datetime import datetime
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from orbit import api

from . import db as dbmod
from .config import Config, get_tz, now_iso, parse_datetime, to_iso
from .rules import extract_asset_symbols, extract_topic_tags

OKX_TICKER_URL = "https://www.okx.com/api/v5/market/ticker"
OKX_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# 常见的追踪 / 营销 query 参数（规范化去重时剥离，保留有语义的参数）
TRACKING_QUERY_PARAMS = frozenset({
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content", "utm_id",
    "fbclid", "gclid", "dclid", "msclkid", "yclid", "mc_cid", "mc_eid", "igshid",
    "spm", "scm", "from", "source", "ref", "refer", "referrer", "share", "share_from",
    "sharer", "si", "feature", "s_cid", "wickedid", "twclid", "ttclid",
})

# 来源可信度权重（官方/一线媒体/链上数据 > 聚合快讯 > 未知自媒体）
_CREDIBLE_DOMAINS: Dict[str, float] = {
    # 官方 / 交易所 / 监管 / 宏观机构
    "okx.com": 1.0, "binance.com": 0.95, "coinbase.com": 0.95, "sec.gov": 1.0,
    "federalreserve.gov": 1.0, "treasury.gov": 1.0, "bls.gov": 1.0, "cftc.gov": 1.0,
    "kraken.com": 0.9, "bitfinex.com": 0.85,
    # 一线媒体
    "reuters.com": 0.95, "bloomberg.com": 0.95, "wsj.com": 0.9, "ft.com": 0.9,
    "coindesk.com": 0.85, "theblock.co": 0.85, "cointelegraph.com": 0.8, "decrypt.co": 0.8,
    "farside.co.uk": 0.9,
    # 链上 / 数据
    "defillama.com": 0.9, "llama.fi": 0.9, "coingecko.com": 0.9, "glassnode.com": 0.9,
    "etherscan.io": 0.85, "alternative.me": 0.85, "deribit.com": 0.9,
    "wisesheets.io": 0.6, "tradingview.com": 0.6,
}
_AGGREGATOR_SOURCES = frozenset({"okx_search", "aggregator", "rss", "feed"})

_NORM_TITLE_STRIP_RE = re.compile(r"[\s\u3000!-/:-@\[-`{-~，。！？；：、（）【】「」『』《》“”‘’·…—\-]+")


def normalize_material_url(url: Any) -> str:
    """规范化素材 URL：去掉追踪参数、排序保留语义参数、去末尾斜杠与 fragment。"""
    raw = str(url or "").strip()
    if not raw:
        return ""
    try:
        parts = urllib.parse.urlsplit(raw)
    except ValueError:
        return raw
    scheme = (parts.scheme or "http").lower()
    host = (parts.netloc or "").lower().rstrip(".")
    query_pairs = []
    try:
        for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True):
            if k.strip().lower() in TRACKING_QUERY_PARAMS:
                continue
            query_pairs.append((k, v))
    except ValueError:
        query_pairs = []
    query_pairs.sort()
    query = urllib.parse.urlencode(query_pairs)
    path = parts.path or "/"
    if len(path) > 1 and path.endswith("/"):
        path = path.rstrip("/")
    return urllib.parse.urlunsplit((scheme, host, path, query, ""))


def normalize_material_title(title: Any) -> str:
    """标题归一化：全角转半角风格、去空白与标点、统一小写。"""
    s = str(title or "").strip()
    if not s:
        return ""
    # 全角字母数字转半角
    out_chars: List[str] = []
    for ch in s:
        code = ord(ch)
        if 0xFF01 <= code <= 0xFF5E:
            out_chars.append(chr(code - 0xFEE0))
        elif code == 0x3000:
            out_chars.append(" ")
        else:
            out_chars.append(ch)
    s = "".join(out_chars).lower()
    s = _NORM_TITLE_STRIP_RE.sub("", s)
    return s


def material_title_similarity(title_a: Any, title_b: Any) -> float:
    """归一化标题相似度（0..1）；任一侧为空返回 0。"""
    a = normalize_material_title(title_a)
    b = normalize_material_title(title_b)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    if len(a) < 4 or len(b) < 4:
        return 1.0 if a == b else 0.0
    return float(difflib.SequenceMatcher(None, a, b).ratio())


def is_duplicate_material(
    candidate: Dict[str, Any],
    existing: Sequence[Dict[str, Any]],
    *,
    url: Optional[str] = None,
    title: Optional[str] = None,
    threshold: float = 0.88,
) -> Optional[Dict[str, Any]]:
    """判断候选素材是否与已有素材重复（同 norm URL 或标题相似度 ≥ threshold）。"""
    if not isinstance(candidate, Mapping):
        candidate = {}
    cur_url = url if url is not None else candidate.get("url") or candidate.get("norm_url")
    cur_title = title if title is not None else candidate.get("title")
    norm_url = normalize_material_url(cur_url)
    for item in existing or []:
        if not isinstance(item, Mapping):
            continue
        other_url = normalize_material_url(item.get("norm_url") or item.get("url"))
        if norm_url and other_url and norm_url == other_url:
            return dict(item)
        if material_title_similarity(cur_title, item.get("title")) >= threshold:
            return dict(item)
    return None


def source_credibility_weight(source: Any = "", url: Any = "") -> float:
    """来源可信度权重：官方/监管 1.0、一线媒体 ~0.85、链上数据 ~0.9、聚合 0.6、未知 0.45。

    社区搜索（okx_search）等聚合来源即使链接落在 okx.com 上也按 0.6 处理（UGC，不是官方公告）；
    官方行情（okx_market）等按域名/来源类型正常加权。
    """
    src = str(source or "").strip().lower()
    if src in _AGGREGATOR_SOURCES or "search" in src or "hot" in src:
        return 0.6
    host = ""
    raw_url = str(url or "").strip()
    if raw_url:
        try:
            host = (urllib.parse.urlsplit(raw_url).hostname or "").lower().rstrip(".")
        except ValueError:
            host = ""
    if host:
        for domain, weight in _CREDIBLE_DOMAINS.items():
            if host == domain or host.endswith("." + domain):
                return float(weight)
    if src in ("official", "regulator", "exchange"):
        return 1.0
    if src in ("media", "news"):
        return 0.8
    if src in ("onchain", "data", "metrics"):
        return 0.9
    return 0.45


def freshness_weight(published_at: Any, now: Any = None, tz_name: Optional[str] = None) -> float:
    """时效衰减权重：0–6h 1.0；6–24h 0.8；24–48h 0.55；>48h 0.25；未知 0.5。"""
    pub = parse_datetime(published_at, tz_name) if published_at not in (None, "") else None
    if pub is None:
        return 0.5
    now_dt = parse_datetime(now, tz_name) if now is not None else None
    if now_dt is None:
        now_dt = datetime.now(get_tz(tz_name))
    try:
        age_h = (now_dt - pub).total_seconds() / 3600.0
    except Exception:  # noqa: BLE001
        return 0.5
    if age_h < 0:
        return 1.0
    if age_h <= 6:
        return 1.0
    if age_h <= 24:
        return 0.8
    if age_h <= 48:
        return 0.55
    return 0.25


def material_weight(
    source: Any,
    url: Any = "",
    published_at: Any = None,
    *,
    now: Any = None,
    tz_name: Optional[str] = None,
) -> Dict[str, float]:
    """综合素材权重：可信度 × 时效衰减。"""
    cred = source_credibility_weight(source, url)
    fresh = freshness_weight(published_at, now=now, tz_name=tz_name)
    return {
        "credibility": round(cred, 3),
        "freshness": round(fresh, 3),
        "weight": round(cred * fresh, 4),
    }


def analyze_material_tags(title: Any, summary: Any = "") -> Dict[str, List[str]]:
    """自动资产 / 题材标签：返回 {coins: [...], topics: [...]}。"""
    text = f"{title or ''}\n{summary or ''}"
    coins = extract_asset_symbols(text)
    topics = extract_topic_tags(text)
    return {"coins": coins, "topics": topics}


def dedupe_material_rows(
    rows: Sequence[Dict[str, Any]],
    *,
    threshold: float = 0.88,
) -> Tuple[List[Dict[str, Any]], int]:
    """对素材列表做 URL + 标题相似度去重，保留先出现的条目，返回 (保留列表, 丢弃数)。"""
    kept: List[Dict[str, Any]] = []
    dropped = 0
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        if is_duplicate_material(row, kept, threshold=threshold) is not None:
            dropped += 1
            continue
        kept.append(row)
    return kept, dropped


def _ts(value: Any, config: Optional[Config]) -> str:
    tz_name = config.tz if config is not None else "Asia/Shanghai"
    if value is None:
        return now_iso(tz_name)
    dt = parse_datetime(value, tz_name)
    return to_iso(dt, tz_name) if dt is not None else str(value)


def _to_iso_optional(value: Any, config: Optional[Config]) -> Optional[str]:
    if value in (None, ""):
        return None
    tz_name = config.tz if config is not None else "Asia/Shanghai"
    dt = parse_datetime(value, tz_name)
    return to_iso(dt, tz_name) if dt is not None else str(value)


def _clip(text: Any, n: int = 200) -> str:
    s = str(text or "").replace("\r", " ").replace("\n", " ")
    s = " ".join(s.split())
    return s if len(s) <= n else s[: n - 1] + "…"


def _topic_info_alive(info: Any) -> bool:
    """判断 topic_info 返回值是否说明话题仍在线。"""
    if not info:
        return False
    if isinstance(info, dict):
        for key in ("isAlive", "is_alive", "online", "alive"):
            if key in info and info[key] is not None:
                val = info[key]
                if isinstance(val, bool):
                    return val
                if isinstance(val, (int, float)):
                    return bool(val)
                if isinstance(val, str):
                    return val.strip().lower() in ("1", "true", "yes", "alive", "online", "ok")
        if any(info.get(k) not in (None, "") for k in ("id", "topicId", "activityKey", "title")):
            return True
        return False
    return bool(info)


# ---------------------------------------------------------------------------
# 1) 话题榜
# ---------------------------------------------------------------------------

def collect_topics(
    conn: sqlite3.Connection,
    config: Optional[Config] = None,
    *,
    size: int = 20,
    api_client: Any = None,
    now: Any = None,
) -> Dict[str, Any]:
    """拉话题榜写入 topics；对旧存活但本次缺席的话题用 topic_info 单查确认。"""
    client = api_client or api
    seen_at = _ts(now, config)
    data = client.topic_list(size=size) or {}
    rows = data.get("contentTopicList") or []

    seen_ids: List[str] = []
    seen_set = set()
    for topic in rows:
        if not isinstance(topic, dict):
            continue
        tid = topic.get("id")
        if tid in (None, ""):
            tid = topic.get("topicId") or topic.get("activityKey")
        if tid in (None, ""):
            continue
        tid_s = str(tid)
        if tid_s in seen_set:
            continue
        seen_set.add(tid_s)
        seen_ids.append(tid_s)
        dbmod.upsert_topic(conn, topic, seen_at=seen_at)

    stats: Dict[str, Any] = {
        "topics_seen": len(seen_ids),
        "topics_marked_dead": 0,
        "topics_verified_alive": 0,
        "topics_verify_failed": 0,
        "dead_topic_ids": [],
        "verify_failed_ids": [],
    }

    alive_rows = conn.execute("SELECT topic_id FROM topics WHERE is_alive = 1").fetchall()
    for row in alive_rows:
        tid = str(row["topic_id"])
        if tid in seen_set:
            continue
        try:
            info = client.topic_info(tid)
        except Exception as e:  # noqa: BLE001
            # 单查失败：不确定是否下架，保持 is_alive=1，避免误标
            stats["topics_verify_failed"] += 1
            stats["verify_failed_ids"].append(tid)
            stats.setdefault("verify_errors", {})[tid] = _clip(e, 160)
            continue
        if _topic_info_alive(info):
            stats["topics_verified_alive"] += 1
        else:
            dbmod.mark_topic_missing(conn, tid, missing_at=seen_at)
            stats["topics_marked_dead"] += 1
            stats["dead_topic_ids"].append(tid)

    return stats


# ---------------------------------------------------------------------------
# 2) 热门搜索摘要
# ---------------------------------------------------------------------------

def collect_search(
    conn: sqlite3.Connection,
    config: Optional[Config] = None,
    *,
    coins: Sequence[str] = ("BTC", "ETH"),
    size: int = 10,
    api_client: Any = None,
    now: Any = None,
) -> Dict[str, Any]:
    """按币种搜索热门帖，摘要写入 materials（source='okx_search'），并做去重/加权/标签。"""
    client = api_client or api
    fetched_at = _ts(now, config)
    stats: Dict[str, Any] = {
        "coins": list(coins),
        "rows_seen": 0,
        "materials_upserted": 0,
        "duplicates_skipped": 0,
    }
    # 同一次采集内：不同 external_id 但 URL/标题重复的素材只保留一条（同 id 仍 upsert 合并标签）
    seen_norm_urls: Dict[str, str] = {}
    seen_titles: List[Tuple[str, str]] = []
    tz_name = getattr(config, "tz", None) if config is not None else None
    for coin in coins:
        data = client.search(coin, size=size) or {}
        rows = data.get("contentDataList") or data.get("list") or []
        for row in rows:
            if not isinstance(row, dict):
                continue
            cid = row.get("contentId") or row.get("id")
            if cid in (None, ""):
                continue
            cid_s = str(cid)
            stats["rows_seen"] += 1
            title = row.get("title") or ""
            content = row.get("content") or row.get("excerpt") or ""
            share_url = row.get("shareUrl") or ""
            url = share_url or f"{api.BASE_URL}/zh-hans/orbit/post/{cid_s}"
            normalized_url = normalize_material_url(url)
            published_at = _to_iso_optional(
                row.get("publishTime") or row.get("createTime"), config
            )
            # 跨 id 重复检测（同一 external_id 仍走幂等 upsert 合并 coin_tags）
            dup_with: Optional[str] = None
            if normalized_url and normalized_url in seen_norm_urls and seen_norm_urls[normalized_url] != cid_s:
                dup_with = seen_norm_urls[normalized_url]
            elif title:
                sim_hit = is_duplicate_material(
                    {"title": title, "norm_url": normalized_url},
                    [{"title": t, "norm_url": u} for t, u in seen_titles],
                    threshold=0.88,
                )
                if sim_hit is not None:
                    hit_ext = seen_norm_urls.get(str(sim_hit.get("norm_url") or ""), "")
                    if hit_ext and hit_ext != cid_s:
                        dup_with = hit_ext
            if dup_with is not None:
                stats["duplicates_skipped"] += 1
                continue
            auto_tags = analyze_material_tags(title, content)
            coin_tags: List[str] = [str(coin).upper()]
            for sym in auto_tags["coins"]:
                if sym not in coin_tags:
                    coin_tags.append(sym)
            topic_tags = auto_tags["topics"]
            weights = material_weight(
                "okx_search", normalized_url or url, published_at, now=fetched_at, tz_name=tz_name,
            )
            meta = {
                "norm_url": normalized_url,
                "credibility": weights["credibility"],
                "freshness": weights["freshness"],
                "weight": weights["weight"],
                "detected_coins": auto_tags["coins"],
                "detected_topics": topic_tags,
            }
            dbmod.upsert_material(
                conn,
                "okx_search",
                cid_s,
                title=_clip(title, 200) if title else "",
                url=url,
                summary=_clip(content, 240),
                coin_tags=coin_tags,
                topic_tags=topic_tags,
                published_at=published_at,
                fetched_at=fetched_at,
                raw=row,
                meta=meta,
            )
            if normalized_url:
                seen_norm_urls[normalized_url] = cid_s
            if title:
                seen_titles.append((title, normalized_url))
            stats["materials_upserted"] += 1
    return stats


# ---------------------------------------------------------------------------
# 3) OKX 公开行情
# ---------------------------------------------------------------------------

def fetch_ticker(config: Optional[Config], inst_id: str, *, timeout: float = 10.0) -> Dict[str, Any]:
    """GET OKX 公开 ticker，返回 data[0] 字典。"""
    proxy = ""
    if config is not None:
        proxy = (config.okx_proxy or "").strip()
    if proxy.lower() in ("direct", "none", "off", ""):
        handler = urllib.request.ProxyHandler({})
    else:
        handler = urllib.request.ProxyHandler({"http": proxy, "https": proxy})
    opener = urllib.request.build_opener(handler)
    url = OKX_TICKER_URL + "?" + urllib.parse.urlencode({"instId": inst_id})
    req = urllib.request.Request(
        url,
        headers={"accept": "application/json", "user-agent": OKX_USER_AGENT},
        method="GET",
    )
    with opener.open(req, timeout=timeout) as resp:
        body = resp.read().decode("utf-8", "replace")
    data = json.loads(body)
    if str(data.get("code")) != "0":
        raise RuntimeError(f"OKX ticker 错误：code={data.get('code')} msg={data.get('msg')}")
    rows = data.get("data") or []
    if not rows:
        raise RuntimeError(f"OKX ticker 返回空数据：{inst_id}")
    return rows[0]


def _ticker_summary(t: Dict[str, Any]) -> str:
    last = t.get("last")
    open24 = t.get("open24h")
    change = ""
    try:
        if last not in (None, "") and open24 not in (None, "", 0):
            pct = (float(last) - float(open24)) / float(open24) * 100.0
            change = f"{pct:+.2f}%"
    except (TypeError, ValueError, ZeroDivisionError):
        change = ""
    return (
        f"last={last} 24h开={open24} 24h高={t.get('high24h')} "
        f"24h低={t.get('low24h')} 24h量={t.get('volCcy24h')}"
        + (f" 24h涨跌={change}" if change else "")
    )


def collect_market(
    conn: sqlite3.Connection,
    config: Optional[Config] = None,
    *,
    symbols: Sequence[str] = ("BTC-USDT", "ETH-USDT"),
    ticker_fetcher: Optional[Callable[[str], Dict[str, Any]]] = None,
    now: Any = None,
) -> Dict[str, Any]:
    """抓取 OKX 公开行情 BTC-USDT / ETH-USDT ticker，写入 materials（source='okx_market'）。"""
    fetcher = ticker_fetcher or (lambda sym: fetch_ticker(config, sym))
    fetched_at = _ts(now, config)
    stats: Dict[str, Any] = {"symbols": list(symbols), "materials_upserted": 0, "errors": []}
    for sym in symbols:
        try:
            raw = fetcher(sym)
        except Exception as e:  # noqa: BLE001
            stats["errors"].append(f"{sym}: {e}")
            continue
        if (
            isinstance(raw, dict)
            and isinstance(raw.get("data"), list)
            and raw["data"]
            and isinstance(raw["data"][0], dict)
        ):
            raw = raw["data"][0]
        if not isinstance(raw, dict):
            stats["errors"].append(f"{sym}: ticker 返回非字典")
            continue
        inst_id = str(raw.get("instId") or sym)
        ts = raw.get("ts") or str(int(time.time() * 1000))
        external_id = f"{inst_id}:{ts}"
        coin = inst_id.split("-")[0].upper()
        published_at = _to_iso_optional(ts, config)
        url = f"https://www.okx.com/zh-hans/trade-spot/{inst_id.lower()}"
        summary_text = _ticker_summary(raw)
        auto_tags = analyze_material_tags(f"OKX 行情 {inst_id}", summary_text)
        topic_tags = auto_tags["topics"]
        weights = material_weight(
            "okx_market", url, published_at, now=fetched_at,
            tz_name=(config.tz if config is not None else None),
        )
        meta = {
            "norm_url": normalize_material_url(url),
            "credibility": weights["credibility"],
            "freshness": weights["freshness"],
            "weight": weights["weight"],
            "detected_coins": auto_tags["coins"],
            "detected_topics": topic_tags,
        }
        dbmod.upsert_material(
            conn,
            "okx_market",
            external_id,
            title=f"OKX 行情 {inst_id}",
            url=url,
            summary=summary_text,
            coin_tags=[coin],
            topic_tags=topic_tags,
            published_at=published_at,
            fetched_at=fetched_at,
            raw=raw,
            meta=meta,
        )
        stats["materials_upserted"] += 1
    return stats


# ---------------------------------------------------------------------------
# 组合入口
# ---------------------------------------------------------------------------

def _brief(value: Any, n: int = 400) -> str:
    try:
        s = json.dumps(value, ensure_ascii=False, default=str)
    except TypeError:
        s = str(value)
    return s if len(s) <= n else s[: n - 1] + "…"


def collect_all(
    conn: sqlite3.Connection,
    config: Config,
    *,
    with_search: bool = False,
    topic_size: int = 20,
    search_size: int = 10,
    coins: Sequence[str] = ("BTC", "ETH"),
    symbols: Sequence[str] = ("BTC-USDT", "ETH-USDT"),
    api_client: Any = None,
    ticker_fetcher: Optional[Callable[[str], Dict[str, Any]]] = None,
    now: Any = None,
) -> Dict[str, Any]:
    """执行话题榜 +（可选）搜索 + 行情采集，并记录 step_runs。"""
    client = api_client or api
    tz_name = config.tz
    result: Dict[str, Any] = {
        "topics": None,
        "search": None,
        "market": None,
        "errors": [],
        "status": "ok",
    }
    phase_statuses: List[str] = []

    def _run_phase(key: str, step_name: str, fn: Callable[[], Dict[str, Any]]) -> None:
        started = now_iso(tz_name)
        try:
            res = fn()
        except Exception as e:  # noqa: BLE001
            result["errors"].append(f"{step_name}: {e}")
            phase_statuses.append("error")
            dbmod.record_step_run(
                conn,
                step_name,
                started_at=started,
                finished_at=now_iso(tz_name),
                status="error",
                summary=f"{step_name} 失败",
                error_text=str(e),
            )
            return
        result[key] = res
        errs = res.get("errors") if isinstance(res, dict) else None
        st = "warn" if errs else "ok"
        if errs:
            result["errors"].extend(f"{step_name}: {x}" for x in errs)
        phase_statuses.append(st)
        dbmod.record_step_run(
            conn,
            step_name,
            started_at=started,
            finished_at=now_iso(tz_name),
            status=st,
            summary=_brief(res),
            error_text="; ".join(str(x) for x in errs) if errs else None,
        )

    _run_phase(
        "topics",
        "collect_topics",
        lambda: collect_topics(conn, config, size=topic_size, api_client=client, now=now),
    )
    if with_search:
        _run_phase(
            "search",
            "collect_search",
            lambda: collect_search(
                conn, config, coins=coins, size=search_size, api_client=client, now=now
            ),
        )
    _run_phase(
        "market",
        "collect_market",
        lambda: collect_market(
            conn, config, symbols=symbols, ticker_fetcher=ticker_fetcher, now=now
        ),
    )

    if "error" in phase_statuses:
        result["status"] = "error"
    elif "warn" in phase_statuses:
        result["status"] = "warn"
    else:
        result["status"] = "ok"

    dbmod.record_step_run(
        conn,
        "collect",
        started_at=now_iso(tz_name),
        finished_at=now_iso(tz_name),
        status=result["status"],
        summary=(
            f"topics={((result['topics'] or {}).get('topics_seen', '-'))} "
            f"search={'on' if with_search else 'off'} "
            f"market={((result['market'] or {}).get('materials_upserted', '-'))} "
            f"errors={len(result['errors'])}"
        ),
        error_text="; ".join(result["errors"]) if result["errors"] else None,
    )
    return result
