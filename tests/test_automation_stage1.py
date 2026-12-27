# -*- coding: utf-8 -*-
"""阶段 1 自动化测试：配置、SQLite、历史导入、健康检查、只读采集与回采（不联网）。"""

import json
import sqlite3
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock

from automation import collect as collect_mod
from automation import db as dbmod
from automation import health as health_mod
from automation import history as history_mod
from automation import metrics as metrics_mod
from automation.config import Config, get_tz, load_config, load_env_file, parse_env_file
from orbit.api import OrbitAPIError

TZ8 = timezone(timedelta(hours=8))

SAMPLE_MD = """# 已发布帖子记录（OKX 星球 · LinLey）

> 说明行，不参与解析

## 主表

| # | 时间 (UTC+8) | contentId | 变体/格式 | 正文摘要 | 话题标签 | 结尾类型 | 话题来源 | 一手素材 | AI 用途 | 人工改动点 | 预测卡 | reviewState | 配图 | 浏览 | 赞 | 评 |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---:|---:|---:|
| 1 | 2026-12-19 18:37 | 95856047931264 | 模板 A（【LinLey 风控笔记】） | BTC 47,019 冲高回落不追；计划（空仓） | #比特币年内跌约50%，2027年行情如何演绎？（⚠️ activityKey 为空，标签被服务端丢弃） | 问句 | 常规盘面 | 计划（空仓）（当时真实空仓） | 起草 / 核对（Claude） | 用户确认后发布 | 无 | 2 / APPROVED | 2 张：`drafts/img/a.png`（图1）+ `drafts/img/b.png`（图2） | 41,021（截至 12-19 22:45 快照） | 1 | 0 |
| 2 | 2026-12-20 21:00 | 12345678901234 | A2 资金面/关键位 | 第二篇摘要 | #CryptoPostQuantumShift（✅ activityKey=94737582999264） | 陈述（正文问：真的吗） | 新闻 | 一手数据 | 起草 / 核对 | 人工确认 | 预测卡：ETH 事件 18490243609369344（active） | 3 / REJECTED | 无 | 986（发布后约 25 秒） | — | — |
| — | 2026-08-04 | 83711507090912 | 旧帖 | 旧帖（不参与本周） | — | — | — | — | — | — | — | — | — | 1,215 | — | — |

## 复盘 / 备注表

| # | contentId | 判断 / 失效条件 | 评论处置 / 人为干预 | 复盘结果 |
|---|---|---|---|---|
| 1 | 95856047931264 | 不应被当作帖子导入 | 0 评论 | 待回填 |

## 备注

- 备注段落不应影响解析。
"""


def make_config(tmp: Path) -> Config:
    return load_config(root_dir=tmp, env={"OKX_TZ": "Asia/Shanghai"}, use_dotenv=False)


def insert_published_post(
    conn: sqlite3.Connection,
    content_id: str,
    *,
    actual_at: str,
    topic_id=None,
    topic_title=None,
    review_state=1,
    topic_alive=1,
    status="published",
) -> int:
    now_s = "2026-12-24T15:00:00+08:00"
    cur = conn.execute(
        "INSERT INTO posts(post_date, status, actual_at, content_id, topic_id, topic_title, "
        "review_state, topic_alive, source_origin, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'auto', ?, ?)",
        (
            actual_at[:10], status, actual_at, content_id, topic_id, topic_title,
            review_state, topic_alive, now_s, now_s,
        ),
    )
    conn.commit()
    return int(cur.lastrowid)


class TestConfig(unittest.TestCase):
    def test_parse_env_file_and_not_override_existing(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            env_path = root / ".env"
            env_path.write_text(
                "\n".join([
                    "# 注释",
                    'OKX_PROXY="http://127.0.0.1:9999"',
                    "export OKX_TZ='Asia/Tokyo'",
                    "OKX_AUTHOR_ID=111222",
                    "OKX_TZ_EXTRA=9000",
                    "EMPTY_VALUE=",
                    'QUOTED="a # b"',
                    "INLINE=value # 行内注释",
                ]),
                encoding="utf-8",
            )
            parsed = parse_env_file(env_path)
            self.assertEqual(parsed["OKX_PROXY"], "http://127.0.0.1:9999")
            self.assertEqual(parsed["OKX_TZ"], "Asia/Tokyo")
            self.assertEqual(parsed["EMPTY_VALUE"], "")
            self.assertEqual(parsed["QUOTED"], "a # b")
            self.assertEqual(parsed["INLINE"], "value")

            mapping = {"OKX_PROXY": "http://already:1"}
            load_env_file(env_path, mapping)
            self.assertEqual(mapping["OKX_PROXY"], "http://already:1")  # 不覆盖已有
            self.assertEqual(mapping["OKX_AUTHOR_ID"], "111222")

            cfg = load_config(
                root_dir=root,
                env={"OKX_PROXY": "http://already:1"},
                env_file=env_path,
            )
            self.assertEqual(cfg.okx_proxy, "http://already:1")
            self.assertEqual(cfg.tz, "Asia/Tokyo")
            self.assertEqual(cfg.author_id, "111222")

    def test_config_defaults_and_ensure_dirs(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            cfg = load_config(root_dir=root, env={}, use_dotenv=False)
            self.assertEqual(cfg.root_dir, root)
            self.assertEqual(cfg.data_dir, root / "data")
            self.assertEqual(cfg.db_path, root / "data" / "orbit_auto.db")
            self.assertEqual(cfg.log_dir, root / "logs")
            self.assertEqual(cfg.okx_proxy, "http://127.0.0.1:7897")
            self.assertEqual(cfg.cdp_url, "http://127.0.0.1:9333")
            self.assertEqual(cfg.tz, "Asia/Shanghai")
            self.assertEqual(cfg.author_id, "913845612310216704")
            self.assertEqual(cfg.llm_backend, "claude_cli")
            self.assertEqual(cfg.claude_bin, "claude")
            self.assertEqual(cfg.tg_bot_token, "")
            self.assertEqual(cfg.tg_chat_id, "")
            self.assertEqual(cfg.tg_proxy, cfg.okx_proxy)

            cfg.ensure_dirs()
            self.assertTrue(cfg.data_dir.is_dir())
            self.assertTrue(cfg.log_dir.is_dir())
            self.assertTrue(cfg.db_path.parent.is_dir())

            # dataclass 直接构造时也能从 root_dir 推导默认路径
            direct = Config(root_dir=root)
            self.assertEqual(direct.data_dir, root / "data")
            self.assertEqual(direct.db_path, root / "data" / "orbit_auto.db")

    def test_tg_proxy_fallback_and_override(self):
        cfg = load_config(
            root_dir=Path(tempfile.gettempdir()),
            env={"OKX_PROXY": "http://p:1", "TG_PROXY": "socks5://t:2"},
            use_dotenv=False,
        )
        self.assertEqual(cfg.tg_proxy, "socks5://t:2")
        cfg2 = load_config(
            root_dir=Path(tempfile.gettempdir()),
            env={"OKX_PROXY": "http://p:1"},
            use_dotenv=False,
        )
        self.assertEqual(cfg2.tg_proxy, "http://p:1")


class TestDatabase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "test.db"
        self.conn = dbmod.init_db(self.db_path)

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def test_migration_idempotent_and_pragmas(self):
        self.assertIs(self.conn.row_factory, sqlite3.Row)
        self.assertEqual(self.conn.execute("PRAGMA journal_mode").fetchone()[0].lower(), "wal")
        self.assertEqual(self.conn.execute("PRAGMA foreign_keys").fetchone()[0], 1)
        self.assertEqual(self.conn.execute("PRAGMA busy_timeout").fetchone()[0], 5000)

        tables = {
            r[0] for r in self.conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        for name in (
            "schema_version", "posts", "step_runs", "post_metrics", "comments",
            "comment_syncs", "topics", "materials", "system_health", "settings", "alerts",
        ):
            self.assertIn(name, tables)

        self.assertEqual(dbmod.migrate(self.conn), 2)
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM schema_version").fetchone()[0], 2
        )

        # 外键约束生效
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute(
                "INSERT INTO step_runs(step_name, post_id, started_at, status) "
                "VALUES ('x', 999999, '2026-12-24T10:00:00+08:00', 'ok')"
            )
        self.conn.rollback()

    def test_settings_defaults_and_upsert(self):
        defaults = {
            "paused": "0",
            "publish_mode": "draft_only",
            "auto_reply_enabled": "0",
            "daily_min_posts": "3",
            "daily_max_posts": "6",
            "min_interval_min": "25",
            "quiet_start": "00:00",
            "quiet_end": "07:30",
        }
        for key, val in defaults.items():
            self.assertEqual(dbmod.get_setting(self.conn, key), val)
        self.assertEqual(dbmod.get_setting(self.conn, "missing", "fallback"), "fallback")

        dbmod.upsert_settings(self.conn, {"paused": "1", "daily_max_posts": "8"})
        self.assertEqual(dbmod.get_setting(self.conn, "paused"), "1")
        self.assertEqual(dbmod.get_setting(self.conn, "daily_max_posts"), "8")

        dbmod.upsert_settings(self.conn, {"paused": "0"}, overwrite=False)
        self.assertEqual(dbmod.get_setting(self.conn, "paused"), "1")  # 不覆盖
        dbmod.set_setting(self.conn, "paused", "0")
        self.assertEqual(dbmod.get_setting(self.conn, "paused"), "0")

    def test_alert_dedupe_cooldown(self):
        t0 = datetime(2026, 12, 24, 10, 0, 0, tzinfo=TZ8)
        id1 = dbmod.enqueue_alert(
            self.conn, "k1", "warn", "标题", "内容", "telegram",
            cooldown_sec=3600, now=t0,
        )
        self.assertIsNotNone(id1)
        id2 = dbmod.enqueue_alert(
            self.conn, "k1", "warn", "标题", "内容", "telegram",
            cooldown_sec=3600, now=t0 + timedelta(seconds=600),
        )
        self.assertIsNone(id2)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM alerts").fetchone()[0], 1)

        id3 = dbmod.enqueue_alert(
            self.conn, "k1", "warn", "标题", "内容", "telegram",
            cooldown_sec=3600, now=t0 + timedelta(seconds=4000),
        )
        self.assertIsNotNone(id3)
        id4 = dbmod.enqueue_alert(
            self.conn, "k2", "error", "另一个", "内容2", "telegram",
            cooldown_sec=3600, now=t0 + timedelta(seconds=10),
        )
        self.assertIsNotNone(id4)
        rows = self.conn.execute("SELECT dedupe_key, level, sent_status FROM alerts ORDER BY id").fetchall()
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0]["dedupe_key"], "k1")
        self.assertEqual(rows[0]["sent_status"], "pending")
        self.assertEqual(rows[2]["level"], "error")

    def test_add_metric_dedupe_and_manual(self):
        id1 = dbmod.add_metric(self.conn, "c1", "15m", view_count=10, like_count=1)
        id2 = dbmod.add_metric(self.conn, "c1", "15m", view_count=20, like_count=2)
        self.assertEqual(id1, id2)
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM post_metrics WHERE content_id='c1'").fetchone()[0],
            1,
        )
        row = self.conn.execute("SELECT * FROM post_metrics WHERE id=?", (id1,)).fetchone()
        self.assertEqual(row["view_count"], 20)

        dbmod.add_metric(self.conn, "c1", "manual", view_count=30)
        dbmod.add_metric(self.conn, "c1", "manual", view_count=31)
        self.assertEqual(
            self.conn.execute(
                "SELECT COUNT(*) FROM post_metrics WHERE content_id='c1' AND snapshot_label='manual'"
            ).fetchone()[0],
            2,
        )

    def test_record_step_run_and_health(self):
        sid = dbmod.record_step_run(
            self.conn, "demo", status="ok", summary="完成",
            started_at="2026-12-24T10:00:00+08:00",
            finished_at="2026-12-24T10:00:02+08:00",
        )
        self.assertGreater(sid, 0)
        row = self.conn.execute("SELECT * FROM step_runs WHERE id=?", (sid,)).fetchone()
        self.assertEqual(row["duration_ms"], 2000)

        hid = dbmod.record_health(self.conn, "proxy_api", "ok", "正常", raw={"a": 1})
        hrow = self.conn.execute("SELECT * FROM system_health WHERE id=?", (hid,)).fetchone()
        self.assertEqual(hrow["status"], "ok")
        self.assertEqual(json.loads(hrow["raw_json"]), {"a": 1})


class TestHistory(unittest.TestCase):
    def test_import_sample_idempotent_and_parse_fields(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            md_path = root / "published.md"
            md_path.write_text(SAMPLE_MD, encoding="utf-8")
            conn = dbmod.init_db(root / "data" / "orbit_auto.db")
            try:
                rows = history_mod.parse_published_md(md_path)
                self.assertEqual(len(rows), 3)
                first = rows[0]
                self.assertEqual(first["seq_no"], 1)
                self.assertEqual(first["post_date"], "2026-12-19")
                self.assertEqual(first["actual_at"], "2026-12-19T18:37:00+08:00")
                self.assertEqual(first["content_id"], "95856047931264")
                self.assertEqual(first["column_tag"], "LinLey 风控笔记")
                self.assertEqual(first["topic_title"], "比特币年内跌约50%，2027年行情如何演绎？")
                self.assertIsNone(first["topic_id"])
                self.assertEqual(first["ending_type"], "问句")
                self.assertEqual(first["has_images"], 1)
                self.assertEqual(
                    json.loads(first["image_paths_json"]),
                    ["drafts/img/a.png", "drafts/img/b.png"],
                )
                self.assertEqual(first["review_state"], 2)
                self.assertEqual(first["view_count"], 41021)
                self.assertEqual(first["like_count"], 1)
                self.assertEqual(first["comment_num"], 0)

                second = rows[1]
                self.assertEqual(second["topic_id"], "94737582999264")
                self.assertEqual(second["topic_title"], "CryptoPostQuantumShift")
                self.assertEqual(second["ending_type"], "陈述")
                self.assertEqual(second["prediction_event_id"], "18490243609369344")
                self.assertEqual(second["review_state"], 3)
                self.assertEqual(second["has_images"], 0)
                self.assertEqual(second["view_count"], 986)
                self.assertIsNone(second["like_count"])

                third = rows[2]
                self.assertIsNone(third["seq_no"])
                self.assertEqual(third["content_id"], "83711507090912")
                self.assertEqual(third["view_count"], 1215)

                stats1 = history_mod.import_history(conn, md_path)
                self.assertEqual(stats1["posts_inserted"], 3)
                self.assertEqual(stats1["metrics_inserted"], 3)
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM posts").fetchone()[0], 3)
                self.assertEqual(
                    conn.execute("SELECT COUNT(*) FROM post_metrics WHERE snapshot_label='import'").fetchone()[0],
                    3,
                )
                post = conn.execute(
                    "SELECT * FROM posts WHERE content_id='95856047931264'"
                ).fetchone()
                self.assertEqual(post["status"], "published")
                self.assertEqual(post["source_origin"], "history_import")
                self.assertEqual(post["summary"], "BTC 47,019 冲高回落不追；计划（空仓）")

                # 修改后续字段后重新导入：不覆盖、不新增
                conn.execute(
                    "UPDATE posts SET summary='后续人工更新', topic_alive=1 WHERE content_id='95856047931264'"
                )
                conn.commit()
                stats2 = history_mod.import_history(conn, md_path)
                self.assertEqual(stats2["posts_inserted"], 0)
                self.assertEqual(stats2["posts_existing"], 3)
                self.assertEqual(stats2["metrics_inserted"], 0)
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM posts").fetchone()[0], 3)
                self.assertEqual(
                    conn.execute("SELECT COUNT(*) FROM post_metrics").fetchone()[0], 3
                )
                post2 = conn.execute(
                    "SELECT * FROM posts WHERE content_id='95856047931264'"
                ).fetchone()
                self.assertEqual(post2["summary"], "后续人工更新")
                self.assertEqual(post2["topic_alive"], 1)
            finally:
                conn.close()

    def test_real_published_md_parses(self):
        if not history_mod.DEFAULT_PUBLISHED_MD.is_file():
            self.skipTest("published.md 不存在")
        rows = history_mod.parse_published_md(history_mod.DEFAULT_PUBLISHED_MD)
        self.assertGreaterEqual(len(rows), 30)
        self.assertTrue(any(r["content_id"] == "95856047931264" for r in rows))
        for r in rows:
            self.assertTrue(r["content_id"])
            self.assertIsNotNone(r["post_date"])


class TestMetrics(unittest.TestCase):
    def test_due_snapshot_logic(self):
        pub = datetime(2026, 12, 24, 12, 0, 0, tzinfo=TZ8)
        self.assertIsNone(
            metrics_mod.pick_due_snapshot_label(pub, pub + timedelta(minutes=5), [])
        )
        self.assertEqual(
            metrics_mod.pick_due_snapshot_label(pub, pub + timedelta(minutes=15), []),
            "15m",
        )
        self.assertIsNone(
            metrics_mod.pick_due_snapshot_label(
                pub, pub + timedelta(minutes=30), ["15m"]
            )
        )
        self.assertEqual(
            metrics_mod.pick_due_snapshot_label(pub, pub + timedelta(minutes=65), ["15m"]),
            "1h",
        )
        # 1h 已采后，即使 15m 缺失也不回补
        self.assertIsNone(
            metrics_mod.pick_due_snapshot_label(pub, pub + timedelta(hours=2), ["1h"])
        )
        self.assertEqual(
            metrics_mod.pick_due_snapshot_label(pub, pub + timedelta(hours=7), ["15m", "1h"]),
            "6h",
        )
        self.assertEqual(
            metrics_mod.pick_due_snapshot_label(pub, pub + timedelta(hours=30), ["15m", "1h", "6h"]),
            "24h",
        )
        self.assertEqual(
            metrics_mod.pick_due_snapshot_label(
                pub, pub + timedelta(hours=80), ["15m", "1h", "6h", "24h"]
            ),
            "72h",
        )
        self.assertIsNone(
            metrics_mod.pick_due_snapshot_label(
                pub, pub + timedelta(hours=80), ["15m", "1h", "6h", "24h", "72h"]
            )
        )
        self.assertIsNone(
            metrics_mod.pick_due_snapshot_label(pub, pub - timedelta(minutes=1), [])
        )
        self.assertEqual(
            metrics_mod.due_snapshot_labels(pub, pub + timedelta(hours=7), ["15m"]),
            ["1h", "6h"],
        )

    def test_extract_detail_and_topic_alive(self):
        info = metrics_mod.extract_detail({
            "viewCount": 100,
            "likeCount": 5,
            "commentNum": 2,
            "quoteCount": 1,
            "reviewState": 2,
            "topics": [{"id": "999", "title": "话题"}],
            "contentList": [{"contentId": "c1", "content": "正文"}],
        })
        self.assertEqual(info["view_count"], 100)
        self.assertEqual(info["like_count"], 5)
        self.assertEqual(info["comment_num"], 2)
        self.assertEqual(info["quote_num"], 1)
        self.assertEqual(info["review_state"], 2)
        self.assertEqual(
            metrics_mod.topic_alive_from_detail(info["topics"], "999", "话题"), 1
        )
        self.assertEqual(metrics_mod.topic_alive_from_detail([], "999", "话题"), 0)
        self.assertEqual(metrics_mod.topic_alive_from_detail(["999"], "999"), 1)
        self.assertIsNone(metrics_mod.topic_alive_from_detail(None, "999"))
        self.assertIsNone(metrics_mod.topic_alive_from_detail([], None))

        # 字段在 contentList[0] 时也兼容
        info2 = metrics_mod.extract_detail({
            "contentList": [{
                "contentId": "c2", "viewCount": 7, "likeCount": 1,
                "commentNum": 0, "quoteCount": 0, "reviewState": 2,
            }]
        })
        self.assertEqual(info2["view_count"], 7)
        self.assertEqual(info2["review_state"], 2)

    def test_run_metrics_integration_mocked(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = make_config(root)
            conn = dbmod.init_db(cfg.db_path)
            try:
                post_id = insert_published_post(
                    conn, "111", actual_at="2026-12-24T14:30:00+08:00",
                    topic_id="999", topic_title="测试话题",
                    review_state=1, topic_alive=1,
                )
                now = datetime(2026, 12, 24, 15, 0, 0, tzinfo=TZ8)

                class FakeApi:
                    def __init__(self):
                        self.detail_calls = 0
                        self.comment_calls = 0

                    def content_detail(self, content_id):
                        self.detail_calls += 1
                        return {
                            "viewCount": 100,
                            "likeCount": 5,
                            "commentNum": 2,
                            "quoteCount": 1,
                            "reviewState": 3,
                            "topics": [],
                            "contentList": [{"contentId": str(content_id), "content": "正文"}],
                        }

                    def comments(self, content_id, **kwargs):
                        self.comment_calls += 1
                        return {
                            "commentNum": 3,
                            "nextCursor": None,
                            "commentList": [
                                {
                                    "commentId": "c1", "userName": "甲", "authorId": "u1",
                                    "comment": "你好", "commentTime": "1798000000000",
                                    "replies": [
                                        {"commentId": "c2", "userName": "乙", "comment": "回复"}
                                    ],
                                },
                                {"commentId": "c3", "userName": "丙", "comment": "路过"},
                            ],
                        }

                fake = FakeApi()
                res1 = metrics_mod.run_metrics(
                    conn, cfg, now=now, api_client=fake
                )
                self.assertEqual(res1["posts_processed"], 1)
                self.assertEqual(res1["snapshots_written"], 1)
                self.assertEqual(res1["labels"], {"15m": 1})
                self.assertEqual(res1["comments_seen"], 3)
                self.assertEqual(res1["comments_added"], 3)
                self.assertEqual(res1["alerts_created"], 2)
                self.assertEqual(res1["status"], "ok")

                m = conn.execute(
                    "SELECT * FROM post_metrics WHERE content_id='111'"
                ).fetchone()
                self.assertEqual(m["snapshot_label"], "15m")
                self.assertEqual(m["post_id"], post_id)
                self.assertEqual(m["view_count"], 100)
                self.assertEqual(m["like_count"], 5)
                self.assertEqual(m["comment_num"], 2)
                self.assertEqual(m["quote_num"], 1)
                self.assertEqual(m["review_state"], 3)
                self.assertEqual(m["topic_alive"], 0)

                post = conn.execute("SELECT * FROM posts WHERE id=?", (post_id,)).fetchone()
                self.assertEqual(post["review_state"], 3)
                self.assertEqual(post["topic_alive"], 0)

                comments = conn.execute(
                    "SELECT * FROM comments ORDER BY comment_id"
                ).fetchall()
                self.assertEqual(len(comments), 3)
                by_id = {r["comment_id"]: r for r in comments}
                self.assertEqual(by_id["c1"]["parent_id"], None)
                self.assertEqual(by_id["c2"]["parent_id"], "c1")
                self.assertEqual(by_id["c3"]["parent_id"], None)
                for r in comments:
                    self.assertEqual(r["classification"], "unclassified")
                    self.assertEqual(r["action"], "new")

                alerts = conn.execute("SELECT * FROM alerts ORDER BY id").fetchall()
                self.assertEqual(len(alerts), 2)
                self.assertEqual(
                    {a["dedupe_key"] for a in alerts},
                    {"review_state_3:111", "topic_removed:111"},
                )
                self.assertEqual(alerts[0]["sent_status"], "pending")

                # 第二次同 now：15m 已采，不重复请求、不重复评论/告警
                res2 = metrics_mod.run_metrics(conn, cfg, now=now, api_client=fake)
                self.assertEqual(res2["snapshots_written"], 0)
                self.assertEqual(res2["posts_processed"], 0)
                self.assertEqual(fake.detail_calls, 1)
                self.assertEqual(
                    conn.execute("SELECT COUNT(*) FROM post_metrics").fetchone()[0], 1
                )
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM alerts").fetchone()[0], 2)

                # --all：强制 manual 快照，评论幂等
                res3 = metrics_mod.run_metrics(
                    conn, cfg, all_posts=True, now=now, api_client=fake
                )
                self.assertEqual(res3["snapshots_written"], 1)
                self.assertEqual(res3["labels"], {"manual": 1})
                self.assertEqual(res3["comments_added"], 0)
                self.assertEqual(
                    conn.execute("SELECT COUNT(*) FROM post_metrics").fetchone()[0], 2
                )
                self.assertEqual(
                    conn.execute(
                        "SELECT COUNT(*) FROM comments WHERE comment_id LIKE 'c%'"
                    ).fetchone()[0],
                    3,
                )
            finally:
                conn.close()


class TestCollect(unittest.TestCase):
    def test_collect_topics_updates_alive_with_verify(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = make_config(root)
            conn = dbmod.init_db(cfg.db_path)
            try:
                for tid in ("100", "200", "400", "500"):
                    dbmod.upsert_topic(conn, {"id": tid, "title": f"old-{tid}",
                                              "postCount": 1, "viewCount": 10})

                class FakeApi:
                    def topic_list(self, size=20):
                        return {
                            "contentTopicList": [
                                {"id": "100", "title": "renamed", "postCount": 5, "viewCount": 50},
                                {"id": "300", "title": "new online", "postCount": 1, "viewCount": 10},
                            ]
                        }

                    def topic_info(self, topic_id):
                        if str(topic_id) == "200":
                            return {"id": "200", "title": "still alive"}
                        if str(topic_id) == "400":
                            return {}
                        if str(topic_id) == "500":
                            raise OrbitAPIError("NETWORK", "timeout")
                        return {"id": topic_id, "title": "x"}

                stats = collect_mod.collect_topics(
                    conn, cfg, size=20, api_client=FakeApi(),
                    now="2026-12-24T15:00:00+08:00",
                )
                self.assertEqual(stats["topics_seen"], 2)
                self.assertEqual(stats["topics_marked_dead"], 1)
                self.assertEqual(stats["dead_topic_ids"], ["400"])
                self.assertEqual(stats["topics_verified_alive"], 1)
                self.assertEqual(stats["topics_verify_failed"], 1)
                self.assertEqual(stats["verify_failed_ids"], ["500"])

                rows = {
                    r["topic_id"]: r
                    for r in conn.execute("SELECT * FROM topics").fetchall()
                }
                self.assertEqual(rows["100"]["title"], "renamed")
                self.assertEqual(rows["100"]["is_alive"], 1)
                self.assertEqual(rows["300"]["is_alive"], 1)
                self.assertIsNotNone(rows["300"]["first_seen_at"])
                self.assertEqual(rows["200"]["is_alive"], 1)      # 单查确认仍在线
                self.assertEqual(rows["400"]["is_alive"], 0)      # 单查确认真下架
                self.assertIsNotNone(rows["400"]["last_missing_at"])
                self.assertEqual(rows["500"]["is_alive"], 1)      # 单查失败不误标
                self.assertIsNone(rows["500"]["last_missing_at"])
            finally:
                conn.close()

    def test_collect_search_and_market(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = make_config(root)
            conn = dbmod.init_db(cfg.db_path)
            try:
                class FakeSearchApi:
                    def search(self, coin, size=10, cursor=0):
                        return {
                            "contentDataList": [
                                {
                                    "contentId": "900",
                                    "title": "BTC 观点",
                                    "content": "这是摘要内容",
                                    "shareUrl": "https://www.okx.com/zh-hans/orbit/post/900",
                                    "publishTime": "1798000000000",
                                }
                            ]
                        }

                s1 = collect_mod.collect_search(
                    conn, cfg, coins=("BTC",), api_client=FakeSearchApi(),
                    now="2026-12-24T15:00:00+08:00",
                )
                self.assertEqual(s1["materials_upserted"], 1)
                s2 = collect_mod.collect_search(
                    conn, cfg, coins=("ETH",), api_client=FakeSearchApi(),
                    now="2026-12-24T15:05:00+08:00",
                )
                self.assertEqual(s2["materials_upserted"], 1)
                search_rows = conn.execute(
                    "SELECT * FROM materials WHERE source='okx_search'"
                ).fetchall()
                self.assertEqual(len(search_rows), 1)
                self.assertEqual(search_rows[0]["external_id"], "900")
                self.assertEqual(search_rows[0]["title"], "BTC 观点")
                self.assertEqual(search_rows[0]["summary"], "这是摘要内容")
                self.assertEqual(
                    json.loads(search_rows[0]["coin_tags_json"]), ["BTC", "ETH"]
                )

                def fake_ticker(inst_id):
                    return {
                        "instType": "SPOT",
                        "instId": inst_id,
                        "last": "45000" if inst_id == "BTC-USDT" else "1500",
                        "open24h": "44000" if inst_id == "BTC-USDT" else "1450",
                        "high24h": "46000",
                        "low24h": "43000",
                        "volCcy24h": "123456",
                        "ts": "1798000000000",
                    }

                m1 = collect_mod.collect_market(
                    conn, cfg, ticker_fetcher=fake_ticker,
                    now="2026-12-24T15:00:00+08:00",
                )
                self.assertEqual(m1["materials_upserted"], 2)
                self.assertEqual(m1["errors"], [])
                m2 = collect_mod.collect_market(
                    conn, cfg, ticker_fetcher=fake_ticker,
                    now="2026-12-24T15:01:00+08:00",
                )
                self.assertEqual(m2["materials_upserted"], 2)
                market_rows = conn.execute(
                    "SELECT * FROM materials WHERE source='okx_market' ORDER BY external_id"
                ).fetchall()
                self.assertEqual(len(market_rows), 2)  # 同 ts 幂等
                btc = [r for r in market_rows if "BTC" in r["external_id"]][0]
                self.assertEqual(btc["external_id"], "BTC-USDT:1798000000000")
                self.assertIn("last=45000", btc["summary"])
                self.assertIn("+2.27%", btc["summary"])
                self.assertEqual(json.loads(btc["coin_tags_json"]), ["BTC"])
            finally:
                conn.close()

    def test_collect_all_records_steps(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = make_config(root)
            conn = dbmod.init_db(cfg.db_path)
            try:
                class FakeApi:
                    def topic_list(self, size=20):
                        return {"contentTopicList": [{"id": "1", "title": "t"}]}

                    def topic_info(self, topic_id):
                        return {"id": topic_id, "title": "t"}

                    def search(self, coin, size=10, cursor=0):
                        return {"contentDataList": []}

                res = collect_mod.collect_all(
                    conn, cfg, with_search=True, api_client=FakeApi(),
                    ticker_fetcher=lambda sym: {"instId": sym, "last": "1", "open24h": "1",
                                                "ts": "1798000000000"},
                    now="2026-12-24T15:00:00+08:00",
                )
                self.assertEqual(res["status"], "ok")
                self.assertEqual(res["errors"], [])
                self.assertEqual(res["topics"]["topics_seen"], 1)
                self.assertIsNotNone(res["search"])
                self.assertEqual(res["market"]["materials_upserted"], 2)
                steps = {
                    r["step_name"]
                    for r in conn.execute("SELECT step_name FROM step_runs").fetchall()
                }
                self.assertTrue(
                    {"collect_topics", "collect_search", "collect_market", "collect"}.issubset(steps)
                )
            finally:
                conn.close()


class TestHealth(unittest.TestCase):
    def test_parse_whoami_output(self):
        ok_out = (
            "== modify-info ...\n"
            "    uid=123  kycLevel=1  ... authorId=913845612310216704\n"
            "    结论：可通过 OrbitGuard 门禁，可发帖 ✅\n"
        )
        p = health_mod.parse_whoami_output(ok_out, returncode=0)
        self.assertTrue(p["logged_in"])
        self.assertTrue(p["can_post"])
        self.assertFalse(p["token_invalid_805"])
        self.assertEqual(p["uid"], "123")
        self.assertEqual(p["author_id"], "913845612310216704")

        not_login = "未登录 OKX（请先在 Agent Chrome 里登录 okx.com）"
        p2 = health_mod.parse_whoami_output(not_login, returncode=2)
        self.assertFalse(p2["logged_in"])
        self.assertIsNone(p2["can_post"])

        p3 = health_mod.parse_whoami_output(
            "未登录 OKX\n错误：805 Token verification failed", returncode=2
        )
        self.assertFalse(p3["logged_in"])
        self.assertTrue(p3["token_invalid_805"])

        blocked = (
            "    uid=123 ... authorId=913\n"
            "    结论：被门禁拦截 ❌ KYC_NOT_PASS —— 说明\n"
        )
        p4 = health_mod.parse_whoami_output(blocked, returncode=0)
        self.assertTrue(p4["logged_in"])
        self.assertFalse(p4["can_post"])
        self.assertEqual(p4["block_reason"], "KYC_NOT_PASS")

    def test_check_chrome_unreachable_does_not_crash(self):
        cfg = Config(root_dir=Path(tempfile.gettempdir()), cdp_url="http://127.0.0.1:1")
        res = health_mod.check_chrome(cfg, timeout=0.5)
        self.assertEqual(res["name"], "chrome_cdp")
        self.assertIn(res["status"], ("info", "warn", "ok"))
        self.assertIn("detail", res)

    def test_check_login_bridge_error_is_chrome_not_started_info(self):
        """Chrome 没开时 whoami 报浏览器桥错误，应报 info（属正常），而不是 error 未登录。"""
        bridge_err = (
            "浏览器桥错误：browser-harness 退出码 1: browser-harness: fatal: "
            "BU_CDP_URL=http://127.0.0.1:9333 unreachable after 30s: ConnectionRefusedError "
            "-- is the dedicated automation Chrome running?"
        )
        parsed = health_mod.parse_whoami_output(bridge_err, returncode=1)
        self.assertTrue(parsed["chrome_unavailable"])
        self.assertFalse(parsed["logged_in"])

        with tempfile.TemporaryDirectory() as td:
            cfg = make_config(Path(td))
            res = health_mod.check_login(
                cfg, runner=lambda c: {"returncode": 1, "output": bridge_err, "error": None}
            )
            self.assertEqual(res["name"], "orbit_login")
            self.assertEqual(res["status"], "info")
            self.assertIn("Agent Chrome 未启动", res["detail"])
            self.assertTrue(res["raw"]["chrome_unavailable"])

            # 不再假装登录失效（error），也不再因 Chrome 按需关闭而持续 warn
            conn = dbmod.init_db(cfg.db_path)
            try:
                class FakeApi:
                    def topic_list(self, size=1):
                        return {"contentTopicList": []}

                summary = health_mod.run_health(
                    conn,
                    cfg,
                    skip_chrome=True,
                    api_client=FakeApi(),
                    whoami_runner=lambda c: {"returncode": 1, "output": bridge_err, "error": None},
                )
                self.assertEqual(summary["status"], "ok")
                self.assertNotIn("error", summary["summary"])
            finally:
                conn.close()

    def test_check_login_timeout_reports_network_slow_not_login_problem(self):
        """whoami 里门禁接口 10 秒超时（ERR_TIMEOUT）：提示网络/代理慢，不能误报为登录问题。"""
        out = (
            "== modify-info（资料修改信息） ==\n{\"code\": \"0\", \"ok\": true}\n\n"
            "== 星球账号状态（OrbitGuard 真实口径：GET /public/user-info?uid=<uid>） ==\n"
            "    查询失败：{\n  \"ok\": false,\n  \"code\": \"ERR_TIMEOUT\",\n"
            "  \"msg\": \"网络连接超时，等待时长已超过 10 秒\",\n  \"data\": null\n}\n"
        )
        with tempfile.TemporaryDirectory() as td:
            cfg = make_config(Path(td))
            res = health_mod.check_login(
                cfg, runner=lambda c: {"returncode": 1, "output": out, "error": None}
            )
            self.assertEqual(res["name"], "orbit_login")
            self.assertEqual(res["status"], "warn")
            self.assertIn("门禁接口读取超时", res["detail"])
            self.assertIn("自动重试", res["detail"])
            self.assertNotIn("未登录", res["detail"])

    def test_run_health_skips_whoami_when_chrome_unreachable(self):
        """Chrome CDP 不可达时不再傻等 whoami 子进程（30~60s），按需未启动记 info，不再拖成 warn。"""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = make_config(root)
            cfg.cdp_url = "http://127.0.0.1:1"
            conn = dbmod.init_db(cfg.db_path)
            try:
                class FakeApi:
                    def topic_list(self, size=1):
                        return {"contentTopicList": []}

                started = time.perf_counter()
                res = health_mod.run_health(
                    conn, cfg, api_client=FakeApi(), whoami_runner=None, timeout_chrome=0.3
                )
                elapsed = time.perf_counter() - started
                self.assertLess(elapsed, 5.0)
                by_name = {c["name"]: c for c in res["checks"]}
                self.assertEqual(by_name["chrome_cdp"]["status"], "info")
                self.assertEqual(by_name["orbit_login"]["status"], "info")
                self.assertIn("Agent Chrome 未启动", by_name["orbit_login"]["detail"])
                self.assertTrue(by_name["orbit_login"]["raw"]["chrome_unavailable"])
                self.assertEqual(res["status"], "ok")
            finally:
                conn.close()

    def test_check_recent_posts_and_run_health(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = make_config(root)
            conn = dbmod.init_db(cfg.db_path)
            try:
                insert_published_post(
                    conn, "a1", actual_at="2026-12-24T14:00:00+08:00",
                    review_state=3, topic_alive=0,
                )
                insert_published_post(
                    conn, "a2", actual_at="2026-12-24T13:00:00+08:00",
                    review_state=2, topic_alive=1,
                )
                chk = health_mod.check_recent_posts(conn)
                self.assertEqual(chk["status"], "warn")
                self.assertIn("a1", chk["detail"])
                self.assertEqual(chk["raw"]["review_state_3"], ["a1"])
                self.assertEqual(chk["raw"]["topic_alive_0"], ["a1"])

                class FakeApi:
                    def topic_list(self, size=1):
                        return {"contentTopicList": [{"id": "1", "title": "话题"}]}

                def fake_whoami(cfg_):
                    return {
                        "returncode": 0,
                        "output": (
                            "    uid=123 ... authorId=913845612310216704\n"
                            "    结论：可通过 OrbitGuard 门禁，可发帖 ✅\n"
                        ),
                        "error": None,
                    }

                res = health_mod.run_health(
                    conn, cfg, skip_chrome=True,
                    api_client=FakeApi(), whoami_runner=fake_whoami,
                )
                self.assertEqual(res["status"], "warn")  # recent_posts 给出 warn
                self.assertEqual(res["checks"][0]["status"], "ok")
                health_rows = conn.execute("SELECT * FROM system_health").fetchall()
                names = {r["check_name"] for r in health_rows}
                self.assertEqual(names, {"proxy_api", "orbit_login", "recent_posts"})
                steps = conn.execute("SELECT * FROM step_runs WHERE step_name='health'").fetchall()
                self.assertEqual(len(steps), 1)
                self.assertEqual(steps[0]["status"], "warn")
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()
