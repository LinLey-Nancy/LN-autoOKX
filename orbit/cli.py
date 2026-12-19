# -*- coding: utf-8 -*-
"""OKX 星球（OKX Orbit）命令行工具。

用法示例（在 D:/Project/okx 目录下）：
    python -m orbit doctor                  # 自检：代理 / 匿名 API / Agent Chrome / 登录态
    python -m orbit topics --size 10        # 话题榜
    python -m orbit topic 94737582999264    # 话题详情 + 热门帖
    python -m orbit search BTC --size 10    # 按币种搜帖
    python -m orbit detail 95488854140512   # 帖子详情
    python -m orbit whoami                  # 当前登录账号信息
    python -m orbit post --text "..." --dry-run
    python -m orbit post --text "..." --yes
    python -m orbit article --title "..." --file article.md --dry-run
    python -m orbit article --title "..." --file article.md --yes
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import re
import sys
import time
import uuid
from typing import Any, Optional

from . import api, bridge

DEFAULT_TZ = os.environ.get("OKX_TZ", "Asia/Shanghai")

# hashTagList 的 type 取值（来自 Orbit 前端：TOPIC=4, MENTION=2, TEXT_LINK=1）
TAG_TYPE_LINK = 1
TAG_TYPE_MENTION = 2
TAG_TYPE_TOPIC = 4

# 前端编辑器限制（chunks/42428、async-shared、29807）
POST_MAX_CHARS = 500        # 短帖正文（JS 字符串长度，UTF-16 码元）
POST_MAX_IMAGES = 4         # 短帖最多 4 张图（单张 ≤ 10MB）
ARTICLE_MAX_TITLE = 100     # 长文标题最大长度
ARTICLE_MAX_CHARS = 100000  # 长文正文最大字数
ARTICLE_MAX_IMAGES = 50     # 长文图片块最多 50
MAX_CASH_TAGS = 3           # $币种标签 ≤ 3
MAX_TOPIC_TAGS = 1          # #话题标签 ≤ 1（前端 hasTagFull: hashtagCount>=1；官方 FAQ 写的 3 与前端代码不一致，以代码为准）
MIN_SCHEDULE_MINUTES = 15   # 定时发布最早提前量（publishPermission.minTimeInterval 默认 15 分钟）


def _js_len(s: str) -> int:
    """模拟 JS 的 String.length（UTF-16 码元数，emoji 等算 2）。"""
    return len(s.encode("utf-16-le")) // 2


# ---------------------------------------------------------------------------
# 输出辅助
# ---------------------------------------------------------------------------

def _out(s: str = "") -> None:
    print(s)


def _json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=2)


def _hr(ch: str = "-", n: int = 72) -> None:
    _out(ch * n)


def _clip(s: Any, n: int = 120) -> str:
    s = str(s or "").replace("\r", " ").replace("\n", " ⏎ ")
    s = re.sub(r"\s+", " ", s)
    return s if len(s) <= n else s[: n - 1] + "…"


def _fmt_time(ms: Any) -> str:
    try:
        v = int(ms)
        if v > 10 ** 12:
            v //= 1000
        return _dt.datetime.fromtimestamp(v).strftime("%Y-%m-%d %H:%M")
    except Exception:
        return str(ms or "")


def _print_post_row(i: int, p: dict) -> None:
    _out(f"[{i}] {p.get('title') or _clip(p.get('content'), 60)}")
    _out(f"    id={p.get('contentId')} 作者={p.get('author')} 时间={_fmt_time(p.get('publishTime'))} "
         f"赞={p.get('likeCount')} 评={p.get('commentNum')} 阅={p.get('viewCount')}")
    _out(f"    {_clip(p.get('content'), 140)}")
    if p.get("url"):
        _out(f"    {p['url']}")
    _out()


# ---------------------------------------------------------------------------
# 只读命令
# ---------------------------------------------------------------------------

def cmd_doctor(args: argparse.Namespace) -> int:
    ok_all = True
    _out("== OKX 星球接口自检 ==")

    # 1) 代理 + 匿名只读 API
    _out(f"[1] 匿名只读 API（代理 {api._proxy() or '直连'}）...")
    try:
        d = api.topic_list(size=1)
        topic = (d.get("contentTopicList") or [{}])[0]
        _out(f"    OK：话题榜返回 {len(d.get('contentTopicList') or [])} 条，"
             f"例：{topic.get('title')} (id={topic.get('id')})")
    except Exception as e:  # noqa: BLE001
        ok_all = False
        _out(f"    失败：{e}")

    # 2) Agent Chrome + 页面
    _out("[2] Agent Chrome（browser-harness）...")
    page_ok = False
    try:
        info = bridge.page_eval(
            "JSON.stringify({url: location.href, title: document.title, "
            "hasOnt: !!(window.utils && window.utils.ont)})"
        )
        page_ok = True
        _out(f"    OK：{info.get('url')} | {info.get('title')} | ont={info.get('hasOnt')}")
        if not info.get("hasOnt"):
            _out("    注意：window.utils.ont 不在当前页（可能页面没加载完，或不在 okx.com 页面）")
    except Exception as e:  # noqa: BLE001
        _out(f"    失败：{e}")
        _out("    提示：先运行 ~/.local/bin/browser-harness-chrome 启动 Agent Chrome")

    # 3) 登录态
    if page_ok:
        _out("[3] OKX 登录态...")
        try:
            is_login = bridge.login_state()
            if is_login:
                _out("    已登录 ✅")
                _out("[4] 发帖权限 /publishPermission ...")
                try:
                    r = bridge.publish_permission()
                    _out("    " + _json(r))
                except Exception as e:  # noqa: BLE001
                    _out(f"    查询失败：{e}")
                _out("[5] 星球居民门禁（OrbitGuard 真实口径）...")
                try:
                    st = bridge.orbit_account_state()
                    _print_account_state(st)
                    if not st.get("canPost"):
                        ok_all = False
                except Exception as e:  # noqa: BLE001
                    ok_all = False
                    _out(f"    查询失败：{e}")
            else:
                ok_all = False
                _out("    未登录 ❌ —— 请在弹出的 Agent Chrome 窗口中登录 okx.com（见 README「登录」一节）")
        except Exception as e:  # noqa: BLE001
            ok_all = False
            _out(f"    失败：{e}")

    _out("")
    _out("总体：" + ("可用 ✅" if ok_all else "有未通过项 ❌"))
    return 0 if ok_all else 1


def cmd_topics(args: argparse.Namespace) -> int:
    d = api.topic_list(size=args.size)
    rows = d.get("contentTopicList") or []
    _out(f"话题榜（{len(rows)} 条）")
    _hr()
    for i, t in enumerate(rows, 1):
        _out(f"[{i}] {t.get('title')}  (id={t.get('id')})  帖子={t.get('postCount')} 浏览={t.get('viewCount')}")
        desc = _clip(t.get("description"), 110)
        if desc:
            _out(f"    {desc}")
    return 0


def cmd_topic(args: argparse.Namespace) -> int:
    t = api.topic_info(args.topic_id)
    _out(f"话题：{t.get('title')}  id={t.get('id')}")
    _out(f"描述：{_clip(t.get('description'), 200)}")
    _out(f"帖子数：{t.get('postCount')}  浏览：{t.get('viewCount')}")
    _hr()
    d = api.topic_posts(args.topic_id, size=args.size, hot=not args.latest)
    rows = d.get("contentDataList") or d.get("list") or []
    _out(f"{'热门' if not args.latest else '最新'}帖子（{len(rows)} 条）：")
    _hr()
    for i, r in enumerate(rows, 1):
        _print_post_row(i, api.brief_post(r))
    return 0


def cmd_search(args: argparse.Namespace) -> int:
    d = api.search(args.coin, size=args.size)
    rows = d.get("contentDataList") or d.get("list") or []
    _out(f"搜索 {args.coin.upper()}：{len(rows)} 条")
    _hr()
    for i, r in enumerate(rows, 1):
        _print_post_row(i, api.brief_post(r))
    return 0


def cmd_detail(args: argparse.Namespace) -> int:
    d = api.content_detail(args.content_id)
    if isinstance(d, dict):
        first = (d.get("contentList") or [{}])[0] or {}
        out = {k: d.get(k) for k in ("category", "commentNum", "viewCount", "shareUrl", "articleBodyOssUrl") if k in d}
        out["contentId"] = first.get("contentId") or args.content_id
        out["title"] = first.get("title") or d.get("title")
        out["formatType"] = first.get("formatType")
        out["publishTime"] = first.get("publishTime")
        out["likeCount"] = first.get("likeCount")
        author = first.get("author") or d.get("author") or {}
        out["author"] = author.get("nickName") if isinstance(author, dict) else author
        out["content"] = _clip(first.get("content") or d.get("content"), 600)
        if first.get("contentOssUrl"):
            out["contentOssUrl"] = first.get("contentOssUrl")
        _out(_json(out))
    else:
        _out(str(d)[:2000])
    return 0


def cmd_timeline(args: argparse.Namespace) -> int:
    d = api.user_timeline(args.author_id)
    rows = d.get("contentDataList") or []
    _out(f"作者 {args.author_id} 的帖子：{len(rows)} 条")
    _hr()
    for i, r in enumerate(rows, 1):
        _print_post_row(i, api.brief_post(r))
    return 0


_BLOCK_REASON_TEXT = {
    "sub_account": "子账号不能发帖（仅主账户可参与）",
    "kyc_incomplete": "未完成 KYC（kycLevel < 1）",
    "tnc_not_agreed": "未同意发帖条款（需 POST /ugc/agreeTnc）",
    "not_orbiter": "不是星球居民（orbitLevel 不在 {1,2}）",
    "profile_incomplete": "资料不完整：需要非默认昵称 + 简介",
    "banned": "被禁言",
}


def _print_account_state(st: dict) -> None:
    """打印 bridge.orbit_account_state() 的结果。"""
    if not st.get("ok"):
        _out("    查询失败：" + _json(st.get("error")))
        return
    _out(f"    uid={st['uid']}  kycLevel={st['kycLevel']}  子账号={'是' if st['isSubAccount'] else '否'}")
    _out(f"    agreeTnc={st['agreeTnc']}  permission={st['permission']}  "
         f"minTimeInterval={st['minTimeInterval']} 分钟")
    _out(f"    orbitLevel={st['orbitLevel']}（0=非居民 1=ORBITER 2=ORBITER_PLUS）  authorId={st['authorId']}")
    _out(f"    昵称={st['nickName']!r}  默认昵称={'是' if st['isDefaultGeneratedNickname'] else '否'}  "
         f"简介={st['bioLen']} 字  banned={st['isBanned']}")
    if st["canPost"]:
        _out("    结论：可通过 OrbitGuard 门禁，可发帖 ✅")
    else:
        r = st.get("blockReason")
        _out(f"    结论：被门禁拦截 ❌ {r} —— {_BLOCK_REASON_TEXT.get(r, '')}")


def cmd_whoami(args: argparse.Namespace) -> int:
    if not bridge.login_state():
        _out("未登录 OKX（请先在 Agent Chrome 里登录 okx.com）")
        return 2
    r = bridge.ont_call("GET", "/priapi/v5/content/modify-info", {})
    _out("== modify-info（资料修改信息；其中 orbitLevel/authorId 不参与发帖门禁，别用它判断是否居民） ==")
    _out(_json(r))
    _out("")
    _out("== 星球账号状态（OrbitGuard 真实口径：GET /public/user-info?uid=<uid>） ==")
    try:
        st = bridge.orbit_account_state()
    except Exception as e:  # noqa: BLE001
        _out(f"查询失败：{e}")
        return 1
    _print_account_state(st)
    return 0 if st.get("ok") else 1


def cmd_drafts(args: argparse.Namespace) -> int:
    r = bridge.ont_call("GET", "/priapi/v5/content/ugc/drafts", {})
    _out(_json(r))
    return 0 if r.get("ok") else 1


# ---------------------------------------------------------------------------
# 发布 payload 构造
# ---------------------------------------------------------------------------

def _positions(content: str, tag_text: str, *, regex: bool = False) -> list:
    """计算 tag 文本在 content 中每次出现的序号（从 1 开始，前端校验要求）。

    regex=True 时用正则匹配（如 $BTC 后不能紧跟字母数字，避免 $BTC 命中 $BTCX）。
    """
    pos: list = []
    if regex:
        pat = re.compile(re.escape(tag_text) + r"(?![A-Za-z0-9])")
        for _ in pat.finditer(content):
            pos.append(len(pos) + 1)
        return pos
    start = 0
    while True:
        i = content.find(tag_text, start)
        if i < 0:
            break
        pos.append(len(pos) + 1)
        start = i + len(tag_text)
    return pos


def _build_content_tags(
    content: str,
    cash_tag_coins: Optional[list],
    topic_titles: Optional[list],
    topic_keys: Optional[list] = None,
) -> Optional[dict]:
    """组装 contentTags（cashTagList / hashTagList）；两者都为空时返回 None。

    topic_keys 与 topic_titles 一一对应，是话题的 activityKey（= 话题 id）。
    实测：activityKey 为空时服务端会丢掉该话题标签（tagList.hashTagList 为空），
    前端是从话题榜 / 活动 tag 搜索里拿 activityKey（缺省用 String(topic.id)）填进去的。
    """
    cash_tags = []
    seen_cash: set = set()
    for coin in cash_tag_coins or []:
        c = coin.strip().upper().lstrip("$")
        if not c or c in seen_cash:
            continue
        tag = "$" + c
        pos = _positions(content, tag, regex=True)
        if pos:
            seen_cash.add(c)
            cash_tags.append({"tag": tag, "coinName": c, "position": pos})
    hash_tags = []
    seen_topics: set = set()
    for idx, t in enumerate(topic_titles or []):
        name = t.strip().lstrip("#")
        if not name or name in seen_topics:
            continue
        tag = "#" + name
        pos = _positions(content, tag)
        if pos:
            seen_topics.add(name)
            key = ""
            if topic_keys and idx < len(topic_keys) and topic_keys[idx]:
                key = str(topic_keys[idx]).strip()
            hash_tags.append({
                "tag": tag, "type": TAG_TYPE_TOPIC, "authorId": "", "linkUrl": "",
                "deeplinkUrl": "", "activityKey": key, "position": pos,
            })
    if not (cash_tags or hash_tags):
        return None
    tags: dict[str, Any] = {}
    if cash_tags:
        tags["cashTagList"] = cash_tags
    if hash_tags:
        tags["hashTagList"] = hash_tags
    return tags


def build_post_payload(
    content: str,
    *,
    title: Optional[str] = None,
    image_list: Optional[list] = None,
    cash_tag_coins: Optional[list] = None,
    topic_titles: Optional[list] = None,
    topic_keys: Optional[list] = None,
    sentiment: Optional[str] = None,
    scheduled_at_ms: Optional[int] = None,
    local_tz: Optional[str] = None,
    content_id: Optional[str] = None,
    publish_id: Optional[str] = None,
    group: str = "USDT",
    plugin_list: Optional[list] = None,
    channel_id: Optional[str] = None,
    channel_data: Any = None,
) -> dict:
    """按 Orbit 前端 ``Io(t)`` 的规则组装 /ugc/publish 请求体。"""
    payload: dict[str, Any] = {"content": content}
    if title:
        payload["title"] = title
    if image_list:
        payload["imageList"] = image_list
    if scheduled_at_ms:
        payload["scheduledAt"] = int(scheduled_at_ms)
        payload["localTz"] = local_tz or DEFAULT_TZ
    if content_id:
        payload["contentId"] = str(content_id)
    payload["publishId"] = publish_id or str(uuid.uuid4())  # 前端：crypto.randomUUID()（36 位）
    if group:
        payload["group"] = group
    if sentiment:
        payload["sentiment"] = sentiment
    if plugin_list:
        payload["pluginList"] = plugin_list
    if channel_id:
        payload["channelId"] = channel_id
    if channel_data:
        payload["channelData"] = channel_data
    tags = _build_content_tags(content, cash_tag_coins, topic_titles, topic_keys)
    if tags:
        payload["contentTags"] = tags
    return payload


def build_post_draft_payload(
    content: str,
    *,
    draft_id: Optional[str] = None,
    image_list: Optional[list] = None,
    cash_tag_coins: Optional[list] = None,
    topic_titles: Optional[list] = None,
) -> dict:
    """按前端 ``So()``（POST /ugc/draft）的字段组装短帖草稿请求体。

    与 /ugc/publish 的差别：不带 group、publishId、title、scheduledAt；可带 draftId（更新已有草稿）。
    """
    payload: dict[str, Any] = {"content": content}
    if draft_id:
        payload["draftId"] = str(draft_id)
    if image_list:
        payload["imageList"] = image_list
    tags = _build_content_tags(content, cash_tag_coins, topic_titles)
    if tags:
        payload["contentTags"] = tags
    return payload


def build_article_payload(
    title: str,
    article_body: dict,
    *,
    cover_photo: Optional[dict] = None,
    draft_id: Optional[str] = None,
    publish_id: Optional[str] = None,
    scheduled_at_ms: Optional[int] = None,
    local_tz: Optional[str] = None,
    content_id: Optional[str] = None,
    channel_id: Optional[str] = None,
    channel_data: Any = None,
) -> dict:
    """按 Orbit 前端 ``ho(t)`` 的规则组装 /article/publish 请求体。"""
    payload: dict[str, Any] = {"title": title, "articleBody": article_body}
    if cover_photo:
        payload["coverPhoto"] = cover_photo
    if draft_id:
        payload["draftId"] = draft_id
    if channel_id:
        payload["channelId"] = channel_id
    if channel_data:
        payload["channelData"] = channel_data
    payload["publishId"] = publish_id or str(uuid.uuid4())  # 前端：crypto.randomUUID()（36 位）
    if scheduled_at_ms:
        payload["scheduledAt"] = int(scheduled_at_ms)
        payload["localTz"] = local_tz or DEFAULT_TZ
    if content_id:
        payload["contentId"] = str(content_id)
    return payload


# -------------------------- Markdown -> articleBody ------------------------

_INLINE_BOLD = re.compile(r"\*\*(.+?)\*\*")


def _inline_children(text: str) -> list:
    """把一行文本拆成 inline children；支持 **加粗**。"""
    children = []
    pos = 0
    for m in _INLINE_BOLD.finditer(text):
        if m.start() > pos:
            children.append({"text": text[pos:m.start()], "marks": []})
        children.append({"text": m.group(1), "marks": ["strong"]})
        pos = m.end()
    if pos < len(text):
        children.append({"text": text[pos:], "marks": []})
    if not children:
        children.append({"text": "", "marks": []})
    return children


def markdown_to_article_body(md_text: str) -> dict:
    """把简单 Markdown 转成 Orbit 长文 articleBody（{version:1, blocks:[...]}）。

    支持：# / ## / ### 标题、段落、- 无序列表、1. 有序列表、> 引用、--- 分隔线、
         ![alt](url) 图片（url 需为已上传的 OKX 图片地址）、**加粗**。
    """
    blocks: list[dict] = []
    lines = md_text.replace("\r\n", "\n").split("\n")
    i, n = 0, len(lines)

    def is_block_start(s: str) -> bool:
        return bool(re.match(r"^(#{1,3}\s|[-*]\s|\d+\.\s|>\s?|---+$|\*\*\*+$|!\[)", s))

    while i < n:
        raw = lines[i]
        s = raw.strip()
        if not s:
            i += 1
            continue
        # 分隔线
        if re.match(r"^(-{3,}|\*{3,}|_{3,})$", s):
            blocks.append({"type": "divider"})
            i += 1
            continue
        # 标题
        m = re.match(r"^(#{1,3})\s+(.*)$", s)
        if m:
            level = min(len(m.group(1)), 3)
            blocks.append({"type": "heading", "level": level,
                           "children": _inline_children(m.group(2).strip()), "markDefs": []})
            i += 1
            continue
        # 图片
        m = re.match(r"^!\[(.*?)\]\((\S+?)\)\s*$", s)
        if m:
            blk = {"type": "image", "url": m.group(2), "width": "0", "height": "0", "fileSize": "0"}
            if m.group(1):
                blk["altText"] = m.group(1)
            blocks.append(blk)
            i += 1
            continue
        # 引用
        if s.startswith(">"):
            paras = []
            while i < n and lines[i].strip().startswith(">"):
                t = lines[i].strip().lstrip(">").strip()
                if t:
                    paras.append({"type": "paragraph", "children": _inline_children(t), "markDefs": []})
                i += 1
            if not paras:
                paras = [{"type": "paragraph", "children": [{"text": "", "marks": []}], "markDefs": []}]
            blocks.append({"type": "blockquote", "blocks": paras})
            continue
        # 无序列表
        if re.match(r"^[-*]\s", s):
            items = []
            while i < n and re.match(r"^[-*]\s", lines[i].strip()):
                items.append({"children": _inline_children(lines[i].strip()[2:].strip()), "markDefs": []})
                i += 1
            blocks.append({"type": "bulletList", "items": items})
            continue
        # 有序列表
        if re.match(r"^\d+\.\s", s):
            items = []
            while i < n and re.match(r"^\d+\.\s", lines[i].strip()):
                items.append({"children": _inline_children(re.sub(r"^\d+\.\s", "", lines[i].strip())), "markDefs": []})
                i += 1
            blocks.append({"type": "orderedList", "items": items})
            continue
        # 普通段落：连续非空、非块起始行合并成一个段落
        buf = [s]
        i += 1
        while i < n and lines[i].strip() and not is_block_start(lines[i].strip()):
            buf.append(lines[i].strip())
            i += 1
        blocks.append({"type": "paragraph", "children": _inline_children(" ".join(buf)), "markDefs": []})

    return {"version": 1, "blocks": blocks}


def article_body_text_length(article_body: dict) -> int:
    """粗略统计正文字数（服务端上限约 100000）。"""
    total = 0
    for b in article_body.get("blocks", []):
        t = b.get("type")
        if t in ("paragraph", "heading"):
            total += sum(len(c.get("text", "")) for c in b.get("children", []))
        elif t in ("bulletList", "orderedList"):
            for it in b.get("items", []):
                total += sum(len(c.get("text", "")) for c in it.get("children", []))
        elif t == "blockquote":
            for bb in b.get("blocks", []):
                total += sum(len(c.get("text", "")) for c in bb.get("children", []))
    return total


# ---------------------------------------------------------------------------
# 图片上传 / 时间解析
# ---------------------------------------------------------------------------

def _image_dims(path: str) -> tuple[int, int]:
    """尽力读取 PNG/JPEG/GIF 宽高；读不到返回 (0, 0)。"""
    try:
        with open(path, "rb") as f:
            data = f.read(65536)
        if data[:8] == b"\x89PNG\r\n\x1a\n":
            w = int.from_bytes(data[16:20], "big")
            h = int.from_bytes(data[20:24], "big")
            return w, h
        if data[:6] in (b"GIF87a", b"GIF89a"):
            return int.from_bytes(data[6:8], "little"), int.from_bytes(data[8:10], "little")
        if data[:2] == b"\xff\xd8":
            i = 2
            while i + 9 < len(data):
                if data[i] != 0xFF:
                    i += 1
                    continue
                marker = data[i + 1]
                if marker in (0xC0, 0xC1, 0xC2):
                    h = int.from_bytes(data[i + 5:i + 7], "big")
                    w = int.from_bytes(data[i + 7:i + 9], "big")
                    return w, h
                seg_len = int.from_bytes(data[i + 2:i + 4], "big")
                i += 2 + seg_len
    except Exception:  # noqa: BLE001
        pass
    return 0, 0


def upload_image(path: str) -> dict:
    """上传一张本地图片到 OKX 图床，返回 imageList 元素 {url, width, height, fileSize}。"""
    if not os.path.exists(path):
        raise FileNotFoundError(path)
    data = open(path, "rb").read()
    import base64
    b64 = base64.b64encode(data).decode("ascii")
    request_id = str(uuid.uuid4())
    r = bridge.image_presign(request_id)
    if not r.get("ok"):
        raise bridge.BridgeError(f"image/presign 失败: {r}")
    d = r.get("data") or {}
    presign_url = d.get("presignUrl")
    api_image_url = d.get("imageUrl")
    if not presign_url or not api_image_url:
        raise bridge.BridgeError(f"image/presign 返回缺少字段: {d}")
    ext = os.path.splitext(path)[1].lower()
    ct = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
          ".gif": "image/gif", ".webp": "image/webp"}.get(ext, "application/octet-stream")
    ok = bridge.upload_image_via_page(presign_url, b64, ct)
    if not ok:
        raise bridge.BridgeError("图片 PUT 到 OSS 失败：" + str(bridge.last_err.get("msg") or ""))
    w, h = _image_dims(path)
    # 前端 imageList/coverPhoto 的 width/height/fileSize 都是字符串（String(naturalWidth) 等）
    return {"url": api_image_url, "width": str(w), "height": str(h), "fileSize": str(len(data))}


def parse_schedule(text: str) -> int:
    """把 'YYYY-MM-DD HH:MM'（本机本地时区）转成毫秒时间戳。"""
    text = text.strip().replace("T", " ")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            dt = _dt.datetime.strptime(text, fmt)
            return int(dt.timestamp() * 1000)
        except ValueError:
            continue
    # 也接受纯数字（毫秒时间戳）
    if text.isdigit():
        return int(text)
    raise ValueError(f"无法解析时间：{text!r}（用 'YYYY-MM-DD HH:MM' 或毫秒时间戳）")


# ---------------------------------------------------------------------------
# 写命令：post / article / draft
# ---------------------------------------------------------------------------

def _confirm(question: str, yes: bool) -> bool:
    if yes:
        return True
    if not sys.stdin.isatty():
        _out("非交互环境，需显式加 --yes 才会真正提交（当前不会发布）。")
        return False
    ans = input(question + " [y/N] ").strip().lower()
    return ans in ("y", "yes", "是")


def _require_login() -> bool:
    try:
        if bridge.login_state():
            return True
    except Exception as e:  # noqa: BLE001
        _out(f"无法检查登录态：{e}")
        return False
    _out("未登录 OKX。请在 Agent Chrome 窗口中登录 okx.com 后重试（见 README）。")
    return False


def _validate_post_inputs(
    content: str,
    *,
    image_list: Optional[list] = None,
    cash_tag_coins: Optional[list] = None,
    topic_titles: Optional[list] = None,
) -> list[str]:
    """按前端编辑器限制校验短帖输入；返回错误信息列表（空列表 = 通过）。"""
    errs: list[str] = []
    n = _js_len(content)
    if n > POST_MAX_CHARS:
        errs.append(f"正文过长：{n} 字（短帖上限 {POST_MAX_CHARS} 字）")
    if image_list and len(image_list) > POST_MAX_IMAGES:
        errs.append(f"图片过多：{len(image_list)} 张（短帖最多 {POST_MAX_IMAGES} 张）")
    cash = [c for c in (cash_tag_coins or []) if (c or "").strip()]
    if len(set(c.strip().upper().lstrip("$") for c in cash)) > MAX_CASH_TAGS:
        errs.append(f"币种标签过多：{len(cash)} 个（最多 {MAX_CASH_TAGS} 个）")
    for c in cash:
        tag = "$" + c.strip().upper().lstrip("$")
        if not _positions(content, tag, regex=True):
            errs.append(f"币种标签 {tag} 没有出现在正文中（正文里要写成 {tag}）")
    topics = [t for t in (topic_titles or []) if (t or "").strip()]
    if len(set(t.strip().lstrip("#") for t in topics)) > MAX_TOPIC_TAGS:
        errs.append(f"话题标签过多：{len(topics)} 个（前端只允许 {MAX_TOPIC_TAGS} 个话题标签）")
    for t in topics:
        name = t.strip().lstrip("#")
        if not _positions(content, "#" + name):
            errs.append(f"话题标签 #{name} 没有出现在正文中（正文里要写成 #{name}）")
    return errs


def _resolve_topic_keys(
    topic_titles: Optional[list],
    explicit_ids: Optional[list] = None,
) -> tuple:
    """把 --topic 的标题解析成 activityKey（话题 id）。

    优先用 --topic-id 显式给出的 id；否则从话题榜按标题反查（大小写不敏感、忽略首尾空格）。
    返回 (keys, unresolved_titles)：keys 与 topic_titles 一一对应，查不到的为空串。
    """
    titles = [t for t in (topic_titles or []) if (t or "").strip()]
    ids = [str(x).strip() for x in (explicit_ids or []) if (x or "").strip()]
    table: dict = {}
    need_lookup = any(i >= len(ids) or not ids[i] for i in range(len(titles)))
    if need_lookup:
        try:
            d = api.topic_list(size=50)
            for t in d.get("contentTopicList") or []:
                title = (t.get("title") or "").strip()
                key = str(t.get("activityKey") or t.get("id") or "").strip()
                if title and key:
                    table[title.upper()] = key
        except Exception:
            table = {}
    keys: list = []
    unresolved: list = []
    for i, t in enumerate(titles):
        name = t.strip().lstrip("#")
        if i < len(ids) and ids[i]:
            keys.append(ids[i])
            continue
        key = table.get(name.upper(), "")
        keys.append(key)
        if not key:
            unresolved.append(name)
    return keys, unresolved


def _validate_schedule(scheduled_at_ms: int) -> Optional[str]:
    """定时发布时间校验（前端：≥ now + minTimeInterval 分钟，且 ≤ now + 1 年 - 1 天）。"""
    now = int(time.time() * 1000)
    if scheduled_at_ms < now + MIN_SCHEDULE_MINUTES * 60 * 1000:
        return f"定时时间太近：至少要在当前时间 {MIN_SCHEDULE_MINUTES} 分钟之后"
    if scheduled_at_ms > now + 364 * 24 * 3600 * 1000:
        return "定时时间超过上限（最多 1 年 - 1 天）"
    return None


def cmd_post(args: argparse.Namespace) -> int:
    content = args.text
    if args.text_file:
        content = open(args.text_file, encoding="utf-8").read().strip()
    if not content:
        _out("内容为空：用 --text 或 --text-file 提供正文")
        return 2

    errs = _validate_post_inputs(content, cash_tag_coins=args.cash_tag, topic_titles=args.topic)
    if args.image and len(args.image) > POST_MAX_IMAGES:
        errs.append(f"图片过多：{len(args.image)} 张（短帖最多 {POST_MAX_IMAGES} 张）")
    scheduled_at_ms = parse_schedule(args.schedule) if args.schedule else None
    if scheduled_at_ms:
        e = _validate_schedule(scheduled_at_ms)
        if e:
            errs.append(e)
    if errs:
        for e in errs:
            _out("参数错误：" + e)
        return 2

    topic_keys, unresolved = _resolve_topic_keys(args.topic, getattr(args, "topic_id", None))
    for name in unresolved:
        _out(f"警告：话题 #{name} 没能查到话题 id（activityKey 为空），服务端很可能不识别该话题标签；"
             f"可先用 `python -m orbit topics` 查 id 后通过 --topic-id 指定。")

    # 可选插件卡（pluginList）：--plugin-file 指向 JSON 列表文件，如预测卡 [{type:"prediction", createTime, metaData, ...}]
    plugin_list = None
    if getattr(args, "plugin_file", None):
        try:
            plugin_list = json.loads(open(args.plugin_file, encoding="utf-8").read())
            if not isinstance(plugin_list, list) or not plugin_list:
                raise ValueError("plugin 文件必须是非空 JSON 数组")
        except Exception as e:  # noqa: BLE001
            _out(f"参数错误：读取 --plugin-file 失败：{e}")
            return 2

    image_list = []
    for p in args.image or []:
        if args.dry_run:
            image_list.append({"url": f"<dry-run:{os.path.basename(p)}>", "width": "0", "height": "0", "fileSize": "0"})
        else:
            image_list.append(upload_image(p))

    payload = build_post_payload(
        content,
        title=args.title,
        image_list=image_list or None,
        cash_tag_coins=args.cash_tag,
        topic_titles=args.topic,
        topic_keys=topic_keys,
        plugin_list=plugin_list,
        sentiment=args.sentiment,
        scheduled_at_ms=scheduled_at_ms,
        content_id=args.content_id,
        group=args.group,
    )

    _out("== /priapi/v5/content/ugc/publish 请求体 ==")
    _out(_json(payload))
    if args.dry_run:
        _out("(dry-run：未发送)")
        return 0

    if not _require_login():
        return 2
    if not _confirm("确认发布这条帖子？", args.yes):
        return 0

    r = bridge.publish_post(payload)
    _out("== 响应 ==")
    _out(_json(r))
    return 0 if r.get("ok") else 1


def cmd_article(args: argparse.Namespace) -> int:
    md = open(args.file, encoding="utf-8").read()
    body = markdown_to_article_body(md)
    n_blocks = len(body.get("blocks", []))
    n_chars = article_body_text_length(body)
    n_images = sum(1 for b in body.get("blocks", []) if b.get("type") == "image")
    if not args.title.strip():
        _out("标题不能为空（--title）")
        return 2
    if _js_len(args.title.strip()) > ARTICLE_MAX_TITLE:
        _out(f"标题过长：{_js_len(args.title.strip())} 字（上限 {ARTICLE_MAX_TITLE} 字）")
        return 2
    if n_chars > ARTICLE_MAX_CHARS:
        _out(f"正文过长：{n_chars} 字（上限约 {ARTICLE_MAX_CHARS}）")
        return 2
    if n_images > ARTICLE_MAX_IMAGES:
        _out(f"图片过多：{n_images} 张（长文最多 {ARTICLE_MAX_IMAGES} 张）")
        return 2
    if args.schedule:
        e = _validate_schedule(parse_schedule(args.schedule))
        if e:
            _out("参数错误：" + e)
            return 2

    cover = None
    if args.cover_file:
        if args.dry_run:
            cover = {"url": f"<dry-run:{os.path.basename(args.cover_file)}>", "width": "0", "height": "0", "fileSize": "0"}
        else:
            img = upload_image(args.cover_file)
            cover = {"url": img["url"], "width": img["width"], "height": img["height"], "fileSize": img["fileSize"]}

    scheduled_at_ms = parse_schedule(args.schedule) if args.schedule else None
    payload = build_article_payload(
        args.title.strip(), body,
        cover_photo=cover,
        draft_id=args.draft_id,
        scheduled_at_ms=scheduled_at_ms,
        content_id=args.content_id,
    )

    _out(f"== /priapi/v5/content/article/publish 请求体 ==（{n_blocks} 个 block，约 {n_chars} 字，{n_images} 张图）")
    _out(_json(payload)[:4000] + ("\n...(截断)" if len(_json(payload)) > 4000 else ""))
    if args.dry_run:
        _out("(dry-run：未发送)")
        return 0

    if not _require_login():
        return 2
    if not _confirm("确认发布这篇文章？", args.yes):
        return 0

    r = bridge.publish_article(payload)
    _out("== 响应 ==")
    _out(_json(r))
    return 0 if r.get("ok") else 1


def cmd_draft_save(args: argparse.Namespace) -> int:
    content = args.text
    if args.text_file:
        content = open(args.text_file, encoding="utf-8").read().strip()
    if not content:
        _out("内容为空")
        return 2
    errs = _validate_post_inputs(content, cash_tag_coins=args.cash_tag, topic_titles=args.topic)
    if args.image and len(args.image) > POST_MAX_IMAGES:
        errs.append(f"图片过多：{len(args.image)} 张（短帖最多 {POST_MAX_IMAGES} 张）")
    if errs:
        for e in errs:
            _out("参数错误：" + e)
        return 2
    image_list = []
    for p in args.image or []:
        if args.dry_run:
            image_list.append({"url": f"<dry-run:{os.path.basename(p)}>", "width": "0", "height": "0", "fileSize": "0"})
        else:
            image_list.append(upload_image(p))
    payload = build_post_draft_payload(
        content,
        draft_id=args.draft_id,
        image_list=image_list or None,
        cash_tag_coins=args.cash_tag,
        topic_titles=args.topic,
    )
    _out("== /priapi/v5/content/ugc/draft 请求体 ==")
    _out(_json(payload))
    if args.dry_run:
        _out("(dry-run：未发送)")
        return 0
    if not _require_login():
        return 2
    r = bridge.save_draft(payload)
    _out(_json(r))
    return 0 if r.get("ok") else 1


# ---------------------------------------------------------------------------
# argparse
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m orbit", description="OKX 星球（OKX Orbit）命令行工具")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("doctor", help="自检：代理 / 匿名 API / Agent Chrome / 登录态 / 发帖门禁").set_defaults(func=cmd_doctor)

    sp = sub.add_parser("topics", help="话题榜")
    sp.add_argument("--size", type=int, default=20)
    sp.set_defaults(func=cmd_topics)

    sp = sub.add_parser("topic", help="话题详情 + 帖子")
    sp.add_argument("topic_id")
    sp.add_argument("--size", type=int, default=20)
    sp.add_argument("--latest", action="store_true", help="按最新而非热门排序")
    sp.set_defaults(func=cmd_topic)

    sp = sub.add_parser("search", help="按币种搜帖")
    sp.add_argument("coin")
    sp.add_argument("--size", type=int, default=20)
    sp.set_defaults(func=cmd_search)

    sp = sub.add_parser("detail", help="帖子详情")
    sp.add_argument("content_id")
    sp.set_defaults(func=cmd_detail)

    sp = sub.add_parser("timeline", help="作者时间线")
    sp.add_argument("author_id")
    sp.set_defaults(func=cmd_timeline)

    sub.add_parser("whoami", help="当前登录账号 + 星球居民状态（OrbitGuard 口径）").set_defaults(func=cmd_whoami)
    sub.add_parser("drafts", help="草稿列表").set_defaults(func=cmd_drafts)

    sp = sub.add_parser("post", help="发短帖（POST /priapi/v5/content/ugc/publish）")
    sp.add_argument("--text", default="", help="正文")
    sp.add_argument("--text-file", help="从文件读取正文（UTF-8）")
    sp.add_argument("--title", help="标题（可选，长文才需要）")
    sp.add_argument("--image", action="append", help="本地图片路径，可多次指定")
    sp.add_argument("--cash-tag", action="append", help="币种 cashtag，如 BTC（正文里需写成 $BTC）")
    sp.add_argument("--topic", action="append", help="话题标签，如 CryptoPostQuantumShift（正文里需写成 #CryptoPostQuantumShift）")
    sp.add_argument("--topic-id", action="append", help="话题 id（作为 activityKey，与 --topic 一一对应；不传则按标题自动在话题榜反查）")
    sp.add_argument("--plugin-file", help="pluginList JSON 文件（数组，如预测卡 [{type:'prediction', createTime, metaData, deepLink, minVersion}]）；短帖前端限 1 个插件")
    sp.add_argument("--sentiment", help="情绪标记（可选，前端值未完全确认）")
    sp.add_argument("--schedule", help="定时发布，格式 'YYYY-MM-DD HH:MM'（本机时区）")
    sp.add_argument("--content-id", help="编辑已定时帖时传原 contentId")
    sp.add_argument("--group", default="USDT")
    sp.add_argument("--dry-run", action="store_true", help="只打印请求体，不发送")
    sp.add_argument("--yes", action="store_true", help="跳过交互确认直接提交")
    sp.set_defaults(func=cmd_post)

    sp = sub.add_parser("article", help="发长文（POST /priapi/v5/content/article/publish）")
    sp.add_argument("--title", required=True)
    sp.add_argument("--file", required=True, help="Markdown 文件路径（UTF-8）")
    sp.add_argument("--cover-file", help="封面图本地路径")
    sp.add_argument("--draft-id", help="草稿 id（可选）")
    sp.add_argument("--schedule", help="定时发布，格式 'YYYY-MM-DD HH:MM'")
    sp.add_argument("--content-id", help="编辑已定时文章时传原 contentId")
    sp.add_argument("--dry-run", action="store_true")
    sp.add_argument("--yes", action="store_true")
    sp.set_defaults(func=cmd_article)

    sp = sub.add_parser("draft-save", help="保存短帖草稿（POST /priapi/v5/content/ugc/draft）")
    sp.add_argument("--text", default="")
    sp.add_argument("--text-file")
    sp.add_argument("--image", action="append", help="本地图片路径，可多次指定")
    sp.add_argument("--cash-tag", action="append")
    sp.add_argument("--topic", action="append")
    sp.add_argument("--draft-id", help="更新已有草稿时传 draftId")
    sp.add_argument("--dry-run", action="store_true")
    sp.set_defaults(func=cmd_draft_save)

    return p


def main(argv: Optional[list] = None) -> int:
    # Windows 控制台可能是 GBK：遇到编码不了的字符（如 emoji）用 ? 代替，避免抛异常
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except Exception:  # noqa: BLE001
            pass
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except api.OrbitAPIError as e:
        _out(f"接口错误：{e}")
        return 1
    except bridge.BridgeError as e:
        _out(f"浏览器桥错误：{e}")
        return 1
    except KeyboardInterrupt:
        _out("已中断")
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
