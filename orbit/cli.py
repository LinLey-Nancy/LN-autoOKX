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


_REVIEW_STATE_TEXT = {1: "REVIEWING 审核中", 2: "APPROVED 通过", 3: "REJECTED 拒绝"}


def _review_state_text(v: Any) -> str:
    try:
        return _REVIEW_STATE_TEXT.get(int(v), str(v))
    except Exception:  # noqa: BLE001
        return str(v)


def _print_post_row(i: int, p: dict, *, full: bool = False) -> None:
    _out(f"[{i}] {p.get('title') or _clip(p.get('content'), 60)}")
    extra = []
    if p.get("reviewState") is not None:
        extra.append(f"审核={_review_state_text(p.get('reviewState'))}")
    tl = p.get("tagList")
    if isinstance(tl, dict):
        topics = tl.get("hashTagList") or []
        if topics:
            extra.append("话题=" + ",".join(str(t.get("tag") or "") for t in topics if isinstance(t, dict)))
    imgs = p.get("imageList") or []
    if imgs:
        extra.append(f"图={len(imgs)}")
    plugins = p.get("pluginInfo") or []
    if plugins:
        extra.append("卡=" + ",".join(str(x.get("type") or "") for x in plugins if isinstance(x, dict)))
    suffix = (" " + " ".join(extra)) if extra else ""
    _out(f"    id={p.get('contentId')} 作者={p.get('author')} 时间={_fmt_time(p.get('publishTime'))} "
         f"赞={p.get('likeCount')} 评={p.get('commentNum')} 阅={p.get('viewCount')}{suffix}")
    body = p.get("content") or ""
    _out(f"    {body if full else _clip(body, 140)}")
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


def _detail_summary(d: dict, content_id: Any) -> dict:
    """把 detail 接口响应整理成便于核对的结构。

    实测：likeCount / viewCount / reviewState / formatType / quoteCount / topics 在顶层；
    contentList[0] 有 contentId/title/content/publishTime/author/tagList/imageList/pluginInfo。
    """
    top = d if isinstance(d, dict) else {}
    first = ((top.get("contentList") or [{}])[0] or {})
    out: dict = {}
    for k in ("category", "commentNum", "viewCount", "shareUrl", "articleBodyOssUrl"):
        v = top.get(k)
        if v is None:
            v = first.get(k)
        if v is not None:
            out[k] = v
    out["contentId"] = first.get("contentId") or top.get("contentId") or content_id
    out["title"] = first.get("title") or top.get("title")
    out["formatType"] = top.get("formatType") if top.get("formatType") is not None else first.get("formatType")
    out["publishTime"] = first.get("publishTime") or top.get("publishTime")
    out["likeCount"] = top.get("likeCount") if top.get("likeCount") is not None else first.get("likeCount")
    out["quoteCount"] = top.get("quoteCount") if top.get("quoteCount") is not None else first.get("quoteCount")
    out["reviewState"] = top.get("reviewState") if top.get("reviewState") is not None else first.get("reviewState")
    if out.get("reviewState") is not None:
        out["reviewStateText"] = _review_state_text(out["reviewState"])
    out["topics"] = top.get("topics") if top.get("topics") is not None else first.get("topics")
    author = first.get("author") or top.get("author") or {}
    out["author"] = author.get("nickName") if isinstance(author, dict) else author
    out["content"] = _clip(first.get("content") or top.get("content"), 600)
    if first.get("contentOssUrl"):
        out["contentOssUrl"] = first.get("contentOssUrl")
    tl = first.get("tagList") if first.get("tagList") is not None else top.get("tagList")
    if tl is not None:
        out["tagList"] = tl
    imgs = first.get("imageList") if first.get("imageList") is not None else top.get("imageList")
    if imgs is not None:
        out["imageCount"] = len(imgs)
        out["imageList"] = [
            (x.get("url") or x.get("displayUrl") or x.get("ossUrl")) if isinstance(x, dict) else x
            for x in imgs
        ]
    plugins = first.get("pluginInfo") if first.get("pluginInfo") is not None else top.get("pluginInfo")
    if plugins is not None:
        out["pluginInfo"] = plugins
    if not first and not top.get("category"):
        out["warning"] = "contentList 为空：帖子可能已删除、审核中不可见，或 contentId 不存在"
    return out


def cmd_detail(args: argparse.Namespace) -> int:
    d = api.content_detail(args.content_id)
    if isinstance(d, dict):
        _out(_json(_detail_summary(d, args.content_id)))
    else:
        _out(str(d)[:2000])
    return 0


def cmd_timeline(args: argparse.Namespace) -> int:
    d = api.user_timeline(args.author_id)
    rows = d.get("contentDataList") or d.get("contentList") or []
    if getattr(args, "json", False):
        _out(_json({"count": len(rows), "posts": [api.brief_post(r) for r in rows]}))
        return 0
    _out(f"作者 {args.author_id} 的帖子：{len(rows)} 条")
    _hr()
    full = bool(getattr(args, "full", False))
    for i, r in enumerate(rows, 1):
        _print_post_row(i, api.brief_post(r), full=full)
    return 0


def cmd_comments(args: argparse.Namespace) -> int:
    d = api.comments(args.content_id, size=args.size, cursor=getattr(args, "cursor", None))
    rows = d.get("commentList") or []
    if getattr(args, "json", False):
        _out(_json({"contentId": args.content_id, "commentNum": d.get("commentNum"),
                    "nextCursor": d.get("nextCursor"), "commentList": rows}))
        return 0
    total = d.get("commentNum")
    _out(f"帖子 {args.content_id} 评论：本页 {len(rows)} 条 / 评论数 {total if total is not None else '—'}  nextCursor={d.get('nextCursor')}")
    _hr()
    for i, c in enumerate(rows, 1):
        mark = " [作者]" if str(c.get("isAuthorSelf")) == "1" else ""
        _out(f"[{i}] {c.get('commentId')} {c.get('userName')}{mark} orbitLevel={c.get('orbitLevel')} "
             f"official={c.get('officialStatus')} 加入={_fmt_time(c.get('joinTime'))} 赞={c.get('likeNum')} 回复={len(c.get('replies') or [])}")
        _out(f"    {_clip(c.get('comment') or c.get('content'), 200)}")
        for j, rp in enumerate(c.get("replies") or [], 1):
            if isinstance(rp, dict):
                _out(f"    -> {j} {rp.get('userName')}: {_clip(rp.get('comment') or rp.get('content'), 160)}")
    return 0


def cmd_delete(args: argparse.Namespace) -> int:
    cid = str(args.content_id).strip()
    if not cid:
        _out("缺少 contentId")
        return 2
    _out(f"将删除帖子 {cid}：删除不可逆；结算时已删除/下线的帖子不计奖；删前请确认本周还有别的通过审核原创帖在线。")
    if not _require_login():
        return 2
    if not _confirm("确认删除这条帖子？", args.yes):
        return 2
    r = bridge.delete_post({"contentId": cid})
    _out(_json(r))
    return 0 if r.get("ok") else 1


def cmd_comment(args: argparse.Namespace) -> int:
    cid = str(args.content_id).strip()
    text = (args.text or "").strip()
    if not cid or not text:
        _out("需要 content_id 和 --text")
        return 2
    payload: dict = {"contentId": cid, "comment": text}
    if getattr(args, "reply_to", None):
        payload["replayTo"] = str(args.reply_to)
    _out(f"将评论帖子 {cid}（{'回复 ' + str(args.reply_to) if args.reply_to else '顶层评论'}，{_js_len(text)} 字）")
    if not _require_login():
        return 2
    if not _confirm("确认发表这条评论？", args.yes):
        return 2
    r = bridge.post_comment(payload)
    _out(_json(r))
    return 0 if r.get("ok") else 1


def cmd_comment_del(args: argparse.Namespace) -> int:
    cid = str(args.content_id).strip()
    cmid = str(args.comment_id).strip()
    if not cid or not cmid:
        _out("需要 --content-id 和 --comment-id")
        return 2
    _out(f"将删除评论 {cmid}（帖子 {cid}）：不可逆")
    if not _require_login():
        return 2
    if not _confirm("确认删除这条评论？", args.yes):
        return 2
    r = bridge.delete_comment({"commentId": cmid, "contentId": cid})
    _out(_json(r))
    return 0 if r.get("ok") else 1


def cmd_scheduled(args: argparse.Namespace) -> int:
    r = bridge.ont_call("GET", "/priapi/v5/content/ugc/scheduled/list", {})
    if getattr(args, "json", False):
        _out(_json(r))
        return 0 if r.get("ok") else 1
    if not r.get("ok"):
        _out(f"读取定时帖失败：{r.get('code')} {r.get('msg')}")
        return 1
    d = r.get("data") or {}
    items = (d.get("scheduledItems") if isinstance(d, dict) else None) or []
    _out(f"定时帖：{len(items)} 条")
    _hr()
    for i, it in enumerate(items, 1):
        if not isinstance(it, dict):
            continue
        _out(f"[{i}] contentId={it.get('contentId')} 时间={_fmt_time(it.get('scheduledAt'))} "
             f"标题/摘要={_clip(it.get('title') or it.get('content'), 80)}")
    return 0


def cmd_unschedule(args: argparse.Namespace) -> int:
    ids = [str(x).strip() for x in (args.content_id or []) if str(x).strip()]
    if not ids:
        _out("需要至少一个 contentId")
        return 2
    _out("将取消定时：" + ", ".join(ids))
    if not _require_login():
        return 2
    if not _confirm("确认取消这些定时帖？", args.yes):
        return 2
    r = bridge.delete_scheduled({"contentIdList": ids})
    _out(_json(r))
    return 0 if r.get("ok") else 1


# ---------------------------------------------------------------------------
# 发布前只读检查（lint）：不联网
# ---------------------------------------------------------------------------

_LINT_REDLINE_ERROR = ["稳赚", "必涨", "包回本", "保证收益"]
_LINT_REDLINE_WARN = [
    "关注看后续", "点赞过百", "评论区扣1", "评论区扣 1", "不服来辩", "加我", "私信我", "微信",
    "QQ", "Telegram", "进群", "带单", "返佣", "邀请码", "跟我做", "抄作业", "你敢跟吗",
    "跟不跟", "要不要抄作业",
]
_LINT_AIFLAVOR = ["综合来看", "值得注意的是", "总体来说", "数据上", "存量博弈",
                  "说到底", "归根结底", "换句话讲", "综上所述", "总而言之", "一言以蔽之"]
_LINT_TEMPLATE_WORDS = ["剧本一", "剧本二", "剧本三", "维度一", "维度二", "维度三",
                        "情况 A", "情况 B", "情况 C", "情况A", "情况B", "情况C"]
_LINT_REL_TIME = ["今晚", "今天", "明天", "明早", "昨天", "昨晚", "本周", "下周", "周末"]
# 冒号标签：任意位置出现都算（说人话：/我的看法：/我的判断：…）
_LINT_COLON_ANY_RE = re.compile(
    r"(?:我的看法|我的判断|我的观点|我的计划|我的结论|我的分析|说人话|一句话总结|一句话|"
    r"先说结论|划重点|总结|结论|注意|提醒|原因|答案|问题|建议|目标|看法|判断|核心|重点)\s*[：:]"
)
# 行首（含项目符号/编号之后）的短标签，如「• 阻力：」「▍空仓计划：」「一，关键位：」
_LINT_LINE_PREFIX_RE = re.compile(
    r"^(?:[•·●○▪▍▸\-*—→]+\s*|"
    r"(?:[0-9]{1,2}|[一二三四五六七八九十]+)\s*(?:[、)）]|\.\s+|[，,]\s*)|"
    r"\(?[0-9一二三四五六七八九十]{1,2}\)\s*|"
    r"[①②③④⑤⑥⑦⑧⑨⑩]\s*)"
)
_LINT_QA_RE = re.compile(
    r"(?m)^\s*(?:[•·\-*]\s*)?(?:(?:问|答)\s*[0-9一二三]?|(?:Q|A)\s*[0-9]?)\s*[：:]"
)
# 对读者喊话式的模板问句：句首「大家/你们/兄弟们…」+ 问号
_LINT_AUDIENCE_Q_RE = re.compile(
    r"(?:^|[。！？!?\n；;])\s*(?:大家|你们|兄弟们|各位)[^。！？!?\n]{0,40}?[？?]"
)


def _colon_label_in_line(line: str) -> str:
    """判断一行开头是否为「标签：」式小标题；时间(23:35)/长引导句/带数字的不算。"""
    s = line.lstrip()
    if re.match(r"^(?:https?://|www\.)", s):
        return ""
    while True:
        m = _LINT_LINE_PREFIX_RE.match(s)
        if not m or not m.group(0):
            break
        s = s[m.end():].lstrip()
    m = re.match(r"^([^：:\n]{1,8})\s*[：:]", s)
    if not m:
        return ""
    lab = m.group(1).strip()
    if not lab or re.search(r"\d", lab) or re.fullmatch(r"[QqAa]\d?", lab):
        return ""
    if re.search(r"[，,。！？!?；;、]", lab):
        return ""
    return lab + "："


def lint_text(text: str) -> dict:
    """草稿的发布前只读检查；返回 errors / warnings / infos / stats。"""
    text = (text or "").strip()
    errors: list = []
    warnings: list = []
    infos: list = []
    n = _js_len(text)
    if not text:
        errors.append("正文为空")
    if n > POST_MAX_CHARS:
        errors.append(f"正文过长：{n} 字（上限 {POST_MAX_CHARS}，JS UTF-16 码元）")
    cash_tags = list(dict.fromkeys(re.findall(r"\$[A-Za-z][A-Za-z0-9]{1,11}", text)))
    if len(cash_tags) > MAX_CASH_TAGS:
        errors.append(f"币种标签过多：{len(cash_tags)} 个（最多 {MAX_CASH_TAGS}）：{', '.join(cash_tags)}")
    hash_tags = re.findall(r"#[^\s#]+", text)
    if len(hash_tags) > MAX_TOPIC_TAGS:
        errors.append(f"话题标签过多：{len(hash_tags)} 个（前端只允许 {MAX_TOPIC_TAGS} 个）：{', '.join(hash_tags)}")
    if "不构成投资建议" not in text or "盈亏自负" not in text:
        errors.append("缺少风险提示句：需含「不构成投资建议」和「盈亏自负」")
    ending = "空"
    if text:
        last = text[-1]
        if last in "?？":
            ending = "问号"
            warnings.append("结尾是问句：最近 2 条问过就先不问（查 published.md 结尾类型）；想问就留，不想问自然收住")
        elif last == "。":
            ending = "句号"
        else:
            ending = f"字符 {last!r}"
    questions = text.count("?") + text.count("？")
    for w in _LINT_REDLINE_ERROR:
        if w in text:
            errors.append(f"红线词：{w}")
    for w in _LINT_REDLINE_WARN:
        if w in text:
            warnings.append(f"疑似红线词：{w}（诱导互动/引流/荐单类）")
    # 模板化 / 框架化写法（2026-12-23 全项目清理：硬性报错）
    colon_labels = []
    for line in text.splitlines():
        lab = _colon_label_in_line(line)
        if lab:
            colon_labels.append(lab)
    for m in _LINT_COLON_ANY_RE.finditer(text):
        colon_labels.append(m.group(0))
    if colon_labels:
        uniq = list(dict.fromkeys(colon_labels))
        errors.append("冒号标签/冒号小标题：" + "、".join(uniq[:5]) +
                      "（行首/项目符号/编号后的「xx：」也算；改成自然口语过渡，如「我觉得…」「说白了…」，禁用 xx：式标签）")
    if _LINT_QA_RE.search(text) or any(w in text for w in ("三问三答", "自问自答", "一问一答")):
        errors.append("问答体/自问自答（问：…答：… / Q：…A：… / 三问三答）：改成自然叙述，禁用问答体")
    if _LINT_AUDIENCE_Q_RE.search(text):
        errors.append("模板化喊话问句（大家/你们…？）：别再用「大家觉得…还是…？」「你们觉得…吗？」这类固定句式；"
                      "想提问就针对本条具体问、换着问法，最近 2 条问过就先不问，不想问自然收住")
    for w in _LINT_TEMPLATE_WORDS:
        if w in text:
            warnings.append(f"框架式标签：{w}（论文式分点/编号，改成自然叙述）")
    if "@" in text:
        warnings.append(f"含 @ ×{text.count('@')}：不 @ 无关账号；只有活动说明明确要求才 @")
    urls = re.findall(r"https?://\S+", text)
    if urls:
        warnings.append(f"含链接 {len(urls)} 个：帖子不写站外链接")
    addrs = re.findall(r"0x[0-9a-fA-F]{20,}", text)
    if addrs:
        warnings.append(f"疑似钱包/合约地址 {len(addrs)} 个：打码，不写去链上查")
    for w in _LINT_AIFLAVOR:
        if w in text:
            warnings.append(f"AI 味/套话词：{w}")
    dash_n = text.count("——")
    if dash_n >= 4:
        warnings.append(f"破折号（——）×{dash_n}：偏多，读起来像 AI 腔；换成逗号或句号")
    if "▍" in text:
        infos.append("含 ▍：A2 可用；别叠加「剧本一」式标签/等长对称段")
    rel_hits = [w for w in _LINT_REL_TIME if w in text]
    if rel_hits:
        infos.append("含相对时间词：" + "、".join(rel_hits) + "（鼓励多用、更像真人；发布当天有效，跨天/改期核对指错的词）")
    wo = text.count("我")
    if text and wo == 0:
        warnings.append("全文没有「我」：加第一人称的判断/计划")
    elif re.search(r"我(?:觉得|看|判断|认为|计划|不追|不接|空仓|等)", text):
        infos.append("含第一人称观点/计划（我…）")
    if "空仓" in text:
        infos.append("含「空仓」字样（可选；写了要带止损）")
    stats = {
        "chars": n,
        "cash_tags": cash_tags,
        "cash_count": len(cash_tags),
        "hash_tags": hash_tags,
        "hash_count": len(hash_tags),
        "questions": questions,
        "ending": ending,
        "wo": wo,
    }
    return {"errors": errors, "warnings": warnings, "infos": infos, "stats": stats}


def cmd_lint(args: argparse.Namespace) -> int:
    try:
        text = open(args.text_file, encoding="utf-8").read().strip()
    except OSError as e:
        _out(f"读取草稿失败：{e}")
        return 2
    res = lint_text(text)
    st = res["stats"]
    _out(f"== lint: {args.text_file} ==")
    _out(f"字数 {st['chars']}（≤{POST_MAX_CHARS} JS UTF-16）；$币种 {st['cash_count']} 个 {st['cash_tags']}；"
         f"#话题 {st['hash_count']} 个 {st['hash_tags']}；问号 {st['questions']} 个；『我』{st['wo']} 次；结尾 {st['ending']}")
    for x in res["errors"]:
        _out("  [错误] " + x)
    for x in res["warnings"]:
        _out("  [提醒] " + x)
    for x in res["infos"]:
        _out("  [提示] " + x)
    if res["errors"]:
        _out("结论：有错误（先改再 dry-run）")
        return 1
    if res["warnings"]:
        _out("结论：无错误，有提醒（逐条确认）")
        return 0
    _out("结论：通过")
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


def _publish_content_id(r: dict) -> str:
    d = r.get("data")
    if isinstance(d, dict):
        for k in ("contentId", "id", "contentID"):
            if d.get(k):
                return str(d[k])
    return ""


def _print_publish_footer(r: dict, payload: dict) -> None:
    cid = _publish_content_id(r)
    if cid:
        _out(f"contentId={cid}")
        _out(f"链接={api.post_url(cid)}")
    _out(f"publishId={payload.get('publishId')}（失败/超时重试时复用 --publish-id；先 timeline/detail 确认没有发出）")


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


SELF_AUTHOR_ID = "913845612310216704"
ALLOWED_PLUGIN_TYPES = {"futures", "spot", "bots", "chart", "prediction", "sfp", "option", "events", "KLine"}


def _min_interval_minutes() -> int:
    """读取 publishPermission.minTimeInterval（读不到时退回 15 分钟）。"""
    try:
        st = bridge.orbit_account_state()
        v = st.get("minTimeInterval")
        if v not in (None, ""):
            iv = int(v)
            if iv > 0:
                return iv
    except Exception:  # noqa: BLE001
        pass
    return MIN_SCHEDULE_MINUTES


def _check_last_post_interval(scheduled_at_ms: int, min_minutes: int) -> Optional[str]:
    """定时时间距上一条已发帖是否 ≥ min_minutes（网络失败时放行，返回 None）。"""
    try:
        d = api.user_timeline(SELF_AUTHOR_ID)
        rows = d.get("contentDataList") or d.get("contentList") or []
        latest = 0
        for r in rows:
            try:
                v = int(r.get("publishTime") or 0)
                if v > latest:
                    latest = v
            except Exception:  # noqa: BLE001
                continue
        if latest and scheduled_at_ms < latest + min_minutes * 60 * 1000:
            return (f"距上一条发布不足 {min_minutes} 分钟（上一条 {_fmt_time(latest)}；定时 {_fmt_time(scheduled_at_ms)}）")
    except Exception:  # noqa: BLE001
        return None
    return None


def _validate_schedule(scheduled_at_ms: int, min_minutes: int = MIN_SCHEDULE_MINUTES) -> Optional[str]:
    """定时发布时间校验（前端：≥ now + minTimeInterval 分钟，且 ≤ now + 1 年 - 1 天）。"""
    now = int(time.time() * 1000)
    if scheduled_at_ms < now + min_minutes * 60 * 1000:
        return f"定时时间太近：至少要在当前时间 {min_minutes} 分钟之后"
    if scheduled_at_ms > now + 364 * 24 * 3600 * 1000:
        return "定时时间超过上限（最多 1 年 - 1 天）"
    return None


def _validate_plugin_list(plugin_list: Any) -> tuple:
    """校验 --plugin-file 内容；返回 (errors, warnings)。"""
    errors: list = []
    warnings: list = []
    if not isinstance(plugin_list, list) or len(plugin_list) != 1:
        errors.append("plugin 文件必须是恰好 1 个元素的 JSON 数组（短帖前端限 1 个插件）")
        return errors, warnings
    p = plugin_list[0]
    if not isinstance(p, dict):
        errors.append("plugin 元素必须是对象")
        return errors, warnings
    t = p.get("type")
    if t not in ALLOWED_PLUGIN_TYPES:
        errors.append(f"plugin type={t!r} 不在可用类型里：{sorted(ALLOWED_PLUGIN_TYPES)}")
        return errors, warnings
    if t != "prediction":
        return errors, warnings
    md = p.get("metaData")
    info = None
    if isinstance(md, str):
        try:
            info = json.loads(md)
        except Exception as e:  # noqa: BLE001
            errors.append(f"prediction.metaData 不是合法 JSON 字符串：{e}")
    elif isinstance(md, dict):
        info = md
    else:
        errors.append("prediction.metaData 缺失（应为 JSON 字符串）")
    if not isinstance(info, dict):
        if errors:
            return errors, warnings
        errors.append("prediction.metaData 解析后不是对象")
        return errors, warnings
    ev = info.get("eventInfo") or {}
    if not isinstance(ev, dict):
        errors.append("prediction 缺少 eventInfo")
        return errors, warnings
    st = ev.get("cardStatus")
    if st != "active":
        errors.append(f"预测事件 cardStatus={st!r}，不是 active，不能挂")
    now = int(time.time() * 1000)
    te = ev.get("tradingEndTime")
    te_i = None
    try:
        te_i = int(te)
        remain_h = (te_i - now) / 3600000.0
        if remain_h < 6:
            errors.append(f"预测事件距 tradingEndTime 仅 {remain_h:.1f} 小时（<6 小时或已结束），不能挂")
    except Exception:  # noqa: BLE001
        errors.append("prediction 缺少合法 tradingEndTime（毫秒）")
    eid = str(ev.get("eventId") or "")
    dl = str(p.get("deepLink") or "")
    if not eid:
        errors.append("prediction 缺少 eventInfo.eventId")
    elif dl and f"eventId={eid}" not in dl:
        errors.append("deepLink 里的 eventId 与 eventInfo.eventId 不一致")
    pd = info.get("pluginDateTime")
    try:
        age_min = (now - int(pd)) / 60000.0
        if age_min > 60:
            warnings.append(f"pluginDateTime 距现在 {age_min:.0f} 分钟，发布前建议重抓 metaData 刷新概率与 pluginDateTime")
    except Exception:  # noqa: BLE001
        warnings.append("prediction 缺少 pluginDateTime（建议刷新为当前毫秒）")
    warnings.append(f"预测卡：eventId={eid} eventTitle={ev.get('eventTitle')!r} cardStatus={st} tradingEndTime={_fmt_time(te_i)}")
    return errors, warnings


def _check_can_post() -> tuple:
    """OrbitGuard 门禁（发帖/长文真实发布前调用）；返回 (ok, message)。"""
    try:
        st = bridge.orbit_account_state()
    except Exception as e:  # noqa: BLE001
        return False, f"读取发帖门禁失败：{e}"
    if not st.get("ok"):
        return False, "读取发帖门禁失败（orbit_account_state not ok）"
    if not st.get("canPost"):
        return False, f"发帖门禁未通过：blockReason={st.get('blockReason')}"
    return True, ""


def _append_publish_ledger(entry: dict) -> None:
    """把发布尝试/结果追加到 _research/style/publish_attempts.jsonl（不含任何凭据）。"""
    try:
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        path = os.path.join(root, "_research", "style", "publish_attempts.jsonl")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        rec = {"ts": _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
        rec.update(entry)
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001
        pass


def cmd_post(args: argparse.Namespace) -> int:
    content = args.text
    if args.text_file:
        try:
            content = open(args.text_file, encoding="utf-8").read().strip()
        except OSError as e:
            _out(f"读取 --text-file 失败：{e}")
            return 2
    if not content:
        _out("内容为空：用 --text 或 --text-file 提供正文")
        return 2

    errs = _validate_post_inputs(content, cash_tag_coins=args.cash_tag, topic_titles=args.topic)
    if args.image and len(args.image) > POST_MAX_IMAGES:
        errs.append(f"图片过多：{len(args.image)} 张（短帖最多 {POST_MAX_IMAGES} 张）")
    scheduled_at_ms = None
    if args.schedule:
        scheduled_at_ms = parse_schedule(args.schedule)
        min_interval = _min_interval_minutes()
        e = _validate_schedule(scheduled_at_ms, min_interval)
        if e:
            errs.append(e)
        e = _check_last_post_interval(scheduled_at_ms, min_interval)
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
    if unresolved and not args.dry_run:
        _out("错误：有话题没解析到 activityKey，非 dry-run 拒绝发布（请用 --topic-id 显式指定，或去掉 --topic）。")
        return 2

    # 可选插件卡（pluginList）：--plugin-file 指向 JSON 列表文件，如预测卡 [{type:"prediction", createTime, metaData, ...}]
    plugin_list = None
    if getattr(args, "plugin_file", None):
        try:
            plugin_list = json.loads(open(args.plugin_file, encoding="utf-8").read())
        except Exception as e:  # noqa: BLE001
            _out(f"参数错误：读取 --plugin-file 失败：{e}")
            return 2
        perrs, pwarns = _validate_plugin_list(plugin_list)
        for w in pwarns:
            _out("提醒：" + w)
        if perrs:
            for e in perrs:
                _out("参数错误：" + e)
            return 2

    def _dry_image_list() -> list:
        return [{"url": f"<dry-run:{os.path.basename(p)}>", "width": "0", "height": "0", "fileSize": "0"}
                for p in args.image or []]

    def _build_post(image_list: list) -> dict:
        return build_post_payload(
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
            publish_id=getattr(args, "publish_id", None),
            group=args.group,
        )

    if args.dry_run:
        payload = _build_post(_dry_image_list())
        _out("== /priapi/v5/content/ugc/publish 请求体 ==")
        _out(_json(payload))
        _out("(dry-run：未发送)")
        return 0

    # 真实发布：先登录、门禁、确认，再上传图片（避免未登录/取消时留下孤儿图）
    if not _require_login():
        return 2
    ok, msg = _check_can_post()
    if not ok:
        _out(msg)
        return 2
    if not _confirm(f"确认发布这条帖子？（将上传 {len(args.image or [])} 张图片并发布）", args.yes):
        return 2

    image_list = [upload_image(p) for p in args.image or []]
    payload = _build_post(image_list)
    _out("== /priapi/v5/content/ugc/publish 请求体 ==")
    _out(_json(payload))
    _append_publish_ledger({
        "event": "attempt", "kind": "post", "publishId": payload.get("publishId"),
        "contentId": args.content_id, "scheduledAt": scheduled_at_ms, "chars": _js_len(content),
        "images": len(image_list),
    })
    r = bridge.publish_post(payload)
    _out("== 响应 ==")
    _out(_json(r))
    _print_publish_footer(r, payload)
    _append_publish_ledger({
        "event": "result", "kind": "post", "publishId": payload.get("publishId"),
        "ok": bool(r.get("ok")), "code": r.get("code"), "msg": r.get("msg"),
        "contentId": _publish_content_id(r) or None,
    })
    return 0 if r.get("ok") else 1


def cmd_article(args: argparse.Namespace) -> int:
    try:
        md = open(args.file, encoding="utf-8").read()
    except OSError as e:
        _out(f"读取 --file 失败：{e}")
        return 2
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
    scheduled_at_ms = None
    if args.schedule:
        scheduled_at_ms = parse_schedule(args.schedule)
        min_interval = _min_interval_minutes()
        e = _validate_schedule(scheduled_at_ms, min_interval)
        if e:
            _out("参数错误：" + e)
            return 2
        e = _check_last_post_interval(scheduled_at_ms, min_interval)
        if e:
            _out("参数错误：" + e)
            return 2

    def _build_article(cover_photo: Optional[dict]) -> dict:
        return build_article_payload(
            args.title.strip(), body,
            cover_photo=cover_photo,
            draft_id=args.draft_id,
            publish_id=getattr(args, "publish_id", None),
            scheduled_at_ms=scheduled_at_ms,
            content_id=args.content_id,
        )

    if args.dry_run:
        cover = ({"url": f"<dry-run:{os.path.basename(args.cover_file)}>", "width": "0", "height": "0", "fileSize": "0"}
                 if args.cover_file else None)
        payload = _build_article(cover)
        _out(f"== /priapi/v5/content/article/publish 请求体 ==（{n_blocks} 个 block，约 {n_chars} 字，{n_images} 张图）")
        _out(_json(payload)[:4000] + ("\n...(截断)" if len(_json(payload)) > 4000 else ""))
        _out("(dry-run：未发送)")
        return 0

    if not _require_login():
        return 2
    ok, msg = _check_can_post()
    if not ok:
        _out(msg)
        return 2
    if not _confirm("确认发布这篇文章？", args.yes):
        return 2

    cover = None
    if args.cover_file:
        img = upload_image(args.cover_file)
        cover = {"url": img["url"], "width": img["width"], "height": img["height"], "fileSize": img["fileSize"]}
    payload = _build_article(cover)
    _out(f"== /priapi/v5/content/article/publish 请求体 ==（{n_blocks} 个 block，约 {n_chars} 字，{n_images} 张图）")
    _out(_json(payload)[:4000] + ("\n...(截断)" if len(_json(payload)) > 4000 else ""))
    _append_publish_ledger({
        "event": "attempt", "kind": "article", "publishId": payload.get("publishId"),
        "contentId": args.content_id, "scheduledAt": scheduled_at_ms, "blocks": n_blocks, "chars": n_chars,
    })
    r = bridge.publish_article(payload)
    _out("== 响应 ==")
    _out(_json(r))
    _print_publish_footer(r, payload)
    _append_publish_ledger({
        "event": "result", "kind": "article", "publishId": payload.get("publishId"),
        "ok": bool(r.get("ok")), "code": r.get("code"), "msg": r.get("msg"),
        "contentId": _publish_content_id(r) or None,
    })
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
    sp.add_argument("--full", action="store_true", help="打印完整正文（默认截断 140 字）")
    sp.add_argument("--json", action="store_true", help="输出 JSON（含 reviewState/tagList/imageList/pluginInfo）")
    sp.set_defaults(func=cmd_timeline)

    sp = sub.add_parser("comments", help="只读：帖子评论列表（发后值守 / 发前看上一帖）")
    sp.add_argument("content_id")
    sp.add_argument("--size", type=int, default=20)
    sp.add_argument("--cursor", default=None)
    sp.add_argument("--json", action="store_true", help="输出 JSON（commentList 原样）")
    sp.set_defaults(func=cmd_comments)

    sp = sub.add_parser("lint", help="发布前只读检查（不联网）：字数/标签/风险句/红线词/AI 味词/相对时间词 等")
    sp.add_argument("--text-file", required=True, help="草稿文件路径（UTF-8）")
    sp.set_defaults(func=cmd_lint)

    sp = sub.add_parser("delete", help="删除自己的帖子（不可逆；需 --yes）")
    sp.add_argument("content_id")
    sp.add_argument("--yes", action="store_true", help="跳过交互确认直接提交")
    sp.set_defaults(func=cmd_delete)

    sp = sub.add_parser("comment", help="评论 / 回复帖子（需 --yes）")
    sp.add_argument("content_id")
    sp.add_argument("--text", required=True, help="评论内容")
    sp.add_argument("--reply-to", default=None, help="回复某条评论时传对方 commentId（replayTo）")
    sp.add_argument("--yes", action="store_true", help="跳过交互确认直接提交")
    sp.set_defaults(func=cmd_comment)

    sp = sub.add_parser("comment-del", help="删除评论（帖主/本人；需 --yes）")
    sp.add_argument("--content-id", required=True)
    sp.add_argument("--comment-id", required=True)
    sp.add_argument("--yes", action="store_true", help="跳过交互确认直接提交")
    sp.set_defaults(func=cmd_comment_del)

    sp = sub.add_parser("scheduled", help="只读：定时帖列表")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_scheduled)

    sp = sub.add_parser("unschedule", help="取消定时帖（需 --yes）")
    sp.add_argument("content_id", nargs="+", help="要取消的定时帖 contentId（一个或多个）")
    sp.add_argument("--yes", action="store_true", help="跳过交互确认直接提交")
    sp.set_defaults(func=cmd_unschedule)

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
    sp.add_argument("--publish-id", help="发布幂等 id（UUID；失败/超时重试时复用同一个，避免重复发）")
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
    sp.add_argument("--publish-id", help="发布幂等 id（UUID；失败/超时重试时复用同一个，避免重复发）")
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
    except (ValueError, OSError) as e:
        _out(f"参数或文件错误：{e}")
        return 2
    except KeyboardInterrupt:
        _out("已中断")
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
