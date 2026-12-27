# -*- coding: utf-8 -*-
"""阶段 5 自动化测试：图片校验、发布门禁与幂等发布、评论分类与延迟回复、复盘摘要、调度器（全离线）。"""

import json
import random
import tempfile
import time
import unittest
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from automation import capture as capture_mod
from automation import db as dbmod
from automation import digest as digest_mod
from automation import health as health_mod
from automation import media as media_mod
from automation import notify_tg as notify_tg_mod
from automation import pipeline as pipeline_mod
from automation import publisher as publisher_mod
from automation import replies as replies_mod
from automation import scheduler as scheduler_mod
from automation import tg_bot as tg_bot_mod
from automation import traffic as traffic_mod
from automation.config import load_config, parse_datetime, to_iso
from automation.llm import LLMResult


def make_config(tmp: Path, env=None):
    merged = {"OKX_TZ": "Asia/Shanghai", "OKX_PROXY": "direct"}
    if env:
        merged.update(env)
    return load_config(root_dir=tmp, env=merged, use_dotenv=False)


@contextmanager
def temp_env(env=None):
    """临时目录 + 配置 + 已初始化 SQLite 连接（with 退出前关闭连接，避免 Windows WinError 32）。"""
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


def insert_comment(conn, comment_id, text, **fields):
    data = {
        "content_id": "999",
        "comment_id": comment_id,
        "author_name": "测试用户",
        "text": text,
        "comment_time": "2026-12-25T09:00:00+08:00",
        "classification": "unclassified",
        "action": "new",
        "created_at": "2026-12-25T09:00:00+08:00",
        "updated_at": "2026-12-25T09:00:00+08:00",
    }
    data.update(fields)
    keys = list(data.keys())
    sql = f"INSERT INTO comments({', '.join(keys)}) VALUES ({', '.join('?' for _ in keys)})"
    cur = conn.execute(sql, [data[k] for k in keys])
    conn.commit()
    return int(cur.lastrowid)


# ---------------------------------------------------------------------------
# 测试图片字节构造（只构造文件头，足够让解析器读取宽高）
# ---------------------------------------------------------------------------

def png_bytes(width=400, height=300):
    return (
        b"\x89PNG\r\n\x1a\n"
        + (13).to_bytes(4, "big")
        + b"IHDR"
        + int(width).to_bytes(4, "big")
        + int(height).to_bytes(4, "big")
        + b"\x08\x06\x00\x00\x00"
        + b"\x00\x00\x00\x00"
    )


def jpeg_bytes(width=800, height=600):
    return (
        b"\xff\xd8"
        + b"\xff\xe0" + (16).to_bytes(2, "big") + b"JFIF\x00" + b"\x00" * 9
        + b"\xff\xc0" + (17).to_bytes(2, "big") + b"\x08"
        + int(height).to_bytes(2, "big")
        + int(width).to_bytes(2, "big")
        + b"\x03" + b"\x00" * 9
    )


def webp_vp8x_bytes(width=640, height=480):
    data = bytearray(30)
    data[0:4] = b"RIFF"
    data[4:8] = (22).to_bytes(4, "little")
    data[8:12] = b"WEBP"
    data[12:16] = b"VP8X"
    data[16:20] = (10).to_bytes(4, "little")
    data[20] = 0
    data[24:27] = (int(width) - 1).to_bytes(3, "little")
    data[27:30] = (int(height) - 1).to_bytes(3, "little")
    return bytes(data)


class FakeRunner:
    """记录命令并按参数返回脚本化结果的 runner。"""

    def __init__(self, *, dry_output=None, publish_output=None, publish_rc=0,
                 comment_output='{"ok": true}', comment_rc=0):
        self.dry_output = dry_output
        self.publish_output = publish_output
        self.publish_rc = publish_rc
        self.comment_output = comment_output
        self.comment_rc = comment_rc
        self.calls = []

    def __call__(self, cmd, cwd=None, env=None, timeout=None):
        self.calls.append(list(cmd))
        if "--dry-run" in cmd:
            out = self.dry_output
            if out is None:
                out = json.dumps({
                    "content": "x",
                    "contentTags": {"hashTagList": [{"tag": "#测试话题标题", "activityKey": "T1"}]},
                }, ensure_ascii=False) + "\n(dry-run：未发送)"
            return SimpleNamespace(returncode=0, stdout=out, stderr="")
        if "comment" in cmd:
            return SimpleNamespace(returncode=self.comment_rc, stdout=self.comment_output, stderr="")
        if "post" in cmd:
            out = self.publish_output
            if out is None:
                out = '== 响应 ==\n{"ok": true, "data": {"contentId": "999"}}\ncontentId=999\n'
            return SimpleNamespace(returncode=self.publish_rc, stdout=out, stderr="")
        return SimpleNamespace(returncode=1, stdout="", stderr="unexpected command")


class FakeApi:
    def __init__(self, *, topic_alive=True, detail=None, detail_raises=False):
        self.topic_alive = topic_alive
        self.detail = detail
        self.detail_raises = detail_raises
        self.topic_calls = []
        self.detail_calls = []

    def topic_info(self, topic_id):
        self.topic_calls.append(topic_id)
        if self.topic_alive:
            return {"id": topic_id, "title": "测试话题标题"}
        return {}

    def content_detail(self, content_id):
        self.detail_calls.append(content_id)
        if self.detail_raises:
            raise RuntimeError("mock detail 0x?" )
        if self.detail is not None:
            return self.detail
        return {
            "viewCount": 100,
            "likeCount": 5,
            "commentNum": 2,
            "quoteCount": 1,
            "reviewState": 2,
            "topics": [{"id": "T1", "title": "测试话题标题"}],
            "contentList": [{"contentId": str(content_id)}],
        }


GOOD_HEALTH = {
    "name": "orbit_login",
    "status": "ok",
    "detail": "已登录，可发帖（canPost=True）",
    "raw": {"logged_in": True, "token_invalid_805": False, "can_post": True},
}


def good_health_checker(cfg):
    return GOOD_HEALTH


class ScriptedLLM:
    def __init__(self, *, json_responses=None, text_responses=None, fail_text=False):
        self.json_responses = list(json_responses or [])
        self.text_responses = list(text_responses or [])
        self.fail_text = fail_text
        self.calls = []

    def generate_json(self, prompt, system="", effort=None, timeout=None, max_repairs=2):
        self.calls.append({"method": "generate_json", "prompt": prompt, "system": system, "effort": effort})
        return self.json_responses.pop(0) if self.json_responses else {}

    def generate_text(self, prompt, system="", effort=None, timeout=None, retries=2):
        self.calls.append({"method": "generate_text", "prompt": prompt, "system": system, "effort": effort})
        if self.fail_text:
            raise RuntimeError("mock llm down")
        text = self.text_responses.pop(0) if self.text_responses else "谢谢交流，我先盯一下盘面。"
        return LLMResult(text=str(text), backend="claude_cli", effort=effort or "max", duration_ms=1)


# ===========================================================================
# 1. media
# ===========================================================================

class TestMedia(unittest.TestCase):
    def test_parse_image_headers_png_jpeg_webp(self):
        self.assertEqual(
            media_mod.parse_image_header(png_bytes(400, 300)),
            {"format": "PNG", "width": 400, "height": 300},
        )
        self.assertEqual(
            media_mod.parse_image_header(jpeg_bytes(800, 600)),
            {"format": "JPEG", "width": 800, "height": 600},
        )
        self.assertEqual(
            media_mod.parse_image_header(webp_vp8x_bytes(640, 480)),
            {"format": "WEBP", "width": 640, "height": 480},
        )
        self.assertIsNone(media_mod.parse_image_header(b"not an image"))
        self.assertIsNone(media_mod.parse_image_header(b""))

    def test_validate_images_ok_and_bad_cases(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ok_png = root / "ok.png"
            ok_png.write_bytes(png_bytes(400, 300))
            ok_jpg = root / "ok.jpg"
            ok_jpg.write_bytes(jpeg_bytes(800, 600))
            small = root / "small.png"
            small.write_bytes(png_bytes(100, 50))
            empty = root / "empty.png"
            empty.write_bytes(b"")
            bad = root / "bad.bin"
            bad.write_bytes(b"hello world not image")
            big = root / "big.png"
            big.write_bytes(png_bytes(400, 300) + b"\x00" * 500)

            res = media_mod.validate_images([str(ok_png), str(ok_jpg)], base_dir=root)
            self.assertTrue(res["ok"])
            self.assertEqual(len(res["items"]), 2)
            self.assertEqual(res["items"][0]["format"], "PNG")
            self.assertEqual(res["items"][1]["width"], 800)
            self.assertEqual(res["errors"], [])

            res_missing = media_mod.validate_images([str(root / "missing.png")], base_dir=root)
            self.assertFalse(res_missing["ok"])
            self.assertTrue(any("不存在" in e for e in res_missing["errors"]))

            res_empty = media_mod.validate_images([empty])
            self.assertFalse(res_empty["ok"])
            self.assertTrue(any("0 字节" in e or "为空" in e for e in res_empty["errors"]))

            res_big = media_mod.validate_images([big], max_bytes=100)
            self.assertFalse(res_big["ok"])
            self.assertTrue(any("过大" in e for e in res_big["errors"]))

            res_small = media_mod.validate_images([small])
            self.assertFalse(res_small["ok"])
            self.assertTrue(any("宽度不足" in e for e in res_small["errors"]))
            self.assertTrue(any("高度不足" in e for e in res_small["errors"]))

            res_bad = media_mod.validate_images([bad])
            self.assertFalse(res_bad["ok"])
            self.assertTrue(any("无法识别" in e for e in res_bad["errors"]))

            # 相对路径按 base_dir 解析
            rel = media_mod.validate_images(["ok.png"], base_dir=root)
            self.assertTrue(rel["ok"])
            # 空列表通过
            self.assertTrue(media_mod.validate_images([])["ok"])

    def test_parse_image_paths_safe(self):
        self.assertEqual(media_mod.parse_image_paths(None), [])
        self.assertEqual(media_mod.parse_image_paths({}), [])
        self.assertEqual(
            media_mod.parse_image_paths({"image_paths_json": '["drafts/img/a.png", "drafts/img/b.png"]'}),
            ["drafts/img/a.png", "drafts/img/b.png"],
        )
        self.assertEqual(
            media_mod.parse_image_paths({"image_paths_json": '[{"path": "a.png"}, {"file": "b.png"}]'}),
            ["a.png", "b.png"],
        )
        self.assertEqual(media_mod.parse_image_paths({"image_paths_json": "not-json"}), [])
        self.assertEqual(media_mod.parse_image_paths({"image_paths_json": '"just string"'}), [])
        self.assertEqual(media_mod.parse_image_paths({"image_paths_json": None}), [])
        self.assertEqual(
            media_mod.parse_image_paths({"image_paths_json": '["a.png", "a.png", "", 123]'}),
            ["a.png"],
        )


# ===========================================================================
# 2. publisher
# ===========================================================================

VALID_TEXT = (
    "BTC 回到 47,000，我没追这根反弹。\n\n"
    "$BTC 我现在空仓，先看 46,000 守不守得住。\n\n"
    "$BTC #测试话题标题\n\n"
    "⚠️ 个人观点，不构成投资建议，盈亏自负。"
)

NOW = "2026-12-25T10:00:00+08:00"


class TestPublisher(unittest.TestCase):
    def _ready_post(self, conn, **overrides):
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

    def _auto_settings(self, conn):
        dbmod.set_setting(conn, "paused", "0")
        dbmod.set_setting(conn, "publish_mode", "auto")
        dbmod.set_setting(conn, "auto_reply_enabled", "0")
        dbmod.set_setting(conn, "quiet_start", "00:00")
        dbmod.set_setting(conn, "quiet_end", "07:30")
        dbmod.set_setting(conn, "min_interval_min", "25")

    def test_gate_paused(self):
        with temp_env() as (root, cfg, conn):
            self._auto_settings(conn)
            dbmod.set_setting(conn, "paused", "1")
            pid = self._ready_post(conn)
            runner = FakeRunner()
            res = publisher_mod.publish_post(
                conn, cfg, pid, runner=runner, api_client=FakeApi(),
                health_checker=good_health_checker, readback_delay_sec=0, now=NOW,
            )
            self.assertEqual(res["status"], "blocked")
            self.assertEqual(res["reason"], "paused")
            self.assertEqual(runner.calls, [])
            row = conn.execute("SELECT * FROM posts WHERE id=?", (pid,)).fetchone()
            self.assertEqual(row["status"], "ready")
            self.assertIsNone(row["publish_id"])

    def test_gate_publish_mode_and_force_publish(self):
        with temp_env() as (root, cfg, conn):
            self._auto_settings(conn)
            dbmod.set_setting(conn, "publish_mode", "draft_only")
            pid = self._ready_post(conn)
            runner = FakeRunner()
            res = publisher_mod.publish_post(
                conn, cfg, pid, runner=runner, api_client=FakeApi(),
                health_checker=good_health_checker, readback_delay_sec=0, now=NOW,
            )
            self.assertEqual(res["status"], "blocked")
            self.assertEqual(res["reason"], "publish_mode")
            self.assertEqual(runner.calls, [])

            res_force = publisher_mod.publish_post(
                conn, cfg, pid, force_publish=True, runner=runner, api_client=FakeApi(),
                health_checker=good_health_checker, readback_delay_sec=0, now=NOW,
            )
            self.assertEqual(res_force["status"], "published")
            self.assertTrue(res_force["ok"])

    def test_gate_status_and_empty_text(self):
        with temp_env() as (root, cfg, conn):
            self._auto_settings(conn)
            pid_planned = self._ready_post(conn, status="planned")
            res = publisher_mod.publish_post(
                conn, cfg, pid_planned, runner=FakeRunner(), api_client=FakeApi(),
                health_checker=good_health_checker, readback_delay_sec=0, now=NOW,
            )
            self.assertEqual(res["status"], "blocked")
            self.assertEqual(res["reason"], "status_not_ready")

            pid_empty = self._ready_post(conn, final_text="   ")
            res2 = publisher_mod.publish_post(
                conn, cfg, pid_empty, runner=FakeRunner(), api_client=FakeApi(),
                health_checker=good_health_checker, readback_delay_sec=0, now=NOW,
            )
            self.assertEqual(res2["status"], "blocked")
            self.assertEqual(res2["reason"], "final_text_empty")

    def test_gate_quiet_hours(self):
        with temp_env() as (root, cfg, conn):
            self._auto_settings(conn)
            pid = self._ready_post(conn)
            runner = FakeRunner()
            res = publisher_mod.publish_post(
                conn, cfg, pid, runner=runner, api_client=FakeApi(),
                health_checker=good_health_checker, readback_delay_sec=0,
                now="2026-12-25T03:10:00+08:00",
            )
            self.assertEqual(res["status"], "blocked")
            self.assertEqual(res["reason"], "quiet_hours")
            self.assertEqual(runner.calls, [])
            self.assertTrue(publisher_mod.is_quiet_hours(parse_datetime("2026-12-25T03:00:00+08:00"), "00:00", "07:30"))
            self.assertFalse(publisher_mod.is_quiet_hours(parse_datetime("2026-12-25T08:00:00+08:00"), "00:00", "07:30"))
            # 跨零点静默
            self.assertTrue(publisher_mod.is_quiet_hours(parse_datetime("2026-12-25T23:30:00+08:00"), "22:00", "07:00"))

    def test_gate_min_interval_floor_15(self):
        with temp_env() as (root, cfg, conn):
            self._auto_settings(conn)
            insert_post(
                conn, post_date="2026-12-25", status="published",
                actual_at="2026-12-25T09:50:00+08:00", final_text="旧帖",
            )
            pid = self._ready_post(conn)
            runner = FakeRunner()
            res = publisher_mod.publish_post(
                conn, cfg, pid, runner=runner, api_client=FakeApi(),
                health_checker=good_health_checker, readback_delay_sec=0, now=NOW,
            )
            self.assertEqual(res["status"], "blocked")
            self.assertEqual(res["reason"], "min_interval")
            self.assertEqual(runner.calls, [])

            # min_interval_min 很小时仍受 15 分钟硬下限约束
            dbmod.set_setting(conn, "min_interval_min", "5")
            res2 = publisher_mod.publish_post(
                conn, cfg, pid, runner=runner, api_client=FakeApi(),
                health_checker=good_health_checker, readback_delay_sec=0, now=NOW,
            )
            self.assertEqual(res2["status"], "blocked")
            self.assertEqual(res2["reason"], "min_interval")

            # 30 分钟前发过 → 通过门禁
            conn.execute(
                "UPDATE posts SET actual_at = ? WHERE status='published'",
                ("2026-12-25T09:30:00+08:00",),
            )
            conn.commit()
            res3 = publisher_mod.publish_post(
                conn, cfg, pid, runner=runner, api_client=FakeApi(),
                health_checker=good_health_checker, readback_delay_sec=0, now=NOW,
            )
            self.assertEqual(res3["status"], "published")

    def test_gate_image_invalid(self):
        with temp_env() as (root, cfg, conn):
            self._auto_settings(conn)
            pid = self._ready_post(
                conn, has_images=1,
                image_paths_json=json.dumps(["drafts/img/missing.png"]),
            )
            runner = FakeRunner()
            res = publisher_mod.publish_post(
                conn, cfg, pid, runner=runner, api_client=FakeApi(),
                health_checker=good_health_checker, readback_delay_sec=0, now=NOW,
            )
            self.assertEqual(res["status"], "blocked")
            self.assertEqual(res["reason"], "image_invalid")
            self.assertTrue(any("不存在" in e for e in res["errors"]))
            self.assertEqual(runner.calls, [])

    def test_gate_login_invalid_keeps_ready_and_alerts(self):
        with temp_env() as (root, cfg, conn):
            self._auto_settings(conn)
            pid = self._ready_post(conn)
            bad_health = lambda cfg_: {
                "name": "orbit_login",
                "status": "error",
                "detail": "未登录 OKX（805 Token verification failed）",
                "raw": {"logged_in": False, "token_invalid_805": True, "can_post": None},
            }
            runner = FakeRunner()
            res = publisher_mod.publish_post(
                conn, cfg, pid, runner=runner, api_client=FakeApi(),
                health_checker=bad_health, readback_delay_sec=0, now=NOW,
            )
            self.assertEqual(res["status"], "blocked")
            self.assertEqual(res["reason"], "login_invalid")
            self.assertEqual(runner.calls, [])
            row = conn.execute("SELECT * FROM posts WHERE id=?", (pid,)).fetchone()
            self.assertEqual(row["status"], "ready")
            self.assertIsNone(row["publish_id"])
            self.assertIsNotNone(row["last_error"])
            alerts = conn.execute("SELECT * FROM alerts").fetchall()
            self.assertEqual(len(alerts), 1)
            self.assertIn("login", alerts[0]["dedupe_key"])
            self.assertEqual(res["alerts_created"], 1)

            # canPost=False 同样拦截并保留 ready
            blocked_health = lambda cfg_: {
                "name": "orbit_login", "status": "warn",
                "detail": "已登录但被 OrbitGuard 门禁拦截：KYC_NOT_PASS",
                "raw": {"logged_in": True, "token_invalid_805": False, "can_post": False},
            }
            res2 = publisher_mod.publish_post(
                conn, cfg, pid, runner=runner, api_client=FakeApi(),
                health_checker=blocked_health, readback_delay_sec=0, now=NOW,
            )
            self.assertEqual(res2["status"], "blocked")
            self.assertEqual(res2["reason"], "cannot_post")
            row2 = conn.execute("SELECT status FROM posts WHERE id=?", (pid,)).fetchone()
            self.assertEqual(row2["status"], "ready")

    def test_publish_login_invalid_keeps_chrome_and_marks_wait(self):
        # 真实发布路径（确保 Chrome 可用）：登录失效 → 不关 Chrome + 进入等待登录状态
        with temp_env() as (root, cfg, conn):
            self._auto_settings(conn)
            pid = self._ready_post(conn)
            started, stopped = [], []
            state = {"running": False}

            def starter(cfg_):
                started.append(1)
                state["running"] = True

            def checker(cfg_):
                return state["running"]

            bad_health = lambda cfg_: {
                "name": "orbit_login",
                "status": "error",
                "detail": "未登录 OKX（805 Token verification failed）",
                "raw": {"logged_in": False, "token_invalid_805": True, "can_post": None},
            }
            res = publisher_mod.publish_post(
                conn, cfg, pid, runner=FakeRunner(), api_client=FakeApi(),
                health_checker=bad_health, readback_delay_sec=0, now=NOW,
                chrome_checker=checker, chrome_starter=starter,
                chrome_stopper=lambda c: stopped.append(1),
            )
            self.assertEqual(res["status"], "blocked")
            self.assertEqual(res["reason"], "login_invalid")
            self.assertEqual(started, [1])
            self.assertEqual(stopped, [])  # 不关 Chrome：留给用户登录
            wait = health_mod.get_login_wait(conn)
            self.assertIsNotNone(wait)
            self.assertTrue(wait["started_by_us"])
            self.assertEqual(wait["source"], f"publish:{pid}")
            self.assertIn("Chrome 已保留打开", " ".join(res["errors"]))
            row = conn.execute("SELECT status FROM posts WHERE id=?", (pid,)).fetchone()
            self.assertEqual(row["status"], "ready")

            # 下一次 tick 重试发布仍失败：不重置等待截止时间（避免永远超不了时）
            res_retry = publisher_mod.publish_post(
                conn, cfg, pid, runner=FakeRunner(), api_client=FakeApi(),
                health_checker=bad_health, readback_delay_sec=0,
                now="2026-12-25T10:05:00+08:00",
                chrome_checker=checker, chrome_stopper=lambda c: stopped.append(1),
            )
            self.assertEqual(res_retry["reason"], "login_invalid")
            wait_after = health_mod.get_login_wait(conn)
            self.assertEqual(wait_after["since"], wait["since"])
            self.assertEqual(wait_after["deadline"], wait["deadline"])
            self.assertEqual(stopped, [])

    def test_long_post_pending_approval_blocked_by_publish_gate(self):
        # 长文待审核：短帖自动发布门禁必须拦截（awaiting_approval），不能自动发出
        with temp_env() as (root, cfg, conn):
            self._auto_settings(conn)
            pid = self._ready_post(
                conn, post_kind="long", approval_status="pending",
                final_text="长文正文" * 150, article_title="测试长文标题",
            )
            runner = FakeRunner()
            res = publisher_mod.publish_post(
                conn, cfg, pid, runner=runner, api_client=FakeApi(),
                health_checker=good_health_checker, readback_delay_sec=0, now=NOW,
            )
            self.assertEqual(res["status"], "blocked")
            self.assertEqual(res["reason"], "awaiting_approval")
            self.assertEqual(runner.calls, [])
            row = conn.execute("SELECT status, approval_status FROM posts WHERE id=?", (pid,)).fetchone()
            self.assertEqual(row["status"], "ready")
            self.assertEqual(row["approval_status"], "pending")

    def test_publish_long_article_approve_flow_and_failures(self):
        class ArticleFakeRunner(FakeRunner):
            def __call__(self, cmd, cwd=None, env=None, timeout=None):
                self.calls.append(list(cmd))
                if "--dry-run" in cmd:
                    return SimpleNamespace(returncode=0, stdout="(dry-run：未发送)\n", stderr="")
                out = '== 响应 ==\n{"ok": true, "data": {"contentId": "999"}}\ncontentId=999\n'
                return SimpleNamespace(returncode=0, stdout=out, stderr="")

        with temp_env() as (root, cfg, conn):
            pid = self._ready_post(
                conn, post_kind="long", approval_status="pending",
                final_text="长文正文" * 150, article_title="年末最后一周清单",
                summary="年末清单：把关键位放进同一张表",
            )
            runner = ArticleFakeRunner()
            res = publisher_mod.publish_long_article(
                conn, cfg, pid, runner=runner, api_client=FakeApi(), now=NOW,
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["status"], "published")
            self.assertEqual(res["content_id"], "999")
            self.assertEqual(res["title"], "年末最后一周清单")
            # dry-run 与 --yes 两次调用，publish-id 复用同一个
            self.assertEqual(len(runner.calls), 2)
            self.assertIn("article", runner.calls[0])
            self.assertIn("--dry-run", runner.calls[0])
            self.assertIn("--yes", runner.calls[1])
            self.assertNotIn("--dry-run", runner.calls[1])
            pid_args = [
                c[c.index("--publish-id") + 1] for c in runner.calls if "--publish-id" in c
            ]
            self.assertEqual(len(pid_args), 2)
            self.assertEqual(pid_args[0], pid_args[1])
            row = conn.execute("SELECT * FROM posts WHERE id = ?", (pid,)).fetchone()
            self.assertEqual(row["status"], "published")
            self.assertEqual(row["approval_status"], "approved")
            self.assertEqual(row["content_id"], "999")
            self.assertEqual(row["publish_id"], pid_args[0])
            self.assertIsNotNone(row["actual_at"])
            steps = [r["step_name"] for r in conn.execute("SELECT step_name FROM step_runs").fetchall()]
            self.assertIn("publish_article", steps)

            # 重复点「通过」：幂等返回已发布，不再调用 runner
            calls_before = len(runner.calls)
            res2 = publisher_mod.publish_long_article(
                conn, cfg, pid, runner=runner, api_client=FakeApi(), now=NOW,
            )
            self.assertTrue(res2.get("already"))
            self.assertEqual(len(runner.calls), calls_before)

            # dry-run 失败：保持 ready/pending，返回 error
            pid2 = self._ready_post(
                conn, post_kind="long", approval_status="pending",
                final_text="另一篇长文正文" * 100, article_title="失败样例",
            )
            def failing_runner(cmd, cwd=None, env=None, timeout=None):
                return SimpleNamespace(returncode=1, stdout="", stderr="dry-run 模拟失败")
            res3 = publisher_mod.publish_long_article(
                conn, cfg, pid2, runner=failing_runner, api_client=FakeApi(), now=NOW,
            )
            self.assertFalse(res3["ok"])
            self.assertEqual(res3["status"], "error")
            self.assertIn("dry-run", res3["error"])
            row2 = conn.execute("SELECT status, approval_status FROM posts WHERE id = ?", (pid2,)).fetchone()
            self.assertEqual(row2["status"], "ready")
            self.assertEqual(row2["approval_status"], "pending")

            # 非待审核状态不能发布
            pid3 = self._ready_post(conn, post_kind="long", approval_status="rejected", final_text="长文" * 100)
            res4 = publisher_mod.publish_long_article(conn, cfg, pid3, runner=FakeRunner(), now=NOW)
            self.assertEqual(res4["status"], "blocked")
            self.assertEqual(res4["reason"], "not_pending")

    def test_publish_long_article_login_failure_sets_login_wait(self):
        # 门禁读取失败带出底层 805 原因：识别为登录失效 → 写等待登录状态，帖子保持 ready/pending
        def failing_runner(cmd, cwd=None, env=None, timeout=None):
            if "--dry-run" in cmd:
                return SimpleNamespace(returncode=0, stdout="(dry-run：未发送)\n", stderr="")
            return SimpleNamespace(
                returncode=2,
                stdout="读取发帖门禁失败（orbit_account_state not ok）：code=805 Token verification failed\n",
                stderr="",
            )

        with temp_env() as (root, cfg, conn):
            pid = self._ready_post(
                conn, post_kind="long", approval_status="pending",
                final_text="长文正文" * 150, article_title="年末最后一周清单",
            )
            res = publisher_mod.publish_long_article(
                conn, cfg, pid, runner=failing_runner, api_client=FakeApi(), now=NOW,
            )
            self.assertFalse(res["ok"])
            self.assertEqual(res["status"], "error")
            self.assertEqual(res["reason"], "login_invalid")
            self.assertTrue(res["login_invalid"])
            self.assertFalse(res["submitted"])
            self.assertIn("code=805", res["error"])
            self.assertIn("Token verification failed", res["error"])
            state = health_mod.get_login_wait(conn)
            self.assertIsNotNone(state)
            self.assertIn("publish_article", str(state.get("source")))
            row = conn.execute(
                "SELECT status, approval_status, last_error FROM posts WHERE id = ?", (pid,)
            ).fetchone()
            self.assertEqual(row["status"], "ready")
            self.assertEqual(row["approval_status"], "pending")
            self.assertIn("code=805", row["last_error"])

    def test_publish_long_article_non_login_gate_failure_no_login_wait(self):
        # 门禁拦截（如资料不完整）不是登录问题：不写等待登录状态，但报错要带 blockReason 说明
        def failing_runner(cmd, cwd=None, env=None, timeout=None):
            if "--dry-run" in cmd:
                return SimpleNamespace(returncode=0, stdout="(dry-run：未发送)\n", stderr="")
            return SimpleNamespace(
                returncode=2,
                stdout="发帖门禁未通过：blockReason=profile_incomplete（资料不完整：需要非默认昵称 + 简介）\n",
                stderr="",
            )

        with temp_env() as (root, cfg, conn):
            pid = self._ready_post(
                conn, post_kind="long", approval_status="pending",
                final_text="长文正文" * 150, article_title="年末最后一周清单",
            )
            res = publisher_mod.publish_long_article(
                conn, cfg, pid, runner=failing_runner, api_client=FakeApi(), now=NOW,
            )
            self.assertFalse(res["ok"])
            self.assertEqual(res["reason"], "blocked_before_publish")
            self.assertFalse(res["login_invalid"])
            self.assertFalse(res["submitted"])
            self.assertIn("profile_incomplete", res["error"])
            self.assertIsNone(health_mod.get_login_wait(conn))

    def test_publish_long_article_retries_transient_gate_timeout(self):
        # 门禁接口暂时性超时（退出码 2，尚未提交）→ 自动退避重试；第三次成功
        calls = []

        def flaky_runner(cmd, cwd=None, env=None, timeout=None):
            calls.append(list(cmd))
            if "--dry-run" in cmd:
                return SimpleNamespace(returncode=0, stdout="(dry-run：未发送)\n", stderr="")
            yes_count = len([c for c in calls if "--yes" in c])
            if yes_count < 3:
                return SimpleNamespace(
                    returncode=2,
                    stdout=(
                        "读取发帖门禁失败（orbit_account_state not ok）："
                        "code=ERR_TIMEOUT msg=网络连接超时，等待时长已超过 10 秒\n"
                    ),
                    stderr="",
                )
            out = '== 响应 ==\n{"ok": true, "data": {"contentId": "999"}}\ncontentId=999\n'
            return SimpleNamespace(returncode=0, stdout=out, stderr="")

        with temp_env() as (root, cfg, conn):
            pid = self._ready_post(
                conn, post_kind="long", approval_status="pending",
                final_text="长文正文" * 150, article_title="年末最后一周清单",
            )
            with patch.object(publisher_mod.time, "sleep") as m_sleep:
                res = publisher_mod.publish_long_article(
                    conn, cfg, pid, runner=flaky_runner, api_client=FakeApi(), now=NOW,
                )
            self.assertTrue(res["ok"])
            self.assertEqual(res["content_id"], "999")
            self.assertEqual(len([c for c in calls if "--yes" in c]), 3)
            self.assertEqual(m_sleep.call_count, 2)
            row = conn.execute("SELECT status, approval_status FROM posts WHERE id=?", (pid,)).fetchone()
            self.assertEqual(row["status"], "published")
            self.assertEqual(row["approval_status"], "approved")
            self.assertIsNone(health_mod.get_login_wait(conn))

    def test_gate_topic_dead(self):
        with temp_env() as (root, cfg, conn):
            self._auto_settings(conn)
            pid = self._ready_post(conn)
            api = FakeApi(topic_alive=False)
            runner = FakeRunner()
            res = publisher_mod.publish_post(
                conn, cfg, pid, runner=runner, api_client=api,
                health_checker=good_health_checker, readback_delay_sec=0, now=NOW,
            )
            self.assertEqual(res["status"], "blocked")
            self.assertEqual(res["reason"], "topic_dead")
            self.assertEqual(api.topic_calls, ["T1"])
            self.assertEqual(runner.calls, [])
            row = conn.execute("SELECT status FROM posts WHERE id=?", (pid,)).fetchone()
            self.assertEqual(row["status"], "ready")

    def test_publish_ensures_chrome_and_closes_after(self):
        # Chrome 可用：正常发布，结束后调用 stopper 关闭
        with temp_env() as (root, cfg, conn):
            self._auto_settings(conn)
            pid = self._ready_post(conn)
            stopped = []
            res = publisher_mod.publish_post(
                conn, cfg, pid, runner=FakeRunner(), api_client=FakeApi(),
                health_checker=good_health_checker, readback_delay_sec=0, now=NOW,
                chrome_checker=lambda c: True,
                chrome_stopper=lambda c: stopped.append(1),
            )
            self.assertEqual(res["status"], "published")
            self.assertEqual(stopped, [1])
            self.assertTrue(
                any(c.get("name") == "chrome_cdp" and c.get("ok") for c in res["checks"])
            )

            # Chrome 不可用（未提供 starter）：拦截在 chrome_unavailable，保留 ready，仍关闭
            pid2 = self._ready_post(conn)
            stopped2 = []
            runner2 = FakeRunner()
            later = "2026-12-25T11:00:00+08:00"
            res2 = publisher_mod.publish_post(
                conn, cfg, pid2, runner=runner2, api_client=FakeApi(),
                health_checker=good_health_checker, readback_delay_sec=0, now=later,
                chrome_checker=lambda c: False,
                chrome_stopper=lambda c: stopped2.append(1),
            )
            self.assertEqual(res2["status"], "blocked")
            self.assertEqual(res2["reason"], "chrome_unavailable")
            self.assertEqual(runner2.calls, [])
            self.assertEqual(stopped2, [1])
            row = conn.execute("SELECT status FROM posts WHERE id=?", (pid2,)).fetchone()
            self.assertEqual(row["status"], "ready")

    def test_gate_dry_run_activity_key_empty(self):
        with temp_env() as (root, cfg, conn):
            self._auto_settings(conn)
            pid = self._ready_post(conn)
            runner = FakeRunner(
                dry_output='== 请求体 ==\n{"contentTags":{"hashTagList":[{"activityKey": ""}]}}\n(dry-run：未发送)',
            )
            res = publisher_mod.publish_post(
                conn, cfg, pid, runner=runner, api_client=FakeApi(),
                health_checker=good_health_checker, readback_delay_sec=0, now=NOW,
            )
            self.assertEqual(res["status"], "blocked")
            self.assertEqual(res["reason"], "activity_key_empty")
            self.assertEqual(len(runner.calls), 1)
            self.assertIn("--dry-run", runner.calls[0])
            self.assertNotIn("--yes", runner.calls[0])
            row = conn.execute("SELECT * FROM posts WHERE id=?", (pid,)).fetchone()
            self.assertEqual(row["status"], "ready")
            self.assertIsNone(row["publish_id"])

    def test_publish_success_readback_metrics_and_cleanup(self):
        with temp_env() as (root, cfg, conn):
            self._auto_settings(conn)
            img = root / "shot.png"
            img.write_bytes(png_bytes(400, 300))
            pid = self._ready_post(
                conn, has_images=1, image_paths_json=json.dumps([str(img)]),
            )
            detail = {
                "viewCount": 123,
                "likeCount": 7,
                "commentNum": 3,
                "quoteCount": 1,
                "reviewState": 2,
                "topics": [{"id": "T1", "title": "测试话题标题"}],
                "contentList": [{"contentId": "999"}],
            }
            api = FakeApi(detail=detail)
            runner = FakeRunner()
            res = publisher_mod.publish_post(
                conn, cfg, pid, runner=runner, api_client=api,
                health_checker=good_health_checker, readback_delay_sec=0, now=NOW,
            )
            self.assertEqual(res["status"], "published")
            self.assertTrue(res["ok"])
            self.assertEqual(res["content_id"], "999")
            self.assertEqual(res["review_state"], 2)
            self.assertEqual(res["topic_alive"], 1)
            self.assertEqual(api.topic_calls, ["T1"])
            self.assertEqual(api.detail_calls, ["999"])
            self.assertEqual(len(runner.calls), 2)
            dry_cmd, pub_cmd = runner.calls
            self.assertIn("--dry-run", dry_cmd)
            self.assertNotIn("--yes", dry_cmd)
            self.assertIn("--yes", pub_cmd)
            self.assertIn("--cash-tag", pub_cmd)
            self.assertEqual(pub_cmd[pub_cmd.index("--cash-tag") + 1], "BTC")
            self.assertEqual(pub_cmd[pub_cmd.index("--topic") + 1], "测试话题标题")
            self.assertEqual(pub_cmd[pub_cmd.index("--topic-id") + 1], "T1")
            self.assertIn("--image", pub_cmd)
            self.assertEqual(pub_cmd[pub_cmd.index("--image") + 1], str(img))
            publish_id = pub_cmd[pub_cmd.index("--publish-id") + 1]
            self.assertEqual(str(uuid.UUID(publish_id, version=4)), publish_id)
            # 临时稿件文件已清理
            text_file = pub_cmd[pub_cmd.index("--text-file") + 1]
            self.assertFalse(Path(text_file).exists())

            row = conn.execute("SELECT * FROM posts WHERE id=?", (pid,)).fetchone()
            self.assertEqual(row["status"], "published")
            self.assertEqual(row["content_id"], "999")
            self.assertEqual(row["publish_id"], publish_id)
            self.assertEqual(row["actual_at"], NOW)
            self.assertEqual(row["review_state"], 2)
            self.assertEqual(row["topic_alive"], 1)
            self.assertIsNone(row["last_error"])

            metrics = conn.execute("SELECT * FROM post_metrics WHERE content_id='999'").fetchall()
            self.assertEqual(len(metrics), 1)
            m = metrics[0]
            self.assertEqual(m["snapshot_label"], "manual")
            self.assertEqual(m["post_id"], pid)
            self.assertEqual(m["view_count"], 123)
            self.assertEqual(m["like_count"], 7)
            self.assertEqual(m["comment_num"], 3)
            self.assertEqual(m["quote_num"], 1)
            self.assertEqual(m["review_state"], 2)
            self.assertEqual(m["topic_alive"], 1)

            # 已发布帖子不可再次发布
            res_again = publisher_mod.publish_post(
                conn, cfg, pid, runner=runner, api_client=api,
                health_checker=good_health_checker, readback_delay_sec=0, now=NOW,
            )
            self.assertEqual(res_again["status"], "blocked")
            self.assertEqual(res_again["reason"], "status_not_ready")

    def test_publish_id_idempotent_and_failed_then_retry(self):
        with temp_env() as (root, cfg, conn):
            self._auto_settings(conn)
            fixed_pid = "11111111-2222-4333-8444-555555555555"
            pid = self._ready_post(conn, publish_id=fixed_pid)
            runner = FakeRunner(publish_rc=1, publish_output='{"ok": false, "msg": "mock fail"}')
            res = publisher_mod.publish_post(
                conn, cfg, pid, runner=runner, api_client=FakeApi(),
                health_checker=good_health_checker, readback_delay_sec=0, now=NOW,
            )
            self.assertEqual(res["status"], "failed")
            self.assertEqual(res["publish_id"], fixed_pid)
            row = conn.execute("SELECT * FROM posts WHERE id=?", (pid,)).fetchone()
            self.assertEqual(row["status"], "failed")
            self.assertEqual(row["publish_id"], fixed_pid)
            self.assertIsNotNone(row["last_error"])
            alerts = conn.execute("SELECT * FROM alerts WHERE dedupe_key LIKE 'publish_failed:%'").fetchall()
            self.assertEqual(len(alerts), 1)
            pub_cmd = runner.calls[-1]
            self.assertEqual(pub_cmd[pub_cmd.index("--publish-id") + 1], fixed_pid)

            # 用户恢复 ready 后重试：沿用同一 publish_id
            conn.execute("UPDATE posts SET status='ready' WHERE id=?", (pid,))
            conn.commit()
            runner_ok = FakeRunner()
            res2 = publisher_mod.publish_post(
                conn, cfg, pid, runner=runner_ok, api_client=FakeApi(),
                health_checker=good_health_checker, readback_delay_sec=0, now=NOW,
            )
            self.assertEqual(res2["status"], "published")
            self.assertEqual(res2["publish_id"], fixed_pid)
            pub_cmd2 = runner_ok.calls[-1]
            self.assertEqual(pub_cmd2[pub_cmd2.index("--publish-id") + 1], fixed_pid)
            row2 = conn.execute("SELECT * FROM posts WHERE id=?", (pid,)).fetchone()
            self.assertEqual(row2["status"], "published")
            self.assertEqual(row2["publish_id"], fixed_pid)

    def test_publish_login_invalid_in_subprocess_keeps_ready(self):
        with temp_env() as (root, cfg, conn):
            self._auto_settings(conn)
            pid = self._ready_post(conn)
            runner = FakeRunner(
                publish_rc=2,
                publish_output="未登录 OKX\n错误：805 Token verification failed\n",
            )
            res = publisher_mod.publish_post(
                conn, cfg, pid, runner=runner, api_client=FakeApi(),
                health_checker=good_health_checker, readback_delay_sec=0, now=NOW,
            )
            self.assertEqual(res["status"], "failed")
            self.assertEqual(res["reason"], "login_invalid")
            self.assertEqual(res["post_status"], "ready")
            row = conn.execute("SELECT * FROM posts WHERE id=?", (pid,)).fetchone()
            self.assertEqual(row["status"], "ready")
            self.assertIsNotNone(row["publish_id"])
            self.assertIsNotNone(row["last_error"])
            alerts = conn.execute("SELECT * FROM alerts").fetchall()
            self.assertEqual(len(alerts), 1)
            self.assertIn("login", alerts[0]["dedupe_key"])

            # 恢复登录后可直接重试（同一 publish_id）；且无需重新生成新 ID
            runner_ok = FakeRunner()
            res2 = publisher_mod.publish_post(
                conn, cfg, pid, runner=runner_ok, api_client=FakeApi(),
                health_checker=good_health_checker, readback_delay_sec=0, now=NOW,
            )
            self.assertEqual(res2["status"], "published")
            self.assertEqual(res2["publish_id"], row["publish_id"])

    def test_publish_transient_timeout_keeps_ready_for_auto_retry(self):
        # 门禁接口暂时性超时（ERR_TIMEOUT，退出码 2 = 尚未提交）：保留 ready 让下个 tick 重试，不判死
        with temp_env() as (root, cfg, conn):
            self._auto_settings(conn)
            pid = self._ready_post(conn)
            runner = FakeRunner(
                publish_rc=2,
                publish_output=(
                    "读取发帖门禁失败（orbit_account_state not ok）："
                    "code=ERR_TIMEOUT msg=网络连接超时，等待时长已超过 10 秒\n"
                ),
            )
            res = publisher_mod.publish_post(
                conn, cfg, pid, runner=runner, api_client=FakeApi(),
                health_checker=good_health_checker, readback_delay_sec=0, now=NOW,
            )
            self.assertEqual(res["status"], "blocked")
            self.assertEqual(res["reason"], "transient_network")
            self.assertEqual(res["post_status"], "ready")
            row = conn.execute("SELECT status, last_error, publish_id FROM posts WHERE id=?", (pid,)).fetchone()
            self.assertEqual(row["status"], "ready")
            self.assertIn("ERR_TIMEOUT", row["last_error"])
            self.assertIsNotNone(row["publish_id"])
            alerts = conn.execute("SELECT dedupe_key, level FROM alerts").fetchall()
            self.assertEqual(len(alerts), 1)
            self.assertIn("publish_transient", alerts[0]["dedupe_key"])
            self.assertEqual(alerts[0]["level"], "warn")
            # 不该写“发布失败”的 error 告警
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM alerts WHERE dedupe_key LIKE 'publish_failed:%'").fetchone()[0],
                0,
            )

            # 下一 tick 网络恢复：同一 publish_id 直接发成功
            res2 = publisher_mod.publish_post(
                conn, cfg, pid, runner=FakeRunner(), api_client=FakeApi(),
                health_checker=good_health_checker, readback_delay_sec=0, now=NOW,
            )
            self.assertEqual(res2["status"], "published")
            self.assertEqual(res2["publish_id"], row["publish_id"])

    def test_publish_review_state_3_alert(self):
        with temp_env() as (root, cfg, conn):
            self._auto_settings(conn)
            pid = self._ready_post(conn)
            detail = {
                "viewCount": 10, "likeCount": 0, "commentNum": 0, "quoteCount": 0,
                "reviewState": 3,
                "topics": [{"id": "T1", "title": "测试话题标题"}],
                "contentList": [{"contentId": "999"}],
            }
            res = publisher_mod.publish_post(
                conn, cfg, pid, runner=FakeRunner(), api_client=FakeApi(detail=detail),
                health_checker=good_health_checker, readback_delay_sec=0, now=NOW,
            )
            self.assertEqual(res["status"], "published")
            self.assertEqual(res["review_state"], 3)
            alerts = conn.execute(
                "SELECT * FROM alerts WHERE dedupe_key = ?", ("review_state_3:999",)
            ).fetchall()
            self.assertEqual(len(alerts), 1)
            self.assertEqual(alerts[0]["level"], "error")
            self.assertEqual(res["alerts_created"], 1)


# ===========================================================================
# 3. replies
# ===========================================================================

class TestReplies(unittest.TestCase):
    def _post(self, conn):
        return insert_post(
            conn, post_date="2026-12-25", status="published", actual_at="2026-12-25T08:00:00+08:00",
            content_id="999", final_text="BTC 47,000 附近震荡，我空仓等回踩。", summary="BTC 盘面",
        )

    def test_classify_routes_and_alerts(self):
        with temp_env() as (root, cfg, conn):
            self._post(conn)
            dbmod.set_setting(conn, "auto_reply_enabled", "0")
            abuse_row = insert_comment(conn, "c_abuse", "傻逼博主，滚吧", comment_time="2026-12-25T09:01:00+08:00")
            spam_row = insert_comment(conn, "c_spam", "加VX: abc12345 免费带单稳赚", comment_time="2026-12-25T09:02:00+08:00")
            corr_row = insert_comment(conn, "c_corr", "你写错了，BTC 现价应该是 47000", comment_time="2026-12-25T09:03:00+08:00")
            risk_row = insert_comment(conn, "c_risk", "我要报警了，你等着被举报吧", comment_time="2026-12-25T09:04:00+08:00")
            normal_row = insert_comment(conn, "c_norm", "怎么看 ETH 接下来的走势？", comment_time="2026-12-25T09:05:00+08:00")

            llm = ScriptedLLM(
                json_responses=[
                    {"classification": "correction", "reason": "指出数据错误"},
                    {"classification": "risk", "reason": "提到报警举报"},
                    {"classification": "normal", "reason": "正常提问"},
                ],
                text_responses=["ETH 我还在等 1,500 附近的反应，暂时不追高。"],
            )
            class FakeNotifyClient:
                def __init__(self):
                    self.sent = []

                def send_message(self, text, **kwargs):
                    self.sent.append((text, kwargs))
                    return {"message_id": 1}

            notify = FakeNotifyClient()
            res = replies_mod.classify_and_queue_comments(
                conn, cfg, llm, limit=20, now=NOW, notify_client=notify,
            )
            self.assertEqual(res["status"], "ok")
            self.assertEqual(res["processed"], 5)
            self.assertEqual(res["ignored"], 2)
            self.assertEqual(res["needs_human"], 3)  # correction + risk + normal(关闭自动回复)
            self.assertEqual(res["queued"], 0)
            self.assertEqual(res["alerts_created"], 0)  # 评论告警统一并入新评论汇总消息
            # abuse/spam 走规则预筛，不调用 LLM；correction/risk/normal 各 1 次分类 + normal 1 次草稿
            self.assertEqual(len([c for c in llm.calls if c["method"] == "generate_json"]), 3)
            self.assertEqual(len([c for c in llm.calls if c["method"] == "generate_text"]), 1)
            self.assertTrue(all(c["effort"] == "max" for c in llm.calls))

            rows = {r["comment_id"]: r for r in conn.execute("SELECT * FROM comments").fetchall()}
            self.assertEqual(rows["c_abuse"]["classification"], "abuse")
            self.assertEqual(rows["c_abuse"]["action"], "ignored")
            self.assertEqual(rows["c_spam"]["classification"], "spam")
            self.assertEqual(rows["c_spam"]["action"], "ignored")
            self.assertEqual(rows["c_corr"]["classification"], "correction")
            self.assertEqual(rows["c_corr"]["action"], "needs_human")
            self.assertEqual(rows["c_risk"]["classification"], "risk")
            self.assertEqual(rows["c_risk"]["action"], "needs_human")
            self.assertEqual(rows["c_norm"]["classification"], "normal")
            self.assertEqual(rows["c_norm"]["action"], "needs_human")
            self.assertEqual(rows["c_norm"]["reply_status"], "draft")
            self.assertIn("ETH", rows["c_norm"]["reply_text"])
            self.assertIsNone(rows["c_norm"]["planned_reply_at"])

            # 非 abuse/spam 的 3 条评论合并成一条 TG 消息（分块 + 每评论 3 个按钮）
            self.assertEqual(len(notify.sent), 1)
            text, kwargs = notify.sent[0]
            self.assertIn("新评论（3 条）", text)
            for cid in ("c_corr", "c_risk", "c_norm"):
                self.assertIn(cid, text)
            self.assertNotIn("c_abuse", text)
            self.assertNotIn("c_spam", text)
            kb = kwargs["reply_markup"]["inline_keyboard"]
            self.assertEqual(len(kb), 3)
            self.assertEqual([b["text"].split()[1] for b in kb[0]], ["AI回复", "忽略", "评论"])
            self.assertEqual(kb[0][0]["callback_data"], f"cmt:ai:{rows['c_corr']['id']}")
            self.assertEqual(kb[0][1]["callback_data"], f"cmt:ignore:{rows['c_corr']['id']}")
            self.assertEqual(kb[0][2]["callback_data"], f"cmt:reply:{rows['c_corr']['id']}")

    def test_auto_reply_enabled_queues_with_random_delay(self):
        with temp_env() as (root, cfg, conn):
            self._post(conn)
            dbmod.set_setting(conn, "auto_reply_enabled", "1")
            row_id = insert_comment(conn, "c_norm", "BTC 这波你怎么看？")
            seen_delays = set()
            for seed in range(6):
                conn.execute(
                    "UPDATE comments SET classification='unclassified', action='new', "
                    "reply_text=NULL, planned_reply_at=NULL, reply_status=NULL WHERE id=?",
                    (row_id,),
                )
                conn.commit()
                llm = ScriptedLLM(
                    json_responses=[{"classification": "normal"}],
                    text_responses=["我先看 46,000 守不守得住，破了就不参与。"],
                )
                res = replies_mod.classify_and_queue_comments(
                    conn, cfg, llm, rng=random.Random(seed), now=NOW,
                )
                self.assertEqual(res["queued"], 1)
                self.assertEqual(res["needs_human"], 0)
                row = conn.execute("SELECT * FROM comments WHERE id=?", (row_id,)).fetchone()
                self.assertEqual(row["action"], "pending_reply")
                self.assertEqual(row["classification"], "normal")
                self.assertEqual(row["reply_status"], "queued")
                self.assertEqual(row["reply_text"], "我先看 46,000 守不守得住，破了就不参与。")
                planned = parse_datetime(row["planned_reply_at"])
                now_dt = parse_datetime(NOW)
                delta_min = (planned - now_dt).total_seconds() / 60.0
                self.assertGreaterEqual(delta_min, 8.0)
                self.assertLessEqual(delta_min, 45.0)
                self.assertAlmostEqual(delta_min, round(delta_min))
                seen_delays.add(int(round(delta_min)))
            self.assertGreater(len(seen_delays), 1)

    def test_execute_due_replies_respects_gates_and_due_time(self):
        with temp_env() as (root, cfg, conn):
            self._post(conn)
            due_row = insert_comment(
                conn, "c_due", "正常评论", classification="normal", action="pending_reply",
                reply_text="我先盯一下盘面，晚点补充。",
                planned_reply_at="2026-12-25T09:55:00+08:00", reply_status="queued",
            )
            future_row = insert_comment(
                conn, "c_future", "未来评论", classification="normal", action="pending_reply",
                reply_text="未来回复",
                planned_reply_at="2026-12-25T10:30:00+08:00", reply_status="queued",
            )
            dbmod.set_setting(conn, "paused", "0")
            dbmod.set_setting(conn, "quiet_start", "00:00")
            dbmod.set_setting(conn, "quiet_end", "07:30")

            # 1) 自动回复关闭 → 跳过
            dbmod.set_setting(conn, "auto_reply_enabled", "0")
            dbmod.set_setting(conn, "publish_mode", "auto")
            runner = FakeRunner()
            res = replies_mod.execute_due_replies(conn, cfg, runner=runner, now=NOW)
            self.assertEqual(res["status"], "skipped")
            self.assertEqual(res["reason"], "auto_reply_disabled")
            self.assertEqual(runner.calls, [])

            # 2) 暂停 → 跳过
            dbmod.set_setting(conn, "auto_reply_enabled", "1")
            dbmod.set_setting(conn, "paused", "1")
            res = replies_mod.execute_due_replies(conn, cfg, runner=runner, now=NOW)
            self.assertEqual(res["reason"], "paused")
            dbmod.set_setting(conn, "paused", "0")

            # 3) 发布模式非自动 → 跳过
            dbmod.set_setting(conn, "publish_mode", "draft_only")
            res = replies_mod.execute_due_replies(conn, cfg, runner=runner, now=NOW)
            self.assertEqual(res["reason"], "publish_mode")
            dbmod.set_setting(conn, "publish_mode", "auto")

            # 4) 静默时段 → 跳过
            res = replies_mod.execute_due_replies(
                conn, cfg, runner=runner, now="2026-12-25T03:00:00+08:00"
            )
            self.assertEqual(res["reason"], "quiet_hours")
            self.assertEqual(runner.calls, [])

            # 5) dry_run 只列出到期项，不发送、不改状态
            res_dry = replies_mod.execute_due_replies(conn, cfg, dry_run=True, runner=runner, now=NOW)
            self.assertEqual(res_dry["status"], "ok")
            self.assertEqual(res_dry["due"], 1)
            self.assertEqual(res_dry["sent"], 0)
            self.assertEqual(runner.calls, [])
            row = conn.execute("SELECT * FROM comments WHERE id=?", (due_row,)).fetchone()
            self.assertEqual(row["action"], "pending_reply")

            # 6) 正常发送：仅发到期那一条
            res_ok = replies_mod.execute_due_replies(conn, cfg, runner=runner, now=NOW)
            self.assertEqual(res_ok["status"], "ok")
            self.assertEqual(res_ok["due"], 1)
            self.assertEqual(res_ok["sent"], 1)
            self.assertEqual(res_ok["failed"], 0)
            self.assertEqual(len(runner.calls), 1)
            cmd = runner.calls[0]
            self.assertEqual(cmd[cmd.index("comment") + 1], "999")
            self.assertEqual(cmd[cmd.index("--text") + 1], "我先盯一下盘面，晚点补充。")
            self.assertEqual(cmd[cmd.index("--reply-to") + 1], "c_due")
            self.assertIn("--yes", cmd)
            due_after = conn.execute("SELECT * FROM comments WHERE id=?", (due_row,)).fetchone()
            self.assertEqual(due_after["action"], "replied")
            self.assertEqual(due_after["reply_status"], "sent")
            future_after = conn.execute("SELECT * FROM comments WHERE id=?", (future_row,)).fetchone()
            self.assertEqual(future_after["action"], "pending_reply")

    def test_execute_due_replies_failure_marks_failed_and_alerts(self):
        with temp_env() as (root, cfg, conn):
            self._post(conn)
            dbmod.set_setting(conn, "paused", "0")
            dbmod.set_setting(conn, "auto_reply_enabled", "1")
            dbmod.set_setting(conn, "publish_mode", "auto")
            dbmod.set_setting(conn, "quiet_start", "00:00")
            dbmod.set_setting(conn, "quiet_end", "07:30")
            row_id = insert_comment(
                conn, "c_fail", "正常评论", classification="normal", action="pending_reply",
                reply_text="先看支撑。", planned_reply_at="2026-12-25T09:50:00+08:00", reply_status="queued",
            )
            runner = FakeRunner(comment_rc=1, comment_output="mock 评论接口失败")
            res = replies_mod.execute_due_replies(conn, cfg, runner=runner, now=NOW)
            self.assertEqual(res["status"], "error")
            self.assertEqual(res["failed"], 1)
            self.assertEqual(res["sent"], 0)
            self.assertEqual(res["alerts_created"], 1)
            row = conn.execute("SELECT * FROM comments WHERE id=?", (row_id,)).fetchone()
            self.assertEqual(row["action"], "pending_reply")
            self.assertEqual(row["reply_status"], "failed")
            self.assertEqual(row["reply_text"], "先看支撑。")
            alerts = conn.execute("SELECT * FROM alerts").fetchall()
            self.assertEqual(len(alerts), 1)
            self.assertEqual(alerts[0]["level"], "error")
            self.assertIn("c_fail", alerts[0]["dedupe_key"])

    def test_execute_due_replies_failure_reads_back_posted_reply(self):
        # 发送命令报错（超时）但其实已发出：回读评论区确认后按成功入账，下个 tick 不会重发
        class PostedApi:
            def comments(self, content_id, size=20, cursor=None):
                return {"commentList": [{"commentId": "c_posted", "replies": {"replyList": [
                    {"commentId": "R-9", "isAuthorSelf": "1", "comment": "先看支撑。"},
                ]}}]}

        with temp_env() as (root, cfg, conn):
            self._post(conn)
            dbmod.set_setting(conn, "paused", "0")
            dbmod.set_setting(conn, "auto_reply_enabled", "1")
            dbmod.set_setting(conn, "publish_mode", "auto")
            dbmod.set_setting(conn, "quiet_start", "00:00")
            dbmod.set_setting(conn, "quiet_end", "07:30")
            row_id = insert_comment(
                conn, "c_posted", "正常评论", classification="normal", action="pending_reply",
                reply_text="先看支撑。", planned_reply_at="2026-12-25T09:50:00+08:00", reply_status="queued",
            )
            runner = FakeRunner(comment_rc=1, comment_output="TimeoutExpired: timed out after 120 seconds")
            res = replies_mod.execute_due_replies(
                conn, cfg, runner=runner, api_client=PostedApi(), now=NOW,
            )
            self.assertEqual(res["sent"], 1)
            self.assertEqual(res["failed"], 0)
            self.assertEqual(res["status"], "ok")
            self.assertEqual(res["alerts_created"], 0)
            row = conn.execute("SELECT * FROM comments WHERE id=?", (row_id,)).fetchone()
            self.assertEqual(row["action"], "replied")
            self.assertEqual(row["reply_status"], "sent")
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM alerts").fetchone()[0], 0)

    def test_correction_and_risk_without_llm_fallback_rules(self):
        with temp_env() as (root, cfg, conn):
            self._post(conn)
            dbmod.set_setting(conn, "auto_reply_enabled", "0")
            insert_comment(conn, "c1", "你写错了，数据应该是 47000")
            insert_comment(conn, "c2", "我已经报警了，准备起诉你")
            res = replies_mod.classify_and_queue_comments(conn, cfg, None, now=NOW)
            self.assertEqual(res["processed"], 2)
            self.assertEqual(res["needs_human"], 2)
            self.assertEqual(res["alerts_created"], 0)
            self.assertEqual(res["notify"]["status"], "skipped")  # 未配置 TG，安全跳过


# ===========================================================================
# 4. digest
# ===========================================================================

class TestDigest(unittest.TestCase):
    DIGEST_NOW = "2026-12-25T20:00:00+08:00"

    def _seed_posts(self, conn):
        p1 = insert_post(
            conn, post_date="2026-12-20", status="published", actual_at="2026-12-20T09:05:00+08:00",
            content_id="c1", format_type="盘面 A1 关键位速评", topic_id="T1", topic_title="话题一",
            ending_type="陈述", has_images=1, topic_alive=1, final_text="BTC 空仓等待回踩。",
        )
        p2 = insert_post(
            conn, post_date="2026-12-21", status="published", actual_at="2026-12-21T14:10:00+08:00",
            content_id="c2", format_type="事件解读 C", topic_id="T2", topic_title="话题二",
            ending_type="陈述", has_images=0, topic_alive=1, final_text="事件解读内容。",
        )
        p3 = insert_post(
            conn, post_date="2026-12-22", status="published", actual_at="2026-12-22T21:20:00+08:00",
            content_id="c3", format_type="盘面 A1 关键位速评", topic_id="T1", topic_title="话题一",
            ending_type="问句", has_images=1, topic_alive=0, final_text="第二篇空仓记录。",
        )
        p4 = insert_post(
            conn, post_date="2026-12-23", status="published", actual_at="2026-12-23T07:30:00+08:00",
            content_id="c4", format_type="科普 / 机制解释", topic_id="T3", topic_title="话题三",
            ending_type="问句", has_images=0, topic_alive=1, final_text="科普内容。",
        )
        # 超过 7 天的旧帖不计入
        insert_post(
            conn, post_date="2026-12-10", status="published", actual_at="2026-12-10T10:00:00+08:00",
            content_id="c_old", format_type="盘面 A1 关键位速评", topic_id="T9", topic_title="旧话题",
            ending_type="陈述", has_images=1, topic_alive=1, final_text="旧帖。",
        )

        dbmod.add_metric(
            conn, "c1", "1h", post_id=p1, captured_at="2026-12-20T10:05:00+08:00",
            view_count=100, like_count=10, comment_num=2, quote_num=0, review_state=2, topic_alive=1,
        )
        dbmod.add_metric(
            conn, "c1", "24h", post_id=p1, captured_at="2026-12-21T09:05:00+08:00",
            view_count=900, like_count=90, comment_num=15, quote_num=5, review_state=2, topic_alive=1,
        )
        dbmod.add_metric(
            conn, "c1", "72h", post_id=p1, captured_at="2026-12-23T09:05:00+08:00",
            view_count=1000, like_count=100, comment_num=20, quote_num=10, review_state=2, topic_alive=1,
        )
        dbmod.add_metric(
            conn, "c2", "1h", post_id=p2, captured_at="2026-12-21T15:10:00+08:00",
            view_count=500, like_count=50, comment_num=10, quote_num=0, review_state=2, topic_alive=1,
        )
        dbmod.add_metric(
            conn, "c3", "manual", post_id=p3, captured_at="2026-12-23T08:00:00+08:00",
            view_count=300, like_count=30, comment_num=5, quote_num=0, review_state=2, topic_alive=0,
        )
        return p1, p2, p3, p4

    def test_pick_metric_snapshot_priority(self):
        ms = [
            {"id": 1, "snapshot_label": "1h", "captured_at": "2026-12-20T10:00:00+08:00"},
            {"id": 2, "snapshot_label": "24h", "captured_at": "2026-12-21T10:00:00+08:00"},
            {"id": 3, "snapshot_label": "72h", "captured_at": "2026-12-22T10:00:00+08:00"},
        ]
        self.assertEqual(digest_mod.pick_metric_snapshot(ms)["id"], 3)
        self.assertEqual(digest_mod.pick_metric_snapshot(ms[:2])["id"], 2)
        self.assertEqual(digest_mod.pick_metric_snapshot(ms[:1])["id"], 1)
        latest = [
            {"id": 1, "snapshot_label": "1h", "captured_at": "2026-12-20T10:00:00+08:00"},
            {"id": 2, "snapshot_label": "6h", "captured_at": "2026-12-21T10:00:00+08:00"},
        ]
        self.assertEqual(digest_mod.pick_metric_snapshot(latest)["id"], 2)
        self.assertIsNone(digest_mod.pick_metric_snapshot([]))

    def test_build_digest_stats_and_memo_persist(self):
        with temp_env() as (root, cfg, conn):
            self._seed_posts(conn)
            res = digest_mod.build_digest(conn, cfg, llm=None, days=7, notify=False, now=self.DIGEST_NOW)
            self.assertEqual(res["status"], "ok")
            self.assertEqual(res["date"], "2026-12-25")
            self.assertEqual(res["posts_analyzed"], 4)
            self.assertEqual(res["memo_source"], "stats")
            self.assertLessEqual(len(res["memo"]), 600)
            self.assertTrue(res["memo"])

            overall = res["overall"]
            self.assertEqual(overall["measured_count"], 3)
            self.assertAlmostEqual(overall["avg_views"], 600.0)
            self.assertAlmostEqual(overall["median_views"], 500.0)
            self.assertAlmostEqual(overall["avg_likes"], 60.0)
            self.assertAlmostEqual(overall["median_likes"], 50.0)
            self.assertAlmostEqual(overall["avg_comments"], round((20 + 10 + 5) / 3, 2))
            self.assertAlmostEqual(overall["engagement_rate"], 0.125)

            # 按 format_type
            pan = res["by_format_type"]["盘面 A1 关键位速评"]
            self.assertEqual(pan["count"], 2)
            self.assertEqual(pan["measured_count"], 2)
            self.assertAlmostEqual(pan["avg_views"], 650.0)
            self.assertAlmostEqual(pan["median_views"], 650.0)
            self.assertEqual(res["by_format_type"]["科普 / 机制解释"]["count"], 1)
            self.assertEqual(res["by_format_type"]["科普 / 机制解释"]["measured_count"], 0)

            # 按配图
            self.assertEqual(res["by_has_images"]["yes"]["count"], 2)
            self.assertAlmostEqual(res["by_has_images"]["yes"]["avg_views"], 650.0)
            self.assertEqual(res["by_has_images"]["no"]["count"], 2)
            self.assertAlmostEqual(res["by_has_images"]["no"]["avg_views"], 500.0)

            # 按话题存活
            self.assertEqual(res["by_topic_alive"]["removed"]["count"], 1)
            self.assertAlmostEqual(res["by_topic_alive"]["removed"]["avg_views"], 300.0)
            self.assertEqual(res["by_topic_alive"]["alive"]["count"], 3)

            # 按小时段
            self.assertEqual(sorted(res["by_hour"].keys()), ["07", "09", "14", "21"])
            self.assertEqual(res["by_time_slot"]["06-11"]["count"], 2)
            self.assertEqual(res["by_time_slot"]["12-17"]["count"], 1)
            self.assertEqual(res["by_time_slot"]["18-23"]["count"], 1)

            # 防机器人指标
            ab = res["anti_bot"]
            self.assertEqual(ab["empty_position_count"], 2)
            self.assertAlmostEqual(ab["empty_position_ratio"], 0.5)
            self.assertEqual(ab["ending_repeat"]["sequence"], ["statement", "statement", "question", "question"])
            self.assertEqual(ab["ending_repeat"]["adjacent_same_count"], 2)
            self.assertEqual(ab["ending_repeat"]["max_consecutive_same"], 2)
            self.assertEqual(ab["topic_reuse"]["max_usage"], 2)
            self.assertEqual(ab["topic_reuse"]["unique_topics"], 3)
            self.assertEqual(ab["topic_reuse"]["reused_topic_count"], 1)
            self.assertAlmostEqual(ab["topic_reuse"]["reuse_ratio"], 0.5)
            self.assertAlmostEqual(ab["engagement_rate"], 0.125)

            # 写入 settings 供 plan_day 读取
            self.assertEqual(dbmod.get_setting(conn, "latest_digest_memo"), res["memo"])
            self.assertEqual(
                conn.execute("SELECT COUNT(*) AS c FROM alerts").fetchone()["c"], 0
            )

    def test_build_digest_llm_memo_and_daily_alert_dedupe(self):
        with temp_env() as (root, cfg, conn):
            self._seed_posts(conn)
            long_text = "明天减少空仓盘面，多做事件解读。" * 60  # 超过 600 字会被截断
            llm = ScriptedLLM(text_responses=[long_text])
            res = digest_mod.build_digest(
                conn, cfg, llm=llm, days=7, notify=True, now=self.DIGEST_NOW,
            )
            self.assertEqual(res["memo_source"], "llm")
            self.assertLessEqual(len(res["memo"]), 600)
            self.assertEqual(len(llm.calls), 1)
            self.assertEqual(llm.calls[0]["method"], "generate_text")
            self.assertEqual(llm.calls[0]["effort"], "max")
            self.assertIn("by_format_type", llm.calls[0]["prompt"])
            self.assertEqual(dbmod.get_setting(conn, "latest_digest_memo"), res["memo"])
            self.assertTrue(res["notified"])
            self.assertIsNotNone(res["alert_id"])
            self.assertEqual(res["dedupe_key"], "digest:2026-12-25")
            alerts = conn.execute("SELECT * FROM alerts").fetchall()
            self.assertEqual(len(alerts), 1)
            self.assertEqual(alerts[0]["level"], "info")
            self.assertEqual(alerts[0]["dedupe_key"], "digest:2026-12-25")
            self.assertEqual(alerts[0]["channel"], "telegram")
            self.assertEqual(alerts[0]["body"], res["memo"])
            first_alert_id = alerts[0]["id"]

            # 同日再次 notify：按日期去重，不新增告警
            llm2 = ScriptedLLM(text_responses=["第二次复盘备忘。"])
            res2 = digest_mod.build_digest(
                conn, cfg, llm=llm2, days=7, notify=True, now="2026-12-25T22:30:00+08:00",
            )
            self.assertEqual(res2["memo"], "第二次复盘备忘。")
            self.assertFalse(res2["notified"])
            self.assertEqual(res2["alert_id"], first_alert_id)
            self.assertEqual(conn.execute("SELECT COUNT(*) AS c FROM alerts").fetchone()["c"], 1)

    def test_build_digest_llm_failure_falls_back_stats(self):
        with temp_env() as (root, cfg, conn):
            self._seed_posts(conn)
            llm = ScriptedLLM(fail_text=True)
            res = digest_mod.build_digest(conn, cfg, llm=llm, days=7, notify=False, now=self.DIGEST_NOW)
            self.assertEqual(res["memo_source"], "stats")
            self.assertTrue(res["warnings"])
            self.assertTrue(res["memo"])
            self.assertEqual(dbmod.get_setting(conn, "latest_digest_memo"), res["memo"])


# ===========================================================================
# 5. scheduler
# ===========================================================================

class TestScheduler(unittest.TestCase):
    MORNING = "2026-12-25T10:00:00+08:00"

    def _recorder(self, calls, task):
        def fn(conn, config, **ctx):
            calls.append({"task": task, "post_id": ctx.get("post_id"), "now": ctx.get("now")})
            return {"status": "ok", "task": task, "post_id": ctx.get("post_id")}
        return fn

    def _all_steps(self, calls, *, include_tg=False):
        tasks = ["health", "collect", "metrics", "comments_sync", "plan", "prepare", "publish", "replies", "digest"]
        if include_tg:
            tasks.append("tg")
        return {task: self._recorder(calls, task) for task in tasks}

    def _seed_last_runs_now(self, conn, now_s):
        for task in ("health", "collect", "metrics", "plan", "replies", "digest", "traffic"):
            dbmod.set_setting(conn, f"last_run_{task}", now_s)

    def test_tick_lock_heartbeat_and_due_tasks(self):
        with temp_env() as (root, cfg, conn):
            calls = []
            steps = self._all_steps(calls)
            # 占住租约锁 → 防重入
            dbmod.set_setting(conn, "scheduler_lock_until", "2026-12-25T10:10:00+08:00")
            res_locked = scheduler_mod.tick(conn, cfg, now=self.MORNING, llm=object(), steps=steps)
            self.assertEqual(res_locked["status"], "skipped")
            self.assertEqual(res_locked["reason"], "scheduler_locked")
            self.assertEqual(calls, [])
            self.assertEqual(
                conn.execute("SELECT COUNT(*) AS c FROM system_health WHERE check_name='scheduler_heartbeat'").fetchone()["c"],
                1,
            )
            hb_locked = conn.execute(
                "SELECT * FROM system_health WHERE check_name='scheduler_heartbeat' ORDER BY id DESC LIMIT 1"
            ).fetchone()
            self.assertIn("scheduler_locked", hb_locked["detail"])

            # 锁过期 → 正常执行
            dbmod.set_setting(conn, "scheduler_lock_until", "2026-12-25T09:00:00+08:00")
            res = scheduler_mod.tick(conn, cfg, now=self.MORNING, llm=object(), steps=steps)
            self.assertEqual(res["status"], "ok")
            self.assertEqual(res["executed"], ["health", "collect", "metrics", "plan", "replies"])
            self.assertEqual([c["task"] for c in calls], ["health", "collect", "metrics", "plan", "replies"])
            self.assertNotIn("prepare", res["executed"])
            self.assertNotIn("publish", res["executed"])
            self.assertNotIn("digest", res["executed"])
            self.assertEqual(res["skipped"].get("prepare"), "no_due_planned_post")
            self.assertEqual(res["skipped"].get("publish"), "no_due_ready_post")
            self.assertEqual(res["skipped"].get("digest"), "before_22:15")

            # last_run_* 已写入、租约锁已释放
            for task in ("health", "collect", "metrics", "plan", "replies"):
                self.assertEqual(dbmod.get_setting(conn, f"last_run_{task}"), self.MORNING)
            self.assertEqual(dbmod.get_setting(conn, "scheduler_lock_until"), "")

            # 心跳写入
            hb = conn.execute(
                "SELECT * FROM system_health WHERE check_name='scheduler_heartbeat' ORDER BY id DESC LIMIT 1"
            ).fetchone()
            self.assertIsNotNone(hb)
            self.assertEqual(hb["status"], "ok")
            raw = json.loads(hb["raw_json"])
            self.assertEqual(raw["executed"], ["health", "collect", "metrics", "plan", "replies"])
            self.assertFalse(raw["dry_run"])

            # 立刻再 tick 一次：周期任务未到、plan 今日已跑 → 不再执行
            calls2 = []
            res2 = scheduler_mod.tick(
                conn, cfg, now="2026-12-25T10:01:00+08:00", llm=object(), steps=self._all_steps(calls2)
            )
            self.assertEqual(res2["executed"], [])
            self.assertEqual(calls2, [])
            self.assertEqual(res2["skipped"].get("plan"), "already_ran_today")

    def test_plan_failure_alerts_and_retries_after_cooldown(self):
        """排期失败（如 07:45 LLM 网关没起来）不能把今天永久标成已跑过：冷却后应自动重试 + 发告警。"""
        with temp_env() as (root, cfg, conn):
            calls = []

            def failing_plan(conn_, cfg_, **ctx):
                calls.append("plan-fail")
                return {"status": "error", "error": "claude_cli 返回错误：Connection refused", "created": 0}

            steps = self._all_steps([], include_tg=False)
            steps["plan"] = failing_plan
            res = scheduler_mod.tick(conn, cfg, now="2026-12-25T07:45:00+08:00", llm=object(), steps=steps)
            self.assertIn("plan", res["executed"])
            self.assertEqual(calls, ["plan-fail"])
            self.assertIsNone(dbmod.get_setting(conn, "last_run_plan"))
            self.assertEqual(dbmod.get_setting(conn, "last_plan_error_at"), "2026-12-25T07:45:00+08:00")
            alert_rows = conn.execute(
                "SELECT * FROM alerts WHERE dedupe_key LIKE 'plan_failed:%'"
            ).fetchall()
            self.assertEqual(len(alert_rows), 1)
            self.assertIn("排期", alert_rows[0]["title"])

            # 冷却期内不重试
            calls2 = []
            steps2 = self._all_steps(calls2, include_tg=False)
            steps2["plan"] = failing_plan
            res2 = scheduler_mod.tick(conn, cfg, now="2026-12-25T08:00:00+08:00", llm=object(), steps=steps2)
            self.assertNotIn("plan", res2["executed"])
            self.assertTrue(str(res2["skipped"].get("plan", "")).startswith("plan_retry_wait"))

            # 超过冷却期后自动重试；本次成功 → 写入 last_run_plan
            retry_calls = []
            steps3 = self._all_steps(retry_calls, include_tg=False)
            res3 = scheduler_mod.tick(conn, cfg, now="2026-12-25T08:20:00+08:00", llm=object(), steps=steps3)
            self.assertIn("plan", res3["executed"])
            self.assertEqual(dbmod.get_setting(conn, "last_run_plan"), "2026-12-25T08:20:00+08:00")

    def test_tick_interval_due_and_plan_paused(self):
        with temp_env() as (root, cfg, conn):
            dbmod.set_setting(conn, "last_run_health", "2026-12-25T09:55:00+08:00")   # 5m 前，未到期(20m)
            dbmod.set_setting(conn, "last_run_collect", "2026-12-25T08:29:00+08:00")  # 91m 前，到期(90m)
            dbmod.set_setting(conn, "last_run_metrics", "2026-12-25T09:44:00+08:00")  # 16m 前，到期(15m)
            dbmod.set_setting(conn, "last_run_replies", "2026-12-25T09:51:00+08:00")  # 9m 前，未到期(10m)
            dbmod.set_setting(conn, "last_run_plan", self.MORNING)
            dbmod.set_setting(conn, "paused", "1")
            calls = []
            res = scheduler_mod.tick(conn, cfg, now=self.MORNING, llm=object(), steps=self._all_steps(calls))
            self.assertEqual(res["executed"], ["collect", "metrics"])
            self.assertEqual(res["skipped"].get("health").startswith("not_due"), True)
            self.assertEqual(res["skipped"].get("replies").startswith("not_due"), True)
            self.assertEqual(res["skipped"].get("plan"), "paused")

    def test_tick_prepare_selects_one_due_post(self):
        with temp_env() as (root, cfg, conn):
            self._seed_last_runs_now(conn, self.MORNING)
            p_late = insert_post(
                conn, post_date="2026-12-25", status="planned",
                target_at="2026-12-25T10:15:00+08:00", summary="15 分钟后",
            )
            p_soon = insert_post(
                conn, post_date="2026-12-25", status="planned",
                target_at="2026-12-25T10:10:00+08:00", summary="10 分钟后",
            )
            p_far = insert_post(
                conn, post_date="2026-12-25", status="planned",
                target_at="2026-12-25T11:30:00+08:00", summary="90 分钟后",
            )
            calls = []
            steps = self._all_steps(calls)
            res = scheduler_mod.tick(conn, cfg, now=self.MORNING, llm=object(), steps=steps)
            self.assertIn("prepare", res["executed"])
            prep_calls = [c for c in calls if c["task"] == "prepare"]
            self.assertEqual(len(prep_calls), 1)
            self.assertEqual(prep_calls[0]["post_id"], p_soon)  # 最早到期且只取 1 篇
            self.assertEqual(res["results"]["prepare"]["post_id"], p_soon)
            self.assertNotIn(p_late, [c["post_id"] for c in prep_calls])
            self.assertNotIn(p_far, [c["post_id"] for c in prep_calls])

            # 若把 p_soon 标成 outlined，下一次 tick 才会轮到 p_late
            conn.execute("UPDATE posts SET status='outlined' WHERE id=?", (p_soon,))
            conn.commit()
            calls2 = []
            res2 = scheduler_mod.tick(
                conn, cfg, now=self.MORNING, llm=object(), steps=self._all_steps(calls2)
            )
            prep_calls2 = [c for c in calls2 if c["task"] == "prepare"]
            self.assertEqual(prep_calls2[0]["post_id"], p_late)
            self.assertNotIn(p_far, [c["post_id"] for c in prep_calls2])

    def test_tick_publish_only_due_ready_posts(self):
        with temp_env() as (root, cfg, conn):
            self._seed_last_runs_now(conn, self.MORNING)
            p_due = insert_post(
                conn, post_date="2026-12-25", status="ready",
                target_at="2026-12-25T09:55:00+08:00", final_text="到期帖",
            )
            p_future = insert_post(
                conn, post_date="2026-12-25", status="ready",
                target_at="2026-12-25T10:30:00+08:00", final_text="未到期帖",
            )
            calls = []
            steps = self._all_steps(calls)
            res = scheduler_mod.tick(conn, cfg, now=self.MORNING, llm=object(), steps=steps)
            self.assertIn("publish", res["executed"])
            pub_calls = [c for c in calls if c["task"] == "publish"]
            self.assertEqual([c["post_id"] for c in pub_calls], [p_due])
            self.assertEqual(res["results"]["publish"]["post_id"], p_due)
            self.assertNotIn(p_future, [c["post_id"] for c in pub_calls])
            self.assertIsNotNone(dbmod.get_setting(conn, "last_run_publish"))

    def test_tick_digest_due_after_2215_once_per_day(self):
        with temp_env() as (root, cfg, conn):
            now_late = "2026-12-25T22:20:00+08:00"
            self._seed_last_runs_now(conn, now_late)
            dbmod.set_setting(conn, "last_run_digest", "")
            calls = []
            steps = self._all_steps(calls)
            res = scheduler_mod.tick(conn, cfg, now=now_late, llm=object(), steps=steps)
            self.assertEqual(res["executed"], ["digest"])
            self.assertEqual([c["task"] for c in calls], ["digest"])
            self.assertEqual(dbmod.get_setting(conn, "last_run_digest"), now_late)

            calls2 = []
            # 22:40 距 22:20 已过 20 分钟，health/metrics/replies 正常到期，重置其他任务 last_run 避免干扰
            self._seed_last_runs_now(conn, "2026-12-25T22:40:00+08:00")
            dbmod.set_setting(conn, "last_run_digest", "2026-12-25T22:20:00+08:00")
            res2 = scheduler_mod.tick(
                conn, cfg, now="2026-12-25T22:40:00+08:00", llm=object(), steps=self._all_steps(calls2)
            )
            self.assertEqual(res2["executed"], [])
            self.assertEqual(res2["skipped"].get("digest"), "already_ran_today")

            # 次日 22:20 后再次到期
            next_day = "2026-12-26T22:21:00+08:00"
            calls3 = []
            # 重置其他任务 last_run 避免干扰校验
            self._seed_last_runs_now(conn, next_day)
            dbmod.set_setting(conn, "last_run_digest", "2026-12-25T22:20:00+08:00")
            res3 = scheduler_mod.tick(
                conn, cfg, now=next_day, llm=object(), steps=self._all_steps(calls3)
            )
            self.assertIn("digest", res3["executed"])

    def test_tick_traffic_due_after_2230_once_per_day(self):
        with temp_env() as (root, cfg, conn):
            # 22:20 还没到 22:30：不执行
            t_before = "2026-12-25T22:20:00+08:00"
            self._seed_last_runs_now(conn, t_before)
            dbmod.set_setting(conn, "last_run_traffic", "")
            res0 = scheduler_mod.tick(conn, cfg, now=t_before, llm=object(), steps=self._all_steps([]))
            self.assertNotIn("traffic", res0["executed"])
            self.assertEqual(res0["skipped"].get("traffic"), "before_22:30")

            # 22:31 到期执行一次
            t_due = "2026-12-25T22:31:00+08:00"
            self._seed_last_runs_now(conn, t_due)
            dbmod.set_setting(conn, "last_run_traffic", "")
            calls = []
            steps = self._all_steps(calls)
            steps["traffic"] = self._recorder(calls, "traffic")
            res = scheduler_mod.tick(conn, cfg, now=t_due, llm=object(), steps=steps)
            self.assertIn("traffic", res["executed"])
            self.assertEqual([c["task"] for c in calls if c["task"] == "traffic"], ["traffic"])
            self.assertEqual(dbmod.get_setting(conn, "last_run_traffic"), t_due)

            # 当天 22:40 再 tick：不重复执行
            t_again = "2026-12-25T22:40:00+08:00"
            self._seed_last_runs_now(conn, t_again)
            dbmod.set_setting(conn, "last_run_traffic", t_due)
            res2 = scheduler_mod.tick(conn, cfg, now=t_again, llm=object(), steps=self._all_steps([]))
            self.assertNotIn("traffic", res2["executed"])
            self.assertEqual(res2["skipped"].get("traffic"), "already_ran_today")

    def test_tick_dry_run_plans_without_executing(self):
        with temp_env() as (root, cfg, conn):
            calls = []
            steps = self._all_steps(calls)
            res = scheduler_mod.tick(conn, cfg, dry_run=True, now=self.MORNING, llm=object(), steps=steps)
            self.assertEqual(res["status"], "ok")
            self.assertTrue(res["dry_run"])
            self.assertEqual(res["executed"], [])
            self.assertEqual(calls, [])
            self.assertIn("health", res["due"])
            self.assertIn("plan", res["due"])
            self.assertIn("replies", res["due"])
            self.assertIsNone(dbmod.get_setting(conn, "last_run_health"))
            self.assertEqual(dbmod.get_setting(conn, "scheduler_lock_until"), "")
            hb = conn.execute(
                "SELECT * FROM system_health WHERE check_name='scheduler_heartbeat' ORDER BY id DESC LIMIT 1"
            ).fetchone()
            self.assertIsNotNone(hb)
            self.assertTrue(json.loads(hb["raw_json"])["dry_run"])

    def test_tick_step_exception_still_releases_lock_and_heartbeat(self):
        with temp_env() as (root, cfg, conn):
            calls = []

            def bad_health(conn_, config_, **ctx):
                calls.append("health")
                raise RuntimeError("mock step boom")

            steps = self._all_steps(calls)
            steps["health"] = bad_health
            now_late = "2026-12-25T22:20:00+08:00"
            res = scheduler_mod.tick(conn, cfg, now=now_late, llm=object(), steps=steps)
            self.assertEqual(res["status"], "warn")
            self.assertTrue(any("health" in e for e in res["errors"]))
            self.assertIn("health", res["executed"])
            self.assertEqual(res["results"]["health"]["status"], "error")
            self.assertEqual(dbmod.get_setting(conn, "scheduler_lock_until"), "")
            hb = conn.execute(
                "SELECT * FROM system_health WHERE check_name='scheduler_heartbeat' ORDER BY id DESC LIMIT 1"
            ).fetchone()
            self.assertIsNotNone(hb)

    def test_tick_tg_only_when_configured(self):
        with temp_env(env={"TG_BOT_TOKEN": "123:abc", "TG_CHAT_ID": "456"}) as (root, cfg, conn):
            calls = []
            steps = self._all_steps(calls, include_tg=True)
            res = scheduler_mod.tick(
                conn, cfg, now=self.MORNING, llm=object(), steps=steps,
                morning_fn=self._recorder(calls, "morning"),
            )
            self.assertIn("tg", res["executed"])
            self.assertEqual(res["results"]["tg"]["task"], "tg")

    def test_tick_morning_report_with_plan_and_login_alert(self):
        with temp_env(env={"TG_BOT_TOKEN": "123:abc", "TG_CHAT_ID": "456"}) as (root, cfg, conn):
            now_s = "2026-12-25T08:00:00+08:00"
            self._seed_last_runs_now(conn, now_s)
            insert_post(
                conn, post_date="2026-12-25", status="planned",
                target_at="2026-12-25T09:30:00+08:00", summary="早盘盘面",
            )
            insert_post(
                conn, post_date="2026-12-25", status="ready",
                target_at="2026-12-25T10:30:00+08:00", summary="数据解读帖",
            )
            insert_post(
                conn, post_date="2026-12-25", status="reviewed",
                target_at="2026-12-25T11:40:00+08:00", summary="仍在审稿",
            )
            calls = []
            steps = self._all_steps(calls, include_tg=True)
            bad_login = lambda cfg_: {
                "name": "orbit_login", "status": "error",
                "detail": "未登录 OKX（805 Token verification failed）",
                "raw": {"logged_in": False, "token_invalid_805": True, "can_post": None},
            }
            res = scheduler_mod.tick(
                conn, cfg, now=now_s, llm=object(), steps=steps,
                chrome_checker=lambda c: True,
                login_checker=bad_login,
            )
            self.assertIn("morning", res["executed"])
            self.assertFalse(res["results"]["morning"]["login_ok"])
            self.assertTrue(res["results"]["morning"]["alert_id"])
            self.assertTrue(res["results"]["morning"]["login_alert_id"])
            self.assertEqual(dbmod.get_setting(conn, "last_run_morning"), now_s)

            report = conn.execute(
                "SELECT * FROM alerts WHERE dedupe_key = ? ORDER BY id DESC LIMIT 1",
                ("morning_report:2026-12-25",),
            ).fetchone()
            self.assertIsNotNone(report)
            self.assertEqual(report["title"], "今日发帖安排 2026-12-25")
            self.assertIn("[⏳ 待发] 计划发帖时间 09:30 · 早盘盘面", report["body"])
            self.assertIn("[⏳ 待发] 计划发帖时间 10:30 · 数据解读帖", report["body"])
            self.assertIn("[⏳ 待发] 计划发帖时间 11:40 · 仍在审稿", report["body"])
            self.assertIn("登录态：❌", report["body"])
            self.assertEqual(report["channel"], "telegram")

            login_alert = conn.execute(
                "SELECT * FROM alerts WHERE dedupe_key = ? ORDER BY id DESC LIMIT 1",
                ("login_probe_failed:2026-12-25",),
            ).fetchone()
            self.assertIsNotNone(login_alert)
            self.assertEqual(login_alert["level"], "error")
            self.assertIn("登录态失效", login_alert["title"])

            # 当天 08:05 再 tick：不重复推送
            self._seed_last_runs_now(conn, "2026-12-25T08:05:00+08:00")
            calls2 = []
            res2 = scheduler_mod.tick(
                conn, cfg, now="2026-12-25T08:05:00+08:00", llm=object(),
                steps=self._all_steps(calls2, include_tg=True),
                chrome_checker=lambda c: True,
                login_checker=bad_login,
            )
            self.assertNotIn("morning", res2["executed"])
            self.assertEqual(res2["skipped"].get("morning"), "already_ran_today")
            cnt = conn.execute(
                "SELECT COUNT(*) FROM alerts WHERE dedupe_key = ?",
                ("morning_report:2026-12-25",),
            ).fetchone()[0]
            self.assertEqual(cnt, 1)

            # 08:00 之前不推送
            with temp_env(env={"TG_BOT_TOKEN": "123:abc", "TG_CHAT_ID": "456"}) as (r3, cfg3, conn3):
                self._seed_last_runs_now(conn3, "2026-12-25T07:50:00+08:00")
                res3 = scheduler_mod.tick(
                    conn3, cfg3, now="2026-12-25T07:50:00+08:00", llm=object(),
                    steps=self._all_steps([], include_tg=True),
                )
                self.assertNotIn("morning", res3["executed"])
                self.assertEqual(res3["skipped"].get("morning"), "before_08:00")

    def test_tick_morning_report_login_ok_has_no_login_alert(self):
        with temp_env(env={"TG_BOT_TOKEN": "123:abc", "TG_CHAT_ID": "456"}) as (root, cfg, conn):
            now_s = "2026-12-25T08:00:00+08:00"
            self._seed_last_runs_now(conn, now_s)
            res = scheduler_mod.tick(
                conn, cfg, now=now_s, llm=object(),
                steps=self._all_steps([], include_tg=True),
                chrome_checker=lambda c: True,
                login_checker=lambda c: GOOD_HEALTH,
            )
            self.assertIn("morning", res["executed"])
            self.assertTrue(res["results"]["morning"]["login_ok"])
            report = conn.execute(
                "SELECT * FROM alerts WHERE dedupe_key = ? ORDER BY id DESC LIMIT 1",
                ("morning_report:2026-12-25",),
            ).fetchone()
            self.assertIn("登录态：✅ 正常", report["body"])
            cnt = conn.execute(
                "SELECT COUNT(*) FROM alerts WHERE dedupe_key = ?",
                ("login_probe_failed:2026-12-25",),
            ).fetchone()[0]
            self.assertEqual(cnt, 0)

    def test_login_probe_starts_and_stops_chrome(self):
        with temp_env() as (root, cfg, conn):
            state = {"ok": False}
            started, stopped = [], []

            def checker(c):
                return state["ok"]

            def starter(c):
                started.append(1)
                state["ok"] = True

            probe = health_mod.probe_login_state(
                conn, cfg,
                chrome_checker=checker,
                chrome_starter=starter,
                chrome_stopper=lambda c: stopped.append(1),
                login_checker=lambda c: GOOD_HEALTH,
            )
            self.assertTrue(probe["login_ok"])
            self.assertTrue(probe["chrome_started"])
            self.assertEqual(started, [1])
            self.assertEqual(stopped, [1])
            row = conn.execute(
                "SELECT * FROM system_health WHERE check_name='orbit_login_probe' ORDER BY id DESC LIMIT 1"
            ).fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(row["status"], "ok")

    def test_login_probe_keeps_chrome_when_logged_out_and_sets_wait(self):
        # 未登录：Chrome 保留打开 + 写入等待登录状态；已登录：清状态并照常关闭
        with temp_env() as (root, cfg, conn):
            bad_login = lambda cfg_: {
                "name": "orbit_login", "status": "error",
                "detail": "未登录 OKX（805 Token verification failed）",
                "raw": {"logged_in": False, "token_invalid_805": True, "can_post": None},
            }
            state = {"running": False}
            started, stopped = [], []

            def starter(c):
                started.append(1)
                state["running"] = True

            probe = health_mod.probe_login_state(
                conn, cfg,
                chrome_checker=lambda c: state["running"],
                chrome_starter=starter,
                chrome_stopper=lambda c: stopped.append(1),
                login_checker=bad_login,
                now="2026-12-25T08:00:00+08:00",
                source="morning",
            )
            self.assertFalse(probe["login_ok"])
            self.assertTrue(probe["chrome_started"])
            self.assertTrue(probe.get("chrome_kept"))
            self.assertEqual(started, [1])
            self.assertEqual(stopped, [])  # 未登录：不关 Chrome
            wait = health_mod.get_login_wait(conn)
            self.assertIsNotNone(wait)
            self.assertEqual(wait["since"], "2026-12-25T08:00:00+08:00")
            self.assertEqual(wait["deadline"], "2026-12-25T10:00:00+08:00")
            self.assertEqual(wait["source"], "morning")
            self.assertTrue(wait["started_by_us"])

            # 再次巡检时已登录：清掉等待状态
            probe2 = health_mod.probe_login_state(
                conn, cfg,
                chrome_checker=lambda c: True,
                chrome_stopper=lambda c: stopped.append(1),
                login_checker=lambda c: GOOD_HEALTH,
                now="2026-12-25T08:30:00+08:00",
            )
            self.assertTrue(probe2["login_ok"])
            self.assertIsNone(health_mod.get_login_wait(conn))

    def test_login_probe_blocked_not_treated_as_logged_out(self):
        # 已登录但被门禁拦截（canPost=False）不算「未登录」：不进入等待登录
        with temp_env() as (root, cfg, conn):
            blocked_health = lambda cfg_: {
                "name": "orbit_login", "status": "warn",
                "detail": "已登录但被 OrbitGuard 门禁拦截：KYC_NOT_PASS",
                "raw": {"logged_in": True, "token_invalid_805": False, "can_post": False},
            }
            probe = health_mod.probe_login_state(
                conn, cfg,
                chrome_checker=lambda c: True,
                login_checker=blocked_health,
                now="2026-12-25T08:00:00+08:00",
            )
            self.assertFalse(probe["login_ok"])
            self.assertFalse(probe.get("chrome_kept"))
            self.assertIsNone(health_mod.get_login_wait(conn))

    def test_tick_login_wait_poll_recovers_closes_chrome_and_notifies(self):
        with temp_env() as (root, cfg, conn):
            now_s = "2026-12-25T08:05:00+08:00"
            self._seed_last_runs_now(conn, now_s)
            health_mod.set_login_wait(
                conn, now_s="2026-12-25T08:00:00+08:00",
                source="morning", started_by_us=True, detail="未登录 OKX",
            )
            stopped = []
            res = scheduler_mod.tick(
                conn, cfg, now=now_s, llm=object(),
                steps=self._all_steps([]),
                chrome_checker=lambda c: True,
                chrome_stopper=lambda c: stopped.append(1),
                login_checker=lambda c: GOOD_HEALTH,
            )
            self.assertEqual(res["results"]["login_wait"]["status"], "recovered")
            self.assertIsNone(health_mod.get_login_wait(conn))
            self.assertEqual(stopped, [1])  # 恢复后关闭 Chrome
            alert = conn.execute(
                "SELECT * FROM alerts WHERE dedupe_key = ?",
                ("login_wait_recovered:2026-12-25T08:00:00+08:00",),
            ).fetchone()
            self.assertIsNotNone(alert)
            self.assertEqual(alert["level"], "info")
            self.assertIn("登录已恢复", alert["title"])

    def test_tick_login_wait_poll_waits_then_times_out(self):
        with temp_env() as (root, cfg, conn):
            now_s = "2026-12-25T08:05:00+08:00"
            self._seed_last_runs_now(conn, now_s)
            health_mod.set_login_wait(
                conn, now_s="2026-12-25T08:00:00+08:00",
                source="morning", started_by_us=True, detail="未登录 OKX",
            )
            bad_login = lambda c: {
                "name": "orbit_login", "status": "error",
                "detail": "未登录 OKX（805 Token verification failed）",
                "raw": {"logged_in": False, "token_invalid_805": True, "can_post": None},
            }
            stopped = []
            res = scheduler_mod.tick(
                conn, cfg, now=now_s, llm=object(),
                steps=self._all_steps([]),
                chrome_checker=lambda c: True,
                chrome_stopper=lambda c: stopped.append(1),
                login_checker=bad_login,
            )
            self.assertEqual(res["results"]["login_wait"]["status"], "waiting")
            self.assertIsNotNone(health_mod.get_login_wait(conn))  # 仍在等待
            self.assertEqual(stopped, [])  # 窗口保持打开
            cnt = conn.execute(
                "SELECT COUNT(*) FROM alerts WHERE dedupe_key LIKE 'login_wait_%'"
            ).fetchone()[0]
            self.assertEqual(cnt, 0)  # 等待中不刷告警

            # 超过截止时间 10:00 → 超时：清状态 + 关 Chrome + 告警
            later = "2026-12-25T10:01:00+08:00"
            self._seed_last_runs_now(conn, later)
            res2 = scheduler_mod.tick(
                conn, cfg, now=later, llm=object(),
                steps=self._all_steps([]),
                chrome_checker=lambda c: True,
                chrome_stopper=lambda c: stopped.append(1),
                login_checker=bad_login,
            )
            self.assertEqual(res2["results"]["login_wait"]["status"], "timeout")
            self.assertIsNone(health_mod.get_login_wait(conn))
            self.assertEqual(stopped, [1])
            alert = conn.execute(
                "SELECT * FROM alerts WHERE dedupe_key = ?",
                ("login_wait_timeout:2026-12-25T08:00:00+08:00",),
            ).fetchone()
            self.assertIsNotNone(alert)
            self.assertIn("超时", alert["title"])

    def test_tick_login_wait_poll_ends_when_chrome_closed(self):
        with temp_env() as (root, cfg, conn):
            now_s = "2026-12-25T08:05:00+08:00"
            self._seed_last_runs_now(conn, now_s)
            health_mod.set_login_wait(
                conn, now_s="2026-12-25T08:00:00+08:00",
                source="morning", started_by_us=True, detail="未登录 OKX",
            )
            stopped = []
            res = scheduler_mod.tick(
                conn, cfg, now=now_s, llm=object(),
                steps=self._all_steps([]),
                chrome_checker=lambda c: False,
                chrome_stopper=lambda c: stopped.append(1),
                login_checker=lambda c: GOOD_HEALTH,
            )
            self.assertEqual(res["results"]["login_wait"]["status"], "chrome_closed")
            self.assertIsNone(health_mod.get_login_wait(conn))
            self.assertEqual(stopped, [1])  # best-effort 幂等关闭
            alert = conn.execute(
                "SELECT * FROM alerts WHERE dedupe_key = ?",
                ("login_wait_chrome_closed:2026-12-25T08:00:00+08:00",),
            ).fetchone()
            self.assertIsNotNone(alert)

    def test_stop_chrome_skips_while_login_wait_active(self):
        with temp_env() as (root, cfg, conn):
            stopped = []
            stopper = lambda c: stopped.append(1)
            health_mod.set_login_wait(
                conn, now_s=health_mod.now_iso(cfg.tz), timeout_min=120,
                source="morning", started_by_us=True, detail="未登录 OKX",
            )
            self.assertTrue(capture_mod.login_wait_active(cfg))
            self.assertFalse(capture_mod.stop_chrome(cfg, chrome_stopper=stopper))
            self.assertEqual(stopped, [])  # 等待登录期间不关浏览器
            # force=True 强制关闭不受影响
            self.assertTrue(capture_mod.stop_chrome(cfg, chrome_stopper=stopper, force=True))
            self.assertEqual(stopped, [1])
            # 状态已过期：照常关闭
            conn.execute(
                "UPDATE settings SET value = ? WHERE key = ?",
                (json.dumps({
                    "since": "2020-01-01T00:00:00+08:00",
                    "deadline": "2020-01-01T02:00:00+08:00",
                    "source": "x", "started_by_us": True, "detail": "",
                }), "login_wait_state"),
            )
            conn.commit()
            self.assertFalse(capture_mod.login_wait_active(cfg))
            self.assertTrue(capture_mod.stop_chrome(cfg, chrome_stopper=stopper))
            self.assertEqual(stopped, [1, 1])

    def test_tick_skips_pending_long_post_in_publish_loop(self):
        # 长文待审核（approval_status=pending）不进入自动发布循环
        with temp_env() as (root, cfg, conn):
            now_s = "2026-12-25T10:10:00+08:00"
            self._seed_last_runs_now(conn, now_s)
            pid = insert_post(
                conn, post_date="2026-12-25", status="ready",
                target_at="2026-12-25T10:00:00+08:00",
                post_kind="long", approval_status="pending",
                final_text="长文正文" * 150, article_title="待审核长文",
                ending_type="陈述", has_images=0, source_origin="auto",
            )
            res = scheduler_mod.tick(
                conn, cfg, now=now_s, llm=object(), steps=self._all_steps([]),
            )
            self.assertNotIn("publish", res["executed"])
            self.assertEqual(res["skipped"].get("publish"), "no_due_ready_post")
            row = conn.execute("SELECT status, approval_status FROM posts WHERE id=?", (pid,)).fetchone()
            self.assertEqual(row["status"], "ready")
            self.assertEqual(row["approval_status"], "pending")

    def test_default_prepare_step_notifies_long_review(self):
        with temp_env() as (root, cfg, conn):
            with patch.object(
                pipeline_mod, "run_prepare",
                return_value={"status": "ok", "post_id": 52, "approval_status": "pending",
                              "article_title": "标题"},
            ), patch.object(
                tg_bot_mod, "send_long_review_notification",
                return_value={"status": "ok", "message_id": 1},
            ) as mock_send:
                res = scheduler_mod.default_prepare_step(conn, cfg, llm=object(), post_id=52)
                self.assertEqual(res["review_notification"], {"status": "ok", "message_id": 1})
                mock_send.assert_called_once_with(conn, cfg, 52)

            # 普通短帖 prepare：不推长文审核消息
            with patch.object(
                pipeline_mod, "run_prepare",
                return_value={"status": "ok", "post_id": 49},
            ), patch.object(
                tg_bot_mod, "send_long_review_notification", return_value={"status": "ok"},
            ) as mock_send2:
                res2 = scheduler_mod.default_prepare_step(conn, cfg, llm=object(), post_id=49)
                mock_send2.assert_not_called()
                self.assertNotIn("review_notification", res2)

    def test_tick_comment_sync_and_replies_for_new_comment(self):
        with temp_env() as (root, cfg, conn):
            self._seed_last_runs_now(conn, self.MORNING)
            insert_post(
                conn, post_date="2026-12-25", status="published",
                actual_at="2026-12-25T09:45:00+08:00", content_id="c-due",
                final_text="已发布帖子正文",
            )
            conn.execute(
                "INSERT INTO comments(content_id, comment_id, author_name, text, comment_time, "
                "classification, action, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
                ("c-due", "cmt-new", "读者", "不错", "2026-12-25T09:55:00+08:00",
                 "unclassified", "new", "2026-12-25T09:55:00+08:00", "2026-12-25T09:55:00+08:00"),
            )
            conn.commit()
            calls = []
            res = scheduler_mod.tick(
                conn, cfg, now=self.MORNING, llm=object(), steps=self._all_steps(calls)
            )
            self.assertIn("comments_sync", res["executed"])
            # 虽然有 10 分钟间隔，但有新的未分类评论 → replies 立刻跑
            self.assertIn("replies", res["executed"])
            self.assertEqual(
                [c["task"] for c in calls if c["task"] in ("comments_sync", "replies")],
                ["comments_sync", "replies"],
            )

    def test_run_loop_single_iteration(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = make_config(Path(td))
            with patch("automation.scheduler.tick", return_value={"status": "ok", "executed": []}) as mock_tick:
                rc = scheduler_mod.run_loop(
                    cfg, interval_sec=0, max_iterations=1, llm=object(),
                )
            self.assertEqual(rc, 0)
            self.assertEqual(mock_tick.call_count, 1)
            self.assertEqual(mock_tick.call_args.kwargs.get("llm") is not None, True)


class TestDailyTraffic(unittest.TestCase):
    def test_build_daily_traffic_live_and_alert(self):
        with temp_env() as (root, cfg, conn):
            pid = insert_post(
                conn, post_date="2026-12-26", status="published", content_id="C-TRAFFIC-1",
                actual_at="2026-12-26T14:41:50+08:00", summary="周末 BTC/ETH 关键位速评",
            )
            # 昨天的帖子不计入今日流量
            insert_post(
                conn, post_date="2026-12-25", status="published", content_id="C-OLD",
                actual_at="2026-12-25T10:00:00+08:00", summary="昨天的帖子",
            )
            res = traffic_mod.build_daily_traffic(
                conn, cfg, now="2026-12-26T22:31:00+08:00",
                api_client=FakeApi(), notify=True,
            )
            self.assertEqual(res["status"], "ok")
            self.assertEqual([it["post_id"] for it in res["items"]], [pid])
            it = res["items"][0]
            self.assertEqual(it["source"], "live")
            self.assertEqual(it["view_count"], 100)
            self.assertEqual(it["like_count"], 5)
            self.assertEqual(it["comment_num"], 2)
            self.assertEqual(it["quote_num"], 1)
            # HTML 排版：标题行 + 截至时间 + 合计（加粗）+ 单篇明细
            self.assertIn("每日流量 · 2026-12-26", res["text"])
            self.assertIn("截至 22:31 ｜ 今日已发 <b>1</b> 篇", res["text"])
            self.assertIn("<b>合计</b>：阅读 <b>100</b> ｜ 赞 5 ｜ 评论 2 ｜ 转发 1", res["text"])
            self.assertIn(f"<b>1.</b> #{pid} · 14:41 · 周末 BTC/ETH 关键位速评", res["text"])
            self.assertIn("阅读 <b>100</b> · 赞 5 · 评论 2 · 转发 1", res["text"])
            self.assertNotIn("【告警】", res["text"])
            alert = conn.execute(
                "SELECT * FROM alerts WHERE dedupe_key=?", ("traffic_daily:2026-12-26",)
            ).fetchone()
            self.assertIsNotNone(alert)
            self.assertEqual(alert["level"], "info")
            self.assertEqual(alert["channel"], "telegram")
            self.assertEqual(alert["title"], "每日流量 2026-12-26")
            self.assertEqual(alert["body"], res["text"])

    def test_build_daily_traffic_falls_back_to_snapshot_and_empty_day(self):
        with temp_env() as (root, cfg, conn):
            pid = insert_post(
                conn, post_date="2026-12-26", status="published", content_id="C-SNAP",
                actual_at="2026-12-26T15:07:44+08:00", summary="量能复盘",
            )
            conn.execute(
                "INSERT INTO post_metrics(content_id, snapshot_label, captured_at, "
                "view_count, like_count, comment_num, quote_num) VALUES (?,?,?,?,?,?,?)",
                ("C-SNAP", "15m", "2026-12-26T15:22:00+08:00", 12, 3, 1, 0),
            )
            conn.commit()

            class BrokenApi:
                def content_detail(self, cid):
                    raise RuntimeError("网络失败")

            res = traffic_mod.build_daily_traffic(
                conn, cfg, now="2026-12-26T22:31:00+08:00",
                api_client=BrokenApi(), notify=False,
            )
            self.assertEqual(res["items"][0]["post_id"], pid)
            self.assertEqual(res["items"][0]["source"], "snapshot")
            self.assertEqual(res["items"][0]["view_count"], 12)
            self.assertIn("最近快照", res["text"])
            self.assertIsNone(res["alert_id"])  # notify=False 不写告警

            # 空的一天
            res_empty = traffic_mod.build_daily_traffic(
                conn, cfg, now="2026-12-27T22:31:00+08:00", api_client=FakeApi(),
            )
            self.assertEqual(res_empty["items"], [])
            self.assertIn("还没有已发布帖子", res_empty["text"])

    def test_daily_traffic_html_sorted_by_views_and_escaped(self):
        class RankApi:
            def content_detail(self, cid):
                views = {"C-LOW": 50, "C-HIGH": 1200}[cid]
                return {
                    "viewCount": views, "likeCount": 0, "commentNum": 0, "quoteCount": 0,
                    "contentList": [{"contentId": cid}],
                }

        with temp_env() as (root, cfg, conn):
            p_low = insert_post(
                conn, post_date="2026-12-26", status="published", content_id="C-LOW",
                actual_at="2026-12-26T10:00:00+08:00", summary="早发的小流量",
            )
            p_high = insert_post(
                conn, post_date="2026-12-26", status="published", content_id="C-HIGH",
                actual_at="2026-12-26T12:00:00+08:00", summary="A&B <高流量> 复盘",
            )
            res = traffic_mod.build_daily_traffic(
                conn, cfg, now="2026-12-26T22:31:00+08:00", api_client=RankApi(),
            )
            text = res["text"]
            # 按阅读量降序：高流量排第 1
            self.assertLess(text.index(f"#{p_high}"), text.index(f"#{p_low}"))
            self.assertIn(f"<b>1.</b> #{p_high}", text)
            self.assertIn(f"<b>2.</b> #{p_low}", text)
            self.assertIn("阅读 <b>1,200</b>", text)
            # 每篇之间空一行
            self.assertIn("\n\n<b>2.</b>", text)
            # 摘要里的 & < > 转义，避免 HTML 解析失败
            self.assertIn("A&amp;B &lt;高流量&gt; 复盘", text)

    def test_flush_alerts_sends_traffic_html_and_other_alerts_plain(self):
        class FakeTg:
            def __init__(self):
                self.sent = []

            def is_configured(self):
                return True

            def send_message(self, text, chat_id=None, **kwargs):
                self.sent.append({"text": text, "kwargs": kwargs})
                return {"message_id": len(self.sent)}

        with temp_env() as (root, cfg, conn):
            insert_post(
                conn, post_date="2026-12-26", status="published", content_id="C-HTML",
                actual_at="2026-12-26T14:41:50+08:00", summary="周末复盘",
            )
            traffic_mod.build_daily_traffic(
                conn, cfg, now="2026-12-26T22:31:00+08:00", api_client=FakeApi(), notify=True,
            )
            dbmod.enqueue_alert(
                conn, "other:1", level="warn", title="普通告警", body="详情",
                channel="telegram", cooldown_sec=0,
            )
            fake = FakeTg()
            res = notify_tg_mod.flush_alerts(conn, cfg, max_batch=5, client=fake)
            self.assertEqual(res["sent"], 2)
            traffic_msg = [m for m in fake.sent if "每日流量" in m["text"]][0]
            self.assertEqual(traffic_msg["kwargs"].get("parse_mode"), "HTML")
            self.assertNotIn("【告警】", traffic_msg["text"])
            self.assertIn("<b>合计</b>", traffic_msg["text"])
            other_msg = [m for m in fake.sent if "普通告警" in m["text"]][0]
            self.assertIsNone(other_msg["kwargs"].get("parse_mode"))
            self.assertTrue(other_msg["text"].startswith("【告警】"))


if __name__ == "__main__":
    unittest.main()
