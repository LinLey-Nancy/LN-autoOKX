# -*- coding: utf-8 -*-
"""阶段 6 自动化测试：独立提示词文件、自动截图模块、调度器截图门禁、tg-find-chat（全离线）。"""

import contextlib
import io
import json
import sqlite3
import struct
import tempfile
import unittest
import zlib
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from automation import capture as capture_mod
from automation import cli as cli_mod
from automation import db as dbmod
from automation import digest as digest_mod
from automation import health as health_mod
from automation import metrics as metrics_mod
from automation import pipeline as pipeline_mod
from automation import prompts_loader
from automation import publisher as publisher_mod
from automation import replies as replies_mod
from automation import scheduler as scheduler_mod
from automation import tg_bot as tg_bot_mod
from automation.config import load_config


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
        "status": "ready",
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


def make_png_bytes(width=320, height=240, mode="pattern") -> bytes:
    """生成测试用 8-bit RGB PNG（white/black/near_white/pattern）。"""
    raw = bytearray()
    for y in range(height):
        raw.append(0)  # filter type 0
        for x in range(width):
            if mode == "white":
                r = g = b = 255
            elif mode == "black":
                r = g = b = 0
            elif mode == "near_white":
                r = g = b = 250
            else:  # pattern：每像素颜色不同，确保不是空白图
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


def write_png(path, mode="pattern", width=320, height=240):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(make_png_bytes(width, height, mode))
    return p


# ---------------------------------------------------------------------------
# 1. prompts_loader
# ---------------------------------------------------------------------------

EXPECTED_PROMPT_FILES = [
    "README.md",
    "pipeline_plan_system.md",
    "pipeline_plan_user.md",
    "pipeline_outline_system.md",
    "pipeline_outline_user.md",
    "pipeline_outline_rubric.md",
    "pipeline_draft_system.md",
    "pipeline_draft_user.md",
    "pipeline_draft_rubric.md",
    "pipeline_review_system.md",
    "pipeline_review_user.md",
    "pipeline_rewrite_system.md",
    "pipeline_rewrite_user.md",
    "replies_classify_system.md",
    "replies_classify_user.md",
    "replies_draft_system.md",
    "replies_draft_user.md",
    "replies_suggest_system.md",
    "replies_suggest_user.md",
    "digest_summary_system.md",
    "digest_summary_user.md",
    "tg_bot_qa_system.md",
]


class TestPromptsLoader(unittest.TestCase):
    def test_all_prompt_files_exist_and_non_empty(self):
        prompts_dir = Path(prompts_loader.DEFAULT_PROMPTS_DIR)
        self.assertTrue(prompts_dir.is_dir())
        for name in EXPECTED_PROMPT_FILES:
            path = prompts_dir / name
            self.assertTrue(path.is_file(), f"缺少提示词文件：{name}")
            self.assertTrue(path.read_text(encoding="utf-8").strip(), f"提示词文件为空：{name}")
        for path in prompts_dir.glob("*.md"):
            self.assertTrue(path.read_text(encoding="utf-8").strip(), f"提示词文件为空：{path.name}")

    def test_render_placeholder_and_literal_json_braces(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pdir = root / "prompts"
            pdir.mkdir()
            (pdir / "demo.md").write_text(
                '你好 {{name}}，共 {{ count }} 次。JSON: {"a": {"b": 1}, "list": [1, 2]}',
                encoding="utf-8",
            )
            cfg = make_config(root, {"OKX_PROMPTS_DIR": str(pdir)})
            text = prompts_loader.load_prompt("demo", cfg)
            self.assertIn('{"a": {"b": 1}, "list": [1, 2]}', text)
            rendered = prompts_loader.render_prompt("demo", {"name": "小明", "count": 3}, cfg)
            self.assertEqual(
                rendered,
                '你好 小明，共 3 次。JSON: {"a": {"b": 1}, "list": [1, 2]}',
            )

    def test_missing_placeholder_strict_raises_and_non_strict_keeps(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pdir = root / "prompts"
            pdir.mkdir()
            (pdir / "tpl.md").write_text("A={{a}} B={{b}} C={{c}}", encoding="utf-8")
            cfg = make_config(root, {"OKX_PROMPTS_DIR": str(pdir)})
            with self.assertRaises(ValueError) as ctx:
                prompts_loader.render_prompt("tpl", {"a": "1"}, cfg)
            msg = str(ctx.exception)
            self.assertIn("b", msg)
            self.assertIn("c", msg)
            rendered = prompts_loader.render_prompt(
                "tpl", {"a": "1"}, cfg, strict=False
            )
            self.assertEqual(rendered, "A=1 B={{b}} C={{c}}")

    def test_okx_prompts_dir_override_and_missing_file(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pdir = root / "my_prompts"
            pdir.mkdir()
            (pdir / "tg_bot_qa_system.md").write_text("自定义问答系统提示词", encoding="utf-8")
            cfg = make_config(root, {"OKX_PROMPTS_DIR": str(pdir)})
            self.assertEqual(str(cfg.prompts_dir), str(pdir))
            self.assertEqual(prompts_loader.load_prompt("tg_bot_qa_system", cfg), "自定义问答系统提示词")
            with self.assertRaises(FileNotFoundError):
                prompts_loader.load_prompt("not_exists_prompt", cfg)
            with self.assertRaises(ValueError):
                prompts_loader.load_prompt("../evil", cfg)
            self.assertEqual(
                prompts_loader.load_prompt("tg_bot_qa_system.md", cfg),
                "自定义问答系统提示词",
            )

    def test_modules_load_split_prompt_files(self):
        # 拆出的模块常量仍非空，且与提示词文件一致
        self.assertEqual(
            pipeline_mod.DRAFT_SYSTEM,
            prompts_loader.load_prompt("pipeline_draft_system"),
        )
        self.assertEqual(
            replies_mod.REPLY_DRAFT_SYSTEM,
            prompts_loader.load_prompt("replies_draft_system"),
        )
        self.assertEqual(
            digest_mod.DIGEST_SYSTEM,
            prompts_loader.load_prompt("digest_summary_system"),
        )
        self.assertEqual(
            tg_bot_mod.LLM_SYSTEM_PROMPT,
            prompts_loader.load_prompt("tg_bot_qa_system"),
        )
        # 所有模板按各自占位符完整渲染不报错
        prompt_dir = Path(prompts_loader.DEFAULT_PROMPTS_DIR)
        for path in prompt_dir.glob("*.md"):
            if path.name == "README.md":
                continue
            raw = path.read_text(encoding="utf-8")
            import re
            vars_ = sorted(set(re.findall(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}", raw)))
            ctx = {v: "X" for v in vars_}
            rendered = prompts_loader.render_prompt(path.name, ctx)
            self.assertNotIn("{{", rendered, f"{path.name} 仍有未替换占位符")


# ---------------------------------------------------------------------------
# 2. capture：URL 安全、目标选择、空白检测、capture_for_post
# ---------------------------------------------------------------------------

class TestCaptureSafetyAndTargets(unittest.TestCase):
    def test_is_safe_public_url_blocks_private_okx_pages_and_non_http(self):
        blocked = [
            "https://www.okx.com/trade-spot/btc-usdt",
            "https://www.okx.com/trade-swap/btc-usdt-swap",
            "https://www.okx.com/zh-hans/account/overview",
            "https://www.okx.com/balance",
            "https://www.okx.com/assets/overview",
            "https://www.okx.com/wallet",
            "https://www.okx.com/order/123",
            "https://www.okx.com/portfolio",
            "https://www.okx.com/my/",
            "https://www.okx.com/login",
            "https://www.okx.com/settings",
            "https://www.okx.com/setting/security",
            "https://www.okx.com/zh-hans/account",
            "https://www.okx.com/withdraw",
            "https://www.okx.com/positions",
            "https://www.okx.com/subaccount",
            "ftp://www.okx.com/orbit/post/1",
            "javascript:alert(1)",
            "file:///C:/secret.txt",
            "data:text/html,hi",
            "//www.tradingview.com/symbols/BTCUSD/",
            "https://user:pass@www.okx.com/orbit/post/1",
            "http://127.0.0.1:9333/json/version",
            "http://192.168.1.10/account",
            "http://2130706433/",
            "http://0x7f000001/",
            "http://127.1/",
            "",
            None,
        ]
        for url in blocked:
            self.assertFalse(capture_mod.is_safe_public_url(url), f"应拒绝：{url!r}")

        allowed = [
            "https://www.tradingview.com/symbols/BTCUSD/",
            "https://www.tradingview.com/symbols/ETHUSD/",
            "https://www.tradingview.com/symbols/SPX/",
            "https://www.coingecko.com/en/coins/bitcoin",
            "https://www.coingecko.com/en/coins/ethereum",
            "https://www.okx.com/zh-hans/orbit/topic/123456",
            "https://www.okx.com/zh-hans/orbit/post/900",
            "https://cointelegraph.com/news/bitcoin-etf-flows",
            "https://www.theblock.co/post/123456/bitcoin",
            "https://decrypt.co/123456/news",
            "https://www.coindesk.com/markets/2026/12/24/btc/",
            "https://farside.co.uk/btc/",
        ]
        for url in allowed:
            self.assertTrue(capture_mod.is_safe_public_url(url), f"应放行：{url!r}")

    def test_select_targets_chart_by_keywords(self):
        with temp_env() as (root, cfg, conn):
            cases = [
                ("BTC 47,100 关键位", capture_mod.TV_BTC_URL),
                ("ETH 以太坊 1,530 附近", capture_mod.TV_ETH_URL),
                ("美股 标普500 和纳指走势", capture_mod.TV_SPX_URL),
                ("原油 布伦特 油价观察", capture_mod.TV_OIL_URL),
                ("黄金 金价 避险", capture_mod.TV_GOLD_URL),
            ]
            for text, expected_url in cases:
                pid = insert_post(conn, final_text=text, summary="")
                row = conn.execute("SELECT * FROM posts WHERE id=?", (pid,)).fetchone()
                targets = capture_mod.select_capture_targets(conn, row)
                self.assertGreaterEqual(len(targets), 1)
                self.assertEqual(targets[0]["kind"], "chart")
                self.assertEqual(targets[0]["url"], expected_url, text)
            # BTC / ETH 保留 CoinGecko 备选
            pid = insert_post(conn, final_text="BTC 行情", summary="")
            row = conn.execute("SELECT * FROM posts WHERE id=?", (pid,)).fetchone()
            t = capture_mod.select_capture_targets(conn, row)[0]
            self.assertIn(capture_mod.CG_BTC_URL, t["fallbacks"])
            pid = insert_post(conn, final_text="ETH 行情", summary="")
            row = conn.execute("SELECT * FROM posts WHERE id=?", (pid,)).fetchone()
            t = capture_mod.select_capture_targets(conn, row)[0]
            self.assertIn(capture_mod.CG_ETH_URL, t["fallbacks"])

    def test_select_targets_topic_share_url_and_media_fallback(self):
        with temp_env() as (root, cfg, conn):
            dbmod.upsert_topic(conn, {
                "id": "T1",
                "title": "交易之声",
                "shareUrl": "https://www.okx.com/zh-hans/orbit/topic/777",
                "raw": {"shareUrl": "https://www.okx.com/zh-hans/orbit/topic/777"},
            })
            pid = insert_post(conn, final_text="BTC 复盘", topic_id="T1", topic_title="交易之声")
            row = conn.execute("SELECT * FROM posts WHERE id=?", (pid,)).fetchone()
            targets = capture_mod.select_capture_targets(conn, row)
            self.assertEqual(len(targets), 2)
            self.assertEqual(targets[1]["kind"], "topic")
            self.assertEqual(targets[1]["url"], "https://www.okx.com/zh-hans/orbit/topic/777")

            # 话题 shareUrl 不安全 -> 回退到关联 materials 白名单媒体
            dbmod.upsert_topic(conn, {
                "id": "T2",
                "title": "坏链接话题",
                "raw": {"shareUrl": "https://www.okx.com/account/overview"},
            })
            dbmod.upsert_material(
                conn, "news", "m1",
                title="Bitcoin ETF flows surge",
                url="https://cointelegraph.com/news/bitcoin-etf-flows-surge",
                coin_tags=["BTC"],
                fetched_at="2026-12-25T09:00:00+08:00",
            )
            pid2 = insert_post(
                conn, final_text="BTC ETF 资金流入", topic_id="T2", topic_title="坏链接话题"
            )
            row2 = conn.execute("SELECT * FROM posts WHERE id=?", (pid2,)).fetchone()
            targets2 = capture_mod.select_capture_targets(conn, row2)
            self.assertEqual(len(targets2), 2)
            self.assertEqual(targets2[1]["kind"], "news")
            self.assertEqual(
                targets2[1]["url"], "https://cointelegraph.com/news/bitcoin-etf-flows-surge"
            )

            # 话题 raw_json 里没有 shareUrl（话题榜采集的真实数据形态）-> 按 topic_id 拼标准话题页 URL
            dbmod.upsert_topic(conn, {
                "id": "T3",
                "title": "无 shareUrl 话题",
                "raw": {"id": "T3", "title": "无 shareUrl 话题"},
            })
            pid_t3 = insert_post(
                conn, final_text="BTC 无 shareUrl 话题复盘", topic_id="T3", topic_title="无 shareUrl 话题"
            )
            row_t3 = conn.execute("SELECT * FROM posts WHERE id=?", (pid_t3,)).fetchone()
            targets_t3 = capture_mod.select_capture_targets(conn, row_t3)
            self.assertEqual(len(targets_t3), 2)
            self.assertEqual(targets_t3[1]["kind"], "topic")
            self.assertEqual(
                targets_t3[1]["url"], "https://www.okx.com/zh-hans/orbit/topic/T3"
            )

            # 非白名单媒体 / 不安全 URL 不作为新闻目标
            with temp_env() as (root3, cfg3, conn3):
                dbmod.upsert_material(
                    conn3, "news", "bad1",
                    title="random site",
                    url="https://example.com/news/bitcoin",
                    fetched_at="2026-12-25T09:00:00+08:00",
                )
                dbmod.upsert_material(
                    conn3, "news", "bad2",
                    title="private okx",
                    url="https://cointelegraph.com/account/secret",
                    fetched_at="2026-12-25T09:00:00+08:00",
                )
                pid3 = insert_post(conn3, final_text="BTC 新闻")
                row3 = conn3.execute("SELECT * FROM posts WHERE id=?", (pid3,)).fetchone()
                targets3 = capture_mod.select_capture_targets(conn3, row3)
                self.assertEqual(len(targets3), 1)
                self.assertEqual(targets3[0]["kind"], "chart")

            # 白名单媒体但与正文无关键词/币种命中 -> 不选为新闻目标
            with temp_env() as (root4, cfg4, conn4):
                dbmod.upsert_material(
                    conn4, "news", "unrelated",
                    title="Ethereum staking yield review",
                    url="https://cointelegraph.com/news/ethereum-staking-yield",
                    fetched_at="2026-12-25T09:00:00+08:00",
                )
                pid4 = insert_post(conn4, final_text="BTC 47,100 关键位复盘")
                row4 = conn4.execute("SELECT * FROM posts WHERE id=?", (pid4,)).fetchone()
                targets4 = capture_mod.select_capture_targets(conn4, row4)
                self.assertEqual(len(targets4), 1)
                self.assertEqual(targets4[0]["kind"], "chart")

    def test_is_blank_png_detects_white_black_and_rejects_content_or_non_png(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            white = write_png(root / "white.png", "white")
            black = write_png(root / "black.png", "black")
            near = write_png(root / "near.png", "near_white")
            content = write_png(root / "content.png", "pattern")
            jpg_like = root / "fake.jpg"
            jpg_like.write_bytes(b"\xff\xd8\xff\xe0" + b"0" * 100)
            self.assertTrue(capture_mod.is_blank_png(white))
            self.assertTrue(capture_mod.is_blank_png(black))
            self.assertTrue(capture_mod.is_blank_png(near))
            self.assertFalse(capture_mod.is_blank_png(content))
            self.assertFalse(capture_mod.is_blank_png(jpg_like))
            self.assertFalse(capture_mod.is_blank_png(root / "not_exist.png"))

    def test_capture_for_post_success_writes_paths_and_step(self):
        with temp_env() as (root, cfg, conn):
            dbmod.upsert_topic(conn, {
                "id": "T1",
                "title": "交易之声",
                "raw": {"shareUrl": "https://www.okx.com/zh-hans/orbit/topic/555"},
            })
            pid = insert_post(
                conn, post_date="2026-12-25", status="ready", has_images=1,
                final_text="BTC 47,100 关键位复盘", topic_id="T1", topic_title="交易之声",
            )
            calls = []

            def fake_runner(script, *, env=None, timeout=None, url=None, path=None, config=None):
                calls.append({
                    "script": script, "env": dict(env or {}), "url": url,
                    "path": path, "timeout": timeout,
                })
                write_png(path, "pattern")
                return {"ok": True}

            res = capture_mod.capture_for_post(conn, cfg, pid, runner=fake_runner)
            self.assertTrue(res["ok"], res)
            self.assertEqual(len(res["paths"]), 2)
            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[0]["env"].get("BH_OWNER"), "claude")
            self.assertEqual(calls[0]["env"].get("PYTHONIOENCODING"), "utf-8")
            self.assertIn("new_tab(", calls[0]["script"])
            self.assertIn("capture_screenshot(", calls[0]["script"])
            self.assertEqual(
                Path(res["paths"][0]).name, f"post_{pid}_1_chart.png"
            )
            self.assertEqual(
                Path(res["paths"][1]).name, f"post_{pid}_2_topic.png"
            )
            expected_rel_prefix = (
                Path(cfg.data_dir) / "captures" / "2026-12-25"
            ).relative_to(cfg.root_dir).as_posix()
            self.assertTrue(
                res["paths"][0].startswith(expected_rel_prefix + "/"), res["paths"][0]
            )
            self.assertFalse(Path(res["paths"][0]).is_absolute())
            self.assertTrue((Path(cfg.root_dir) / res["paths"][0]).is_file())

            row = conn.execute("SELECT * FROM posts WHERE id=?", (pid,)).fetchone()
            stored = json.loads(row["image_paths_json"])
            self.assertEqual(stored, res["paths"])
            step = conn.execute(
                "SELECT * FROM step_runs WHERE step_name='capture' AND post_id=? ORDER BY id DESC LIMIT 1",
                (pid,),
            ).fetchone()
            self.assertIsNotNone(step)
            self.assertEqual(step["status"], "ok")

    def test_capture_for_post_falls_back_to_alternate_url(self):
        with temp_env() as (root, cfg, conn):
            dbmod.upsert_topic(conn, {
                "id": "T1",
                "title": "交易之声",
                "raw": {"shareUrl": "https://www.okx.com/zh-hans/orbit/topic/666"},
            })
            pid = insert_post(
                conn, post_date="2026-12-25", status="ready", has_images=1,
                final_text="BTC 关键位", topic_id="T1", topic_title="交易之声",
            )
            urls = []

            def fake_runner(script, *, env=None, timeout=None, url=None, path=None, config=None):
                urls.append(url)
                if "tradingview.com" in str(url):
                    write_png(path, "white")  # 空白图 -> 应被检出并尝试备选
                else:
                    write_png(path, "pattern")
                return {"ok": True}

            res = capture_mod.capture_for_post(conn, cfg, pid, runner=fake_runner)
            self.assertTrue(res["ok"], res)
            self.assertEqual(len(res["paths"]), 2)
            self.assertEqual(urls[0], capture_mod.TV_BTC_URL)
            self.assertEqual(urls[1], capture_mod.CG_BTC_URL)
            self.assertEqual(urls[2], "https://www.okx.com/zh-hans/orbit/topic/666")
            self.assertTrue(res["warnings"])
            self.assertTrue(any("备选" in w or "coingecko" in w.lower() for w in res["warnings"]))

    def test_capture_for_post_all_fail_returns_ok_false_without_bad_paths(self):
        with temp_env() as (root, cfg, conn):
            dbmod.upsert_topic(conn, {
                "id": "T1",
                "title": "交易之声",
                "raw": {"shareUrl": "https://www.okx.com/zh-hans/orbit/topic/666"},
            })
            pid = insert_post(
                conn, post_date="2026-12-25", status="ready", has_images=1,
                final_text="BTC 关键位", image_paths_json=None,
                topic_id="T1", topic_title="交易之声",
            )

            def bad_runner(script, *, env=None, timeout=None, url=None, path=None, config=None):
                raise RuntimeError("mock harness failure")

            res = capture_mod.capture_for_post(conn, cfg, pid, runner=bad_runner)
            self.assertFalse(res["ok"])
            self.assertEqual(res["paths"], [])
            self.assertTrue(res["errors"])
            row = conn.execute("SELECT * FROM posts WHERE id=?", (pid,)).fetchone()
            self.assertIsNone(row["image_paths_json"])
            step = conn.execute(
                "SELECT * FROM step_runs WHERE step_name='capture' AND post_id=? ORDER BY id DESC LIMIT 1",
                (pid,),
            ).fetchone()
            self.assertIsNotNone(step)
            self.assertEqual(step["status"], "error")

    def test_capture_for_post_blank_and_undersized_images_rejected(self):
        with temp_env() as (root, cfg, conn):
            dbmod.upsert_topic(conn, {
                "id": "T1",
                "title": "交易之声",
                "raw": {"shareUrl": "https://www.okx.com/zh-hans/orbit/topic/666"},
            })
            pid = insert_post(
                conn, post_date="2026-12-25", status="ready", has_images=1,
                final_text="BTC 关键位", image_paths_json='["old/keep.png"]',
                topic_id="T1", topic_title="交易之声",
            )

            def tiny_blank_runner(script, *, env=None, timeout=None, url=None, path=None, config=None):
                write_png(path, "white", width=20, height=20)
                return {"ok": True}

            res = capture_mod.capture_for_post(conn, cfg, pid, runner=tiny_blank_runner)
            self.assertFalse(res["ok"])
            self.assertEqual(res["paths"], [])
            row = conn.execute("SELECT * FROM posts WHERE id=?", (pid,)).fetchone()
            # 失败时不动原有 image_paths_json
            self.assertEqual(row["image_paths_json"], '["old/keep.png"]')

    def test_capture_for_post_chrome_unavailable(self):
        with temp_env() as (root, cfg, conn):
            dbmod.upsert_topic(conn, {
                "id": "T1",
                "title": "交易之声",
                "raw": {"shareUrl": "https://www.okx.com/zh-hans/orbit/topic/666"},
            })
            pid = insert_post(
                conn, post_date="2026-12-25", status="ready", has_images=1,
                final_text="BTC 关键位", topic_id="T1", topic_title="交易之声",
            )
            called = []

            def fake_runner(script, *, env=None, timeout=None, url=None, path=None, config=None):
                called.append(url)
                write_png(path, "pattern")
                return {"ok": True}

            res = capture_mod.capture_for_post(
                conn, cfg, pid, runner=fake_runner, chrome_checker=lambda c: False
            )
            self.assertFalse(res["ok"])
            self.assertEqual(called, [])
            self.assertTrue(any("CDP" in e for e in res["errors"]))

    def test_capture_for_post_keep_chrome_and_stopper(self):
        with temp_env() as (root, cfg, conn):
            dbmod.upsert_topic(conn, {
                "id": "T1",
                "title": "交易之声",
                "raw": {"shareUrl": "https://www.okx.com/zh-hans/orbit/topic/666"},
            })
            pid = insert_post(
                conn, post_date="2026-12-25", status="ready", has_images=1,
                final_text="BTC 关键位", topic_id="T1", topic_title="交易之声",
            )
            stopped = []

            def fake_runner(script, *, env=None, timeout=None, url=None, path=None, config=None):
                write_png(path, "pattern")
                return {"ok": True}

            def fake_checker(cfg_):
                return True

            res = capture_mod.capture_for_post(
                conn, cfg, pid, runner=fake_runner,
                chrome_checker=fake_checker, chrome_stopper=lambda c: stopped.append(1),
                keep_chrome=True,
            )
            self.assertTrue(res["ok"])
            self.assertEqual(stopped, [])

            pid2 = insert_post(
                conn, post_date="2026-12-25", status="ready", has_images=1,
                final_text="BTC 关键位", topic_id="T1", topic_title="交易之声",
            )
            res2 = capture_mod.capture_for_post(
                conn, cfg, pid2, runner=fake_runner,
                chrome_checker=fake_checker, chrome_stopper=lambda c: stopped.append(1),
            )
            self.assertTrue(res2["ok"])
            self.assertEqual(stopped, [1])

    def test_capture_for_post_requires_two_images(self):
        # 只有 1 个可用目标（无话题/无匹配新闻）：直接失败，不启动 Chrome、不写库
        with temp_env() as (root, cfg, conn):
            pid = insert_post(
                conn, post_date="2026-12-25", status="ready", has_images=1,
                final_text="BTC 关键位", image_paths_json=None,
            )
            called = []

            def fake_runner(script, *, env=None, timeout=None, url=None, path=None, config=None):
                called.append(url)
                write_png(path, "pattern")
                return {"ok": True}

            res = capture_mod.capture_for_post(conn, cfg, pid, runner=fake_runner)
            self.assertFalse(res["ok"])
            self.assertEqual(res["paths"], [])
            self.assertEqual(called, [])
            self.assertTrue(any("至少需要 2 张" in e for e in res["errors"]))
            row = conn.execute("SELECT * FROM posts WHERE id=?", (pid,)).fetchone()
            self.assertIsNone(row["image_paths_json"])

        # 2 个目标只截到 1 张：同样失败，不写 image_paths_json
        with temp_env() as (root, cfg, conn):
            dbmod.upsert_topic(conn, {
                "id": "T1",
                "title": "交易之声",
                "raw": {"shareUrl": "https://www.okx.com/zh-hans/orbit/topic/666"},
            })
            pid = insert_post(
                conn, post_date="2026-12-25", status="ready", has_images=1,
                final_text="BTC 关键位", image_paths_json=None,
                topic_id="T1", topic_title="交易之声",
            )

            def half_runner(script, *, env=None, timeout=None, url=None, path=None, config=None):
                if "tradingview.com" in str(url):
                    write_png(path, "pattern")
                else:
                    write_png(path, "white")  # 话题页截成空白 -> 第二张失败
                return {"ok": True}

            res = capture_mod.capture_for_post(conn, cfg, pid, runner=half_runner)
            self.assertFalse(res["ok"])
            self.assertEqual(res["paths"], [])
            self.assertTrue(any("至少需要 2 张" in e for e in res["errors"]))
            row = conn.execute("SELECT * FROM posts WHERE id=?", (pid,)).fetchone()
            self.assertIsNone(row["image_paths_json"])
            step = conn.execute(
                "SELECT * FROM step_runs WHERE step_name='capture' AND post_id=? ORDER BY id DESC LIMIT 1",
                (pid,),
            ).fetchone()
            self.assertIsNotNone(step)
            self.assertEqual(step["status"], "error")

    def test_capture_for_post_uses_injected_now(self):
        with temp_env() as (root, cfg, conn):
            dbmod.upsert_topic(conn, {
                "id": "T1",
                "title": "交易之声",
                "raw": {"shareUrl": "https://www.okx.com/zh-hans/orbit/topic/666"},
            })
            pid = insert_post(
                conn, post_date="2026-12-25", status="ready", has_images=1,
                final_text="BTC 关键位", topic_id="T1", topic_title="交易之声",
                updated_at="2026-12-25T07:00:00+08:00",
            )

            def fake_runner(script, *, env=None, timeout=None, url=None, path=None, config=None):
                write_png(path, "pattern")
                return {"ok": True}

            injected = "2026-12-25T08:30:00+08:00"
            res = capture_mod.capture_for_post(
                conn, cfg, pid, runner=fake_runner, now=injected
            )
            self.assertTrue(res["ok"], res)
            step = conn.execute(
                "SELECT * FROM step_runs WHERE step_name='capture' AND post_id=? ORDER BY id DESC LIMIT 1",
                (pid,),
            ).fetchone()
            self.assertEqual(step["started_at"], injected)
            self.assertEqual(step["finished_at"], injected)
            row = conn.execute("SELECT * FROM posts WHERE id=?", (pid,)).fetchone()
            self.assertEqual(row["updated_at"], injected)


# ---------------------------------------------------------------------------
# 3. scheduler：到期 ready 帖先截图，失败阻止发布
# ---------------------------------------------------------------------------

class TestSchedulerCaptureGate(unittest.TestCase):
    MORNING = "2026-12-25T10:00:00+08:00"

    def _steps(self, calls, task):
        def fn(conn, config, **ctx):
            calls.append({"task": task, "post_id": ctx.get("post_id")})
            if task == "publish":
                return {"status": "published", "post_id": ctx.get("post_id")}
            return {"status": "ok", "task": task, "post_id": ctx.get("post_id")}
        return fn

    def _all_steps(self, calls):
        return {
            task: self._steps(calls, task)
            for task in ("health", "collect", "metrics", "plan", "prepare", "publish", "replies", "digest")
        }

    def _seed_last_runs_now(self, conn, now_s):
        for task in ("health", "collect", "metrics", "plan", "replies", "digest"):
            dbmod.set_setting(conn, f"last_run_{task}", now_s)

    def test_tick_captures_before_publish_for_ready_post_missing_images(self):
        with temp_env() as (root, cfg, conn):
            self._seed_last_runs_now(conn, self.MORNING)
            pid = insert_post(
                conn, post_date="2026-12-25", status="ready",
                target_at="2026-12-25T09:55:00+08:00",
                has_images=1, image_paths_json=None,
                final_text="BTC 到期帖",
            )
            calls = []
            steps = self._all_steps(calls)
            cap_calls = []
            cap_ctx = []

            def fake_capture(conn_, config_, post_id, **ctx):
                cap_calls.append(post_id)
                cap_ctx.append(ctx)
                paths = [
                    "data/captures/2026-12-25/a.png",
                    "data/captures/2026-12-25/b.png",
                ]
                conn_.execute(
                    "UPDATE posts SET image_paths_json=? WHERE id=?",
                    (json.dumps(paths), post_id),
                )
                conn_.commit()
                return {
                    "ok": True, "post_id": post_id, "status": "ok",
                    "paths": paths, "errors": [], "warnings": [],
                    "targets": [],
                }

            res = scheduler_mod.tick(
                conn, cfg, now=self.MORNING, llm=object(),
                steps=steps, capture_fn=fake_capture,
            )
            self.assertEqual(cap_calls, [pid])
            self.assertTrue(cap_ctx[0].get("keep_chrome"))
            pub_calls = [c for c in calls if c["task"] == "publish"]
            self.assertEqual([c["post_id"] for c in pub_calls], [pid])
            self.assertLess(res["executed"].index("capture"), res["executed"].index("publish"))
            self.assertTrue(res["results"]["capture"]["ok"])
            self.assertEqual(res["results"]["publish"]["status"], "published")

    def test_tick_skips_publish_and_alerts_when_capture_fails(self):
        with temp_env() as (root, cfg, conn):
            self._seed_last_runs_now(conn, self.MORNING)
            pid = insert_post(
                conn, post_date="2026-12-25", status="ready",
                target_at="2026-12-25T09:55:00+08:00",
                has_images=1, image_paths_json="",
                final_text="BTC 到期帖",
            )
            calls = []
            steps = self._all_steps(calls)

            def bad_capture(conn_, config_, post_id, **ctx):
                return {
                    "ok": False, "post_id": post_id, "status": "error",
                    "paths": [], "errors": ["mock 截图失败"], "warnings": [],
                    "targets": [],
                }

            res = scheduler_mod.tick(
                conn, cfg, now=self.MORNING, llm=object(),
                steps=steps, capture_fn=bad_capture,
            )
            pub_calls = [c for c in calls if c["task"] == "publish"]
            self.assertEqual(pub_calls, [])
            self.assertIn("capture", res["executed"])
            self.assertNotIn("publish", res["executed"])
            self.assertEqual(res["status"], "warn")
            self.assertTrue(any("capture" in e for e in res["errors"]))
            # 告警写入 alerts
            alert = conn.execute(
                "SELECT * FROM alerts WHERE dedupe_key = ? ORDER BY id DESC LIMIT 1",
                (f"capture_failed:{pid}",),
            ).fetchone()
            self.assertIsNotNone(alert)
            self.assertIn("自动截图失败", alert["title"])
            # 帖子仍保持 ready，未发布
            row = conn.execute("SELECT * FROM posts WHERE id=?", (pid,)).fetchone()
            self.assertEqual(row["status"], "ready")

    def test_tick_skips_publish_when_capture_only_one_image(self):
        with temp_env() as (root, cfg, conn):
            self._seed_last_runs_now(conn, self.MORNING)
            pid = insert_post(
                conn, post_date="2026-12-25", status="ready",
                target_at="2026-12-25T09:55:00+08:00",
                has_images=1, image_paths_json=None,
                final_text="BTC 到期帖",
            )
            calls = []
            steps = self._all_steps(calls)

            def one_image_capture(conn_, config_, post_id, **ctx):
                return {
                    "ok": True, "post_id": post_id, "status": "ok",
                    "paths": ["data/captures/2026-12-25/only.png"],
                    "errors": [], "warnings": [], "targets": [],
                }

            res = scheduler_mod.tick(
                conn, cfg, now=self.MORNING, llm=object(),
                steps=steps, capture_fn=one_image_capture,
            )
            pub_calls = [c for c in calls if c["task"] == "publish"]
            self.assertEqual(pub_calls, [])
            self.assertIn("capture", res["executed"])
            self.assertNotIn("publish", res["executed"])
            self.assertFalse(res["results"]["capture"]["ok"])
            self.assertEqual(res["status"], "warn")
            alert = conn.execute(
                "SELECT * FROM alerts WHERE dedupe_key = ? ORDER BY id DESC LIMIT 1",
                (f"capture_failed:{pid}",),
            ).fetchone()
            self.assertIsNotNone(alert)
            self.assertIn("至少需要 2 张", alert["body"])
            row = conn.execute("SELECT * FROM posts WHERE id=?", (pid,)).fetchone()
            self.assertEqual(row["status"], "ready")

    def test_tick_multi_publish_blocked_reports_warn(self):
        with temp_env() as (root, cfg, conn):
            self._seed_last_runs_now(conn, self.MORNING)
            pid1 = insert_post(
                conn, post_date="2026-12-25", status="ready",
                target_at="2026-12-25T09:55:00+08:00",
                has_images=0, final_text="第一篇",
            )
            pid2 = insert_post(
                conn, post_date="2026-12-25", status="ready",
                target_at="2026-12-25T09:56:00+08:00",
                has_images=0, final_text="第二篇",
            )
            calls = []
            steps = self._all_steps(calls)

            def blocked_publish(conn_, config_, **ctx):
                calls.append({"task": "publish", "post_id": ctx.get("post_id")})
                return {
                    "status": "blocked",
                    "post_id": ctx.get("post_id"),
                    "reason": "publish_mode",
                }

            steps["publish"] = blocked_publish
            res = scheduler_mod.tick(
                conn, cfg, now=self.MORNING, llm=object(), steps=steps,
            )
            pub_calls = [c for c in calls if c["task"] == "publish"]
            self.assertEqual(sorted(c["post_id"] for c in pub_calls), sorted([pid1, pid2]))
            self.assertEqual(res["results"]["publish"]["blocked"], 2)
            self.assertEqual(res["results"]["publish"]["status"], "warn")

    def test_tick_no_capture_when_images_exist_or_flag_off(self):
        with temp_env() as (root, cfg, conn):
            self._seed_last_runs_now(conn, self.MORNING)
            pid = insert_post(
                conn, post_date="2026-12-25", status="ready",
                target_at="2026-12-25T09:55:00+08:00",
                has_images=1, image_paths_json='["/tmp/a.png"]',
                final_text="已有图帖子",
            )
            calls = []
            cap_calls = []

            def fake_capture(conn_, config_, post_id, **ctx):
                cap_calls.append(post_id)
                return {"ok": True, "paths": ["/tmp/cap.png"]}

            res = scheduler_mod.tick(
                conn, cfg, now=self.MORNING, llm=object(),
                steps=self._all_steps(calls), capture_fn=fake_capture,
            )
            self.assertEqual(cap_calls, [])
            self.assertNotIn("capture", res["executed"])
            pub_calls = [c for c in calls if c["task"] == "publish"]
            self.assertEqual([c["post_id"] for c in pub_calls], [pid])

        with temp_env(env={"OKX_CAPTURE_ENABLED": "0"}) as (root, cfg, conn):
            self._seed_last_runs_now(conn, self.MORNING)
            pid = insert_post(
                conn, post_date="2026-12-25", status="ready",
                target_at="2026-12-25T09:55:00+08:00",
                has_images=1, image_paths_json=None,
                final_text="关闭截图帖子",
            )
            calls = []
            cap_calls = []

            def fake_capture2(conn_, config_, post_id, **ctx):
                cap_calls.append(post_id)
                return {"ok": True, "paths": ["/tmp/cap.png"]}

            res = scheduler_mod.tick(
                conn, cfg, now=self.MORNING, llm=object(),
                steps=self._all_steps(calls), capture_fn=fake_capture2,
            )
            self.assertEqual(cap_calls, [])
            pub_calls = [c for c in calls if c["task"] == "publish"]
            self.assertEqual([c["post_id"] for c in pub_calls], [pid])


# ---------------------------------------------------------------------------
# 4. tg-find-chat
# ---------------------------------------------------------------------------

class TestTgFindChat(unittest.TestCase):
    TOKEN = "123456:SUPER_SECRET_BOT_TOKEN_ABC"

    def _updates(self):
        return [
            {
                "update_id": 1,
                "message": {
                    "message_id": 10,
                    "chat": {"id": 111222333, "username": "alice", "first_name": "Alice"},
                    "text": "hello bot",
                },
            },
            {
                "update_id": 2,
                "message": {
                    "message_id": 11,
                    "chat": {"id": 444555666, "username": "", "first_name": "Bob"},
                    "text": "status",
                },
            },
            {
                "update_id": 3,
                "message": {
                    "message_id": 12,
                    "chat": {"id": 111222333, "username": "alice", "first_name": "Alice"},
                    "text": "ping " + self.TOKEN,
                },
            },
        ]

    def test_tg_find_chat_prints_chat_ids_and_masks_token(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = make_config(
                Path(td),
                {"TG_BOT_TOKEN": self.TOKEN, "TG_CHAT_ID": "", "TG_PROXY": "direct"},
            )
            updates = self._updates()
            token_value = self.TOKEN

            class FakeClient:
                token = token_value

                def get_updates(self, offset=None, timeout=25):
                    return updates

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli_mod.cmd_tg_find_chat(cfg, client=FakeClient())
            out = buf.getvalue()
            self.assertEqual(rc, 0)
            self.assertIn("chat_id=111222333", out)
            self.assertIn("chat_id=444555666", out)
            self.assertIn("@alice", out)
            self.assertIn("Alice", out)
            self.assertIn("Bob", out)
            self.assertNotIn(self.TOKEN, out)
            self.assertNotIn("SUPER_SECRET_BOT_TOKEN_ABC", out)

    def test_tg_find_chat_without_chat_id_uses_token_only(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = make_config(
                Path(td),
                {"TG_BOT_TOKEN": self.TOKEN, "TG_CHAT_ID": "", "TG_PROXY": "direct"},
            )
            updates = self._updates()[:1]
            token_value = self.TOKEN

            class FakeClient:
                token = token_value
                called_timeout = None

                def get_updates(self, offset=None, timeout=25):
                    FakeClient.called_timeout = timeout
                    return updates

            buf = io.StringIO()
            with patch.object(
                cli_mod.notify_tg_mod.TelegramClient, "from_config",
                side_effect=lambda cfg_, **kw: FakeClient(),
            ):
                with contextlib.redirect_stdout(buf):
                    rc = cli_mod.cmd_tg_find_chat(cfg)
            out = buf.getvalue()
            self.assertEqual(rc, 0)
            self.assertEqual(FakeClient.called_timeout, 3)
            self.assertIn("chat_id=111222333", out)
            self.assertNotIn(self.TOKEN, out)

    def test_tg_find_chat_requires_token(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = make_config(Path(td), {"TG_BOT_TOKEN": "", "TG_CHAT_ID": ""})
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                rc = cli_mod.cmd_tg_find_chat(cfg)
            self.assertEqual(rc, 1)
            self.assertIn("TG_BOT_TOKEN", err.getvalue())

    def test_tg_find_chat_empty_updates(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = make_config(Path(td), {"TG_BOT_TOKEN": self.TOKEN, "TG_CHAT_ID": ""})
            token_value = self.TOKEN

            class EmptyClient:
                token = token_value

                def get_updates(self, offset=None, timeout=25):
                    return []

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli_mod.cmd_tg_find_chat(cfg, client=EmptyClient())
            self.assertEqual(rc, 0)
            self.assertIn("没有收到消息", buf.getvalue())
            self.assertNotIn(self.TOKEN, buf.getvalue())


# ---------------------------------------------------------------------------
# 5. 评论 AI 回复建议（/ai -> /accept / /cancel）
# ---------------------------------------------------------------------------

class _AiLLM:
    def __init__(self, output):
        self.output = output
        self.prompts = []

    def generate_json(self, prompt, system="", effort=None, timeout=None, max_repairs=2):
        self.prompts.append({"prompt": prompt, "system": system})
        return self.output


class _FakeCommentRunner:
    def __init__(self, *, rc=0, stdout='{"ok": true}'):
        self.rc = rc
        self.stdout = stdout
        self.calls = []

    def __call__(self, cmd, cwd=None, env=None, timeout=None):
        self.calls.append([str(c) for c in cmd])
        return SimpleNamespace(returncode=self.rc, stdout=self.stdout, stderr="")


class TestAiCommentReplyApproval(unittest.TestCase):
    def _seed_post_comment(self, conn, suffix="1", text="止损位是不是写错了？"):
        pid = insert_post(
            conn, post_date="2026-12-25", status="published",
            content_id=f"C-AI-{suffix}", final_text="模拟帖子正文：BTC 47,000 附近，我空仓等回踩。",
            topic_title="模拟话题",
        )
        cur = conn.execute(
            "INSERT INTO comments(content_id, comment_id, author_name, text, comment_time, "
            "classification, action, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (f"C-AI-{suffix}", f"CMT-{suffix}", "读者甲", text, "2026-12-25T10:00:00+08:00",
             "correction", "needs_human", "2026-12-25T10:01:00+08:00", "2026-12-25T10:01:00+08:00"),
        )
        conn.commit()
        return pid, int(cur.lastrowid)

    def test_ai_suggest_then_accept_sends_only_after_confirm(self):
        with temp_env() as (root, cfg, conn):
            _pid, row_id = self._seed_post_comment(conn, "1")
            llm = _AiLLM({
                "analysis": "读者指出止损位可能有误，先核对原文数字，语气诚恳。",
                "reply": "谢谢提醒，这个止损位我回头核对一下原文，确认后更新。",
            })
            out = tg_bot_mod._route_message(conn, cfg, "/ai CMT-1", llm=llm)
            self.assertIn("AI 分析：读者指出止损位可能有误", out)
            self.assertIn(
                "将要回复 读者甲，内容为：谢谢提醒，这个止损位我回头核对一下原文，确认后更新。", out
            )
            self.assertIn("请点击下方按钮", out)
            kb = out.reply_markup["inline_keyboard"]
            self.assertEqual([b["text"] for b in kb[0]], ["✅ 确认发送", "❌ 取消"])
            self.assertEqual(kb[0][0]["callback_data"], f"cfm:accept:{row_id}")
            self.assertEqual(kb[0][1]["callback_data"], f"cfm:cancel:{row_id}")
            # 提示词里带上了帖子正文、评论与分类
            prompt = llm.prompts[0]["prompt"]
            self.assertIn("模拟帖子正文", prompt)
            self.assertIn("止损位是不是写错了", prompt)
            self.assertIn("correction", prompt)
            # 还没发送，只是保存了 pending + 草稿
            pending = json.loads(dbmod.get_setting(conn, "tg_pending_reply"))
            self.assertEqual(pending["comment_id"], "CMT-1")
            self.assertEqual(pending["reply"], "谢谢提醒，这个止损位我回头核对一下原文，确认后更新。")
            row = conn.execute("SELECT * FROM comments WHERE id=?", (row_id,)).fetchone()
            self.assertEqual(row["reply_status"], "draft")
            self.assertEqual(row["action"], "needs_human")

            runner = _FakeCommentRunner()
            out2 = tg_bot_mod._route_message(conn, cfg, "/accept", runner=runner)
            self.assertIn("✅ 已回复 读者甲", out2)
            self.assertEqual(dbmod.get_setting(conn, "tg_pending_reply"), "")
            row = conn.execute("SELECT * FROM comments WHERE id=?", (row_id,)).fetchone()
            self.assertEqual(row["action"], "replied")
            self.assertEqual(row["reply_status"], "sent")
            self.assertEqual(row["reply_text"], "谢谢提醒，这个止损位我回头核对一下原文，确认后更新。")
            self.assertEqual(len(runner.calls), 1)
            cmd = runner.calls[0]
            self.assertIn("comment", cmd)
            self.assertIn("C-AI-1", cmd)
            self.assertIn("--reply-to", cmd)
            self.assertIn("CMT-1", cmd)
            self.assertIn("--yes", cmd)

            # 已回复的评论不再允许重新生成
            out3 = tg_bot_mod._route_message(conn, cfg, "/ai CMT-1", llm=llm)
            self.assertIn("已回复过", out3)

    def test_ai_cancel_and_accept_without_pending(self):
        with temp_env() as (root, cfg, conn):
            _pid, row_id = self._seed_post_comment(conn, "2")
            out0 = tg_bot_mod._route_message(conn, cfg, "/accept")
            self.assertIn("当前没有待确认的回复", out0)
            llm = _AiLLM({"analysis": "正常讨论", "reply": "谢谢认同。"})
            out = tg_bot_mod._route_message(conn, cfg, "/ai CMT-2", llm=llm)
            self.assertIn("将要回复 读者甲，内容为：谢谢认同。", out)
            out2 = tg_bot_mod._route_message(conn, cfg, "/cancel")
            self.assertIn("已取消", out2)
            self.assertEqual(dbmod.get_setting(conn, "tg_pending_reply"), "")
            row = conn.execute("SELECT * FROM comments WHERE id=?", (row_id,)).fetchone()
            self.assertNotEqual(row["action"], "replied")

    def test_ai_accept_failure_keeps_pending(self):
        with temp_env() as (root, cfg, conn):
            _pid, row_id = self._seed_post_comment(conn, "3")
            llm = _AiLLM({"analysis": "纠错", "reply": "我再核对一下数据。"})
            tg_bot_mod._route_message(conn, cfg, "/ai CMT-3", llm=llm)
            runner = _FakeCommentRunner(rc=1, stdout="error happened")
            out = tg_bot_mod._route_message(conn, cfg, "/accept", runner=runner)
            self.assertIn("❌ 回复发送失败", out)
            self.assertTrue(dbmod.get_setting(conn, "tg_pending_reply"))
            row = conn.execute("SELECT * FROM comments WHERE id=?", (row_id,)).fetchone()
            self.assertEqual(row["reply_status"], "failed")
            self.assertNotEqual(row["action"], "replied")

    def test_ai_on_pending_reply_comment_moves_to_manual_confirm(self):
        with temp_env() as (root, cfg, conn):
            _pid, row_id = self._seed_post_comment(conn, "5")
            conn.execute(
                "UPDATE comments SET action='pending_reply', reply_status='queued', "
                "planned_reply_at='2026-12-25T10:30:00+08:00', reply_text='旧的自动回复' WHERE id=?",
                (row_id,),
            )
            conn.commit()
            llm = _AiLLM({"analysis": "正常讨论", "reply": "新的 AI 回复建议。"})
            out = tg_bot_mod._route_message(conn, cfg, "/ai CMT-5", llm=llm)
            self.assertIn("将要回复 读者甲，内容为：新的 AI 回复建议。", out)
            row = conn.execute("SELECT * FROM comments WHERE id=?", (row_id,)).fetchone()
            self.assertEqual(row["action"], "needs_human")
            self.assertIsNone(row["planned_reply_at"])
            self.assertEqual(row["reply_status"], "draft")
            self.assertEqual(row["reply_text"], "新的 AI 回复建议。")

    def test_ai_without_llm_and_comments_hint(self):
        with temp_env() as (root, cfg, conn):
            _pid, _rid = self._seed_post_comment(conn, "4")
            out = tg_bot_mod._route_message(conn, cfg, "/ai CMT-4")
            self.assertIn("未启用 LLM", out)
            self.assertIn("/ai", tg_bot_mod._build_comments_text(conn))


class TestCommentSyncSchedule(unittest.TestCase):
    def test_pick_due_comment_sync_label_schedule_and_cutoff(self):
        pub = "2026-12-25T09:00:00+08:00"
        pick = metrics_mod.pick_due_comment_sync_label
        self.assertIsNone(pick(pub, "2026-12-25T09:09:00+08:00", []))
        self.assertEqual(pick(pub, "2026-12-25T09:10:00+08:00", []), "10m")
        self.assertIsNone(pick(pub, "2026-12-25T09:19:00+08:00", ["10m"]))
        self.assertEqual(pick(pub, "2026-12-25T09:20:00+08:00", ["10m"]), "20m")
        self.assertEqual(pick(pub, "2026-12-25T10:00:00+08:00", ["10m", "20m"]), "1h")
        self.assertEqual(pick(pub, "2026-12-25T11:00:00+08:00", ["10m", "20m", "1h"]), "2h")
        self.assertEqual(pick(pub, "2026-12-25T14:00:00+08:00", ["10m", "20m", "1h", "2h"]), "5h")
        self.assertEqual(pick(pub, "2026-12-25T17:00:00+08:00", ["10m", "20m", "1h", "2h", "5h"]), "8h")
        self.assertEqual(
            pick(pub, "2026-12-26T09:00:00+08:00", ["10m", "20m", "1h", "2h", "5h", "8h"]), "24h"
        )
        # 24h 档后留 1 小时宽限（2 分钟 tick 抖动不错过）；超过 25h 后不再抓评论
        self.assertEqual(
            pick(pub, "2026-12-26T09:30:00+08:00", ["10m", "20m", "1h", "2h", "5h", "8h"]), "24h"
        )
        self.assertIsNone(pick(pub, "2026-12-26T10:01:00+08:00", ["10m", "20m", "1h", "2h", "5h", "8h"]))
        self.assertIsNone(
            pick(pub, "2026-12-27T09:00:00+08:00", ["10m", "20m", "1h", "2h", "5h", "8h", "24h"])
        )

    def test_run_comment_sync_labels_and_no_rescan(self):
        with temp_env() as (root, cfg, conn):
            insert_post(
                conn, post_date="2026-12-25", status="published",
                actual_at="2026-12-25T09:00:00+08:00", content_id="CS1",
                final_text="帖子正文",
            )
            calls = []

            class FakeApi:
                def comments(self, content_id, **kwargs):
                    calls.append(content_id)
                    return {
                        "commentList": [
                            {"commentId": "cmt1", "userName": "甲", "comment": "写得好"},
                        ],
                        "nextCursor": None,
                    }

            api = FakeApi()
            r1 = metrics_mod.run_comment_sync(
                conn, cfg, api_client=api, now="2026-12-25T09:11:00+08:00"
            )
            self.assertEqual(r1["status"], "ok")
            self.assertEqual(r1["synced"], 1)
            self.assertEqual(r1["labels"], {"10m": 1})
            self.assertEqual(r1["comments_added"], 1)
            self.assertEqual(calls, ["CS1"])
            # 同一档位不重复抓
            r2 = metrics_mod.run_comment_sync(
                conn, cfg, api_client=api, now="2026-12-25T09:12:00+08:00"
            )
            self.assertEqual(r2["synced"], 0)
            self.assertEqual(calls, ["CS1"])
            # 到 20m 档再抓一次
            r3 = metrics_mod.run_comment_sync(
                conn, cfg, api_client=api, now="2026-12-25T09:21:00+08:00"
            )
            self.assertEqual(r3["synced"], 1)
            self.assertEqual(r3["labels"], {"20m": 1})
            self.assertEqual(dbmod.get_comment_sync_labels(conn, "CS1"), ["10m", "20m"])
            # 超过 24h 不再抓
            r4 = metrics_mod.run_comment_sync(
                conn, cfg, api_client=api, now="2026-12-27T10:00:00+08:00"
            )
            self.assertEqual(r4["synced"], 0)
            self.assertEqual(len(calls), 2)
            # metrics 默认不抓评论时不会影响评论同步档位（保持 20m 后续仍有 1h 档）
            self.assertEqual(
                metrics_mod.pick_due_comment_sync_label(
                    "2026-12-25T09:00:00+08:00", "2026-12-25T10:00:00+08:00",
                    dbmod.get_comment_sync_labels(conn, "CS1"),
                ),
                "1h",
            )


class _BtnClient:
    def __init__(self, updates):
        self.token = "123:abc"
        self.updates = list(updates)
        self.sent = []
        self.answers = []

    def is_configured(self):
        return True

    def get_updates(self, offset=None, timeout=25):
        return list(self.updates)

    def send_message(self, text, chat_id=None, disable_notification=False, reply_markup=None):
        self.sent.append({"text": text, "chat_id": chat_id, "reply_markup": reply_markup})
        return {"message_id": 1}

    def answer_callback_query(self, callback_query_id, text=None, show_alert=False):
        self.answers.append(callback_query_id)
        self.answer_texts = getattr(self, "answer_texts", [])
        self.answer_texts.append(text)
        return True

    def edit_message_reply_markup(self, chat_id, message_id, reply_markup=None):
        self.edits = getattr(self, "edits", [])
        self.edits.append((chat_id, message_id))
        return True


class TestCommentBatchButtons(unittest.TestCase):
    CHAT = "456"

    def _seed(self, conn, suffix="1", author="读者甲", text="写得不错，支持一下", cls="normal"):
        pid = insert_post(
            conn, post_date="2026-12-25", status="published", content_id=f"CB-{suffix}",
            final_text="帖子正文：BTC 47,000 附近震荡。", summary="BTC 盘面",
        )
        cur = conn.execute(
            "INSERT INTO comments(content_id, comment_id, author_name, text, comment_time, "
            "classification, action, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (f"CB-{suffix}", f"CMTB-{suffix}", author, text, "2026-12-25T10:00:00+08:00",
             cls, "needs_human", "2026-12-25T10:01:00+08:00", "2026-12-25T10:01:00+08:00"),
        )
        conn.commit()
        return pid, int(cur.lastrowid)

    def test_build_notification_blocks_and_buttons(self):
        with temp_env() as (root, cfg, conn):
            _p1, id1 = self._seed(conn, "1", "读者甲", "止损位写错了", "correction")
            _p2, id2 = self._seed(conn, "2", "读者乙", "写得挺实在", "normal")
            text, markup = replies_mod.build_comment_notification(conn, [id1, id2])
            self.assertIn("新评论（2 条）", text)
            self.assertIn("① 读者甲", text)
            self.assertIn("correction", text)
            self.assertIn("② 读者乙", text)
            self.assertIn("normal", text)
            self.assertIn("CMTB-1", text)
            self.assertIn("帖子 #", text)
            kb = markup["inline_keyboard"]
            self.assertEqual(len(kb), 2)
            self.assertEqual(len(kb[0]), 3)
            self.assertEqual(kb[0][0]["callback_data"], f"cmt:ai:{id1}")
            self.assertEqual(kb[0][1]["callback_data"], f"cmt:ignore:{id1}")
            self.assertEqual(kb[0][2]["callback_data"], f"cmt:reply:{id1}")
            self.assertEqual(kb[1][0]["callback_data"], f"cmt:ai:{id2}")
            # 未配置 TG 时安全跳过
            r = replies_mod.send_comment_notifications(conn, cfg, [id1, id2])
            self.assertEqual(r["status"], "skipped")

    def test_confirm_buttons_accept_and_cancel_work_without_typing_commands(self):
        with temp_env(env={"TG_BOT_TOKEN": "123:abc", "TG_CHAT_ID": "456"}) as (root, cfg, conn):
            _p1, rid1 = self._seed(conn, "1")
            _p2, rid2 = self._seed(conn, "2")
            llm = _AiLLM({"analysis": "正常回应。", "reply": "谢谢支持，一起关注后续变化。"})
            # 点「AI回复」→ 收到的确认消息本身要带「确认发送/取消」按钮
            c1 = _BtnClient([{
                "update_id": 8101,
                "callback_query": {"id": "cb-ai1", "data": f"cmt:ai:{rid1}",
                                   "message": {"message_id": 30, "chat": {"id": self.CHAT}}},
            }])
            tg_bot_mod.run_once(conn, cfg, client=c1, llm=llm)
            confirm = c1.sent[0]
            self.assertIn("将要回复 读者甲，内容为：谢谢支持，一起关注后续变化。", confirm["text"])
            kb = confirm["reply_markup"]["inline_keyboard"]
            self.assertEqual(kb[0][0]["callback_data"], f"cfm:accept:{rid1}")
            self.assertEqual(kb[0][1]["callback_data"], f"cfm:cancel:{rid1}")

            # 点「确认发送」按钮 → 真正回复（假 runner），并移除原消息按钮
            runner = _FakeCommentRunner()
            c2 = _BtnClient([{
                "update_id": 8102,
                "callback_query": {"id": "cb-ok", "data": f"cfm:accept:{rid1}",
                                   "message": {"message_id": 30, "chat": {"id": self.CHAT}}},
            }])
            tg_bot_mod.run_once(conn, cfg, client=c2, llm=llm, runner=runner)
            self.assertIn("✅ 已回复 读者甲", c2.sent[0]["text"])
            self.assertEqual(len(runner.calls), 1)
            self.assertEqual(c2.edits, [(self.CHAT, 30)])
            self.assertEqual(dbmod.get_setting(conn, "tg_pending_reply"), "")

            # 另一条：AI回复 → 点「取消」按钮 → 不发送、清 pending、移除按钮
            c3 = _BtnClient([{
                "update_id": 8103,
                "callback_query": {"id": "cb-ai2", "data": f"cmt:ai:{rid2}",
                                   "message": {"message_id": 31, "chat": {"id": self.CHAT}}},
            }])
            tg_bot_mod.run_once(conn, cfg, client=c3, llm=llm)
            c4 = _BtnClient([{
                "update_id": 8104,
                "callback_query": {"id": "cb-cancel", "data": f"cfm:cancel:{rid2}",
                                   "message": {"message_id": 31, "chat": {"id": self.CHAT}}},
            }])
            tg_bot_mod.run_once(conn, cfg, client=c4, llm=llm, runner=runner)
            self.assertIn("已取消待发送回复", c4.sent[0]["text"])
            self.assertEqual(c4.edits, [(self.CHAT, 31)])
            self.assertEqual(dbmod.get_setting(conn, "tg_pending_reply"), "")
            self.assertEqual(len(runner.calls), 1)  # 取消不发送
            row2 = conn.execute("SELECT action, reply_status FROM comments WHERE id=?", (rid2,)).fetchone()
            self.assertNotEqual(row2["reply_status"], "sent")

    def test_confirm_send_timeout_reads_back_and_avoids_false_failure(self):
        """发送命令超时/回执异常时回读评论区：已发出→按成功入账（防重复）；确实没发→提示可放心重试。"""
        import subprocess

        def timeout_runner(cmd, cwd=None, env=None, timeout=None):
            raise subprocess.TimeoutExpired(cmd, timeout or 120)

        reply_text = "谢谢支持，一起关注后续变化。"

        class _PostedApi:
            def comments(self, content_id, size=20, cursor=None):
                return {"commentList": [{"commentId": "CMTB-1", "replies": {"replyList": [
                    {"commentId": "REPLY-1", "isAuthorSelf": "1", "comment": reply_text},
                ]}}]}

        class _EmptyApi:
            def comments(self, content_id, size=20, cursor=None):
                return {"commentList": [{"commentId": "CMTB-1", "replies": {"replyList": []}}]}

        class _BrokenApi:
            def comments(self, content_id, size=20, cursor=None):
                raise RuntimeError("回读接口不可用")

        def seed_pending(conn, rid):
            tg_bot_mod._set_pending_reply(conn, {
                "comment_row_id": rid, "comment_id": "CMTB-1", "content_id": "CB-1",
                "author": "读者甲", "analysis": "", "reply": reply_text,
            })

        # 1) 命令超时但回复其实已发出 → 判成功 + 清 pending，提示已回读确认
        with temp_env() as (root, cfg, conn):
            _pid, rid = self._seed(conn, "1")
            seed_pending(conn, rid)
            reply = tg_bot_mod._handle_callback_query(
                conn, cfg, f"cfm:accept:{rid}", runner=timeout_runner, api_client=_PostedApi(),
            )
            self.assertTrue(str(reply).startswith("✅"))
            self.assertIn("回读确认回复已经发出", str(reply))
            self.assertIn("REPLY-1", str(reply))
            row = conn.execute("SELECT action, reply_status FROM comments WHERE id=?", (rid,)).fetchone()
            self.assertEqual(row["action"], "replied")
            self.assertEqual(row["reply_status"], "sent")
            self.assertEqual(dbmod.get_setting(conn, "tg_pending_reply"), "")

        # 2) 超时且回读确认没有发出 → 记失败 + 保留 pending，提示可放心重试
        with temp_env() as (root, cfg, conn):
            _pid, rid = self._seed(conn, "1")
            seed_pending(conn, rid)
            reply = tg_bot_mod._handle_callback_query(
                conn, cfg, f"cfm:accept:{rid}", runner=timeout_runner, api_client=_EmptyApi(),
            )
            self.assertTrue(str(reply).startswith("❌"))
            self.assertIn("TimeoutExpired", str(reply))
            self.assertIn("已回读评论区确认还没发出", str(reply))
            row = conn.execute("SELECT reply_status FROM comments WHERE id=?", (rid,)).fetchone()
            self.assertEqual(row["reply_status"], "failed")
            self.assertIn("CMTB-1", dbmod.get_setting(conn, "tg_pending_reply") or "")

        # 3) 超时且回读接口也挂了 → 记失败但提醒先人工确认，别盲目重试
        with temp_env() as (root, cfg, conn):
            _pid, rid = self._seed(conn, "1")
            seed_pending(conn, rid)
            reply = tg_bot_mod._handle_callback_query(
                conn, cfg, f"cfm:accept:{rid}", runner=timeout_runner, api_client=_BrokenApi(),
            )
            self.assertTrue(str(reply).startswith("❌"))
            self.assertIn("回读核对失败", str(reply))
            row = conn.execute("SELECT reply_status FROM comments WHERE id=?", (rid,)).fetchone()
            self.assertEqual(row["reply_status"], "failed")

    def test_comments_command_has_buttons_and_menu_keyboard(self):
        with temp_env() as (root, cfg, conn):
            _p1, rid1 = self._seed(conn, "1")
            out = tg_bot_mod._route_message(conn, cfg, "/comments")
            self.assertIn("待人工处理的评论", out)
            kb = out.reply_markup["inline_keyboard"]
            self.assertEqual(len(kb), 1)
            self.assertEqual([b["text"].split()[1] for b in kb[0]], ["AI回复", "忽略", "评论"])
            self.assertEqual(kb[0][0]["callback_data"], f"cmt:ai:{rid1}")

            menu = tg_bot_mod._route_message(conn, cfg, "/menu")
            mk = menu.reply_markup["keyboard"]
            labels = [b["text"] for row in mk for b in row]
            for label in ("状态", "今日", "评论", "健康", "暂停", "恢复"):
                self.assertIn(label, labels)
            self.assertTrue(menu.reply_markup["is_persistent"])
            # 底部按钮发出的中文快捷词可路由
            self.assertIn("待人工处理的评论", tg_bot_mod._route_message(conn, cfg, "评论"))

    def test_manual_input_confirm_is_also_buttons(self):
        with temp_env(env={"TG_BOT_TOKEN": "123:abc", "TG_CHAT_ID": "456"}) as (root, cfg, conn):
            _p1, rid = self._seed(conn, "1")
            tg_bot_mod._route_message(conn, cfg, f"/ai CMTB-1", llm=_AiLLM({"analysis": "x", "reply": "y"}))
            dbmod.set_setting(conn, "tg_pending_reply", "")
            # 模拟点「评论」按钮后进入手动输入
            out0 = tg_bot_mod._handle_callback_query(conn, cfg, f"cmt:reply:{rid}")
            self.assertIn("请直接发送要回复 读者甲 的文字", out0)
            out = tg_bot_mod._route_message(conn, cfg, "我也在关注这个位置。")
            self.assertIn("将要回复 读者甲，内容为：我也在关注这个位置。", out)
            kb = out.reply_markup["inline_keyboard"]
            self.assertEqual(kb[0][0]["callback_data"], f"cfm:accept:{rid}")
            self.assertEqual(kb[0][1]["callback_data"], f"cfm:cancel:{rid}")
            # 手动输入状态下点底部「状态」按钮不会被误当回复文本
            out_status = tg_bot_mod._route_message(conn, cfg, "状态")
            self.assertIn("自动化状态", out_status)

    def test_duplicate_ai_clicks_do_not_regenerate_or_spam(self):
        """连点多次「AI回复」：只调用一次 LLM、只发一条建议消息，其余点击只回 toast 提示。"""
        with temp_env(env={"TG_BOT_TOKEN": "123:abc", "TG_CHAT_ID": "456"}) as (root, cfg, conn):
            _p1, rid = self._seed(conn, "1")
            llm = _AiLLM({"analysis": "正常回应。", "reply": "谢谢支持，一起关注后续变化。"})
            updates = []
            for i, cb_id in enumerate(("cb-ai-1", "cb-ai-2", "cb-ai-3")):
                updates.append({
                    "update_id": 9000 + i,
                    "callback_query": {"id": cb_id, "data": f"cmt:ai:{rid}",
                                       "message": {"message_id": 40, "chat": {"id": self.CHAT}}},
                })
            client = _BtnClient(updates)
            res = tg_bot_mod.run_once(conn, cfg, client=client, llm=llm)

            self.assertEqual(len(llm.prompts), 1)
            self.assertEqual(len(client.sent), 1)
            self.assertEqual(res["replies_sent"], 1)
            self.assertIn("将要回复 读者甲，内容为：谢谢支持，一起关注后续变化。", client.sent[0]["text"])
            # 三个回调都得到了回应：第一次提示“正在生成”，后两次提示已有待确认
            self.assertEqual(client.answers, ["cb-ai-1", "cb-ai-2", "cb-ai-3"])
            self.assertIn("正在生成", client.answer_texts[0] or "")
            for text in client.answer_texts[1:]:
                self.assertIn("待确认", text or "")

            # 待确认还在时再用 /ai 同一条评论：也不重复调用 LLM
            llm2 = _AiLLM({"analysis": "不应被调用", "reply": "不应被调用"})
            out2 = tg_bot_mod._route_message(conn, cfg, "/ai CMTB-1", llm=llm2)
            self.assertEqual(len(llm2.prompts), 0)
            self.assertIn("已有一条给 读者甲 的待确认 AI 回复", str(out2))

    def test_callback_ai_ignore_and_manual_input_flow(self):
        with temp_env(env={"TG_BOT_TOKEN": "123:abc", "TG_CHAT_ID": "456"}) as (root, cfg, conn):
            _p1, rid1 = self._seed(conn, "1")
            _p2, rid2 = self._seed(conn, "2", "读者乙", "加我微信带你稳赚", "spam")
            _p3, rid3 = self._seed(conn, "3", "读者丙", "你怎么看 ETH？", "normal")
            llm = _AiLLM({"analysis": "读者在交流，正常回应即可。", "reply": "谢谢支持，一起关注盘面变化。"})
            # 点击「AI回复」按钮
            c1 = _BtnClient([{
                "update_id": 8001,
                "callback_query": {"id": "cb-ai", "data": f"cmt:ai:{rid1}",
                                   "message": {"message_id": 10, "chat": {"id": self.CHAT}}},
            }])
            r1 = tg_bot_mod.run_once(conn, cfg, client=c1, llm=llm)
            self.assertEqual(r1["handled"], 1)
            self.assertEqual(c1.answers, ["cb-ai"])
            self.assertIn("将要回复 读者甲，内容为：谢谢支持，一起关注盘面变化。", c1.sent[0]["text"])
            self.assertTrue(dbmod.get_setting(conn, "tg_pending_reply"))

            # 点击「忽略」按钮
            c2 = _BtnClient([{
                "update_id": 8002,
                "callback_query": {"id": "cb-ign", "data": f"cmt:ignore:{rid2}",
                                   "message": {"message_id": 11, "chat": {"id": self.CHAT}}},
            }])
            tg_bot_mod.run_once(conn, cfg, client=c2, llm=llm)
            self.assertIn("已忽略评论", c2.sent[0]["text"])
            row2 = conn.execute("SELECT action FROM comments WHERE id=?", (rid2,)).fetchone()
            self.assertEqual(row2["action"], "ignored")

            # 点击「评论」按钮 → 下一条文字作为手动回复输入 → 先确认再 /accept
            c3 = _BtnClient([{
                "update_id": 8003,
                "callback_query": {"id": "cb-rep", "data": f"cmt:reply:{rid3}",
                                   "message": {"message_id": 12, "chat": {"id": self.CHAT}}},
            }])
            tg_bot_mod.run_once(conn, cfg, client=c3, llm=llm)
            self.assertIn("请直接发送要回复 读者丙 的文字", c3.sent[0]["text"])
            c4 = _BtnClient([{
                "update_id": 8004,
                "message": {"message_id": 13, "chat": {"id": self.CHAT}, "text": "ETH 我还在等 1,500 附近。"},
            }])
            tg_bot_mod.run_once(conn, cfg, client=c4, llm=llm)
            self.assertIn("将要回复 读者丙，内容为：ETH 我还在等 1,500 附近。", c4.sent[0]["text"])
            runner = _FakeCommentRunner()
            c5 = _BtnClient([{
                "update_id": 8005,
                "message": {"message_id": 14, "chat": {"id": self.CHAT}, "text": "/accept"},
            }])
            tg_bot_mod.run_once(conn, cfg, client=c5, llm=llm, runner=runner)
            self.assertIn("✅ 已回复 读者丙", c5.sent[0]["text"])
            row3 = conn.execute("SELECT action, reply_status FROM comments WHERE id=?", (rid3,)).fetchone()
            self.assertEqual(row3["action"], "replied")
            self.assertEqual(row3["reply_status"], "sent")
            self.assertEqual(len(runner.calls), 1)


class TestTodayViewButtonsAndFormatting(unittest.TestCase):
    def test_today_reply_has_view_buttons_and_post_detail(self):
        with temp_env() as (root, cfg, conn):
            now = datetime.now()
            today = now.strftime("%Y-%m-%d")
            # 目标时间用相对时间，保证任何时刻跑测试时 planned/ready 都还没过点
            future1 = (now + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%S+08:00")
            future2 = (now + timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%S+08:00")
            p1 = insert_post(
                conn, post_date=today, status="planned",
                target_at=future1, summary="第一篇计划 A < B & C",
            )
            p2 = insert_post(
                conn, post_date=today, status="ready",
                target_at=future2, summary="第二篇待发",
                final_text="这是第二篇完整正文。\n\n⚠️ 个人观点，不构成投资建议，盈亏自负。",
                has_images=1, image_paths_json='["a.png", "b.png"]',
            )
            p3 = insert_post(
                conn, post_date=today, status="published",
                actual_at=f"{today}T08:00:00+08:00", summary="第三篇已发",
                final_text="已发正文内容", content_id="C-PUB-1",
            )
            reply = tg_bot_mod._route_message(conn, cfg, "/today")
            self.assertEqual(getattr(reply, "parse_mode", None), "HTML")
            text = str(reply)
            self.assertIn(f"今日 {today}", text)
            self.assertIn("已排期（2）", text)
            self.assertIn("已发布（1）", text)
            # 每条都要带发帖时间 + 成功/失败结果，不能只有标题/摘要
            self.assertIn("⏳ 待发", text)
            self.assertIn("发帖时间：待发（计划", text)
            self.assertIn("✅ 成功", text)
            self.assertIn("发帖时间：08:00 已发出（成功）", text)
            self.assertIn("失败/未发出（0）", text)
            self.assertIn("第一篇计划 A &lt; B &amp; C", text)
            self.assertIn("第二篇待发", text)
            self.assertIn("第三篇已发", text)
            self.assertIn("contentId=C-PUB-1", text)
            self.assertIn("━━━━━━━━━━━━", text)
            kb = reply.reply_markup["inline_keyboard"]
            buttons = [b for row in kb for b in row]
            self.assertEqual(
                [b["text"] for b in buttons], ["查看正文 1", "查看正文 2", "查看正文 3"]
            )
            self.assertEqual(
                [b["callback_data"] for b in buttons],
                [f"post:view:{p1}", f"post:view:{p2}", f"post:view:{p3}"],
            )

            # 查看正文 1（planned，还没生成正文）
            d1 = tg_bot_mod._handle_callback_query(conn, cfg, f"post:view:{p1}")
            self.assertEqual(getattr(d1, "parse_mode", None), "HTML")
            self.assertIn(f"帖子 #{p1}", d1)
            self.assertIn("已排期", d1)
            self.assertIn("结果：⏳ 待发", d1)
            self.assertIn("正文尚未生成", d1)
            self.assertIn("第一篇计划 A &lt; B &amp; C", d1)
            back_btns = [b for row in d1.reply_markup["inline_keyboard"] for b in row]
            self.assertEqual(back_btns[0]["callback_data"], "today:show")

            # 查看正文 2（ready，有 final_text + 2 张图）
            d2 = str(tg_bot_mod._handle_callback_query(conn, cfg, f"post:view:{p2}"))
            self.assertIn("这是第二篇完整正文。", d2)
            self.assertIn("配图：2 张", d2)
            self.assertIn("待发布", d2)

            # 查看正文 3（published）
            d3 = str(tg_bot_mod._handle_callback_query(conn, cfg, f"post:view:{p3}"))
            self.assertIn("已发正文内容", d3)
            self.assertIn("C-PUB-1", d3)
            self.assertIn("已发布", d3)
            self.assertIn("结果：✅ 成功", d3)

            # 返回今日列表按钮
            back = tg_bot_mod._handle_callback_query(conn, cfg, "today:show")
            self.assertIn("已排期（2）", str(back))
            self.assertTrue(back.reply_markup["inline_keyboard"])

    def test_today_reply_marks_failed_and_overdue_posts_with_time_and_reason(self):
        with temp_env() as (root, cfg, conn):
            now = datetime.now()
            today = now.strftime("%Y-%m-%d")
            past = (now - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%S+08:00")
            p_overdue = insert_post(
                conn, post_date=today, status="reviewed",
                target_at=past, summary="卡在门禁的一篇",
                last_error="话题线上校验未通过（疑似已下架）：123 话题",
            )
            p_failed = insert_post(
                conn, post_date=today, status="failed",
                target_at=past, summary="发布报错的一篇",
                last_error="publish 接口返回 500",
            )
            p_skipped = insert_post(
                conn, post_date=today, status="skipped",
                target_at=past, summary="被跳过的一篇",
            )
            reply = tg_bot_mod._route_message(conn, cfg, "/today")
            text = str(reply)
            self.assertIn("已排期（0）", text)
            self.assertIn("已发布（0）", text)
            self.assertIn("失败/未发出（3）", text)
            self.assertIn("❌ 未发出", text)
            self.assertIn("发帖时间：无（未发出；计划", text)
            self.assertIn("原因：话题线上校验未通过", text)
            self.assertIn("❌ 失败", text)
            self.assertIn("原因：publish 接口返回 500", text)
            self.assertIn("⏭️ 已跳过", text)
            kb = reply.reply_markup["inline_keyboard"]
            buttons = [b["callback_data"] for row in kb for b in row]
            self.assertEqual(
                buttons,
                [f"post:view:{p_overdue}", f"post:view:{p_failed}", f"post:view:{p_skipped}"],
            )

            # 早报纯文本同样带发帖时间与成功/失败/原因
            plain = tg_bot_mod._build_today_text(conn, cfg)
            self.assertIn("失败/未发出（3）", plain)
            self.assertIn("[❌ 未发出]", plain)
            self.assertIn("发帖时间 无（未发出；计划", plain)
            self.assertIn("原因：publish 接口返回 500", plain)
            self.assertIn("[⏭️ 已跳过]", plain)

    def test_status_and_health_replies_use_html_layout(self):
        with temp_env() as (root, cfg, conn):
            status = tg_bot_mod._route_message(conn, cfg, "/status")
            self.assertEqual(getattr(status, "parse_mode", None), "HTML")
            self.assertIn("<b>自动化状态</b>", status)
            self.assertIn("━━━━━━━━━━━━", status)
            self.assertIn("暂停：否", status)

            health_runner = lambda c, cfg_: {
                "status": "ok",
                "checks": [{"name": "proxy_api", "status": "ok", "detail": "正常 <ok>"}],
            }
            health = tg_bot_mod._run_health_command(conn, cfg, health_runner=health_runner)
            self.assertEqual(getattr(health, "parse_mode", None), "HTML")
            self.assertIn("健康检查结果：ok", health)
            self.assertIn("正常 &lt;ok&gt;", health)

    def test_send_bot_reply_passes_parse_mode_and_markup(self):
        captured = {}

        class Client:
            def send_message(self, text, chat_id=None, **kwargs):
                captured.update(kwargs)
                return {"message_id": 1}

        reply = tg_bot_mod.BotReply(
            "<b>x</b>", {"inline_keyboard": [[{"text": "a", "callback_data": "b"}]]},
            parse_mode="HTML",
        )
        tg_bot_mod._send_bot_reply(Client(), reply, "456")
        self.assertEqual(captured.get("parse_mode"), "HTML")
        self.assertIn("inline_keyboard", captured.get("reply_markup") or {})

    def test_send_bot_reply_menu_keyboard_without_dropping_inline(self):
        """纯文本回复要带底部常驻菜单键盘；带 inline 按钮的回复保持 inline 原样（两者不能合并）。"""
        captured = []

        class Client:
            def send_message(self, text, chat_id=None, **kwargs):
                captured.append(kwargs)
                return {"message_id": 1}

        # 纯文本回复 → 带菜单键盘
        tg_bot_mod._send_bot_reply(Client(), "普通回复", "456")
        mk = captured[0].get("reply_markup") or {}
        labels = [b["text"] for row in mk.get("keyboard", []) for b in row]
        for label in ("状态", "今日", "评论", "健康", "暂停", "恢复"):
            self.assertIn(label, labels)
        self.assertTrue(mk.get("is_persistent"))

        # 带 inline 键盘的回复 → 只保留 inline 按钮，不能混入 keyboard（否则 inline 会被客户端丢掉）
        reply = tg_bot_mod.BotReply(
            "<b>x</b>", {"inline_keyboard": [[{"text": "启动", "callback_data": "chrome:start"}]]},
            parse_mode="HTML",
        )
        tg_bot_mod._send_bot_reply(Client(), reply, "456")
        mk2 = captured[1].get("reply_markup") or {}
        self.assertEqual(mk2["inline_keyboard"][0][0]["callback_data"], "chrome:start")
        self.assertNotIn("keyboard", mk2)

    def test_comment_notification_sends_html(self):
        with temp_env() as (root, cfg, conn):
            pid = insert_post(
                conn, post_date="2026-12-25", status="published", content_id="HTML-1",
                final_text="帖子正文", summary="帖子摘要",
            )
            cur = conn.execute(
                "INSERT INTO comments(content_id, comment_id, author_name, text, comment_time, "
                "classification, action, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
                ("HTML-1", "CMT-HTML", "读者<甲>", "内容 <b> 不是标签", "2026-12-25T10:00:00+08:00",
                 "normal", "needs_human", "2026-12-25T10:01:00+08:00", "2026-12-25T10:01:00+08:00"),
            )
            conn.commit()
            self.assertEqual(pid, 1)

            class FakeClient:
                def __init__(self):
                    self.calls = []

                def send_message(self, text, **kwargs):
                    self.calls.append((text, kwargs))
                    return {"message_id": 2}

            client = FakeClient()
            res = replies_mod.send_comment_notifications(conn, cfg, [int(cur.lastrowid)], client=client)
            self.assertEqual(res["status"], "ok")
            text, kwargs = client.calls[0]
            self.assertEqual(kwargs.get("parse_mode"), "HTML")
            self.assertIn("新评论（1 条）", text)
            self.assertIn("读者&lt;甲&gt;", text)
            self.assertIn("内容 &lt;b&gt; 不是标签", text)
            self.assertIn("reply_markup", kwargs)


class TestHealthReadabilityAndChromeStart(unittest.TestCase):
    def test_comments_reply_escapes_placeholder_tags(self):
        """「评论」列表是 HTML 消息，<comment_id> 等占位符必须转义，否则 Telegram 拒发、用户点了没反应。"""
        with temp_env() as (root, cfg, conn):
            insert_post(conn, status="published", content_id="C-ESC", summary="帖子摘要")
            conn.execute(
                "INSERT INTO comments(content_id, comment_id, author_name, text, comment_time, "
                "classification, action, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
                ("C-ESC", "CMT-1", "读者", "写得不错", "2026-12-25T10:00:00+08:00",
                 "normal", "needs_human", "2026-12-25T10:01:00+08:00", "2026-12-25T10:01:00+08:00"),
            )
            conn.commit()
            reply = tg_bot_mod._route_message(conn, cfg, "评论")
            self.assertEqual(getattr(reply, "parse_mode", None), "HTML")
            self.assertIn("&lt;comment_id&gt;", reply)
            self.assertIn("&lt;回复文本&gt;", reply)
            self.assertNotIn("<comment_id>", reply)
            self.assertNotIn("<回复文本>", reply)
            markup = getattr(reply, "reply_markup", None)
            self.assertTrue(markup and markup.get("inline_keyboard"))

    def test_status_and_health_offer_chrome_start_button(self):
        with temp_env() as (root, cfg, conn):
            dbmod.record_health(conn, "proxy_api", "ok", "话题榜返回 1 条")
            dbmod.record_health(
                conn, "chrome_cdp", "warn",
                "CDP 不可达（http://127.0.0.1:9333/json/version）：URLError: <urlopen error timed out>",
            )
            dbmod.record_health(
                conn, "orbit_login", "warn", "Agent Chrome 未启动，无法检查登录态",
                raw={"logged_in": False, "chrome_unavailable": True},
            )
            status = tg_bot_mod._build_status_text(conn, cfg)
            self.assertIn("自动化 Chrome：未运行", status)
            self.assertIn("OKX 登录：暂时无法查询", status)
            self.assertNotIn("http://127.0.0.1:9333", status)
            self.assertIn("chrome:start", str(getattr(status, "reply_markup", None)))

            health_runner = lambda c, cfg_: {
                "status": "warn",
                "checks": [
                    {"name": "proxy_api", "status": "ok", "detail": "话题榜返回 1 条"},
                    {"name": "chrome_cdp", "status": "warn", "detail": "CDP 不可达"},
                    {
                        "name": "orbit_login", "status": "warn",
                        "detail": "Agent Chrome 未启动，无法检查登录态",
                        "raw": {"logged_in": False, "chrome_unavailable": True},
                    },
                ],
            }
            health = tg_bot_mod._run_health_command(conn, cfg, health_runner=health_runner)
            self.assertIn("健康检查结果：warn（有提醒）", health)
            self.assertIn("自动化 Chrome：未运行", health)
            self.assertIn("OKX 登录：暂时无法查询", health)
            self.assertIn("chrome:start", str(getattr(health, "reply_markup", None)))

    def test_chrome_start_callback_starts_chrome_runs_health_and_keeps_window(self):
        with temp_env() as (root, cfg, conn):
            state = {"up": False, "started": 0}

            def checker(c):
                return state["up"]

            def starter(c):
                state["started"] += 1
                state["up"] = True
                return True

            calls = []

            def fake_health(c, cfg_):
                calls.append(1)
                return {
                    "status": "ok",
                    "checks": [
                        {"name": "chrome_cdp", "status": "ok", "detail": "CDP 可用：Chrome/159"},
                        {
                            "name": "orbit_login", "status": "ok",
                            "detail": "已登录，可发帖（canPost=True）（uid=123，authorId=913）",
                            "raw": {"logged_in": True, "can_post": True, "uid": "123", "author_id": "913"},
                        },
                    ],
                }

            with patch.object(capture_mod, "stop_chrome") as stop_mock:
                reply = tg_bot_mod._handle_callback_query(
                    conn, cfg, "chrome:start",
                    health_runner=fake_health, chrome_checker=checker, chrome_starter=starter,
                )
                stop_mock.assert_not_called()
            self.assertEqual(state["started"], 1)
            self.assertTrue(state["up"])
            self.assertEqual(len(calls), 1)
            self.assertIn("Chrome 已启动并保持打开", reply)
            self.assertIn("自动化 Chrome：已连接", reply)
            self.assertIn("OKX 登录：已登录，可以发帖", reply)
            self.assertNotIn("uid=", reply)
            self.assertNotIn("authorId", reply)

    def test_chrome_start_callback_refreshes_login_wait_deadline(self):
        # 处于等待登录状态时点「启动 Chrome」：刷新等待截止时间，窗口保持打开
        from automation import health as health_mod
        with temp_env() as (root, cfg, conn):
            health_mod.set_login_wait(
                conn, now_s="2026-12-25T08:00:00+08:00", timeout_min=120,
                source="morning", started_by_us=True, detail="未登录 OKX",
            )
            old = health_mod.get_login_wait(conn)
            state = {"up": True}

            def fake_health(c, cfg_):
                return {
                    "status": "ok",
                    "checks": [
                        {"name": "chrome_cdp", "status": "ok", "detail": "CDP 可用：Chrome/159"},
                        {"name": "orbit_login", "status": "error", "detail": "未登录 OKX",
                         "raw": {"logged_in": False}},
                    ],
                }

            reply = tg_bot_mod._handle_callback_query(
                conn, cfg, "chrome:start",
                health_runner=fake_health,
                chrome_checker=lambda c: state["up"],
            )
            self.assertIn("Chrome 已启动并保持打开", reply)
            new = health_mod.get_login_wait(conn)
            self.assertIsNotNone(new)
            self.assertNotEqual(new["deadline"], old["deadline"])
            self.assertGreater(new["deadline"], old["deadline"])

    def test_health_reply_omits_uid_and_token_ids(self):
        with temp_env() as (root, cfg, conn):
            health_runner = lambda c, cfg_: {
                "status": "ok",
                "checks": [
                    {"name": "proxy_api", "status": "ok", "detail": "话题榜返回 1 条（代理 http://127.0.0.1:7897）"},
                    {"name": "chrome_cdp", "status": "ok", "detail": "CDP 可用：Chrome/159.0.8154.108"},
                    {
                        "name": "orbit_login", "status": "ok",
                        "detail": "已登录，可发帖（canPost=True）（uid=779669994488829360，authorId=913845612310216704）",
                        "raw": {"logged_in": True, "can_post": True, "uid": "779669994488829360"},
                    },
                    {
                        "name": "recent_posts", "status": "warn",
                        "detail": "最近 20 篇：reviewState=3 0 篇，topic_alive=0 4 篇",
                        "raw": {"checked": 20, "review_state_3": [], "topic_alive_0": ["1", "2", "3", "4"]},
                    },
                ],
            }
            health = tg_bot_mod._run_health_command(conn, cfg, health_runner=health_runner)
            self.assertIn("OKX 登录：已登录，可以发帖", health)
            self.assertIn("最近 20 篇里 4 篇所在话题已失效", health)
            self.assertNotIn("779669994488829360", health)
            self.assertNotIn("913845612310216704", health)
            self.assertNotIn("canPost", health)
            self.assertNotIn("topic_alive", health)
            self.assertIsNone(getattr(health, "reply_markup", None))


# ---------------------------------------------------------------------------
# 长文 TG 审核流程（prepare -> 待审核 -> 通过并发布 / 不发 / 改短帖自动发）
# ---------------------------------------------------------------------------

LONG_DISCLAIMER = "⚠️ 个人观点，不构成投资建议，盈亏自负。"


def _make_long_pending_post(conn, **over):
    fields = dict(
        post_date="2026-12-25", status="ready",
        target_at="2026-12-25T19:53:00+08:00",
        post_kind="long", approval_status="pending",
        article_title="年末最后一周清单",
        summary="年末清单：把关键位放进同一张表",
        final_text="长文第一段，讲的是年末资金面与关键位的关系。" * 30 + "\n\n" + LONG_DISCLAIMER,
        ending_type="陈述", has_images=0, source_origin="auto",
    )
    fields.update(over)
    return insert_post(conn, **fields)


class _FakeArticleApi:
    def content_detail(self, content_id):
        return {
            "reviewState": 2, "viewCount": 1, "likeCount": 0, "commentNum": 0,
            "quoteCount": 0, "contentList": [{"contentId": str(content_id)}],
        }


def _article_runner(content_id="96500000000001"):
    def runner(cmd, cwd=None, env=None, timeout=None):
        if "--dry-run" in cmd:
            return SimpleNamespace(returncode=0, stdout="(dry-run：未发送)\n", stderr="")
        out = f'== 响应 ==\n{{"ok": true, "data": {{"contentId": "{content_id}"}}}}\ncontentId={content_id}\n'
        return SimpleNamespace(returncode=0, stdout=out, stderr="")
    return runner


class _ShortenLLM:
    def __init__(self, text):
        self.text = text
        self.calls = []

    def generate_text(self, prompt, system="", effort=None, **kw):
        self.calls.append(prompt)
        return SimpleNamespace(text=self.text)


class _FakeTgClient:
    def __init__(self):
        self.sent = []

    def send_message(self, text, reply_markup=None, parse_mode=None, **kw):
        self.sent.append({"text": text, "reply_markup": reply_markup, "parse_mode": parse_mode})
        return {"message_id": 77}


class TestLongPostReviewFlow(unittest.TestCase):
    def _callbacks(self, markup):
        out = []
        for row in (markup or {}).get("inline_keyboard", []):
            for btn in row:
                out.append(btn.get("callback_data"))
        return out

    def test_review_message_contains_title_body_and_buttons(self):
        with temp_env() as (root, cfg, conn):
            pid = _make_long_pending_post(conn)
            msg = tg_bot_mod.build_long_review_message(conn, cfg, pid)
            self.assertIsInstance(msg, tg_bot_mod.BotReply)
            text = str(msg)
            self.assertIn("长文待审核", text)
            self.assertIn("年末最后一周清单", text)
            self.assertIn("长文第一段", text)
            self.assertIn("通过并发布", text)
            cbs = self._callbacks(msg.reply_markup)
            self.assertIn(f"post:approve:{pid}", cbs)
            self.assertIn(f"post:reject:{pid}", cbs)
            self.assertIn(f"post:shorten:{pid}", cbs)

            # 推送：注入假 client，HTML + 按钮都带上
            client = _FakeTgClient()
            res = tg_bot_mod.send_long_review_notification(conn, cfg, pid, client=client)
            self.assertEqual(res["status"], "ok")
            self.assertEqual(res["message_id"], 77)
            self.assertEqual(len(client.sent), 1)
            self.assertEqual(client.sent[0]["parse_mode"], "HTML")
            self.assertIn(f"post:approve:{pid}", str(client.sent[0]["reply_markup"]))

            # 未配置 TG：安全跳过
            res2 = tg_bot_mod.send_long_review_notification(conn, cfg, pid)
            self.assertEqual(res2["status"], "skipped")
            self.assertEqual(res2["reason"], "telegram_not_configured")

    def test_review_buttons_in_post_detail_and_today_outcome(self):
        with temp_env() as (root, cfg, conn):
            pid = _make_long_pending_post(conn)
            detail = tg_bot_mod._build_post_detail(conn, cfg, pid)
            self.assertIn("待审核（长文）", str(detail))
            cbs = self._callbacks(detail.reply_markup)
            self.assertIn(f"post:approve:{pid}", cbs)
            self.assertIn("today:show", cbs)

            row = conn.execute("SELECT * FROM posts WHERE id = ?", (pid,)).fetchone()
            now_dt = datetime.fromisoformat("2026-12-25T21:30:00+08:00")
            outcome = tg_bot_mod._today_outcome(dict(row), now_dt, "Asia/Shanghai")
            # 过了计划时间也仍是「待审核长文」，不能被误判成「未发出」
            self.assertEqual(outcome["kind"], "pending")
            self.assertEqual(outcome["label"], "待审核长文")

    def test_reject_callback_skips_post(self):
        with temp_env() as (root, cfg, conn):
            pid = _make_long_pending_post(conn)
            reply = tg_bot_mod._handle_callback_query(conn, cfg, f"post:reject:{pid}")
            self.assertTrue(str(reply).startswith("🚫"))
            row = conn.execute("SELECT status, approval_status, last_error FROM posts WHERE id = ?", (pid,)).fetchone()
            self.assertEqual(row["status"], "skipped")
            self.assertEqual(row["approval_status"], "rejected")
            self.assertIn("拒绝", row["last_error"])
            # 重复点：提示不在待审核状态
            reply2 = tg_bot_mod._handle_callback_query(conn, cfg, f"post:reject:{pid}")
            self.assertIn("不在待审核状态", str(reply2))

    def test_approve_callback_publishes_article(self):
        with temp_env() as (root, cfg, conn):
            pid = _make_long_pending_post(conn)
            with patch.object(publisher_mod, "orbit_api", _FakeArticleApi()):
                reply = tg_bot_mod._handle_callback_query(
                    conn, cfg, f"post:approve:{pid}", runner=_article_runner("96500000000001"),
                )
            self.assertTrue(str(reply).startswith("✅"))
            self.assertIn("96500000000001", str(reply))
            row = conn.execute("SELECT status, approval_status, content_id, actual_at FROM posts WHERE id = ?", (pid,)).fetchone()
            self.assertEqual(row["status"], "published")
            self.assertEqual(row["approval_status"], "approved")
            self.assertEqual(row["content_id"], "96500000000001")
            self.assertIsNotNone(row["actual_at"])
            # 再点一次：幂等提示已发布
            reply2 = tg_bot_mod._handle_callback_query(
                conn, cfg, f"post:approve:{pid}", runner=_article_runner("96500000000001"),
            )
            self.assertIn("已发布过", str(reply2))

    def test_approve_failure_reply_shows_reason_and_retry_buttons(self):
        # 失败回复必须带出底层报错原因 + 下一步按钮（重试发布 / 改短帖自动发 / 不发）
        def failing_runner(cmd, cwd=None, env=None, timeout=None):
            if "--dry-run" in cmd:
                return SimpleNamespace(returncode=0, stdout="(dry-run：未发送)\n", stderr="")
            return SimpleNamespace(
                returncode=2,
                stdout="读取发帖门禁失败（orbit_account_state not ok）：code=805 Token verification failed\n",
                stderr="",
            )

        with temp_env() as (root, cfg, conn):
            pid = _make_long_pending_post(conn)
            reply = tg_bot_mod._handle_callback_query(
                conn, cfg, f"post:approve:{pid}", runner=failing_runner,
            )
            self.assertIsInstance(reply, tg_bot_mod.BotReply)
            text = str(reply)
            self.assertTrue(text.startswith("❌"))
            self.assertIn("code=805", text)
            self.assertIn("Token verification failed", text)
            self.assertIn("登录态失效", text)
            self.assertIn("尚未提交到 OKX", text)
            cbs = self._callbacks(reply.reply_markup)
            self.assertIn(f"post:approve:{pid}", cbs)
            self.assertIn(f"post:shorten:{pid}", cbs)
            self.assertIn(f"post:reject:{pid}", cbs)
            row = conn.execute(
                "SELECT status, post_kind, approval_status, last_error FROM posts WHERE id = ?", (pid,)
            ).fetchone()
            self.assertEqual(row["status"], "ready")
            self.assertEqual(row["post_kind"], "long")
            self.assertEqual(row["approval_status"], "pending")
            self.assertIn("code=805", row["last_error"])
            self.assertIsNotNone(health_mod.get_login_wait(conn))

    def test_approve_failure_reply_non_login_has_guidance(self):
        def failing_runner(cmd, cwd=None, env=None, timeout=None):
            if "--dry-run" in cmd:
                return SimpleNamespace(returncode=0, stdout="(dry-run：未发送)\n", stderr="")
            return SimpleNamespace(
                returncode=2,
                stdout="发帖门禁未通过：blockReason=profile_incomplete（资料不完整：需要非默认昵称 + 简介）\n",
                stderr="",
            )

        with temp_env() as (root, cfg, conn):
            pid = _make_long_pending_post(conn)
            reply = tg_bot_mod._handle_callback_query(
                conn, cfg, f"post:approve:{pid}", runner=failing_runner,
            )
            text = str(reply)
            self.assertTrue(text.startswith("❌"))
            self.assertIn("profile_incomplete", text)
            self.assertIn("资料不完整", text)
            self.assertNotIn("登录态失效", text)
            self.assertIn("按上面的原因处理", text)
            self.assertIsNone(health_mod.get_login_wait(conn))
            self.assertIn(f"post:approve:{pid}", self._callbacks(reply.reply_markup))

    def test_shorten_callback_compresses_to_short_ready(self):
        with temp_env() as (root, cfg, conn):
            pid = _make_long_pending_post(conn)
            short_text = "压成短帖后的正文，保留核心观点与关键位。\n\n" + LONG_DISCLAIMER
            llm = _ShortenLLM(short_text)
            reply = tg_bot_mod._handle_callback_query(
                conn, cfg, f"post:shorten:{pid}", llm=llm,
            )
            self.assertTrue(str(reply).startswith("✅"))
            self.assertIn("短帖", str(reply))
            self.assertTrue(llm.calls)
            self.assertIn("长文第一段", llm.calls[0])
            row = conn.execute("SELECT post_kind, status, approval_status, final_text FROM posts WHERE id = ?", (pid,)).fetchone()
            self.assertEqual(row["post_kind"], "short")
            self.assertEqual(row["status"], "ready")
            self.assertEqual(row["approval_status"], "approved")
            self.assertEqual(row["final_text"], short_text)

            # LLM 输出超过 500 字：拒绝改状态，仍待审核
            pid2 = _make_long_pending_post(conn)
            over = "超长" * 260 + "\n\n" + LONG_DISCLAIMER
            reply2 = tg_bot_mod._handle_callback_query(
                conn, cfg, f"post:shorten:{pid2}", llm=_ShortenLLM(over),
            )
            self.assertTrue(str(reply2).startswith("❌"))
            row2 = conn.execute("SELECT post_kind, status, approval_status FROM posts WHERE id = ?", (pid2,)).fetchone()
            self.assertEqual(row2["post_kind"], "long")
            self.assertEqual(row2["status"], "ready")
            self.assertEqual(row2["approval_status"], "pending")

            # 没有 LLM：提示无法压缩，不崩
            reply3 = tg_bot_mod._handle_callback_query(
                conn, cfg, f"post:shorten:{pid2}", llm=None,
            )
            self.assertIn("没有可用的 LLM", str(reply3))

    def test_today_lists_cross_day_pending_long_post(self):
        # 周六排的长文，周日发 /today 仍能看到待审核长文入口
        with temp_env() as (root, cfg, conn):
            pid = _make_long_pending_post(conn, post_date="2026-12-26")
            reply = tg_bot_mod._build_today_reply(
                conn, cfg, now_dt=datetime.fromisoformat("2026-12-27T10:00:00+08:00"),
            )
            text = str(reply)
            self.assertIn("待审核长文（跨天", text)
            self.assertIn(f"#{pid}", text)
            self.assertIn("年末最后一周清单", text)
            cbs = self._callbacks(reply.reply_markup)
            self.assertIn(f"post:view:{pid}", cbs)


if __name__ == "__main__":
    unittest.main()
