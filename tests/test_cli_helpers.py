# -*- coding: utf-8 -*-
"""cli 辅助函数单测：detail 字段映射、lint、publishId 提取、brief_post 透传。"""

import unittest
from unittest.mock import patch

from orbit import api, cli


class TestDetailSummary(unittest.TestCase):
    def test_top_level_fields_first(self):
        raw = {
            "category": 4,
            "commentNum": 2,
            "viewCount": 41021,
            "likeCount": 1,
            "formatType": 2,
            "reviewState": 2,
            "quoteCount": 0,
            "topics": [],
            "contentList": [{
                "contentId": "95856047931264",
                "title": "",
                "content": "正文",
                "publishTime": "1797676621842",
                "author": {"nickName": "LinLey"},
                "tagList": {"cashTagList": [], "hashTagList": []},
                "imageList": [{"url": "https://example.com/a.png"}],
                "pluginInfo": [],
            }],
        }
        out = cli._detail_summary(raw, "fallback")
        self.assertEqual(out["likeCount"], 1)
        self.assertEqual(out["viewCount"], 41021)
        self.assertEqual(out["reviewState"], 2)
        self.assertEqual(out["reviewStateText"], "APPROVED 通过")
        self.assertEqual(out["formatType"], 2)
        self.assertEqual(out["contentId"], "95856047931264")
        self.assertEqual(out["imageCount"], 1)
        self.assertEqual(out["imageList"], ["https://example.com/a.png"])
        self.assertEqual(out["author"], "LinLey")

    def test_empty_content_list_warns(self):
        out = cli._detail_summary({"category": 0, "contentList": []}, "123")
        self.assertIn("warning", out)


class TestLint(unittest.TestCase):
    def test_clean_draft_passes(self):
        text = "我空仓，只是计划。\n$BTC 47,200 附近，如果站稳我就等回踩，破了就不看。\n$BTC #交易之声\n⚠️ 个人观点，不构成投资建议，盈亏自负。"
        res = cli.lint_text(text)
        self.assertEqual(res["errors"], [])
        self.assertEqual(res["stats"]["cash_count"], 1)
        self.assertEqual(res["stats"]["hash_count"], 1)

    def test_errors_and_warnings(self):
        text = "今天稳赚，关注看后续！$BTC $ETH $SOL $DOGE #a #b 今晚见？"
        res = cli.lint_text(text)
        joined = " ".join(res["errors"])
        self.assertIn("稳赚", joined)
        self.assertIn("币种标签过多", joined)
        self.assertIn("话题标签过多", joined)
        self.assertIn("风险提示句", joined)
        w = " ".join(res["warnings"])
        self.assertIn("关注看后续", w)
        self.assertIn("结尾是问句", w)
        self.assertIn("相对时间词", " ".join(res["infos"]))

    def test_details(self):
        res = cli.lint_text("我 0x1234567890abcdef1234567890abcdef1234 私信我\n$BTC\n⚠️ 个人观点，不构成投资建议，盈亏自负。")
        w = " ".join(res["warnings"])
        self.assertIn("钱包/合约地址", w)
        self.assertIn("私信我", w)
        self.assertNotIn("全文没有「我」", w)


class TestPublishHelpers(unittest.TestCase):
    def test_publish_content_id(self):
        self.assertEqual(cli._publish_content_id({"ok": True, "data": {"contentId": "123"}}), "123")
        self.assertEqual(cli._publish_content_id({"ok": True, "data": {"id": 456}}), "456")
        self.assertEqual(cli._publish_content_id({"ok": True, "data": None}), "")

    def test_review_state_text(self):
        self.assertEqual(cli._review_state_text(2), "APPROVED 通过")
        self.assertEqual(cli._review_state_text(1), "REVIEWING 审核中")
        self.assertEqual(cli._review_state_text("approved"), "approved")


class TestPluginValidation(unittest.TestCase):
    def _card(self, **ev_over):
        import time as _t
        now = int(_t.time() * 1000)
        ev = {"eventId": "123", "eventTitle": "测试事件", "cardStatus": "active",
              "tradingEndTime": now + 48 * 3600 * 1000}
        ev.update(ev_over)
        meta = {"eventInfo": ev, "pluginDateTime": now}
        return [{"type": "prediction", "createTime": str(now), "metaData": __import__("json").dumps(meta),
                 "deepLink": "okx://exchange/miniapp?appid=okluapredictions&pageurl=/detail&eventId=123&pageanim=push"}]

    def test_good_card(self):
        errs, warns = cli._validate_plugin_list(self._card())
        self.assertEqual(errs, [])
        self.assertTrue(any("eventId=123" in w for w in warns))

    def test_not_active_and_too_close(self):
        import time as _t
        now = int(_t.time() * 1000)
        errs, _ = cli._validate_plugin_list(self._card(cardStatus="resolved", tradingEndTime=now + 3600 * 1000))
        joined = " ".join(errs)
        self.assertIn("cardStatus", joined)
        self.assertIn("tradingEndTime", joined)

    def test_card_count(self):
        card = self._card()
        errs, _ = cli._validate_plugin_list(card + card)
        self.assertIn("恰好 1 个", " ".join(errs))
        errs, _ = cli._validate_plugin_list([])
        self.assertIn("恰好 1 个", " ".join(errs))

    def test_event_id_mismatch(self):
        card = self._card()
        card[0]["deepLink"] = "okx://exchange/miniapp?eventId=999"
        errs, _ = cli._validate_plugin_list(card)
        self.assertIn("eventId", " ".join(errs))


class TestCheckCanPost(unittest.TestCase):
    """发帖门禁报错必须带出底层原因（code/msg 或 blockReason 中文说明）。"""

    def test_ok(self):
        with patch.object(cli.bridge, "orbit_account_state",
                          return_value={"ok": True, "canPost": True}):
            ok, msg = cli._check_can_post()
        self.assertTrue(ok)
        self.assertEqual(msg, "")

    def test_not_ok_includes_error_detail(self):
        st = {"ok": False, "error": {"ok": False, "code": "805", "msg": "Token verification failed"}}
        with patch.object(cli.bridge, "orbit_account_state", return_value=st):
            ok, msg = cli._check_can_post()
        self.assertFalse(ok)
        self.assertIn("读取发帖门禁失败", msg)
        self.assertIn("code=805", msg)
        self.assertIn("Token verification failed", msg)

    def test_not_ok_with_string_error(self):
        st = {"ok": False, "error": "页面 profile 未就绪"}
        with patch.object(cli.bridge, "orbit_account_state", return_value=st):
            ok, msg = cli._check_can_post()
        self.assertFalse(ok)
        self.assertIn("页面 profile 未就绪", msg)

    def test_block_reason_with_text(self):
        st = {"ok": True, "canPost": False, "blockReason": "profile_incomplete"}
        with patch.object(cli.bridge, "orbit_account_state", return_value=st):
            ok, msg = cli._check_can_post()
        self.assertFalse(ok)
        self.assertIn("blockReason=profile_incomplete", msg)
        self.assertIn("资料不完整", msg)

    def test_exception_keeps_message(self):
        with patch.object(cli.bridge, "orbit_account_state", side_effect=RuntimeError("CDP 超时")):
            ok, msg = cli._check_can_post()
        self.assertFalse(ok)
        self.assertIn("CDP 超时", msg)


class TestBriefPost(unittest.TestCase):
    def test_passthrough(self):
        row = {
            "contentId": "1", "content": "hi", "author": {"nickName": "a"},
            "likeCount": 1, "viewCount": 2, "commentNum": 0, "reviewState": 2,
            "tagList": {"hashTagList": []}, "imageList": [], "pluginInfo": [],
        }
        p = api.brief_post(row)
        self.assertEqual(p["reviewState"], 2)
        self.assertIn("tagList", p)
        self.assertIn("pluginInfo", p)
        self.assertIn("imageList", p)


if __name__ == "__main__":
    unittest.main()
