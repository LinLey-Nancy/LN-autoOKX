#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""渲染 2026-12-22 发帖计划表图片（微信确认用）。

用法：python _research/tmp/make_plan_table_1222.py [--out <png>]
输出默认：_research/tmp/2026-12-22-plan-table.png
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

HEADERS = ["#", "时间", "草稿", "类型", "首句（30 字内钩子）", "话题（id · 累计）", "配图", "预测卡", "栏目"]
WIDTHS = [34, 58, 176, 150, 272, 212, 62, 140, 152]
ROWS = [
    ["1", "09:58", "01-oil-timeline.md", "时间线复盘（隔夜 + 盘面 + 伊朗/油）",
     "昨晚到今早，BTC 从 45,370 砸到 44,464。",
     "#OilRiskAfterAttacks\n95187265440512 · 第 1 篇", "无", "无", "【LinLey 风控笔记】"],
    ["2", "11:33", "02-strategy-8k.md", "事件算账（Strategy 8-K 跟进）",
     "买币只花掉融资额 10.8%，Strategy 还是护盘。",
     "#StrategyPlaybook\n59 · 第 1 篇", "2 张", "无", "—"],
    ["3", "13:24", "03-bitmine.md", "数字故事（Bitmine 5% ETH）",
     "Bitmine 买满 ETH 5%，浮亏 110 亿美元。",
     "#ETHDemandRecovery\n95990784966080 · 第 1 篇", "2 张", "无", "—"],
    ["4", "15:09", "04-us-stocks-yield.md", "宏观联动（美股四连涨 + 10Y 5%）",
     "美股四连涨，10 年期美债收益率也回到 5% 上方。",
     "#USStocksRally3Days\n95814205505984 · 第 1 篇", "无", "无", "—"],
    ["5", "16:52", "05-chip-bill.md", "事件解读 C（众议院芯片管制 331-0）",
     "331 票赞成、0 票反对，众议院通过 AI 芯片管制法案。",
     "#SenateAIChipControls\n95976231436736 · 第 1 篇", "无", "无", "—"],
    ["6", "18:47", "06-coinbase-ceo.md", "观点反驳 / 人物观点（Coinbase CEO）",
     "Coinbase CEO 说，大多数加密代币是噪音和投机。",
     "#NewTokenWatch\n92550135203584 · 第 1 篇", "2 张", "无", "—"],
    ["7", "20:20", "07-predictor-card.md", "数据解读 / 预测市场赔率",
     "BTC 年底摸到 55,000 的概率，市场只给 27%。",
     "#PredictorOfTheYear\n96028803660448 · 第 1 篇", "无", "加：BTC 卡\n55,000 27% 等", "【LinLey 风控笔记】"],
    ["8", "21:38", "08-rewind-2026.md", "年度复盘 / 数字故事",
     "BTC 年内跌 49%，从 96,898 到 43,042。",
     "#OKXRewind2026\n96018527147968 · 第 1 篇", "2 张", "无", "【LinLey 风控笔记】"],
]

TITLE = "12-22（周二）发帖计划 · 8 篇（待确认）"
SUBTITLE = "09:58 开始 → 21:38 结束 ｜ 间隔 1h18m–1h55m 不规则、不整点 ｜ 全程平均约 1h40m/篇"
FOOTNOTES = [
    "注：① 草稿前缀 drafts/2026-12-22-；栏目名只 #1 #7 #8 带（其余自然钩子开头）；无冒号标签小标题、无问答体；每条 ≥1 个新数据/新事实 + 1 个可回答的问题。",
    "② 配图「2 张」= CoinGecko 行情图 + 新闻/数据页（有图 #2 #3 #6 #8，其余无图）；预测卡只在 #7：BTC 事件 18456421365093568（active，2027-01-01 00:00 到期；到点刷新 plugin 文件）。",
    "③ 结尾轮换：问、陈、陈、问、陈、陈、问、陈（#1 #4 #7 问号收尾，其余问句在正文中间）；话题都在当前星球榜核对、非 123/157、本账号均第 1 篇。",
    "④ 每篇到点重拉行情、更新数字与相对时间词 → lint + dry-run → 发布；遇重大变故先微信问你，未回复不擅自决定。",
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
    ap.add_argument("--out", default=str(Path(__file__).resolve().parent / "2026-12-22-plan-table.png"))
    args = ap.parse_args()

    pad = 36
    cell_pad = 8
    f_title = font(FONT_B, 34)
    f_sub = font(FONT_R, 20)
    f_head = font(FONT_B, 19)
    f_body = font(FONT_R, 18)
    f_small = font(FONT_R, 16)
    f_topic = font(FONT_R, 16)
    f_draft = font(FONT_R, 16)
    f_col = font(FONT_R, 14)
    col_fonts = [f_head, f_head, f_draft, f_body, f_body, f_topic, f_body, f_body, f_col]
    lh = 25

    table_w = sum(WIDTHS)
    W = table_w + pad * 2

    tmp = Image.new("RGB", (10, 10), "white")
    d = ImageDraw.Draw(tmp)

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
    d.rectangle([x0, y, x0 + table_w, y + head_h], fill="#1f2937")
    x = x0
    for i, w in enumerate(WIDTHS):
        yy = y + cell_pad
        for ln in head_lines[i]:
            d.text((x + cell_pad, yy), ln, font=f_head, fill="#ffffff")
            yy += lh
        x += w
    y += head_h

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

    x0 = pad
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
