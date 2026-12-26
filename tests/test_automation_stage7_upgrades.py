# -*- coding: utf-8 -*-
"""阶段 7 自动化测试（全离线）：

- 个人观点（user_notes）：CRUD / 类别与 TTL / 价位锚点提取与误提取防护 / 硬规则时效 /
  LLM 复核 valid、invalid、异常降级 / 预留防重复消费 / draft 失败不消费 / 提示词注入；
- 扩展行情（market）：CNBC UNCH 不伪造涨跌 / 各源独立失败与缓存 / 分组格式化；
- 采集（collect）：URL 与标题去重 / 来源可信度 / 时效衰减 / 自动题材标签；
- 数据图（charts）：HTML 转义 / 无外链 / 4 种模板不截断关键字段 / 无头浏览器不可用优雅回退 /
  PNG 校验；capture 优先本地数据图、失败回退且不误删旧图；
- 预测卡（predictions）：本地 JSON 合法/损坏/过期、只读与远端安全降级；
- 评论种子（replies）：严格排除 spam/abuse/risk、脱敏、去重、喂给 plan_day；
- 流水线（pipeline）与复盘（digest）：short ≤500 vs long ≤1200 门禁差异及长文硬拦截、
  by_post_kind / by_topic_source 统计与小样本提示；
- Telegram Bot 新命令（/note /idea /投喂 /notes /delnote /cards）与白名单鉴权；
- 全量提示词契约：README 占位符表与模板 100% 一致，strict=True 全部可渲染。
"""

from __future__ import annotations

import json
import os
import re
import struct
import sys
import tempfile
import unittest
import zlib
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from automation import actions as actions_mod
from automation import capture as capture_mod
from automation import charts as charts_mod
from automation import collect as collect_mod
from automation import db as dbmod
from automation import digest as digest_mod
from automation import market as market_mod
from automation import pipeline as pipeline_mod
from automation import predictions as predictions_mod
from automation import prompts_loader
from automation import replies as replies_mod
from automation import rules as rules_mod
from automation import tg_bot as tg_bot_mod
from automation import user_notes as user_notes_mod
from automation.config import get_tz, load_config, parse_datetime, to_iso

NOW = "2026-12-25T15:00:00+08:00"
NOW_DT = parse_datetime(NOW)


# ---------------------------------------------------------------------------
# 测试辅助
# ---------------------------------------------------------------------------

def make_config(tmp: Path, env=None):
    merged = {"OKX_TZ": "Asia/Shanghai", "OKX_PROXY": "direct"}
    if env:
        merged.update(env)
    return load_config(root_dir=tmp, env=merged, use_dotenv=False)


@contextmanager
def temp_env(env=None):
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        cfg = make_config(root, env)
        conn = dbmod.init_db(cfg.db_path)
        try:
            yield root, cfg, conn
        finally:
            conn.close()


def insert_post(conn, **fields):
    data = {
        "post_date": "2026-12-25",
        "status": "planned",
        "ending_type": "陈述",
        "has_images": 0,
        "source_origin": "auto",
        "created_at": "2026-12-25T09:00:00+08:00",
        "updated_at": "2026-12-25T09:00:00+08:00",
    }
    data.update(fields)
    keys = list(data.keys())
    sql = f"INSERT INTO posts({', '.join(keys)}) VALUES ({', '.join('?' for _ in keys)})"
    cur = conn.execute(sql, [data[k] for k in keys])
    conn.commit()
    return int(cur.lastrowid)


def _png_chunk(ctype: bytes, data: bytes) -> bytes:
    return (
        struct.pack(">I", len(data))
        + ctype
        + data
        + struct.pack(">I", zlib.crc32(ctype + data) & 0xFFFFFFFF)
    )


def make_png_bytes(width: int = 640, height: int = 480, mode: str = "pattern") -> bytes:
    raw = bytearray()
    for y in range(height):
        raw.append(0)
        for x in range(width):
            if mode == "white":
                r = g = b = 255
            else:
                r = (x * 7 + y * 3) % 256
                g = (x * 5 + y * 11) % 256
                b = (x * 13 + y * 17) % 256
            raw.extend((r, g, b))
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", zlib.compress(bytes(raw), 6))
        + _png_chunk(b"IEND", b"")
    )


def write_png(path, mode: str = "pattern", width: int = 640, height: int = 480):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(make_png_bytes(width, height, mode))
    return p


class ScriptedLLM:
    """可脚本化假 LLM：记录调用并依次返回预设响应（Exception 会抛出）。"""

    def __init__(self, *, json_responses=None, pick_responses=None, text_responses=None):
        self.json_responses = list(json_responses or [])
        self.pick_responses = list(pick_responses or [])
        self.text_responses = list(text_responses or [])
        self.calls = []

    def generate_json(self, prompt, system="", effort=None, **kwargs):
        self.calls.append({"method": "generate_json", "prompt": prompt, "system": system, "effort": effort})
        item = (
            self.json_responses.pop(0)
            if self.json_responses
            else {"valid": True, "reason": "默认有效", "adaptation_hint": ""}
        )
        if isinstance(item, BaseException):
            raise item
        return item

    def generate_text(self, prompt, system="", effort=None, **kwargs):
        self.calls.append({"method": "generate_text", "prompt": prompt, "system": system, "effort": effort})
        item = self.text_responses.pop(0) if self.text_responses else ""
        if isinstance(item, BaseException):
            raise item
        return item

    def generate_candidates_and_pick(
        self, task_prompt, rubric_prompt, n=3, system="", effort=None,
        judge_effort="max", judge_context=None, **kwargs,
    ):
        self.calls.append({
            "method": "pick",
            "task_prompt": task_prompt,
            "rubric_prompt": rubric_prompt,
            "n": n,
            "system": system,
            "judge_context": judge_context,
        })
        item = self.pick_responses.pop(0) if self.pick_responses else {
            "chosen": "{}", "chosen_index": 0, "score": 1.0, "reason": "默认", "candidates": [],
        }
        if isinstance(item, BaseException):
            raise item
        return item


class TextOnlyLLM:
    """只有 generate_text 的假 LLM（验证 _llm_json 的文本路径）。"""

    def __init__(self, text: str):
        self.text = text
        self.calls = []

    def generate_text(self, prompt, system="", effort=None):
        self.calls.append({"prompt": prompt, "system": system, "effort": effort})
        return SimpleNamespace(text=self.text)


def sample_snapshot():
    """与线上形状一致的离线快照（含扩展源；US10Y/DXY 无涨跌）。"""
    return {
        "fetched_at": "2026-12-25T15:27:00+08:00",
        "status": "ok",
        "coins": {
            "BTC": {
                "symbol": "BTC",
                "ok": True,
                "ticker": {
                    "last": 49649.0, "open24h": 47808.0, "high24h": 49975.0,
                    "low24h": 47753.0, "change_24h_pct": 3.8506,
                },
                "indicators_4h": {"count": 100, "last_close": 49614.0, "ma20": 47346.5, "ma60": 46137.1, "rsi14": 65.8},
                "volume_1h": {"bars": 48, "change_pct": 99.88, "prior_24h_vol": 6495.0, "recent_24h_vol": 12984.0},
                "funding_rate": {"rate": -0.0000126, "rate_pct": -0.0012639},
                "open_interest": {"oi": 3440676.0, "oi_ccy": 34406.77, "oi_usd": 3440676.0},
                "errors": [],
            },
            "ETH": {
                "symbol": "ETH",
                "ok": True,
                "ticker": {
                    "last": 1568.67, "open24h": 1551.59, "high24h": 1604.13,
                    "low24h": 1526.38, "change_24h_pct": 1.1008,
                },
                "indicators_4h": {"count": 100, "last_close": 1568.0, "ma20": 1524.9, "ma60": 1488.9, "rsi14": 58.5},
                "volume_1h": {"bars": 48, "change_pct": 53.66},
                "funding_rate": {"rate": -0.0000012, "rate_pct": -0.0001238},
                "open_interest": {"oi": 6685340.0, "oi_ccy": 668534.1, "oi_usd": 6685340.0},
                "errors": [],
            },
        },
        "errors": [],
        "extended": {
            "status": "ok",
            "sources": {},
            "errors": [],
            "data": {
                "fear_greed": {
                    "value": 15, "classification": "Extreme Fear", "classification_cn": "极度恐惧",
                    "prev_value": 13, "timestamp": 1798156800,
                },
                "global": {
                    "total_market_cap_usd": 1833345302239.56,
                    "total_volume_24h_usd": 76862024619.60,
                    "btc_dominance_pct": 54.54,
                    "eth_dominance_pct": 10.50,
                    "market_cap_change_24h_pct": 0.34,
                    "updated_at": "2026-12-25T15:19:21+08:00",
                },
                "stablecoins": {
                    "total_usd": 282308975621.68,
                    "change_1d_pct": 0.47,
                    "change_7d_pct": -0.17,
                    "change_30d_pct": -0.47,
                    "top": [
                        {"symbol": "USDT", "name": "Tether", "usd": 169536051184.78},
                        {"symbol": "USDC", "name": "USD Coin", "usd": 69148917063.28},
                    ],
                },
                "options": {
                    "BTC": {"total_open_interest": 496904.8, "put_call_ratio": 0.69, "avg_iv_pct": 102.7, "nearest_expiry": "25DEC26", "max_pain": 60000.0},
                    "ETH": {"total_open_interest": 1942071.0, "put_call_ratio": 0.58, "avg_iv_pct": 123.0, "nearest_expiry": "25DEC26", "max_pain": 1700.0},
                },
                "cross_market": {
                    "SPX": {"price": 7430.93, "change_1d_pct": 0.71, "change_abs": 52.49, "label": "标普500", "provider": "cnbc"},
                    "NDX": {"price": 28003.512, "change_1d_pct": 0.5, "change_abs": 138.47, "label": "纳斯达克100", "provider": "cnbc"},
                    "GOLD": {"price": 3651.5, "change_1d_pct": 0.91, "change_abs": 32.9, "label": "黄金", "provider": "cnbc"},
                    "WTI": {"price": 80.63, "change_1d_pct": -0.81, "change_abs": -0.66, "label": "WTI原油", "provider": "cnbc"},
                    "BRENT": {"price": 90.59, "change_1d_pct": -0.07, "change_abs": -0.06, "label": "布伦特原油", "provider": "cnbc"},
                    "US10Y": {"price": 5.028, "change_1d_pct": None, "change_abs": None, "label": "美债10Y收益率", "provider": "cnbc"},
                    "DXY": {"price": 106.064, "change_1d_pct": None, "change_abs": None, "label": "美元指数", "provider": "cnbc"},
                },
            },
        },
    }


def make_freshness_snapshot(btc_last=47050.0):
    return {
        "fetched_at": "2026-12-25T15:00:00+08:00",
        "status": "ok",
        "coins": {
            "BTC": {
                "symbol": "BTC", "ok": True,
                "ticker": {"last": btc_last, "open24h": 46500.0, "high24h": 47300.0, "low24h": 46000.0, "change_24h_pct": 1.1},
            }
        },
        "errors": [],
    }


# ---------------------------------------------------------------------------
# 1. user_notes：录入 / 提取 / TTL / CRUD
# ---------------------------------------------------------------------------

class TestUserNotesCore(unittest.TestCase):
    def test_add_list_get_delete_and_classification(self):
        with temp_env() as (_root, cfg, conn):
            price_note = user_notes_mod.add_note(
                conn, "BTC 48000 先看站稳，跌破 47000 就止损", config=cfg,
                now="2026-12-25T10:00:00+08:00",
            )
            self.assertEqual(price_note["scope"], "price")
            self.assertEqual(price_note["ttl_hours"], 8.0)
            self.assertAlmostEqual(price_note["ttl_hours"], 8.0)
            self.assertIn("BTC", price_note["symbols"])
            self.assertEqual(price_note["source"], "cli")
            anchors = price_note["price_anchors"]
            self.assertTrue(any(a["symbol"] == "BTC" and a["price"] == 48000.0 for a in anchors))
            self.assertTrue(any(a["symbol"] == "BTC" and a["price"] == 47000.0 for a in anchors))
            self.assertEqual(price_note["created_at"], "2026-12-25T10:00:00+08:00")
            self.assertEqual(price_note["expires_at"], "2026-12-25T18:00:00+08:00")
            self.assertEqual(price_note["status"], "active")

            event_note = user_notes_mod.add_note(
                conn, "今晚 21:00 费率转负，先看反弹", config=cfg,
                now="2026-12-25T10:00:00+08:00", source="telegram",
            )
            self.assertEqual(event_note["scope"], "event")
            self.assertEqual(event_note["ttl_hours"], 18.0)
            self.assertEqual(event_note["source"], "telegram")

            ever_note = user_notes_mod.add_note(
                conn, "交易纪律：永远不满仓，止损纪律比点位重要", config=cfg,
                now="2026-12-25T10:00:00+08:00",
            )
            self.assertEqual(ever_note["scope"], "evergreen")
            self.assertEqual(ever_note["ttl_hours"], 168.0)
            self.assertEqual(ever_note["price_anchors"], [])

            general_note = user_notes_mod.add_note(
                conn, "最近市场情绪有点反复", config=cfg, now="2026-12-25T10:00:00+08:00",
            )
            self.assertEqual(general_note["scope"], "general")
            self.assertEqual(general_note["ttl_hours"], 24.0)

            all_notes = user_notes_mod.list_notes(conn, limit=10)
            self.assertEqual(len(all_notes), 4)
            self.assertEqual(all_notes[0]["id"], general_note["id"])  # 默认按 id 倒序
            self.assertEqual(user_notes_mod.get_note(conn, price_note["id"])["text"], price_note["text"])
            self.assertIsNone(user_notes_mod.get_note(conn, "not-an-id"))

            self.assertTrue(user_notes_mod.delete_note(conn, price_note["id"], config=cfg, now="2026-12-25T11:00:00+08:00"))
            self.assertFalse(user_notes_mod.delete_note(conn, price_note["id"], config=cfg))
            deleted = user_notes_mod.get_note(conn, price_note["id"])
            self.assertEqual(deleted["status"], "deleted")
            self.assertNotIn(price_note["id"], [n["id"] for n in user_notes_mod.list_notes(conn, status="active")])

            # 空内容 / 超长截断
            with self.assertRaises(ValueError):
                user_notes_mod.add_note(conn, "   ", config=cfg)
            long_note = user_notes_mod.add_note(conn, "看" * 1500, config=cfg, now="2026-12-25T10:00:00+08:00")
            self.assertEqual(len(long_note["text"]), 1000)

    def test_price_anchor_extraction_positive_and_false_positive_guards(self):
        extract = user_notes_mod.extract_price_anchors

        # 正常价位 / 中文万单位 / 美元后缀 / 区间
        a1 = extract("BTC 48000 先看站稳，跌破 47000 就等")
        self.assertEqual([(a["symbol"], a["price"]) for a in a1], [("BTC", 48000.0), ("BTC", 47000.0)])
        a2 = extract("以太坊 4.8万 附近看支撑")
        self.assertEqual([(a["symbol"], a["price"]) for a in a2], [("ETH", 48000.0)])
        a3 = extract("ETH 1536 支撑，跌破 1500 止损")
        self.assertTrue(any(a["symbol"] == "ETH" and a["price"] == 1536.0 for a in a3))
        self.assertTrue(any(a["symbol"] == "ETH" and a["price"] == 1500.0 for a in a3))
        a4 = extract("48000 美元附近看 BTC")
        self.assertTrue(any(a["price"] == 48000.0 for a in a4))
        a5 = extract("BTC 47000-48000 区间反复")
        self.assertEqual({a["price"] for a in a5}, {47000.0, 48000.0})

        # 误提取防护：时间 / 百分比 / 年份 / 量能小时 / 日期 / 杠杆 / 数量
        self.assertEqual(extract("今天 21:30 看 CPI 3.5%，BTC 2026 走势"), [])
        self.assertEqual(extract("BTC 24h 量能涨了 99%"), [])
        self.assertEqual(extract("BTC 3 点开会，2026年12月25日 再看"), [])
        self.assertEqual(extract("BTC 10x 杠杆别碰，5 次止损太多了"), [])
        self.assertEqual(extract("BTC 4小时级别还在震荡"), [])

    def test_ttl_env_override_and_invalid_values(self):
        with patch.dict(os.environ, {"OKX_NOTE_TTL_PRICE_HOURS": "2.5"}, clear=False):
            self.assertEqual(user_notes_mod.ttl_hours_for_scope("price"), 2.5)
        with patch.dict(os.environ, {"OKX_NOTE_TTL_PRICE_HOURS": "bad"}, clear=False):
            self.assertEqual(user_notes_mod.ttl_hours_for_scope("price"), 8.0)
        self.assertEqual(
            user_notes_mod.ttl_hours_for_scope("price", {"price": 1.5}), 1.5
        )
        with temp_env() as (_root, cfg, conn):
            note = user_notes_mod.add_note(
                conn, "BTC 48000 先看站稳", config=cfg, ttl_hours="not-a-number",
                now="2026-12-25T10:00:00+08:00",
            )
            self.assertEqual(note["ttl_hours"], 8.0)
            note2 = user_notes_mod.add_note(
                conn, "BTC 48000 先看站稳", config=cfg, scope="invalid-scope",
                now="2026-12-25T10:00:00+08:00",
            )
            self.assertEqual(note2["scope"], "price")

    def test_db_schema_extension_and_safe_update(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "old.db"
            conn = dbmod.connect(path)
            try:
                conn.execute("CREATE TABLE schema_version (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)")
                conn.executescript(dbmod._SCHEMA_V1)
                conn.executescript(dbmod._SCHEMA_V2)
                conn.execute("INSERT INTO schema_version(version, applied_at) VALUES (1, 'x')")
                conn.execute("INSERT INTO schema_version(version, applied_at) VALUES (2, 'x')")
                conn.execute(
                    "INSERT INTO posts(status, created_at, updated_at) VALUES ('planned', 'a', 'b')"
                )
                conn.commit()
                self.assertEqual(dbmod.migrate(conn), 2)
                cols = dbmod._table_columns(conn, "posts")
                self.assertIn("post_kind", cols)
                self.assertIn("user_note_ids_json", cols)
                self.assertIn("topic_tags_json", dbmod._table_columns(conn, "materials"))
                self.assertIn("meta_json", dbmod._table_columns(conn, "materials"))
                row = conn.execute("SELECT * FROM posts WHERE id = 1").fetchone()
                self.assertEqual(row["post_kind"], "short")
                # 重复迁移幂等
                dbmod.ensure_schema_extensions(conn)
                dbmod.ensure_schema_extensions(conn)

                nid = dbmod.create_user_note(
                    conn, "BTC 48000 先看站稳", scope="price", symbols=["BTC"],
                    created_at="2026-12-25T10:00:00+08:00", expires_at="2026-12-25T18:00:00+08:00",
                    meta={"a": 1},
                )
                self.assertTrue(dbmod.update_user_note(conn, nid, meta_json={"b": 2}, text="更新后的观点"))
                self.assertFalse(dbmod.update_user_note(conn, nid, **{"text = 'x'; DROP TABLE user_notes; --": 1}))
                self.assertTrue(conn.execute("SELECT COUNT(*) FROM user_notes").fetchone()[0] == 1)
                row = dbmod.get_user_note(conn, nid)
                meta = json.loads(row["meta_json"])
                self.assertEqual(meta, {"a": 1, "b": 2})
                self.assertEqual(row["text"], "更新后的观点")
                # 非法 status 抛 ValueError；不存在/非法 id 安全返回
                with self.assertRaises(ValueError):
                    dbmod.set_user_note_status(conn, nid, "bogus")
                self.assertFalse(dbmod.set_user_note_status(conn, 99999, "expired"))
                self.assertIsNone(dbmod.get_user_note(conn, "bad"))
                self.assertEqual(dbmod.list_user_notes(conn, statuses=["active", "'; DROP TABLE user_notes; --"]), [row])
            finally:
                conn.close()


# ---------------------------------------------------------------------------
# 2. user_notes：时效判定 / LLM 复核 / 消费与预留
# ---------------------------------------------------------------------------

class TestUserNotesFreshnessAndConsumption(unittest.TestCase):
    def test_hard_freshness_expiry_and_price_deviation(self):
        with temp_env() as (_root, cfg, conn):
            note = user_notes_mod.add_note(
                conn, "BTC 48000 附近先看支撑", config=cfg, now="2026-12-25T10:00:00+08:00",
            )
            near = user_notes_mod.check_note_hard_freshness(
                note, snapshot=make_freshness_snapshot(47500.0), now="2026-12-25T15:00:00+08:00", config=cfg,
            )
            self.assertTrue(near["fresh"])
            self.assertFalse(near["should_expire"])
            self.assertTrue(near["checks"][0]["ok"])
            self.assertLess(near["checks"][0]["deviation_pct"], 3.5)

            far = user_notes_mod.check_note_hard_freshness(
                note, snapshot=make_freshness_snapshot(44000.0), now="2026-12-25T15:00:00+08:00", config=cfg,
            )
            self.assertFalse(far["fresh"])
            self.assertTrue(far["should_expire"])
            self.assertIn("偏离", far["reason"])
            self.assertIn("48000", far["reason"])

            expired = user_notes_mod.check_note_hard_freshness(
                note, snapshot=make_freshness_snapshot(48000.0), now="2026-12-25T19:00:00+08:00", config=cfg,
            )
            self.assertFalse(expired["fresh"])
            self.assertTrue(expired["should_expire"])
            self.assertIn("有效期", expired["reason"])

            # 无对应现价：跳过偏离校验但不清空观点
            no_price = user_notes_mod.check_note_hard_freshness(
                note, snapshot={}, now="2026-12-25T15:00:00+08:00", config=cfg,
            )
            self.assertTrue(no_price["fresh"])
            self.assertIsNone(no_price["checks"][0]["current"])

            # select 会自动把偏离失效的观点标 expired 且不返回
            post_id = insert_post(conn, summary="BTC 盘面：48000 附近怎么看", format_type="盘面 A1 关键位速评")
            res = user_notes_mod.select_fresh_notes_for_post(
                conn, conn.execute("SELECT * FROM posts WHERE id = ?", (post_id,)).fetchone(),
                snapshot=make_freshness_snapshot(44000.0), llm=None, config=cfg,
                now="2026-12-25T15:00:00+08:00",
            )
            self.assertEqual(res["notes"], [])
            self.assertTrue(any(x["id"] == note["id"] for x in res["expired"]))
            self.assertEqual(user_notes_mod.get_note(conn, note["id"])["status"], "expired")

    def test_llm_freshness_valid_cache_invalid_and_degrade(self):
        with temp_env() as (_root, cfg, conn):
            post_id = insert_post(conn, summary="BTC 47000 附近先看支撑", format_type="盘面 A1 关键位速评")
            post = conn.execute("SELECT * FROM posts WHERE id = ?", (post_id,)).fetchone()
            note = user_notes_mod.add_note(
                conn, "BTC 47000 附近先看支撑，跌破就继续等", config=cfg,
                now="2026-12-25T10:00:00+08:00",
            )
            snap = make_freshness_snapshot(47050.0)
            llm = ScriptedLLM(json_responses=[
                {"valid": True, "reason": "现价仍在锚点附近", "adaptation_hint": "保留立场，写最新价"},
            ])
            res = user_notes_mod.select_fresh_notes_for_post(
                conn, post, snapshot=snap, llm=llm, config=cfg,
                now="2026-12-25T15:00:00+08:00",
            )
            self.assertEqual(len(res["notes"]), 1)
            picked = res["notes"][0]
            self.assertEqual(picked["adaptation_hint"], "保留立场，写最新价")
            self.assertEqual(picked["llm_reason"], "现价仍在锚点附近")
            self.assertEqual(res["llm_checked"], 1)
            self.assertEqual(len(llm.calls), 1)
            cached_meta = user_notes_mod.get_note(conn, note["id"])["meta"]["llm_check"]
            self.assertTrue(cached_meta["valid"])
            self.assertEqual(cached_meta["adaptation_hint"], "保留立场，写最新价")

            # 同一快照再选：命中缓存，不再多调 LLM
            res2 = user_notes_mod.select_fresh_notes_for_post(
                conn, post, snapshot=snap, llm=llm, config=cfg,
                now="2026-12-25T15:00:00+08:00",
            )
            self.assertEqual(len(res2["notes"]), 1)
            self.assertEqual(len(llm.calls), 1)

        # LLM 判定失效 → 标 expired 并排除
        with temp_env() as (_root, cfg, conn):
            post_id = insert_post(conn, summary="BTC 47000 附近先看支撑", format_type="盘面 A1 关键位速评")
            post = conn.execute("SELECT * FROM posts WHERE id = ?", (post_id,)).fetchone()
            note2 = user_notes_mod.add_note(
                conn, "BTC 47000 附近先看支撑，跌破就继续等", config=cfg,
                now="2026-12-25T10:00:00+08:00",
            )
            snap = make_freshness_snapshot(47050.0)
            llm2 = ScriptedLLM(json_responses=[
                {"valid": False, "reason": "已经跌破关键位", "adaptation_hint": "别用"},
            ])
            res3 = user_notes_mod.select_fresh_notes_for_post(
                conn, post, snapshot=snap, llm=llm2, config=cfg,
                now="2026-12-25T15:00:00+08:00",
            )
            self.assertEqual(res3["notes"], [])
            self.assertTrue(any(x["id"] == note2["id"] for x in res3["llm_rejected"]))
            self.assertEqual(user_notes_mod.get_note(conn, note2["id"])["status"], "expired")

        # LLM 异常 / 解析失败 → 安全降级按硬规则放行，并记录 warning
        with temp_env() as (_root, cfg, conn):
            post_id = insert_post(conn, summary="BTC 47000 附近先看支撑", format_type="盘面 A1 关键位速评")
            post = conn.execute("SELECT * FROM posts WHERE id = ?", (post_id,)).fetchone()
            note3 = user_notes_mod.add_note(
                conn, "BTC 47000 附近先看支撑，跌破就继续等", config=cfg,
                now="2026-12-25T10:00:00+08:00",
            )
            snap2 = make_freshness_snapshot(47050.0)
            bad_responses = (RuntimeError("LLM 网络挂了"), {"foo": 1}, {"valid": "maybe"})
            for idx, bad_resp in enumerate(bad_responses, start=6):
                snap2["fetched_at"] = f"2026-12-25T15:0{idx}:00+08:00"
                llm_bad = ScriptedLLM(json_responses=[bad_resp])
                r = user_notes_mod.select_fresh_notes_for_post(
                    conn, post, snapshot=snap2, llm=llm_bad, config=cfg,
                    now="2026-12-25T15:00:00+08:00",
                )
                self.assertEqual(len(r["notes"]), 1, f"应当降级放行：{bad_resp!r}")
                self.assertTrue(r["warnings"])
                self.assertIn("LLM 时效复核失败", r["warnings"][0])
            self.assertEqual(user_notes_mod.get_note(conn, note3["id"])["status"], "active")

    def test_text_only_llm_path(self):
        with temp_env() as (_root, cfg, conn):
            post_id = insert_post(conn, summary="BTC 47000 附近先看支撑")
            post = conn.execute("SELECT * FROM posts WHERE id = ?", (post_id,)).fetchone()
            user_notes_mod.add_note(
                conn, "BTC 47000 附近先看支撑", config=cfg, now="2026-12-25T10:00:00+08:00",
            )
            llm = TextOnlyLLM('{"valid": true, "reason": "文本路径有效", "adaptation_hint": "保持"}')
            res = user_notes_mod.select_fresh_notes_for_post(
                conn, post, snapshot=make_freshness_snapshot(47010.0), llm=llm, config=cfg,
                now="2026-12-25T15:00:00+08:00",
            )
            self.assertEqual(len(res["notes"]), 1)
            self.assertEqual(res["notes"][0]["llm_reason"], "文本路径有效")
            self.assertEqual(len(llm.calls), 1)

    def test_reservation_prevents_duplicate_and_consumes_only_when_ready(self):
        with temp_env() as (_root, cfg, conn):
            p1 = insert_post(conn, summary="BTC 盘面 48000 附近", format_type="盘面 A1 关键位速评")
            p2 = insert_post(conn, summary="BTC 盘面 48000 附近", format_type="盘面 A1 关键位速评")
            p3 = insert_post(conn, summary="BTC 盘面 48000 附近", format_type="盘面 A1 关键位速评")
            note = user_notes_mod.add_note(
                conn, "BTC 48000 先看站稳", config=cfg, now="2026-12-25T10:00:00+08:00",
            )
            snap = make_freshness_snapshot(48050.0)

            def _post(pid):
                return conn.execute("SELECT * FROM posts WHERE id = ?", (pid,)).fetchone()

            r1 = user_notes_mod.select_fresh_notes_for_post(conn, _post(p1), snapshot=snap, config=cfg, now="2026-12-25T15:00:00+08:00")
            self.assertEqual([n["id"] for n in r1["notes"]], [note["id"]])
            meta = user_notes_mod.get_note(conn, note["id"])["meta"]
            self.assertEqual(meta["reserved_post_id"], p1)
            self.assertEqual(user_notes_mod.get_note(conn, note["id"])["status"], "active")

            r2 = user_notes_mod.select_fresh_notes_for_post(conn, _post(p2), snapshot=snap, config=cfg, now="2026-12-25T15:00:00+08:00")
            self.assertEqual(r2["notes"], [])
            self.assertTrue(any(x["id"] == note["id"] and "预留给帖子" in x["reason"] for x in r2["skipped"]))

            # 同一篇帖子可重复使用同一观点
            r1b = user_notes_mod.select_fresh_notes_for_post(conn, _post(p1), snapshot=snap, config=cfg, now="2026-12-25T15:00:00+08:00")
            self.assertEqual([n["id"] for n in r1b["notes"]], [note["id"]])

            self.assertEqual(user_notes_mod.record_note_ids_for_post(conn, p1, [note["id"]]), [note["id"]])
            self.assertEqual(user_notes_mod.record_note_ids_for_post(conn, p1, [note["id"]]), [note["id"]])
            self.assertEqual(user_notes_mod.note_ids_for_post(_post(p1)), [note["id"]])

            # draft 失败/跳过：释放预留，不消费
            self.assertGreaterEqual(user_notes_mod.release_notes_for_post(conn, p1), 1)
            meta = user_notes_mod.get_note(conn, note["id"])["meta"]
            self.assertNotIn("reserved_post_id", meta)
            self.assertEqual(user_notes_mod.get_note(conn, note["id"])["status"], "active")

            r2b = user_notes_mod.select_fresh_notes_for_post(conn, _post(p2), snapshot=snap, config=cfg, now="2026-12-25T15:00:00+08:00")
            self.assertEqual([n["id"] for n in r2b["notes"]], [note["id"]])
            user_notes_mod.record_note_ids_for_post(conn, p2, [note["id"]])
            self.assertEqual(user_notes_mod.mark_post_notes_used(conn, p2, config=cfg, now="2026-12-25T15:10:00+08:00"), [note["id"]])
            used = user_notes_mod.get_note(conn, note["id"])
            self.assertEqual(used["status"], "used")
            self.assertEqual(used["used_post_id"], p2)
            self.assertIsNotNone(used["used_at"])
            # 幂等
            self.assertEqual(user_notes_mod.mark_post_notes_used(conn, p2, config=cfg, now="2026-12-25T15:11:00+08:00"), [note["id"]])
            # 已用观点不再被选中
            r3 = user_notes_mod.select_fresh_notes_for_post(conn, _post(p3), snapshot=snap, config=cfg, now="2026-12-25T15:00:00+08:00")
            self.assertEqual(r3["notes"], [])

            # reset_planned：used 恢复 active 并清 used_post_id
            self.assertGreaterEqual(user_notes_mod.release_notes_for_post(conn, p2, reopen_used=True), 1)
            reopened = user_notes_mod.get_note(conn, note["id"])
            self.assertEqual(reopened["status"], "active")
            self.assertIsNone(reopened["used_post_id"])
            self.assertIsNone(reopened["used_at"])

    def test_plan_selection_skips_reserved_and_format_block(self):
        with temp_env() as (_root, cfg, conn):
            p1 = insert_post(conn, summary="BTC 48000 附近")
            n1 = user_notes_mod.add_note(conn, "BTC 48000 先看站稳", config=cfg, now="2026-12-25T10:00:00+08:00")
            n2 = user_notes_mod.add_note(conn, "心态比点位重要，别追高", config=cfg, now="2026-12-25T10:00:00+08:00")
            snap = make_freshness_snapshot(48050.0)
            post1 = conn.execute("SELECT * FROM posts WHERE id = ?", (p1,)).fetchone()
            r = user_notes_mod.select_fresh_notes_for_post(
                conn, post1, snapshot=snap, config=cfg, now="2026-12-25T15:00:00+08:00",
                max_notes=1,
            )
            self.assertEqual([n["id"] for n in r["notes"]], [n1["id"]])
            plan = user_notes_mod.select_fresh_notes_for_plan(
                conn, snapshot=snap, config=cfg, now="2026-12-25T15:00:00+08:00", limit=4,
            )
            ids = [n["id"] for n in plan["notes"]]
            self.assertIn(n2["id"], ids)
            self.assertNotIn(n1["id"], ids)
            self.assertNotIn("reserved_post_id", user_notes_mod.get_note(conn, n2["id"])["meta"])
            block = user_notes_mod.format_user_notes_block(plan["notes"])
            self.assertIn(user_notes_mod.NOTE_BLOCK_HEADER, block)
            self.assertIn("心态比点位重要", block)

            synthetic = {
                "id": 9, "scope": "price", "scope_label": "点位/价位观点",
                "symbols": ["BTC"], "created_at": "2026-12-25T10:00:00+08:00",
                "expires_at": "2026-12-25T18:00:00+08:00",
                "text": "BTC 48000 先看站稳", "price_anchors": [{"symbol": "BTC", "price": 48000}],
                "adaptation_hint": "改成最新价",
            }
            block2 = user_notes_mod.format_user_notes_block([synthetic])
            self.assertIn("note#9", block2)
            self.assertIn("类别=点位/价位观点(price)", block2)
            self.assertIn("点位锚点=BTC 48000", block2)
            self.assertIn("时效适配提示=改成最新价", block2)
            self.assertEqual(user_notes_mod.format_user_notes_block([]), "无")

    def test_actions_release_and_reopen_notes(self):
        with temp_env() as (_root, cfg, conn):
            p1 = insert_post(conn, summary="BTC 48000 附近")
            p2 = insert_post(conn, summary="BTC 48000 附近")
            note = user_notes_mod.add_note(conn, "BTC 48000 先看站稳", config=cfg, now="2026-12-25T10:00:00+08:00")
            snap = make_freshness_snapshot(48050.0)
            post1 = conn.execute("SELECT * FROM posts WHERE id = ?", (p1,)).fetchone()
            r = user_notes_mod.select_fresh_notes_for_post(
                conn, post1, snapshot=snap, config=cfg, now="2026-12-25T15:00:00+08:00",
            )
            self.assertEqual([n["id"] for n in r["notes"]], [note["id"]])
            # p2 被预留挡住
            post2 = conn.execute("SELECT * FROM posts WHERE id = ?", (p2,)).fetchone()
            blocked = user_notes_mod.select_fresh_notes_for_post(
                conn, post2, snapshot=snap, config=cfg, now="2026-12-25T15:00:00+08:00",
            )
            self.assertEqual(blocked["notes"], [])

            # skip → 释放原帖 p1 的预留
            actions_mod.update_post_action(conn, p1, "skip")
            self.assertNotIn("reserved_post_id", user_notes_mod.get_note(conn, note["id"])["meta"])
            self.assertEqual(user_notes_mod.get_note(conn, note["id"])["status"], "active")

            # 重新预留给 p2 并标记 used，再 reset_planned → 恢复 active
            r2 = user_notes_mod.select_fresh_notes_for_post(
                conn, post2, snapshot=snap, config=cfg, now="2026-12-25T15:00:00+08:00",
            )
            self.assertEqual([n["id"] for n in r2["notes"]], [note["id"]])
            user_notes_mod.record_note_ids_for_post(conn, p2, [note["id"]])
            user_notes_mod.mark_post_notes_used(conn, p2, config=cfg, now="2026-12-25T15:10:00+08:00")
            self.assertEqual(user_notes_mod.get_note(conn, note["id"])["status"], "used")
            actions_mod.update_post_action(conn, p2, "reset_planned")
            reopened = user_notes_mod.get_note(conn, note["id"])
            self.assertEqual(reopened["status"], "active")
            self.assertIsNone(reopened["used_post_id"])

    def test_pipeline_outline_prompt_injection_and_draft_failure_no_consume(self):
        # 固定用例时间 10:00 的 price 观点默认 TTL 8 小时，傍晚跑测试会被判过期；
        # 本用例只验证提示词注入与预留/释放，放宽 TTL 避免测试结果随当前时钟漂移。
        with patch.dict(os.environ, {"OKX_NOTE_TTL_PRICE_HOURS": "720"}), temp_env() as (_root, cfg, conn):
            post_id = insert_post(
                conn, summary="BTC 47000 附近先看支撑", format_type="盘面 A1 关键位速评",
                status="planned", topic_source="事件",
            )
            note = user_notes_mod.add_note(
                conn, "BTC 47000 附近先看支撑，跌破就继续等", config=cfg,
                now="2026-12-25T10:00:00+08:00",
            )
            snap = make_freshness_snapshot(47050.0)
            outline_pick = {
                "chosen": json.dumps({
                    "sections": [
                        {"role": "钩子", "points": "47000 一带先看承接", "data": "BTC 4h"},
                        {"role": "判断", "points": "跌破就继续等", "data": "47000"},
                    ]
                }, ensure_ascii=False),
                "chosen_index": 0, "score": 8.6, "reason": "贴合原话",
                "candidates": ["候选一", "候选二", "候选三"],
            }
            outline_llm = ScriptedLLM(
                json_responses=[{"valid": True, "reason": "仍有效", "adaptation_hint": "保留原话立场"}],
                pick_responses=[outline_pick],
            )
            res = pipeline_mod.run_outline(
                conn, cfg, outline_llm, post_id, snapshot_override=(snap, None),
            )
            self.assertEqual(res["status"], "ok")
            pick_calls = [c for c in outline_llm.calls if c["method"] == "pick"]
            self.assertEqual(len(pick_calls), 1)
            self.assertIn("以下是用户本人真实看盘原话", pick_calls[0]["task_prompt"])
            self.assertIn("BTC 47000 附近先看支撑，跌破就继续等", pick_calls[0]["task_prompt"])
            self.assertIn("BTC 47000 附近先看支撑", pick_calls[0]["judge_context"] or "")
            row = conn.execute("SELECT * FROM posts WHERE id = ?", (post_id,)).fetchone()
            self.assertEqual(user_notes_mod.note_ids_for_post(row), [note["id"]])
            self.assertEqual(user_notes_mod.get_note(conn, note["id"])["meta"]["reserved_post_id"], post_id)

            # draft 阶段 LLM 抛错 → 释放预留，观点保持 active 未被消费
            draft_llm = ScriptedLLM(pick_responses=[RuntimeError("mock draft boom")])
            draft_res = pipeline_mod.run_draft(
                conn, cfg, draft_llm, post_id, snapshot_override=(snap, None),
            )
            self.assertEqual(draft_res["status"], "error")
            self.assertIn("mock draft boom", draft_res["error"])
            after = user_notes_mod.get_note(conn, note["id"])
            self.assertEqual(after["status"], "active")
            self.assertIsNone(after["used_post_id"])
            self.assertNotIn("reserved_post_id", after["meta"])

            # 释放后其他帖子可以正常选中该观点
            p2 = insert_post(conn, summary="BTC 47000 附近先看支撑", format_type="盘面 A1 关键位速评")
            post2 = conn.execute("SELECT * FROM posts WHERE id = ?", (p2,)).fetchone()
            r2 = user_notes_mod.select_fresh_notes_for_post(
                conn, post2, snapshot=snap, config=cfg, now="2026-12-25T15:00:00+08:00",
            )
            self.assertEqual([n["id"] for n in r2["notes"]], [note["id"]])


# ---------------------------------------------------------------------------
# 3. market：扩展数据源解析 / CNBC UNCH / 失败降级 / 缓存 / 格式化
# ---------------------------------------------------------------------------

def _cnbc_fixture():
    quotes = []
    rows = [
        (".SPX", "S&P 500 Index", "7,430.93", "+52.49", "+0.71%"),
        (".NDX", "NASDAQ 100 Index", "28,003.512", "+138.47", "+0.50%"),
        ("@GC.1", "Gold COMEX (Feb'27)", "3,651.50", "+32.90", "+0.91%"),
        ("@CL.1", "WTI Crude (Feb'27)", "80.63", "-0.66", "-0.81%"),
        ("@LCO.1", "ICE Brent Crude (Feb'27)", "90.59", "-0.06", "-0.07%"),
        ("US10Y", "U.S. 10 Year Treasury", "5.028%", "UNCH", "UNCH"),
        (".DXY", "ICE U.S. Dollar Index", "106.064", "UNCH", "UNCH"),
    ]
    for sym, name, last, chg, pct in rows:
        quotes.append({"symbol": sym, "name": name, "last": last, "change": chg, "change_pct": pct})
    return {"FormattedQuoteResult": {"FormattedQuote": quotes}}


def _ext_raw_fixtures():
    return {
        "fng": {
            "data": [
                {"value": "15", "value_classification": "Extreme Fear", "timestamp": "1798156800"},
                {"value": "13", "value_classification": "Fear", "timestamp": "1798070400"},
            ]
        },
        "global": {
            "data": {
                "total_market_cap": {"usd": 1833345302239.56},
                "total_volume": {"usd": 76862024619.6},
                "market_cap_percentage": {"btc": 54.54, "eth": 10.5},
                "market_cap_change_percentage_24h_usd": 0.34,
                "updated_at": 1798183161,
            }
        },
        "stable": {
            "peggedAssets": [
                {
                    "symbol": "USDT", "name": "Tether",
                    "circulating": {"peggedUSD": 100e9},
                    "circulatingPrevDay": {"peggedUSD": 90e9},
                    "circulatingPrevWeek": {"peggedUSD": 95e9},
                    "circulatingPrevMonth": {"peggedUSD": 110e9},
                },
                {
                    "symbol": "USDC", "name": "USD Coin",
                    "circulating": {"peggedUSD": 50e9},
                    "circulatingPrevDay": {"peggedUSD": 45e9},
                    "circulatingPrevWeek": {"peggedUSD": 55e9},
                    "circulatingPrevMonth": {"peggedUSD": 60e9},
                },
                {
                    "symbol": "USDT", "name": "Duplicate USDT",
                    "circulating": {"peggedUSD": 999e9},
                },
            ]
        },
        "btc_options": {
            "result": [
                {"instrument_name": "BTC-25DEC30-50000-C", "open_interest": 10, "underlying_price": 50000, "mark_iv": 100},
                {"instrument_name": "BTC-25DEC30-50000-P", "open_interest": 30, "underlying_price": 50000, "mark_iv": 120},
                {"instrument_name": "BTC-BAD", "open_interest": 999, "underlying_price": 1, "mark_iv": 999},
            ]
        },
        "eth_options": {
            "result": [
                {"instrument_name": "ETH-25DEC30-1600-C", "open_interest": 5, "underlying_price": 1600, "mark_iv": 120},
                {"instrument_name": "ETH-25DEC30-1600-P", "open_interest": 5, "underlying_price": 1600, "mark_iv": 130},
            ]
        },
        "cnbc": _cnbc_fixture(),
    }


def _make_ext_fake(fixtures, *, fail_urls=()):
    calls = []

    def fake(url, timeout):
        calls.append(url)
        if any(url == f or url.startswith(f) for f in fail_urls):
            raise RuntimeError("mock network down")
        if url.startswith("https://api.alternative.me/"):
            return fixtures["fng"]
        if url.startswith("https://api.coingecko.com/"):
            return fixtures["global"]
        if url.startswith("https://stablecoins.llama.fi/"):
            return fixtures["stable"]
        if url.startswith("https://www.deribit.com/"):
            if "currency=ETH" in url:
                return fixtures["eth_options"]
            return fixtures["btc_options"]
        if url.startswith("https://quote.cnbc.com/"):
            return fixtures["cnbc"]
        raise AssertionError("unexpected url " + url)

    return fake, calls


class TestMarketExtended(unittest.TestCase):
    def test_cnbc_unch_is_none_and_parse_fields(self):
        self.assertIsNone(market_mod._parse_change_pct("UNCH"))
        self.assertIsNone(market_mod._parse_change_pct("--"))
        self.assertEqual(market_mod._parse_change_pct("+0.71%"), 0.71)
        parsed = market_mod.parse_cross_market_cnbc(_cnbc_fixture())
        self.assertEqual(set(parsed.keys()), {"SPX", "NDX", "GOLD", "WTI", "BRENT", "US10Y", "DXY"})
        self.assertAlmostEqual(parsed["SPX"]["price"], 7430.93)
        self.assertAlmostEqual(parsed["SPX"]["change_1d_pct"], 0.71)
        self.assertAlmostEqual(parsed["SPX"]["change_abs"], 52.49)
        self.assertEqual(parsed["US10Y"]["price"], 5.028)
        self.assertIsNone(parsed["US10Y"]["change_1d_pct"])
        self.assertIsNone(parsed["US10Y"]["change_abs"])
        self.assertIsNone(parsed["DXY"]["change_1d_pct"])
        self.assertIsNone(parsed["DXY"]["change_abs"])
        # 明确不是伪造的 0.00%
        self.assertNotEqual(parsed["US10Y"]["change_1d_pct"], 0.0)
        self.assertEqual(parsed["SPX"]["provider"], "cnbc")

    def test_parse_fear_greed_global_stablecoins_and_deribit(self):
        fx = _ext_raw_fixtures()
        fng = market_mod.parse_fear_greed(fx["fng"])
        self.assertEqual(fng["value"], 15)
        self.assertEqual(fng["classification_cn"], "极度恐惧")
        self.assertEqual(fng["prev_value"], 13)

        glob = market_mod.parse_global(fx["global"])
        self.assertAlmostEqual(glob["total_market_cap_usd"], 1833345302239.56)
        self.assertAlmostEqual(glob["btc_dominance_pct"], 54.54)
        self.assertAlmostEqual(glob["market_cap_change_24h_pct"], 0.34)
        self.assertIsNotNone(glob["updated_at"])

        stable = market_mod.parse_stablecoins(fx["stable"])
        self.assertAlmostEqual(stable["total_usd"], 150e9)
        self.assertAlmostEqual(stable["change_1d_pct"], (150 - 135) / 135 * 100, places=4)
        self.assertAlmostEqual(stable["change_7d_pct"], 0.0, places=4)
        self.assertAlmostEqual(stable["change_30d_pct"], (150 - 170) / 170 * 100, places=4)
        self.assertEqual([x["symbol"] for x in stable["top"]], ["USDT", "USDC"])

        btc = market_mod.parse_deribit_options(fx["btc_options"], "BTC")
        self.assertEqual(btc["total_open_interest"], 40.0)
        self.assertAlmostEqual(btc["put_call_ratio"], 3.0)
        self.assertAlmostEqual(btc["avg_iv_pct"], 115.0)
        self.assertEqual(btc["nearest_expiry"], "25DEC30")
        self.assertEqual(btc["max_pain"], 50000.0)
        self.assertEqual(btc["underlying_price"], 50000.0)

        eth = market_mod.parse_deribit_options(fx["eth_options"], "ETH")
        self.assertEqual(eth["total_open_interest"], 10.0)
        self.assertAlmostEqual(eth["put_call_ratio"], 1.0)
        with self.assertRaises(market_mod.MarketError):
            market_mod.parse_deribit_options({"result": []}, "BTC")
        with self.assertRaises(market_mod.MarketError):
            market_mod.parse_cross_market_cnbc({"FormattedQuoteResult": {"FormattedQuote": []}})

    def test_fetch_extended_independent_failure_cache_and_stale_fallback(self):
        fx = _ext_raw_fixtures()
        with tempfile.TemporaryDirectory() as td:
            # 1) CoinGecko 单源失败 → 其余源正常，整体 warn，错误独立标注
            fake, calls = _make_ext_fake(fx, fail_urls=(market_mod.COINGECKO_GLOBAL_URL,))
            snap = market_mod.fetch_extended_snapshot(
                None, fetch_json=fake, cache_dir=td, timeout=1.0, now=NOW, cache_ttl_sec=600,
            )
            self.assertEqual(snap["status"], "warn")
            self.assertFalse(snap["sources"]["global"]["ok"])
            self.assertIn("mock network down", snap["sources"]["global"]["error"])
            self.assertTrue(snap["sources"]["fear_greed"]["ok"])
            self.assertTrue(snap["sources"]["stablecoins"]["ok"])
            self.assertTrue(snap["sources"]["options"]["ok"])
            self.assertTrue(snap["sources"]["cross_market"]["ok"])
            self.assertEqual(snap["sources"]["cross_market"]["provider"], "cnbc")
            self.assertIsNone(snap["data"]["global"])
            self.assertIsNotNone(snap["data"]["fear_greed"])
            self.assertTrue(any(e.startswith("global:") for e in snap["errors"]))
            self.assertEqual(len(calls), 6)  # 6 个并行请求（cnbc 成功，不回退 yahoo）

            # 2) TTL 内命中缓存：不再请求
            fake2, calls2 = _make_ext_fake(fx)
            snap_cached = market_mod.fetch_extended_snapshot(
                None, fetch_json=fake2, cache_dir=td, timeout=1.0,
                now="2026-12-25T15:05:00+08:00", cache_ttl_sec=600,
            )
            self.assertTrue(snap_cached["cached"])
            self.assertEqual(calls2, [])
            self.assertGreaterEqual(snap_cached["cache_age_sec"], 0)
            self.assertTrue(snap_cached["sources"]["fear_greed"]["cached"])

            # 3) TTL 过期后重新抓取
            fake3, calls3 = _make_ext_fake(fx)
            snap_fresh = market_mod.fetch_extended_snapshot(
                None, fetch_json=fake3, cache_dir=td, timeout=1.0,
                now="2026-12-25T15:20:00+08:00", cache_ttl_sec=600,
            )
            self.assertFalse(snap_fresh["cached"])
            self.assertTrue(calls3)
            self.assertEqual(snap_fresh["status"], "ok")
            self.assertEqual(snap_fresh["errors"], [])

            # 4) 刷新全部失败 → 回退到最近一次成功缓存并标 stale
            fake4, _ = _make_ext_fake(fx, fail_urls=(
                "https://api.alternative.me/", "https://api.coingecko.com/",
                "https://stablecoins.llama.fi/", "https://www.deribit.com/",
                "https://quote.cnbc.com/",
            ))
            snap_stale = market_mod.fetch_extended_snapshot(
                None, fetch_json=fake4, cache_dir=td, timeout=1.0,
                now="2026-12-25T16:00:00+08:00", cache_ttl_sec=600,
            )
            self.assertFalse(snap_stale["cached"])
            for key in ("fear_greed", "global", "stablecoins", "options", "cross_market"):
                self.assertTrue(snap_stale["sources"][key]["ok"], key)
                self.assertTrue(snap_stale["sources"][key]["stale"], key)
            self.assertTrue(any("回退到最近缓存" in e for e in snap_stale["errors"]))
            self.assertIsNotNone(snap_stale["data"]["fear_greed"])
            self.assertIsNotNone(snap_stale["data"]["cross_market"])
            self.assertEqual(snap_stale["status"], "warn")

    def test_fetch_extended_corrupted_cache_file_is_safe(self):
        with tempfile.TemporaryDirectory() as td:
            cache_file = Path(td) / market_mod._EXTENDED_CACHE_FILENAME
            cache_file.write_text("{not json", encoding="utf-8")
            fx = _ext_raw_fixtures()
            fake, calls = _make_ext_fake(fx)
            snap = market_mod.fetch_extended_snapshot(
                None, fetch_json=fake, cache_dir=td, timeout=1.0, now=NOW,
            )
            self.assertEqual(snap["status"], "ok")
            self.assertTrue(calls)
            # 缓存结构被破坏（sources 非 dict）时命中缓存也不能抛异常
            cache_file.write_text(json.dumps({"saved_at": NOW_DT.timestamp(), "sources": []}), encoding="utf-8")
            snap2 = market_mod.fetch_extended_snapshot(
                None, fetch_json=fake, cache_dir=td, timeout=1.0, now=NOW,
            )
            self.assertTrue(snap2["cached"])
            self.assertEqual(snap2["sources"], {})

    def test_format_snapshot_for_prompt_grouped_and_missing(self):
        snap = make_freshness_snapshot(47000.0)
        text = market_mod.format_snapshot_for_prompt(snap)
        self.assertIn("【加密盘面】", text)
        self.assertIn("【情绪与资金】", text)
        self.assertIn("【宏观与跨市场】", text)
        self.assertIn("- 恐惧贪婪指数：未获取，勿编造", text)
        self.assertIn("- 全球加密总市值 / BTC 市占率：未获取，勿编造", text)
        self.assertIn("- 稳定币总市值：未获取，勿编造", text)
        self.assertIn("- BTC 期权：未获取，勿编造", text)
        self.assertIn("- 标普500（SPX）：未获取，勿编造", text)
        self.assertIn("- 美元指数（DXY）：未获取，勿编造", text)
        self.assertIn("不可用", market_mod.format_snapshot_for_prompt({}))

        full = market_mod.format_snapshot_for_prompt(sample_snapshot())
        self.assertIn("恐惧贪婪指数：15/100（极度恐惧，前值 13）", full)
        self.assertIn("全球加密总市值：1.83 万亿美元", full)
        self.assertIn("BTC 市占率：54.5%", full)
        self.assertIn("稳定币总市值：2,823.1 亿美元", full)
        self.assertIn("BTC 期权：未平仓", full)
        self.assertIn("最大痛点 60,000", full)
        self.assertIn("美债10Y收益率（US10Y）：5.028%（24h 涨跌未获取）", full)
        self.assertIn("标普500（SPX）：7,430.93（24h +0.71%）", full)

    def test_fetch_market_snapshot_extended_attach_and_error_isolation(self):
        def fake_getter(path, params):
            inst = str(params.get("instId", ""))
            if inst.endswith("-SWAP"):
                if path == "/api/v5/public/funding-rate":
                    return [{"fundingRate": "0.0001", "nextFundingTime": "1"}]
                if path == "/api/v5/public/open-interest":
                    return [{"oi": "10", "oiCcy": "10", "ts": "1"}]
            if path == "/api/v5/market/ticker":
                return [{"instId": inst, "last": "47000", "open24h": "46000", "high24h": "47500", "low24h": "45500", "vol24h": "1", "ts": "1"}]
            if path == "/api/v5/market/candles":
                if params.get("bar") == "4H":
                    return [[str(100 - i), "0", "0", "0", str(10 + i), "1", "0", "0", "0"] for i in range(70)]
                return [[str(100 - i), "0", "0", "0", "1", "1", "0", "0", "0"] for i in range(48)]
            raise AssertionError("unexpected path " + path)

        with tempfile.TemporaryDirectory() as td:
            cfg = make_config(Path(td))
            ext = {
                "fetched_at": NOW, "status": "ok", "cached": False, "sources": {}, "data": {"fear_greed": {"value": 15}}, "errors": [],
            }
            snap = market_mod.fetch_market_snapshot(
                cfg, coins=("BTC",), http_getter=fake_getter, extended=True,
                extended_fetcher=lambda _cfg: ext,
            )
            self.assertEqual(snap["status"], "ok")
            self.assertIn("extended", snap)
            self.assertEqual(snap["extended"]["data"]["fear_greed"]["value"], 15)

            # 扩展抓取器抛错不影响主行情
            def boom(_cfg):
                raise RuntimeError("ext boom")

            snap2 = market_mod.fetch_market_snapshot(
                cfg, coins=("BTC",), http_getter=fake_getter, extended=True, extended_fetcher=boom,
            )
            self.assertTrue(snap2["coins"]["BTC"]["ok"])
            self.assertEqual(snap2["extended"]["status"], "error")
            self.assertTrue(snap2["extended"]["errors"])
            self.assertTrue(any("extended:" in e for e in snap2["errors"]))
            self.assertEqual(snap2["status"], "warn")


# ---------------------------------------------------------------------------
# 4. collect：去重 / 可信度 / 时效 / 自动标签
# ---------------------------------------------------------------------------

def _ms(iso: str) -> str:
    dt = parse_datetime(iso)
    return str(int(dt.timestamp() * 1000))


class TestCollectUpgrades(unittest.TestCase):
    def test_url_and_title_normalization(self):
        url = collect_mod.normalize_material_url(
            "https://WWW.OKX.com/zh-hans/orbit/post/900/?utm_source=x&b=2&a=1&ref=share#frag"
        )
        self.assertEqual(url, "https://www.okx.com/zh-hans/orbit/post/900?a=1&b=2")
        self.assertEqual(collect_mod.normalize_material_url(""), "")
        self.assertEqual(
            collect_mod.normalize_material_title("ＢＴＣ　４７，０００！"),
            collect_mod.normalize_material_title("btc 47000"),
        )
        self.assertEqual(collect_mod.material_title_similarity("BTC 破 5 万", "BTC 破 5 万"), 1.0)
        self.assertEqual(collect_mod.material_title_similarity("", "x"), 0.0)
        self.assertGreater(
            collect_mod.material_title_similarity(
                "BTC 突破 5 万，ETF 资金流入创纪录", "BTC 突破 5 万 ETF 资金流入创纪录！"
            ),
            0.88,
        )
        existing = [{"url": "https://example.com/a?utm_source=1", "title": "Unique title one"}]
        hit_url = collect_mod.is_duplicate_material({"url": "https://example.com/a"}, existing)
        self.assertIsNotNone(hit_url)
        hit_title = collect_mod.is_duplicate_material(
            {"title": "BTC 突破 5 万，ETF 资金流入创纪录"}, [
                {"title": "BTC 突破 5 万 ETF 资金流入创纪录！", "url": "https://example.com/b"}
            ],
        )
        self.assertIsNotNone(hit_title)
        kept, dropped = collect_mod.dedupe_material_rows([
            {"url": "https://example.com/x", "title": "A 标题"},
            {"url": "https://example.com/x?utm_source=fb", "title": "另一个标题"},
            {"url": "https://example.com/y", "title": "完全不同的标题"},
        ])
        self.assertEqual(len(kept), 2)
        self.assertEqual(dropped, 1)

    def test_credibility_freshness_and_weight(self):
        self.assertEqual(collect_mod.source_credibility_weight("", "https://www.reuters.com/a"), 0.95)
        self.assertEqual(collect_mod.source_credibility_weight("", "https://sub.sec.gov/a"), 1.0)
        # 社区搜索（UGC）即使落在 okx.com 也按聚合来源 0.6，不与官方公告同权
        self.assertEqual(collect_mod.source_credibility_weight("okx_search", "https://www.okx.com/post/1"), 0.6)
        # 官方行情按 okx.com 域名 1.0
        self.assertEqual(collect_mod.source_credibility_weight("okx_market", "https://www.okx.com/trade-spot/btc"), 1.0)
        self.assertEqual(collect_mod.source_credibility_weight("unknown-src", ""), 0.45)
        self.assertEqual(collect_mod.source_credibility_weight("official", ""), 1.0)

        base = parse_datetime(NOW)
        self.assertEqual(collect_mod.freshness_weight(to_iso(base - timedelta(hours=1)), now=NOW), 1.0)
        self.assertEqual(collect_mod.freshness_weight(to_iso(base - timedelta(hours=10)), now=NOW), 0.8)
        self.assertEqual(collect_mod.freshness_weight(to_iso(base - timedelta(hours=30)), now=NOW), 0.55)
        self.assertEqual(collect_mod.freshness_weight(to_iso(base - timedelta(hours=72)), now=NOW), 0.25)
        self.assertEqual(collect_mod.freshness_weight(to_iso(base + timedelta(hours=2)), now=NOW), 1.0)
        self.assertEqual(collect_mod.freshness_weight(None, now=NOW), 0.5)

        w = collect_mod.material_weight("media", "https://www.reuters.com/a", to_iso(base - timedelta(hours=10)), now=NOW)
        self.assertEqual(w["credibility"], 0.95)
        self.assertEqual(w["freshness"], 0.8)
        self.assertEqual(w["weight"], round(0.95 * 0.8, 4))

    def test_auto_tags_multi_topic_and_assets(self):
        tags = collect_mod.analyze_material_tags(
            "美联储 CPI 公布，黄金与原油波动，BTC ETF 期权未平仓上升",
            "监管 SEC 对稳定币与链上 TVL 数据发布新规",
        )
        for topic in ("宏观", "黄金", "原油", "ETF", "期权", "监管", "稳定币", "链上"):
            self.assertIn(topic, tags["topics"])
        for coin in ("BTC", "GOLD", "OIL"):
            self.assertIn(coin, tags["coins"])
        self.assertEqual(
            rules_mod.extract_asset_symbols("美股纳指与黄金、WTI原油、美元指数"),
            ["SPX", "NDX", "GOLD", "OIL", "DXY"],
        )
        self.assertEqual(rules_mod.extract_topic_tags(""), [])
        self.assertEqual(rules_mod.normalize_column_tag("周度数据复盘"), rules_mod.COLUMN_TAG_WEEKLY_REVIEW)
        self.assertEqual(rules_mod.normalize_column_tag("LinLey 风控笔记"), rules_mod.COLUMN_TAG_RISK_NOTE)
        self.assertIsNone(rules_mod.normalize_column_tag("随便写个栏目"))
        self.assertEqual(rules_mod.column_tag_weekly_limit(rules_mod.COLUMN_TAG_WEEKLY_REVIEW), 1)
        self.assertEqual(rules_mod.column_tag_weekly_limit(rules_mod.COLUMN_TAG_RISK_NOTE), 7)

    def test_collect_search_dedupe_tags_weights_and_rows_seen(self):
        with temp_env() as (_root, cfg, conn):
            class FakeApi:
                def search(self, coin, size=10, cursor=0):
                    return {
                        "contentDataList": [
                            {
                                "contentId": "101",
                                "title": "BTC 突破 5 万，ETF 资金流入创纪录",
                                "content": "美联储降息预期升温，比特币走强，链上巨鲸转入交易所",
                                "shareUrl": "https://www.okx.com/zh-hans/orbit/post/101?utm_source=a",
                                "publishTime": _ms("2026-12-25T14:00:00+08:00"),
                            },
                            {
                                "contentId": "102",
                                "title": "重复链接的不同编号",
                                "content": "重复 URL 应跳过",
                                "shareUrl": "https://www.okx.com/zh-hans/orbit/post/101?utm_source=b",
                                "publishTime": _ms("2026-12-25T14:01:00+08:00"),
                            },
                            {
                                "contentId": "103",
                                "title": "BTC 突破 5 万 ETF 资金流入创纪录！",
                                "content": "标题高度相似应跳过",
                                "shareUrl": "https://news.example.com/post/103",
                                "publishTime": _ms("2026-12-25T14:02:00+08:00"),
                            },
                            {
                                "contentId": "104",
                                "title": "以太坊升级上线，ETH 质押创新高",
                                "content": "ETH 链上数据与监管动态",
                                "shareUrl": "https://news.example.com/post/104",
                                "publishTime": _ms("2026-12-25T13:00:00+08:00"),
                            },
                        ]
                    }

            stats = collect_mod.collect_search(
                conn, cfg, coins=("BTC",), api_client=FakeApi(), now=NOW,
            )
            self.assertEqual(stats["rows_seen"], 4)
            self.assertEqual(stats["materials_upserted"], 2)
            self.assertEqual(stats["duplicates_skipped"], 2)
            rows = conn.execute(
                "SELECT * FROM materials WHERE source='okx_search' ORDER BY external_id"
            ).fetchall()
            self.assertEqual([r["external_id"] for r in rows], ["101", "104"])
            row101 = rows[0]
            self.assertIn("BTC", json.loads(row101["coin_tags_json"]))
            topics101 = json.loads(row101["topic_tags_json"])
            for t in ("宏观", "ETF", "链上"):
                self.assertIn(t, topics101)
            meta101 = json.loads(row101["meta_json"])
            self.assertEqual(meta101["norm_url"], "https://www.okx.com/zh-hans/orbit/post/101")
            self.assertEqual(meta101["credibility"], 0.6)
            self.assertEqual(meta101["freshness"], 1.0)
            self.assertAlmostEqual(meta101["weight"], 0.6)
            self.assertTrue(any("BTC" == c for c in meta101["detected_coins"]))
            row104 = rows[1]
            self.assertIn("ETH", json.loads(row104["coin_tags_json"]))
            self.assertIn("ETH", json.loads(row104["meta_json"])["detected_coins"])
            self.assertEqual(json.loads(row104["meta_json"])["credibility"], 0.6)


# ---------------------------------------------------------------------------
# 5. charts / capture：模板、转义、离线、渲染校验与本地图优先
# ---------------------------------------------------------------------------

def _run_cmd_png(cmd, timeout=None, *, mode="pattern"):
    out = None
    for arg in cmd:
        if str(arg).startswith("--screenshot="):
            out = str(arg).split("=", 1)[1]
            break
    if out:
        write_png(out, mode=mode, width=640, height=480)


class TestChartsAndCapture(unittest.TestCase):
    def test_escape_and_no_external_resources(self):
        snap = sample_snapshot()
        evil = '<script>alert("x")</script>"><img src=x onerror=alert(1)><svg onload=alert(1)>'
        # 外部数据源字段也注入恶意文本
        for key in list(snap["extended"]["data"]["cross_market"].keys()):
            snap["extended"]["data"]["cross_market"][key]["provider"] = evil
        post = {
            "id": 1, "summary": evil, "format_type": evil, "topic_title": evil,
            "first_hand_note": evil,
        }
        outline = {"sections": [{"role": evil, "points": evil, "data": evil}]}
        materials = [{"title": evil, "summary": evil, "published_at": evil, "weight": evil}]
        for kind in ("market_snapshot", "cross_market", "sentiment_macro", "timeline_or_angles"):
            html_text = charts_mod.render_card_html(kind, snap, post, outline=outline, materials=materials)
            low = html_text.lower()
            self.assertNotIn("<script", low, kind)
            self.assertNotIn("<img", low, kind)
            self.assertNotIn("<svg onload", low, kind)
            self.assertNotIn("http://", low, kind)
            self.assertNotIn("https://", low, kind)
            self.assertNotIn("href=", low, kind)
            self.assertIn("Content-Security-Policy", html_text)
            self.assertIn("default-src 'none'", html_text)
            self.assertIn("&lt;script&gt;", html_text)

    def test_four_templates_content_not_truncated(self):
        snap = sample_snapshot()
        post_btc = {
            "id": 1, "summary": "BTC 47,000 附近震荡，先看支撑守不守得住",
            "format_type": "盘面 A1 关键位速评",
        }
        post_cross = {
            "id": 2, "summary": "美股黄金和原油同步走弱，今天看BTC能不能跟",
            "format_type": "事件解读 C",
        }
        outline = {
            "sections": [
                {"role": "钩子", "points": "美股三大指数与黄金同步回落", "data": "SPX -0.5%"},
                {"role": "事实", "points": "油价回落叠加美元指数走强", "data": "WTI 80.6"},
                {"role": "判断", "points": "风险偏好下降时 BTC 短期跟随但跌幅有限", "data": "BTC 24h"},
                {"role": "计划", "points": "跌破前低就继续等，不追", "data": "支撑位"},
            ]
        }

        market_html = charts_mod.render_card_html("market_snapshot", snap, post_btc)
        self.assertIn("BTC 盘面速览", market_html)
        self.assertIn("49,649", market_html)
        self.assertIn("数据源：OKX 公开行情", market_html)
        # 底部不再重复副标题角度，改为资金面速览
        self.assertNotIn("角度：", market_html)
        self.assertIn("资金面速览：", market_html)
        self.assertIn("空头付费", market_html)

        sentiment_html = charts_mod.render_card_html("sentiment_macro", snap, post_btc)
        self.assertIn("1.83 万亿美元", sentiment_html)
        self.assertIn("数据源：Alternative.me/CoinGecko/DefiLlama", sentiment_html)
        self.assertIn("2,823.1 亿美元", sentiment_html)
        self.assertIn("5.028%", sentiment_html)
        self.assertIn(">—<", sentiment_html)
        self.assertNotIn("数据源：Alternative.me / CoinGecko / DefiLlama / ...", sentiment_html)
        self.assertNotIn("...", sentiment_html)

        cross_html = charts_mod.render_card_html("cross_market", snap, post_cross)
        self.assertIn("数据来源：CNBC 公开报价 · 仅供参考", cross_html)
        self.assertNotIn("SPX cnbc", cross_html)
        self.assertNotIn("...", cross_html)
        self.assertIn("24h —", cross_html)
        self.assertNotIn("24h +0.00%", cross_html)

        timeline_html = charts_mod.render_card_html("timeline_or_angles", snap, post_cross, outline=outline)
        self.assertNotIn("STEP ", timeline_html)
        self.assertIn("钩子", timeline_html)
        self.assertIn("跌破前低就继续等", timeline_html)
        self.assertEqual(timeline_html.count("大纲要点"), 1)  # 右上角标签只出现一次
        self.assertGreaterEqual(timeline_html.count("2026-12-25 15:27"), 2)  # 顶栏 + 右下角时间戳

        # 无数据时也不出现假数字 / 不崩
        empty_html = charts_mod.render_card_html("sentiment_macro", {}, post_btc)
        self.assertIn("未获取，勿编造", empty_html)
        self.assertIn("未获取", empty_html)
        self.assertNotIn("+0.00%", empty_html)
        # 长副标题由 CSS 两行容纳，不在 Python 侧用 ASCII 省略号截断
        long_post = dict(post_btc, summary="很长的角度说明" * 12)
        long_html = charts_mod.render_card_html("market_snapshot", snap, long_post)
        self.assertIn("很长的角度说明", long_html)
        self.assertNotIn("...", long_html)

    def test_plan_cards_complementary_and_unknown_kind(self):
        snap = sample_snapshot()
        post_btc = {"summary": "BTC 47,000 附近震荡", "format_type": "盘面 A1 关键位速评"}
        cards = charts_mod.plan_cards_for_post(post_btc, snap)
        self.assertEqual([c["kind"] for c in cards], ["market_snapshot", "sentiment_macro"])
        for c in cards:
            self.assertTrue(c["html"])
            self.assertEqual((c["width"], c["height"]), (charts_mod.CARD_WIDTH, charts_mod.CARD_HEIGHT))
        post_cross = {"summary": "美股黄金和原油同步走弱，今天看BTC能不能跟", "format_type": "事件解读 C"}
        cards2 = charts_mod.plan_cards_for_post(post_cross, snap)
        self.assertEqual([c["kind"] for c in cards2], ["cross_market", "timeline_or_angles"])
        with self.assertRaises(ValueError):
            charts_mod.render_card_html("unknown_kind", snap, post_btc)
        self.assertIn("跨市场联动", charts_mod.render_card_html("cross", snap, post_cross))
        self.assertIn("要点速览", charts_mod.render_card_html("timeline", snap, post_cross))

    def test_headless_unavailable_graceful_and_png_validation(self):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "card.png"
            # HTML 为空
            res_empty = charts_mod.render_html_to_png("", out, browser=sys.executable)
            self.assertFalse(res_empty["ok"])
            self.assertIn("为空", res_empty["error"])
            # 浏览器探测不到
            with patch.object(charts_mod, "find_headless_browser", return_value=None):
                res_none = charts_mod.render_html_to_png("<html></html>", out)
            self.assertFalse(res_none["ok"])
            self.assertIn("未找到", res_none["error"])
            # 路径不存在
            res_bad = charts_mod.render_html_to_png("<html></html>", out, browser=str(Path(td) / "nope.exe"))
            self.assertFalse(res_bad["ok"])
            self.assertIn("不存在", res_bad["error"])

            # 真实合法 PNG（模拟 runner 写图）
            res_ok = charts_mod.render_html_to_png(
                "<html><body>ok</body></html>", out, browser=sys.executable,
                runner=lambda cmd, timeout=None: _run_cmd_png(cmd, timeout, mode="pattern"),
            )
            self.assertTrue(res_ok["ok"], res_ok)
            self.assertEqual((res_ok["width"], res_ok["height"]), (640, 480))
            self.assertGreater(res_ok["size"], 0)
            self.assertTrue(out.is_file())

            # 空白图 → 两次尝试后失败
            res_blank = charts_mod.render_html_to_png(
                "<html></html>", out, browser=sys.executable,
                runner=lambda cmd, timeout=None: _run_cmd_png(cmd, timeout, mode="white"),
            )
            self.assertFalse(res_blank["ok"])
            self.assertEqual(res_blank["attempts"], 2)
            self.assertIn("空白", res_blank["error"])

            # 尺寸不足 → 校验失败
            def tiny_runner(cmd, timeout=None):
                target = next(str(a).split("=", 1)[1] for a in cmd if str(a).startswith("--screenshot="))
                write_png(target, mode="pattern", width=320, height=240)

            res_tiny = charts_mod.render_html_to_png(
                "<html></html>", out, browser=sys.executable, runner=tiny_runner,
            )
            self.assertFalse(res_tiny["ok"])
            self.assertTrue(res_tiny["error"])

    def test_capture_prefers_local_charts_and_keeps_old_images_on_failure(self):
        with temp_env(env={"OKX_CAPTURE_LOCAL_CHARTS": "1"}) as (root, cfg, conn):
            pid = insert_post(
                conn, status="ready", has_images=1, post_date="2026-12-25",
                summary="BTC 47,000 附近震荡，先看支撑守不守得住",
                format_type="盘面 A1 关键位速评",
            )
            snap = sample_snapshot()
            calls = []

            def fake_renderer(html_text, out_path):
                calls.append((html_text, out_path))
                write_png(out_path, mode="pattern", width=800, height=600)
                return {"ok": True, "path": out_path}

            res = capture_mod.capture_for_post(
                conn, cfg, pid, snapshot=snap, chart_renderer=fake_renderer,
                now="2026-12-25T15:30:00+08:00",
            )
            self.assertTrue(res["ok"], res)
            self.assertTrue(res["local_charts"])
            self.assertEqual(res["status"], "ok")
            self.assertEqual(len(res["paths"]), 2)
            self.assertEqual(len(calls), 2)
            self.assertIn("BTC 盘面速览", calls[0][0])
            self.assertIn("情绪与宏观", calls[1][0])
            rows = conn.execute("SELECT image_paths_json FROM posts WHERE id = ?", (pid,)).fetchone()
            stored = json.loads(rows["image_paths_json"])
            self.assertEqual(stored, res["paths"])
            self.assertEqual(len(stored), 2)
            for p in stored:
                self.assertTrue((root / p).is_file(), p)
            self.assertTrue(any("market_snapshot" in p for p in stored))
            self.assertTrue(any("sentiment_macro" in p for p in stored))
            # 临时渲染文件不残留
            self.assertEqual(list((Path(cfg.data_dir) / "captures").rglob("*.rendering.png")), [])

            # 失败重试：旧图不被误删，DB 旧路径不被覆盖
            fail_calls = []

            def fail_renderer(html_text, out_path):
                fail_calls.append(out_path)
                return {"ok": False, "error": "mock render boom"}

            with patch.object(capture_mod, "select_capture_targets", return_value=[]):
                res2 = capture_mod.capture_for_post(
                    conn, cfg, pid, snapshot=snap, chart_renderer=fail_renderer,
                    now="2026-12-25T15:40:00+08:00",
                )
            self.assertFalse(res2["ok"])
            self.assertEqual(len(fail_calls), 2)
            joined_warn = "；".join(res2.get("warnings") or [])
            self.assertIn("mock render boom", joined_warn)
            self.assertIn("回退网页截图", joined_warn)
            # 旧文件仍在、DB 仍指向旧图
            for p in stored:
                self.assertTrue((root / p).is_file(), p)
            rows2 = conn.execute("SELECT image_paths_json FROM posts WHERE id = ?", (pid,)).fetchone()
            self.assertEqual(json.loads(rows2["image_paths_json"]), stored)
            self.assertEqual(list((Path(cfg.data_dir) / "captures").rglob("*.rendering.png")), [])

            # 行情快照抓取失败 → 优雅回退网页截图（不渲染缺数据的空卡片）
            snap_calls = []

            def fake_renderer2(html_text, out_path):
                snap_calls.append(out_path)
                write_png(out_path, mode="pattern", width=800, height=600)
                return {"ok": True}

            def boom_fetcher(cfg_arg=None):
                raise RuntimeError("market fetch down")

            with patch.object(capture_mod, "select_capture_targets", return_value=[]):
                res3 = capture_mod.capture_for_post(
                    conn, cfg, pid, market_fetcher=boom_fetcher, chart_renderer=fake_renderer2,
                    now="2026-12-25T15:50:00+08:00",
                )
            self.assertFalse(res3["ok"])
            self.assertEqual(snap_calls, [])
            self.assertIn("获取行情快照失败", "；".join(res3.get("warnings") or []))


# ---------------------------------------------------------------------------
# 6. predictions：本地扫描 / 过期 / 损坏 / 只读 / 远端降级
# ---------------------------------------------------------------------------

def _prediction_item(event_id, *, status="active", end="2026-12-28T15:00:00+08:00", title="BTC 会到 50000 吗"):
    meta = {
        "eventInfo": {
            "eventId": str(event_id),
            "eventTitle": title,
            "cardStatus": status,
            "category": "crypto",
            "totalVolume": 12345,
            "tradingEndTime": end,
            "markets": [
                {"marketId": "1", "marketTitle": "会", "probability": 5700},
                {"marketId": "2", "marketTitle": "不会", "probability": 4300},
            ],
        },
        "cardSubType": "event_binary",
        "enTitle": "Will BTC hit 50000",
        "deepLink": f"okx://exchange/miniapp?appid=okluapredictions&eventId={event_id}",
    }
    return {
        "type": "prediction",
        "createTime": "1798180000000",
        "metaData": json.dumps(meta, ensure_ascii=False),
        "deepLink": meta["deepLink"],
    }


class TestPredictions(unittest.TestCase):
    def _write_drafts(self, drafts: Path):
        drafts.mkdir(parents=True, exist_ok=True)
        (drafts / "plugin_prediction_1001.json").write_text(
            json.dumps([_prediction_item("1001")], ensure_ascii=False), encoding="utf-8",
        )
        (drafts / "plugin_prediction_1002.json").write_text(
            json.dumps([_prediction_item("1002", end="2026-12-24T15:00:00+08:00")], ensure_ascii=False),
            encoding="utf-8",
        )
        (drafts / "plugin_prediction_1003.json").write_text(
            json.dumps(_prediction_item("1003", status="ended")), encoding="utf-8",
        )
        (drafts / "plugin_prediction_1004.json").write_text("{broken json", encoding="utf-8")
        (drafts / "plugin_prediction_1005.json").write_text(
            json.dumps([{"type": "prediction", "metaData": "{not json"}]), encoding="utf-8",
        )
        (drafts / "plugin_prediction_1006.json").write_text(
            json.dumps([_prediction_item("1006", end="2026-12-26T12:00:00+08:00")], ensure_ascii=False),
            encoding="utf-8",
        )

    def test_scan_local_cards_valid_expired_corrupt_and_readonly(self):
        with tempfile.TemporaryDirectory() as td:
            drafts = Path(td) / "drafts"
            self._write_drafts(drafts)
            before = {p.name: (p.stat().st_size, p.read_bytes()) for p in drafts.iterdir()}
            listing = predictions_mod.scan_local_prediction_cards(drafts, now=NOW)
            after = {p.name: (p.stat().st_size, p.read_bytes()) for p in drafts.iterdir()}
            self.assertEqual(before, after)  # 只读，不改文件
            self.assertEqual(listing["scanned"], 6)
            cards = {c["prediction_event_id"]: c for c in listing["cards"] if c["prediction_event_id"]}
            c1001 = cards["1001"]
            self.assertTrue(c1001["usable"])
            self.assertFalse(c1001["expired"])
            self.assertEqual(c1001["title"], "BTC 会到 50000 吗")
            self.assertEqual(c1001["end_time"], "2026-12-28T15:00:00+08:00")
            self.assertAlmostEqual(c1001["remaining_hours"], 72.0)
            self.assertEqual(c1001["markets"][0]["probability_pct"], 57.0)
            self.assertIn("会 57%", c1001["options_summary"])

            c1002 = cards["1002"]
            self.assertTrue(c1002["expired"])
            self.assertFalse(c1002["usable"])
            self.assertIn("已过截止时间", c1002["reason"])

            c1003 = cards["1003"]
            self.assertTrue(c1003["expired"])
            self.assertFalse(c1003["usable"])

            c1006 = cards["1006"]
            self.assertTrue(c1006["usable"])
            self.assertTrue(c1006["expiring_soon"])
            self.assertAlmostEqual(c1006["remaining_hours"], 21.0)

            self.assertEqual(listing["usable_count"], 2)
            self.assertEqual(listing["expiring_soon_count"], 1)
            self.assertEqual(listing["expired_count"], 2)
            self.assertTrue(any(e["file"] == "plugin_prediction_1004.json" for e in listing["errors"]))
            self.assertTrue(any(e["file"] == "plugin_prediction_1005.json" for e in listing["errors"]))

            # validate / cards block / text
            self.assertIsNotNone(predictions_mod.validate_prediction_event_id("1001", listing))
            self.assertIsNone(predictions_mod.validate_prediction_event_id("1002", listing))
            self.assertIsNone(predictions_mod.validate_prediction_event_id("", listing))
            block = predictions_mod.cards_block_for_plan(listing)
            self.assertIn("eventId=1001", block)
            self.assertIn("即将截止，慎用", block)
            self.assertNotIn("eventId=1002", block)
            empty_block = predictions_mod.cards_block_for_plan({"cards": []})
            self.assertIn("暂无可用预测卡", empty_block)
            text = predictions_mod.format_cards_text(listing)
            self.assertIn("🃏 预测卡候选", text)
            self.assertIn("✅ 可用", text)
            self.assertIn("⌛ 已过期", text)
            self.assertIn("❌ 无效", text)
            self.assertIn("eventId=1001", text)
            self.assertIn("仅当选题与某张卡高度匹配", text)

            # 目录不存在安全返回空
            missing = predictions_mod.scan_local_prediction_cards(Path(td) / "nope", now=NOW)
            self.assertEqual(missing["cards"], [])
            self.assertIn("暂无可用的预测卡", predictions_mod.format_cards_text(missing))

    def test_remote_discovery_readonly_safe_degrade_and_merge(self):
        with patch.dict(os.environ, {"OKX_PREDICTION_EVENTS_URL": ""}, clear=False):
            res0 = predictions_mod.discover_okx_prediction_events_readonly(None, now=NOW)
            self.assertEqual(res0["status"], "unavailable")
            self.assertEqual(res0["cards"], [])
            self.assertTrue(res0["errors"])

        called = []

        def bad_getter(url, timeout):
            called.append((url, timeout))
            raise RuntimeError("net down")

        with patch.dict(os.environ, {"OKX_PREDICTION_EVENTS_URL": "https://public.example.com/events"}, clear=False):
            res1 = predictions_mod.discover_okx_prediction_events_readonly(None, http_getter=bad_getter, now=NOW)
            self.assertEqual(res1["status"], "unavailable")
            self.assertTrue(called)
            self.assertTrue(any("https://public.example.com/events" in e for e in res1["errors"]))

            def good_getter(url, timeout):
                called.append((url, timeout))
                return {
                    "events": [
                        {
                            "eventId": "777", "eventTitle": "ETH 会到 4000 吗", "cardStatus": "active",
                            "tradingEndTime": "2026-12-28T15:00:00+08:00", "totalVolume": 88,
                        },
                        {
                            "eventId": "778", "eventTitle": "已结束活动", "cardStatus": "ended",
                            "tradingEndTime": "2026-12-28T15:00:00+08:00",
                        },
                    ]
                }
            res2 = predictions_mod.discover_okx_prediction_events_readonly(
                None, http_getter=good_getter, now=NOW, limit=10,
            )
            self.assertEqual(res2["status"], "ok")
            cards = {c["prediction_event_id"]: c for c in res2["cards"]}
            self.assertTrue(cards["777"]["usable"])
            self.assertFalse(cards["778"]["usable"])
            self.assertEqual(cards["777"]["source"], "okx_remote")

            with tempfile.TemporaryDirectory() as td:
                drafts = Path(td) / "drafts"
                drafts.mkdir()
                (drafts / "plugin_prediction_777.json").write_text(
                    json.dumps([_prediction_item("777", title="本地 777")], ensure_ascii=False),
                    encoding="utf-8",
                )
                cfg = make_config(Path(td))
                merged = predictions_mod.list_available_cards(
                    cfg, include_remote=True, http_getter=good_getter, now=NOW,
                )
                self.assertEqual(merged["remote"]["status"], "ok")
                ids = [c["prediction_event_id"] for c in merged["cards"]]
                self.assertEqual(ids.count("777"), 1)  # 本地与远端去重


# ---------------------------------------------------------------------------
# 7. replies：评论种子脱敏 / 分类排除 / 去重 / 喂给 plan_day
# ---------------------------------------------------------------------------

class TestCommentSeeds(unittest.TestCase):
    def _insert_comment(self, conn, content_id, comment_id, text, *, cls="normal",
                        comment_time="2026-12-25T10:00:00+08:00", raw_json=None):
        cur = conn.execute(
            "INSERT INTO comments(content_id, comment_id, author_name, text, comment_time, "
            "classification, action, raw_json, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                content_id, comment_id, "读者", text, comment_time, cls, "needs_human",
                json.dumps(raw_json) if raw_json is not None else None,
                comment_time, comment_time,
            ),
        )
        conn.commit()
        return int(cur.lastrowid)

    def test_sanitize_removes_mentions_contacts_links_and_ids(self):
        raw = (
            "联系 @alice ＠小明 微信abc12345 微信号: bob_99 https://t.me/xyz "
            "0x1234567890abcdef1234567890abcdef 手机13800138000 a@b.com 123456789"
        )
        out = replies_mod.sanitize_comment_seed_text(raw, limit=200)
        for bad in ("@alice", "＠小明", "微信abc12345", "bob_99", "t.me", "0x1234567890", "13800138000", "a@b.com", "123456789"):
            self.assertNotIn(bad, out)
        self.assertIn("[@已打码]", out)
        self.assertIn("[联系方式已省略]", out)
        self.assertIn("[链接已省略]", out)
        self.assertIn("[地址已打码]", out)
        self.assertIn("[手机号已打码]", out)
        self.assertIn("[邮箱已打码]", out)
        self.assertIn("[数字ID已打码]", out)
        self.assertLessEqual(len(replies_mod.sanitize_comment_seed_text("长" * 300, limit=120)), 120)

    def test_extract_seeds_strict_excludes_spam_abuse_risk_and_dedupes(self):
        with temp_env() as (_root, cfg, conn):
            pid = insert_post(
                conn, status="published", content_id="C1", post_date="2026-12-20",
                final_text="BTC 47,000 附近震荡，我空仓等回踩。", summary="BTC 盘面",
            )
            insert_post(
                conn, status="published", content_id="C2", post_date="2026-12-20",
                final_text="BTC 48,000 附近能不能站稳？", summary="BTC 盘面二",
            )
            good_q = self._insert_comment(
                conn, "C1", "M1", "BTC 47000 这个位置是不是支撑？我有点看不懂",
                raw_json={"likeNum": 5},
            )
            good_c = self._insert_comment(
                conn, "C1", "M2", "你写的止损位 46000 算错了，应该是 46500 吧",
                cls="correction",
            )
            spam = self._insert_comment(conn, "C1", "M3", "加我微信 abc12345 免费带单", cls="spam")
            abuse = self._insert_comment(conn, "C1", "M4", "傻逼博主又在瞎说", cls="abuse")
            risk = self._insert_comment(conn, "C1", "M5", "被骗了，我要报警起诉你", cls="risk")
            unclassified = self._insert_comment(conn, "C1", "M6", "怎么看后续走势？", cls="unclassified")
            mislabel_spam = self._insert_comment(
                conn, "C1", "M7", "私信我领取内部消息，稳赚", cls="normal",
            )
            dup = self._insert_comment(
                conn, "C1", "M8", "BTC 47000 这个位置是不是支撑？我有点看不懂",
                comment_time="2026-12-25T09:00:00+08:00",
            )
            old = self._insert_comment(
                conn, "C1", "M9", "很久以前问的 BTC 47000 支撑还能守住吗？",
                comment_time="2026-12-10T10:00:00+08:00",
            )
            short = self._insert_comment(conn, "C1", "M10", "好好好")
            with_contact = self._insert_comment(
                conn, "C2", "M11", "请问 @bob 说的 48000 支撑靠谱吗，我的号码13800138000",
            )
            seeds = replies_mod.extract_comment_topic_seeds(
                conn, days=7, limit=10, now=NOW,
            )
            seed_ids = {s["seed_id"] for s in seeds}
            self.assertIn(good_q, seed_ids)
            self.assertIn(good_c, seed_ids)
            self.assertIn(with_contact, seed_ids)
            for bad in (spam, abuse, risk, unclassified, mislabel_spam, old, short):
                self.assertNotIn(bad, seed_ids)
            self.assertNotIn(dup, seed_ids)  # 相似重复只留先出现（时间较新）
            for s in seeds:
                self.assertIn(s["classification"], ("normal", "correction"))
                blob = json.dumps(s, ensure_ascii=False)
                self.assertNotIn("@bob", blob)
                self.assertNotIn("13800138000", blob)
                self.assertNotIn("abc12345", blob)
            correction_seed = next(s for s in seeds if s["seed_id"] == good_c)
            self.assertIn("纠错", correction_seed["signals"])
            self.assertTrue(correction_seed["discussion_focus"].startswith("读者纠错"))

            # 异常参数不导致 SQL 注入或崩溃
            weird = replies_mod.extract_comment_topic_seeds(
                conn, days="1; DROP TABLE comments", limit="bad", now=NOW,
            )
            self.assertTrue(isinstance(weird, list))
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM comments").fetchone()[0], 11)

            prompt = replies_mod.format_comment_seeds_for_prompt(seeds)
            self.assertIn("读者评论", prompt)
            self.assertIn("[@已打码]", prompt)
            self.assertNotIn("@bob", prompt)
            empty_prompt = replies_mod.format_comment_seeds_for_prompt([])
            self.assertIn("不要编造读者提问", empty_prompt)

    def test_plan_day_consumes_sanitized_seeds_and_handles_none(self):
        with temp_env() as (_root, cfg, conn):
            insert_post(
                conn, status="published", content_id="C1", post_date="2026-12-20",
                final_text="BTC 盘面正文",
            )
            self._insert_comment(
                conn, "C1", "M1", "请问 @alice BTC 47000 这个支撑还能守住吗？",
            )
            self._insert_comment(conn, "C1", "M2", "加我微信 abc12345 免费带单", cls="spam")

            plan_payload = {
                "posts": [
                    {
                        "target_at": "2026-12-25T09:17:00+08:00",
                        "format_type": "盘面 A1 关键位速评",
                        "ending_type": "陈述",
                        "topic_source": "读者提问",
                        "has_images": 0,
                        "summary": "回应读者提问：BTC 47000 支撑怎么看",
                        "public_data_angle": "公开数据：BTC 4h 结构",
                    },
                    {
                        "target_at": "2026-12-25T11:42:00+08:00",
                        "format_type": "事件解读 C",
                        "ending_type": "陈述",
                        "topic_source": "事件",
                        "has_images": 1,
                        "summary": "事件解读第二条",
                        "public_data_angle": "公开数据：宏观日历",
                    },
                    {
                        "target_at": "2026-12-25T14:23:00+08:00",
                        "format_type": "数据复盘",
                        "ending_type": "陈述",
                        "topic_source": "数据",
                        "has_images": 0,
                        "summary": "数据复盘第三条",
                        "public_data_angle": "公开数据：资金费率",
                    },
                ]
            }
            llm = ScriptedLLM(json_responses=[plan_payload])
            res = pipeline_mod.plan_day(
                conn, cfg, llm, post_date="2026-12-25", now="2026-12-25T08:00:00+08:00",
            )
            self.assertEqual(res["status"], "ok", res)
            self.assertEqual(res["created"], 3)
            json_calls = [c for c in llm.calls if c["method"] == "generate_json"]
            self.assertEqual(len(json_calls), 1)
            prompt = json_calls[0]["prompt"]
            self.assertIn("读者评论种子", prompt)
            self.assertIn("[@已打码]", prompt)
            self.assertIn("BTC 47000 这个支撑还能守住吗", prompt)
            self.assertNotIn("@alice", prompt)
            self.assertNotIn("免费带单", prompt)
            # 只出现 1 条脱敏后的读者种子（spam 不进入种子列表）
            self.assertEqual(prompt.count("读者提问：请问"), 1)

            # 无评论种子时也给出明确「无」提示，不伪造
        with temp_env() as (_root, cfg, conn):
            llm2 = ScriptedLLM(json_responses=[{"posts": [
                {
                    "target_at": "2026-12-25T09:17:00+08:00",
                    "format_type": "盘面 A1 关键位速评",
                    "ending_type": "陈述",
                    "topic_source": "常规盘面",
                    "has_images": 0,
                    "summary": "常规盘面第一条",
                    "public_data_angle": "公开数据：BTC 4h",
                },
                {
                    "target_at": "2026-12-25T11:42:00+08:00",
                    "format_type": "事件解读 C",
                    "ending_type": "陈述",
                    "topic_source": "事件",
                    "has_images": 1,
                    "summary": "事件解读第二条",
                    "public_data_angle": "公开数据：宏观日历",
                },
                {
                    "target_at": "2026-12-25T14:23:00+08:00",
                    "format_type": "数据复盘",
                    "ending_type": "陈述",
                    "topic_source": "数据",
                    "has_images": 0,
                    "summary": "数据复盘第三条",
                    "public_data_angle": "公开数据：资金费率",
                },
            ]}])
            res2 = pipeline_mod.plan_day(
                conn, cfg, llm2, post_date="2026-12-25", now="2026-12-25T08:00:00+08:00",
            )
            self.assertEqual(res2["status"], "ok", res2)
            prompt2 = [c for c in llm2.calls if c["method"] == "generate_json"][0]["prompt"]
            self.assertIn("没有可用的读者讨论种子", prompt2)


# ---------------------------------------------------------------------------
# 8. pipeline long/short 门禁 + 长文硬拦截 + 规则/复盘统计
# ---------------------------------------------------------------------------

def build_gate_text(min_len: int) -> str:
    disclaimer = rules_mod.DISCLAIMER_STANDARD
    base = "BTC 在 47,000 附近来回震荡，我没有追这根反弹。4h 量能没有明显放大，我继续观察 46,000 这一带的承接。"
    sentence = "如果跌破 46,000 我就继续空仓等，站稳 48,000 再考虑下一步。"
    body = base
    while pipeline_mod._js_len(body + sentence + "\n\n" + disclaimer) < min_len:
        body += sentence
    return body + "\n\n" + disclaimer


class TestPipelineLongPostAndRules(unittest.TestCase):
    def _reviewed_post(self, conn, text, **extra):
        fields = {
            "status": "reviewed",
            "draft_text": text,
            "ending_type": "陈述",
            "has_images": 0,
            "topic_source": "事件",
            "format_type": "盘面 A1 关键位速评",
        }
        fields.update(extra)
        return insert_post(conn, **fields)

    def test_gate_short_vs_long_length_and_hard_checks(self):
        with temp_env() as (_root, cfg, conn):
            text_650 = build_gate_text(650)
            self.assertGreater(pipeline_mod._js_len(text_650), 500)
            self.assertLessEqual(pipeline_mod._js_len(text_650), 1200)

            # 短帖（默认 short）650 字 → 拦截
            pid_short = self._reviewed_post(conn, text_650)
            res_short = pipeline_mod.run_gate(conn, cfg, pid_short, check_topic_online=False)
            self.assertFalse(res_short["passed"])
            self.assertEqual(res_short["post_status"], "reviewed")
            self.assertTrue(any("500" in e or "过长" in e or "超限" in e for e in res_short["errors"]))
            self.assertEqual(res_short["report"]["checks"]["length"]["max"], 500)
            self.assertFalse(res_short["report"]["checks"]["length"]["ok"])

            # 长文试验 650 字 → 通过（仍需满足其他硬项）
            pid_long = self._reviewed_post(conn, text_650, post_kind="long")
            res_long = pipeline_mod.run_gate(conn, cfg, pid_long, check_topic_online=False)
            self.assertTrue(res_long["passed"], res_long["errors"])
            self.assertEqual(res_long["post_status"], "ready")
            self.assertEqual(res_long["post_kind"], "long")
            self.assertEqual(res_long["max_chars"], 1200)
            self.assertEqual(res_long["report"]["checks"]["length"]["max"], 1200)
            self.assertTrue(res_long["report"]["checks"]["length"]["ok"])
            self.assertTrue(any("超过短帖发布器上限" in w for w in res_long["warnings"]))

            # 长文超过 1200 字 → 拦截
            text_1300 = build_gate_text(1300)
            self.assertGreater(pipeline_mod._js_len(text_1300), 1200)
            pid_over = self._reviewed_post(conn, text_1300, post_kind="long")
            res_over = pipeline_mod.run_gate(conn, cfg, pid_over, check_topic_online=False)
            self.assertFalse(res_over["passed"])
            self.assertTrue(any("1200" in e or "超限" in e for e in res_over["errors"]))

            # 长文仍然执行免责 / 引流 / 相关性硬拦截
            no_disc = build_gate_text(650).replace(rules_mod.DISCLAIMER_STANDARD, "").strip()
            pid_nodisc = self._reviewed_post(conn, no_disc, post_kind="long")
            res_nodisc = pipeline_mod.run_gate(conn, cfg, pid_nodisc, check_topic_online=False)
            self.assertFalse(res_nodisc["passed"])
            self.assertTrue(any("风险提示" in e or "不构成投资建议" in e for e in res_nodisc["errors"]), res_nodisc["errors"])

            outreach_text = build_gate_text(650).replace(
                "我继续观察 46,000 这一带的承接。", "我继续观察 46,000 这一带的承接，想跟的单聊私信我。"
            )
            pid_out = self._reviewed_post(conn, outreach_text, post_kind="long")
            res_out = pipeline_mod.run_gate(conn, cfg, pid_out, check_topic_online=False)
            self.assertFalse(res_out["passed"])
            self.assertTrue(any("引流" in e or "私信我" in e for e in res_out["errors"]), res_out["errors"])

            tag_text = build_gate_text(650).replace(
                "\n\n" + rules_mod.DISCLAIMER_STANDARD, "\n$ETH\n\n" + rules_mod.DISCLAIMER_STANDARD
            )
            pid_tag = self._reviewed_post(conn, tag_text, post_kind="long")
            res_tag = pipeline_mod.run_gate(conn, cfg, pid_tag, check_topic_online=False)
            self.assertFalse(res_tag["passed"])
            self.assertTrue(any("无关" in e and "$ETH" in e for e in res_tag["errors"]), res_tag["errors"])

    def test_column_tag_and_long_post_weekly_limits(self):
        with temp_env() as (_root, cfg, conn):
            insert_post(
                conn, status="published", post_date="2026-12-23",
                actual_at="2026-12-23T10:00:00+08:00",
                column_tag=rules_mod.COLUMN_TAG_WEEKLY_REVIEW,
                post_kind="long", final_text="周数据复盘旧帖",
            )
            self.assertEqual(
                rules_mod.count_column_tag_usage(conn, rules_mod.COLUMN_TAG_WEEKLY_REVIEW, days=7, ref_date="2026-12-25"),
                1,
            )
            items = [
                {"column_tag": rules_mod.COLUMN_TAG_WEEKLY_REVIEW, "post_kind": "long"},
                {"column_tag": rules_mod.COLUMN_TAG_RISK_NOTE, "post_kind": "short"},
                {"column_tag": rules_mod.COLUMN_TAG_RISK_NOTE, "post_kind": "short"},
            ]
            warnings = []
            pipeline_mod._repair_plan_column_tags(items, warnings, conn=conn, post_date="2026-12-25")
            self.assertIsNone(items[0]["column_tag"])
            self.assertTrue(any("本周已达上限" in w for w in warnings))
            risk_kept = sum(1 for it in items if it.get("column_tag") == rules_mod.COLUMN_TAG_RISK_NOTE)
            self.assertEqual(risk_kept, 1)  # 单日 3 篇 → 风控笔记最多 1 篇

            pk_items = [{"post_kind": "long"}, {"post_kind": "long"}]
            w2 = []
            # 2026-12-26 是周六；近 7 天已有 1 篇 long → 本周额度用完，全部降级 short
            pipeline_mod._repair_plan_post_kinds(pk_items, w2, conn=conn, post_date="2026-12-26")
            self.assertEqual([it["post_kind"] for it in pk_items], ["short", "short"])
            self.assertTrue(any("额度已用完" in w for w in w2))

            pk_items2 = [{"post_kind": "long"}, {"post_kind": "long"}]
            w3 = []
            pipeline_mod._repair_plan_post_kinds(pk_items2, w3, conn=None, post_date="2026-12-26")
            self.assertEqual([it["post_kind"] for it in pk_items2], ["long", "short"])
            self.assertTrue(any("额度已用完" in w or "每天最多" in w for w in w3))

            # 非周六（2026-12-25 周五）不允许排长文：全部降级 short
            pk_items3 = [{"post_kind": "long"}, {"post_kind": "short"}]
            w4 = []
            pipeline_mod._repair_plan_post_kinds(pk_items3, w4, conn=None, post_date="2026-12-25")
            self.assertEqual([it["post_kind"] for it in pk_items3], ["short", "short"])
            self.assertTrue(any("周六" in w for w in w4))
            self.assertTrue(pipeline_mod.is_long_post_day("2026-12-26"))
            self.assertFalse(pipeline_mod.is_long_post_day("2026-12-25"))
            self.assertFalse(pipeline_mod.is_long_post_day("bad-date"))
            # 非周六的 plan hint 明确禁止 long
            hint_non = pipeline_mod._post_kind_plan_hint(conn, "2026-12-25")
            self.assertIn("不是周六", hint_non)
            self.assertIn("必须填 post_kind=\"short\"", hint_non)

    def test_digest_by_post_kind_and_topic_source_stats(self):
        with temp_env() as (_root, cfg, conn):
            def metric(cid, views, likes=5, comments=2, quotes=1):
                conn.execute(
                    "INSERT INTO post_metrics(content_id, snapshot_label, captured_at, view_count, "
                    "like_count, comment_num, quote_num) VALUES (?,?,?,?,?,?,?)",
                    (cid, "24h", "2026-12-25T10:00:00+08:00", views, likes, comments, quotes),
                )
                conn.commit()

            insert_post(
                conn, status="published", content_id="D1", post_date="2026-12-24",
                actual_at="2026-12-24T10:00:00+08:00", format_type="盘面 A1 关键位速评",
                ending_type="陈述", post_kind="short", topic_source="事件",
                final_text="内容一", draft_text="内容一", summary="一",
            )
            metric("D1", 100)
            insert_post(
                conn, status="published", content_id="D2", post_date="2026-12-24",
                actual_at="2026-12-24T12:00:00+08:00", format_type="深度复盘",
                ending_type="陈述", post_kind="long", topic_source="读者提问",
                final_text="内容二", draft_text="内容二", summary="二",
            )
            metric("D2", 150)
            insert_post(
                conn, status="published", content_id="D3", post_date="2026-12-24",
                actual_at="2026-12-24T14:00:00+08:00", format_type="盘面 A1 关键位速评",
                ending_type="陈述", post_kind="short", topic_source="常规盘面",
                final_text="内容三", draft_text="内容三", summary="三",
            )
            insert_post(
                conn, status="published", content_id="D4", post_date="2026-12-24",
                actual_at="2026-12-24T16:00:00+08:00", format_type="盘面 A1 关键位速评",
                ending_type="陈述", post_kind="short", topic_source="常规盘面",
                final_text="内容四", draft_text="内容四", summary="四",
            )
            metric("D4", 50)

            res = digest_mod.build_digest(conn, cfg, llm=None, days=7, notify=False, now=NOW)
            self.assertEqual(res["status"], "ok")
            self.assertEqual(res["posts_analyzed"], 4)
            kind = res["by_post_kind"]
            self.assertEqual(kind["short"]["count"], 3)
            self.assertEqual(kind["short"]["measured_count"], 2)
            self.assertAlmostEqual(kind["short"]["avg_views"], 75.0)
            self.assertEqual(kind["long"]["count"], 1)
            self.assertEqual(kind["long"]["measured_count"], 1)
            self.assertAlmostEqual(kind["long"]["avg_views"], 150.0)
            self.assertTrue(kind["long"]["small_sample"])

            src = res["by_topic_source"]
            self.assertIn("读者提问", src)
            self.assertEqual(src["读者提问"]["count"], 1)
            self.assertEqual(src["事件"]["count"], 1)
            self.assertEqual(src["常规盘面"]["count"], 2)
            self.assertAlmostEqual(src["读者提问"]["avg_views"], 150.0)

            summary = res["stats_summary"]
            self.assertIn("篇幅对比", summary)
            self.assertIn("短文平均浏览 75.0（3 篇）", summary)
            self.assertIn("长文平均 150.0（1 篇）", summary)
            self.assertIn("长文样本偏小", summary)
            self.assertIn("选题来源对比", summary)
            self.assertIn("读者提问平均浏览 150.0（1 篇）", summary)
            self.assertIn("读者提问样本小", summary)
            self.assertNotIn("None", summary)
            self.assertEqual(res["memo_source"], "stats")

        # 没有读者提问样本但其他来源有数据时：不打印 None，并给出「暂无样本」
        with temp_env() as (_root, cfg, conn):
            insert_post(
                conn, status="published", content_id="E1", post_date="2026-12-24",
                actual_at="2026-12-24T10:00:00+08:00", format_type="盘面 A1 关键位速评",
                ending_type="陈述", post_kind="short", topic_source="事件",
                final_text="内容", draft_text="内容", summary="内容",
            )
            conn.execute(
                "INSERT INTO post_metrics(content_id, snapshot_label, captured_at, view_count, "
                "like_count, comment_num, quote_num) VALUES ('E1','24h','2026-12-25T10:00:00+08:00',80,1,1,0)"
            )
            conn.commit()
            res = digest_mod.build_digest(conn, cfg, llm=None, days=7, notify=False, now=NOW)
            self.assertIn("读者提问", res["by_topic_source"])
            self.assertEqual(res["by_topic_source"]["读者提问"]["count"], 0)
            self.assertIn("暂无样本", res["stats_summary"])
            self.assertNotIn("None", res["stats_summary"])
            self.assertIn("篇幅对比", res["stats_summary"])

        # 向后兼容：旧调用（不传 by_post_kind / by_topic_source）仍可运行
        summary_old = digest_mod._build_stats_summary(
            "2026-12-25", 7,
            [{
                "format_type": "盘面 A1 关键位速评", "has_images": 0, "topic_alive": "unknown",
                "ending": "陈述", "hour": 10, "time_slot": "上午", "views": 10, "likes": 1,
                "comments": 0, "quotes": 0, "engagement_rate": 0.1, "has_metric": True,
                "post_kind": "short", "topic_source": "事件",
            }],
            {"count": 1}, {}, {"yes": {}, "no": {}}, {},
        )
        self.assertIn("2026-12-25", summary_old)


# ---------------------------------------------------------------------------
# 9. Telegram Bot 新命令
# ---------------------------------------------------------------------------

class _FakeTgClient:
    def __init__(self, updates=None):
        self.updates = list(updates or [])
        self.sent = []
        self.answers = []

    def is_configured(self):
        return True

    def get_updates(self, offset=None, timeout=25):
        return list(self.updates)

    def send_message(self, text, chat_id=None, **kwargs):
        self.sent.append({"text": text, "chat_id": chat_id, **kwargs})
        return {"message_id": 1}

    def answer_callback_query(self, callback_query_id, text=None, show_alert=False):
        self.answers.append(callback_query_id)
        return True

    def edit_message_reply_markup(self, chat_id, message_id, reply_markup=None):
        return True


class TestTgBotStage7Commands(unittest.TestCase):
    CHAT = "456"
    ENV = {"TG_BOT_TOKEN": "123:abc", "TG_CHAT_ID": "456"}

    def test_note_idea_chinese_alias_and_error_inputs(self):
        with temp_env(env=self.ENV) as (_root, cfg, conn):
            out1 = tg_bot_mod._route_message(conn, cfg, "/note BTC 48000 先看站稳，今天不追")
            self.assertIn("✅ 已记录个人观点", out1)
            self.assertIn("点位/价位观点", out1)
            self.assertIn("BTC 48000", out1)
            rows = conn.execute("SELECT * FROM user_notes ORDER BY id").fetchall()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["source"], "telegram")
            self.assertEqual(rows[0]["scope"], "price")

            out2 = tg_bot_mod._route_message(conn, cfg, "/idea 今晚 21:00 费率转负，先看反弹")
            self.assertIn("✅ 已记录", out2)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM user_notes").fetchone()[0], 2)
            self.assertEqual(conn.execute("SELECT scope FROM user_notes ORDER BY id DESC LIMIT 1").fetchone()["scope"], "event")

            out3 = tg_bot_mod._route_message(conn, cfg, "/投喂 心态比点位重要，别追高")
            self.assertIn("✅ 已记录", out3)
            self.assertEqual(conn.execute("SELECT scope FROM user_notes ORDER BY id DESC LIMIT 1").fetchone()["scope"], "evergreen")

            out_usage = tg_bot_mod._route_message(conn, cfg, "/note")
            self.assertIn("用法：/note", out_usage)
            out_usage_cn = tg_bot_mod._route_message(conn, cfg, "投喂")
            self.assertIn("用法：/note", out_usage_cn)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM user_notes").fetchone()[0], 3)

            # 长输入：入库截断 1000，回复截断 120，且不是 HTML parse_mode（无注入风险）
            long_text = "看" * 1500
            out_long = tg_bot_mod._route_message(conn, cfg, f"/note {long_text}")
            self.assertIn("✅ 已记录", out_long)
            self.assertIsNone(getattr(out_long, "parse_mode", None))
            self.assertLessEqual(len(out_long), 600)
            saved = conn.execute("SELECT text FROM user_notes ORDER BY id DESC LIMIT 1").fetchone()["text"]
            self.assertEqual(len(saved), 1000)

    def test_notes_and_delnote_commands(self):
        with temp_env(env=self.ENV) as (_root, cfg, conn):
            now_dt = datetime.now(get_tz(cfg.tz))
            active = user_notes_mod.add_note(
                conn, "BTC 48000 先看站稳", config=cfg, now=now_dt,
            )
            expired = user_notes_mod.add_note(
                conn, "BTC 45000 的旧观点", config=cfg, now=now_dt,
            )
            past = (now_dt - timedelta(hours=2)).isoformat(timespec="seconds")
            dbmod.update_user_note(conn, expired["id"], expires_at=past)
            used = user_notes_mod.add_note(
                conn, "ETH 1500 附近看支撑", config=cfg, now=now_dt,
            )
            pid = insert_post(conn, status="ready", summary="BTC 盘面")
            user_notes_mod.mark_post_notes_used(conn, pid, config=cfg, now=now_dt)  # 无绑定不标记
            user_notes_mod.record_note_ids_for_post(conn, pid, [used["id"]])
            user_notes_mod.mark_post_notes_used(conn, pid, config=cfg, now=now_dt)

            out = tg_bot_mod._route_message(conn, cfg, "/notes")
            self.assertIn("个人观点", out)
            self.assertIn("有效", out)
            self.assertIn("BTC 48000 先看站稳", out)
            self.assertIn("最近已用", out)
            self.assertIn(f"用于帖子 #{pid}", out)
            self.assertIn("已过期", out)
            self.assertEqual(user_notes_mod.get_note(conn, expired["id"])["status"], "expired")

            # 中文快捷词
            out_cn = tg_bot_mod._route_message(conn, cfg, "观点")
            self.assertIn("个人观点", out_cn)

            # 删除：非法 / 不存在 / 正常 / 重复删除
            self.assertIn("用法：/delnote", tg_bot_mod._route_message(conn, cfg, "/delnote"))
            self.assertIn("观点 ID 无效", tg_bot_mod._route_message(conn, cfg, "/delnote abc"))
            self.assertIn("未找到观点", tg_bot_mod._route_message(conn, cfg, "/delnote 99999"))
            out_del = tg_bot_mod._route_message(conn, cfg, f"/delnote #{active['id']}")
            self.assertIn(f"已删除个人观点 #{active['id']}", out_del)
            self.assertEqual(user_notes_mod.get_note(conn, active["id"])["status"], "deleted")
            self.assertIn("未找到观点", tg_bot_mod._route_message(conn, cfg, f"/delnote {active['id']}"))
            self.assertNotIn("BTC 48000 先看站稳", tg_bot_mod._route_message(conn, cfg, "/notes"))

    def test_cards_command_readonly_and_remote_safe(self):
        with temp_env(env=self.ENV) as (root, cfg, conn):
            drafts = root / "drafts"
            drafts.mkdir(parents=True, exist_ok=True)
            p = drafts / "plugin_prediction_2001.json"
            p.write_text(json.dumps([_prediction_item("2001")], ensure_ascii=False), encoding="utf-8")
            # 让截止时间在当前时间之后
            data = json.loads(p.read_text(encoding="utf-8"))
            meta = json.loads(data[0]["metaData"])
            future = (datetime.now(get_tz(cfg.tz)) + timedelta(days=3)).isoformat(timespec="seconds")
            meta["eventInfo"]["tradingEndTime"] = future
            data[0]["metaData"] = json.dumps(meta, ensure_ascii=False)
            p.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            before = p.read_bytes()

            with patch.dict(os.environ, {"OKX_PREDICTION_EVENTS_URL": ""}, clear=False):
                out = tg_bot_mod._route_message(conn, cfg, "/cards")
            self.assertIn("预测卡候选", out)
            self.assertIn("eventId=2001", out)
            self.assertTrue(p.is_file())
            self.assertEqual(p.read_bytes(), before)  # 只读
            self.assertEqual(sorted(x.name for x in drafts.iterdir()), ["plugin_prediction_2001.json"])

            with patch.dict(os.environ, {"OKX_PREDICTION_EVENTS_URL": ""}, clear=False):
                out_remote = tg_bot_mod._route_message(conn, cfg, "/cards remote")
            self.assertIn("预测卡候选", out_remote)
            self.assertIn("远端只读发现：不可用，已安全跳过", out_remote)

            out_cn = tg_bot_mod._route_message(conn, cfg, "预测卡")
            self.assertIn("预测卡候选", out_cn)

            # 损坏文件也不崩，给出无效提示
            (drafts / "plugin_prediction_bad.json").write_text("{broken", encoding="utf-8")
            with patch.dict(os.environ, {"OKX_PREDICTION_EVENTS_URL": ""}, clear=False):
                out_bad = tg_bot_mod._route_message(conn, cfg, "/cards")
            self.assertIn("❌ 文件错误", out_bad)
            self.assertIn("plugin_prediction_bad.json", out_bad)

    def test_whitelist_auth_for_new_commands(self):
        with temp_env(env=self.ENV) as (_root, cfg, conn):
            c_wrong = _FakeTgClient([{
                "update_id": 1,
                "message": {"chat": {"id": 999}, "text": "/note BTC 48000 先看站稳"},
            }])
            stats = tg_bot_mod.run_once(conn, cfg, client=c_wrong)
            self.assertEqual(stats["ignored"], 1)
            self.assertEqual(c_wrong.sent, [])
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM user_notes").fetchone()[0], 0)

            c_ok = _FakeTgClient([
                {
                    "update_id": 2,
                    "message": {"chat": {"id": 456}, "text": "/note BTC 48000 先看站稳"},
                },
                {
                    "update_id": 3,
                    "message": {"chat": {"id": 456}, "text": "/notes"},
                },
            ])
            stats2 = tg_bot_mod.run_once(conn, cfg, client=c_ok)
            self.assertEqual(stats2["handled"], 2)
            self.assertEqual(len(c_ok.sent), 2)
            self.assertIn("✅ 已记录", c_ok.sent[0]["text"])
            self.assertIn("个人观点", c_ok.sent[1]["text"])
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM user_notes").fetchone()[0], 1)


# ---------------------------------------------------------------------------
# 10. 全量提示词契约
# ---------------------------------------------------------------------------

class TestPromptsContract(unittest.TestCase):
    @staticmethod
    def _readme_placeholder_map():
        base = Path(prompts_loader.DEFAULT_PROMPTS_DIR)
        readme = (base / "README.md").read_text(encoding="utf-8")
        rows = {}
        for line in readme.splitlines():
            m = re.match(r"\|\s*`([^`]+\.md)`\s*\|(.*)\|\s*([^|]*)\|\s*$", line)
            if not m:
                continue
            ph = m.group(3).strip()
            if ph == "无" or ph.startswith("无"):
                places = []
            else:
                places = re.findall(r"`([a-zA-Z0-9_]+)`", ph)
            rows[m.group(1)] = places
        return base, rows

    def test_readme_placeholder_table_matches_all_templates(self):
        base, rows = self._readme_placeholder_map()
        self.assertIn("README.md", [p.name for p in base.glob("*.md")])
        actual_files = sorted(p.name for p in base.glob("*.md") if p.name != "README.md")
        self.assertEqual(sorted(rows.keys()), actual_files, "README 占位符表需覆盖全部模板文件")
        for name in actual_files:
            raw = (base / name).read_text(encoding="utf-8")
            actual = sorted(set(re.findall(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}", raw)))
            listed = sorted(set(rows[name]))
            self.assertEqual(listed, actual, f"{name} 占位符与 README 不一致")
        # 新增的两个时效复核提示词必须在清单内
        self.assertIn("user_note_freshness_system.md", rows)
        self.assertIn("user_note_freshness_user.md", rows)
        self.assertEqual(rows["user_note_freshness_system.md"], [])

    def test_all_templates_render_strict_with_mock_context(self):
        base, rows = self._readme_placeholder_map()
        for name in sorted(rows):
            ctx = {v: f"值_{v}" for v in rows[name]}
            rendered = prompts_loader.render_prompt(name, ctx, strict=True)
            self.assertNotIn("{{", rendered, f"{name} 渲染后仍有占位符")
            self.assertTrue(rendered.strip())
            # 缺变量时 strict 必须报错并指出变量名
            if rows[name]:
                missing = rows[name][0]
                with self.assertRaises(ValueError) as cm:
                    prompts_loader.render_prompt(name, {}, strict=True)
                self.assertIn(missing, str(cm.exception))

    def test_new_freshness_prompt_contract(self):
        base = Path(prompts_loader.DEFAULT_PROMPTS_DIR)
        system = (base / "user_note_freshness_system.md").read_text(encoding="utf-8")
        user = (base / "user_note_freshness_user.md").read_text(encoding="utf-8")
        self.assertIn('"valid"', system)
        self.assertIn("adaptation_hint", system)
        for var in (
            "now_local", "target_at", "post_theme", "snapshot_text", "note_text",
            "note_created_at", "note_scope", "note_expires_at", "note_anchors",
        ):
            self.assertIn("{{" + var + "}}", user)
        rendered = prompts_loader.render_prompt(
            "user_note_freshness_user",
            {
                "now_local": "2026-12-25 15:00:00 CST", "target_at": "2026-12-25T18:00:00+08:00",
                "post_theme": "BTC 盘面", "snapshot_text": "BTC 47,050", "note_text": "BTC 47000 先看支撑",
                "note_created_at": "2026-12-25T10:00:00+08:00", "note_scope": "点位/价位观点（price）",
                "note_expires_at": "2026-12-25T18:00:00+08:00", "note_anchors": "BTC 47000",
            },
        )
        self.assertIn("BTC 47000 先看支撑", rendered)
        self.assertIn("BTC 47,050", rendered)


if __name__ == "__main__":
    unittest.main()
