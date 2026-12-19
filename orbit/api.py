# -*- coding: utf-8 -*-
"""OKX 星球（OKX Orbit）只读 HTTP API 客户端。

所有接口都是 www.okx.com 的 priapi JSON 接口，匿名（未登录）即可访问。
本机直连 okx.com 不通，默认走本地代理 http://127.0.0.1:7897
（可用环境变量 OKX_PROXY 覆盖；设 OKX_PROXY=direct 可强制直连）。

已实测可用的只读接口（2026-12-19）：
    GET /priapi/v5/rubik/content/topic/list/1            话题榜（?size=&cursor=）
    GET /priapi/v5/rubik/content/topic/1                 话题详情（?id=）
    GET /priapi/v5/rubik/content/topic/detail/1          话题下帖子（?id=&group=USDT&size=&type=1热/0最新）
    GET /priapi/v5/rubik/public/content/search/1         按币种搜索（?coinName=&size=&cursor=）
    GET /priapi/v5/rubik/public/content/feed/1           推荐流（?cursor=）
    GET /priapi/v5/content/public/detail/1               帖子详情（?contentId=）
    GET /priapi/v5/content/public/timeline/1             用户主页时间线（?queryName=<authorId>&type=3）
    GET /priapi/v5/content/public/comments               评论列表（?contentId=&size=&cursor=）
    GET /priapi/v5/content/public/user-info              用户资料（?authorId=）
"""

from __future__ import annotations

import base64
import http.client
import json
import os
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Optional

BASE_URL = "https://www.okx.com"
DEFAULT_PROXY = "http://127.0.0.1:7897"
DEFAULT_REGION = os.environ.get("OKX_REGION", "JP")
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def encode_site_info(region: str = DEFAULT_REGION, code: str = "OKX_GLOBAL", entity: int = 1) -> str:
    """构造 x-site-info 请求头：base64(json) 再整体反转（OKX 网站的编码方式）。

    /rubik/public/content/search/1 接口不带这个头会返回空列表。
    """
    payload = json.dumps({"region": region, "code": code, "entity": entity}, separators=(",", ":"))
    return base64.b64encode(payload.encode("utf-8")).decode("ascii")[::-1]


class OrbitAPIError(RuntimeError):
    """OKX 接口返回非 0 code 或非 JSON 响应。"""

    def __init__(self, code: str, msg: str, path: str = "", raw: Any = None):
        self.code = str(code)
        self.msg = msg or ""
        self.path = path
        self.raw = raw
        super().__init__(f"OKX 接口错误 {path}: code={self.code} msg={self.msg}")


def _proxy() -> Optional[str]:
    p = os.environ.get("OKX_PROXY", DEFAULT_PROXY).strip()
    if p.lower() in ("direct", "none", "off", ""):
        return None
    return p


def _opener(proxy: Optional[str] = None):
    proxy = _proxy() if proxy is None else proxy
    if proxy:
        handler = urllib.request.ProxyHandler({"http": proxy, "https": proxy})
    else:
        handler = urllib.request.ProxyHandler({})  # 强制不走任何代理
    return urllib.request.build_opener(handler)


def _headers() -> dict:
    return {
        "accept": "application/json",
        "origin": BASE_URL,
        "referer": BASE_URL + "/zh-hans/orbit",
        "user-agent": USER_AGENT,
        "x-utc": "8",
        "x-locale": "zh_CN",
        "x-site-info": encode_site_info(os.environ.get("OKX_REGION", DEFAULT_REGION)),
    }


def request_json(
    path: str,
    params: Optional[dict] = None,
    *,
    timeout: float = 30.0,
    proxy: Optional[str] = None,
) -> Any:
    """GET 一个 priapi 接口，返回 data 字段（code=="0" 才算成功）。"""
    url = path if path.startswith("http") else BASE_URL + path
    if params:
        clean = {k: str(v) for k, v in params.items() if v is not None and v != ""}
        if clean:
            sep = "&" if "?" in url else "?"
            url += sep + urllib.parse.urlencode(clean)

    req = urllib.request.Request(url, headers=_headers(), method="GET")
    body = ""
    try:
        with _opener(proxy).open(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace") if e.fp else ""
        raise OrbitAPIError(str(e.code), body[:200], path) from None
    except urllib.error.URLError as e:
        raise OrbitAPIError("NETWORK", f"无法连接 {BASE_URL}（是否忘了启动代理？{e.reason}）", path) from None
    except (OSError, http.client.HTTPException) as e:
        # 连接被重置 / 分块读取中断等（代理偶发）：当作网络错误，调用方可重试
        raise OrbitAPIError("NETWORK", f"网络读取中断：{e!r}", path) from None

    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        raise OrbitAPIError("NON_JSON", body[:200], path) from None

    code = str(data.get("code"))
    if code != "0":
        msg = data.get("msg") or data.get("error_message") or ""
        raise OrbitAPIError(code, msg, path, data)
    return data.get("data")


# --------------------------------------------------------------------------
# 高层封装
# --------------------------------------------------------------------------

def topic_list(size: int = 20, cursor: Optional[str] = None) -> dict:
    """话题榜。返回 {contentTopicList: [...], nextCursor, shareUrl}。"""
    return request_json("/priapi/v5/rubik/content/topic/list/1", {"size": size, "cursor": cursor})


def topic_info(topic_id: Any) -> dict:
    """单个话题信息（?id=）。"""
    return request_json("/priapi/v5/rubik/content/topic/1", {"id": topic_id})


def topic_posts(topic_id: Any, *, group: str = "USDT", size: int = 20, hot: bool = True,
                cursor: Optional[str] = None) -> dict:
    """话题下的帖子。hot=True -> type=1（热门），False -> type=0（最新）。"""
    return request_json(
        "/priapi/v5/rubik/content/topic/detail/1",
        {"id": topic_id, "group": group, "size": size, "type": 1 if hot else 0, "cursor": cursor},
    )


def search(coin: str, size: int = 20, cursor: Any = 0) -> dict:
    """按币种搜帖（coinName）。返回 {contentDataList: [...], nextCursor}。"""
    return request_json(
        "/priapi/v5/rubik/public/content/search/1",
        {"coinName": coin.upper(), "size": size, "cursor": cursor},
    )


def feed(cursor: Optional[str] = None, size: Optional[int] = None) -> dict:
    """推荐流。"""
    return request_json("/priapi/v5/rubik/public/content/feed/1", {"cursor": cursor, "size": size})


def content_detail(content_id: Any) -> dict:
    """帖子详情（?contentId=）。"""
    return request_json("/priapi/v5/content/public/detail/1", {"contentId": content_id})


def user_timeline(author_id: Any, *, cursor: Optional[str] = None, type_: int = 3) -> dict:
    """某作者的帖子时间线（?queryName=<authorId>&type=3）。"""
    return request_json(
        "/priapi/v5/content/public/timeline/1",
        {"queryName": author_id, "type": type_, "cursor": cursor},
    )


def comments(content_id: Any, *, size: int = 20, cursor: Optional[str] = None) -> dict:
    """某帖的评论列表。"""
    return request_json(
        "/priapi/v5/content/public/comments",
        {"contentId": content_id, "size": size, "cursor": cursor},
    )


def user_info(author_id: Any) -> dict:
    """作者公开资料（?authorId=）。"""
    return request_json("/priapi/v5/content/public/user-info", {"authorId": author_id})


# --------------------------------------------------------------------------
# 展示辅助
# --------------------------------------------------------------------------

def post_url(content_id: Any, share_url: Optional[str] = None) -> str:
    """帖子网页地址。优先用接口返回的 shareUrl。"""
    if share_url:
        return share_url
    return f"{BASE_URL}/zh-hans/orbit/post/{content_id}"


def brief_post(row: dict) -> dict:
    """把接口里的一条 contentDataList 记录压成适合展示的 dict。

    透传审核状态、标签、图片、插件等字段（缺失时为 None），供 timeline --full / B5 发前回看使用。
    """
    author = row.get("author") or {}
    content = row.get("content") or row.get("excerpt") or ""
    return {
        "contentId": row.get("contentId"),
        "title": row.get("title") or "",
        "content": content,
        "author": author.get("nickName") or "",
        "authorId": author.get("authorId") or "",
        "publishTime": row.get("publishTime"),
        "likeCount": row.get("likeCount"),
        "commentNum": row.get("commentNum"),
        "viewCount": row.get("viewCount"),
        "quoteCount": row.get("quoteCount"),
        "formatType": row.get("formatType"),
        "reviewState": row.get("reviewState"),
        "tagList": row.get("tagList"),
        "imageList": row.get("imageList"),
        "pluginInfo": row.get("pluginInfo"),
        "topics": row.get("topics"),
        "shareUrl": row.get("shareUrl") or "",
        "url": post_url(row.get("contentId"), row.get("shareUrl")),
    }


if __name__ == "__main__":
    # 冒烟测试：拉话题榜前 3 条
    d = topic_list(size=3)
    for t in (d.get("contentTopicList") or [])[:3]:
        print(t.get("id"), t.get("title"), "posts:", t.get("postCount"))
