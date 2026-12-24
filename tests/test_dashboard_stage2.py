# -*- coding: utf-8 -*-
"""阶段 2 监控面板测试：Queries 聚合/校验 + 真实本地 HTTP 服务（随机端口）。

覆盖：所有主要 GET/POST API、Token 鉴权开关、非法动作拦截、
XSS 无关 JSON 存储、analytics 计算、白名单异步任务接口等。
"""

import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

from automation import db as dbmod
from automation.config import get_tz, load_config
from dashboard import queries
from dashboard.server import (
    MAX_BODY_BYTES,
    TASK_WHITELIST,
    create_server,
)


# ---------------------------------------------------------------------------
# 测试夹具
# ---------------------------------------------------------------------------

def _iso(dt):
    return dt.isoformat(timespec="seconds")


def _ts(day_shift, hour, minute):
    now = datetime.now(get_tz())
    base = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    return _iso(base + timedelta(days=day_shift))


def _insert_post(conn, **fields):
    data = {
        "created_at": _ts(0, 12, 0),
        "updated_at": _ts(0, 12, 0),
        "source_origin": "auto",
        "has_images": 0,
    }
    data.update(fields)
    cols = list(data.keys())
    sql = "INSERT INTO posts(" + ", ".join(cols) + ") VALUES (" + ", ".join("?" for _ in cols) + ")"
    cur = conn.execute(sql, [data[c] for c in cols])
    conn.commit()
    return int(cur.lastrowid)


class FakeTaskRunner:
    """可注入的假任务执行器：支持 gate 卡住任务、指定失败任务。"""

    def __init__(self):
        self.calls = []
        self.lock = threading.Lock()
        self.events = {}
        self.started = {}
        self.fail_tasks = set()

    def gate(self, task):
        ev = threading.Event()
        started = threading.Event()
        self.events[task] = ev
        self.started[task] = started
        return ev, started

    def release_all(self):
        for ev in list(self.events.values()):
            ev.set()

    def __call__(self, task, cfg):
        with self.lock:
            self.calls.append(task)
        if task in self.started:
            self.started[task].set()
        if task in self.events:
            self.events[task].wait(timeout=5)
        if task in self.fail_tasks:
            raise RuntimeError("模拟任务失败")
        if task == "health":
            return {
                "status": "ok",
                "summary": "proxy_api:ok；chrome_cdp:ok；orbit_login:ok；recent_posts:ok",
            }
        if task == "collect":
            return {
                "status": "ok",
                "topics": {"topics_seen": 5},
                "market": {"materials_upserted": 2},
                "errors": [],
            }
        if task == "metrics":
            return {
                "status": "ok",
                "posts_processed": 2,
                "snapshots_written": 3,
                "comments_added": 1,
                "alerts_created": 0,
            }
        return {"status": "ok"}


class HttpClient:
    def __init__(self, base_url):
        self.base_url = base_url.rstrip("/")
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def request(self, method, path, body=None, headers=None, raw_body=None, content_type="application/json"):
        hdrs = dict(headers or {})
        data = None
        if raw_body is not None:
            data = raw_body
            hdrs.setdefault("Content-Type", content_type)
        elif body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            hdrs.setdefault("Content-Type", content_type)
        req = urllib.request.Request(
            self.base_url + path, data=data, headers=hdrs, method=method
        )
        try:
            with self.opener.open(req, timeout=10) as resp:
                status = resp.status
                resp_headers = dict(resp.headers.items())
                raw = resp.read()
        except urllib.error.HTTPError as e:
            status = e.code
            resp_headers = dict(e.headers.items()) if e.headers else {}
            raw = e.read()
        text = raw.decode("utf-8", "replace")
        parsed = None
        if text:
            try:
                parsed = json.loads(text)
            except ValueError:
                parsed = None
        return status, resp_headers, parsed, text

    def get(self, path, headers=None):
        return self.request("GET", path, headers=headers)

    def post(self, path, body=None, headers=None, raw_body=None, content_type="application/json"):
        return self.request(
            "POST", path, body=body, headers=headers,
            raw_body=raw_body, content_type=content_type,
        )


def wait_until(predicate, timeout=4.0, interval=0.05):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        last = predicate()
        if last:
            return last
        time.sleep(interval)
    return last


class DashboardTestBase(unittest.TestCase):
    server_token = ""

    def seed_data(self, conn):
        now = datetime.now(get_tz())
        today_s = now.strftime("%Y-%m-%d")
        yesterday_s = (now - timedelta(days=1)).strftime("%Y-%m-%d")
        self.today_s = today_s

        self.post_ids = {}
        # p1 已发（完整 JSON 字段 + XSS 载荷）
        self.post_ids["p1"] = _insert_post(
            conn,
            post_date=today_s, seq_no=1, status="published", actual_at=_ts(0, 9, 0),
            format_type="模板 A", column_tag="LinLey 风控笔记", topic_id="t1",
            topic_title="BTC 话题", topic_alive=1, ending_type="问句", has_images=1,
            image_paths_json='["drafts/img/a.png", "drafts/img/b.png"]',
            prediction_event_id="999", topic_source="常规盘面", first_hand_note="一手数据",
            summary="BTC 盘面（空仓）",
            outline_json='{"sections": ["盘面", "计划"]}',
            draft_text='初稿内容 <script>alert("xss")</script>',
            review_notes_json='{"ai_use": "起草", "manual_edit": "确认"}',
            gate_report_json='{"passed": true, "errors": []}',
            final_text="最终稿 <img src=x onerror=alert(2)>",
            publish_id="pub1", content_id="1001", review_state=2,
            source_origin="auto",
        )
        # p2 已发（话题下架）
        self.post_ids["p2"] = _insert_post(
            conn,
            post_date=today_s, seq_no=2, status="published", actual_at=_ts(0, 9, 30),
            format_type="模板 B", topic_id="t2", topic_title="ETH 话题", topic_alive=0,
            ending_type="问句", has_images=0, summary="ETH 观察",
            draft_text="ETH 初稿", final_text="ETH 终稿", content_id="1002",
            review_state=1, source_origin="auto",
        )
        # p3 已发
        self.post_ids["p3"] = _insert_post(
            conn,
            post_date=today_s, seq_no=3, status="published", actual_at=_ts(0, 10, 0),
            format_type="模板 A", topic_id="t1", topic_title="BTC 话题", topic_alive=1,
            ending_type="问句", has_images=1, summary="BTC 复盘（空仓）",
            draft_text="BTC 初稿", final_text="BTC 终稿", content_id="1003",
            review_state=2, source_origin="auto",
        )
        # p4 计划中（今日待发）
        self.post_ids["p4"] = _insert_post(
            conn,
            post_date=today_s, seq_no=4, status="planned", target_at=_ts(0, 18, 0),
            format_type="模板 C", topic_id="t3", topic_title="SOL 话题", topic_alive=1,
            ending_type="陈述", has_images=0, summary="SOL 观察",
            draft_text="待发初稿", content_id=None,
        )
        # p5 失败
        self.post_ids["p5"] = _insert_post(
            conn,
            post_date=today_s, status="failed", target_at=_ts(0, 11, 0),
            format_type="模板 C", topic_id="t4", topic_title="DOGE 话题", topic_alive=1,
            ending_type="陈述", has_images=0, summary="失败帖",
            last_error="发布超时",
        )
        # p6 昨日已跳过
        self.post_ids["p6"] = _insert_post(
            conn,
            post_date=yesterday_s, status="skipped",
            format_type="模板 A", topic_id="t5", topic_title="旧话题",
            ending_type="陈述", has_images=0, summary="跳过帖",
        )

        # 流量快照
        dbmod.add_metric(
            conn, "1001", "15m", post_id=self.post_ids["p1"], captured_at=_ts(0, 9, 15),
            view_count=100, like_count=2, comment_num=1, quote_num=0, review_state=2,
            topic_alive=1, raw={"viewCount": 100},
        )
        dbmod.add_metric(
            conn, "1001", "1h", post_id=self.post_ids["p1"], captured_at=_ts(0, 10, 15),
            view_count=200, like_count=4, comment_num=2, quote_num=1, review_state=2,
            topic_alive=1, raw={"viewCount": 200},
        )
        dbmod.add_metric(
            conn, "1002", "15m", post_id=self.post_ids["p2"], captured_at=_ts(0, 9, 45),
            view_count=50, like_count=0, comment_num=0, quote_num=0, review_state=1,
            topic_alive=0,
        )
        dbmod.add_metric(
            conn, "1002", "manual", post_id=self.post_ids["p2"], captured_at=_ts(0, 10, 45),
            view_count=60, like_count=1, comment_num=0, quote_num=0, review_state=1,
            topic_alive=0,
        )
        dbmod.add_metric(
            conn, "1003", "15m", post_id=self.post_ids["p3"], captured_at=_ts(0, 10, 15),
            view_count=150, like_count=3, comment_num=1, quote_num=0, review_state=2,
            topic_alive=1,
        )
        dbmod.add_metric(
            conn, "1003", "1h", post_id=self.post_ids["p3"], captured_at=_ts(0, 11, 15),
            view_count=300, like_count=6, comment_num=3, quote_num=1, review_state=2,
            topic_alive=1,
        )

        # 评论
        now_s = _ts(0, 12, 0)
        comments = [
            ("1001", "c1", "甲", "写得不错 <script>alert('c')</script>", "normal", "new", None, None, None),
            ("1002", "c2", "乙", "求更新", "unclassified", "needs_human", None, None, None),
            ("1001", "c3", "丙", "排队中", "normal", "pending_reply",
             _iso(datetime.now(get_tz()) + timedelta(seconds=120)), "谢谢关注", "queued"),
            ("1002", "c4", "丁", "已回复过", "normal", "replied", None, "已回复内容", "sent"),
            ("1001", "c5", "戊", "广告", "spam", "ignored", None, None, None),
        ]
        for i, (cid, comment_id, author, text, cls, action, planned, reply, rstatus) in enumerate(comments):
            conn.execute(
                "INSERT INTO comments(content_id, comment_id, author_name, text, comment_time, "
                "classification, action, planned_reply_at, reply_text, reply_status, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (cid, comment_id, author, text, _ts(0, 9, 20 + i), cls, action,
                 planned, reply, rstatus, now_s, now_s),
            )
        conn.commit()

        # 话题
        conn.execute(
            "INSERT INTO topics(topic_id, title, description, post_count, read_count, is_alive, "
            "first_seen_at, last_seen_at, last_missing_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("t1", "BTC 话题", "BTC 讨论", 5, 1000, 1, _ts(-2, 8, 0), _ts(0, 8, 0), None),
        )
        conn.execute(
            "INSERT INTO topics(topic_id, title, description, post_count, read_count, is_alive, "
            "first_seen_at, last_seen_at, last_missing_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("t2", "ETH 话题", "ETH 讨论", 2, 200, 0, _ts(-2, 8, 0), _ts(-1, 8, 0), _ts(0, 8, 10)),
        )
        conn.execute(
            "INSERT INTO topics(topic_id, title, description, post_count, read_count, is_alive, "
            "first_seen_at, last_seen_at, last_missing_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("t3", "SOL 话题", "SOL 讨论", 1, 50, 1, _ts(-1, 8, 0), _ts(0, 8, 0), None),
        )
        conn.commit()

        # step_runs
        dbmod.record_step_run(
            conn, "collect_topics", started_at=_ts(0, 8, 0),
            finished_at=_iso(
                datetime.now(get_tz()).replace(hour=8, minute=0, second=1, microsecond=0)
            ),
            duration_ms=1000, status="ok", summary="topics_seen=3",
        )
        dbmod.record_step_run(
            conn, "publish_post", post_id=self.post_ids["p5"],
            started_at=_ts(0, 11, 0), finished_at=_ts(0, 11, 0),
            duration_ms=2000, status="error", summary="发布失败", error_text="timeout",
        )
        dbmod.record_step_run(
            conn, "health", started_at=_ts(0, 8, 30), finished_at=_ts(0, 8, 30),
            duration_ms=500, status="ok", summary="proxy_api:ok；chrome_cdp:ok",
        )

        # system_health（含一条更早的历史 proxy_api 失败，验证“最新”逻辑）
        dbmod.record_health(
            conn, "proxy_api", "error", "旧记录：代理不可达",
            raw={"error": "old"}, checked_at=_ts(-1, 8, 0),
        )
        dbmod.record_health(
            conn, "proxy_api", "ok", "话题榜返回 1 条",
            raw={"topics": 1}, checked_at=_ts(0, 8, 30),
        )
        dbmod.record_health(
            conn, "chrome_cdp", "ok", "CDP 可用",
            raw={"Browser": "Chrome/131"}, checked_at=_ts(0, 8, 31),
        )
        dbmod.record_health(
            conn, "orbit_login", "error", "未登录 OKX（805 Token verification failed）",
            raw={"logged_in": False, "token_invalid_805": True}, checked_at=_ts(0, 8, 32),
        )
        dbmod.record_health(
            conn, "recent_posts", "warn", "最近 3 篇：reviewState=3 0 篇，topic_alive=0 1 篇",
            raw={"topic_alive_0": ["1002"]}, checked_at=_ts(0, 8, 33),
        )

        # alerts
        conn.execute(
            "INSERT INTO alerts(dedupe_key, level, title, body, channel, sent_status, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("review_state_3:1002", "error", "帖子审核被拒：1002", "reviewState=3", "dashboard",
             "pending", _ts(0, 9, 50)),
        )
        conn.execute(
            "INSERT INTO alerts(dedupe_key, level, title, body, channel, sent_status, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            ("topic_removed:1002", "warn", "帖子话题已下架：1002", "topic_alive 1→0", "dashboard",
             "sent", _ts(0, 9, 51)),
        )
        conn.commit()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.cfg = load_config(
            root_dir=self.root, env={"OKX_TZ": "Asia/Shanghai"}, use_dotenv=False
        )
        self.cfg.ensure_dirs()
        self.conn = dbmod.init_db(self.cfg.db_path)
        self.seed_data(self.conn)
        self.runner = FakeTaskRunner()
        self.server = create_server(
            self.cfg, host="127.0.0.1", port=0,
            token=self.server_token, task_runner=self.runner,
        )
        self.port = int(self.server.server_address[1])
        self.thread = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
        )
        self.thread.start()
        self.client = HttpClient("http://127.0.0.1:%d" % self.port)

    def tearDown(self):
        self.runner.release_all()
        wait_until(lambda: not self.server.job_manager.active_tasks(), timeout=2.0)
        try:
            self.server.shutdown()
            self.server.server_close()
        finally:
            self.thread.join(timeout=5)
            self.conn.close()
            self.tmp.cleanup()


# ---------------------------------------------------------------------------
# 纯 Queries 测试（不经过 HTTP）
# ---------------------------------------------------------------------------

class TestQueriesDirect(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "q.db"
        self.conn = dbmod.init_db(self.db_path)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def test_update_settings_validation_and_types(self):
        s = queries.get_settings_typed(self.conn)
        self.assertIs(s["paused"], False)
        self.assertEqual(s["publish_mode"], "draft_only")
        self.assertIs(s["auto_reply_enabled"], False)
        self.assertEqual(s["daily_min_posts"], 3)
        self.assertEqual(s["daily_max_posts"], 6)
        self.assertEqual(s["min_interval_min"], 25)
        self.assertEqual(s["quiet_start"], "00:00")
        self.assertEqual(s["quiet_end"], "07:30")

        res = queries.update_settings(self.conn, {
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
            queries.update_settings(self.conn, {"paused": False, "hack": 1})
        self.assertEqual(dbmod.get_setting(self.conn, "paused"), "1")

        bad_patches = [
            {},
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
                    queries.update_settings(self.conn, patch)
        # 失败后设置保持不变
        self.assertEqual(dbmod.get_setting(self.conn, "daily_min_posts"), "2")
        self.assertEqual(dbmod.get_setting(self.conn, "min_interval_min"), "30")

        # 合法部分更新
        res2 = queries.update_settings(self.conn, {"daily_min_posts": 4})
        self.assertEqual(res2["updated"], ["daily_min_posts"])
        self.assertEqual(res2["settings"]["daily_min_posts"], 4)

    def test_post_detail_json_and_actions(self):
        now_s = datetime.now(get_tz()).isoformat(timespec="seconds")
        cur = self.conn.execute(
            "INSERT INTO posts(post_date, status, summary, outline_json, review_notes_json, "
            "gate_report_json, image_paths_json, draft_text, content_id, created_at, updated_at) "
            "VALUES (?, 'planned', ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "2026-12-24", "测试 <b>摘要</b>",
                '{"sections": ["a", "b"]}', '{"reviewer": "ok"}',
                '{"passed": false, "errors": ["e1"]}',
                '["a.png", "b.png"]', "<script>alert(1)</script>", "c-json",
                now_s, now_s,
            ),
        )
        pid = int(cur.lastrowid)
        self.conn.commit()

        detail = queries.get_post_detail(self.conn, pid)
        self.assertIsNotNone(detail)
        self.assertEqual(detail["outline"], {"sections": ["a", "b"]})
        self.assertEqual(detail["review_notes"], {"reviewer": "ok"})
        self.assertEqual(detail["gate_report"], {"passed": False, "errors": ["e1"]})
        self.assertEqual(detail["image_paths"], ["a.png", "b.png"])
        self.assertEqual(detail["draft_text"], "<script>alert(1)</script>")
        self.assertEqual(detail["post"]["id"], pid)
        self.assertEqual(detail["metrics"], [])
        self.assertEqual(detail["step_runs"], [])
        self.assertEqual(detail["comments"], [])

        # 非法 JSON 不抛异常
        cur2 = self.conn.execute(
            "INSERT INTO posts(post_date, status, outline_json, review_notes_json, "
            "gate_report_json, image_paths_json, created_at, updated_at) "
            "VALUES ('2026-12-24', 'planned', '{bad', 'not-json', NULL, '{}', ?, ?)",
            (now_s, now_s),
        )
        pid2 = int(cur2.lastrowid)
        self.conn.commit()
        d2 = queries.get_post_detail(self.conn, pid2)
        self.assertIsNone(d2["outline"])
        self.assertIsNone(d2["review_notes"])
        self.assertIsNone(d2["gate_report"])
        self.assertEqual(d2["image_paths"], [])

        # 动作白名单
        with self.assertRaises(ValueError):
            queries.update_post_action(self.conn, pid, "published")
        with self.assertRaises(ValueError):
            queries.update_post_action(self.conn, pid, "publish")
        self.assertEqual(
            self.conn.execute("SELECT status FROM posts WHERE id=?", (pid,)).fetchone()["status"],
            "planned",
        )

        r1 = queries.update_post_action(self.conn, pid, "mark_ready", note="<i>备注</i>")
        self.assertEqual(r1["status"], "ready")
        row = self.conn.execute("SELECT * FROM posts WHERE id=?", (pid,)).fetchone()
        self.assertEqual(row["status"], "ready")
        notes = json.loads(row["review_notes_json"])
        self.assertEqual(notes["manual_action"], "mark_ready")
        self.assertEqual(notes["manual_note"], "<i>备注</i>")
        self.assertEqual(notes["reviewer"], "ok")

        r2 = queries.update_post_action(self.conn, pid, "reset_planned")
        self.assertEqual(r2["previous_status"], "ready")
        self.assertEqual(r2["status"], "planned")
        r3 = queries.update_post_action(self.conn, pid, "skip")
        self.assertEqual(r3["status"], "skipped")

        self.assertIsNone(queries.update_post_action(self.conn, 999999, "skip"))

    def test_comment_actions_direct(self):
        now_s = datetime.now(get_tz()).isoformat(timespec="seconds")
        self.conn.execute(
            "INSERT INTO comments(content_id, comment_id, author_name, text, classification, "
            "action, created_at, updated_at) VALUES ('c1', 'ext-1', '甲', ?, 'normal', 'new', ?, ?)",
            ("<script>x</script>", now_s, now_s),
        )
        self.conn.execute(
            "INSERT INTO comments(content_id, comment_id, author_name, text, classification, "
            "action, created_at, updated_at) VALUES ('c1', 'ext-2', '乙', 'hi', 'normal', 'new', ?, ?)",
            (now_s, now_s),
        )
        self.conn.commit()
        internal_id1 = self.conn.execute(
            "SELECT id FROM comments WHERE comment_id='ext-1'"
        ).fetchone()["id"]

        with self.assertRaises(ValueError):
            queries.update_comment_action(self.conn, "ext-1", "replied")
        with self.assertRaises(ValueError):
            queries.update_comment_action(self.conn, "ext-1", "queue_reply")  # 没有回复内容
        with self.assertRaises(ValueError):
            queries.update_comment_action(self.conn, "ext-1", "save_draft", reply_text="   ")
        with self.assertRaises(ValueError):
            queries.update_comment_action(self.conn, "ext-1", "save_draft", reply_text=123)
        self.assertIsNone(queries.update_comment_action(self.conn, "missing", "ignore"))

        r = queries.update_comment_action(
            self.conn, "ext-1", "save_draft", reply_text="草稿 <script>alert('r')</script>"
        )
        self.assertEqual(r["db_action"], "needs_human")
        self.assertEqual(r["reply_status"], "draft")
        self.assertEqual(r["reply_text"], "草稿 <script>alert('r')</script>")

        r = queries.update_comment_action(self.conn, "ext-1", "queue_reply", reply_text="排队回复")
        self.assertEqual(r["db_action"], "pending_reply")
        self.assertEqual(r["reply_status"], "queued")
        self.assertIsNotNone(r["planned_reply_at"])
        self.assertGreater(r["seconds_until_reply"], 0)
        row = self.conn.execute("SELECT * FROM comments WHERE comment_id='ext-1'").fetchone()
        self.assertEqual(row["reply_text"], "排队回复")
        self.assertIsNotNone(row["planned_reply_at"])

        r = queries.update_comment_action(self.conn, "ext-1", "ignore")
        self.assertEqual(r["db_action"], "ignored")
        row = self.conn.execute("SELECT * FROM comments WHERE comment_id='ext-1'").fetchone()
        self.assertIsNone(row["planned_reply_at"])

        # 用内部整数 id 也能定位到评论
        r = queries.update_comment_action(self.conn, int(internal_id1), "needs_human")
        self.assertEqual(r["comment_id"], "ext-1")
        self.assertEqual(r["db_action"], "needs_human")

    def test_list_health_and_logs_validation(self):
        with self.assertRaises(ValueError):
            queries.list_health_and_logs(self.conn, status="bad")
        with self.assertRaises(ValueError):
            queries.list_comments(self.conn, bucket="bad")
        with self.assertRaises(ValueError):
            queries.list_posts(self.conn, date="2026/12/24")
        with self.assertRaises(ValueError):
            queries.list_posts(self.conn, status="not-a-status")
        with self.assertRaises(ValueError):
            queries.update_settings(self.conn, None)


class TestAnalyticsExact(unittest.TestCase):
    """精确验证 analytics 的平均值 / 中位数 / 分组 / 防机器人指标。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = dbmod.init_db(Path(self.tmp.name) / "a.db")
        c = self.conn
        now_s = "2026-12-21T12:00:00+08:00"

        def add_post(**kw):
            data = {"created_at": now_s, "updated_at": now_s, "source_origin": "auto"}
            data.update(kw)
            cols = list(data.keys())
            cur = c.execute(
                "INSERT INTO posts(" + ",".join(cols) + ") VALUES ("
                + ",".join("?" for _ in cols) + ")",
                [data[k] for k in cols],
            )
            return int(cur.lastrowid)

        pa = add_post(
            post_date="2026-12-20", status="published", actual_at="2026-12-20T10:00:00+08:00",
            format_type="F1", has_images=1, topic_alive=1, ending_type="问句",
            topic_id="T1", topic_title="话题一", summary="含空仓 1", content_id="a",
        )
        pb = add_post(
            post_date="2026-12-20", status="published", actual_at="2026-12-20T10:30:00+08:00",
            format_type="F1", has_images=0, topic_alive=0, ending_type="问句",
            topic_id="T2", topic_title="话题二", summary="普通", content_id="b",
        )
        pc = add_post(
            post_date="2026-12-20", status="published", actual_at="2026-12-20T11:00:00+08:00",
            format_type="F2", has_images=0, topic_alive=1, ending_type="问句",
            topic_id="T1", topic_title="话题一", summary="含空仓 2", content_id="c",
        )
        add_post(
            post_date="2026-12-20", status="planned", target_at="2026-12-20T11:30:00+08:00",
            format_type="F2", has_images=1, topic_alive=1, ending_type="陈述",
            topic_id="T3", topic_title="话题三", summary="计划 空仓",
        )
        add_post(
            post_date="2026-12-20", status="skipped", actual_at="2026-12-20T12:00:00+08:00",
            format_type="F2", has_images=0, topic_alive=1, ending_type="陈述",
            topic_id="T1", topic_title="话题一", summary="跳过 空仓",
        )
        c.commit()

        dbmod.add_metric(c, "a", "15m", post_id=pa, captured_at="2026-12-20T10:15:00+08:00",
                         view_count=100, like_count=10, comment_num=2)
        dbmod.add_metric(c, "a", "1h", post_id=pa, captured_at="2026-12-20T11:00:00+08:00",
                         view_count=200, like_count=20, comment_num=4)
        dbmod.add_metric(c, "a", "manual", post_id=pa, captured_at="2026-12-20T12:00:00+08:00",
                         view_count=250, like_count=25, comment_num=5)
        dbmod.add_metric(c, "b", "15m", post_id=pb, captured_at="2026-12-20T10:45:00+08:00",
                         view_count=200, like_count=20, comment_num=4)
        dbmod.add_metric(c, "b", "1h", post_id=pb, captured_at="2026-12-20T11:30:00+08:00",
                         view_count=400, like_count=40, comment_num=8)
        dbmod.add_metric(c, "c", "15m", post_id=pc, captured_at="2026-12-20T11:15:00+08:00",
                         view_count=300, like_count=30, comment_num=6)
        dbmod.add_metric(c, "c", "import", post_id=pc, captured_at="2026-12-21T09:00:00+08:00",
                         view_count=600, like_count=60, comment_num=12)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def test_by_label_and_groups_and_anti_bot(self):
        data = queries.get_analytics(self.conn)

        # 按快照标签
        labels = {r["snapshot_label"]: r for r in data["by_label"]}
        self.assertEqual(
            [r["snapshot_label"] for r in data["by_label"]],
            ["15m", "1h", "6h", "24h", "72h", "import", "manual"],
        )
        self.assertEqual(labels["15m"]["count"], 3)
        self.assertAlmostEqual(labels["15m"]["avg_view_count"], 200.0)
        self.assertAlmostEqual(labels["15m"]["median_view_count"], 200.0)
        self.assertAlmostEqual(labels["15m"]["avg_like_count"], 20.0)
        self.assertAlmostEqual(labels["15m"]["median_like_count"], 20.0)
        self.assertAlmostEqual(labels["15m"]["avg_comment_num"], 4.0)
        self.assertAlmostEqual(labels["15m"]["median_comment_num"], 4.0)

        self.assertEqual(labels["1h"]["count"], 2)
        self.assertAlmostEqual(labels["1h"]["avg_view_count"], 300.0)
        self.assertAlmostEqual(labels["1h"]["median_view_count"], 300.0)
        self.assertAlmostEqual(labels["1h"]["avg_like_count"], 30.0)
        self.assertAlmostEqual(labels["1h"]["avg_comment_num"], 6.0)

        self.assertEqual(labels["6h"]["count"], 0)
        self.assertIsNone(labels["6h"]["avg_view_count"])
        self.assertIsNone(labels["6h"]["median_view_count"])

        self.assertEqual(labels["import"]["count"], 1)
        self.assertAlmostEqual(labels["import"]["avg_view_count"], 600.0)
        self.assertEqual(labels["manual"]["count"], 1)
        self.assertAlmostEqual(labels["manual"]["avg_view_count"], 250.0)

        # 按 format_type（每篇已发帖取最新快照：A=manual 250, B=1h 400, C=import 600）
        by_fmt = {r["format_type"]: r for r in data["by_format_type"]}
        self.assertEqual(by_fmt["F1"]["count"], 2)
        self.assertAlmostEqual(by_fmt["F1"]["avg_view_count"], 325.0)
        self.assertAlmostEqual(by_fmt["F1"]["avg_like_count"], 32.5)
        self.assertAlmostEqual(by_fmt["F1"]["avg_comment_num"], 6.5)
        self.assertAlmostEqual(by_fmt["F2"]["avg_view_count"], 600.0)
        self.assertEqual(by_fmt["F2"]["count"], 1)

        # 按 has_images
        by_img = {r["has_images"]: r for r in data["by_has_images"]}
        self.assertEqual(by_img[1]["count"], 1)
        self.assertAlmostEqual(by_img[1]["avg_view_count"], 250.0)
        self.assertEqual(by_img[0]["count"], 2)
        self.assertAlmostEqual(by_img[0]["avg_view_count"], 500.0)
        self.assertAlmostEqual(by_img[0]["avg_like_count"], 50.0)

        # 按 topic_alive
        by_topic = {r["topic_alive"]: r for r in data["by_topic_alive"]}
        self.assertEqual(by_topic[1]["count"], 2)
        self.assertAlmostEqual(by_topic[1]["avg_view_count"], 425.0)
        self.assertEqual(by_topic[0]["count"], 1)
        self.assertAlmostEqual(by_topic[0]["avg_view_count"], 400.0)
        self.assertEqual(by_topic[None]["count"], 0)
        self.assertIsNone(by_topic[None]["avg_view_count"])

        # 防机器人提醒（最近 10 篇，排除 skipped）
        ab = data["anti_bot"]
        self.assertEqual(ab["recent_count"], 4)
        self.assertEqual(ab["same_ending"]["max_streak"], 3)
        self.assertEqual(ab["same_ending"]["trailing_streak"], 1)
        self.assertEqual(ab["same_ending"]["trailing_type"], "陈述")
        self.assertEqual(ab["same_ending"]["ending_type"], "问句")
        self.assertTrue(ab["same_ending"]["warn"])
        self.assertEqual(ab["topic_max_count"], 2)
        self.assertTrue(ab["topic_reuse"]["warn"])
        self.assertEqual(
            [(t["topic_id"], t["count"]) for t in ab["topic_reuse"]["repeated"]],
            [("T1", 2)],
        )
        self.assertEqual(ab["empty_position_count"], 3)
        self.assertEqual(ab["empty_position_total"], 4)
        self.assertAlmostEqual(ab["empty_position_ratio"], 0.75)
        self.assertTrue(ab["empty_position"]["warn"])
        self.assertAlmostEqual(ab["avg_interval_min"], 30.0)
        self.assertAlmostEqual(ab["avg_like_count"], (25 + 40 + 60) / 3)
        self.assertAlmostEqual(ab["avg_comment_num"], (5 + 8 + 12) / 3)
        self.assertFalse(ab["low_engagement"])
        warning_keys = {w["key"] for w in ab["warnings"]}
        self.assertTrue({"same_ending", "topic_reuse", "empty_position"}.issubset(warning_keys))
        self.assertNotIn("low_engagement", warning_keys)
        self.assertEqual(data["reminders"], ab["warnings"])


# ---------------------------------------------------------------------------
# HTTP 服务：未启用 Token
# ---------------------------------------------------------------------------

class TestServerNoToken(DashboardTestBase):
    server_token = ""

    def test_ping_static_and_index_features(self):
        status, headers, data, _ = self.client.get("/api/ping")
        self.assertEqual(status, 200)
        self.assertEqual(data, {"ok": True})
        self.assertIn("application/json", headers.get("Content-Type", ""))

        status, headers, _, text = self.client.get("/")
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers.get("Content-Type", ""))
        self.assertIn("OKX 星球", text)
        self.assertIn("prefers-color-scheme", text)
        self.assertIn("textContent", text)
        self.assertNotIn("innerHTML", text)
        for needle in (
            "总览与流水线", "流量与复盘", "评论与回复队列", "健康、话题与日志", "运行设置",
            "紧急暂停", "自动刷新 15s", "仅草稿", "自动发帖", "自动回复",
            "跳过", "重排", "标为待发", "空仓占比", "连续同结尾类型", "话题复用", "低互动",
            "倒计时", "DASHBOARD_TOKEN",
        ):
            self.assertIn(needle, text)
        # 不依赖任何外网 CDN / 字体 / 图表库
        lower = text.lower()
        for forbidden in ("cdn.", "googleapis", "unpkg", "jsdelivr", "cdnjs", "@import url"):
            self.assertNotIn(forbidden, lower)

        # 静态文件路径穿越防护
        status, _, data, _ = self.client.get("/static/..%2Fautomation%2Fconfig.py")
        self.assertIn(status, (403, 404))
        if status == 403:
            self.assertFalse(data["ok"])
        status, _, data, _ = self.client.get("/static/not-exist.js")
        self.assertEqual(status, 404)
        self.assertFalse(data["ok"])

    def test_overview(self):
        status, _, data, _ = self.client.get("/api/overview")
        self.assertEqual(status, 200)
        self.assertIs(data["ok"], True)
        self.assertEqual(data["total_posts"], 6)
        self.assertEqual(data["status_counts"]["published"], 3)
        self.assertEqual(data["status_counts"]["planned"], 1)
        self.assertEqual(data["status_counts"]["failed"], 1)
        self.assertEqual(data["status_counts"]["skipped"], 1)

        today = data["today"]
        self.assertEqual(today["date"], self.today_s)
        self.assertEqual(today["published"], 3)
        self.assertEqual(today["planned"], 1)
        self.assertEqual(today["failed"], 1)
        self.assertEqual(today["skipped"], 0)
        self.assertEqual(today["total"], 5)

        self.assertEqual(data["pending_comments"], 2)
        self.assertEqual(data["comment_buckets"], {"all": 5, "human": 2, "queue": 1, "done": 2})
        self.assertEqual(data["pending_alerts"], 1)
        self.assertEqual(data["alert_counts"]["pending"], 1)
        self.assertEqual(data["alert_counts"]["sent"], 1)

        hi = data["health_indicators"]
        self.assertEqual(hi["database"]["status"], "ok")
        self.assertEqual(hi["proxy"]["status"], "ok")      # 取最新一条（旧失败被覆盖）
        self.assertEqual(hi["cdp"]["status"], "ok")
        self.assertEqual(hi["login"]["status"], "error")
        self.assertTrue(hi["login"]["token_invalid_805"])
        self.assertEqual(data["health_overall"], "error")
        latest_by_name = {r["check_name"]: r for r in data["latest_health"]}
        self.assertEqual(set(latest_by_name), {"proxy_api", "chrome_cdp", "orbit_login", "recent_posts"})
        self.assertEqual(latest_by_name["proxy_api"]["status"], "ok")

        hb = data["last_heartbeat"]
        self.assertIsNotNone(hb)
        self.assertEqual(hb["source"], "step_runs")
        self.assertEqual(hb["name"], "publish_post")
        self.assertEqual(hb["status"], "error")
        self.assertGreaterEqual(hb["age_seconds"], 0)
        self.assertGreaterEqual(len(data["recent_steps"]), 3)

        s = data["settings"]
        self.assertIs(s["paused"], False)
        self.assertEqual(s["publish_mode"], "draft_only")
        self.assertIs(s["auto_reply_enabled"], False)
        self.assertEqual(s["daily_min_posts"], 3)
        self.assertEqual(s["daily_max_posts"], 6)
        self.assertEqual(s["min_interval_min"], 25)
        self.assertEqual(s["quiet_start"], "00:00")
        self.assertEqual(s["quiet_end"], "07:30")
        self.assertEqual(data["settings_raw"]["paused"], "0")

    def test_posts_list_filters_and_pagination(self):
        status, _, data, _ = self.client.get("/api/posts")
        self.assertEqual(status, 200)
        self.assertEqual(data["total"], 6)
        self.assertEqual(len(data["items"]), 6)
        by_id = {p["id"]: p for p in data["items"]}
        p1 = by_id[self.post_ids["p1"]]
        self.assertEqual(p1["latest_metric"]["snapshot_label"], "1h")
        self.assertEqual(p1["latest_metric"]["view_count"], 200)
        self.assertEqual(p1["latest_metric"]["like_count"], 4)
        self.assertEqual(p1["metrics_count"], 2)
        self.assertEqual(p1["image_paths"], ["drafts/img/a.png", "drafts/img/b.png"])
        p2 = by_id[self.post_ids["p2"]]
        self.assertEqual(p2["latest_metric"]["snapshot_label"], "manual")
        self.assertEqual(p2["latest_metric"]["view_count"], 60)
        self.assertEqual(p2["metrics_count"], 2)

        status, _, data, _ = self.client.get("/api/posts?date=" + self.today_s)
        self.assertEqual(status, 200)
        self.assertEqual(data["total"], 5)
        self.assertNotIn(self.post_ids["p6"], [p["id"] for p in data["items"]])

        status, _, data, _ = self.client.get("/api/posts?status=published")
        self.assertEqual(data["total"], 3)
        self.assertTrue(all(p["status"] == "published" for p in data["items"]))

        status, _, data, _ = self.client.get("/api/posts?q=BTC")
        self.assertEqual(data["total"], 2)
        self.assertEqual({p["id"] for p in data["items"]}, {self.post_ids["p1"], self.post_ids["p3"]})

        status, _, data, _ = self.client.get("/api/posts?q=BTC&status=published&date=" + self.today_s)
        self.assertEqual(data["total"], 2)

        status, _, data, _ = self.client.get("/api/posts?q=%25")  # 搜索 % 不应匹配全部
        self.assertEqual(status, 200)
        self.assertEqual(data["total"], 0)

        status, _, data, _ = self.client.get("/api/posts?limit=2&offset=1")
        self.assertEqual(status, 200)
        self.assertEqual(len(data["items"]), 2)
        self.assertEqual(data["total"], 6)
        self.assertEqual(data["limit"], 2)
        self.assertEqual(data["offset"], 1)

        for bad in (
            "/api/posts?status=nope",
            "/api/posts?date=2026/12/24",
            "/api/posts?limit=abc",
            "/api/posts?limit=0",
            "/api/posts?offset=-1",
        ):
            with self.subTest(path=bad):
                status, _, err, _ = self.client.get(bad)
                self.assertEqual(status, 400)
                self.assertIs(err["ok"], False)
                self.assertIn("error", err)

    def test_post_detail_and_actions_and_body_validation(self):
        pid = self.post_ids["p1"]
        status, _, data, _ = self.client.get("/api/posts/%d" % pid)
        self.assertEqual(status, 200)
        self.assertIs(data["ok"], True)
        self.assertEqual(data["post"]["id"], pid)
        self.assertEqual(data["outline"], {"sections": ["盘面", "计划"]})
        self.assertEqual(data["review_notes"], {"ai_use": "起草", "manual_edit": "确认"})
        self.assertEqual(data["gate_report"], {"passed": True, "errors": []})
        self.assertEqual(data["image_paths"], ["drafts/img/a.png", "drafts/img/b.png"])
        self.assertIn("<script>", data["draft_text"])  # XSS 载荷原样存储/返回
        self.assertEqual(len(data["metrics"]), 2)
        self.assertEqual([m["snapshot_label"] for m in data["metrics"]], ["15m", "1h"])
        self.assertEqual(len(data["comments"]), 3)
        self.assertEqual(data["step_runs"], [])

        p5_detail = self.client.get("/api/posts/%d" % self.post_ids["p5"])[2]
        self.assertEqual(len(p5_detail["step_runs"]), 1)
        self.assertEqual(p5_detail["step_runs"][0]["step_name"], "publish_post")

        status, _, err, _ = self.client.get("/api/posts/999999")
        self.assertEqual(status, 404)
        self.assertFalse(err["ok"])
        status, _, err, _ = self.client.get("/api/posts/not-a-number")
        self.assertEqual(status, 400)

        p4 = self.post_ids["p4"]
        status, _, res, _ = self.client.post("/api/posts/%d/action" % p4, {"action": "mark_ready", "note": "人工确认"})
        self.assertEqual(status, 200)
        self.assertEqual(res["status"], "ready")
        self.assertEqual(res["note"], "人工确认")
        row = self.conn.execute("SELECT status, review_notes_json FROM posts WHERE id=?", (p4,)).fetchone()
        self.assertEqual(row["status"], "ready")
        self.assertIn("人工确认", row["review_notes_json"])

        res = self.client.post("/api/posts/%d/action" % p4, {"action": "reset_planned"})[2]
        self.assertEqual(res["status"], "planned")
        res = self.client.post("/api/posts/%d/action" % p4, {"action": "skip"})[2]
        self.assertEqual(res["status"], "skipped")

        # 禁止直接置为 published
        for bad_action in ("published", "publish", "delete", ""):
            with self.subTest(action=bad_action):
                status, _, err, _ = self.client.post("/api/posts/%d/action" % p4, {"action": bad_action})
                self.assertEqual(status, 400)
                self.assertFalse(err["ok"])
        row = self.conn.execute("SELECT status FROM posts WHERE id=?", (p4,)).fetchone()
        self.assertEqual(row["status"], "skipped")

        status, _, err, _ = self.client.post("/api/posts/%d/action" % p4, {"action": "mark_ready", "note": 123})
        self.assertEqual(status, 400)
        status, _, err, _ = self.client.post("/api/posts/999999/action", {"action": "mark_ready"})
        self.assertEqual(status, 404)

        # 写接口校验 Content-Type / JSON 格式 / 大小限制
        status, _, err, _ = self.client.post(
            "/api/posts/%d/action" % p4, raw_body=b'{"action":"mark_ready"}',
            content_type="text/plain",
        )
        self.assertEqual(status, 415)
        self.assertFalse(err["ok"])

        status, _, err, _ = self.client.post(
            "/api/posts/%d/action" % p4, raw_body=b"{not json",
            content_type="application/json",
        )
        self.assertEqual(status, 400)
        self.assertFalse(err["ok"])

        status, _, err, _ = self.client.post(
            "/api/posts/%d/action" % p4, raw_body=b'["array"]',
            content_type="application/json",
        )
        self.assertEqual(status, 400)

        big = b'{"action":"mark_ready","pad":"' + b"x" * (MAX_BODY_BYTES + 10) + b'"}'
        status, _, err, _ = self.client.post(
            "/api/posts/%d/action" % p4, raw_body=big,
            content_type="application/json",
        )
        self.assertEqual(status, 413)
        self.assertFalse(err["ok"])

    def test_comments_api_and_actions(self):
        status, _, data, _ = self.client.get("/api/comments?bucket=human")
        self.assertEqual(status, 200)
        self.assertEqual({c["comment_id"] for c in data["items"]}, {"c1", "c2"})
        self.assertEqual(data["counts"], {"all": 5, "human": 2, "queue": 1, "done": 2})
        self.assertEqual(data["total"], 2)

        status, _, data, _ = self.client.get("/api/comments?bucket=queue")
        self.assertEqual(status, 200)
        self.assertEqual([c["comment_id"] for c in data["items"]], ["c3"])
        self.assertIsNotNone(data["items"][0]["seconds_until_reply"])
        self.assertGreater(data["items"][0]["seconds_until_reply"], 0)

        status, _, data, _ = self.client.get("/api/comments?bucket=done")
        self.assertEqual({c["comment_id"] for c in data["items"]}, {"c4", "c5"})

        status, _, err, _ = self.client.get("/api/comments?bucket=bad")
        self.assertEqual(status, 400)
        self.assertFalse(err["ok"])
        status, _, err, _ = self.client.get("/api/comments?limit=abc")
        self.assertEqual(status, 400)

        # 无回复内容不能入队
        status, _, err, _ = self.client.post("/api/comments/c1/action", {"action": "queue_reply"})
        self.assertEqual(status, 400)
        self.assertFalse(err["ok"])

        # 忽略 c1
        status, _, res, _ = self.client.post("/api/comments/c1/action", {"action": "ignore"})
        self.assertEqual(status, 200)
        self.assertEqual(res["db_action"], "ignored")
        status, _, res, _ = self.client.post("/api/comments/c2/action", {"action": "needs_human"})
        self.assertEqual(res["db_action"], "needs_human")

        # 保存草稿（含 XSS 载荷，原样存储与返回）
        xss_reply = "谢谢关注 <script>alert('reply')</script> & <img src=x onerror=alert(1)>"
        status, headers, res, raw = self.client.post(
            "/api/comments/c2/action",
            {"action": "save_draft", "reply_text": xss_reply},
        )
        self.assertEqual(status, 200)
        self.assertIn("application/json", headers.get("Content-Type", ""))
        self.assertEqual(res["reply_text"], xss_reply)
        self.assertEqual(res["db_action"], "needs_human")
        self.assertEqual(res["reply_status"], "draft")

        # 加入队列
        status, _, res, _ = self.client.post(
            "/api/comments/c2/action",
            {"action": "queue_reply", "reply_text": xss_reply},
        )
        self.assertEqual(status, 200)
        self.assertEqual(res["db_action"], "pending_reply")
        self.assertEqual(res["reply_status"], "queued")
        self.assertIsNotNone(res["planned_reply_at"])
        self.assertGreater(res["seconds_until_reply"], 0)
        self.assertEqual(res["reply_text"], xss_reply)

        # 支持内部整数 id 定位（假设没有 comment_id 就等于该数字）
        internal_c2 = self.conn.execute(
            "SELECT id FROM comments WHERE comment_id='c2'"
        ).fetchone()["id"]
        status, _, res, _ = self.client.post("/api/comments/%d/action" % internal_c2, {"action": "needs_human"})
        self.assertEqual(status, 200)
        self.assertEqual(res["comment_id"], "c2")

        # 非法动作
        for bad_action in ("replied", "delete", ""):
            with self.subTest(action=bad_action):
                status, _, err, _ = self.client.post("/api/comments/c2/action", {"action": bad_action})
                self.assertEqual(status, 400)
                self.assertFalse(err["ok"])
        status, _, err, _ = self.client.post("/api/comments/c2/action", {"action": "save_draft", "reply_text": 123})
        self.assertEqual(status, 400)
        status, _, err, _ = self.client.post("/api/comments/no-such/action", {"action": "ignore"})
        self.assertEqual(status, 404)
        status, _, err, _ = self.client.post(
            "/api/comments/c2/action", raw_body=b'{"action":"ignore"}', content_type="text/plain"
        )
        self.assertEqual(status, 415)

    def test_logs_api_and_filters(self):
        status, _, data, _ = self.client.get("/api/logs")
        self.assertEqual(status, 200)
        self.assertEqual(data["health_overall"], "error")
        names = {h["check_name"] for h in data["health_latest"]}
        self.assertEqual(names, {"proxy_api", "chrome_cdp", "orbit_login", "recent_posts"})
        self.assertGreaterEqual(len(data["health_history"]), 5)
        self.assertEqual(len(data["step_runs"]), 3)
        self.assertEqual(len(data["alerts"]), 2)
        self.assertEqual(data["pending_alerts"], 1)
        self.assertEqual(data["topic_counts"], {"alive": 2, "dead": 1, "total": 3})
        self.assertEqual(len(data["dead_topics"]), 1)
        self.assertEqual(data["dead_topics"][0]["topic_id"], "t2")
        self.assertTrue(data["dead_topics"][0]["is_dead"])
        # 下架话题排在前面，便于高亮
        self.assertEqual(data["topics"][0]["topic_id"], "t2")
        self.assertTrue(data["topics"][0]["is_dead"])
        self.assertIn("collect_topics", data["step_names"])
        self.assertIn("publish_post", data["step_names"])

        status, _, data2, _ = self.client.get("/api/logs?step_name=publish_post")
        self.assertEqual(status, 200)
        self.assertEqual(len(data2["step_runs"]), 1)
        self.assertEqual(data2["step_runs"][0]["status"], "error")
        self.assertEqual(data2["step_runs"][0]["post_id"], self.post_ids["p5"])

        status, _, data3, _ = self.client.get("/api/logs?status=error")
        self.assertEqual(len(data3["step_runs"]), 1)
        self.assertEqual(data3["step_runs"][0]["step_name"], "publish_post")

        status, _, data4, _ = self.client.get("/api/logs?step_name=collect_topics&status=error")
        self.assertEqual(data4["step_runs"], [])

        status, _, err, _ = self.client.get("/api/logs?status=bad")
        self.assertEqual(status, 400)
        self.assertFalse(err["ok"])
        status, _, err, _ = self.client.get("/api/logs?limit=abc")
        self.assertEqual(status, 400)

    def test_settings_api(self):
        status, _, data, _ = self.client.get("/api/settings")
        self.assertEqual(status, 200)
        self.assertIs(data["settings"]["paused"], False)
        self.assertEqual(data["settings"]["publish_mode"], "draft_only")
        self.assertEqual(data["raw"]["paused"], "0")

        status, _, res, _ = self.client.post("/api/settings", {
            "paused": True,
            "publish_mode": "auto_publish",
            "auto_reply_enabled": True,
            "daily_min_posts": 2,
            "daily_max_posts": 8,
            "min_interval_min": 30,
            "quiet_start": "23:00",
            "quiet_end": "7:05",
        })
        self.assertEqual(status, 200)
        self.assertEqual(res["settings"]["paused"], True)
        self.assertEqual(res["settings"]["publish_mode"], "auto_publish")
        self.assertEqual(res["settings"]["auto_reply_enabled"], True)
        self.assertEqual(res["settings"]["daily_min_posts"], 2)
        self.assertEqual(res["settings"]["daily_max_posts"], 8)
        self.assertEqual(res["settings"]["min_interval_min"], 30)
        self.assertEqual(res["settings"]["quiet_start"], "23:00")
        self.assertEqual(res["settings"]["quiet_end"], "07:05")
        self.assertEqual(dbmod.get_setting(self.conn, "paused"), "1")
        self.assertEqual(dbmod.get_setting(self.conn, "publish_mode"), "auto_publish")
        self.assertEqual(dbmod.get_setting(self.conn, "quiet_end"), "07:05")

        # 非法设置项 / 类型 / 范围全部 400，且不产生部分写入
        bad_patches = [
            {},
            {"hack": 1},
            {"paused": False, "hack": 1},
            {"paused": "maybe"},
            {"auto_reply_enabled": "x"},
            {"publish_mode": "hack"},
            {"daily_min_posts": "abc"},
            {"daily_min_posts": -1},
            {"daily_max_posts": 1000},
            {"min_interval_min": 2000},
            {"quiet_start": "25:00"},
            {"quiet_end": "07:99"},
            {"daily_min_posts": 9},  # > 当前 daily_max_posts=8
        ]
        for patch in bad_patches:
            with self.subTest(patch=patch):
                status, _, err, _ = self.client.post("/api/settings", patch)
                self.assertEqual(status, 400)
                self.assertFalse(err["ok"])
        self.assertEqual(dbmod.get_setting(self.conn, "paused"), "1")
        self.assertEqual(dbmod.get_setting(self.conn, "daily_min_posts"), "2")

        status, _, res2, _ = self.client.post("/api/settings", {"daily_min_posts": 4})
        self.assertEqual(status, 200)
        self.assertEqual(res2["settings"]["daily_min_posts"], 4)
        self.assertEqual(res2["updated"], ["daily_min_posts"])
        self.assertIs(res2["settings"]["paused"], True)  # 其他键不受影响

        status, _, err, _ = self.client.post(
            "/api/settings", raw_body=b'{"paused": true}', content_type="text/plain"
        )
        self.assertEqual(status, 415)

    def test_async_jobs_whitelist(self):
        self.assertEqual(TASK_WHITELIST, ("health", "collect", "metrics"))
        status, _, data, _ = self.client.get("/api/jobs")
        self.assertEqual(status, 200)
        self.assertEqual(data["jobs"], [])
        self.assertEqual(data["active_tasks"], [])

        # 非法任务全部拒绝，不执行
        for bad in ("shell", "rm -rf /", "publish", "", None):
            with self.subTest(task=bad):
                body = {} if bad is None else {"task": bad}
                status, _, err, _ = self.client.post("/api/actions/run", body)
                self.assertEqual(status, 400)
                self.assertFalse(err["ok"])
        self.assertEqual(self.runner.calls, [])

        # 并发防重入：卡住 metrics，第二次提交 409，不同任务可并行
        gate_event, started = self.runner.gate("metrics")
        status, _, res1, _ = self.client.post("/api/actions/run", {"task": "metrics"})
        self.assertEqual(status, 200)
        self.assertTrue(res1["job_id"].startswith("job-"))
        self.assertEqual(res1["task"], "metrics")
        self.assertEqual(res1["job"]["status"], "running")
        self.assertTrue(started.wait(timeout=2))

        status, _, err, _ = self.client.post("/api/actions/run", {"task": "metrics"})
        self.assertEqual(status, 409)
        self.assertFalse(err["ok"])
        self.assertEqual(err["job_id"], res1["job_id"])
        self.assertIn("正在运行", err["error"])

        status, _, res2, _ = self.client.post("/api/actions/run", {"task": "health"})
        self.assertEqual(status, 200)
        self.assertNotEqual(res2["job_id"], res1["job_id"])

        # 等 health 完成
        def health_done():
            jobs = self.client.get("/api/jobs")[2]["jobs"]
            for j in jobs:
                if j["job_id"] == res2["job_id"] and j["status"] == "success":
                    return j
            return None
        done_job = wait_until(health_done)
        self.assertIsNotNone(done_job)
        self.assertIn("总体 ok", done_job["summary"])
        self.assertIn("proxy_api", done_job["output_tail"])
        self.assertIs(done_job["running"], False)
        self.assertIsNotNone(done_job["finished_at"])
        self.assertIsNotNone(done_job["duration_ms"])

        # 释放 metrics
        gate_event.set()
        def metrics_done():
            jobs = self.client.get("/api/jobs")[2]["jobs"]
            for j in jobs:
                if j["job_id"] == res1["job_id"] and j["status"] == "success":
                    return j
            return None
        done_metrics = wait_until(metrics_done)
        self.assertIsNotNone(done_metrics)
        self.assertIn("处理 2 篇", done_metrics["summary"])
        self.assertIn("posts_processed", done_metrics["output_tail"])
        active = wait_until(lambda: self.client.get("/api/jobs")[2]["active_tasks"] == [])
        self.assertTrue(active)

        # 任务异常 -> 状态 error 且有中文摘要与错误文本
        self.runner.fail_tasks.add("collect")
        status, _, res3, _ = self.client.post("/api/actions/run", {"task": "collect"})
        self.assertEqual(status, 200)
        def collect_failed():
            jobs = self.client.get("/api/jobs")[2]["jobs"]
            for j in jobs:
                if j["job_id"] == res3["job_id"] and j["status"] == "error":
                    return j
            return None
        failed_job = wait_until(collect_failed)
        self.assertIsNotNone(failed_job)
        self.assertIn("任务失败", failed_job["summary"])
        self.assertIn("模拟任务失败", failed_job["error"])
        self.assertIn("模拟任务失败", failed_job["output_tail"])

    def test_routing_errors_and_methods(self):
        status, _, data, _ = self.client.post("/api/ping", {})
        self.assertEqual(status, 405)
        self.assertFalse(data["ok"])
        status, _, data, _ = self.client.get("/api/actions/run")
        self.assertEqual(status, 405)
        status, _, data, _ = self.client.get("/api/nope")
        self.assertEqual(status, 404)
        self.assertFalse(data["ok"])
        self.assertIn("接口不存在", data["error"])
        status, _, data, _ = self.client.get("/not-exist")
        self.assertEqual(status, 404)
        self.assertFalse(data["ok"])
        status, _, data, _ = self.client.request("PUT", "/api/settings", body={"paused": True})
        self.assertEqual(status, 405)
        self.assertFalse(data["ok"])
        # GET 只读接口不受 POST 影响
        status, _, data, _ = self.client.post("/api/overview", {})
        self.assertEqual(status, 405)


# ---------------------------------------------------------------------------
# HTTP 服务：启用 Token 鉴权
# ---------------------------------------------------------------------------

class TestServerWithToken(DashboardTestBase):
    server_token = "s3cret-Token-XYZ"

    def test_ping_without_token_is_open(self):
        status, _, data, _ = self.client.get("/api/ping")
        self.assertEqual(status, 200)
        self.assertEqual(data, {"ok": True})

    def test_api_requires_token(self):
        for path in ("/api/overview", "/api/posts", "/api/analytics", "/api/comments", "/api/logs", "/api/settings", "/api/jobs"):
            with self.subTest(path=path):
                status, headers, data, _ = self.client.get(path)
                self.assertEqual(status, 401)
                self.assertIn("application/json", headers.get("Content-Type", ""))
                self.assertIs(data["ok"], False)
                self.assertIn("Token", data["error"])

        # POST 写接口同样校验，且未鉴权不执行动作
        status, _, data, _ = self.client.post("/api/settings", {"paused": True})
        self.assertEqual(status, 401)
        self.assertEqual(dbmod.get_setting(self.conn, "paused"), "0")
        status, _, data, _ = self.client.post("/api/actions/run", {"task": "health"})
        self.assertEqual(status, 401)
        self.assertEqual(self.runner.calls, [])
        status, _, data, _ = self.client.post(
            "/api/posts/%d/action" % self.post_ids["p4"], {"action": "skip"}
        )
        self.assertEqual(status, 401)

        # 错误 token
        for headers in (
            {"Authorization": "Bearer wrong"},
            {"Authorization": "Basic s3cret-Token-XYZ"},
            {"X-Dashboard-Token": "wrong"},
            {"Cookie": "dashboard_token=wrong"},
        ):
            with self.subTest(headers=headers):
                status, _, data, _ = self.client.get("/api/overview", headers=headers)
                self.assertEqual(status, 401)

        # 三种合法方式（Bearer / X-Dashboard-Token / Cookie）
        token = self.server_token
        status, _, data, _ = self.client.get("/api/overview", headers={"Authorization": "Bearer " + token})
        self.assertEqual(status, 200)
        self.assertIs(data["ok"], True)
        status, _, data, _ = self.client.get("/api/overview", headers={"Authorization": "bearer " + token})
        self.assertEqual(status, 200)
        status, _, data, _ = self.client.get("/api/overview", headers={"X-Dashboard-Token": token})
        self.assertEqual(status, 200)
        status, _, data, _ = self.client.get(
            "/api/overview", headers={"Cookie": "foo=1; dashboard_token=" + token + "; bar=2"}
        )
        self.assertEqual(status, 200)

        # 带 token 的写操作正常执行
        status, _, data, _ = self.client.post(
            "/api/settings", {"paused": True}, headers={"Authorization": "Bearer " + token}
        )
        self.assertEqual(status, 200)
        self.assertIs(data["settings"]["paused"], True)
        self.assertEqual(dbmod.get_setting(self.conn, "paused"), "1")

        # 静态页面不需要 token（只保护 /api/*）
        status, headers, _, text = self.client.get("/")
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers.get("Content-Type", ""))


if __name__ == "__main__":
    unittest.main()
