# 发帖 SOP：从「帮我写一篇 X，Y 点发」到发布完成

> 适用：用户在（新）会话里说「帮我写一篇关于 X 的帖子，23:17 发」之类的话。所有命令在 `D:\Project\okx` 下执行（Git Bash）。
> 配套：`docs/format-library.md`（格式库/模板轮换）、`docs/topic-radar-and-content-mix.md`（写前雷达）、`docs/content-strategy.md`（方向与合规）、`docs/writing-style-analysis.md` §7（模板 A1–A7 / B–G）、`_research/style/published.md`（已发记录）。

## 0. 先决条件（花 30 秒检查）

| 项 | 怎么查 | 挂了怎么办 |
|---|---|---|
| 代理 `127.0.0.1:7897` | `curl -s -m 10 -x http://127.0.0.1:7897 "https://www.okx.com/api/v5/market/ticker?instId=BTC-USDT"` | 请用户启动 Clash Verge；直连 DNS 会失败 |
| Agent Chrome CDP `127.0.0.1:9333` | `curl -s --max-time 2 http://127.0.0.1:9333/json/version` | `bash ~/.local/bin/browser-harness-chrome`（约 5 秒就绪，登录态在 profile 里保留） |
| 登录态 / 发帖权限 | `python -m orbit whoami` → 看「可通过 OrbitGuard 门禁，可发帖 ✅」 | 需用户在 Agent Chrome 窗口里扫码登录 |
| 时间 | `date '+%Y-%m-%d %H:%M:%S'` | 本机即 UTC+8 |

## 1. 发前回看 & 选题 & 选格式（每次必做）

1. **发前回看上一条（内容层，B5；2026-12-19 新增）**：
   - 看最近 1–2 条：`python -m orbit timeline 913845612310216704 --full`（LinLey 的 authorId）或 `_research/style/published.md`；记下主题/事件、关键位/数据、结论方向、开头钩子、结尾类型（问句/陈述）、分段/模板、话题标签、配图、预测卡。
   - 查上一条状态：`python -m orbit detail <contentId>` 看 `reviewState`（1 审核中 / 2 通过 / 3 拒绝）；`python -m orbit comments <contentId>` 或 App 看评论区（有无纠错、质疑、辱骂灌水）。
   - 判断是否「类似」：同事件或同核心判断 / 同一组关键位 / 同一种开头钩子 / 同一种结尾 / 同模板连用。
   - **需要人为干预的触发**：reviewState≠2 / 评论指出硬伤 / 被证伪 / 当事人要求删 / 漏打码 / 大量负评灌水 / 与上一条高度相似。
   - **动作**：上一条有问题→评论区更正 / 删帖（按 §5 发后值守）/ 联系客服；新帖→换角度、换题材、改钩子、换结构、改结尾、推迟或不发；结果记进 `_research/style/published.md`（评论处置/人为干预列）。
2. **选格式**：
   - **盘面类**默认模板 A 系列；其他类型（事件/新闻/数据/科普/爆料/手记/问答/对话/清单等）按内容选 `docs/format-library.md`（格式库）或 `docs/writing-style-analysis.md` §7 的 B/C/D/F/G 等；只有用户明确说「分析我的持仓」且确有真实持仓时才用 **B**。
   - 在 A1–A7 里挑一个**和最近 1–2 条不同**的（A1 关键位速评 / A2 `▍` 资金面速评 / A3 条件剧本「如果…就…」 / A4 情报读数 / A5 数据+一句话快评 / A6 问题标题+自我限定 / A7 关键位清单+盯两条）；按当下行情选。**A1–A7 是工具箱，不是每条必套的模子**；别连着 3 条以上都是同一种（盘面/事件/爆料…）；最近 2 条不重复同一子模板、不重复结尾类型。
   - **空仓口径**：空仓可写可不写。写就写「计划（空仓）」或「我空仓，只是计划」并带止损；不写时不得用已成交/持仓口吻，不得挂持仓卡（futures/spot），不得编造持仓/收益/经历。
   - 配图：一般 **1–2 张**，**偶尔不加**（保持有时加、有时不加）。上一条加了图，这条可以考虑不加或换一种图；同一张图不重复使用。
3. **选题来源**（用户没指定题目时自己定；**动笔前先按 `docs/topic-radar-and-content-mix.md` 跑一遍雷达**）：
   - **内容类型掺着来，不排先后**：有对当前行情或市场有重大冲击的重点内容（政策/监管、ETF/资金面、安全/协议、机构/巨头、宏观数据等，见 radar §1.2）就优先写「事件解读 + 预判」；没有就盘面 / 数据 / 科普 / 爆料 / 手记 / 问答 / 清单等换着来。**别连着 3 条以上都是同一种**；**不设每周条数**。
   - `python -m orbit topics --size 20` 话题榜（看描述字段里的当日重点/热点）；
   - `python -m orbit topic <话题id> --size 8` 热门帖 / `--latest` 最新帖；`python -m orbit search BTC --size 25`（也可搜 ETH）——看头部作者在写什么、用什么数据；
   - 外部新闻 RSS（Cointelegraph / The Block）、宏观日历（央行决议、期权到期、CPI 等）、**X/推特热搜与 CoinGecko trending**（命令与相关性三环见 radar §4）；
   - 爆料/吃瓜素材（radar §3.1：星球热帖、X KOL / 链上异动、用户截图；核实不了不发）；
   - 宏观/新闻必须与 BTC/ETH 交易或风险扯得上关系；纯政治/体育/娱乐不写。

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
- 爆仓 / ETF 流等拿不到实时接口的：从星球最新帖或新闻里找，**尽量注明日期与口径**，尽量用第二个来源交叉验证。**数字与来源口径（2026-12-19 用户确认）**：硬数据（现价/时间戳、关键位、止损、涨跌幅、费率、持仓量、MA/RSI、ETF 净流入、爆仓额、已发生的新闻数字）必须准确可复现；「可能/也许/大概/左右」只用于主观判断/方向/非核心量级，偶尔用、不通篇模糊；新闻数字「日期+来源」最好都有、只有一个也行，都没有可用「风声/听说/据传」但仅限非指控/非重大事实/非核心数字的氛围性内容并写明是传闻；对具体账户/个人的行为定性、仓位/收益数字、政策/监管/上币/被盗等重大事件必须核实（可复现数据或带日期+来源的公开报道/官方公告），**核实不了就不发**。
- 盘口挂单（`books-full` 只能看到买卖各 4,000 档，深度有限）无法验证的「卖单墙」金额不要写。

## 3. 写稿

- 写到 `drafts/YYYY-MM-DD-<slug>.md`（UTF-8，单行段落用 `\n` 分隔）。
- 硬指标：**≤500 字**（JS UTF-16 码元，约等于 500 个汉字/英文字符；以 dry-run 打印为准）；`$币种 ≤3`、`#话题 ≤1`，标签必须原样出现在正文里；**同一个 `#话题` 在本账号累计挂过 1–2 篇就换**（就蹭一两次流量；先看 `_research/style/published.md` 已用记录，发前 `python -m orbit topics --size 20` 挑贴合本条的；遮住话题标题看正文有没有回应，不贴合宁可不挂/换别的）；结尾必须有风险提示句：普通帖（A/C/D/E/F/G）用「⚠️ 个人观点，不构成投资建议，盈亏自负。」，手记 B 用「⚠️ 以上为个人交易记录与感悟，不构成投资建议，盈亏自负。」。
- **盘面 A 类要素**（只对盘面类要求，不是所有帖子通用）：现价/区间（或等价数字）、阻力位+意义、支撑位+失效条件（破了…就作废）、「我」的看法、我的计划 + 止损（空仓可写可不写：写就写「计划（空仓）」或「我空仓，只是计划」并带止损；不写不得用已成交/持仓口吻）、一段数据解读、标签行、风险提示。**结尾提问可选**：想问就问，不想问自然停住；最近 2 条里问过（问号收尾）→ 这条不再以问号结尾；不硬造金句、不硬凑总分总、不写「评论区说说你的剧本」。
- **其他类型**（事件 C、科普/清单 D、手记 B、对话 F、爆料 §3.1、答疑/复盘等）按格式库 `docs/format-library.md` 与 `docs/writing-style-analysis.md` §7 各自的模板写，**不硬凑 A 的要素**；事件类写「事实（尽量日期+来源）→ 跟 BTC/ETH 的关系 → 我的判断 → 所以怎么做」。
- **具体交易推荐口径**：统一写第一人称条件计划（「我的计划是…如果…我就…，错了就…」），不写祈使句（「可以买 / 建议 / 轻仓试多」作命令）、不写「目标赚 xx%」、「目标 47,478」改成「先看 / 下一档看」、不写「跟我做 / 带单 / 抄作业」；带失效条件 + 止损 + 风险提示。
- **相对时间词（用户 2026-12-19 晚确认：可以多用、更拟人）**：「今晚 / 今天 / 明天 / 明早 / 昨天 / 本周 / 下周 / 周末」这类词**鼓励多用**，绝对时间（「12-19 21:00」）可以少用；像真人说话就行。它们只在发布当天有效：跨零点或改期时，把指错的词换掉（今晚→昨晚 / 12-19 晚；明天→12-20 早上）即可，不用全部改成绝对时间；到点复核顺手核对一遍。
- **一手素材**：每篇尽量有 1 处真实细节（几点看的盘、为什么空仓、上次哪条判断错了——要能对上 published.md；没有真实素材就不硬编，用公开数据 + 自己的判断）。
- 合规：不写「稳赚 / 必涨 / 包回本 / 保证收益」；不编造数字、收益、持仓、经历；不嘲讽、不挑衅；不 @ 无关账号；不诱导点赞关注互关；不写站外联系方式 / 链接 / 二维码；完整红线见 §6 与 `docs/content-strategy.md` §6。
- 写完先跑 lint + dry-run：
  ```bash
  python -m orbit lint --text-file drafts/<file>.md
  python -m orbit post --text-file drafts/<file>.md --cash-tag BTC --cash-tag ETH \
    --topic '<话题标题原文>' [--topic-id <id>] [--image drafts/img/<file>.png ...] [--plugin-file drafts/plugin_<...>.json] --dry-run
  ```
  检查：① lint 无「错误」（提醒逐条看）；② 没有「参数错误」；③ `hashTagList[0].activityKey` 不是空串（`--topic` 会自动按标题在话题榜反查话题 id；查不到会打印警告——**不要只靠警告**，改用 `--topic-id <id>`，否则标签会被服务端丢掉）；④ `imageList` 条数与文件正确；⑤ 相对时间词逐词核对；⑥ 预测卡 `cardStatus=active`、`tradingEndTime` 距发布 ≥6 小时、命题与本文关键位贴（不贴宁可不加）；⑦ 没有 `非交互环境…` 之外的问题。

## 3.5 发布前唯一检查表（2026-12-19 合并版）

> 本表是唯一检查表（原 content-strategy §10、writing-style §11、topic-radar §5 已删并指向这里）。配合 `python -m orbit lint --text-file drafts/<file>.md` 一起用。

### A. 发前回看上一条（B5）
- [ ] 看了最近 1–2 条的主题/事件、关键位/数据、结论方向、开头钩子、结尾类型、模板/分段、话题标签、配图、预测卡？
- [ ] 查了上一条 `reviewState`（应=2）与评论区（有无纠错 / 质疑 / 辱骂灌水）？
- [ ] 判断是否「类似」（同事件或同核心判断 / 同一组关键位 / 同一种开头钩子 / 同一种结尾 / 同模板连用）？
- [ ] 需要人为干预吗（reviewState≠2 / 被指出硬伤 / 被证伪 / 当事人要求删 / 漏打码 / 大量负评灌水 / 与上一条高度相似）？若要：上一条→评论更正 / 删帖（先确认本周还有别的通过审核原创帖在线）/ 联系客服；新帖→换角度 / 换题材 / 改钩子 / 换结构 / 改结尾 / 推迟或不发。结果记 published.md。

### B. 通用（每条都查）
- [ ] Crypto 原创；有自己的判断（「我的看法 / 我判断 / 我的计划」）与失效条件；有具体数字或可核验事实？
- [ ] 真实：没有编造数字、收益、持仓、经历；一手细节是真实发生的（没有就不硬编）？
- [ ] **去 AI 味过了吗**（`writing-style-analysis.md` §6.4 读一遍：无对仗排比/生造词/标签式小标题/套话/过度 emoji；第一人称、句子长短不齐；像交易员在群里随手打字）？
- [ ] 不嘲讽、不挑衅（不写活该/韭菜/小丑/无依据的骗子）？
- [ ] **结尾跟最近两条一样吗**：最近 2 条问过（问号结尾）→ 这条不再以问号结尾；不硬造金句；不硬凑总分总；不写「评论区说说你的剧本」？
- [ ] 没写具体交易推荐：第一人称条件计划（「如果…就…」），没有「可以买 / 建议 / 轻仓试多」命令句、没有「目标赚 xx%」、没有「跟我做 / 带单」？
- [ ] 相对时间词是否和发布日对得上（今晚/今天/明天/明早/昨晚/本周/下周/周末；跨天了就把指错的词改掉）？
- [ ] 风险提示句正确（普通帖「⚠️ 个人观点，不构成投资建议，盈亏自负。」；手记 B「⚠️ 以上为个人交易记录与感悟，不构成投资建议，盈亏自负。」）？
- [ ] 无红线词：稳赚 / 必涨 / 包回本 / 保证收益；无诱导互动/关注话术；无站外联系方式 / 链接 / 二维码 / 邀请码 / 返佣；无辱骂煽动；无隐私（UID / 电话 / 钱包地址 / 合约地址等）？
- [ ] 标签：`$币种 ≤3`、`#话题 ≤1`，正文原样出现；话题与本条相关（遮住话题标题看正文有没有回应）；**同一话题本账号累计 1–2 篇就换**（查 published.md 已用记录）？
- [ ] 字数 ≤500（JS UTF-16，dry-run 为准）；`python -m orbit lint` 无错误；`--dry-run` 通过且 `activityKey` 非空、`imageList` 正确？
- [ ] **话题来源和相关性三环过了吗**：话题来源（事件 / 爆料 / 热搜 / 常规 / 其他）写明了吗？热搜词 → 具体政策/事件 → 对加密的影响，三环缺一就换题/不写？
- [ ] **这条该不该换非盘面**：最近 3 条是不是都同一种（盘面 / 事件 / 爆料）？别连着 3 条以上同一种；按格式库 `docs/format-library.md` 轮换（最近 2 条不重复同一子模板、不重复结尾类型）？

### C. 类型分支（按本条类型选一）
- [ ] **盘面 A 类**：现价/区间、阻力位+意义、支撑位+失效条件、「我」的看法、我的计划+止损（空仓可写可不写；不写不得用持仓口吻）、一段数据解读。
- [ ] **事件 / 新闻类**：事实（日期+来源；只有其一也可；无来源只用「风声/听说」限非指控/非重大/非核心并写明传闻）→ 跟 BTC/ETH 的关系 → 我的判断 → 所以怎么做；不硬凑 A 要素。
- [ ] **爆料 / 吃瓜类**：① 彻底打码（昵称、头像、UID、钱包/合约地址、订单号/仓位ID、tx hash、API/子账户名、真实姓名/机构/工牌/办公地、第三人、余额+开仓价+时间组合）；② 出处不写 @ / 不贴链接 / 不写对方账号名，写「X 上流传的截图，12-19 下午」；③ 问事不问人（不写「你敢跟吗/跟不跟/站队」）；④ 不猜动机（不写「是不是表演/是不是他自己的」）；⑤ 核实不了不发（「网传/未证实」不能兜底）；⑥ **结算前最后 24h（周日 00:00–23:59 UTC+8）不发**；⑦ 发后 24h 值守（见 §5）。
- [ ] **手记 / 复盘类**：必须真实经历；没有就不写（当前空仓写不了 B）。
- [ ] **科普 / 清单 / 问答 / 对话等**：按各自模板与格式库；不硬套。

## 4. 截图（自己决定要不要加、加几张）

- 用 browser-harness + Agent Chrome（`BH_OWNER=claude`，新标签归自己，不会碰发帖用的 `okx` 标签）：`~/.local/bin/browser-harness.exe <<'PY' … PY`（Python 片段里用 `new_tab(url)` / `goto_url(url)` / `wait_for_load()` / `js("…")` / `capture_screenshot(path)`；`sleep` 要 `import time; time.sleep(n)`）。
- **只截公开信息**：CoinGecko 的 `/en/coins/bitcoin`、`/en/coins/ethereum`（首选，24H 走势图清楚）、新闻媒体标题页等。**不截**账户/持仓/资产/交易面板页面（自己的账户面板永远禁截）；不伪造截图；不裁剪误导；不反复用同一张图（每次重截）。
- **爆料/吃瓜引用例外（明文）**：可引用已公开流传的截图（如 X 上的截图、用户发来的截图），但必须：① 彻底打码（昵称、头像、UID、钱包地址、合约地址、订单号/仓位 ID、tx hash、API/子账户名、真实姓名/机构/工牌/办公地、第三人、余额+开仓价+时间等可反查组合；不露首尾、不用可还原的模糊，必要时裁掉；做不到就只文字转述不配图）；② 注明「X 上流传的截图，12-19 下午」（不写 @、不贴链接、不写对方账号名）；③ 不裁剪误导、不伪造；④ 原作者要求删除则撤下。见 `topic-radar-and-content-mix.md` §3.1。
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
- **时效与贴合**：事件命题临近结算（如「截至 12 月 20 日」12-20 即结算）或题目与本文关键位不贴（卡上只标 50k/52.5k/55k，正文写 47,478/48,200）→ 宁可不加；发前重抓刷新 `cardStatus` / 概率 / `pluginDateTime`；旧卡（如 12-19 21:19 的 `drafts/plugin_prediction_18514667356986880.json`）不要直接用。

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
   - **核对相对时间词**（今晚/今天/明天/明早/昨晚/本周/下周/周末）是否与发布日一致；如果已经跨零点/改期，就把指错的词改掉（「今晚」→「昨晚 / 12-19 晚」，「明天」→「12-20 早上」），不用全改绝对时间；改完重新 dry-run；
   - 偏差小（±0.3% 以内、不触发关键位）→ 直接发并在汇报里说明更新了哪些数字；偏差大（价格已破关键位、数据明显变了）→ 更新正文（必要时换角度/重截 K 线图），重新 dry-run 后发，并在汇报里写清改了什么；
   - 距上一条发布 ≥15 分钟（`publishPermission.minTimeInterval = 15`）。
3. 发布：
   ```bash
   python -m orbit post --text-file drafts/<file>.md --cash-tag BTC --cash-tag ETH \
     --topic '<话题标题原文>' [--topic-id <id>] [--image drafts/img/<file>.png] [--plugin-file drafts/plugin_<...>.json] [--publish-id <uuid>] --yes
   ```
   输出末尾应是 `"ok": true`；记下本次 `publishId`（重试时用同一个 `--publish-id`，或先用 timeline/detail 确认没发出去，**不要直接重跑**）。
4. **回读确认**（时间线/搜索有几十秒延迟，等 10–20 秒；发布后 15–30 分钟再复查一次 reviewState）：
   ```bash
   python -m orbit timeline 913845612310216704
   python -m orbit detail <contentId>   # reviewState（1 审核中 / 2 通过 / 3 拒绝）、likeCount、viewCount、tagList、imageList、pluginInfo
   ```
   拿到 `contentId` → 确认 `reviewState=2`（APPROVED）、`imageList`、`tagList.cashTagList`、`tagList.hashTagList[].activityKey`、发布时间。
5. **登记**：在 `_research/style/published.md` 追加一行（时间 / contentId / 变体或格式 / 摘要 / 话题标签 / 结尾类型 / 话题来源 / 一手素材 / AI 用途 / 人工改动点 / 预测卡 / reviewState / 配图 / 浏览 / 赞 / 评），并在回复里给用户：链接、正文、用了哪个变体/格式、配了几张图、发布前复核改了哪些数字。
6. 发布后 T+1h / 6h / 24h / 72h 回读浏览/赞/评/评论并补进表格；评论区按下面「发后值守」处理。

### 5.1 发后值守与异常处置（2026-12-19 新增）

- **节奏**：T+15–30 分钟回读 `reviewState`（应=2）；T+1h / 6h / 24h 看评论区（`python -m orbit comments <contentId>` 或 App）；爆料帖发后 24h 持续盯。
- **评论分类**：正常提问 / 讨论 / 反对 → 回复（回观点：补数据、反例、反问、承认对方对的部分；不刷屏、不导流、不引战）；辱骂 / 灌水 / 引战 / 刷屏 → **不回复**，能清就清（`python -m orbit comment-del --content-id <id> --comment-id <cmid> --yes`，或 App 手删 / 举报 / 拉黑）。
- **漏打码 / 当事人要求删 → 马上删**：删前先确认本周还有别的通过审核原创帖在线（`timeline` / `detail`）；若删的是本周唯一或最后一篇在线帖，删后尽快补发一篇干净的安全帖。删帖用 `python -m orbit delete <contentId> --yes`（或在 App 手动）；删除不可逆。
- **被证伪 → 评论区更正**（`python -m orbit comment <contentId> --text '...' --yes`），不要偷偷删；但涉敏感信息 / 平台下架通知 / 当事人要求 → 仍立刻删。
- **审核被拒（reviewState=3）**：看通知中心原因 → 改稿重发；**被下架 / 被举报**：对照社区准则，删或联系客服申诉。
- **结算前检查**（截止前约 6 小时，周日 18:00 前）：确认本周至少 1 篇通过审核的原创帖在线（`reviewState=2`）、账号无限制通知；把两帖数据补进 published.md。
- **结算前最后 24h（周日 00:00–23:59 UTC+8）不发爆料/吃瓜/争议帖**；窗口内不碰任何可能被举报/下架的内容（本周窗口 12-20 00:00–23:59）。
- **每周一眼**：`python -m orbit timeline 925686073454551040`（官方号）+ 话题 123 / 157 说明，看有没有 active prompt；有就按活动要求写 1 条交卷帖（**只有活动说明明确要求 @ 才 @**）。

### 5.2 长文 / 周复盘流程（可选，2026-12-19 补）

- 模板 E（`writing-style-analysis.md` §7）：本周回顾 + 资金面数据 + 做对/做错 + 下周计划；800–3000 字，标题 ≤100 字，正文 ≤100,000 字，图片 ≤50 张。**可选栏目，不设周配额**。
- 写到 `drafts/YYYY-MM-DD-<slug>.md`（Markdown；article 支持段落/标题/引用/列表/分隔线/图片等基本块，表格/链接渲染有限）；`orbit lint` 主要按短帖规则查，长文重点自查：真实、观点、失效条件、无红线词、风险提示句。
- 发布：`python -m orbit article --title '...' --file drafts/<file>.md [--cover-file <img>] [--publish-id <uuid>] --dry-run` → 确认 → `--yes`；article 目前不带 `$币种` / `#话题` / 插件。
- **暂时先做短文、长文不着急**：需要周复盘/长内容时，可以改写成短帖「聊天贴 / 唠嗑贴」（模板 E 的内核：本周回顾 + 数据 + 做对/做错 + 下周计划，压到 ≤500 字），按短帖流程发。
- 回读用 `orbit detail <contentId>`；登记同 §5 第 5 步。

## 6. 红线

- `post` / `article` 是公开动作：只在用户明确说「发 / 帮我发 / 到点发」后才执行；`--yes` 前确认上面每一步。发后可按 §5.1 值守 / 删帖 / 评论区更正（CLI 暂无写入命令时在 App 手动）。
- 绝不编造数字、收益、持仓、经历、截图；绝不写「稳赚 / 必涨 / 包回本 / 保证收益」。
- 不做具体交易推荐：只写第一人称条件计划（「我的计划…如果…就…」），不写祈使句荐单、不写「目标赚 xx%」、不写「跟我做 / 带单」。
- 不嘲讽、不挑衅、不辱骂、不煽动对立；不人身攻击。
- 不 @ 无关账号；不写站外联系方式（微信 / QQ / Telegram / X 等）/ 链接 / 二维码；不写「私信我 / 看主页 / 进群」；不引导去其他交易所；不发邀请码 / 返佣。
- 不诱导互动/关注：关注看后续、点赞/评论过 X 发下篇、评论区扣 1、@ 两个朋友、不服来辩、抽奖送赞、互关互赞、发奖励；不在别人评论区求赞求关注。
- 不泄露隐私 / 敏感信息：UID、电话、钱包地址、合约地址、订单号、tx hash 等；爆料彻底打码（§3.5 / radar §3.1）。
- 不抄袭、不搬运、不把别人帖子/截图交给 AI 改写或翻译当原创；不把他人仓位/收益说成自己的；不虚构个人经历。
- 不挂无关币种 / 话题标签；同一话题本账号累计 1–2 篇就换；不硬蹭。
- 不连续用同一子模板；不连续两条配图形式一模一样；不反复用同一张图。
- 官方依据原文摘录见 `docs/research.md`「官方红线原文摘录（2026-12-19 增补）」；完整合规清单见 `docs/content-strategy.md` §6。
