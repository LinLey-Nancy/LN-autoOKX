# -*- coding: utf-8 -*-
"""2026-12-25 故障排查报告修复回归测试（全离线，不联网、不触碰 data/orbit_auto.db）。

覆盖：
- P0-1 冒号标签误杀时间/话题标签内部冒号（gate 精准二次判定）；
- P0-2 话题标签尾部 ？/！ 被剥离导致“标签不一致”；
- P1-1 发布 actual_at 使用最新时间（scheduler 刷新 + publisher 完成时刻）；
- P1-2 发布回读 52001 退避重试 + metrics 成功回采清理假报错；
- P1-3 collect 失败 15 分钟冷却退避 + 租约默认 1800s + prepare 重试与告警一致；
- P2-1 轮转文件日志 setup_file_logging；
- P2-2 health.chrome_cdp 按需未启动降为 info，真实故障保留告警。
"""

from __future__ import annotations

import json
import logging
import tempfile
import unittest
from contextlib import contextmanager
from datetime import timedelta
from logging.handlers import RotatingFileHandler
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from automation import actions as actions_mod
from automation import db as dbmod
from automation import health as health_mod
from automation import metrics as metrics_mod
from automation import pipeline as pipeline_mod
from automation import publisher as publisher_mod
from automation import rules as rules_mod
from automation import scheduler as scheduler_mod
from automation import tg_bot as tg_bot_mod
from automation.config import get_tz, load_config, parse_datetime, setup_file_logging

NOW = "2026-12-25T19:00:00+08:00"

GOOD_HEALTH = {
    "name": "orbit_login",
    "status": "ok",
    "detail": "已登录，可发帖（canPost=True）",
    "raw": {"logged_in": True, "token_invalid_805": False, "can_post": True},
}

VALID_TEXT = (
    "BTC 回到 47,000，我没追这根反弹。\n\n"
    "$BTC 我现在空仓，先看 46,000 守不守得住。\n\n"
    "$BTC #测试话题标题\n\n"
    "⚠️ 个人观点，不构成投资建议，盈亏自负。"
)


# ---------------------------------------------------------------------------
# 辅助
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


def auto_settings(conn):
    for key, val in (
        ("paused", "0"),
        ("publish_mode", "auto"),
        ("auto_reply_enabled", "0"),
        ("quiet_start", "00:00"),
        ("quiet_end", "07:30"),
        ("min_interval_min", "25"),
    ):
        dbmod.set_setting(conn, key, val)


def ready_post(conn, **overrides):
    fields = dict(
        post_date="2026-12-25",
        status="ready",
        final_text=VALID_TEXT,
        target_at=NOW,
        format_type="盘面 A1 关键位速评",
        topic_id="T1",
        topic_title="测试话题标题",
        ending_type="陈述",
        has_images=0,
        summary="测试",
    )
    fields.update(overrides)
    return insert_post(conn, **fields)


class FakeRunner:
    """记录命令并返回脚本化结果；on_publish 可在真正发布时推动模拟时钟。"""

    def __init__(self, *, on_publish=None, publish_output=None, publish_rc=0):
        self.on_publish = on_publish
        self.publish_output = publish_output
        self.publish_rc = publish_rc
        self.calls = []

    def __call__(self, cmd, cwd=None, env=None, timeout=None):
        self.calls.append(list(cmd))
        if "--dry-run" in cmd:
            out = json.dumps({
                "content": "x",
                "contentTags": {"hashTagList": [{"tag": "#测试话题标题", "activityKey": "T1"}]},
            }, ensure_ascii=False) + "\n(dry-run：未发送)"
            return SimpleNamespace(returncode=0, stdout=out, stderr="")
        if self.on_publish is not None:
            self.on_publish()
        out = self.publish_output
        if out is None:
            out = '== 响应 ==\n{"ok": true, "data": {"contentId": "999"}}\ncontentId=999\n'
        return SimpleNamespace(returncode=self.publish_rc, stdout=out, stderr="")


class FakeApi:
    def __init__(self, *, detail=None, detail_errors=None):
        if detail is None:
            detail = {
                "viewCount": 100,
                "likeCount": 5,
                "commentNum": 2,
                "quoteCount": 1,
                "reviewState": 2,
                "topics": [{"id": "T1", "title": "测试话题标题"}],
                "contentList": [{"contentId": "999"}],
            }
        self.detail = detail
        self.detail_errors = list(detail_errors or [])
        self.topic_calls = []
        self.detail_calls = []

    def topic_info(self, topic_id):
        self.topic_calls.append(topic_id)
        return {"id": topic_id, "title": "测试话题标题"}

    def content_detail(self, content_id):
        self.detail_calls.append(content_id)
        if self.detail_errors:
            err = self.detail_errors.pop(0)
            if err is not None:
                raise err
        return self.detail


def good_health_checker(cfg):
    return GOOD_HEALTH


# ===========================================================================
# P0-1 冒号标签精准判定
# ===========================================================================

class TestColonLabelPrecision(unittest.TestCase):
    def test_time_and_topic_tag_colons_are_allowed(self):
        ok_lines = [
            "拆开更直白。OKX 16:45 快照，ETH 24h +1.31%、BTC +3.74%，反弹幅度只有 BTC 的三分之一出头。",
            "今天 16:00 的结算已经过去。OKX 19:19 的 24h 快照，BTC 50,257.1，+4.06%。",
            "OKX 16：45 全角时间也不该误杀。",
            "16:19 那会儿 ETH/BTC 还是 0.0317，二十多分钟过去才挪到 0.0318。",
            "所以 #美股资产年终复盘：2027第一波行情花落谁家？ 这个题，我第一个先押加密这端。",
            "$BTC #交易之声：你的经验值得被听到",
            "#交易建议：别当成真建议",  # 话题标签内部含已知标签词也不误杀
        ]
        for line in ok_lines:
            self.assertEqual(pipeline_mod.detect_colon_labels(line), [], line)

    def test_real_colon_labels_still_blocked(self):
        block_lines = [
            "我的看法：BTC 还行。",
            "说人话：就是震荡。",
            "结论：不动。",
            "注意：别追高。",
            "我只给自己定一条规矩：结算后半小时内不下新单。",
            "• 阻力：50000",
        ]
        for line in block_lines:
            hits = pipeline_mod.detect_colon_labels(line)
            self.assertTrue(hits, line)
        self.assertIn(
            "我只给自己定一条规矩：",
            pipeline_mod.detect_colon_labels("我只给自己定一条规矩：结算后半小时内不下新单。"),
        )
        # 已知标签词即使出现在句中也要拦
        self.assertIn("注意：", pipeline_mod.detect_colon_labels("行情没变。注意：别在结算前加仓。"))

    def test_44_and_45_problem_sentences_exactly(self):
        """#44/#45 实际被误杀的句子：时间与话题内部冒号放行，真实行首标签仍拦截。"""
        # #44 被误报的整行
        line44 = (
            "拆开更直白。OKX 16:45 快照，ETH 24h +1.31%、BTC +3.74%，"
            "反弹幅度只有 BTC 的三分之一出头。"
        )
        self.assertEqual(pipeline_mod.detect_colon_labels(line44), [])
        # #44 话题标签里的全角冒号
        self.assertEqual(
            pipeline_mod.detect_colon_labels(
                "所以 #美股资产年终复盘：2027第一波行情花落谁家？ 这个题，我第一个先押加密这端。"
            ),
            [],
        )
        # #45 时间句不误杀
        line45_time = (
            "今天 16:00 的结算已经过去。OKX 19:19 的 24h 快照，BTC 50,257.1，"
            "24h 高 50,710.4、低 48,163.1，+4.06%。"
        )
        self.assertEqual(pipeline_mod.detect_colon_labels(line45_time), [])
        # #45 话题标签行不误杀
        self.assertEqual(
            pipeline_mod.detect_colon_labels("$BTC #交易之声：你的经验值得被听到"), []
        )
        # #45 真实冒号标签必须拦住
        line45_label = (
            "我只给自己定一条规矩：结算后半小时内不下新单，这半小时早就过完了。"
        )
        hits = pipeline_mod.detect_colon_labels(line45_label)
        self.assertEqual(hits, ["我只给自己定一条规矩："])

    def test_gate_allows_44_like_draft_with_time_and_question_tag(self):
        with temp_env() as (_root, cfg, conn):
            text = (
                "拆开更直白。OKX 16:45 快照，BTC +3.74%，ETH 24h +1.31%，今天 16:00 的结算刚过。\n\n"
                "所以 #美股资产年终复盘：2027第一波行情花落谁家？ 这个题，我第一个先押加密这端。\n\n"
                "⚠️ 个人观点，不构成投资建议，盈亏自负。"
            )
            pid = insert_post(
                conn,
                post_date="2026-12-25",
                status="drafted",
                draft_text=text,
                ending_type="陈述",
                has_images=0,
                topic_source="热点",
                topic_title="美股资产年终复盘：2027第一波行情花落谁家？",
            )
            res = pipeline_mod.run_gate(conn, cfg, pid, check_topic_online=False)
            self.assertTrue(res.get("passed"), res.get("errors"))
            self.assertEqual(res["status"], "ok")
            self.assertFalse(any("冒号标签" in e for e in (res.get("errors") or [])))
            self.assertFalse(any("话题标签与登记话题不一致" in e for e in (res.get("errors") or [])))
            self.assertEqual(res["report"]["checks"]["colon_labels"]["hits"], [])

    def test_gate_allows_topic_tag_with_colon_and_verbatim_punct(self):
        with temp_env() as (_root, cfg, conn):
            text = (
                "今天 16:00 的结算已经过去，BTC 50,257.1。\n\n"
                "$BTC #交易之声：你的经验值得被听到\n\n"
                "⚠️ 个人观点，不构成投资建议，盈亏自负。"
            )
            pid = insert_post(
                conn,
                post_date="2026-12-25",
                status="drafted",
                draft_text=text,
                ending_type="陈述",
                has_images=0,
                topic_source="热点",
                topic_title="交易之声：你的经验值得被听到",
            )
            res = pipeline_mod.run_gate(conn, cfg, pid, check_topic_online=False)
            self.assertTrue(res.get("passed"), res.get("errors"))
            self.assertEqual(res["report"]["checks"]["colon_labels"]["hits"], [])

    def test_gate_still_blocks_real_colon_label(self):
        with temp_env() as (_root, cfg, conn):
            text = (
                "今天 16:00 的结算已经过去。\n\n"
                "我只给自己定一条规矩：结算后半小时内不下新单。\n\n"
                "⚠️ 个人观点，不构成投资建议，盈亏自负。"
            )
            pid = insert_post(
                conn,
                post_date="2026-12-25",
                status="drafted",
                draft_text=text,
                ending_type="陈述",
                has_images=0,
                topic_source="热点",
            )
            res = pipeline_mod.run_gate(conn, cfg, pid, check_topic_online=False)
            self.assertFalse(res["passed"])
            self.assertEqual(res["status"], "blocked")
            joined = "; ".join(res["errors"])
            self.assertIn("冒号标签/冒号小标题", joined)
            self.assertIn("我只给自己定一条规矩：", joined)
            # 时间冒号不能再被扫进来
            self.assertNotIn("今天 16", joined)


# ===========================================================================
# P0-2 话题标签尾部 ？/！
# ===========================================================================

class TestHashtagTrailingPunct(unittest.TestCase):
    def test_extract_hash_tags_keeps_registered_trailing_punct(self):
        exp = "#美股资产年终复盘：2027第一波行情花落谁家？"
        text = "所以 #美股资产年终复盘：2027第一波行情花落谁家？ 这个题。"
        self.assertEqual(rules_mod.extract_hash_tags(text, expected_tag=exp), [exp])
        # 不传 expected_tag 时保持旧行为（剥离尾部标点）
        self.assertEqual(
            rules_mod.extract_hash_tags(text),
            ["#美股资产年终复盘：2027第一波行情花落谁家"],
        )
        # 登记标签后紧跟的多余标点只剥多余部分
        self.assertEqual(
            rules_mod.extract_hash_tags(text.replace("？ ", "？。 "), expected_tag=exp), [exp]
        )
        # 其他标签仍正常剥离尾部标点
        self.assertEqual(rules_mod.extract_hash_tags("正文 #别的标题？", expected_tag=exp), ["#别的标题"])
        # ！结尾同理
        exp2 = "#交易之声：你的经验值得被听到！"
        self.assertEqual(
            rules_mod.extract_hash_tags("正文 #交易之声：你的经验值得被听到！", expected_tag=exp2),
            [exp2],
        )

    def test_gate_flags_tag_mismatch_when_question_mark_missing(self):
        with temp_env() as (_root, cfg, conn):
            text = (
                "BTC 今天 16:00 的结算刚过。\n\n"
                "所以 #美股资产年终复盘：2027第一波行情花落谁家 这个题。\n\n"
                "⚠️ 个人观点，不构成投资建议，盈亏自负。"
            )
            pid = insert_post(
                conn,
                post_date="2026-12-25",
                status="drafted",
                draft_text=text,
                ending_type="陈述",
                has_images=0,
                topic_source="热点",
                topic_title="美股资产年终复盘：2027第一波行情花落谁家？",
            )
            res = pipeline_mod.run_gate(conn, cfg, pid, check_topic_online=False)
            self.assertFalse(res["passed"])
            joined = "; ".join(res["errors"])
            self.assertIn("正文未原样包含登记话题标签", joined)
            self.assertIn("正文话题标签与登记话题不一致", joined)


# ===========================================================================
# P1-1 发布 actual_at 刷新
# ===========================================================================

class TestActualAtFreshness(unittest.TestCase):
    def test_scheduler_refreshes_now_before_publish(self):
        with temp_env() as (_root, cfg, conn):
            tick_start = parse_datetime("2026-12-25T19:00:00+08:00")
            publish_at = tick_start + timedelta(minutes=11)
            state = {"now": tick_start}
            insert_post(
                conn,
                post_date="2026-12-25",
                status="ready",
                target_at="2026-12-25T18:55:00+08:00",
                final_text="BTC 测试正文。\n\n⚠️ 个人观点，不构成投资建议，盈亏自负。",
                has_images=0,
                ending_type="陈述",
            )
            for task in ("health", "collect", "replies", "plan"):
                dbmod.set_setting(conn, f"last_run_{task}", "2026-12-25T19:00:00+08:00")
            seen = {}

            def fake_metrics(conn_, cfg_, **ctx):
                # 模拟长 prepare/前置步骤耗时 11 分钟
                state["now"] = publish_at
                return {"status": "ok"}

            def fake_publish(conn_, cfg_, **ctx):
                seen["now"] = ctx.get("now")
                return {"status": "published", "post_id": ctx.get("post_id"), "actual_at": ctx.get("now")}

            steps = {
                "health": lambda c, cf, **k: {"status": "ok"},
                "collect": lambda c, cf, **k: {"status": "ok"},
                "metrics": fake_metrics,
                "replies": lambda c, cf, **k: {"status": "ok"},
                "publish": fake_publish,
            }
            with patch.object(scheduler_mod, "_wall_now", side_effect=lambda cfg_: state["now"]):
                res = scheduler_mod.tick(conn, cfg, llm=object(), steps=steps)
            self.assertIn("publish", res["executed"])
            self.assertEqual(seen.get("now"), "2026-12-25T19:11:00+08:00")
            self.assertNotEqual(seen.get("now"), "2026-12-25T19:00:00+08:00")

    def test_publisher_actual_at_uses_publish_completion_clock(self):
        with temp_env() as (_root, cfg, conn):
            auto_settings(conn)
            start = parse_datetime("2026-12-25T19:00:00+08:00")
            done = start + timedelta(minutes=2)
            state = {"now": start}

            def on_publish():
                state["now"] = done

            pid = ready_post(conn)
            with patch.object(publisher_mod, "_wall_now", side_effect=lambda cfg_: state["now"]):
                res = publisher_mod.publish_post(
                    conn, cfg, pid, runner=FakeRunner(on_publish=on_publish),
                    api_client=FakeApi(), health_checker=good_health_checker,
                    readback_delay_sec=0,
                )
            self.assertEqual(res["status"], "published")
            row = conn.execute("SELECT actual_at FROM posts WHERE id=?", (pid,)).fetchone()
            self.assertEqual(row["actual_at"], "2026-12-25T19:02:00+08:00")
            self.assertNotEqual(row["actual_at"], "2026-12-25T19:00:00+08:00")


# ===========================================================================
# P1-2 回读 52001 退避重试 + metrics 清理假报错
# ===========================================================================

class TestReadbackRetryAndMetricsCleanup(unittest.TestCase):
    def _publishing_error(self):
        return RuntimeError("OrbitAPIError: OKX 接口错误 /priapi/v5/content/public/detail: code=52001 msg=帖子发布中，请稍后再试")

    def test_publisher_readback_retries_52001_then_succeeds(self):
        with temp_env() as (_root, cfg, conn):
            auto_settings(conn)
            pid = ready_post(conn)
            err = self._publishing_error()
            api = FakeApi(detail_errors=[err, err, None])
            sleeps = []
            res = publisher_mod.publish_post(
                conn, cfg, pid, runner=FakeRunner(), api_client=api,
                health_checker=good_health_checker, readback_delay_sec=0,
                now=NOW, sleep_fn=sleeps.append,
            )
            self.assertEqual(res["status"], "published")
            self.assertEqual(res["readback_retries"], 2)
            self.assertEqual(len(api.detail_calls), 3)
            self.assertEqual(sleeps, [5.0, 15.0])
            self.assertIsNone(res["readback_error"])
            row = conn.execute("SELECT status, last_error FROM posts WHERE id=?", (pid,)).fetchone()
            self.assertEqual(row["status"], "published")
            self.assertIsNone(row["last_error"])

    def test_publisher_readback_52001_persists_error_after_all_retries(self):
        with temp_env() as (_root, cfg, conn):
            auto_settings(conn)
            pid = ready_post(conn)
            api = FakeApi(detail_errors=[self._publishing_error() for _ in range(4)])
            sleeps = []
            res = publisher_mod.publish_post(
                conn, cfg, pid, runner=FakeRunner(), api_client=api,
                health_checker=good_health_checker, readback_delay_sec=0,
                now=NOW, sleep_fn=sleeps.append,
            )
            self.assertEqual(res["status"], "published")
            self.assertEqual(len(api.detail_calls), 4)
            self.assertEqual(sleeps, [5.0, 15.0, 30.0])
            self.assertIn("52001", res["readback_error"] or "")
            row = conn.execute("SELECT last_error FROM posts WHERE id=?", (pid,)).fetchone()
            self.assertIn("回读失败", row["last_error"])
            self.assertIn("52001", row["last_error"])

    def test_publisher_readback_non_transient_error_not_retried(self):
        with temp_env() as (_root, cfg, conn):
            auto_settings(conn)
            pid = ready_post(conn)
            api = FakeApi(detail_errors=[RuntimeError("mock other error")])
            sleeps = []
            res = publisher_mod.publish_post(
                conn, cfg, pid, runner=FakeRunner(), api_client=api,
                health_checker=good_health_checker, readback_delay_sec=0,
                now=NOW, sleep_fn=sleeps.append,
            )
            self.assertEqual(res["status"], "published")
            self.assertEqual(len(api.detail_calls), 1)
            self.assertEqual(sleeps, [])
            self.assertIn("mock other error", res["readback_error"] or "")

    def test_metrics_clears_transient_readback_error_after_success(self):
        with temp_env() as (_root, cfg, conn):
            pid_bad = insert_post(
                conn,
                post_date="2026-12-25",
                status="published",
                content_id="C43",
                actual_at="2026-12-25T15:31:00+08:00",
                last_error="回读失败：OrbitAPIError: code=52001 msg=帖子发布中，请稍后再试",
                topic_id=None,
                topic_title=None,
            )
            pid_other = insert_post(
                conn,
                post_date="2026-12-25",
                status="published",
                content_id="C43B",
                actual_at="2026-12-25T15:32:00+08:00",
                last_error="真实错误：登录态失效",
                topic_id=None,
                topic_title=None,
            )
            api = FakeApi(detail={
                "viewCount": 10, "likeCount": 1, "commentNum": 0, "quoteCount": 0,
                "reviewState": 2, "topics": [], "contentList": [],
            })
            res = metrics_mod.run_metrics(
                conn, cfg, all_posts=True, now=NOW, api_client=api, include_comments=False,
            )
            self.assertEqual(res["status"], "ok")
            r1 = conn.execute("SELECT last_error FROM posts WHERE id=?", (pid_bad,)).fetchone()
            r2 = conn.execute("SELECT last_error FROM posts WHERE id=?", (pid_other,)).fetchone()
            self.assertIsNone(r1["last_error"])
            self.assertEqual(r2["last_error"], "真实错误：登录态失效")


# ===========================================================================
# P1-3 collect 失败冷却 + 租约 + prepare 重试一致性
# ===========================================================================

class TestCollectBackoffLeaseAndPrepareRetry(unittest.TestCase):
    def test_collect_failure_cools_down_15min_instead_of_90min(self):
        with temp_env() as (_root, cfg, conn):
            dbmod.set_setting(conn, "last_run_collect", "2026-12-25T09:30:00+08:00")
            for task in ("health", "metrics", "replies", "plan", "digest"):
                dbmod.set_setting(conn, f"last_run_{task}", "2026-12-25T11:20:00+08:00")
            attempts = []

            def failing_collect(conn_, cfg_, **ctx):
                attempts.append(ctx.get("now"))
                return {"status": "error", "error": "proxy SSL EOF", "errors": ["proxy SSL EOF"]}

            def ok_step(conn_, cfg_, **ctx):
                return {"status": "ok"}

            steps = {
                "health": ok_step, "metrics": ok_step, "replies": ok_step,
                "plan": ok_step, "publish": ok_step, "collect": failing_collect,
            }
            res1 = scheduler_mod.tick(
                conn, cfg, now="2026-12-25T11:20:00+08:00", llm=object(), steps=steps,
            )
            self.assertIn("collect", res1["executed"])
            self.assertEqual(attempts, ["2026-12-25T11:20:00+08:00"])
            # 失败不写 last_run_collect（不占满 90 分钟周期），记录失败时刻
            self.assertEqual(
                dbmod.get_setting(conn, "last_run_collect"),
                "2026-12-25T09:30:00+08:00",
            )
            self.assertEqual(
                dbmod.get_setting(conn, "last_collect_error_at"),
                "2026-12-25T11:20:00+08:00",
            )
            # 2 分钟后仍在冷却期
            res2 = scheduler_mod.tick(
                conn, cfg, now="2026-12-25T11:22:00+08:00", llm=object(), steps=steps,
            )
            self.assertNotIn("collect", res2["executed"])
            self.assertTrue(str(res2["skipped"].get("collect", "")).startswith("collect_retry_wait"))

            # 16 分钟后冷却结束，自动重试；成功写 last_run_collect 并清掉失败标记
            steps_ok = dict(steps)
            steps_ok["collect"] = ok_step
            res3 = scheduler_mod.tick(
                conn, cfg, now="2026-12-25T11:36:00+08:00", llm=object(), steps=steps_ok,
            )
            self.assertIn("collect", res3["executed"])
            self.assertEqual(dbmod.get_setting(conn, "last_run_collect"), "2026-12-25T11:36:00+08:00")
            self.assertEqual(dbmod.get_setting(conn, "last_collect_error_at"), "")

    def test_default_lease_extended_to_1800s(self):
        self.assertGreaterEqual(scheduler_mod.DEFAULT_LEASE_SEC, 1800)
        with temp_env() as (_root, cfg, conn):
            now_dt = parse_datetime(NOW)
            acquired, until, _prev = scheduler_mod._acquire_lock(
                conn, now_dt, scheduler_mod.DEFAULT_LEASE_SEC, NOW,
            )
            self.assertTrue(acquired)
            self.assertEqual(until, "2026-12-25T19:30:00+08:00")

    def test_prepare_retry_consistent_with_alert_and_selector(self):
        with temp_env() as (_root, cfg, conn):
            now_s = "2026-12-25T20:00:00+08:00"
            now_dt = parse_datetime(now_s)
            pid = insert_post(
                conn,
                post_date="2026-12-25",
                status="planned",
                target_at="2026-12-25T20:20:00+08:00",
                summary="重试测试",
            )
            picked = scheduler_mod._select_prepare_post(conn, cfg, now_dt)
            self.assertIsNotNone(picked)
            self.assertEqual(int(picked["id"]), pid)

            err_res = {
                "status": "error", "post_id": pid, "post_status": "planned",
                "failed_step": "outline", "error": "LLM 超时",
            }
            out1 = scheduler_mod._handle_prepare_failure(conn, cfg, now_dt, now_s, err_res, {"post_id": pid})
            self.assertTrue(out1["retried"])
            self.assertEqual(dbmod.get_setting(conn, f"prepare_retry_count:{pid}"), "1")
            # planned 状态同样计入重试次数；这一次重试仍会被选中
            row = conn.execute("SELECT status FROM posts WHERE id=?", (pid,)).fetchone()
            self.assertEqual(row["status"], "planned")
            self.assertIsNotNone(scheduler_mod._select_prepare_post(conn, cfg, now_dt))

            # 重试再失败：告警说“不再自动重试”，selector 也同步不再选中
            now_s2 = "2026-12-25T20:06:00+08:00"
            out2 = scheduler_mod._handle_prepare_failure(
                conn, cfg, parse_datetime(now_s2), now_s2, err_res, {"post_id": pid},
            )
            self.assertFalse(out2["retried"])
            self.assertIsNone(scheduler_mod._select_prepare_post(conn, cfg, now_dt))
            alert = conn.execute("SELECT body FROM alerts ORDER BY id DESC LIMIT 1").fetchone()
            self.assertIn("不再自动重试", alert["body"])

            # 人工 reset_planned 清掉标记后可重新被自动选中
            actions_mod.update_post_action(conn, pid, "reset_planned")
            picked2 = scheduler_mod._select_prepare_post(conn, cfg, now_dt)
            self.assertIsNotNone(picked2)
            self.assertEqual(int(picked2["id"]), pid)


# ===========================================================================
# P2-1 轮转文件日志
# ===========================================================================

class TestFileLogging(unittest.TestCase):
    def _remove_file_handlers(self):
        target = logging.getLogger("automation")
        for handler in list(target.handlers):
            if getattr(handler, "_okx_rotating_file_handler", False):
                target.removeHandler(handler)
                try:
                    handler.close()
                except Exception:  # noqa: BLE001
                    pass

    def tearDown(self):
        self._remove_file_handlers()

    def test_setup_file_logging_writes_rotating_utf8_log(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = make_config(Path(td))
            handler = setup_file_logging(cfg, "automation")
            self.assertIsNotNone(handler)
            self.assertIsInstance(handler, RotatingFileHandler)
            self.assertEqual(handler.maxBytes, 5 * 1024 * 1024)
            self.assertEqual(handler.backupCount, 5)
            logging.getLogger("automation.test_1225").info("中文日志写入测试 mark-1225")
            log_path = Path(cfg.log_dir) / "automation.log"
            self.assertTrue(log_path.is_file())
            content = log_path.read_text(encoding="utf-8")
            self.assertIn("中文日志写入测试 mark-1225", content)

            # 幂等：重复调用只保留 1 个文件 handler
            setup_file_logging(cfg, "automation")
            marked = [
                h for h in logging.getLogger("automation").handlers
                if getattr(h, "_okx_rotating_file_handler", False)
            ]
            self.assertEqual(len(marked), 1)

    def test_tick_writes_start_end_and_error_logs(self):
        with temp_env() as (_root, cfg, conn):
            for task in ("collect", "metrics", "replies", "plan"):
                dbmod.set_setting(conn, f"last_run_{task}", NOW)

            def boom(conn_, cfg_, **ctx):
                raise RuntimeError("mock boom")

            steps = {
                "health": boom,
                "collect": lambda c, cf, **k: {"status": "ok"},
                "metrics": lambda c, cf, **k: {"status": "ok"},
                "replies": lambda c, cf, **k: {"status": "ok"},
            }
            scheduler_mod.tick(conn, cfg, now=NOW, llm=object(), steps=steps)
            log_path = Path(cfg.log_dir) / "automation.log"
            self.assertTrue(log_path.is_file())
            content = log_path.read_text(encoding="utf-8")
            self.assertIn("tick 开始", content)
            self.assertIn("任务开始：health", content)
            self.assertIn("mock boom", content)
            self.assertIn("tick 结束", content)


# ===========================================================================
# P2-2 Chrome 按需未启动降噪
# ===========================================================================

class TestChromeOnDemandHealth(unittest.TestCase):
    def test_check_chrome_unreachable_is_info_on_demand(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = make_config(Path(td), env={"OKX_CDP_URL": "http://127.0.0.1:1"})
            res = health_mod.check_chrome(cfg, timeout=0.3)
            self.assertEqual(res["name"], "chrome_cdp")
            self.assertEqual(res["status"], "info")
            self.assertIn("按需", res["detail"])
            self.assertTrue(res["raw"].get("on_demand"))

    def test_run_health_chrome_off_is_not_warn_but_real_login_fault_still_alerts(self):
        with temp_env() as (_root, cfg, conn):
            cfg.cdp_url = "http://127.0.0.1:1"

            class FakeOkApi:
                def topic_list(self, size=1):
                    return {"contentTopicList": [{"id": "1", "title": "话题"}]}

            def ok_whoami(cfg_):
                return {
                    "returncode": 0,
                    "output": "uid=1 authorId=2\n结论：可通过 OrbitGuard 门禁，可发帖 ✅\n",
                    "error": None,
                }

            res = health_mod.run_health(
                conn, cfg, api_client=FakeOkApi(), whoami_runner=ok_whoami, timeout_chrome=0.3,
            )
            by_name = {c["name"]: c for c in res["checks"]}
            self.assertEqual(by_name["chrome_cdp"]["status"], "info")
            self.assertEqual(by_name["proxy_api"]["status"], "ok")
            self.assertEqual(by_name["orbit_login"]["status"], "ok")
            # Chrome 按需未启动不再把整体健康拖成 warn
            self.assertEqual(res["status"], "ok")
            # system_health 表约束只允许 ok/warn/error：info 按 ok 落库，raw 保留 on_demand 标记
            row = conn.execute(
                "SELECT status, raw_json, detail FROM system_health "
                "WHERE check_name='chrome_cdp' ORDER BY id DESC LIMIT 1"
            ).fetchone()
            self.assertEqual(row["status"], "ok")
            self.assertIn("on_demand", row["raw_json"])
            self.assertIn("按需", row["detail"])
            self.assertIn(
                "按需",
                tg_bot_mod._describe_health_check({
                    "name": "chrome_cdp", "status": "ok",
                    "detail": row["detail"], "raw": json.loads(row["raw_json"]),
                }),
            )

            # 真实登录故障仍保留 error 告警
            def bad_whoami(cfg_):
                return {
                    "returncode": 2,
                    "output": "未登录 OKX\n错误：805 Token verification failed",
                    "error": None,
                }

            res2 = health_mod.run_health(
                conn, cfg, api_client=FakeOkApi(), whoami_runner=bad_whoami, timeout_chrome=0.3,
            )
            by2 = {c["name"]: c for c in res2["checks"]}
            self.assertEqual(by2["orbit_login"]["status"], "error")
            self.assertEqual(res2["status"], "error")


if __name__ == "__main__":
    unittest.main()
