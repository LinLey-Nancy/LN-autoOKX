# -*- coding: utf-8 -*-
"""规则与近期上下文：规则单一真相 + 阶段化摘要 + 聚合 SQLite 近期帖子。

- 本模块是写作/合规规则的**单一真相**：风险提示句、引流/荐单红线词、常驻避开话题等
  常量与检测函数供 ``pipeline.py``、``publisher.py``、``capture.py``、``similarity.py``
  共用，避免多处口径漂移。
- :func:`load_writing_guidelines` 按阶段（plan / outline / draft / review / rewrite）
  返回精炼、稳定、无半句截断的规则摘要；仍会读取 docs/ 以兼容旧调用（sources / missing /
  degraded），任何文件缺失都不会抛错。
- :func:`get_recent_context` 汇总最近帖子（默认窗口 10 篇）、话题累计使用次数、最近
  结尾类型、格式家族、最近钩子，以及带过期判断的复盘结论 ``latest_digest_memo``。
"""

from __future__ import annotations

import re
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import db as dbmod
from .config import Config, get_tz, parse_datetime

# ---------------------------------------------------------------------------
# 共享常量（单一真相）
# ---------------------------------------------------------------------------

DISCLAIMER_STANDARD = "⚠️ 个人观点，不构成投资建议，盈亏自负。"
DISCLAIMER_NOTE_B = "⚠️ 以上为个人交易记录与感悟，不构成投资建议，盈亏自负。"
DISCLAIMER_VARIANTS: Tuple[str, ...] = (DISCLAIMER_STANDARD, DISCLAIMER_NOTE_B)
DISCLAIMER_CORE_PHRASES: Tuple[str, ...] = ("不构成投资建议", "盈亏自负")

# 常驻活动话题不是流量池，自动排期不主动挂（偶尔人工活动帖除外，gate 只给 warn）
AVOID_TOPIC_IDS = frozenset({"123", "157"})

# 统一话题累计计数窗口：排除 skipped/failed/candidate，其余计划之后的未失败状态都计入，
# 避免同批计划多条抢同一个话题、也避免 gate 看不到尚未 ready 的同话题帖子。
TOPIC_USAGE_STATUSES: Tuple[str, ...] = (
    "planned", "outlined", "drafted", "reviewed",
    "ready", "publishing", "published",
)

# 引流 / 诱导互动 / 违规词（gate 直接判 error；与 orbit.cli 的 warning 口径独立、只紧不松）
_OUTREACH_EXACT_TERMS: Tuple[str, ...] = (
    "私信我", "私聊我", "微信", "威信", "v信", "进群", "加群",
    "带单", "免费带", "返佣", "邀请码", "跟我做", "抄作业",
    "关注看后续", "点赞过百", "评论区扣1", "不服来辩",
    "你敢跟吗", "跟不跟", "要不要抄作业", "看主页", "收徒", "拉新",
    "免费群", "付费群",
)
_OUTREACH_PATTERNS: Tuple[Tuple[str, re.Pattern], ...] = (
    ("加我", re.compile(r"(?<![增追附添])加我")),
    ("QQ", re.compile(r"(?<![A-Za-z])QQ(?![A-Za-z])")),
    ("Telegram", re.compile(r"(?<![A-Za-z])Telegram(?![A-Za-z])|电报群|t\.me/", re.I)),
    ("VX", re.compile(r"(?<![A-Za-z])(?:vx|wx|wechat)(?![A-Za-z])", re.I)),
    ("评论区扣 1", re.compile(r"评论区扣\s*1")),
)

# 祈使句荐单 / 目标收益（避开第一人称条件计划，如「我考虑轻仓…」不误杀）
_IMPERATIVE_TRADE_PATTERNS: Tuple[Tuple[str, re.Pattern], ...] = (
    ("建议买入/卖出", re.compile(r"(?<!不)(?:建议|推荐|不妨)\s*(?:买入|卖出|做多|做空|抄底|加仓|减仓|满仓|轻仓|重仓)")),
    ("可以买", re.compile(r"(?<!不)(?:可以|赶紧|直接)\s*(?:买|买入|抄底|做多|做空|上车)")),
    ("直接冲", re.compile(r"(?<!不)直接冲(?!不|高|刺)")),
    ("重仓梭哈", re.compile(r"重仓梭哈|满仓干|梭哈一把")),
    ("轻仓试多/试空", re.compile(r"(?<!不)轻仓试(?:多|空)")),
    ("目标赚", re.compile(r"目标赚|稳妥翻倍|保证翻倍|稳定盈利")),
)
_REDLINE_FINANCE_TERMS: Tuple[str, ...] = ("稳赚", "必涨", "包回本", "保证收益")

# AI 味 / 套话（同时收录「总体而言」「总体来说」两套写法）
AI_FLAVOR_TERMS: Tuple[str, ...] = (
    "综合来看", "值得注意的是", "总体而言", "总体来说", "数据上",
    "存量博弈", "剧本一", "维度一", "说到底", "归根结底", "换句话讲",
)

# 首句钩子去重 / 展示时默认截断长度
HOOK_MAX_LEN = 30

# 近 N 篇 / 话题窗口默认值
DEFAULT_RECENT_LIMIT = 10
DIGEST_MEMO_TTL_HOURS = 36

# 低频系列栏目（单一真相）：风控笔记适度使用；周数据复盘每周最多 1 次
COLUMN_TAG_RISK_NOTE = "【LinLey 风控笔记】"
COLUMN_TAG_WEEKLY_REVIEW = "【周数据复盘】"
LOW_FREQ_COLUMNS: Dict[str, Dict[str, Any]] = {
    COLUMN_TAG_RISK_NOTE: {
        "max_per_week": 7,
        "daily_max_ratio": 1.0 / 3.0,
        "daily_max_abs": 3,
        "desc": "【LinLey 风控笔记】适度使用：单日最多约 1/3 且 ≤3 篇，一周最多 7 篇",
    },
    COLUMN_TAG_WEEKLY_REVIEW: {
        "max_per_week": 1,
        "daily_max_ratio": 1.0,
        "daily_max_abs": 1,
        "desc": "【周数据复盘】低频固定栏目：每周最多 1 次，仅用于高信息量周度数据复盘",
    },
}

# 扩展资产别名（主资产识别 / 标签相关性 / 个人观点点位锚点共用）
# 顺序即同分时的稳定优先级（先加密主流，再跨市场）
ASSET_ALIASES: Dict[str, Tuple[str, ...]] = {
    "BTC": (r"(?<![A-Za-z])BTC(?![A-Za-z])", r"(?<![A-Za-z])BITCOIN(?![A-Za-z])", "比特币", "大饼"),
    "ETH": (r"(?<![A-Za-z])ETH(?![A-Za-z])", r"(?<![A-Za-z])ETHER(?:EUM)?(?![A-Za-z])", "以太坊", "以太币", "以太"),
    "SOL": (r"(?<![A-Za-z])SOL(?![A-Za-z])", "索拉纳"),
    "BNB": (r"(?<![A-Za-z])BNB(?![A-Za-z])", "币安币"),
    "XRP": (r"(?<![A-Za-z])XRP(?![A-Za-z])", "瑞波"),
    "DOGE": (r"(?<![A-Za-z])DOGE(?![A-Za-z])", "狗狗币"),
    "USDT": (r"(?<![A-Za-z])USDT(?![A-Za-z])", "泰达币"),
    "USDC": (r"(?<![A-Za-z])USDC(?![A-Za-z])",),
    "SPX": (
        r"(?<![A-Za-z])(?:SPX|SPX500|S&P\s?500|DOW)(?![A-Za-z])",
        "标普", "美股", "道指", "道琼斯", "华尔街",
    ),
    "NDX": (r"(?<![A-Za-z])(?:NDX|NASDAQ)(?![A-Za-z])", "纳指", "纳斯达克"),
    "GOLD": (r"(?<![A-Za-z])(?:XAU|XAUUSD|GOLD)(?![A-Za-z])", "黄金", "金价"),
    "OIL": (r"(?<![A-Za-z])(?:WTI|BRENT|UKOIL|OIL|Crude)(?![A-Za-z])", "原油", "油价", "布伦特"),
    "DXY": (r"(?<![A-Za-z])DXY(?![A-Za-z])", "美元指数"),
    "US10Y": (
        r"(?<![A-Za-z0-9])(?:US10Y|10Y)(?![A-Za-z0-9])",
        "10年期美债", "十年期美债", "10年美债", "美债收益率",
    ),
}

# 自动题材标签（素材采集 / 规则校验共用）
TOPIC_TAG_PATTERNS: Dict[str, str] = {
    "宏观": r"宏观|CPI|PPI|PCE|非农|美联储|FOMC|议息|加息|降息|利率决议|通胀|GDP|财政部|关税|央行|经济数据|缩表",
    "美股": r"美股|标普|纳指|纳斯达克|道指|道琼斯|SPX|NDX|华尔街|财报",
    "黄金": r"黄金|金价|XAU|GOLD",
    "原油": r"原油|油价|WTI|Brent|布伦特|OPEC|欧佩克",
    "ETF": r"ETF|现货ETF|期货ETF|灰度|贝莱德|IBIT|FBTC",
    "期权": r"期权|options?|Deribit|未平仓|最大痛点|Put/Call|交割|行权",
    "链上": r"链上|on-chain|巨鲸|交易所净流入|矿工|算力|哈希率|质押|解锁|地址数|TVL|鲸鱼",
    "监管": r"监管|SEC|CFTC|证监会|法案|诉讼|罚款|牌照|合规|审查|调查|起诉|执法",
    "AI": r"(?<![A-Za-z])AI(?![A-Za-z])|人工智能|大模型|英伟达|NVIDIA|算力|芯片|模型|OpenAI|机器人",
    "稳定币": r"稳定币|stablecoin|USDT|USDC|Tether|Circle",
}

TRAILING_TAG_PUNCT = "，。！？；：、,!?;:）】」”\"'）"

# ---------------------------------------------------------------------------
# 内置核心规则（文档缺失 / 抽取失败时的兜底，也是所有 prompt 的共同底线）
# ---------------------------------------------------------------------------

BUILTIN_CORE_RULES: List[str] = [
    "短帖正文 ≤500 字（JS UTF-16 码元；长文试验 post_kind=long 上限 1200 字），$币种 ≤3、#话题 ≤1，$ 与 # 标签必须原样出现在正文里。",
    "结尾必须有风险提示句（含 ⚠️）：普通帖「⚠️ 个人观点，不构成投资建议，盈亏自负。」；手记 B 用「⚠️ 以上为个人交易记录与感悟，不构成投资建议，盈亏自负。」。",
    "$币种只在正文真的讲到该资产时才挂，禁止为凑标签挂无关的 $BTC/$ETH；#话题必须贴合正文，不贴合宁可留空；避开常驻话题 123/157。",
    "同一话题本账号累计 1–2 篇就换；不挂无关话题；正文里的话题标签用平台中文标题并原样出现。",
    "禁用冒号标签 / 冒号小标题（如「我的看法：」「说人话：」「结论：」「注意：」），改成自然口语过渡。",
    "不用一问一答 / Q&A / 自问自答 / 三问三答体，改成自然叙述或聊天式表达。",
    "不写红线词：稳赚、必涨、包回本、保证收益；不诱导互动/关注；不写站外联系方式、链接、二维码、邀请码、返佣。",
    "不做具体交易推荐：只写第一人称条件计划（「如果…我就…，错了就…」，带失效条件与止损）；不写祈使句荐单（建议买入/可以买/轻仓试多/直接冲）、不写目标收益。",
    "不编造数字、收益、持仓、经历；没有真实素材就写公开数据 + 自己的判断；空仓可写可不写（写了要带止损）。",
    "去 AI 味：不写对仗排比/生造词/空泛总结/套话连接词（综合来看、值得注意的是、总体而言、总体来说、归根结底等）；第一人称、具体时间与价位、句子长短不齐、段落长短不齐，像交易员在群里随手打字。",
    "结尾提问可选：最近 2 条都以问句收尾才改用陈述；最近 2 条都以陈述收尾才考虑问句；一问一陈时按内容自然选，不强制交替、不硬造金句。",
    "轮换：最近 2 条不重复同一子模板、不重复结尾类型；最近 3 条至少覆盖 2 个格式家族；不连续 3 条以上都是同一种类型。",
    "盘面类需现价/区间、阻力位+意义、支撑位+失效条件、我的看法、我的计划+止损（空仓可写可不写）、一段数据解读。",
    "相对时间词（今晚/今天/明天/明早/昨晚/本周/下周/周末）必须与发布日一致，鼓励适度使用。",
    "爆料/吃瓜：核实不了不发；彻底打码、不写 @/链接/账号名；问事不问人、不猜动机；结算前最后 24 小时（周日 00:00–23:59 UTC+8）不发。",
    "跨市场题材（美股/黄金/油价/宏观）必须落回 BTC/ETH 或加密市场的影响，别写成泛财经帖；选题尽量说清「热搜词 → 事件 → 对加密的影响」三环。",
    "首句/标题 ≤30 字给判断或反差数字；配图若加就 2 张互补（行情图 + 新闻/数据/话题页）；栏目名【LinLey 风控笔记】只挂部分篇目（约 1/3，不篇篇挂）。",
    "低频栏目：【周数据复盘】每周最多 1 次；【LinLey 风控笔记】适度使用（单日约 1/3 且 ≤3 篇）。",
    "用户个人观点（user_notes_block）是用户本人真实看盘原话，落稿只能理顺表达、核对最新客观数字，严禁歪曲立场或编造没说过的新持仓/经历；public_data_angle 只写公开可核验数据，二者不要混写。",
    "读者提问种子（comment_seeds_block）每天最多酌情吸纳 0–1 条作选题，topic_source 标「读者提问」；不泄露账号/联系方式/@，不编造没发生过的评论。",
    "长文试验 post_kind=long 默认不用：只在周六排、每周最多 1 篇（周六排期、周末由用户在 TG 审核，通过才发），仅限高信息量复盘/专题/清单（≤1200 字）；其余一律 short（≤500 字）。",
    "跨市场（美股/黄金/原油/宏观）资产用对应别名与 topic_source，不硬凑 $BTC/$ETH；$币种只在正文真的讲到该资产时才挂。",
]

# ---------------------------------------------------------------------------
# 阶段化规则摘要（手写稳定文本：不截断、不靠正则抢名额）
# ---------------------------------------------------------------------------

_PLAN_RULES: List[str] = [
    "排期：任意两篇间隔 ≥ min_interval 分钟，避开静默时段，不排整点（分钟带抖动）；当天排期 target_at 至少比当前时间晚 15 分钟，已过去的时段不排。",
    "话题：优先选贴合选题的存活话题，每条最多 1 个；**贴合才挂，不贴合宁可留空**，不要硬塞热门话题；累计已用 ≥2 次、已下架、常驻话题 123/157 一律不用；topic_title 用平台中文标题原样。",
    "三环选题：热点/新闻要能说清「热搜词 → 具体政策/事件 → 对 BTC/ETH 或加密交易的影响」；summary 里写清这条和加密的关联。",
    "内容类型掺着来：避开最近 10 篇的题材、钩子、格式和时间点，不连续 3 篇同一类型；有重大冲击内容才优先，平时盘面与其他格式交替。",
    "结尾：提问可选；最近 2 条都以问句收尾才用陈述，最近 2 条都以陈述收尾才考虑问句；一问一陈时按内容自然选，不强制交替。",
    "配图：has_images 不要连续 3 篇相同（有时加图、有时不加）；要有图就计划 2 张互补（行情图 + 新闻/数据/话题页）。",
    "栏目名 column_tag 可选、适度使用（如【LinLey 风控笔记】），只在部分盘面/复盘/随机 3–4 篇挂，不要篇篇都挂；【周数据复盘】每周最多 1 次（高信息量周度数据复盘才用）。",
    "public_data_angle 只写公开数据/新闻/指标的切入点（可核验），**禁止编造个人看盘时间、持仓、盈亏等一手细节**；没有写空字符串。user_notes_block 是用户本人真实看盘原话（落稿前会再核验时效），二者不要混写。",
    "读者提问：每天最多酌情吸纳 0–1 条有讨论价值的读者评论种子（comment_seeds_block）作选题，topic_source 写「读者提问」，summary 写清读者问题与加密落点；不泄露账号/@/联系方式，不编造没发生过的评论；也可在 summary 自然关联原帖。",
    "篇幅 post_kind：默认 short；每周最多 1 篇 long 试验、只在周六安排（高信息量复盘/专题/清单，≤1200 字，周末 TG 审核通过才发），其余全填 short；不确定填 short。",
    "资产与标签：黄金/原油/美股/宏观帖用对应资产别名与 topic_source（如事件/数据/热点），不硬凑 $BTC/$ETH；$币种只在正文真的讲到该资产时才挂。",
    "预测卡：prediction_cards_block 仅列本地可用只读候选，只有与本条选题高度匹配时才填 prediction_event_id，不确定就留空字符串（禁止硬凑）。",
    "合规底线：不写引流/诱导互动词，不写祈使句荐单/目标收益，不编造数据与经历；自动化不主动排爆料/吃瓜/争议帖，周日结算前 24h 窗口禁止此类选题。",
    "风险提示句口径不变：普通帖「⚠️ 个人观点，不构成投资建议，盈亏自负。」；手记 B「⚠️ 以上为个人交易记录与感悟，不构成投资建议，盈亏自负。」（含 ⚠️，由写稿阶段落地）。",
]

_OUTLINE_RULES: List[str] = [
    "开头钩子：首句 ≤30 字，优先用反差数字、具体冲突或明确判断抓人；避开最近 10 篇的钩子、段落顺序和数据切入点。",
    "信息增量：每条至少 1 个新数据/新事实（来自给定素材或公开行情），引用素材要带日期/来源，不编造经历或数字。",
    "人设与落点：以 BTC/ETH 交易者视角写；美股/黄金/油价/宏观等跨市场题材必须落回 BTC/ETH 或加密市场影响。",
    "结构：像真人交易者在社区随手发帖，不要论文式「剧本一/维度一/首先其次」；预留「我的判断 + 失效条件」自然段落，盘面类留现价/关键位/计划+止损位置。",
    "去 AI 味：不写冒号标签小标题、不用问答体/Q&A/自问自答、不用对仗排比和套话；长短段错落。",
    "用户个人观点：若给了 user_notes_block（用户本人真实看盘原话），骨架必须保留其立场、方向和关键条件；不许歪曲立场或编造没说过的新持仓/经历。",
    "篇幅：短文按 ≤500 字规划节奏；长文试验（post_kind=long）按 ≤1200 字安排 3–5 个自然段，仍禁用冒号小标题/问答体。",
    "结尾：按元信息（问句/陈述）自然收住，不硬造金句；最近 2 条都以问句收尾才改用陈述。",
    "轮换：最近 2 条不重复同一子模板/格式家族，最近 3 条至少覆盖 2 个家族。",
    "合规：不写引流/诱导/联系方式/祈使句荐单/目标收益/红线词；不编造持仓与经历。",
]

_DRAFT_RULES: List[str] = [
    "人设：以 BTC/ETH 交易者视角写（4 年实盘、强调风控与个人判断）；美股/黄金/油价/宏观题材必须走「热搜词/事件 → 影响 → 对 BTC/ETH 或加密市场的影响」三环，别写成泛财经帖。",
    "开头：首句 ≤30 字给判断、反差数字或具体冲突，像真人第一句话；避开最近 10 篇的钩子。",
    "正文：第一人称、具体时间与价位、句子长短不齐、段落长短不齐；每条至少 1 个新数据/新事实；有明确个人判断和失效条件（「如果…就…」「破了…就作废」）。",
    "真实：不编造数字、收益、持仓、经历；没有真实素材就写公开数据 + 判断；空仓可写可不写（写了要带止损）。",
    "用户个人观点：user_notes_block 是用户本人真实看盘原话，已通过时效核验；只允许理顺表达、核对最新客观数字，严禁歪曲立场或编造没说过的新持仓/经历；public_data_angle 只是公开数据切入点，不要写成用户个人原话。",
    "读者提问：若本篇选题来源是「读者提问」，可自然承接（如「上回有人问……」），但不编造没发生过的评论、不挂 @、不泄露账号或联系方式；不写「评论区都在问」这类无依据的泛化。",
    "篇幅：短帖 ≤500 字（JS UTF-16）；长文试验（post_kind=long）≤1200 字，段落更完整但依然禁用冒号小标题/问答体、少列表。",
    "标点与排版：不用冒号标签小标题（「我的看法：」「说人话：」「结论：」）、不用问答体/Q&A/自问自答；少列表少 emoji；不用对仗排比、生造词和套话（综合来看/值得注意的是/总体而言等）。",
    "不要固定口语模板：不要每篇都套同一组口语过渡词，也不要每条都用「你们……吗？」反问收尾。",
    "正向写法对照：❌「综合来看，当前市场多空博弈加剧，建议关注关键位。」 → ✅「今晚 21:00 费率还是正的，我先看 46,150 守不守得住，跌破就继续等。」",
    "交易推荐：只写第一人称条件计划（「如果…我就…，错了就…」，带止损）；不写祈使句荐单（建议买入/可以买/轻仓试多/直接冲）和目标收益（目标赚/翻倍）。",
    "红线：不写稳赚/必涨/包回本/保证收益；不写微信/QQ/Telegram/进群/私信我/带单/返佣/邀请码/跟我做/抄作业/关注看后续/评论区扣1/不服来辩/你敢跟吗；不嘲讽辱骂；不泄露隐私。",
    "标签：$币种 ≤3，只在正文真的讲到该资产时才挂（禁止为凑标签挂无关的 $BTC/$ETH）；#话题 ≤1 且贴合正文（不贴合不挂），正文原样包含平台中文标题，避开常驻话题 123/157。",
    "结尾：结尾类型指**风险提示句之前的最后一句正文**；提问可选，最近 2 条都问过才陈述；不硬造金句、不硬凑总分总。",
    "风险提示：普通帖「⚠️ 个人观点，不构成投资建议，盈亏自负。」；手记 B「⚠️ 以上为个人交易记录与感悟，不构成投资建议，盈亏自负。」，含 ⚠️、位置在全文末尾。",
    "栏目名：元信息有 column_tag 时只在首行写【LinLey 风控笔记】（一行，不加冒号）；没有就不挂。配图由系统自动截 2 张互补，正文不要写「见下图/如图」。",
    "时间：相对时间词（今晚/今天/明天/明早/昨晚/本周/下周/周末）必须以目标发布日为准，与发布日期一致。",
    "爆料/吃瓜（自动链路一般不排）：核实不了不发；彻底打码、不写 @/链接/账号名；问事不问人、不猜动机；结算前最后 24 小时（周日 00:00–23:59 UTC+8）不发。",
]

_REVIEW_RULES: List[str] = [
    "硬项（error 级才会 pass=false）：事实/数字一致性（有快照的按 ±0.3% 或四舍五入容差；无快照标的只查内部一致性，无法核对记 warn 不记 error）、合规红线、引流/诱导互动、祈使句荐单/目标收益、$币种相关性、话题相关性与原样标题、风险提示句变体、结尾类型、字数（短帖 ≤500 / 长文 ≤1200，按元信息篇幅）、标签数量、用户个人观点保真（有 user_notes 时不得歪曲立场或编造新持仓/经历）。",
    "软项（只记 warn、不单独导致 pass=false）：自然度/去 AI 味、结构新鲜度、首句 ≤30 字钩子吸引力、轻微风格建议；除非同一问题严重到影响合规或可读性。",
    "风险提示句：普通帖必须是「⚠️ 个人观点，不构成投资建议，盈亏自负。」；手记 B 必须是「⚠️ 以上为个人交易记录与感悟，不构成投资建议，盈亏自负。」（含 ⚠️）。",
    "结尾检查：结尾类型指风险提示句之前的最后一句正文；最近 2 条都以问句收尾时，这一条不应再以问号结尾（一问一陈时不强制交替）。",
    "标签检查：$币种只在正文真的讲到该资产时才允许；#话题必须贴合正文且与登记话题原样一致（不贴合宁可留空）；常驻话题 123/157 不建议挂。",
    "跨市场题材必须落回 BTC/ETH 或加密市场影响；纯泛财经/黄金/美股/油价帖若没有加密落点记 error。",
    "合规清单：无稳赚/必涨/包回本/保证收益；无站外联系方式/链接/二维码/邀请码/返佣/加我/私信我/进群/带单/跟我做/抄作业/关注看后续/评论区扣1/不服来辩/你敢跟吗；不嘲讽辱骂挑衅；不泄露隐私。",
    "爆料/吃瓜：核实不了不发；彻底打码（昵称/头像/UID/钱包或合约地址/订单号/tx hash/真实姓名机构等）；出处不写 @/链接/账号名；问事不问人、不猜动机；周日结算前 24h 窗口内不发。",
    "不要因为「空仓等回踩 + 止损」这种合规的盘面 A 类写法判模板雷同；模板问题只看是否缺少新数据/新角度/个人判断，不点名具体计划句式。",
    "只有 error 级 issue 才触发 pass=false；warn 级问题记录在 issues 供参考，不要求返修。",
]

_REWRITE_RULES: List[str] = [
    "只针对 error 级审稿意见做定向修改，保留原文合格的语气、判断和具体数字；不要为了「显得新」换角度或编细节。",
    "保留第一人称、具体时间价位、长短句自然；不新增套话、不新增冒号标签/问答体、不写引流与祈使句荐单。",
    "标签与结尾：$币种只在正文讲到该资产时才挂；#话题 ≤1 且与登记话题原样一致；结尾类型指风险提示句之前的最后一句正文。",
    "风险提示句按给定 disclaimer_hint 保持原变体（普通版或手记 B 版，含 ⚠️），不要覆盖成另一版。",
    "事实数字以行情快照/素材为准；不编造数字、持仓、经历；相对时间词以目标发布日为准。",
    "有 user_notes_block（用户原话）时必须保留原立场与判断，只理顺表达、核对最新客观数字，不编造没说过的新持仓/经历。",
    "短帖正文 ≤500 字、长文试验（post_kind=long）≤1200 字（JS UTF-16，按元信息篇幅），$币种 ≤3，只输出完整正文，不要解释。",
]

_STAGE_RULE_SETS: Dict[str, List[str]] = {
    "plan": _PLAN_RULES,
    "outline": _OUTLINE_RULES,
    "draft": _DRAFT_RULES,
    "review": _REVIEW_RULES,
    "rewrite": _REWRITE_RULES,
}

_STAGE_TITLES: Dict[str, str] = {
    "plan": "排期与合规规则",
    "outline": "结构骨架规则",
    "draft": "写作与合规规则",
    "review": "审稿检查规则",
    "rewrite": "定向返修规则",
}

# 文档抽取配置：(section 键, 相对路径, 标题正则列表) —— 仅用于 sources/missing/degraded 兼容
_DOC_SOURCES: Tuple[Tuple[str, str, Tuple[str, ...]], ...] = (
    (
        "format_library",
        "docs/format-library.md",
        (r"^##\s*6\.\s*别做清单", r"^##\s*7\.\s*排版"),
    ),
    (
        "content_strategy",
        "docs/content-strategy.md",
        (r"^##\s*6\.\s*合规红线",),
    ),
    (
        "posting_sop",
        "docs/posting-sop.md",
        (r"^###\s*B\.\s*通用", r"^###\s*D\.\s*官方防机器人", r"^##\s*6\.\s*红线"),
    ),
    (
        "writing_style",
        "docs/writing-style-analysis.md",
        (r"^###\s*6\.4",),
    ),
)

_DOC_TITLES = {
    "format_library": "格式库要点",
    "content_strategy": "内容策略与合规要点",
    "posting_sop": "发帖 SOP 要点",
    "writing_style": "去 AI 味要点",
}


# ---------------------------------------------------------------------------
# 文档读取（兼容 sources/missing/degraded）
# ---------------------------------------------------------------------------

def _read_doc(root: Path, rel_path: str) -> Optional[str]:
    try:
        p = Path(root) / rel_path
        if not p.is_file():
            return None
        return p.read_text(encoding="utf-8-sig", errors="replace")
    except Exception:  # noqa: BLE001
        return None


def _heading_level(line: str) -> int:
    m = re.match(r"^(#{1,6})\s+", line.strip())
    return len(m.group(1)) if m else 0


def _clean_bullet(raw: str) -> str:
    """清理列表项：不截断，保持整句可读。"""
    s = raw.strip()
    s = re.sub(r"^[-*+]\s+(?:\[[ xX]\]\s*)?", "", s)
    s = s.replace("**", "").replace("`", "")
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _extract_section_bullets(
    text: str,
    heading_patterns: Tuple[str, ...],
    *,
    max_items: int = 60,
    max_chars: int = 6000,
) -> List[str]:
    """抽取指定标题下（直到同级/更高级标题）的列表项；不再截断单条。"""
    lines = str(text or "").splitlines()
    found: List[str] = []
    seen = set()
    for pattern in heading_patterns:
        regex = re.compile(pattern)
        start = None
        level = 0
        for i, line in enumerate(lines):
            m = re.match(r"^(#{1,6})\s+", line.strip())
            if m and regex.search(line.strip()):
                start = i + 1
                level = len(m.group(1))
                break
        if start is None:
            continue
        for line in lines[start:]:
            stripped = line.strip()
            if stripped.startswith("#"):
                lvl = _heading_level(stripped)
                if 0 < lvl <= level:
                    break
                continue
            if not re.match(r"^[-*+]\s+", stripped):
                continue
            item = _clean_bullet(stripped)
            if not item or item in seen:
                continue
            seen.add(item)
            found.append(item)
            if len(found) >= max_items:
                break
    out: List[str] = []
    total = 0
    for item in found:
        if out and total + len(item) > max_chars:
            break
        out.append(item)
        total += len(item)
    return out


def _default_root(config: Optional[Config]) -> Path:
    root = getattr(config, "root_dir", None) if config is not None else None
    if root:
        return Path(root)
    return Path(__file__).resolve().parent.parent


def _rules_for_stage(for_stage: Optional[str]) -> List[str]:
    stage = str(for_stage or "").strip().lower()
    if stage in _STAGE_RULE_SETS:
        return list(_STAGE_RULE_SETS[stage])
    return list(BUILTIN_CORE_RULES)


def load_writing_guidelines(
    config: Optional[Config] = None,
    *,
    for_stage: Optional[str] = None,
) -> Dict[str, Any]:
    """返回可直接用于 prompt 的规则摘要。

    参数:
        config: 配置（用于定位 docs/ 与 root_dir）。
        for_stage: plan / outline / draft / review / rewrite；不传返回通用完整规则集。

    返回字典：
        summary: 合并后的规则摘要文本（始终非空）
        core_rules: 内置核心规则列表
        stage_rules: 本次阶段使用的规则列表
        stage: 实际使用的阶段（未知/未传为 None）
        sections: {source_key: 文档抽取要点（完整不截断，仅作人工排查）}
        sources / missing / degraded: 文档读取状态（兼容旧调用）
    """
    root = _default_root(config)
    sections: Dict[str, List[str]] = {}
    sources: List[str] = []
    missing: List[str] = []

    for key, rel_path, patterns in _DOC_SOURCES:
        text = _read_doc(root, rel_path)
        items: List[str] = []
        if text is not None:
            try:
                items = _extract_section_bullets(text, patterns)
            except Exception:  # noqa: BLE001
                items = []
        if items:
            sections[key] = items
            sources.append(rel_path)
        else:
            sections[key] = []
            missing.append(rel_path)

    stage = str(for_stage or "").strip().lower() or None
    rules = _rules_for_stage(stage)
    title = _STAGE_TITLES.get(stage or "", "核心硬规则")
    parts: List[str] = [f"【{title}】"]
    parts.extend(f"- {rule}" for rule in rules)

    # 非阶段化调用时，补充一小段去 AI 味正向写法（来自 BUILTIN_CORE_RULES 已覆盖的要点不重复）
    if stage is None:
        parts.append("")
        parts.append("【正向写法】")
        parts.append("- 第一人称 + 具体时间/价位 + 明确判断与失效条件，像交易员在群里随手打字。")
        parts.append("- 好句子：「今晚 21:00 又看了一眼费率，还是正的，我先盯 46,150，破了就不看了。」")
        parts.append("- 机器人味：「综合来看，当前市场多空博弈加剧，建议投资者关注关键位变化。」")

    summary = "\n".join(parts).strip()
    if not summary:
        summary = "\n".join(f"- {rule}" for rule in BUILTIN_CORE_RULES)

    return {
        "summary": summary,
        "core_rules": list(BUILTIN_CORE_RULES),
        "stage_rules": rules,
        "stage": stage,
        "sections": sections,
        "sources": sources,
        "missing": missing,
        "degraded": bool(missing),
    }


# ---------------------------------------------------------------------------
# 结尾 / 标签 / 免责声明 / 合规检测辅助（供 pipeline / capture / similarity 共用）
# ---------------------------------------------------------------------------

_TAG_LINE_RE = re.compile(r"^(?:(?:\$[A-Za-z][A-Za-z0-9]{1,11}|#[^\s#]+)\s*)+$")
_DISCLAIMER_LINE_RE = re.compile(r"(不构成投资建议|盈亏自负|^\s*⚠)")
_SENTENCE_SPLIT_RE = re.compile(r"[。！？!?\n\r]")
_SENTENCE_TOKEN_RE = re.compile(r".*?[。！？!?]|[^。！？!?]+$", re.S)

_CASH_TAG_ALIASES: Dict[str, Tuple[str, ...]] = {
    "BTC": (r"(?<![A-Za-z])BTC(?![A-Za-z])", r"(?<![A-Za-z])BITCOIN(?![A-Za-z])", "比特币", "大饼"),
    "ETH": (r"(?<![A-Za-z])ETH(?![A-Za-z])", r"(?<![A-Za-z])ETHER(?:EUM)?(?![A-Za-z])", "以太坊", "以太币", "以太"),
    "SOL": (r"(?<![A-Za-z])SOL(?![A-Za-z])", "索拉纳"),
    "BNB": (r"(?<![A-Za-z])BNB(?![A-Za-z])", "币安币"),
    "XRP": (r"(?<![A-Za-z])XRP(?![A-Za-z])", "瑞波"),
    "DOGE": (r"(?<![A-Za-z])DOGE(?![A-Za-z])", "狗狗币"),
    "USDT": (r"(?<![A-Za-z])USDT(?![A-Za-z])", "泰达币"),
    "USDC": (r"(?<![A-Za-z])USDC(?![A-Za-z])",),
    # 扩展跨市场资产别名：写黄金/美股/原油时 $ 标签也能正确判定相关性，不硬凑 $BTC
    "SPX": (r"(?<![A-Za-z])(?:SPX|SPX500|S&P\s?500)(?![A-Za-z])", "标普", "美股", "道指", "道琼斯"),
    "NDX": (r"(?<![A-Za-z])(?:NDX|NASDAQ)(?![A-Za-z])", "纳指", "纳斯达克"),
    "GOLD": (r"(?<![A-Za-z])(?:XAU|XAUUSD|GOLD)(?![A-Za-z])", "黄金", "金价"),
    "XAU": (r"(?<![A-Za-z])(?:XAU|XAUUSD)(?![A-Za-z])", "黄金", "金价"),
    "OIL": (r"(?<![A-Za-z])(?:OIL|WTI|BRENT|UKOIL|Crude)(?![A-Za-z])", "原油", "油价", "布伦特"),
    "WTI": (r"(?<![A-Za-z])(?:WTI|Crude)(?![A-Za-z])", "原油", "油价"),
    "DXY": (r"(?<![A-Za-z])DXY(?![A-Za-z])", "美元指数"),
    "US10Y": (r"(?<![A-Za-z0-9])(?:US10Y|10Y)(?![A-Za-z0-9])", "10年期美债", "十年期美债", "美债收益率"),
}


def _normalize_for_compare(text: Any) -> str:
    s = "" if text is None else str(text)
    s = s.replace("\ufe0f", "").replace("\u200d", "")
    return re.sub(r"\s+", "", s)


def strip_tail_tags_and_disclaimer(text: Any) -> str:
    """剥离末尾的标签行（$币种 / #话题）、栏目行（【…】）与风险提示句，返回正文部分。

    仅处理文本**末尾**连续出现的标签/免责/空行，不动正文中间内容，避免误删。
    """
    raw = "" if text is None else str(text).replace("\r\n", "\n").replace("\r", "\n")
    lines = raw.split("\n")
    while lines:
        ln = lines[-1].strip()
        if not ln:
            lines.pop()
            continue
        if _TAG_LINE_RE.match(ln):
            lines.pop()
            continue
        if _DISCLAIMER_LINE_RE.search(ln):
            lines.pop()
            continue
        if re.fullmatch(r"【[^】]{1,24}】", ln):
            lines.pop()
            continue
        break
    if not lines:
        return ""
    body = "\n".join(lines).strip()
    # 行尾紧跟的免责声明/标签（同一行）也剥掉
    body = re.sub(r"\s*(?:⚠️?\s*)?[^\n。！？!?]*(?:不构成投资建议|盈亏自负)[^\n。！？!?]*[。！？!?]?\s*$", "", body)
    body = re.sub(r"(?:\s+(?:\$[A-Za-z][A-Za-z0-9]{1,11}|#[^\s#]+))+\s*$", "", body)
    return body.strip()


def last_body_sentence(text: Any) -> str:
    """返回正文（剥离尾部标签/免责后）的最后一句。"""
    body = strip_tail_tags_and_disclaimer(text)
    if not body:
        return ""
    for line in reversed(body.split("\n")):
        ln = line.strip()
        if not ln:
            continue
        tokens = [t.strip() for t in _SENTENCE_TOKEN_RE.findall(ln) if t.strip()]
        if tokens:
            return tokens[-1].strip()
    return ""


def normalize_ending(value: Any, text: Optional[str] = None) -> str:
    """把结尾类型归一化成 'question' 或 'statement'。

    显式值优先；文本兜底时先剥离尾部标签行与风险提示句，再看最后一句正文是否问号收尾。
    """
    s = str(value or "").strip().lower()
    if s:
        if "问" in s or "question" in s or s in ("?", "？"):
            return "question"
        if "陈" in s or "statement" in s:
            return "statement"
    tail = last_body_sentence(text) if text is not None else ""
    if not tail:
        tail = strip_tail_tags_and_disclaimer(text).strip() if text is not None else ""
    if tail:
        if tail[-1] in "?？":
            return "question"
        return "statement"
    return "statement"


def extract_hook(text: Any, max_len: int = HOOK_MAX_LEN) -> str:
    """提取首句钩子：跳过栏目行/空行，去掉标签，取第一句（默认截 30 字）。"""
    raw = str(text or "").strip()
    if not raw:
        return ""
    for line in raw.splitlines():
        ln = line.strip()
        if not ln:
            continue
        if re.fullmatch(r"【[^】]{1,24}】", ln):
            continue
        ln = re.sub(r"^【[^】]{1,24}】\s*", "", ln)
        ln = re.sub(r"(?:\$[A-Za-z][A-Za-z0-9]{1,11}|#[^\s#]+)", "", ln).strip()
        if not ln:
            continue
        parts = _SENTENCE_SPLIT_RE.split(ln, maxsplit=1)
        hook = (parts[0] if parts else ln).strip()
        hook = re.sub(r"\s+", "", hook)
        if hook:
            try:
                limit = max(1, int(max_len))
            except (TypeError, ValueError):
                limit = HOOK_MAX_LEN
            return hook[:limit]
    return ""


def is_note_b_format(format_type: Any) -> bool:
    """判断 format_type 是否属于手记 B（使用手记 B 版风险提示句）。"""
    s = str(format_type or "").strip()
    if not s:
        return False
    if "手记" in s:
        return True
    return bool(re.search(r"(?:^|[^A-Za-z])B(?:[^A-Za-z]|$)", s))


def disclaimer_variant_for_format(format_type: Any) -> str:
    return DISCLAIMER_NOTE_B if is_note_b_format(format_type) else DISCLAIMER_STANDARD


def detect_disclaimer_variant(text: Any) -> Optional[str]:
    """返回文本命中的规范风险提示句变体；未命中规范常量返回 None。"""
    norm = _normalize_for_compare(text)
    for variant in DISCLAIMER_VARIANTS:
        if _normalize_for_compare(variant) in norm:
            return variant
    return None


def check_disclaimer(text: Any, format_type: Any = None) -> Tuple[bool, str]:
    """按格式校验风险提示句是否为规范常量（含 ⚠️）。返回 (ok, 说明)。"""
    expected = disclaimer_variant_for_format(format_type)
    norm = _normalize_for_compare(text)
    expected_norm = _normalize_for_compare(expected)
    if expected_norm in norm:
        return True, expected
    found = detect_disclaimer_variant(text)
    if found == DISCLAIMER_NOTE_B and expected == DISCLAIMER_STANDARD:
        return False, f"风险提示句用了手记 B 版，但格式「{format_type or '未标注'}」应使用普通版：{expected}"
    if found == DISCLAIMER_STANDARD and expected == DISCLAIMER_NOTE_B:
        return False, f"手记 B 格式应使用手记 B 版风险提示句：{expected}"
    return False, f"缺少规范风险提示句（含 ⚠️，需与格式匹配）：{expected}"


def find_forbidden_outreach(text: Any) -> List[str]:
    """检测引流 / 诱导互动 / 违规词，返回命中的词列表。"""
    s = str(text or "")
    hits: List[str] = []
    for term in _OUTREACH_EXACT_TERMS:
        if term in s:
            hits.append(term)
    for label, pat in _OUTREACH_PATTERNS:
        if pat.search(s):
            hits.append(label)
    # 去重保序
    return list(dict.fromkeys(hits))


def find_imperative_trade(text: Any) -> List[str]:
    """检测祈使句荐单 / 目标收益，返回命中的描述列表。"""
    s = str(text or "")
    hits: List[str] = []
    for label, pat in _IMPERATIVE_TRADE_PATTERNS:
        if pat.search(s):
            hits.append(label)
    return list(dict.fromkeys(hits))


def find_redline_finance(text: Any) -> List[str]:
    s = str(text or "")
    return [w for w in _REDLINE_FINANCE_TERMS if w in s]


def find_ai_flavor(text: Any) -> List[str]:
    s = str(text or "")
    return [w for w in AI_FLAVOR_TERMS if w in s]


def extract_cash_tags(text: Any) -> List[str]:
    """提取 $币种 标签（去重保序）。"""
    return list(dict.fromkeys(re.findall(r"\$[A-Za-z][A-Za-z0-9]{1,11}", str(text or ""))))


def extract_hash_tags(text: Any, expected_tag: Optional[str] = None) -> List[str]:
    """提取 #话题 标签并剥离紧跟的常见中英文标点（去重保序）。

    expected_tag：登记的话题标签（原样，可能自带尾部 ？/！ 等标点）。
    - 传入时：正文里原样命中的登记标签不再被裁掉自带标点，只剥离紧跟其后的多余标点；
    - 其他标签照旧按 TRAILING_TAG_PUNCT 剥离。
    这样登记标题以「？」「！」结尾时（如「#美股资产年终复盘：2027第一波行情花落谁家？」）
    不会因为剥离尾部标点而被误判成“话题标签不一致”。
    """
    raw = re.findall(r"#[^\s#]+", str(text or ""))
    exp = str(expected_tag or "").strip()
    out: List[str] = []
    for tag in raw:
        cleaned = tag
        if exp and tag.startswith(exp):
            rest = tag[len(exp):]
            # 紧跟登记标签的只有标点（如「？。」）：保留登记标签原样，去掉多余尾巴
            if all(ch in TRAILING_TAG_PUNCT for ch in rest):
                cleaned = exp
            else:
                cleaned = tag.rstrip(TRAILING_TAG_PUNCT).strip()
        else:
            cleaned = tag.rstrip(TRAILING_TAG_PUNCT).strip()
        if cleaned and cleaned not in out:
            out.append(cleaned)
    return out


def _body_without_tags(text: Any) -> str:
    """剥离标签（含标签行）与尾部风险提示后的正文，用于相关性检测。"""
    body = strip_tail_tags_and_disclaimer(text)
    body = re.sub(r"\$[A-Za-z][A-Za-z0-9]{1,11}", "", body)
    body = re.sub(r"#[^\s#]+", "", body)
    return body


def find_irrelevant_cash_tags(text: Any) -> List[str]:
    """检查每个 $币种 是否在正文（标签行之外）真的讲到该资产；返回不相关的标签。"""
    tags = extract_cash_tags(text)
    if not tags:
        return []
    body = _body_without_tags(text)
    irrelevant: List[str] = []
    for tag in tags:
        sym = tag[1:].upper()
        aliases = _CASH_TAG_ALIASES.get(sym)
        if not aliases:
            # 未知币种：至少要求币种代码本身出现在正文（大小写不敏感）
            pat = re.compile(r"(?<![A-Za-z0-9])" + re.escape(sym) + r"(?![A-Za-z0-9])", re.I)
            if not pat.search(body):
                irrelevant.append(tag)
            continue
        matched = False
        for alias in aliases:
            if alias.startswith("(?<") or "\\" in alias:
                if re.search(alias, body, re.I):
                    matched = True
                    break
            else:
                if alias in body:
                    matched = True
                    break
        if not matched:
            irrelevant.append(tag)
    return irrelevant


def detect_qa_style(text: Any) -> Dict[str, Any]:
    """问答体启发式检测：显式 Q/A、问：/答：、以及连续 3 组以上自问自答。"""
    s = str(text or "")
    explicit_q = re.findall(r"(?m)^\s*(?:Q|问)\s*[:：]", s)
    explicit_a = re.findall(r"(?m)^\s*(?:A|答)\s*[:：]", s)
    explicit = bool(explicit_q and explicit_a) or bool(
        re.search(r"(?:^|\n)\s*(?:Q|问)\s*[:：][^\n]*(?:\n|\s)*(?:A|答)\s*[:：]", s)
    )
    # 自问自答：同一段里「问句」紧跟一句陈述/回答，连续 >=3 次
    max_run = 0
    for para in re.split(r"\n\s*\n|\n", s):
        para = para.strip()
        if not para:
            continue
        sentences = [x.strip() for x in _SENTENCE_TOKEN_RE.findall(para) if x.strip()]
        run = 0
        i = 0
        while i < len(sentences) - 1:
            cur = sentences[i]
            nxt = sentences[i + 1]
            is_q = cur.endswith("?") or cur.endswith("？")
            nxt_q = nxt.endswith("?") or nxt.endswith("？")
            if is_q and not nxt_q and len(nxt) <= 80:
                run += 1
                max_run = max(max_run, run)
                i += 2
            else:
                run = 0
                i += 1
    return {
        "explicit": explicit,
        "self_qa_run": max_run,
        "is_qa": bool(explicit or max_run >= 3),
    }


def is_settlement_window(date_value: Any, tz_name: Optional[str] = None) -> bool:
    """是否处于周日结算前 24h 窗口（周日 00:00–23:59 UTC+8）。"""
    dt = parse_datetime(date_value, tz_name)
    if dt is None:
        return False
    try:
        local = dt.astimezone(get_tz(tz_name or "Asia/Shanghai"))
    except Exception:  # noqa: BLE001
        local = dt
    return local.weekday() == 6


_GOSSIP_RE = re.compile(r"爆料|吃瓜|争议")


def is_gossip_content(format_type: Any = None, summary: Any = None) -> bool:
    return bool(_GOSSIP_RE.search(str(format_type or "")) or _GOSSIP_RE.search(str(summary or "")))


_CN_WEEKDAYS = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")


def relative_time_issues(text: Any, post_date: Any, tz_name: Optional[str] = None) -> List[str]:
    """弱校验相对时间词与发布日是否明显矛盾（只报明确带日期的邻近表述，避免误杀）。"""
    s = str(text or "")
    dt = parse_datetime(post_date, tz_name)
    if dt is None or not s:
        return []
    try:
        base = dt.astimezone(get_tz(tz_name or "Asia/Shanghai")).date()
    except Exception:  # noqa: BLE001
        base = dt.date()
    issues: List[str] = []

    def _check_word(word: str, offset_days: int, label: str) -> None:
        for m in re.finditer(word + r"\s*(\d{1,2})\s*[-月/]\s*(\d{1,2})", s):
            try:
                mm, dd = int(m.group(1)), int(m.group(2))
            except ValueError:
                continue
            expected = base + timedelta(days=offset_days)
            if (mm, dd) != (expected.month, expected.day):
                issues.append(
                    f"「{word} {mm}-{dd}」与发布日 {base.isoformat()} 不一致（{label}应为 {expected.month}-{expected.day}）"
                )
        for m in re.finditer(word + r"(?:是|为)?\s*(周[一二三四五六日天]|星期[一二三四五六日天])", s):
            wd = m.group(1).replace("星期", "周").replace("天", "日")
            expected_wd = _CN_WEEKDAYS[(base + timedelta(days=offset_days)).weekday()]
            if wd != expected_wd:
                issues.append(
                    f"「{word}{wd}」与发布日 {base.isoformat()} 不一致（{label}应为 {expected_wd}）"
                )

    _check_word("今晚", 0, "当天")
    _check_word("今天", 0, "当天")
    _check_word("明天", 1, "次日")
    _check_word("明早", 1, "次日")
    _check_word("昨晚", -1, "前一天")
    _check_word("昨天", -1, "前一天")
    return list(dict.fromkeys(issues))


# ---------------------------------------------------------------------------
# 格式家族分类
# ---------------------------------------------------------------------------

_FAMILY_RULES: Tuple[Tuple[str, str], ...] = (
    (r"盘面|关键位|A[1357]\b|条件剧本|A7", "盘面"),
    (r"资金|数据解读|情报|A[246]\b|费率|持仓|温度计|数据故事", "资金/数据"),
    (r"事件|新闻|宏观|跨市场|日历|算账", "事件"),
    (r"手记|复盘|认错|^B\b|^E\b|周复盘", "复盘/手记"),
    (r"对话|^F\b", "对话"),
    (r"清单|纪律|新手|^D\b|^G\b", "清单/纪律"),
    (r"科普|误区|术语|机制|工具", "知识"),
    (r"问答|答疑|Q&A|提问", "问答"),
    (r"观点|人物|反驳|评论|爆料|吃瓜", "观点/爆料"),
    (r"对比|反常识|时间线|情景|三问|睡前|开盘前|一条新闻", "轻量骨架"),
)


def classify_format_family(format_type: Any) -> str:
    """把 format_type 文本粗分成格式家族，用于轮换与防雷同统计。"""
    s = str(format_type or "").strip()
    if not s:
        return "其他"
    for pattern, family in _FAMILY_RULES:
        if re.search(pattern, s, flags=re.I):
            return family
    return "其他"


# ---------------------------------------------------------------------------
# SQLite 读取与近期上下文
# ---------------------------------------------------------------------------

def _row_text(row: Any) -> str:
    for key in ("final_text", "draft_text", "summary", "first_hand_note"):
        try:
            val = row[key]
        except (KeyError, IndexError, TypeError):
            val = None
        if val and str(val).strip():
            return str(val).strip()
    return ""


def _clip(text: Any, limit: int = 120) -> str:
    s = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(s) <= limit:
        return s
    return s[: max(0, limit - 1)] + "…"


def _row_get(row: Any, key: str) -> Any:
    try:
        return row[key]
    except (KeyError, IndexError, TypeError):
        return None


def _sort_key(row: Any) -> Tuple[int, datetime, int]:
    """排序键：已发布/有时间线的帖子排前；未发布的 ready 帖子排后，避免未来 target_at 污染统计。"""
    status = str(_row_get(row, "status") or "")
    actual = _row_get(row, "actual_at")
    value = None
    if status == "ready" and not actual:
        marker = 0
        for key in ("target_at", "post_date", "created_at"):
            value = _row_get(row, key)
            if value:
                break
    else:
        marker = 1
        for key in ("actual_at", "target_at", "post_date", "created_at"):
            value = _row_get(row, key)
            if value:
                break
    dt = parse_datetime(value) if value else None
    rid = _row_get(row, "id")
    if dt is None:
        return (marker, datetime.min, int(rid or 0))
    try:
        key_dt = dt.replace(tzinfo=None)
    except Exception:  # noqa: BLE001
        key_dt = datetime.min
    return (marker, key_dt, int(rid or 0))


def _topic_keys(row: Any) -> List[str]:
    keys: List[str] = []
    tid = _row_get(row, "topic_id")
    title = _row_get(row, "topic_title")
    if tid is not None and str(tid).strip():
        keys.append(f"id:{str(tid).strip()}")
    if title is not None and str(title).strip():
        keys.append(f"title:{str(title).strip()}")
    return keys


def get_topic_usage(
    conn: sqlite3.Connection,
    *,
    statuses: Optional[Tuple[str, ...]] = None,
) -> Dict[str, int]:
    """统计各话题累计使用次数（key 为 ``id:<topic_id>`` / ``title:<title>``）。

    默认窗口为 :data:`TOPIC_USAGE_STATUSES`（计划之后所有未失败/未取消状态）。
    """
    if statuses is None:
        statuses = TOPIC_USAGE_STATUSES
    marks = ",".join("?" for _ in statuses)
    rows = conn.execute(
        f"SELECT id, topic_id, topic_title FROM posts WHERE status IN ({marks})",
        tuple(statuses),
    ).fetchall()
    counts: Dict[str, int] = {}
    for row in rows:
        for key in _topic_keys(row):
            counts[key] = counts.get(key, 0) + 1
    return counts


def topic_usage_count(
    conn: sqlite3.Connection,
    *,
    topic_id: Any = None,
    topic_title: Any = None,
    statuses: Tuple[str, ...] = TOPIC_USAGE_STATUSES,
    exclude_post_id: Optional[int] = None,
) -> int:
    """统计某话题在指定状态帖子中的累计使用次数（可按 id 或标题匹配）。"""
    tid = str(topic_id).strip() if topic_id not in (None, "") else ""
    title = str(topic_title).strip() if topic_title not in (None, "") else ""
    if not tid and not title:
        return 0
    marks = ",".join("?" for _ in statuses)
    rows = conn.execute(
        f"SELECT id, topic_id, topic_title FROM posts WHERE status IN ({marks})",
        tuple(statuses),
    ).fetchall()
    count = 0
    for row in rows:
        rid = _row_get(row, "id")
        if exclude_post_id is not None and rid is not None and int(rid) == int(exclude_post_id):
            continue
        rid_tid = str(_row_get(row, "topic_id") or "").strip()
        rid_title = str(_row_get(row, "topic_title") or "").strip()
        matched = False
        if tid and rid_tid and rid_tid == tid:
            matched = True
        elif title and rid_title and rid_title == title:
            matched = True
        if matched:
            count += 1
    return count


def get_recent_context(
    conn: sqlite3.Connection,
    limit: int = DEFAULT_RECENT_LIMIT,
    *,
    now: Any = None,
) -> Dict[str, Any]:
    """汇总最近已发布/已就绪帖子的上下文，供排期与写稿规避雷同。

    返回：
        recent_posts: 最近帖子清单（按时间倒序，最新在前；每项含 hook / format_family / ending）
        topic_usage: 各话题累计次数
        topic_usage_by_id / topic_usage_by_title: 分开的累计次数
        topic_usage_all: 统一状态窗口（:data:`TOPIC_USAGE_STATUSES`）的累计次数
        recent_endings: 最近 2 条结尾类型（'question'/'statement'，最新在前）
        recent_format_families: 最近 3 条格式家族（最新在前）
        recent_empty_position_count: 近 10 篇里正文/摘要含「空仓」的篇数
        latest_digest_memo: settings['latest_digest_memo'] 复盘结论（过期/为空时为空串）
        latest_digest_memo_at / latest_digest_memo_stale: 复盘生成时间与是否过期
    """
    try:
        limit_int = max(1, int(limit))
    except (TypeError, ValueError):
        limit_int = DEFAULT_RECENT_LIMIT

    rows = conn.execute(
        "SELECT id, post_date, status, actual_at, target_at, format_type, column_tag, "
        "topic_id, topic_title, ending_type, has_images, summary, first_hand_note, "
        "draft_text, final_text, content_id, created_at "
        "FROM posts WHERE status IN ('published', 'ready')"
    ).fetchall()
    ordered = sorted(rows, key=_sort_key, reverse=True)
    recent_rows = ordered[:limit_int]

    recent_posts: List[Dict[str, Any]] = []
    for row in recent_rows:
        text = _row_text(row)
        ending = normalize_ending(_row_get(row, "ending_type"), text)
        has_images = int(_row_get(row, "has_images") or 0)
        recent_posts.append({
            "id": int(_row_get(row, "id") or 0),
            "post_date": _row_get(row, "post_date"),
            "status": _row_get(row, "status"),
            "actual_at": _row_get(row, "actual_at"),
            "target_at": _row_get(row, "target_at"),
            "format_type": _row_get(row, "format_type"),
            "format_family": classify_format_family(_row_get(row, "format_type")),
            "column_tag": _row_get(row, "column_tag"),
            "topic_id": _row_get(row, "topic_id"),
            "topic_title": _row_get(row, "topic_title"),
            "ending_type": _row_get(row, "ending_type"),
            "ending": ending,
            "has_images": 1 if has_images else 0,
            "summary": _row_get(row, "summary"),
            "hook": extract_hook(text, HOOK_MAX_LEN),
            "tail": _clip(last_body_sentence(text), 60),
            "excerpt": _clip(text, 140),
        })

    # 话题累计次数（published + ready，展示用）
    by_id: Dict[str, int] = {}
    by_title: Dict[str, int] = {}
    merged_usage: Dict[str, int] = {}
    for row in ordered:
        tid = _row_get(row, "topic_id")
        title = _row_get(row, "topic_title")
        if tid not in (None, ""):
            key = str(tid).strip()
            by_id[key] = by_id.get(key, 0) + 1
            merged_usage[key] = merged_usage.get(key, 0) + 1
        if title not in (None, ""):
            key = str(title).strip()
            by_title[key] = by_title.get(key, 0) + 1
            if tid in (None, ""):
                merged_usage[key] = merged_usage.get(key, 0) + 1

    # 统一窗口（含计划/草稿/审稿中）
    usage_all = get_topic_usage(conn, statuses=TOPIC_USAGE_STATUSES)

    recent_endings = [p["ending"] for p in recent_posts[:2]]
    recent_families = [p["format_family"] for p in recent_posts[:3]]

    # 近 10 篇「空仓」出现次数
    recent_ten = ordered[:10]
    empty_count = 0
    for row in recent_ten:
        text = _row_text(row)
        if "空仓" in text:
            empty_count += 1

    # 复盘 memo 带过期判断（兼容没有时间戳的旧纯文本值）
    digest_memo = ""
    memo_at_raw = ""
    memo_stale = False
    try:
        digest_memo = dbmod.get_setting(conn, "latest_digest_memo", "") or ""
        memo_at_raw = dbmod.get_setting(conn, "latest_digest_memo_at", "") or ""
    except Exception:  # noqa: BLE001
        digest_memo = ""
        memo_at_raw = ""
    if digest_memo and memo_at_raw:
        memo_dt = parse_datetime(memo_at_raw)
        now_dt = parse_datetime(now) if now is not None else datetime.now(get_tz())
        if memo_dt is not None and now_dt is not None:
            try:
                age_hours = (now_dt - memo_dt).total_seconds() / 3600.0
                if age_hours > DIGEST_MEMO_TTL_HOURS:
                    memo_stale = True
                    digest_memo = ""
            except Exception:  # noqa: BLE001
                pass
    if len(digest_memo) > 1200:
        digest_memo = digest_memo[:1199] + "…"

    return {
        "recent_posts": recent_posts,
        "topic_usage": merged_usage,
        "topic_usage_by_id": by_id,
        "topic_usage_by_title": by_title,
        "topic_usage_all": usage_all,
        "recent_endings": recent_endings,
        "recent_format_families": recent_families,
        "recent_empty_position_count": empty_count,
        "recent_empty_position_window": len(recent_ten),
        "latest_digest_memo": digest_memo,
        "latest_digest_memo_at": memo_at_raw,
        "latest_digest_memo_stale": memo_stale,
    }


_ENDING_CN = {"question": "问句", "statement": "陈述"}


def format_recent_context_for_prompt(ctx: Dict[str, Any]) -> str:
    """把 get_recent_context 的结果压成紧凑文本，便于塞进 LLM prompt。"""
    lines: List[str] = []
    recent = ctx.get("recent_posts") or []
    if recent:
        lines.append("最近帖子（最新在前）：")
        for p in recent[:DEFAULT_RECENT_LIMIT]:
            when = p.get("actual_at") or p.get("target_at") or p.get("post_date") or ""
            ending_cn = _ENDING_CN.get(str(p.get("ending") or ""), str(p.get("ending") or ""))
            hook = p.get("hook") or ""
            if not hook:
                hook = _clip(p.get("summary") or p.get("excerpt") or "", HOOK_MAX_LEN)
            lines.append(
                f"- [{when}] {p.get('format_type') or '未标注格式'}"
                f"｜家族={p.get('format_family') or '其他'}"
                f"｜结尾={ending_cn}"
                f"｜配图={p.get('has_images')}"
                f"｜话题={p.get('topic_title') or '无'}"
                f"｜钩子={hook or '无'}"
                f"｜{_clip(p.get('summary') or p.get('excerpt') or '', 60)}"
            )
    else:
        lines.append("最近帖子：暂无记录。")

    endings = ctx.get("recent_endings") or []
    families = ctx.get("recent_format_families") or []
    endings_cn = [_ENDING_CN.get(str(e), str(e)) for e in endings]
    lines.append(f"最近2条结尾类型（最新在前）：{endings_cn or '无'}")
    lines.append(f"最近3条格式家族（最新在前）：{families or '无'}")
    lines.append(
        f"近 {ctx.get('recent_empty_position_window', 10)} 篇出现「空仓」："
        f"{ctx.get('recent_empty_position_count', 0)} 次"
    )

    usage = ctx.get("topic_usage_all") or ctx.get("topic_usage") or {}
    if usage:
        parts = [f"{k}={v}" for k, v in sorted(usage.items(), key=lambda kv: (-kv[1], kv[0]))[:30]]
        lines.append("话题累计使用次数：" + "，".join(parts))
    memo = str(ctx.get("latest_digest_memo") or "").strip()
    if memo:
        memo_at = str(ctx.get("latest_digest_memo_at") or "").strip()
        when = memo_at[:10] if memo_at else "日期未知"
        lines.append(f"历史复盘结论（{when}，仅作参考、不要当硬指令）：" + _clip(memo, 600))
    return "\n".join(lines)


def _alias_matches(alias: str, text: str) -> bool:
    if alias.startswith("(?<") or "\\" in alias:
        return bool(re.search(alias, text, re.I))
    return alias in text


def extract_asset_symbols(text: Any) -> List[str]:
    """按扩展资产别名提取文本涉及的资产代码（去重保序：加密主流 → 跨市场）。"""
    s = str(text or "")
    if not s.strip():
        return []
    out: List[str] = []
    for symbol, aliases in ASSET_ALIASES.items():
        if any(_alias_matches(a, s) for a in aliases):
            out.append(symbol)
    return out


def _count_alias_hits(symbol: str, text: str) -> int:
    total = 0
    for alias in ASSET_ALIASES.get(symbol, ()):
        if alias.startswith("(?<") or "\\" in alias:
            total += len(re.findall(alias, text, re.I))
        elif alias in text:
            total += text.count(alias)
    return total


def detect_primary_asset(text: Any, hook: Optional[str] = None) -> Optional[str]:
    """判断正文主资产（BTC/ETH/SPX/NDX/GOLD/OIL/DXY/US10Y 等）；无明显资产返回 None。

    计分：正文出现次数 + 首句钩子权重 ×2；同分按 ASSET_ALIASES 声明顺序稳定取舍。
    """
    raw = str(text or "")
    body = strip_tail_tags_and_disclaimer(raw) if raw.strip() else ""
    if not body.strip():
        body = raw
    hook_text = hook if hook is not None else extract_hook(body, HOOK_MAX_LEN)
    best: Optional[str] = None
    best_score = 0
    for symbol in ASSET_ALIASES.keys():
        score = _count_alias_hits(symbol, body) + 2 * _count_alias_hits(symbol, str(hook_text or ""))
        if score > best_score:
            best_score = score
            best = symbol
    return best


def extract_topic_tags(text: Any) -> List[str]:
    """按规则提取题材标签（宏观/美股/黄金/原油/ETF/期权/链上/监管/AI/稳定币）。"""
    s = str(text or "")
    if not s.strip():
        return []
    out: List[str] = []
    for tag, pattern in TOPIC_TAG_PATTERNS.items():
        if re.search(pattern, s, re.I):
            out.append(tag)
    return out


def normalize_column_tag(raw: Any) -> Optional[str]:
    """把栏目名归一化为低频栏目白名单；无法识别返回 None。"""
    s = str(raw or "").strip()
    if not s:
        return None
    if "LinLey" in s or "linley" in s.lower() or "风控笔记" in s:
        return COLUMN_TAG_RISK_NOTE
    if "周数据复盘" in s or ("周" in s and "数据复盘" in s) or "周度数据复盘" in s:
        return COLUMN_TAG_WEEKLY_REVIEW
    return None


def column_tag_weekly_limit(column_tag: Any) -> Optional[int]:
    """返回低频栏目的每周上限；未登记栏目返回 None。"""
    key = normalize_column_tag(column_tag)
    if not key:
        return None
    cfg = LOW_FREQ_COLUMNS.get(key) or {}
    try:
        return int(cfg.get("max_per_week"))
    except (TypeError, ValueError):
        return None


def count_column_tag_usage(
    conn: sqlite3.Connection,
    column_tag: Any,
    *,
    days: int = 7,
    ref_date: Any = None,
    statuses: Optional[Tuple[str, ...]] = None,
) -> int:
    """统计某栏目名在参考日期前 days 天窗口内的已计划/已发布次数。"""
    tag = normalize_column_tag(column_tag) or str(column_tag or "").strip()
    if not tag:
        return 0
    try:
        days_int = max(1, int(days))
    except (TypeError, ValueError):
        days_int = 7
    ref_dt = parse_datetime(ref_date) if ref_date not in (None, "") else None
    if ref_dt is None:
        try:
            ref_dt = datetime.now(get_tz())
        except Exception:  # noqa: BLE001
            ref_dt = datetime.now()
    try:
        ref_day = ref_dt.date()
    except Exception:  # noqa: BLE001
        ref_day = None
    if ref_day is None:
        return 0
    start_day = ref_day - timedelta(days=days_int)
    use_statuses = statuses or TOPIC_USAGE_STATUSES
    marks = ",".join("?" for _ in use_statuses)
    try:
        rows = conn.execute(
            f"SELECT post_date, actual_at, target_at, created_at, column_tag "
            f"FROM posts WHERE status IN ({marks})",
            tuple(use_statuses),
        ).fetchall()
    except Exception:  # noqa: BLE001
        return 0
    count = 0
    for row in rows:
        row_tag = normalize_column_tag(row["column_tag"]) or str(row["column_tag"] or "").strip()
        if row_tag != tag:
            continue
        raw_date = None
        for key in ("post_date", "actual_at", "target_at", "created_at"):
            val = row[key] if key in row.keys() else None
            if val:
                raw_date = val
                break
        dt = parse_datetime(raw_date) if raw_date else None
        try:
            day = dt.astimezone(ref_dt.tzinfo).date() if dt is not None and ref_dt.tzinfo else (dt.date() if dt is not None else None)
        except Exception:  # noqa: BLE001
            day = dt.date() if dt is not None else None
        if day is None:
            continue
        if start_day < day <= ref_day:
            count += 1
    return count


__all__ = [
    "BUILTIN_CORE_RULES",
    "DISCLAIMER_STANDARD",
    "DISCLAIMER_NOTE_B",
    "DISCLAIMER_VARIANTS",
    "DISCLAIMER_CORE_PHRASES",
    "AVOID_TOPIC_IDS",
    "TOPIC_USAGE_STATUSES",
    "AI_FLAVOR_TERMS",
    "DEFAULT_RECENT_LIMIT",
    "HOOK_MAX_LEN",
    "COLUMN_TAG_RISK_NOTE",
    "COLUMN_TAG_WEEKLY_REVIEW",
    "LOW_FREQ_COLUMNS",
    "ASSET_ALIASES",
    "TOPIC_TAG_PATTERNS",
    "extract_asset_symbols",
    "detect_primary_asset",
    "extract_topic_tags",
    "normalize_column_tag",
    "column_tag_weekly_limit",
    "count_column_tag_usage",
    "load_writing_guidelines",
    "get_recent_context",
    "get_topic_usage",
    "topic_usage_count",
    "classify_format_family",
    "normalize_ending",
    "format_recent_context_for_prompt",
    "strip_tail_tags_and_disclaimer",
    "last_body_sentence",
    "extract_hook",
    "is_note_b_format",
    "disclaimer_variant_for_format",
    "detect_disclaimer_variant",
    "check_disclaimer",
    "find_forbidden_outreach",
    "find_imperative_trade",
    "find_redline_finance",
    "find_ai_flavor",
    "extract_cash_tags",
    "extract_hash_tags",
    "find_irrelevant_cash_tags",
    "detect_qa_style",
    "is_settlement_window",
    "is_gossip_content",
    "relative_time_issues",
]
