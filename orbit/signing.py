# -*- coding: utf-8 -*-
"""复现 OKX ont SDK 的 needSign 请求签名（Ok-Verify-Token / Ok-Timestamp / Ok-Verify-Sign）。

算法来源：OKX 前端 SDK https://www.okx.com/cdn/assets/okfe/util/ont/5.8.79/ont.js
中的 ``Vo.getTokenAndSign``（已反混淆）：

1. token = 随机 UUID（浏览器端为 ``crypto.randomUUID()``；后端只要求是随机串）
2. digest = SHA-256(token) 的十六进制小写字符串（64 个字符）
3. timestamp = 当前毫秒时间戳；l = timestamp // 1000
       f = (l // 600) % 32
       d = (l // 3600) % 32
       key_material = "".join(digest[(f + (d + p) * p) % 32] for p in range(32))
   （即按当前 10 分钟窗口 + 小时窗口在 SHA-256 十六进制串里"轮转"取出 32 个十六进制字符）
4. 待签串 sign_text：
       POST / PUT : 去掉 query 的路径 + body 原始 JSON 字符串
       其他方法    : 路径（去掉第一个 "?" 后原样拼接 pathname + search）
5. signature = base64( HMAC-SHA256(key=key_material.encode("ascii"),
                                    msg=sign_text.encode("utf-8")) )
6. 三个请求头：
       Ok-Verify-Token: token
       Ok-Timestamp:    秒级? -> 否，毫秒时间戳（Date.now()）
       Ok-Verify-Sign:  signature

说明：``needSign`` 只对以下四个接口开启（见 Orbit 前端 ``Zn``）：
    /priapi/v5/content/ugc/publish
    /priapi/v5/content/article/publish
    /priapi/v5/content/ugc/draft
    /priapi/v5/content/ugc/articleDraft
其余接口不需要这三个头。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import time
import urllib.parse
import uuid
from typing import Optional, Tuple

# 与前端 ont.js 的 `["POST", e(432)].includes(method)` 对齐：
# 这两个方法把 body 拼进待签串。
_BODY_SIGN_METHODS = ("POST", "PUT")


def _normalize_url(url: str) -> str:
    """把完整 URL 归一化成 pathname + search（与 ont.js 中 new URL(n) 的取法一致）。"""
    if url.startswith("http://") or url.startswith("https://"):
        u = urllib.parse.urlsplit(url)
        path = u.path or "/"
        return path + (("?" + u.query) if u.query else "")
    return url


def key_material(token: str, timestamp_ms: int) -> str:
    """按 ont.js 的窗口轮转算法，从 SHA-256(token) 十六进制串里取出 32 个字符。"""
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    l = timestamp_ms // 1000
    f = (l // 600) % 32
    d = (l // 3600) % 32
    return "".join(digest[(f + (d + p) * p) % 32] for p in range(32))


def sign_text(method: str, url: str, body: Optional[str] = None) -> str:
    """构造待签串（与 ont.js 的 `f()` 一致）。"""
    path = _normalize_url(url)
    if method.upper() in _BODY_SIGN_METHODS:
        base = path.split("?", 1)[0]
        return base + (body or "")
    # 其他方法：去掉第一个 "?"（ont.js: n.replace("?","")）
    return path.replace("?", "", 1)


def make_verify_headers(
    method: str,
    url: str,
    body: Optional[str] = None,
    *,
    token: Optional[str] = None,
    timestamp_ms: Optional[int] = None,
) -> Tuple[dict, dict]:
    """生成 needSign 的三个请求头。

    参数：
        method: HTTP 方法（POST / GET ...）
        url:    完整 URL 或 pathname+query
        body:   POST 时发送的 JSON 字符串（必须与实际请求体逐字节一致）
        token:  可选，默认随机 UUID
        timestamp_ms: 可选，默认当前毫秒时间戳

    返回：(headers, meta)
        headers = {"Ok-Verify-Token": ..., "Ok-Timestamp": ..., "Ok-Verify-Sign": ...}
        meta    = {"token": ..., "timestamp": ..., "key_material": ..., "sign_text": ...}
    """
    token = token or str(uuid.uuid4())
    ts = int(timestamp_ms if timestamp_ms is not None else time.time() * 1000)

    km = key_material(token, ts)
    st = sign_text(method, url, body)
    sig = base64.b64encode(
        hmac.new(km.encode("ascii"), st.encode("utf-8"), hashlib.sha256).digest()
    ).decode("ascii")

    headers = {
        "Ok-Verify-Token": token,
        "Ok-Timestamp": str(ts),
        "Ok-Verify-Sign": sig,
    }
    meta = {"token": token, "timestamp": ts, "key_material": km, "sign_text": st}
    return headers, meta


if __name__ == "__main__":  # 简单自测
    h, m = make_verify_headers(
        "POST",
        "https://www.okx.com/priapi/v5/content/ugc/publish?x=1",
        '{"content":"hello"}',
        token="11111111-2222-3333-4444-555555555555",
        timestamp_ms=1797660000000,
    )
    for k, v in h.items():
        print(f"{k}: {v}")
    print("key_material:", m["key_material"], "len", len(m["key_material"]))
    print("sign_text:", m["sign_text"])
