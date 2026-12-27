# -*- coding: utf-8 -*-
"""bridge.py 网络抗抖动单测：GET 暂时性超时重试、写接口不重试、页面资源拦截 prelude。"""

import unittest
from unittest.mock import patch

from orbit import bridge


class TestOntCallRetry(unittest.TestCase):
    def test_get_retries_on_err_timeout_then_succeeds(self):
        calls = []

        def fake_eval(js, **kw):
            calls.append(js)
            if len(calls) < 3:
                return {"ok": False, "error": {"code": "ERR_TIMEOUT", "msg": "网络连接超时，等待时长已超过 10 秒"}}
            return {"ok": True, "res": {"code": "0", "msg": "", "data": {"x": 1}}}

        with patch.object(bridge, "page_eval", side_effect=fake_eval), \
                patch.object(bridge.time, "sleep") as m_sleep:
            out = bridge.ont_call(
                "GET", "/priapi/v5/content/public/user-info", {"uid": "1"}, auto_sec_token=False
            )
        self.assertTrue(out["ok"])
        self.assertEqual(len(calls), 3)
        self.assertEqual(m_sleep.call_count, 2)

    def test_get_gives_up_after_three_timeouts(self):
        calls = []

        def fake_eval(js, **kw):
            calls.append(js)
            return {"ok": False, "error": {"code": "ERR_TIMEOUT", "msg": "网络连接超时"}}

        with patch.object(bridge, "page_eval", side_effect=fake_eval), \
                patch.object(bridge.time, "sleep"):
            out = bridge.ont_call(
                "GET", "/priapi/v5/content/public/user-info", {"uid": "1"}, auto_sec_token=False
            )
        self.assertFalse(out["ok"])
        self.assertEqual(out["code"], "ERR_TIMEOUT")
        self.assertEqual(len(calls), 3)

    def test_get_does_not_retry_non_transient(self):
        calls = []

        def fake_eval(js, **kw):
            calls.append(js)
            return {"ok": False, "error": {"code": "805", "msg": "Token verification failed"}}

        with patch.object(bridge, "page_eval", side_effect=fake_eval), \
                patch.object(bridge.time, "sleep"):
            out = bridge.ont_call(
                "GET", "/priapi/v5/content/public/user-info", {"uid": "1"}, auto_sec_token=False
            )
        self.assertFalse(out["ok"])
        self.assertEqual(len(calls), 1)

    def test_post_is_never_retried_on_timeout(self):
        # 写接口超时可能服务端已执行，重试会重复评论/发帖
        calls = []

        def fake_eval(js, **kw):
            calls.append(js)
            return {"ok": False, "error": {"code": "ERR_TIMEOUT", "msg": "网络连接超时"}}

        with patch.object(bridge, "page_eval", side_effect=fake_eval), \
                patch.object(bridge.time, "sleep"):
            out = bridge.ont_call(
                "POST", "/priapi/v5/content/user/comment", {"contentId": "1"}, auto_sec_token=False
            )
        self.assertFalse(out["ok"])
        self.assertEqual(len(calls), 1)

    def test_is_transient_ont_error(self):
        self.assertTrue(bridge.is_transient_ont_error({"code": "ERR_TIMEOUT", "msg": ""}))
        self.assertTrue(bridge.is_transient_ont_error({"code": "ERROR", "msg": "网络连接超时，等待时长已超过 10 秒"}))
        self.assertFalse(bridge.is_transient_ont_error({"code": "805", "msg": "Token verification failed"}))
        self.assertFalse(bridge.is_transient_ont_error(None))


class TestPageEvalPrelude(unittest.TestCase):
    def test_page_eval_prelude_blocks_images_before_navigation(self):
        captured = {}

        def fake_run(script, timeout=180):
            captured["script"] = script
            return '__ORBIT_JSON__"{}"\n'

        with patch.object(bridge, "_run_harness", side_effect=fake_run):
            bridge.page_eval("return JSON.stringify({})")
        script = captured["script"]
        self.assertIn("Network.setBlockedURLs", script)
        self.assertIn("*.jpg*", script)
        # 先开空白页设拦截，再 goto 星球页（避免新标签页一打开就狂拉图片）
        self.assertIn("new_tab('about:blank')", script)
        self.assertIn("goto_url(", script)
        self.assertLess(script.index("Network.setBlockedURLs"), script.index("goto_url("))

    def test_blocked_urls_snippet_is_valid_python(self):
        code = bridge._block_resources_snippet("")
        compile(code, "<snippet>", "exec")


if __name__ == "__main__":
    unittest.main()
