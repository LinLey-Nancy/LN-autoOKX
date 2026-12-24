# -*- coding: utf-8 -*-
"""只读采集：话题榜存活更新、可选热门搜索摘要、OKX 公开行情 ticker。

复用 orbit.api.topic_list / orbit.api.search / orbit.api.topic_info（只读 HTTP），
行情直接抓 OKX 公开接口 /api/v5/market/ticker，写入 materials。
"""

from __future__ import annotations

import json
import sqlite3
import time
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence

from orbit import api

from . import db as dbmod
from .config import Config, now_iso, parse_datetime, to_iso

OKX_TICKER_URL = "https://www.okx.com/api/v5/market/ticker"
OKX_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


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
    """按币种搜索热门帖，摘要写入 materials（source='okx_search'）。"""
    client = api_client or api
    fetched_at = _ts(now, config)
    stats: Dict[str, Any] = {"coins": list(coins), "rows_seen": 0, "materials_upserted": 0}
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
            title = row.get("title") or ""
            content = row.get("content") or row.get("excerpt") or ""
            share_url = row.get("shareUrl") or ""
            url = share_url or f"{api.BASE_URL}/zh-hans/orbit/post/{cid_s}"
            published_at = _to_iso_optional(
                row.get("publishTime") or row.get("createTime"), config
            )
            dbmod.upsert_material(
                conn,
                "okx_search",
                cid_s,
                title=_clip(title, 200) if title else "",
                url=url,
                summary=_clip(content, 240),
                coin_tags=[coin],
                published_at=published_at,
                fetched_at=fetched_at,
                raw=row,
            )
            stats["rows_seen"] += 1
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
        dbmod.upsert_material(
            conn,
            "okx_market",
            external_id,
            title=f"OKX 行情 {inst_id}",
            url=url,
            summary=_ticker_summary(raw),
            coin_tags=[coin],
            published_at=published_at,
            fetched_at=fetched_at,
            raw=raw,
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
