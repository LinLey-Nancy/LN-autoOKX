#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""监听 2026-12-21 发帖计划：每成功发布一篇，立刻给用户微信发「图片 + 一句短文字」通知。

通知内容：本次发帖结果（篇号/时间/类型/话题/配图/预测卡/状态/contentId）
        + 上一篇流量（viewCount / likeCount / commentNum / quoteCount）。

数据来源：
- _research/style/publish_attempts.jsonl（orbit post 每次发布自动追加 result 行）
- python -m orbit detail <contentId>（审核状态 / 浏览 / 赞 / 评 / 引用）

通知顺序按成功发布的条数对应 drafts/2026-12-21-plan.md 的第 1..8 篇；
第 1 篇的「上一篇」是 12-20 第 11 篇（95955871325856，21:41 时间线复盘）。
发满 8 篇或过了 2026-12-22 00:30 自动退出；已通知的 contentId 记在
post_notify21_state.json（重启不重复发）。发送失败下轮重试。

用法（在 D:/Project/okx 下）：
    python _research/tmp/post_notify_watch_1221.py            # 常驻轮询
    python _research/tmp/post_notify_watch_1221.py --check    # 只打印计划与当前状态
"""
from __future__ import annotations

import datetime
import json
import os
import subprocess
import sys
import time

ROOT = os.environ.get("OKX_ROOT", r"D:\Project\okx")
TMP = os.path.join(ROOT, "_research", "tmp")
NOTIFY_DIR = os.path.join(TMP, "notify21")
LEDGER = os.path.join(ROOT, "_research", "style", "publish_attempts.jsonl")
STATE = os.path.join(TMP, "post_notify21_state.json")
LOG = os.path.join(TMP, "post_notify21.log")
SKILL = r"C:\Users\NANCY.LINLEY\.claude\skills\wechat-send\scripts"
MAKE_IMAGE = os.path.join(SKILL, "make_text_image.py")
SEND_IMAGE = os.path.join(SKILL, "wechat_send_image.py")
SEND_TEXT = os.path.join(SKILL, "wechat_send.py")
POST_URL = "https://www.okx.com/zh-hans/orbit/post/{content_id}"
DEADLINE = datetime.datetime(2026, 12, 22, 0, 30)
SINCE_DEFAULT = "2026-12-21 08:00:00"
POLL_SECONDS = 15

# 12-21 计划（发帖顺序 = 成功发布的先后；与 drafts/2026-12-21-plan.md 一致）
PLAN = [
    {"n": 1, "time": "08:47", "type": "A1 关键位速评（盘面）", "topic": "#BTCETHOptionsExpiry",
     "imgs": 0, "card": "ETH 预测卡（以太坊在12月会触及哪些价格？↑$1,600 等）",
     "desc": "昨晚 47,445→45,880 过山车后的周一早盘；关键位 47,445 / 45,880 / 4h MA60 46,241；空仓等 45,880 站稳，止损 45,400"},
    {"n": 2, "time": "10:29", "type": "误区纠错（知识）", "topic": "#SECAllows3xBTCETHETFs",
     "imgs": 2, "card": "无", "desc": "SEC 放行 GraniteShares 3 倍做多 BTC/ETH 期货 ETF ≠ 现货资金"},
    {"n": 3, "time": "12:56", "type": "数据解读 / 资金面", "topic": "#ETHUp10%ETFsFade",
     "imgs": 0, "card": "无", "desc": "费率 / 持仓量 / 量能 + 上周 BTC ETF 净流出 9.02 亿、ETH 净流入 4,770 万"},
    {"n": 4, "time": "15:24", "type": "数字故事 / 事件算账（矿工）", "topic": "#BTCMinersPivotToAI",
     "imgs": 2, "card": "无", "desc": "矿工每 PH/s 日收入约 21 美元历史低点；CleanSpark 卖 7,442 BTC；德州新电网费"},
    {"n": 5, "time": "17:13", "type": "宏观联动 / 跨市场（小摩砍标普目标）", "topic": "#JPMorganCutsSP500Target",
     "imgs": 0, "card": "无", "desc": "摩根大通下调 2027 年底标普 500 目标 8,200→7,700、EPS 430→415"},
    {"n": 6, "time": "19:05", "type": "事件解读 C（SEC 股票上链）", "topic": "#TokenizedStocks",
     "imgs": 0, "card": "无", "desc": "SEC 不采取行动函 + Bullish/Equiniti 数字股票桥 2027 年初上线"},
    {"n": 7, "time": "20:38", "type": "人物观点 / 热点评论（Saylor 圣诞橙点）", "topic": "#StrategySTRCOverissuance",
     "imgs": 2, "card": "无", "desc": "Saylor 「An orange dot for Christmas」暗示第 8 周连买；853,500 BTC 均价 75,392；盯周一 8-K"},
    {"n": 8, "time": "21:55", "type": "情景推演「如果是我」", "topic": "#GlobalRatePathsDiverge",
     "imgs": 0, "card": "无", "desc": "多单 / 空仓 / ETH 多单分别怎么做；日元和期权两件事"},
]
PREV_DEFAULT = {"content_id": "95955871325856", "label": "12-20 第 11 篇 · 21:41 时间线复盘"}


def log(msg: str) -> None:
    line = f"{datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')} {msg}"
    try:
        os.makedirs(TMP, exist_ok=True)
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass
    print(line, flush=True)


def load_state() -> dict:
    if os.path.exists(STATE):
        try:
            with open(STATE, encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            pass
    return {"since": SINCE_DEFAULT, "notified": [], "last_content_id": None, "sent_at": []}


def save_state(state: dict) -> None:
    os.makedirs(TMP, exist_ok=True)
    tmp = STATE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STATE)


def read_results(since: str) -> list:
    results = []
    if not os.path.exists(LEDGER):
        return results
    with open(LEDGER, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if rec.get("event") != "result" or not rec.get("ok") or not rec.get("contentId"):
                continue
            if (rec.get("ts") or "") >= since:
                results.append(rec)
    return results


def orbit_detail(content_id: str) -> dict:
    """调 python -m orbit detail 并解析 JSON。"""
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    p = subprocess.run(
        [sys.executable, "-m", "orbit", "detail", str(content_id)],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        cwd=ROOT, env=env, timeout=120,
    )
    out = (p.stdout or "").strip()
    try:
        return json.loads(out)
    except ValueError:
        return {"_error": (out or p.stderr or "")[:300]}


def detail_with_retry(content_id: str, tries: int = 6, wait: int = 5) -> dict:
    """刚发完 reviewState 可能还是 1（审核中），短轮询等它变 2；拿不到也返回最后一次。"""
    d = {}
    for i in range(tries):
        d = orbit_detail(content_id)
        if d.get("reviewState") == 2 or d.get("_error"):
            if d.get("reviewState") == 2:
                return d
        if i == tries - 1:
            return d
        time.sleep(wait)
    return d


def traffic_line(d: dict) -> str:
    if d.get("_error"):
        return "（读取失败：" + str(d.get("_error"))[:80] + "）"
    return (f"浏览 {d.get('viewCount', '—')} ｜ 赞 {d.get('likeCount', '—')} ｜ "
            f"评论 {d.get('commentNum', '—')} ｜ 引用 {d.get('quoteCount', '—')}")


def _run(cmd: list, timeout: int = 120) -> tuple:
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=timeout)
    except Exception as e:  # noqa: BLE001
        return False, str(e)
    out = ((p.stdout or "") + (p.stderr or "")).strip()
    ok = p.returncode == 0 and ('"ok": true' in out.replace(" ", "") or '"ok":true' in out.replace(" ", ""))
    return ok, out[-500:]


def render_notice(post: dict, new_detail: dict, prev_label: str, prev_detail: dict,
                  cid: str, now_str: str) -> str:
    rs = new_detail.get("reviewStateText") or (
        "审核中" if new_detail.get("reviewState") == 1 else
        "已通过" if new_detail.get("reviewState") == 2 else
        "被拒绝" if new_detail.get("reviewState") == 3 else "—")
    imgs = f"{post['imgs']} 张" if post["imgs"] else "无"
    lines = [
        "## 本次发帖",
        f"- 第 {post['n']}/8 篇 · 12-21 {post['time']} 计划时间",
        f"- 类型：{post['type']}",
        f"- 内容：{post['desc']}",
        f"- 话题：{post['topic']}",
        f"- 配图：{imgs} ｜ 预测卡：{post['card']}",
        f"- 状态：成功（reviewState={new_detail.get('reviewState', '—')} {rs}）",
        f"- contentId：{cid}",
        "",
        f"## 上一篇流量（{prev_label}）",
        "- " + traffic_line(prev_detail) + f"（截至 {now_str}）",
    ]
    return "\n".join(lines) + "\n"


def notify(post: dict, cid: str, state: dict) -> bool:
    now_str = datetime.datetime.now().strftime("%m-%d %H:%M")
    new_detail = detail_with_retry(cid)
    if state.get("last_content_id"):
        prev_cid = state["last_content_id"]
        prev_label = state.get("last_label") or f"第 {post['n'] - 1} 篇"
    else:
        prev_cid = PREV_DEFAULT["content_id"]
        prev_label = PREV_DEFAULT["label"]
    prev_detail = detail_with_retry(prev_cid, tries=2, wait=2)

    os.makedirs(NOTIFY_DIR, exist_ok=True)
    body = render_notice(post, new_detail, prev_label, prev_detail, cid, now_str)
    txt_path = os.path.join(NOTIFY_DIR, f"post{post['n']}.txt")
    png_path = os.path.join(NOTIFY_DIR, f"post{post['n']}.png")
    with open(txt_path, "w", encoding="utf-8") as f:
        f.write(body)

    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    r = subprocess.run([sys.executable, MAKE_IMAGE, "--out", png_path,
                        "--title", f"OKX 星球 12-21 第 {post['n']}/8 篇 已发布",
                        "--body-file", txt_path],
                       capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120, env=env)
    if r.returncode != 0 or not os.path.exists(png_path):
        log(f"渲染图片失败 n={post['n']} rc={r.returncode} {(r.stderr or '')[:200]}")
        return False

    ok_img, out_img = _run([sys.executable, SEND_IMAGE, png_path], timeout=180)
    if not ok_img:
        log(f"SEND fail(image) n={post['n']} detail={out_img}")
        return False

    short = (f"12-21 第{post['n']}/8篇 已发布（{post['time']} {post['type']}）contentId={cid}；"
             f"上一篇 {prev_label}：{traffic_line(prev_detail)}；{POST_URL.format(content_id=cid)}")
    ok_txt, out_txt = _run([sys.executable, SEND_TEXT, short], timeout=90)
    if not ok_txt:
        log(f"SEND fail(text) n={post['n']} detail={out_txt}")
        return False

    state["notified"].append(cid)
    state["last_content_id"] = cid
    state["last_label"] = f"12-21 第 {post['n']} 篇 · {post['time']} {post['type']}"
    state["sent_at"].append({"n": post["n"], "contentId": cid, "at": now_str})
    save_state(state)
    log(f"SENT ok n={post['n']} time={post['time']} contentId={cid} prev={prev_cid}")
    return True


def main() -> int:
    if "--check" in sys.argv:
        state = load_state()
        print("计划：")
        for p in PLAN:
            print(f"  {p['n']} {p['time']} {p['type']} | {p['topic']} | 图 {p['imgs']} | 卡 {p['card']}")
        print("状态：", json.dumps({k: state.get(k) for k in ("since", "notified", "last_content_id")}, ensure_ascii=False))
        print("ledger 里 since 之后的成功结果：", [r.get("contentId") for r in read_results(state["since"])])
        return 0

    state = load_state()
    save_state(state)
    log(f"watcher 启动：计划 {len(PLAN)} 篇，since={state['since']}，已通知 {len(state['notified'])} 篇")
    while True:
        if datetime.datetime.now() > DEADLINE:
            log("超过截止时间 00:30，退出")
            return 0
        results = read_results(state["since"])
        for rec in results:
            cid = str(rec.get("contentId"))
            if cid in state["notified"]:
                continue
            idx = len(state["notified"])
            if idx >= len(PLAN):
                break
            post = PLAN[idx]
            if notify(post, cid, state):
                if len(state["notified"]) >= len(PLAN):
                    log(f"全部 {len(PLAN)} 篇已通知，退出")
                    return 0
            else:
                break
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    sys.exit(main())
