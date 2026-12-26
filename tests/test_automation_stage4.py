# -*- coding: utf-8 -*-
"""阶段 4 自动化测试：Windows claude 解析修复、行情指标、反雷同、流水线状态机与 gate（全离线）。"""

import json
import random
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from automation import db as dbmod
from automation import llm as llm_mod
from automation import market as market_mod
from automation import pipeline as pipeline_mod
from automation import rules as rules_mod
from automation import similarity as sim_mod
from automation.config import load_config, parse_datetime
from automation.llm import LLMResult, build_claude_command, resolve_claude_bin


def make_config(tmp: Path, env=None):
    merged = {"OKX_TZ": "Asia/Shanghai", "OKX_PROXY": "direct"}
    if env:
        merged.update(env)
    return load_config(root_dir=tmp, env=merged, use_dotenv=False)


def insert_post(conn, **fields):
    """测试用：按字段插入 posts 行（自动补 created_at/updated_at 等默认值）。"""
    data = {
        "post_date": "2026-12-24",
        "status": "published",
        "ending_type": "陈述",
        "has_images": 0,
        "source_origin": "auto",
        "created_at": "2026-12-24T15:00:00+08:00",
        "updated_at": "2026-12-24T15:00:00+08:00",
    }
    data.update(fields)
    keys = list(data.keys())
    sql = f"INSERT INTO posts({', '.join(keys)}) VALUES ({', '.join('?' for _ in keys)})"
    cur = conn.execute(sql, [data[k] for k in keys])
    conn.commit()
    return int(cur.lastrowid)


def sample_snapshot():
    return {
        "fetched_at": "2026-12-25T09:00:00+08:00",
        "status": "ok",
        "coins": {
            "BTC": {
                "symbol": "BTC",
                "inst_id": "BTC-USDT",
                "swap_inst_id": "BTC-USDT-SWAP",
                "ok": True,
                "errors": [],
                "ticker": {
                    "last": 47100.0, "open24h": 47660.0, "high24h": 47714.0,
                    "low24h": 46124.0, "change_24h_pct": -1.17, "vol24h": 100.0, "ts": "1",
                },
                "indicators_4h": {
                    "count": 100, "last_close": 47100.0,
                    "ma20": 46150.0, "ma60": 45820.0, "rsi14": 64.5,
                },
                "volume_1h": {
                    "bars": 48, "change_pct": 12.3,
                    "prior_24h_vol": 100.0, "recent_24h_vol": 112.3,
                },
                "funding_rate": {"rate": 0.000065, "rate_pct": 0.0065, "next_funding_time": None},
                "open_interest": {"oi": 32547.0, "oi_ccy": 32547.0, "oi_usd": 32547.0, "ts": None},
            },
            "ETH": {
                "symbol": "ETH",
                "inst_id": "ETH-USDT",
                "swap_inst_id": "ETH-USDT-SWAP",
                "ok": True,
                "errors": [],
                "ticker": {
                    "last": 1531.5, "open24h": 1538.0, "high24h": 1539.4,
                    "low24h": 1483.1, "change_24h_pct": -0.42, "vol24h": 200.0, "ts": "1",
                },
                "indicators_4h": {
                    "count": 100, "last_close": 1531.5,
                    "ma20": 1504.5, "ma60": 1473.1, "rsi14": 59.6,
                },
                "volume_1h": {
                    "bars": 48, "change_pct": 5.0,
                    "prior_24h_vol": 100.0, "recent_24h_vol": 105.0,
                },
                "funding_rate": {"rate": 0.0001, "rate_pct": 0.01, "next_funding_time": None},
                "open_interest": {"oi": 655825.0, "oi_ccy": 655825.0, "oi_usd": 655825.0, "ts": None},
            },
        },
        "errors": [],
    }


class FakeLLM:
    """可脚本化的假 LLM，记录每次调用参数。"""

    def __init__(self, *, json_responses=None, text_responses=None, pick_responses=None):
        self.json_responses = list(json_responses or [])
        self.text_responses = list(text_responses or [])
        self.pick_responses = list(pick_responses or [])
        self.calls = []

    def generate_json(self, prompt, system="", effort=None, timeout=None, max_repairs=2):
        self.calls.append({"method": "generate_json", "prompt": prompt, "system": system, "effort": effort})
        item = self.json_responses.pop(0) if self.json_responses else {}
        if isinstance(item, Exception):
            raise item
        return item

    def generate_text(self, prompt, system="", effort=None, timeout=None, retries=2):
        self.calls.append({"method": "generate_text", "prompt": prompt, "system": system, "effort": effort})
        item = self.text_responses.pop(0) if self.text_responses else "默认重写正文"
        if isinstance(item, Exception):
            raise item
        return LLMResult(text=str(item), backend="claude_cli", effort=effort or "max", duration_ms=1)

    def generate_candidates_and_pick(
        self, task_prompt, rubric_prompt, n=3, system="", effort=None, judge_effort="max",
        judge_context=None, rng=None, **kwargs
    ):
        self.calls.append({
            "method": "generate_candidates_and_pick",
            "task_prompt": task_prompt,
            "rubric_prompt": rubric_prompt,
            "n": n,
            "system": system,
            "effort": effort,
            "judge_effort": judge_effort,
            "judge_context": judge_context,
        })
        item = self.pick_responses.pop(0) if self.pick_responses else {
            "chosen": "默认候选", "chosen_index": 0, "score": 9.0,
            "reason": "默认", "candidates": ["a", "b"],
        }
        if isinstance(item, Exception):
            raise item
        return item


class FakeApi:
    def __init__(self, alive=True, raises=False, info=None):
        self.alive = alive
        self.raises = raises
        self.info = info
        self.calls = []

    def topic_info(self, topic_id):
        self.calls.append(topic_id)
        if self.raises:
            raise RuntimeError("mock network down")
        if self.info is not None:
            return self.info
        if self.alive:
            return {"id": topic_id, "title": "测试话题标题"}
        return {}


VALID_TEXT = (
    "BTC 回到 47,000，我没追这根反弹。\n\n"
    "4h 线卡在 46,150 附近，量能没跟上，我还是空仓等回踩。\n\n"
    "我觉得先看 46,000 守不守得住，跌破就继续等，站稳了再说。\n\n"
    "$BTC #测试话题标题\n\n"
    "⚠️ 个人观点，不构成投资建议，盈亏自负。"
)

INITIAL_DRAFT = (
    "BTC 回到 47,000，我没追这根反弹。\n\n"
    "我觉得先看 46,000 支撑，破了就等。\n\n"
    "$BTC #测试话题标题\n\n"
    "⚠️ 个人观点，不构成投资建议，盈亏自负。"
)


# ---------------------------------------------------------------------------
# 1. Windows resolve_claude_bin 修复
# ---------------------------------------------------------------------------

class TestResolveClaudeBin(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.npm = self.root / "npm"
        self.bin_dir = self.npm / "node_modules" / "@anthropic-ai" / "claude-code" / "bin"
        self.bin_dir.mkdir(parents=True)
        self.shim = self.npm / "claude"
        self.shim.write_text("#!/bin/sh\necho shim\n", encoding="utf-8")
        self.ps1 = self.npm / "claude.ps1"
        self.ps1.write_text("# ps1 shim", encoding="utf-8")
        self.cmd = self.npm / "claude.cmd"
        self.cmd.write_text("@echo off", encoding="utf-8")
        self.native_exe = self.bin_dir / "claude.exe"

    def test_windows_prefers_npm_native_exe(self):
        self.native_exe.write_text("MZ fake exe", encoding="utf-8")
        for shim in (self.shim, self.ps1, self.cmd):
            with patch.object(llm_mod, "_is_windows", return_value=True), \
                    patch.object(llm_mod.shutil, "which", return_value=str(shim)):
                result = resolve_claude_bin("claude")
            self.assertEqual(Path(result), self.native_exe)

        # build_claude_command 直接调用 .exe（不走 powershell / cmd）
        with patch.object(llm_mod, "_is_windows", return_value=True), \
                patch.object(llm_mod.shutil, "which", return_value=str(self.shim)):
            cmd = build_claude_command("claude", effort="max", system_prompt="你是助手")
        self.assertEqual(Path(cmd[0]), self.native_exe)
        self.assertIn("-p", cmd)
        self.assertEqual(cmd[cmd.index("--effort") + 1], "max")

    def test_windows_same_dir_priority_fallback(self):
        # 没有 node_modules exe：按 .exe -> .ps1 -> .cmd -> .bat 优先级
        with patch.object(llm_mod, "_is_windows", return_value=True), \
                patch.object(llm_mod.shutil, "which", return_value=str(self.shim)):
            self.assertEqual(Path(resolve_claude_bin("claude")), self.ps1)

        same_dir_exe = self.npm / "claude.exe"
        same_dir_exe.write_text("MZ", encoding="utf-8")
        with patch.object(llm_mod, "_is_windows", return_value=True), \
                patch.object(llm_mod.shutil, "which", return_value=str(self.ps1)):
            self.assertEqual(Path(resolve_claude_bin("claude")), same_dir_exe)
        same_dir_exe.unlink()

        with patch.object(llm_mod, "_is_windows", return_value=True), \
                patch.object(llm_mod.shutil, "which", return_value=str(self.shim)):
            self.assertEqual(Path(resolve_claude_bin("claude")), self.ps1)
        self.ps1.unlink()
        with patch.object(llm_mod, "_is_windows", return_value=True), \
                patch.object(llm_mod.shutil, "which", return_value=str(self.shim)):
            self.assertEqual(Path(resolve_claude_bin("claude")), self.cmd)
        self.cmd.unlink()
        bat = self.npm / "claude.bat"
        bat.write_text("@echo off", encoding="utf-8")
        with patch.object(llm_mod, "_is_windows", return_value=True), \
                patch.object(llm_mod.shutil, "which", return_value=str(self.shim)):
            self.assertEqual(Path(resolve_claude_bin("claude")), bat)

    def test_non_windows_keeps_which_behavior(self):
        self.native_exe.write_text("MZ", encoding="utf-8")
        with patch.object(llm_mod, "_is_windows", return_value=False), \
                patch.object(llm_mod.shutil, "which", return_value=str(self.shim)):
            result = resolve_claude_bin("claude")
        self.assertEqual(result, str(self.shim))


# ---------------------------------------------------------------------------
# 2. 行情指标与快照
# ---------------------------------------------------------------------------

class TestMarket(unittest.TestCase):
    def test_compute_sma(self):
        self.assertEqual(market_mod.compute_sma([1, 2, 3, 4, 5], 3), 4.0)
        self.assertIsNone(market_mod.compute_sma([1, 2], 3))
        self.assertIsNone(market_mod.compute_sma([1, 2, 3], 0))
        self.assertIsNone(market_mod.compute_sma([], 5))
        self.assertAlmostEqual(market_mod.compute_sma(["1", "2", "3"], 2), 2.5)

    def test_compute_rsi_wilder(self):
        # 15 涨跌混合序列：前 14 个 delta 11 涨 3 跌，再 1 涨 → RSI = 100 * 157 / 196
        closes = [10, 11, 12, 11, 12, 13, 14, 15, 14, 15, 16, 17, 18, 17, 18, 19]
        rsi = market_mod.compute_rsi_wilder(closes, 14)
        self.assertIsNotNone(rsi)
        self.assertAlmostEqual(rsi, 15700.0 / 196.0, places=6)
        # 单边上涨 / 下跌 / 横盘
        self.assertEqual(market_mod.compute_rsi_wilder(list(range(1, 20)), 14), 100.0)
        self.assertEqual(market_mod.compute_rsi_wilder(list(range(20, 0, -1)), 14), 0.0)
        self.assertEqual(market_mod.compute_rsi_wilder([100] * 20, 14), 50.0)
        self.assertIsNone(market_mod.compute_rsi_wilder([1, 2, 3], 14))
        self.assertIsNone(market_mod.compute_rsi_wilder([], 0))

    def test_compute_volume_change_pct(self):
        vols = [10] * 24 + [15] * 24
        self.assertAlmostEqual(market_mod.compute_volume_change_pct(vols), 50.0)
        self.assertAlmostEqual(market_mod.compute_volume_change_pct([10] * 24 + [5] * 24), -50.0)
        self.assertIsNone(market_mod.compute_volume_change_pct([10] * 47))
        self.assertIsNone(market_mod.compute_volume_change_pct([0] * 48))
        self.assertIsNone(market_mod.compute_volume_change_pct([]))

    def _fake_getter(self, fail_coins=()):
        calls = []

        def getter(path, params):
            calls.append((path, dict(params)))
            inst = str(params.get("instId", ""))
            coin = inst.split("-")[0]
            if coin in fail_coins:
                raise RuntimeError("mock boom " + coin)
            if path == "/api/v5/market/ticker":
                return [{
                    "instId": inst, "last": "47000", "open24h": "46000",
                    "high24h": "47500", "low24h": "45500", "vol24h": "1234", "ts": "1",
                }]
            if path == "/api/v5/market/candles":
                bar = params.get("bar")
                if bar == "4H":
                    closes = list(range(1, 71))  # 升序 1..70
                    rows = []
                    for idx, close in enumerate(reversed(closes)):
                        ts = (len(closes) - idx) * 3600000
                        rows.append([str(ts), "0", "0", "0", str(close), "10", "0", "0", "0"])
                    return rows  # 最新在前，与 OKX 一致
                if bar == "1H":
                    vols = [10] * 24 + [15] * 24
                    rows = []
                    for idx, vol in enumerate(reversed(vols)):
                        ts = (len(vols) - idx) * 3600000
                        rows.append([str(ts), "0", "0", "0", "100", str(vol), "0", "0", "0"])
                    return rows
            if path == "/api/v5/public/funding-rate":
                return [{"fundingRate": "0.0001", "nextFundingTime": "123"}]
            if path == "/api/v5/public/open-interest":
                return [{"oi": "32547", "oiCcy": "32547", "ts": "1"}]
            raise AssertionError("unexpected path " + path)

        return getter, calls

    def test_fetch_market_snapshot_and_format(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = make_config(Path(td))
            getter, calls = self._fake_getter()
            snap = market_mod.fetch_market_snapshot(cfg, coins=("BTC", "ETH"), http_getter=getter)
        self.assertEqual(snap["status"], "ok")
        self.assertEqual(snap["errors"], [])
        self.assertEqual(set(snap["coins"].keys()), {"BTC", "ETH"})
        btc = snap["coins"]["BTC"]
        self.assertTrue(btc["ok"])
        self.assertEqual(btc["ticker"]["last"], 47000.0)
        self.assertAlmostEqual(btc["ticker"]["change_24h_pct"], (47000 - 46000) / 46000 * 100)
        self.assertEqual(btc["indicators_4h"]["ma20"], 60.5)
        self.assertEqual(btc["indicators_4h"]["ma60"], 40.5)
        self.assertEqual(btc["indicators_4h"]["rsi14"], 100.0)
        self.assertAlmostEqual(btc["volume_1h"]["change_pct"], 50.0)
        self.assertAlmostEqual(btc["funding_rate"]["rate_pct"], 0.01)
        self.assertEqual(btc["open_interest"]["oi_ccy"], 32547.0)
        self.assertTrue(any(p == "/api/v5/market/candles" and params.get("bar") == "4H" for p, params in calls))

        text = market_mod.format_snapshot_for_prompt(snap)
        self.assertIn("行情快照", text)
        self.assertIn("BTC（BTC-USDT）：现价 47,000.0", text)
        self.assertIn("MA20 60.5", text)
        self.assertIn("MA60 40.5", text)
        self.assertIn("RSI14 100.0", text)
        self.assertIn("24h 成交量变化 +50.0%", text)
        self.assertIn("资金费率 +0.0100%", text)
        self.assertIn("持仓量 32,547 枚", text)
        self.assertIn("ETH（ETH-USDT）", text)

    def test_fetch_market_snapshot_partial_failure_and_missing(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = make_config(Path(td))
            getter, _ = self._fake_getter(fail_coins=("ETH",))
            snap = market_mod.fetch_market_snapshot(cfg, coins=("BTC", "ETH"), http_getter=getter)
        self.assertEqual(snap["status"], "warn")
        self.assertTrue(snap["coins"]["BTC"]["ok"])
        self.assertFalse(snap["coins"]["ETH"]["ok"])
        self.assertTrue(snap["coins"]["ETH"]["errors"])
        self.assertTrue(any(e.startswith("ETH:") for e in snap["errors"]))
        text = market_mod.format_snapshot_for_prompt(snap)
        self.assertIn("BTC（BTC-USDT）", text)
        self.assertIn("ETH（ETH-USDT）：数据缺失", text)
        self.assertIn("数据缺失/错误汇总", text)
        # 完全不可用输入也不崩
        self.assertIn("不可用", market_mod.format_snapshot_for_prompt({}))

    def test_proxy_opener_direct_and_proxy(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg_direct = make_config(root, {"OKX_PROXY": "direct"})
            with patch("automation.market.urllib.request.build_opener") as mock_build:
                market_mod._build_opener(cfg_direct)
                handler = mock_build.call_args[0][0]
                self.assertEqual(handler.proxies, {})
            cfg_none = make_config(root, {"OKX_PROXY": "none"})
            with patch("automation.market.urllib.request.build_opener") as mock_build:
                market_mod._build_opener(cfg_none)
                self.assertEqual(mock_build.call_args[0][0].proxies, {})
            cfg_proxy = make_config(root, {"OKX_PROXY": "http://127.0.0.1:7897"})
            with patch("automation.market.urllib.request.build_opener") as mock_build:
                market_mod._build_opener(cfg_proxy)
                self.assertEqual(
                    mock_build.call_args[0][0].proxies,
                    {"http": "http://127.0.0.1:7897", "https": "http://127.0.0.1:7897"},
                )


# ---------------------------------------------------------------------------
# 3. 相似度 / 反雷同
# ---------------------------------------------------------------------------

class TestSimilarity(unittest.TestCase):
    BASE = (
        "今天BTC在47000附近震荡，我看46,000支撑，破位就等。\n\n"
        "$BTC #测试话题\n\n"
        "⚠️ 个人观点，不构成投资建议，盈亏自负。"
    )

    def test_normalize_removes_tags_disclaimer_and_whitespace(self):
        self.assertEqual(sim_mod.normalize_text(self.BASE), sim_mod.normalize_text("今天BTC在47000附近震荡，我看46,000支撑，破位就等。"))
        norm = sim_mod.normalize_text(self.BASE)
        self.assertNotIn("$BTC", norm)
        self.assertNotIn("测试话题", norm)
        self.assertNotIn("不构成投资建议", norm)
        self.assertNotIn(" ", norm)
        self.assertEqual(sim_mod.normalize_text(""), "")

    def test_jaccard_and_hook(self):
        self.assertEqual(sim_mod.jaccard_similarity(self.BASE, self.BASE), 1.0)
        self.assertEqual(sim_mod.jaccard_similarity(self.BASE, "以太坊升级路线出现分歧，开发者还在观望。"), 0.0)
        self.assertEqual(sim_mod.jaccard_similarity("", self.BASE), 0.0)
        grams = sim_mod.char_ngrams("abcdef", 3)
        self.assertEqual(grams, {"abc", "bcd", "cde", "def"})
        self.assertEqual(len(sim_mod.char_ngrams("abc", 3)), 1)
        self.assertEqual(sim_mod.char_ngrams("", 3), set())
        self.assertEqual(sim_mod.extract_hook("【LinLey 风控笔记】\nBTC 回到 47,000，我没追。后面一句。"), "BTC回到47,000，我没追")
        self.assertEqual(sim_mod.hook_similarity("BTC 回到 47,000，我没追。后面不同。", "BTC 回到 47,000，我没追。另一段。"), 1.0)

    def test_check_similarity_block_and_warn_thresholds(self):
        recent = [
            {"id": 7, "text": self.BASE},
            {"id": 8, "text": "黄金价格回落，资金费率转负，我暂时不动。"},
        ]
        same = self.BASE.replace("$BTC #测试话题", "$ETH #别的标签")
        res = sim_mod.check_similarity(same, recent)
        self.assertTrue(res["blocked"])
        self.assertTrue(res["warn"])
        self.assertEqual(res["max_similarity"], 1.0)
        self.assertEqual(res["matched_post_id"], 7)
        self.assertIn("今天BTC在47000附近震荡", res["matched_snippet"])
        self.assertEqual(res["compared"], 2)
        self.assertEqual(set(("max_similarity", "matched_post_id", "matched_snippet", "max_hook_similarity", "warn", "blocked")).issubset(res.keys()), True)

        # 覆盖阈值：默认会 block 的稿件在阈值调高后放行
        relaxed = sim_mod.check_similarity(
            same, recent, block_threshold=1.01, warn_threshold=1.01, hook_threshold=1.01
        )
        self.assertFalse(relaxed["blocked"])
        self.assertFalse(relaxed["warn"])

        # 首句钩子相同但正文不同 → 仅 warn（hook），不 block
        # 第一句与 extract_hook(self.BASE) 完全一致（BASE 单句以逗号连接，无句号）
        hook_same = (
            "今天BTC在47000附近震荡，我看46,000支撑，破位就等。"
            "黄金和美股同步走弱，我关注利率和资金流变化。"
        )
        self.assertEqual(sim_mod.extract_hook(hook_same), sim_mod.extract_hook(self.BASE))
        res_hook = sim_mod.check_similarity(
            hook_same, [recent[0]], block_threshold=0.99, warn_threshold=0.99, hook_threshold=0.65
        )
        self.assertFalse(res_hook["blocked"])
        self.assertTrue(res_hook["warn"])
        self.assertEqual(res_hook["max_hook_similarity"], 1.0)

        # 完全不同的稿件不告警
        unrelated = sim_mod.check_similarity("以太坊升级路线出现分歧，开发者还在观望。", recent)
        self.assertFalse(unrelated["blocked"])
        self.assertFalse(unrelated["warn"])

        # 空历史 / 空正文
        empty = sim_mod.check_similarity(self.BASE, [])
        self.assertFalse(empty["warn"])
        self.assertEqual(empty["compared"], 0)


# ---------------------------------------------------------------------------
# 4. rules：规则摘要与近期上下文
# ---------------------------------------------------------------------------

class TestRules(unittest.TestCase):
    def test_guidelines_fallback_and_doc_extraction(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = make_config(root)
            res = rules_mod.load_writing_guidelines(cfg)
            self.assertTrue(res["degraded"])
            self.assertIn("docs/format-library.md", res["missing"])
            self.assertIn("≤500", res["summary"])
            self.assertTrue(res["core_rules"])
            # 关键规则不因截断丢失
            for key in ("个人观点", "以上为个人交易记录", "123/157", "首句", "2 张互补",
                        "栏目名", "爆料", "跨市场", "正向写法"):
                self.assertIn(key, res["summary"], key)

            docs = root / "docs"
            docs.mkdir()
            (docs / "format-library.md").write_text(
                "# 格式库\n\n## 6. 别做清单\n- 不要连续用同一模板\n- 不硬造金句\n\n## 7. 排版\n- 不写冒号标签\n",
                encoding="utf-8",
            )
            (docs / "content-strategy.md").write_text(
                "# 策略\n\n## 6. 合规红线\n- 不写稳赚必涨\n",
                encoding="utf-8",
            )
            (docs / "posting-sop.md").write_text(
                "# SOP\n\n### B. 通用（每条都查）\n- [ ] 检查字数与合规\n### D. 官方防机器人 / 防批量违规发前检验\n- [ ] 检查与最近帖子相似度\n\n## 6. 红线\n- 不引导站外\n",
                encoding="utf-8",
            )
            (docs / "writing-style-analysis.md").write_text(
                "# 分析\n\n### 6.4 「去 AI 味」清单\n- 别用套话连接词\n- 第一人称说人话\n\n## 7. 模板\n- 不应被抽取\n",
                encoding="utf-8",
            )
            res2 = rules_mod.load_writing_guidelines(cfg)
            self.assertFalse(res2["degraded"])
            self.assertEqual(res2["missing"], [])
            self.assertIn("docs/format-library.md", res2["sources"])
            # docs 抽取数据保留在 sections 供人工排查，但 summary 使用手写稳定规则
            self.assertIn("不要连续用同一模板", " ".join(res2["sections"]["format_library"]))
            self.assertIn("别用套话连接词", " ".join(res2["sections"]["writing_style"]))
            self.assertNotIn("不应被抽取", " ".join(res2["sections"]["writing_style"]))

            # 阶段化摘要：各自精简稳定，且包含关键规则
            plan = rules_mod.load_writing_guidelines(cfg, for_stage="plan")
            self.assertIn("周", plan["summary"])
            self.assertIn("三环", plan["summary"])
            self.assertIn("123/157", plan["summary"])
            self.assertIn("2 张互补", plan["summary"])
            draft = rules_mod.load_writing_guidelines(cfg, for_stage="draft")
            self.assertIn("以上为个人交易记录与感悟", draft["summary"])
            self.assertIn("首句", draft["summary"])
            self.assertIn("只在正文真的讲到该资产", draft["summary"])
            review = rules_mod.load_writing_guidelines(cfg, for_stage="review")
            self.assertIn("±0.3%", review["summary"])
            self.assertIn("硬项", review["summary"])
            self.assertIn("软项", review["summary"])
            # 不再半句截断（不出现省略号截断残留）
            for line in (plan["summary"].splitlines() + draft["summary"].splitlines()):
                self.assertFalse(line.endswith("…"), line)

    def test_get_recent_context_aggregates(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = make_config(root)
            conn = dbmod.init_db(cfg.db_path)
            try:
                dbmod.set_setting(conn, "latest_digest_memo", "上一轮复盘：少写盘面，多换事件角度")

                insert_post(
                    conn, post_date="2026-12-20", actual_at="2026-12-20T09:00:00+08:00",
                    status="published", format_type="盘面 A1 关键位速评", topic_id="T1",
                    topic_title="话题一", ending_type="问句", has_images=1,
                    final_text="我空仓，计划等回踩。",
                )
                insert_post(
                    conn, post_date="2026-12-21", actual_at="2026-12-21T10:00:00+08:00",
                    status="ready", format_type="事件解读 C", topic_id="T2",
                    topic_title="话题二", ending_type="陈述", has_images=0,
                    draft_text="事件拆解正文，不含那两个字。",
                )
                insert_post(
                    conn, post_date="2026-12-22", actual_at="2026-12-22T11:00:00+08:00",
                    status="published", format_type="科普 / 机制解释", topic_id="T1",
                    topic_title="话题一", ending_type="陈述", has_images=0,
                    final_text="科普内容。",
                )
                # 非 published/ready 不应出现在 recent_posts / topic_usage
                insert_post(
                    conn, post_date="2026-12-23", target_at="2026-12-23T09:00:00+08:00",
                    status="planned", format_type="盘面 A1 关键位速评", topic_id="T3",
                    topic_title="话题三", ending_type="问句", has_images=1, summary="计划",
                )

                ctx = rules_mod.get_recent_context(conn, limit=12)
                self.assertEqual([p["post_date"] for p in ctx["recent_posts"][:3]], ["2026-12-22", "2026-12-21", "2026-12-20"])
                self.assertEqual(len(ctx["recent_posts"]), 3)
                self.assertEqual(ctx["recent_endings"], ["statement", "statement"])
                self.assertEqual(ctx["recent_format_families"], ["知识", "事件", "盘面"])
                self.assertEqual(ctx["topic_usage"].get("T1"), 2)
                self.assertEqual(ctx["topic_usage_by_id"].get("T1"), 2)
                self.assertEqual(ctx["topic_usage_by_id"].get("T2"), 1)
                self.assertNotIn("T3", ctx["topic_usage_by_id"])
                self.assertEqual(ctx["topic_usage_by_title"].get("话题一"), 2)
                self.assertEqual(ctx["recent_empty_position_count"], 1)
                self.assertEqual(ctx["latest_digest_memo"], "上一轮复盘：少写盘面，多换事件角度")
                prompt_text = rules_mod.format_recent_context_for_prompt(ctx)
                self.assertIn("最近帖子", prompt_text)
                self.assertIn("话题累计使用次数", prompt_text)
                self.assertIn("上一轮复盘", prompt_text)
            finally:
                conn.close()


# ---------------------------------------------------------------------------
# 5. plan_day
# ---------------------------------------------------------------------------

class TestPipelinePlan(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.cfg = make_config(self.root)
        self.conn = dbmod.init_db(self.cfg.db_path)
        self.addCleanup(self.conn.close)

        dbmod.set_setting(self.conn, "daily_min_posts", "3")
        dbmod.set_setting(self.conn, "daily_max_posts", "5")
        dbmod.set_setting(self.conn, "min_interval_min", "25")
        dbmod.set_setting(self.conn, "quiet_start", "00:00")
        dbmod.set_setting(self.conn, "quiet_end", "07:30")

        dbmod.upsert_topic(self.conn, {"id": "T1", "title": "话题一", "postCount": 100})
        dbmod.upsert_topic(self.conn, {"id": "T2", "title": "话题二", "postCount": 50})
        dbmod.upsert_topic(self.conn, {"id": "T3", "title": "话题三", "postCount": 10})

        # T2 累计已用 2 次（应被规避）
        insert_post(
            self.conn, post_date="2026-12-22", actual_at="2026-12-22T09:00:00+08:00",
            format_type="事件解读 C", topic_id="T2", topic_title="话题二",
            ending_type="陈述", has_images=0, final_text="旧帖一",
        )
        insert_post(
            self.conn, post_date="2026-12-22", actual_at="2026-12-22T10:00:00+08:00",
            format_type="事件解读 C", topic_id="T2", topic_title="话题二",
            ending_type="陈述", has_images=0, final_text="旧帖二",
        )
        # 最近两条结尾都是问句、配图都是 1
        insert_post(
            self.conn, post_date="2026-12-23", actual_at="2026-12-23T18:00:00+08:00",
            format_type="盘面 A1 关键位速评", topic_id="T3", topic_title="话题三",
            ending_type="问句", has_images=1, final_text="最近旧帖一",
        )
        insert_post(
            self.conn, post_date="2026-12-23", actual_at="2026-12-23T20:00:00+08:00",
            format_type="盘面 A1 关键位速评", topic_id="T3", topic_title="话题三",
            ending_type="问句", has_images=1, final_text="最近旧帖二",
        )

    def _llm_payload(self, n=8):
        posts = []
        times = ["03:00", "10:00", "10:10", "11:30", "13:05", "15:00", "17:20", "19:10"]
        topics = [("T1", "话题一"), ("T2", "话题二"), ("T1", "话题一"), ("T3", "话题三")]
        endings = ["问句", "陈述", "问句", "陈述"]
        for i in range(n):
            tid, title = topics[i % len(topics)]
            posts.append({
                "target_at": f"2026-12-25T{times[i % len(times)]}:00+08:00" if ":" in times[i % len(times)] else times[i % len(times)],
                "format_type": pipeline_mod.DEFAULT_FORMATS[i % len(pipeline_mod.DEFAULT_FORMATS)],
                "ending_type": endings[i % len(endings)],
                "topic_id": tid,
                "topic_title": title,
                "topic_source": "常规",
                "has_images": 1,
                "summary": f"第{i + 1}条角度",
                "public_data_angle": "公开数据：BTC 4h MA20 46,150",
                "column_tag": "【LinLey 风控笔记】" if i in (0, 2) else "",
            })
        return {"posts": posts}

    def _planned_rows(self, post_date="2026-12-25"):
        return self.conn.execute(
            "SELECT * FROM posts WHERE post_date = ? AND status = 'planned' ORDER BY seq_no",
            (post_date,),
        ).fetchall()

    def test_plan_day_repairs_output_and_persists(self):
        llm = FakeLLM(json_responses=[self._llm_payload(8)])
        res = pipeline_mod.plan_day(
            self.conn, self.cfg, llm, post_date="2026-12-25", rng=random.Random(42),
            now="2026-12-25T08:00:00+08:00",
        )
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["created"], 5)  # 8 条被截断到 max=5
        self.assertTrue(res["warnings"])
        self.assertEqual(len(llm.calls), 1)
        self.assertEqual(llm.calls[0]["effort"], "max")
        self.assertIn("posts", llm.calls[0]["prompt"])
        self.assertIn("当前时间", llm.calls[0]["prompt"])  # 补排期时需要知道现在几点

        rows = self._planned_rows()
        self.assertEqual(len(rows), 5)
        for row in rows:
            self.assertEqual(row["status"], "planned")
            self.assertEqual(row["source_origin"], "auto")
            self.assertEqual(row["post_date"], "2026-12-25")
            # 已满/下架话题不再使用；未自动塞不相关热门话题（允许留空）
            self.assertNotIn(row["topic_id"], ("T2", "T3"))
            self.assertIn(row["topic_id"], ("T1", None))
        self.assertTrue(any(row["topic_id"] is None for row in rows))
        self.assertTrue(all(row["first_hand_note"] for row in rows))

        # 时间：当天、避开静默 00:00–07:30、非整点、间隔 ≥25 分钟
        times = []
        for row in rows:
            dt = parse_datetime(row["target_at"])
            self.assertIsNotNone(dt)
            self.assertEqual(dt.strftime("%Y-%m-%d"), "2026-12-25")
            minute_of_day = dt.hour * 60 + dt.minute
            self.assertGreaterEqual(minute_of_day, 7 * 60 + 30)
            self.assertNotEqual(dt.minute, 0)
            times.append(dt)
        for i in range(1, len(times)):
            self.assertGreaterEqual((times[i] - times[i - 1]).total_seconds() / 60.0, 25.0)

        # 结尾：最近两条都是问句 → 计划第一条必须改为陈述；之后一问一陈时不再强制交替
        endings = [row["ending_type"] for row in rows]
        self.assertEqual(endings[0], "陈述")
        self.assertEqual(endings[1], "陈述")  # 不在一问一陈时强行覆盖模型选择
        for i in range(2, len(endings)):
            self.assertFalse(endings[i] == endings[i - 1] == endings[i - 2])

        # 配图：最近两篇都是 1 → 计划第一条必须为 0，且全程不连续 3 篇相同
        images = [1, 1] + [int(row["has_images"]) for row in rows]
        self.assertEqual(images[2], 0)
        for i in range(2, len(images)):
            self.assertFalse(images[i] == images[i - 1] == images[i - 2])

        # 步骤日志
        step = self.conn.execute(
            "SELECT * FROM step_runs WHERE step_name = ? ORDER BY id DESC LIMIT 1",
            (pipeline_mod.STEP_PLAN,),
        ).fetchone()
        self.assertIsNotNone(step)
        self.assertEqual(step["status"], "ok")
        self.assertIsNotNone(step["duration_ms"])

        # 幂等保护：不带 force 直接跳过，不再调用 LLM
        llm2 = FakeLLM(json_responses=[self._llm_payload(3)])
        res2 = pipeline_mod.plan_day(
            self.conn, self.cfg, llm2, post_date="2026-12-25",
            now="2026-12-25T08:00:00+08:00",
        )
        self.assertEqual(res2["status"], "skipped")
        self.assertEqual(res2["reason"], "already_planned")
        self.assertEqual(llm2.calls, [])
        self.assertEqual(len(self._planned_rows()), 5)

        # force + 返回数量不足：补齐到 daily_min_posts=3
        llm3 = FakeLLM(json_responses=[self._llm_payload(1)])
        res3 = pipeline_mod.plan_day(
            self.conn, self.cfg, llm3, post_date="2026-12-25", force=True,
            rng=random.Random(7), now="2026-12-25T08:00:00+08:00",
        )
        self.assertEqual(res3["status"], "ok")
        self.assertEqual(res3["created"], 3)
        self.assertTrue(any("补齐" in w for w in res3["warnings"]))
        self.assertEqual(len(self._planned_rows()), 8)

    def test_plan_day_skips_when_paused_and_handles_llm_error(self):
        dbmod.set_setting(self.conn, "paused", "1")
        llm = FakeLLM(json_responses=[self._llm_payload(3)])
        res = pipeline_mod.plan_day(self.conn, self.cfg, llm, post_date="2026-12-25")
        self.assertEqual(res["status"], "skipped")
        self.assertEqual(res["reason"], "paused")
        self.assertEqual(llm.calls, [])
        self.assertEqual(len(self._planned_rows()), 0)

        dbmod.set_setting(self.conn, "paused", "0")
        bad_llm = FakeLLM(json_responses=[RuntimeError("mock LLM 挂了")])
        res2 = pipeline_mod.plan_day(self.conn, self.cfg, bad_llm, post_date="2026-12-25")
        self.assertEqual(res2["status"], "error")
        self.assertIn("mock LLM", res2["error"])
        self.assertEqual(len(self._planned_rows()), 0)
        step = self.conn.execute(
            "SELECT * FROM step_runs WHERE step_name = ? ORDER BY id DESC LIMIT 1",
            (pipeline_mod.STEP_PLAN,),
        ).fetchone()
        self.assertEqual(step["status"], "error")


# ---------------------------------------------------------------------------
# 6. outline -> draft -> review 状态机 + prepare
# ---------------------------------------------------------------------------

class TestPipelineFlow(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.cfg = make_config(self.root)
        self.conn = dbmod.init_db(self.cfg.db_path)
        self.addCleanup(self.conn.close)
        dbmod.upsert_topic(self.conn, {"id": "T1", "title": "测试话题标题", "postCount": 10})

    def _new_post(self):
        return insert_post(
            self.conn,
            post_date="2026-12-25",
            status="planned",
            source_origin="auto",
            target_at="2026-12-25T09:17:00+08:00",
            format_type="盘面 A1 关键位速评",
            topic_id="T1",
            topic_title="测试话题标题",
            ending_type="陈述",
            has_images=0,
            summary="测试角度",
        )

    def _outline_json_text(self):
        return json.dumps({
            "structure_name": "先给判断再拆数据",
            "format_family": "盘面",
            "opening_hook": "BTC 回到 47,000，我没追",
            "sections": [
                {"order": 1, "role": "钩子", "points": "给判断", "data": "现价"},
                {"order": 2, "role": "判断", "points": "失效条件", "data": "MA20"},
            ],
            "data_angles": ["MA20", "资金费率"],
            "ending_plan": "陈述收尾",
            "estimated_chars": 420,
        }, ensure_ascii=False)

    def test_outline_draft_review_state_machine_with_rewrite_retry(self):
        pid = self._new_post()
        llm = FakeLLM(
            pick_responses=[
                {
                    "chosen": self._outline_json_text(), "chosen_index": 1,
                    "score": 9.2, "reason": "最自然", "candidates": ["a", "b", "c"],
                },
                {
                    "chosen": INITIAL_DRAFT, "chosen_index": 0,
                    "score": 8.8, "reason": "更像真人", "candidates": [INITIAL_DRAFT, "另一篇"],
                },
            ],
            json_responses=[
                {
                    "pass": False,
                    "issues": [{
                        "type": "ai_flavor", "severity": "error", "quote": "我觉得",
                        "problem": "开头偏模板", "suggestion": "换成具体观察",
                    }],
                    "scores": {"naturalness": 6},
                    "summary": "需要返修",
                },
                {
                    "pass": True,
                    "issues": [],
                    "scores": {"naturalness": 9},
                    "summary": "通过",
                },
            ],
            text_responses=[INITIAL_DRAFT.replace("我觉得先看", "我先看")],
        )

        # 1) outline
        res_outline = pipeline_mod.run_outline(self.conn, self.cfg, llm, pid)
        self.assertEqual(res_outline["status"], "ok")
        self.assertEqual(res_outline["post_status"], "outlined")
        row = self.conn.execute("SELECT * FROM posts WHERE id = ?", (pid,)).fetchone()
        self.assertEqual(row["status"], "outlined")
        saved_outline = json.loads(row["outline_json"])
        self.assertEqual(saved_outline["structure_name"], "先给判断再拆数据")
        self.assertEqual(saved_outline["_meta"]["chosen_index"], 1)
        pick_outline_call = llm.calls[0]
        self.assertEqual(pick_outline_call["method"], "generate_candidates_and_pick")
        self.assertEqual(pick_outline_call["n"], 3)
        self.assertEqual(pick_outline_call["effort"], "max")
        self.assertEqual(pick_outline_call["judge_effort"], "max")

        # 2) draft（注入行情 mock）
        res_draft = pipeline_mod.run_draft(
            self.conn, self.cfg, llm, pid, market_fetcher=lambda cfg: sample_snapshot()
        )
        self.assertEqual(res_draft["status"], "ok")
        self.assertEqual(res_draft["post_status"], "drafted")
        row = self.conn.execute("SELECT * FROM posts WHERE id = ?", (pid,)).fetchone()
        self.assertEqual(row["status"], "drafted")
        self.assertEqual(row["draft_text"], INITIAL_DRAFT)
        pick_draft_call = llm.calls[1]
        self.assertEqual(pick_draft_call["method"], "generate_candidates_and_pick")
        self.assertEqual(pick_draft_call["n"], 2)
        self.assertEqual(pick_draft_call["judge_effort"], "max")
        self.assertIn("实时行情快照", pick_draft_call["task_prompt"])
        self.assertIn("47,100.0", pick_draft_call["task_prompt"])

        # 3) review：第一轮不通过 → 定向重写 → 第二轮通过
        res_review = pipeline_mod.run_review(
            self.conn, self.cfg, llm, pid, max_rounds=3,
            market_fetcher=lambda cfg: sample_snapshot(),
        )
        self.assertEqual(res_review["status"], "ok")
        self.assertTrue(res_review["pass"])
        self.assertEqual(res_review["rounds"], 2)
        row = self.conn.execute("SELECT * FROM posts WHERE id = ?", (pid,)).fetchone()
        self.assertEqual(row["status"], "reviewed")
        self.assertEqual(row["draft_text"], INITIAL_DRAFT.replace("我觉得先看", "我先看"))
        notes = json.loads(row["review_notes_json"])
        self.assertTrue(notes["pass"])
        self.assertEqual(notes["rounds_count"], 2)
        self.assertEqual(notes["rounds"][0]["pass"], False)
        self.assertEqual(notes["rounds"][1]["pass"], True)
        json_calls = [c for c in llm.calls if c["method"] == "generate_json"]
        text_calls = [c for c in llm.calls if c["method"] == "generate_text"]
        self.assertEqual(len(json_calls), 2)
        self.assertEqual(len(text_calls), 1)
        self.assertIn(INITIAL_DRAFT, json_calls[0]["prompt"])
        self.assertIn("ai_flavor", text_calls[0]["prompt"])
        self.assertIn("开头偏模板", text_calls[0]["prompt"])
        self.assertIn("我先看", json_calls[1]["prompt"])
        # 审稿调用使用最高档 effort
        self.assertTrue(all(c["effort"] == "max" for c in json_calls + text_calls))

        # 步骤日志均记录
        steps = {
            r["step_name"] for r in self.conn.execute("SELECT step_name FROM step_runs").fetchall()
        }
        self.assertIn(pipeline_mod.STEP_OUTLINE, steps)
        self.assertIn(pipeline_mod.STEP_DRAFT, steps)
        self.assertIn(pipeline_mod.STEP_REVIEW, steps)

    def test_review_not_passed_after_max_rounds(self):
        pid = self._new_post()
        outline_llm = FakeLLM(pick_responses=[{
            "chosen": self._outline_json_text(), "chosen_index": 0,
            "score": 9.0, "reason": "ok", "candidates": ["a", "b", "c"],
        }])
        self.assertEqual(pipeline_mod.run_outline(self.conn, self.cfg, outline_llm, pid)["status"], "ok")
        draft_llm = FakeLLM(pick_responses=[{
            "chosen": INITIAL_DRAFT, "chosen_index": 0,
            "score": 8.0, "reason": "ok", "candidates": [INITIAL_DRAFT, "b"],
        }])
        self.assertEqual(
            pipeline_mod.run_draft(
                self.conn, self.cfg, draft_llm, pid, market_fetcher=lambda cfg: sample_snapshot()
            )["status"],
            "ok",
        )

        fail_verdict = {
            "pass": False,
            "issues": [{"type": "fact", "severity": "error", "problem": "数字对不上", "suggestion": "核对"}],
            "scores": {},
            "summary": "未通过",
        }
        review_llm = FakeLLM(json_responses=[fail_verdict])
        res = pipeline_mod.run_review(
            self.conn, self.cfg, review_llm, pid, max_rounds=1,
            market_fetcher=lambda cfg: sample_snapshot(),
        )
        self.assertEqual(res["status"], "warn")
        self.assertFalse(res["pass"])
        self.assertEqual(res["rounds"], 1)
        self.assertFalse(any(c["method"] == "generate_text" for c in review_llm.calls))
        row = self.conn.execute("SELECT * FROM posts WHERE id = ?", (pid,)).fetchone()
        self.assertEqual(row["status"], "reviewed")
        self.assertFalse(json.loads(row["review_notes_json"])["pass"])

    def test_prepare_end_to_end_stops_at_ready(self):
        pid = self._new_post()
        final_text = VALID_TEXT
        llm = FakeLLM(
            pick_responses=[
                {
                    "chosen": self._outline_json_text(), "chosen_index": 0,
                    "score": 9.0, "reason": "自然", "candidates": ["a", "b", "c"],
                },
                {
                    "chosen": final_text, "chosen_index": 0,
                    "score": 9.1, "reason": "自然", "candidates": [final_text, "另一篇"],
                },
            ],
            json_responses=[{"pass": True, "issues": [], "scores": {"naturalness": 9}, "summary": "通过"}],
        )
        api = FakeApi(alive=True)
        res = pipeline_mod.run_prepare(
            self.conn, self.cfg, llm, pid,
            market_fetcher=lambda cfg: sample_snapshot(),
            api_client=api,
        )
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["post_status"], "ready")
        self.assertIsNone(res["failed_step"])
        self.assertEqual(res["steps"]["gate"]["post_status"], "ready")
        row = self.conn.execute("SELECT * FROM posts WHERE id = ?", (pid,)).fetchone()
        self.assertEqual(row["status"], "ready")
        self.assertEqual(row["final_text"], final_text)
        # 阶段 4 安全模式：绝不产生发布动作 / 发布 ID
        self.assertIsNone(row["publish_id"])
        self.assertIsNone(row["actual_at"])
        steps = {
            r["step_name"] for r in self.conn.execute("SELECT step_name FROM step_runs").fetchall()
        }
        for name in (
            pipeline_mod.STEP_OUTLINE, pipeline_mod.STEP_DRAFT,
            pipeline_mod.STEP_REVIEW, pipeline_mod.STEP_GATE, pipeline_mod.STEP_PREPARE,
        ):
            self.assertIn(name, steps)

    def test_prepare_long_post_marks_pending_approval(self):
        # 长文试验：prepare 通过后不自动发，标 approval_status=pending 并生成 article_title
        pid = insert_post(
            self.conn,
            post_date="2026-12-25",
            status="planned",
            source_origin="auto",
            target_at="2026-12-25T19:53:00+08:00",
            format_type="长文复盘 / 年末清单",
            ending_type="陈述",
            has_images=0,
            post_kind="long",
            summary="年末最后一周清单：把关键位放进同一张表",
        )
        para = (
            "上周的节奏其实很像，早盘冲高之后回落，尾盘再拉回来，追进去的人很容易两边挨打。"
            "我更愿意把仓位留到确认信号出现之后，宁可错过一段，也不在半路接刀。"
        )
        long_text = (
            "BTC 回到 47,000，我没追这根反弹。4h 线卡在 46,150 附近，量能没跟上，我还是空仓等回踩。\n\n"
            + "\n\n".join([para] * 8)
            + "\n\n如果后面真跌破 46,000，我会继续空仓观察；如果能站稳 47,500，再考虑把节奏放快一点。\n\n"
            "⚠️ 个人观点，不构成投资建议，盈亏自负。"
        )
        self.assertGreater(len(long_text.encode("utf-16-le")) // 2, 500)
        self.assertLessEqual(len(long_text.encode("utf-16-le")) // 2, 1200)
        llm = FakeLLM(
            pick_responses=[
                {
                    "chosen": self._outline_json_text(), "chosen_index": 0,
                    "score": 9.0, "reason": "自然", "candidates": ["a", "b", "c"],
                },
                {
                    "chosen": long_text, "chosen_index": 0,
                    "score": 9.1, "reason": "自然", "candidates": [long_text, "另一篇"],
                },
            ],
            json_responses=[{"pass": True, "issues": [], "scores": {"naturalness": 9}, "summary": "通过"}],
        )
        res = pipeline_mod.run_prepare(
            self.conn, self.cfg, llm, pid,
            market_fetcher=lambda cfg: sample_snapshot(),
            api_client=FakeApi(alive=True),
        )
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res.get("approval_status"), "pending")
        self.assertEqual(res.get("article_title"), "年末最后一周清单")
        row = self.conn.execute("SELECT * FROM posts WHERE id = ?", (pid,)).fetchone()
        self.assertEqual(row["status"], "ready")
        self.assertEqual(row["approval_status"], "pending")
        self.assertEqual(row["article_title"], "年末最后一周清单")
        self.assertEqual(row["final_text"], long_text)


# ---------------------------------------------------------------------------
# 7. gate 纯 Python 硬校验
# ---------------------------------------------------------------------------

class TestPipelineGate(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.cfg = make_config(self.root)
        self.conn = dbmod.init_db(self.cfg.db_path)
        self.addCleanup(self.conn.close)
        dbmod.upsert_topic(self.conn, {"id": "T1", "title": "测试话题标题", "postCount": 10})
        self.api = FakeApi(alive=True)

    def _new_reviewed_post(self, text=VALID_TEXT, **overrides):
        fields = dict(
            post_date="2026-12-25",
            status="reviewed",
            source_origin="auto",
            target_at="2026-12-25T09:17:00+08:00",
            format_type="盘面 A1 关键位速评",
            topic_id="T1",
            topic_title="测试话题标题",
            ending_type="陈述",
            has_images=0,
            summary="测试",
            draft_text=text,
        )
        fields.update(overrides)
        return insert_post(self.conn, **fields)

    def test_gate_passes_valid_post_to_ready(self):
        pid = self._new_reviewed_post()
        res = pipeline_mod.run_gate(self.conn, self.cfg, pid, api_client=self.api)
        self.assertEqual(res["status"], "ok")
        self.assertTrue(res["passed"])
        self.assertEqual(res["post_status"], "ready")
        self.assertEqual(res["errors"], [])
        self.assertEqual(self.api.calls, ["T1"])
        row = self.conn.execute("SELECT * FROM posts WHERE id = ?", (pid,)).fetchone()
        self.assertEqual(row["status"], "ready")
        self.assertEqual(row["final_text"], VALID_TEXT)
        self.assertIsNone(row["last_error"])
        report = json.loads(row["gate_report_json"])
        self.assertTrue(report["passed"])
        self.assertEqual(report["errors"], [])
        self.assertTrue(report["checks"]["topic"]["alive"])
        self.assertTrue(report["checks"]["topic"]["online_checked"])
        self.assertTrue(report["checks"]["compliance"]["risk_disclaimer_ok"])
        self.assertLessEqual(report["stats"]["chars"], 500)
        step = self.conn.execute(
            "SELECT * FROM step_runs WHERE step_name = ? ORDER BY id DESC LIMIT 1",
            (pipeline_mod.STEP_GATE,),
        ).fetchone()
        self.assertEqual(step["status"], "ok")

    def test_gate_blocks_lint_colon_label(self):
        bad = VALID_TEXT.replace("我觉得先看", "我的看法：先看")
        pid = self._new_reviewed_post(text=bad)
        res = pipeline_mod.run_gate(self.conn, self.cfg, pid, api_client=self.api)
        self.assertEqual(res["status"], "blocked")
        self.assertFalse(res["passed"])
        self.assertTrue(any("冒号" in e or "我的看法" in e for e in res["errors"]))
        row = self.conn.execute("SELECT * FROM posts WHERE id = ?", (pid,)).fetchone()
        self.assertEqual(row["status"], "reviewed")
        self.assertIsNone(row["final_text"])
        self.assertIn("冒号", row["last_error"])
        report = json.loads(row["gate_report_json"])
        self.assertFalse(report["passed"])
        self.assertTrue(report["checks"]["lint"]["errors"])

    def test_gate_blocks_over_length(self):
        too_long = "BTC " + "涨" * 600 + "。\n\n$BTC #测试话题标题\n\n⚠️ 个人观点，不构成投资建议，盈亏自负。"
        self.assertGreater(pipeline_mod._js_len(too_long), 500)
        pid = self._new_reviewed_post(text=too_long)
        res = pipeline_mod.run_gate(self.conn, self.cfg, pid, api_client=self.api)
        self.assertEqual(res["status"], "blocked")
        self.assertFalse(res["passed"])
        self.assertTrue(any("过长" in e or "500" in e for e in res["errors"]))
        report = json.loads(
            self.conn.execute("SELECT gate_report_json FROM posts WHERE id = ?", (pid,)).fetchone()[0]
        )
        self.assertFalse(report["checks"]["length"]["ok"])
        self.assertGreater(report["checks"]["length"]["chars"], 500)

    def test_gate_blocks_offline_topic_and_db_fallback(self):
        # 1) 线上接口返回空 → 下架
        pid = self._new_reviewed_post()
        res = pipeline_mod.run_gate(
            self.conn, self.cfg, pid, api_client=FakeApi(alive=False)
        )
        self.assertEqual(res["status"], "blocked")
        self.assertTrue(any("话题" in e for e in res["errors"]))
        self.assertFalse(res["report"]["checks"]["topic"]["alive"])

        # 2) 线上校验抛错 → 回退 topics.is_alive=0 仍拦截
        pid2 = self._new_reviewed_post()
        dbmod.mark_topic_missing(self.conn, "T1")
        res2 = pipeline_mod.run_gate(
            self.conn, self.cfg, pid2, api_client=FakeApi(raises=True)
        )
        self.assertEqual(res2["status"], "blocked")
        self.assertTrue(any("话题" in e for e in res2["errors"]))

    def test_gate_blocks_topic_overused_and_missing_tag(self):
        # 话题累计已用 2 次（其他帖子）→ 拦截
        for i in range(2):
            insert_post(
                self.conn, post_date="2026-12-20", actual_at=f"2026-12-20T0{i + 8}:00:00+08:00",
                status="published", topic_id="T1", topic_title="测试话题标题",
                format_type="事件解读 C", ending_type="陈述", has_images=0,
                final_text=f"完全不同的旧帖内容第{i}篇，讨论宏观利率与黄金。",
            )
        pid = self._new_reviewed_post()
        res = pipeline_mod.run_gate(self.conn, self.cfg, pid, api_client=self.api)
        self.assertEqual(res["status"], "blocked")
        self.assertTrue(any("累计已使用" in e or "≥2" in e for e in res["errors"]))
        self.assertGreaterEqual(res["report"]["checks"]["topic"]["usage_count"], 2)

        # 缺正文原样话题标签 → 拦截
        no_tag = VALID_TEXT.replace("#测试话题标题", "")
        pid2 = self._new_reviewed_post(text=no_tag, topic_id="T9", topic_title="另一个话题")
        dbmod.upsert_topic(self.conn, {"id": "T9", "title": "另一个话题", "postCount": 5})
        res2 = pipeline_mod.run_gate(
            self.conn, self.cfg, pid2, api_client=FakeApi(info={"id": "T9", "title": "另一个话题"})
        )
        self.assertEqual(res2["status"], "blocked")
        self.assertTrue(any("未原样包含登记话题标签" in e for e in res2["errors"]))

    def test_gate_blocks_high_similarity_post(self):
        insert_post(
            self.conn, post_date="2026-12-20", actual_at="2026-12-20T10:00:00+08:00",
            status="published", topic_id="T2", topic_title="别的历史话题",
            format_type="事件解读 C", ending_type="陈述", has_images=0,
            final_text=VALID_TEXT,
        )
        pid = self._new_reviewed_post()
        res = pipeline_mod.run_gate(self.conn, self.cfg, pid, api_client=self.api)
        self.assertEqual(res["status"], "blocked")
        self.assertTrue(any("相似度过高" in e for e in res["errors"]))
        sim = res["report"]["checks"]["similarity"]
        self.assertTrue(sim["blocked"])
        self.assertGreaterEqual(sim["max_similarity"], 0.45)
        row = self.conn.execute("SELECT * FROM posts WHERE id = ?", (pid,)).fetchone()
        self.assertEqual(row["status"], "reviewed")
        self.assertIsNone(row["final_text"])

    def test_gate_offline_mode_skips_online_check(self):
        pid = self._new_reviewed_post()
        res = pipeline_mod.run_gate(
            self.conn, self.cfg, pid,
            api_client=FakeApi(raises=True), check_topic_online=False,
        )
        self.assertEqual(res["status"], "ok")
        self.assertTrue(res["passed"])
        self.assertFalse(res["report"]["checks"]["topic"]["online_checked"])
        row = self.conn.execute("SELECT status, final_text FROM posts WHERE id = ?", (pid,)).fetchone()
        self.assertEqual(row["status"], "ready")
        self.assertEqual(row["final_text"], VALID_TEXT)


if __name__ == "__main__":
    unittest.main()
