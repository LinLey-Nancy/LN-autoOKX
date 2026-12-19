# -*- coding: utf-8 -*-
"""signing.py 单元测试：用 Node 参考实现（按 ont.js 公式逐句翻译）生成的固定向量比对。"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from orbit.signing import (  # noqa: E402
    key_material,
    make_verify_headers,
    sign_text,
)

# 由 tests 同目录思路生成的参考向量（Node v24 的 crypto 复算 ont.js getTokenAndSign）
VECTORS = [
    # (method, url, body, token, ts_ms, key_material, sign_text, sig_b64)
    (
        "POST", "/priapi/v5/content/ugc/publish", '{"content":"hello"}',
        "11111111-2222-3333-4444-555555555555", 1797660000000,
        "f4373b3734f7bbb7f4373b3734f7bbb7",
        '/priapi/v5/content/ugc/publish{"content":"hello"}',
        "GTyWyafDROAQxwg4ghwhTL8U/GUzSQfVwoXi0Eb81Vs=",
    ),
    (
        "POST", "https://www.okx.com/priapi/v5/content/article/publish?x=1",
        '{"title":"t","articleBody":{"version":1,"blocks":[]}}',
        "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", 1700000000123,
        "c5c974e95559e479c5c974e95559e479",
        '/priapi/v5/content/article/publish{"title":"t","articleBody":{"version":1,"blocks":[]}}',
        "BK4xHyd2rdAFcCmJ/VCvZf8yZfIlH/aFiG3FQGZIbGs=",
    ),
    (
        "GET", "/priapi/v5/content/public/detail/1?contentId=123", None,
        "tok-xyz", 1797660000000,
        "9218e6e8129806089218e6e812980608",
        "/priapi/v5/content/public/detail/1contentId=123",
        "pqC4S9wEYlreQL/vRGFBOjh2SQSU93uzV8Sh9u0Cz0Q=",
    ),
]


class SigningTest(unittest.TestCase):
    def test_key_material(self):
        for _m, _u, _b, tok, ts, km, _st, _sig in VECTORS:
            self.assertEqual(key_material(tok, ts), km)
            self.assertEqual(len(km), 32)
            self.assertTrue(all(c in "0123456789abcdef" for c in km))

    def test_sign_text(self):
        for m, u, b, _tok, _ts, _km, st, _sig in VECTORS:
            self.assertEqual(sign_text(m, u, b), st)

    def test_make_verify_headers(self):
        for m, u, b, tok, ts, _km, _st, sig in VECTORS:
            headers, meta = make_verify_headers(m, u, b, token=tok, timestamp_ms=ts)
            self.assertEqual(headers["Ok-Verify-Token"], tok)
            self.assertEqual(headers["Ok-Timestamp"], str(ts))
            self.assertEqual(headers["Ok-Verify-Sign"], sig)
            self.assertEqual(meta["token"], tok)

    def test_random_token_is_uuid_like(self):
        headers, meta = make_verify_headers("POST", "/x", "{}")
        self.assertEqual(len(meta["token"]), 36)
        self.assertEqual(meta["token"].count("-"), 4)


if __name__ == "__main__":
    unittest.main()
