# 发帖 SOP：从「帮我写一篇 X，Y 点发」到发布完成

> 适用：用户在（新）会话里说「帮我写一篇关于 X 的帖子，23:17 发」之类的话。所有命令在 `D:\Project\okx` 下执行（Git Bash）。
> 配套：`docs/content-strategy.md`（方向与合规）、`docs/writing-style-analysis.md` §7（模板 A1–A7 / B / C / D / E / F / G）、`_research/style/published.md`（已发记录）。

## 0. 先决条件（花 30 秒检查）

| 项 | 怎么查 | 挂了怎么办 |
|---|---|---|
| 代理 `127.0.0.1:7897` | `curl -s -m 10 -x http://127.0.0.1:7897 "https://www.okx.com/api/v5/market/ticker?instId=BTC-USDT"` | 请用户启动 Clash Verge；直连 DNS 会失败 |
| Agent Chrome CDP `127.0.0.1:9333` | `curl -s --max-time 2 http://127.0.0.1:9333/json/version` | `bash ~/.local/bin/browser-harness-chrome`（约 5 秒就绪，登录态在 profile 里保留） |
| 登录态 / 发帖权限 | `python -m orbit whoami` → 看「可通过 OrbitGuard 门禁，可发帖 ✅」 | 需用户在 Agent Chrome 窗口里扫码登录 |
| 时间 | `date '+%Y-%m-%d %H:%M:%S'` | 本机即 UTC+8 |

## 1. 选题 & 选格式（每次必做）

1. **看自己最近 1–2 条**：`python -m orbit timeline 913845612310216704`（LinLey 的 authorId）或 `_research/style/published.md`，记下用了哪个变体（A1–A7 / B / C…）、有没有配图。
2. **选模板**：
   - 默认 **模板 A 系列**；只有用户明确说「分析我的持仓」且确有真实持仓时才用 **B**。
   - 在 `docs/writing-style-analysis.md` §7 的 A1–A7 里挑一个**和最近 1–2 条不同**的（A1 关键位速评 / A2 `▍` 资金面速评 / A3 条件剧本「如果…就…」 / A4 情报读数 / A5 数据+一句话快评 / A6 问题标题+自我限定 / A7 关键位清单+盯两条）；按当下行情选，拿不准用 A1。**空仓一律写「空仓计划」并带止损**。
   - 配图：一般 **1–2 张**，**偶尔不加**（保持有时加、有时不加）。上一条加了图，这条可以考虑不加或换一种图。
3. **选题来源**（用户没指定题目时自己定；**动笔前先按 `docs/topic-radar-and-content-mix.md` 跑一遍新闻雷达**）：
   - **先看有没有大事件**：话题榜、热帖、外部新闻 RSS（Cointelegraph / The Block）、宏观日历（央行决议、期权到期、CPI 等）→ 有影响 BTC/ETH 且没写过的大事件 → 写「事件解读 + 预判」（事实带日期来源 → 算账/反面 → 我的判断 + 如果…就… → 接下来盯什么）；
   - 没有 / 已写过 → 常规盘面（A1–A7 轮换）或换成「其他内容」类型（事件算账 / 数据解读 / 科普 / 反问对话体 / 新手清单 / 答疑 Q&A / 宏观联动 / 周复盘……见 `topic-radar-and-content-mix.md` §3）；
   - `python -m orbit topics --size 20` 话题榜（看描述字段里的当日热点）；
   - `python -m orbit topic <话题id> --size 8` 热门帖 / `--latest` 最新帖；`python -m orbit search BTC --size 25`（也可搜 ETH）——看头部作者在写什么、用什么数据；
   - 宏观/新闻：重大事件（央行决议、ETF 资金流、监管、期权到期、矿工收入、大额爆仓等），必须与 BTC/ETH 交易或风险扯得上关系。

## 2. 取实时数据（写进正文的数字都要能复现）

用 OKX 公开行情接口（经代理 curl，urllib 直连会被 403）：

```bash
# 现价 / 24h 涨跌 / 24h 高低
curl -s -x http://127.0.0.1:7897 "https://www.okx.com/api/v5/market/ticker?instId=BTC-USDT"
# 4h K 线（升序后取 close 算 MA20 / MA60 / RSI14）
curl -s -x http://127.0.0.1:7897 "https://www.okx.com/api/v5/market/candles?instId=BTC-USDT&bar=4H&limit=100"
# 1h K 线：最近 24 根成交量 vs 前 24 根 → 「量少 x%」
curl -s -x http://127.0.0.1:7897 "https://www.okx.com/api/v5/market/candles?instId=BTC-USDT&bar=1H&limit=30"
# 资金费率 / 持仓量（U 本位永续）
curl -s -x http://127.0.0.1:7897 "https://www.okx.com/api/v5/public/funding-rate?instId=BTC-USDT-SWAP"
curl -s -x http://127.0.0.1:7897 "https://www.okx.com/api/v5/public/open-interest?instType=SWAP&instId=BTC-USDT-SWAP"
```

- 参考脚本：本会话用过的计算方式（4h MA20/MA60、Wilder RSI14、滚动 24h 量对比、15m 今晚低点）可在 `drafts/` 里找同类草稿对照；`BTC-USDT` 与 `ETH-USDT` 各算一遍。
- 爆仓 / ETF 流等拿不到实时接口的：从星球最新帖或新闻里找，**注明日期与口径**，并尽量用第二个来源交叉验证；拿不准就不写进正文。
- 盘口挂单（`books-full` 只能看到买卖各 4,000 档，深度有限）无法验证的「卖单墙」金额不要写。

## 3. 写稿

- 写到 `drafts/YYYY-MM-DD-<slug>.md`（UTF-8，单行段落用 `\n` 分隔）。
- 硬指标：**≤500 字**（`len(text)`，含标点、emoji、空格）；`$币种 ≤3`、`#话题 ≤1`，标签必须原样出现在正文里；结尾必须有「⚠️ 个人观点，不构成投资建议，盈亏自负。」（模板 A 统一用这句）。
- 模板 A 必备要素：现价/区间（或等价数字）、阻力位+意义、支撑位+失效条件（破了…就作废）、「我」的看法、带止损的「空仓计划」、一段数据解读、一个具体问题、标签行、风险提示。
- 合规：不写「稳赚/必涨/包回本」；不编造收益/持仓；不 @ 无关账号；不诱导点赞关注互关。
- 写完先 dry-run：
  ```bash
  python -m orbit post --text-file drafts/<file>.md --cash-tag BTC --cash-tag ETH \
    --topic '<话题标题原文>' [--image drafts/img/<file>.png ...] --dry-run
  ```
  检查：① 没有「参数错误」；② `hashTagList[0].activityKey` 不是空串（`--topic` 会自动按标题在话题榜反查话题 id；查不到会打印警告，可加 `--topic-id <id>`）；③ `imageList` 条数与文件正确；④ 没有 `非交互环境…` 之外的问题。

## 4. 截图（自己决定要不要加、加几张）

- 用 browser-harness + Agent Chrome（`BH_OWNER=claude`，新标签归自己，不会碰发帖用的 `okx` 标签）：`~/.local/bin/browser-harness.exe <<'PY' … PY`（Python 片段里用 `new_tab(url)` / `goto_url(url)` / `wait_for_load()` / `js("…")` / `capture_screenshot(path)`；`sleep` 要 `import time; time.sleep(n)`）。
- **只截公开信息**：CoinGecko 的 `/en/coins/bitcoin`、`/en/coins/ethereum`（首选，24H 走势图清楚）、新闻媒体标题页等。**不截**账户/持仓/资产/交易面板页面；不伪造截图；不用别人帖子的图。
- CoinGecko：首次有 Cookie 同意弹窗（点掉后才能渲染/截图），导航后等 4 秒 + `window.scrollTo(0, 520)` 再等 3 秒，图表区域才在视口里；用 `document.querySelectorAll('svg, canvas').length > 0` 判断图表已渲染，截完用 Read 看一眼。
- OKX 的 `trade-spot` 页在 Agent Chrome 里图表加载不出来（且带交易面板），不要用。
- 存 `drafts/img/YYYY-MM-DD-<描述>.png`；`--image` 最多 4 张、单张 ≤10MB；上传在 `--yes` 时自动走 presign→PUT（不是 dry-run 占位）。
- 截图数字要与正文同一时点（发布前重截或核对；轻微价差可接受）。

## 4.5 插件卡（pluginList，可选；短帖前端限 1 个）

短帖可带 1 个插件卡（`trade_feed_general_tips_plugin_max = 1`），发布时作为 `pluginList` 数组提交，CLI 用 `--plugin-file <json>` 传入（文件是 pluginList 数组）。账号 `publishPermission.pluginConfig` 含 `futures, spot, bots, chart, prediction, sfp, option, events, KLine`。

| 卡片 | pluginList type | 能不能用 / 怎么来 |
|---|---|---|
| 价格预测卡（OKX 预测小程序「XX 会触及哪些价格？」） | `prediction` | **可以程序化加**。metaData 是 `{cardSubType:"event_multi"/"event_binary", currencyMode, dataMode:"REALTIME", deepLink, enTitle, eventInfo:{eventId, eventTitle, cardStatus, category, heroImage, marketCount, hiddenMarketCount, markets:[{marketId, marketTitle, probability(基点, 1700=17%), cardStatus, resolveResult, resolvedOutcome, shortQuestion, yesOutcomeName}], mutuallyExclusive, totalVolume, tradingEndTime}, pluginDateTime, schemaVersion:"2"}`。取数方法：在星球帖子（`python -m orbit search BTC --size 30`，找 `pluginInfo` 里 `type=prediction` 的最新帖）读详情接口拿现成的 `pluginInfo[0].metaData`，把 `pluginDateTime` 改成当前毫秒、`eventInfo.cardStatus` 必须是 `active`；写进 `drafts/plugin_prediction_<eventId>.json`：`[{type:"prediction", createTime:"<ms>", metaData:"<JSON字符串>", deepLink:"okx://exchange/miniapp?appid=okluapredictions&pageurl=/detail&eventId=<id>&pageanim=push", minVersion:"6.190.0"}]`。可用草稿接口 `save_draft` 先试（会返回 code 0），测试草稿用 `POST /priapi/v5/content/ugc/deleteDraft/{draftId}` 删除。 |
| 交易信息 / 持仓卡（「BTCUSDT 永续 100x 买入 持仓中」） | `futures`（或 `spot`） | **需要用户真实持仓快照**（方向、杠杆、开仓价、标记价、盈亏、posId、mgnMode、deepLink 等）。空仓不能做、不可伪造；编辑器只会列真实持仓。用户真有持仓时让其在 App 编辑器里手动加，或届时再读账户持仓构造。 |
| 策略卡（现货网格 / DCA 等） | `bots` | 普通账号的 bots 卡来自**自己正在运行的策略/机器人**快照（algoId、instIds、botType、pnl…）。没有运行策略就挂不了；「OKX 产品精选」那种带「回测年化收益率/使用策略」的是 `bot_recommendation_card`（官方/产品账号的推荐模板卡），普通账号一般不可用。 |

注意：发帖内容里不要写「预测卡说必涨」之类的话；预测卡里的概率是市场报价，不是我们的观点。

**预测卡「何时加、何时不加」策略**（用户 2026-12-19 要求：有时加、不一定加、绝不每条都加）：
- **加**：星球上有 active、未结算且币种/时间窗对得上的预测事件（BTC 帖配 BTC 事件）；距 `tradingEndTime` ≥ 6 小时；帖子是价格/关键位/突破类题材（A1/A2/A3/A6/A7）；**上一条没有预测卡**。
- **不加**：上一条已加过（严格不连续）；没有匹配的 active 事件；事件 < 6 小时到期或已结算；非价格题材（B/C/D/E/F/G）；拿不到真实 metaData。
- 上限：预测卡出现频率 ≤ 约一半帖子；与「配图/不配图」的节奏彼此独立，让「有图/无图 × 有卡/无卡」四种组合自然轮换。
- 需在汇报草稿时写明本次「加/不加预测卡」及理由。

**持仓卡自动化所需数据**（用户以后有真实持仓时）：需要账户只读持仓快照——`instId`、`posSide/side`、`leverage`、`entryPrice`、`markPrice`、`pnl/pnlRate`、`mgnMode`、`posId`、`openTime`，以及币种图标与 `deepLink`。这些只能来自用户真实账户（项目红线：不进入交易/资产/账户，除非用户明确授权读取）；现货持仓卡同理（type `spot`）。

## 5. 定时到点发布

1. 用后台任务等到目标时间（到点会自动唤醒）：
   ```bash
   PYTHONIOENCODING=utf-8 python -c "
   import datetime,time
   now=datetime.datetime.now(); target=now.replace(hour=23,minute=17,second=5,microsecond=0)
   if target<=now: target+=datetime.timedelta(days=1)
   time.sleep(max(0,(target-now).total_seconds())); print('到点:', datetime.datetime.now().strftime('%H:%M:%S'))"
   ```
   （`Bash` 工具的 `run_in_background: true`；改时间就先 TaskStop 旧任务再开新的。）
2. **到点后先复核，再发**：
   - 重新拉一次行情/指标/资金面，和草稿里的数字逐项对比；
   - 看一眼话题榜/最新帖/新闻有无影响正文的事实变化；
   - 偏差小（±0.3% 以内、不触发关键位）→ 直接发并在汇报里说明更新了哪些数字；偏差大（价格已破关键位、数据明显变了）→ 更新正文（必要时换角度/重截 K 线图），重新 dry-run 后发，并在汇报里写清改了什么；
   - 距上一条发布 ≥15 分钟（`publishPermission.minTimeInterval = 15`）。
3. 发布：
   ```bash
   python -m orbit post --text-file drafts/<file>.md --cash-tag BTC --cash-tag ETH \
     --topic '<话题标题原文>' [--image drafts/img/<file>.png] --yes
   ```
   输出末尾应是 `"ok": true`。
4. **回读确认**（时间线/搜索有几十秒延迟，等 10–20 秒）：
   ```bash
   python -m orbit timeline 913845612310216704
   ```
   拿到 `contentId` → 用只读详情接口确认 `imageList`、`tagList.cashTagList`、`tagList.hashTagList[].activityKey`、发布时间。
5. **登记**：在 `_research/style/published.md` 追加一行（时间 / contentId / 变体 / 摘要 / 话题 / 配图 / 链接），并在回复里给用户：链接、正文、用了哪个变体、配了几张图、发布前复核改了哪些数字。
6. 发布后 24h/72h 可回读浏览/赞/评补进表格；发布后 1–2 小时留意评论区（有评论要回复）。

## 6. 红线

- `post` / `article` 是公开且不可撤销的动作：只在用户明确说「发 / 帮我发 / 到点发」后才执行；`--yes` 前确认上面每一步。
- 绝不编造数字、收益、持仓截图；绝不写「稳赚/必涨」。
- 不连续用同一个变体；不连续两条配图形式一模一样。
