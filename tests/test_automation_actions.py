# -*- coding: utf-8 -*-
"""受控读写动作层（automation.actions）测试。

覆盖：总览聚合 get_overview、帖子/评论受控动作白名单与校验、
设置白名单校验与跨字段检查、列表查询基础校验。
"""

import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from automation import actions
from automation import db as dbmod
from automation.config import get_tz, now_iso


def _iso(dt):
    return dt.isoformat(timespec="seconds")


def _ts(day_shift=0, hour=12, minute=0):
    now = datetime.now(get_tz())
    base = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    return _iso(base + timedelta(days=day_shift))


def _future_sec(sec=120):
    return _iso(datetime.now(get_tz()) + timedelta(seconds=sec))


def insert_post(conn, **fields):
    data = {
        "created_at": _ts(0, 12, 0),
        "updated_at": _ts(0, 12, 0),
        "source_origin": "auto",
        "has_images": 0,
    }
    data.update(fields)
    cols = list(data.keys())
    cur = conn.execute(
        "INSERT INTO posts(" + ", ".join(cols) + ") VALUES ("
        + ", ".join("?" for _ in cols) + ")",
        [data[c] for c in cols],
    )
    conn.commit()
    return int(cur.lastrowid)


def insert_comment(conn, comment_id, text, **fields):
    data = {
        "content_id": "cid-1",
        "comment_id": comment_id,
        "author_name": "网友甲",
        "text": text,
        "comment_time": _ts(0, 9, 0),
        "classification": "normal",
        "action": "new",
        "created_at": _ts(0, 12, 0),
        "updated_at": _ts(0, 12, 0),
    }
    data.update(fields)
    cols = list(data.keys())
    cur = conn.execute(
        "INSERT INTO comments(" + ", ".join(cols) + ") VALUES ("
        + ", ".join("?" for _ in cols) + ")",
        [data[c] for c in cols],
    )
    conn.commit()
    return int(cur.lastrowid)


class TestAutomationActions(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "actions.db"
        self.conn = dbmod.init_db(self.db_path)
        self.today = datetime.now(get_tz()).strftime("%Y-%m-%d")
        self.yesterday = (datetime.now(get_tz()) - timedelta(days=1)).strftime("%Y-%m-%d")

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    # ------------------------------------------------------------------
    # get_overview
    # ------------------------------------------------------------------

    def test_get_overview_aggregates(self):
        insert_post(
            self.conn, post_date=self.today, status="published",
            actual_at=_ts(0, 9, 0), summary="已发帖", content_id="1001",
        )
        insert_post(
            self.conn, post_date=self.today, status="planned",
            target_at=_ts(0, 18, 0), summary="待发帖",
        )
        insert_post(
            self.conn, post_date=self.today, status="failed",
            target_at=_ts(0, 11, 0), summary="失败帖", last_error="超时",
        )
        insert_post(
            self.conn, post_date=self.yesterday, status="skipped", summary="跳过帖",
        )
        insert_comment(self.conn, "c1", "待处理 1", action="new")
        insert_comment(self.conn, "c2", "待处理 2", action="needs_human")
        insert_comment(self.conn, "c3", "排队中", action="pending_reply",
                       planned_reply_at=_future_sec(), reply_text="回复", reply_status="queued")
        insert_comment(self.conn, "c4", "已回复", action="replied")
        insert_comment(self.conn, "c5", "已忽略", action="ignored")

        dbmod.enqueue_alert(self.conn, "k-pending", level="warn", title="待发告警",
                            body="详情", cooldown_sec=0)
        dbmod.enqueue_alert(self.conn, "k-sent", level="info", title="已发告警",
                            body="详情", cooldown_sec=0)
        self.conn.execute(
            "UPDATE alerts SET sent_status = 'sent' WHERE dedupe_key = 'k-sent'"
        )
        self.conn.commit()

        dbmod.record_health(self.conn, "proxy_api", "error", "旧记录", checked_at=_ts(-1, 8, 0))
        dbmod.record_health(self.conn, "proxy_api", "ok", "代理正常", checked_at=_ts(0, 8, 0))
        dbmod.record_health(
            self.conn, "orbit_login", "error", "未登录 OKX（805 Token verification failed）",
            raw={"token_invalid_805": True}, checked_at=_ts(0, 8, 1),
        )
        dbmod.record_step_run(
            self.conn, "publish_post", started_at=_ts(0, 9, 0),
            finished_at=_ts(0, 9, 1), duration_ms=1000, status="error",
            summary="发布失败", error_text="timeout",
        )

        ov = actions.get_overview(self.conn)

        self.assertEqual(ov["total_posts"], 4)
        self.assertEqual(ov["status_counts"]["published"], 1)
        self.assertEqual(ov["status_counts"]["planned"], 1)
        self.assertEqual(ov["status_counts"]["failed"], 1)
        self.assertEqual(ov["status_counts"]["skipped"], 1)

        today = ov["today"]
        self.assertEqual(today["date"], self.today)
        self.assertEqual(today["total"], 3)
        self.assertEqual(today["published"], 1)
        self.assertEqual(today["planned"], 1)
        self.assertEqual(today["failed"], 1)
        self.assertEqual(today["skipped"], 0)

        self.assertEqual(ov["pending_comments"], 2)
        self.assertEqual(ov["comment_buckets"], {"all": 5, "human": 2, "queue": 1, "done": 2})
        self.assertEqual(ov["pending_alerts"], 1)
        self.assertEqual(ov["alert_counts"]["pending"], 1)
        self.assertEqual(ov["alert_counts"]["sent"], 1)

        hi = ov["health_indicators"]
        self.assertEqual(hi["database"]["status"], "ok")
        self.assertEqual(hi["proxy"]["status"], "ok")  # 取最新一条
        self.assertEqual(hi["login"]["status"], "error")
        self.assertTrue(hi["login"]["token_invalid_805"])
        self.assertEqual(ov["health_overall"], "error")

        latest_by_name = {r["check_name"]: r for r in ov["latest_health"]}
        self.assertEqual(set(latest_by_name), {"proxy_api", "orbit_login"})

        hb = ov["last_heartbeat"]
        self.assertIsNotNone(hb)
        self.assertEqual(hb["source"], "step_runs")
        self.assertEqual(hb["name"], "publish_post")
        self.assertGreaterEqual(hb["age_seconds"], 0)
        self.assertEqual(len(ov["recent_steps"]), 1)

        self.assertIs(ov["settings"]["paused"], False)
        self.assertEqual(ov["settings"]["publish_mode"], "draft_only")
        self.assertEqual(ov["settings_raw"]["paused"], "0")

    # ------------------------------------------------------------------
    # update_settings
    # ------------------------------------------------------------------

    def test_update_settings_validation_and_types(self):
        s = actions.get_settings_typed(self.conn)
        self.assertIs(s["paused"], False)
        self.assertEqual(s["publish_mode"], "draft_only")
        self.assertIs(s["auto_reply_enabled"], False)
        self.assertEqual(s["daily_min_posts"], 3)
        self.assertEqual(s["daily_max_posts"], 6)
        self.assertEqual(s["min_interval_min"], 25)
        self.assertEqual(s["quiet_start"], "00:00")
        self.assertEqual(s["quiet_end"], "07:30")

        res = actions.update_settings(self.conn, {
            "paused": True,
            "publish_mode": "auto",
            "auto_reply_enabled": "0",
            "daily_min_posts": "2",
            "daily_max_posts": 8,
            "min_interval_min": 30,
            "quiet_start": "23:00",
            "quiet_end": "7:05",
        })
        self.assertIs(res["settings"]["paused"], True)
        self.assertEqual(res["settings"]["publish_mode"], "auto_publish")
        self.assertEqual(res["settings"]["daily_max_posts"], 8)
        self.assertEqual(res["settings"]["quiet_end"], "07:05")
        self.assertEqual(dbmod.get_setting(self.conn, "paused"), "1")
        self.assertEqual(dbmod.get_setting(self.conn, "quiet_end"), "07:05")
        self.assertEqual(dbmod.get_setting(self.conn, "publish_mode"), "auto_publish")

        # 未知键整体拒绝，不产生部分写入
        with self.assertRaises(ValueError):
            actions.update_settings(self.conn, {"paused": False, "hack": 1})
        self.assertEqual(dbmod.get_setting(self.conn, "paused"), "1")

        bad_patches = [
            {},
            None,
            {"paused": "maybe"},
            {"auto_reply_enabled": 2},
            {"publish_mode": "hack"},
            {"publish_mode": 123},
            {"daily_min_posts": "abc"},
            {"daily_min_posts": -1},
            {"daily_min_posts": 60},
            {"daily_max_posts": 0},
            {"daily_max_posts": 101},
            {"min_interval_min": 2000},
            {"min_interval_min": True},
            {"quiet_start": "25:00"},
            {"quiet_end": "07:60"},
            {"quiet_end": "7点30"},
            {"daily_min_posts": 9},  # 大于当前 daily_max_posts=8
        ]
        for patch in bad_patches:
            with self.subTest(patch=patch):
                with self.assertRaises(ValueError):
                    actions.update_settings(self.conn, patch)
        self.assertEqual(dbmod.get_setting(self.conn, "daily_min_posts"), "2")
        self.assertEqual(dbmod.get_setting(self.conn, "min_interval_min"), "30")

        res2 = actions.update_settings(self.conn, {"daily_min_posts": 4})
        self.assertEqual(res2["updated"], ["daily_min_posts"])
        self.assertEqual(res2["settings"]["daily_min_posts"], 4)
        self.assertIs(res2["settings"]["paused"], True)

    # ------------------------------------------------------------------
    # update_post_action
    # ------------------------------------------------------------------

    def test_update_post_action_whitelist_and_note(self):
        now_s = now_iso()
        pid = insert_post(
            self.conn, post_date=self.today, status="planned", summary="待处理",
            review_notes_json=json.dumps({"reviewer": "ok"}, ensure_ascii=False),
            last_error="旧错误", created_at=now_s, updated_at=now_s,
        )

        # 禁止直接置为 published 及未知动作
        for bad in ("published", "publish", "delete", ""):
            with self.subTest(action=bad):
                with self.assertRaises(ValueError):
                    actions.update_post_action(self.conn, pid, bad)
        with self.assertRaises(ValueError):
            actions.update_post_action(self.conn, "not-a-number", "skip")
        with self.assertRaises(ValueError):
            actions.update_post_action(self.conn, pid, "mark_ready", note=123)
        with self.assertRaises(ValueError):
            actions.update_post_action(self.conn, pid, "mark_ready", note="x" * 1001)
        row = self.conn.execute("SELECT status FROM posts WHERE id=?", (pid,)).fetchone()
        self.assertEqual(row["status"], "planned")

        r1 = actions.update_post_action(self.conn, pid, "mark_ready", note="人工确认")
        self.assertEqual(r1["previous_status"], "planned")
        self.assertEqual(r1["status"], "ready")
        self.assertEqual(r1["note"], "人工确认")
        row = self.conn.execute("SELECT * FROM posts WHERE id=?", (pid,)).fetchone()
        self.assertEqual(row["status"], "ready")
        self.assertIsNone(row["last_error"])
        notes = json.loads(row["review_notes_json"])
        self.assertEqual(notes["reviewer"], "ok")
        self.assertEqual(notes["manual_action"], "mark_ready")
        self.assertEqual(notes["manual_note"], "人工确认")
        self.assertIn("manual_action_at", notes)

        r2 = actions.update_post_action(self.conn, pid, "reset_planned")
        self.assertEqual(r2["previous_status"], "ready")
        self.assertEqual(r2["status"], "planned")

        r3 = actions.update_post_action(self.conn, pid, "skip")
        self.assertEqual(r3["status"], "skipped")
        self.assertIsNone(actions.update_post_action(self.conn, 999999, "skip"))

        # 不允许产生 published 状态
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) AS c FROM posts WHERE status='published'").fetchone()["c"],
            0,
        )

    # ------------------------------------------------------------------
    # update_comment_action
    # ------------------------------------------------------------------

    def test_update_comment_action_whitelist_and_rules(self):
        insert_comment(self.conn, "ext-1", "<script>x</script>")
        insert_comment(self.conn, "ext-2", "hi")
        internal_id1 = self.conn.execute(
            "SELECT id FROM comments WHERE comment_id='ext-1'"
        ).fetchone()["id"]

        with self.assertRaises(ValueError):
            actions.update_comment_action(self.conn, "ext-1", "replied")
        with self.assertRaises(ValueError):
            actions.update_comment_action(self.conn, "ext-1", "queue_reply")  # 没有回复内容
        with self.assertRaises(ValueError):
            actions.update_comment_action(self.conn, "ext-1", "save_draft", reply_text="   ")
        with self.assertRaises(ValueError):
            actions.update_comment_action(self.conn, "ext-1", "save_draft", reply_text=123)
        with self.assertRaises(ValueError):
            actions.update_comment_action(self.conn, "ext-1", "queue_reply", reply_text="y" * 4001)
        self.assertIsNone(actions.update_comment_action(self.conn, "missing", "ignore"))

        r = actions.update_comment_action(
            self.conn, "ext-1", "save_draft", reply_text="草稿 <b>内容</b>"
        )
        self.assertEqual(r["db_action"], "needs_human")
        self.assertEqual(r["reply_status"], "draft")
        self.assertEqual(r["reply_text"], "草稿 <b>内容</b>")

        r = actions.update_comment_action(self.conn, "ext-1", "queue_reply", reply_text="排队回复")
        self.assertEqual(r["action"], "queue_reply")
        self.assertEqual(r["db_action"], "pending_reply")
        self.assertEqual(r["reply_status"], "queued")
        self.assertIsNotNone(r["planned_reply_at"])
        self.assertGreater(r["seconds_until_reply"], 0)
        self.assertEqual(r["reply_text"], "排队回复")

        r = actions.update_comment_action(self.conn, "ext-1", "ignore")
        self.assertEqual(r["db_action"], "ignored")
        row = self.conn.execute("SELECT * FROM comments WHERE comment_id='ext-1'").fetchone()
        self.assertIsNone(row["planned_reply_at"])

        # 用内部整数 id 与数字字符串也能定位
        r = actions.update_comment_action(self.conn, int(internal_id1), "needs_human")
        self.assertEqual(r["comment_id"], "ext-1")
        self.assertEqual(r["db_action"], "needs_human")
        r = actions.update_comment_action(self.conn, str(int(internal_id1)), "ignore")
        self.assertEqual(r["db_action"], "ignored")

        # 评论不能被直接标记为 replied（只允许白名单动作）
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) AS c FROM comments WHERE action='replied'").fetchone()["c"],
            0,
        )

    # ------------------------------------------------------------------
    # list_posts / list_comments 基础校验
    # ------------------------------------------------------------------

    def test_list_posts_and_comments_basic(self):
        today_pid = insert_post(
            self.conn, post_date=self.today, status="planned", summary="BTC 观察",
        )
        insert_post(self.conn, post_date=self.today, status="published", summary="ETH 复盘")
        insert_comment(self.conn, "c1", "求更新", action="new")
        insert_comment(self.conn, "c2", "排队", action="pending_reply",
                       planned_reply_at=_future_sec(), reply_text="稍后回复", reply_status="queued")

        items = actions.list_posts(self.conn, date=self.today)
        self.assertEqual(len(items), 2)
        planned = [p for p in items if p["id"] == today_pid][0]
        self.assertEqual(planned["status"], "planned")
        self.assertEqual(planned["image_paths"], [])
        self.assertIsNone(planned["latest_metric"])

        human = actions.list_comments(self.conn, bucket="human")
        self.assertEqual([c["comment_id"] for c in human], ["c1"])
        queue = actions.list_comments(self.conn, bucket="queue")
        self.assertEqual([c["comment_id"] for c in queue], ["c2"])
        self.assertGreater(queue[0]["seconds_until_reply"], 0)
        self.assertEqual(len(actions.list_comments(self.conn, bucket="all")), 2)

        with self.assertRaises(ValueError):
            actions.list_posts(self.conn, date="2026/12/24")
        with self.assertRaises(ValueError):
            actions.list_posts(self.conn, status="not-a-status")
        with self.assertRaises(ValueError):
            actions.list_comments(self.conn, bucket="bad")


if __name__ == "__main__":
    unittest.main()
