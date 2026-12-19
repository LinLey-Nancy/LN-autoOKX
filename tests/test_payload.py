# -*- coding: utf-8 -*-
"""payload 构造与前端校验规则的单元测试（纯函数，不访问网络/浏览器）。"""

import unittest
import uuid

from orbit import cli


class TestPostPayload(unittest.TestCase):
    def test_publish_id_is_uuid4(self):
        p = cli.build_post_payload("hello")
        self.assertEqual(len(p["publishId"]), 36)
        self.assertEqual(str(uuid.UUID(p["publishId"])), p["publishId"])
        self.assertEqual(p["group"], "USDT")
        self.assertNotIn("contentTags", p)  # 无标签时整个字段省略

    def test_cash_tag_positions(self):
        content = "$BTC 先涨，$BTC 再涨，$BTCX 不算"
        p = cli.build_post_payload(content, cash_tag_coins=["BTC"])
        cash = p["contentTags"]["cashTagList"]
        self.assertEqual(cash[0]["tag"], "$BTC")
        self.assertEqual(cash[0]["coinName"], "BTC")
        self.assertEqual(cash[0]["position"], [1, 2])  # $BTCX 不匹配

    def test_topic_tag(self):
        content = "聊聊 #CryptoPostQuantumShift 和 #Other"
        p = cli.build_post_payload(content, topic_titles=["CryptoPostQuantumShift"])
        ht = p["contentTags"]["hashTagList"][0]
        self.assertEqual(ht["tag"], "#CryptoPostQuantumShift")
        self.assertEqual(ht["type"], 4)
        self.assertEqual(ht["position"], [1])
        self.assertEqual(ht["authorId"], "")

    def test_topic_tag_with_activity_key(self):
        """activityKey 是话题 id：为空时服务端会丢弃话题标签（实测 12-19 首帖）。"""
        content = "聊聊 #比特币年内跌约50%，2027年行情如何演绎？"
        p = cli.build_post_payload(
            content,
            topic_titles=["比特币年内跌约50%，2027年行情如何演绎？"],
            topic_keys=["95644525837184"],
        )
        ht = p["contentTags"]["hashTagList"][0]
        self.assertEqual(ht["activityKey"], "95644525837184")
        self.assertEqual(ht["tag"], "#比特币年内跌约50%，2027年行情如何演绎？")
        # 不传 topic_keys 时保持空串（向后兼容）
        p2 = cli.build_post_payload(content, topic_titles=["比特币年内跌约50%，2027年行情如何演绎？"])
        self.assertEqual(p2["contentTags"]["hashTagList"][0]["activityKey"], "")

    def test_draft_payload_has_no_publish_fields(self):
        d = cli.build_post_draft_payload("hi $BTC", draft_id="123", cash_tag_coins=["BTC"])
        self.assertEqual(d["draftId"], "123")
        self.assertEqual(d["content"], "hi $BTC")
        for k in ("publishId", "group", "title", "scheduledAt"):
            self.assertNotIn(k, d)
        self.assertIn("contentTags", d)

    def test_dedupe_tags(self):
        p = cli.build_post_payload("$BTC $BTC", cash_tag_coins=["btc", "$BTC"])
        self.assertEqual(len(p["contentTags"]["cashTagList"]), 1)


class TestValidation(unittest.TestCase):
    def test_js_len(self):
        self.assertEqual(cli._js_len("abc"), 3)
        self.assertEqual(cli._js_len("比特币"), 3)
        self.assertEqual(cli._js_len("😀"), 2)  # UTF-16 码元

    def test_char_limit(self):
        self.assertEqual(cli._validate_post_inputs("a" * 500), [])
        errs = cli._validate_post_inputs("a" * 501)
        self.assertTrue(any("过长" in e for e in errs))

    def test_tag_limits(self):
        errs = cli._validate_post_inputs("#A #B x", topic_titles=["A", "B"])
        self.assertTrue(any("话题标签过多" in e for e in errs))
        errs = cli._validate_post_inputs("$A $B $C $D", cash_tag_coins=["A", "B", "C", "D"])
        self.assertTrue(any("币种标签过多" in e for e in errs))

    def test_tag_must_appear_in_content(self):
        errs = cli._validate_post_inputs("hello", cash_tag_coins=["BTC"])
        self.assertTrue(any("$BTC" in e for e in errs))
        errs = cli._validate_post_inputs("hello", topic_titles=["Topic"])
        self.assertTrue(any("#Topic" in e for e in errs))

    def test_image_limit(self):
        imgs = [{"url": "x"}] * 5
        errs = cli._validate_post_inputs("hello", image_list=imgs)
        self.assertTrue(any("图片过多" in e for e in errs))


class TestArticleBody(unittest.TestCase):
    def test_markdown_blocks(self):
        body = cli.markdown_to_article_body(
            "# 标题\n\n段落 **加粗** 结束\n\n- 一\n- 二\n\n1. 甲\n2. 乙\n\n> 引用\n\n---\n\n![图](https://x/y.png)\n"
        )
        types = [b["type"] for b in body["blocks"]]
        self.assertEqual(body["version"], 1)
        self.assertEqual(
            types,
            ["heading", "paragraph", "bulletList", "orderedList", "blockquote", "divider", "image"],
        )
        para = body["blocks"][1]["children"]
        self.assertEqual([c["marks"] for c in para], [[], ["strong"], []])
        self.assertEqual(body["blocks"][6]["width"], "0")

    def test_article_publish_id(self):
        p = cli.build_article_payload("t", {"version": 1, "blocks": []})
        self.assertEqual(len(p["publishId"]), 36)


if __name__ == "__main__":
    unittest.main()
