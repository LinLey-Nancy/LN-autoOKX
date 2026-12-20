#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""渲染 2026-12-21 发帖计划表图片（微信确认用）。

用法：python _research/tmp/make_plan_table_1221.py [--out <png>]
输出默认：_research/tmp/2026-12-21-plan-table.png
"""
from __future__ import annotations

import argparse
import os
import re
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

FONT_B = "C:/Windows/Fonts/msyhbd.ttc"
FONT_R = "C:/Windows/Fonts/msyh.ttc"
TOKEN_RE = re.compile(r"[A-Za-z0-9$#%.,:+/~\-]+|.", re.S)

HEADERS = ["时间", "草稿", "类型", "栏目", "首句（30 字内钩子）", "话题（id · 累计）", "配图", "预测卡"]
WIDTHS = [88, 190, 160, 166, 324, 256, 72, 146]
ROWS = [
    ["08:47", "01-btc-a1.md", "A1 关键位速评（盘面）", "【LinLey 风控笔记】",
     "昨晚冲高 47,445 又砸回 45,880，多空都被扫了一遍。",
     "#BTCETHOptionsExpiry\n95895033571776 · 第 2 篇·满", "无", "加：ETH 卡\n↑$1,600 等"],
    ["10:29", "02-3x-etf.md", "误区纠错（知识）", "【LinLey 风控笔记】",
     "SEC 放行了 3 倍做多 BTC、ETH 的期货 ETF，先别急着喊大资金进场。",
     "#SECAllows3xBTCETHETFs\n95607551828576 · 第 1 篇", "2 张", "无"],
    ["12:56", "03-data.md", "数据解读 / 资金面", "【LinLey 风控笔记】",
     "昨晚那根 900 美元的过山车，把杠杆洗掉了不少。",
     "#ETHUp10%ETFsFade\n95718349137792 · 第 2 篇·满", "无", "无"],
    ["15:24", "04-miners.md", "数字故事 / 事件算账（矿工）", "【LinLey 风控笔记】",
     "矿工每 PH/s 一天只赚 21 美元了，有人开始卖币去搞 AI。",
     "#BTCMinersPivotToAI\n95689120057952 · 第 1 篇", "2 张", "无"],
    ["17:13", "05-macro-jpm.md", "宏观联动 / 跨市场（小摩砍标普目标）", "【LinLey 风控笔记】",
     "摩根大通把标普 500 目标砍到 7,700，风险资产的撑腰又少了一根。",
     "#JPMorganCutsSP500Target\n95534340038528 · 第 1 篇", "无", "无"],
    ["19:05", "06-tokenized.md", "事件解读（SEC 股票上链）", "【LinLey 风控笔记】",
     "SEC 给股票上链松了口，这事离 BTC 的关键位还远，但值得记一笔。",
     "#TokenizedStocks\n95873332183488 · 第 1 篇", "无", "无"],
    ["20:38", "07-saylor.md", "人物观点 / 热点评论（Saylor 圣诞橙点）", "【LinLey 风控笔记】",
     "Saylor 发了张圣诞橙点图，暗示周一还要接着买。",
     "#StrategySTRCOverissuance\n95534339774336 · 第 2 篇·满", "2 张", "无"],
    ["21:55", "08-scenario.md", "情景推演「如果是我」", "【LinLey 风控笔记】",
     "如果今晚手里有单，我会先看两件事，日元和期权。",
     "#GlobalRatePathsDiverge\n95697051839360 · 第 2 篇·满", "无", "无"],
]

TITLE = "12-21（周一）发帖计划 · 8 篇（待确认）"
SUBTITLE = "08:47 开始 → 21:55 结束 ｜ 间隔 1h17m–2h28m 不规则、不整点 ｜ 全程平均约 1h53m/篇"
FOOTNOTES = [
    "注：① 草稿路径前缀 drafts/2026-12-21-；每条首行固定「【LinLey 风控笔记】」，不用冒号标签、不用问答体；每条 ≥1 个新数据/新事实 + 1 个可回答的问题。",
    "② 配图写在「2 张」的 = CoinGecko 行情图 + 新闻/数据页（有图：#2 #4 #7，其余无图）；预测卡只在 #1：ETH 事件 18490243609369344「以太坊在12月会触及哪些价格？」（active，到点刷新）。",
    "③ 结尾轮换：陈、陈、问、陈、陈、问、陈、陈（问号收尾只在 #3 #6，其余问句在正文中间）。话题均在星球榜核对、非 123/157；满 = 本账号累计第 2 篇。",
    "④ 每篇到点重拉行情更新数字 → lint + dry-run → 发布；发完一篇自动微信通知（图片 + 上一篇流量）。遇重大变故先微信问你，未回复不擅自决定。",
]


def font(path: str, size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(path, size)


def wrap(draw: ImageDraw.ImageDraw, text: str, fnt: ImageFont.FreeTypeFont, width: int) -> list:
    lines = []
    for seg in text.split("\n"):
        cur = ""
        for tok in TOKEN_RE.findall(seg):
            if draw.textlength(cur + tok, font=fnt) <= width or not cur:
                cur += tok
            else:
                lines.append(cur)
                cur = tok
        lines.append(cur)
    return lines


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(Path(__file__).resolve().parent / "2026-12-21-plan-table.png"))
    args = ap.parse_args()

    pad = 40
    cell_pad = 10
    f_title = font(FONT_B, 34)
    f_sub = font(FONT_R, 20)
    f_head = font(FONT_B, 21)
    f_body = font(FONT_R, 19)
    f_small = font(FONT_R, 16)
    f_topic = font(FONT_R, 17)
    f_draft = font(FONT_R, 17)
    f_col = font(FONT_R, 14)
    col_fonts = [f_head, f_draft, f_body, f_col, f_body, f_topic, f_body, f_body]
    lh = 27

    table_w = sum(WIDTHS)
    W = table_w + pad * 2

    tmp = Image.new("RGB", (10, 10), "white")
    d = ImageDraw.Draw(tmp)

    # 预排版
    head_lines = [wrap(d, h, f_head, w - cell_pad * 2) for h, w in zip(HEADERS, WIDTHS)]
    row_lines = []
    for r in ROWS:
        row_lines.append([wrap(d, c, col_fonts[i], w - cell_pad * 2) for i, (c, w) in enumerate(zip(r, WIDTHS))])
    foot_lines = [wrap(d, t, f_small, W - pad * 2) for t in FOOTNOTES]

    head_h = max(len(x) for x in head_lines) * lh + cell_pad * 2
    row_heights = [max(len(x) for x in row) * lh + cell_pad * 2 for row in row_lines]
    foot_h = sum(len(x) * 23 + 8 for x in foot_lines) + 18

    title_h = 48
    sub_h = 34
    H = pad + title_h + sub_h + 16 + head_h + sum(row_heights) + foot_h + pad

    img = Image.new("RGB", (W, H), "#ffffff")
    d = ImageDraw.Draw(img)
    d.rectangle([0, 0, W, 8], fill="#2563eb")

    y = pad
    d.text((pad, y), TITLE, font=f_title, fill="#111111")
    y += title_h
    d.text((pad, y), SUBTITLE, font=f_sub, fill="#4b5563")
    y += sub_h + 16

    x0 = pad
    # 表头
    d.rectangle([x0, y, x0 + table_w, y + head_h], fill="#1f2937")
    x = x0
    for i, w in enumerate(WIDTHS):
        yy = y + cell_pad
        for ln in head_lines[i]:
            d.text((x + cell_pad, yy), ln, font=f_head, fill="#ffffff")
            yy += lh
        x += w
    y += head_h

    # 数据行
    for ri, row in enumerate(row_lines):
        h = row_heights[ri]
        bg = "#f3f4f6" if ri % 2 == 0 else "#ffffff"
        d.rectangle([x0, y, x0 + table_w, y + h], fill=bg)
        x = x0
        for ci, w in enumerate(WIDTHS):
            yy = y + cell_pad
            fnt = col_fonts[ci]
            fill = "#111111"
            if ci == 7 and row[ci] and row[ci][0].startswith("加"):
                fill = "#b91c1c"
            for ln in row[ci]:
                d.text((x + cell_pad, yy), ln, font=fnt, fill=fill)
                yy += lh
            x += w
        y += h

    # 边框线
    x_top = pad
    y_table_top = y - sum(row_heights) - head_h
    d.rectangle([x0, y_table_top, x0 + table_w, y], outline="#9ca3af", width=2)
    yy = y_table_top + head_h
    for h in row_heights:
        d.line([x0, yy, x0 + table_w, yy], fill="#d1d5db", width=1)
        yy += h
    xx = x0
    for w in WIDTHS[:-1]:
        xx += w
        d.line([xx, y_table_top, xx, y], fill="#d1d5db", width=1)

    y += 18
    for lines in foot_lines:
        for ln in lines:
            d.text((pad, y), ln, font=f_small, fill="#4b5563")
            y += 23
        y += 8

    out = os.path.abspath(args.out)
    Path(out).parent.mkdir(parents=True, exist_ok=True)
    img.save(out)
    print(out, img.size)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
