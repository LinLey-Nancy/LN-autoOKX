# OKX 星球（OKX Orbit）调研报告

> 调研日期：2026-12-19　｜　动手前状态：本机直连 okx.com 不通，需经本地代理 `127.0.0.1:7897`

## 0. 名词澄清

- **OE / 欧易** = OKX（交易所）。
- **星球** = **OKX Orbit**：OKX 的社区内容产品，网页 <https://www.okx.com/zh-hans/orbit>，
  帖子 URL 形如 `https://www.okx.com/orbit/post/{contentId}`，长文（insight）形如 `https://www.okx.com/orbit/insight/{contentId}`。
- 官方 FAQ 原话：**「星球暂未对外开放 API 入口」**（`https://www.okx.com/zh-hans/help/okx-orbit-faq`，2026-12-16 更新）。
  所以没有官方开放的「发帖 API」；本项目的接口来自对官方 web 前端的还原（见 §2）。

---

## 1. 创作者激励（OKX 星球创作者激励 / OKX Orbit Creator Rewards Program）

来源：官方帮助文章《OKX星球创作者激励上线》<https://www.okx.com/zh-hans/help/orbit-engage-your-community-earn-rewards>
（发布于 2026-04-02，更新于 2026-12-18；英文版 `/en-us/help/orbit-engage-your-community-earn-rewards`）、
活动页 <https://www.okx.com/zh-hans/campaigns/orbit-creator-monetization>、
FAQ <https://www.okx.com/zh-hans/help/okx-orbit-faq>（2026-12-16）。
本地副本在 `_research/workflow/incentive/`。

### 规则要点（官方原文可验证）

- **激励**：在星球社区发布 Crypto 相关原创帖子，每周瓜分内容激励，官方口径「每月瓜分近 100,000 USDT 内容激励」。
- **周期**：每周一 00:00 ～ 周日 23:59（UTC+8）统计；**下周三 24:00 前**以 USDT 直接发到 OKX 资金账户，无需领取。
- **门槛**：当期激励份额 **< 5 USDT 不发放**。
- **无需报名**：满足条件系统自动纳入当周结算。
- **参与条件**：
  1. 账户已完成 **KYC / 身份认证**；
  2. 当周在星球发布 **≥ 1 篇 Crypto 相关原创帖/长文**（X 自动同步内容不能替代站内原创，且权重更低）；
  3. 当周无违规处置；
  4. **结算时**至少 1 篇当周原创帖仍在线（删帖/下线/不可访问的不计入）。
- **评估 3 维度**：内容受欢迎程度 / 互动用户质量 / 用户关系强度
  （官方「条款与条件」章节措辞略不同：互动用户质量 / 社区活跃程度 / 用户关系强度）。
- **只看真实互动**：真实点赞、评论、分享；站内原创权重高于 X 同步。
- **违规**（当期不发，严重者取消资格）：乱挂无关币种/话题标签或 @ 无关账号蹭流量、以「发奖励/互关互赞」诱导互动、
  虚假收益截图/夸大战绩、评论区刷屏求赞等。
- **仅主账户可参与**；同一时间仅可参与一项活动（《OKX星球用户条款》）。
- **发帖限制（官方 FAQ）**：短帖 **500 字**、文章 **100,000 字**；短帖最多 **4 张图**、文章最多 **50 张图**；
  币种标签最多 **3 个**、话题标签最多 **3 个**。
  ⚠️ **话题标签上限以代码为准 = 1 个**：官方 FAQ 写 3 个，但短帖/长文编辑器前端代码是
  `hashtagCount >= 1` 即「已满」（提示文案 `trade_feed_toast_max_num_topic_tag {num:1}`），
  见 `chunks/42428-CzixrfzT.js`、`async-shared-EJlfJ1mo.js`、`29807-Dce2l9Gh.js`。按 1 个构造 payload。
- **成为星球居民**：进入星球创建个人主页；完善非默认昵称和简介后才能互动；绑定 X 自动同步要求 X 粉丝 > 5,000。
  （本账号已是居民，见 §5。）

### 入口 / 页面

- Web 创作者中心（前端路由，来自 JS bundle）：`/zh-hans/orbit/creator-center`
  （子页 `/earnings`、`/data-overview`、`/badges`、`/tasks`、`/academy`）
- App：星球 → 头像 → 右上角【人头图标】→ 创作者中心 → 收益
- 发帖页路由：`/zh-hans/orbit/compose`

### 创作者中心相关接口（均需登录；匿名 403）

| 接口 | 参数 | 说明 |
|---|---|---|
| `GET /priapi/v5/content/orbiter/earnings` | `timeSpan=7d\|30d` | 收益摘要：`totalEarningsUsd`、`last7DaysEarningsUsd`、`last30DaysEarningsUsd`、`rates[]` |
| `GET /priapi/v5/content/orbiter/earnings-history` | `business=ALL\|POSTS\|LIVESTREAM\|GROUPS`, `limit`, `cursor` | 收益明细 `history[]{id,categoryName,settlementTime,amount,amountUnit}` |
| `GET /priapi/v5/content/orbiter/getKeyMetrics` | `timeSpan=7d\|30d` | 数据概览关键指标 |
| `GET /priapi/v5/content/orbiter/top-posts` | `timeSpan` | 热门帖子 |
| `GET /priapi/v5/content/orbiter/tasks` | `status=ONLINE&page&size` | 任务挑战 |
| `GET /priapi/v5/content/orbiter/academy` | — | 创作者学院 |
| `GET /priapi/v5/content/orbiter/profile-summary` / `profile-badges` | — | 个人概要 / 徽章 |
| `GET /priapi/v5/content/orbiter/getFollowerData` / `getGroupMetrics` / `getLivestreamMetrics` / `getMyLivestreams` | — | 粉丝/群组/直播数据 |
| `GET /priapi/v5/content/public/orbiter-recommend` | — | 公开只读：推荐星球居民列表（匿名可用） |
| `POST /priapi/v5/content/user/onboarding/activate` | — | 成为星球居民（写接口，需登录） |

### 仅见于前端 i18n 的模块（未找到官方文档，属推断）

- 「星球牛人榜 / Orbit Top Traders' League」：按自然月交易盈亏排名，月末 Top N 瓜分奖池；
  须当月发帖晒持仓满 `taskDays` 天解锁奖金；次月 1 日 23:59:59 (UTC+8) 前发放；Top `badgeRank` 得「顶尖交易员勋章」。
- 「任务挑战（Challenges）」「创作者学院（Creator Academy）」模块。
- 领航员 / 达人领航员勋章（5000+ 粉丝、近 7 天 ≥2 帖、公开战绩）、KOL 勋章（X 30,000+ 粉丝）等。

---

## 2. 接口（从官方 web 前端 JS 还原并实测）

官方 Orbit 页面是 React SPA；其 chunk 已下载到 `_research/orbit-web/chunks/`（134 个文件），
ont SDK 在 `_research/orbit-web/ont.js`。

### 2.1 只读接口（匿名可调，已实测）

| 接口 | 参数 | 说明 |
|---|---|---|
| `GET /priapi/v5/rubik/content/topic/list/1` | `size`, `cursor` | 话题榜 |
| `GET /priapi/v5/rubik/content/topic/1` | `id` | 单个话题 |
| `GET /priapi/v5/rubik/content/topic/detail/1` | `id`, `group=USDT`, `size`, `type=1热/0最新`, `cursor` | 话题下帖子 |
| `GET /priapi/v5/rubik/public/content/search/1` | `coinName`, `size`, `cursor`；**须带 `x-site-info` 头** | 按币种搜帖 |
| `GET /priapi/v5/rubik/public/content/feed/1` | `cursor`, `size` | 推荐流 |
| `GET /priapi/v5/rubik/public/content/newsFlash/1` | `cursor` | 快讯 |
| `GET /priapi/v5/content/public/detail/1` | `contentId` | 帖子详情（`contentList[0]`） |
| `GET /priapi/v5/content/public/timeline/1` | `queryName=<authorId>`, `type=3`, `cursor` | 作者时间线 |
| `GET /priapi/v5/content/public/comments` | `contentId`, `size`, `cursor` | 评论列表 |
| `GET /priapi/v5/content/public/user-info` | `uid=<OKX uid>` 或 `authorId=` | 用户公开资料（**OrbitGuard 读的是 `?uid=` 这一种**，返回 `orbitLevel` 等） |
| `GET /priapi/v5/content/public/related/feed/1` | `contentId`... | 相关推荐 |
| `GET /priapi/v5/content/public/mention/kol` | `key`, `size=10` | @ 联想（匿名可读） |
| `GET /priapi/v5/rubik/public/token/getAllOnline`、`/rubik/web/public/hot-rank?countryFilter=1&num=3&type=USDT&rank=0`、`/rubik/public/content/tokenFilter/queryTokenGroupInfo?groupType=3` | — | 编辑器 `$` 币种联想用 |
| `GET /priapi/v5/public/coins` | — | 币种 → 图标 url |
| `GET /priapi/v5/content/public/orbiter-recommend` | — | 推荐星球居民列表 |

`x-site-info` = `base64({"region":"JP","code":"OKX_GLOBAL","entity":1})` 后整体反转（`orbit/api.py:encode_site_info`）。
（`user-info?uid=` 匿名走 HTTP 返回 50008，需要在页面上下文带登录态/ont 调。）

### 2.2 写接口（需登录；匿名 403 Forbidden）

| 接口 | 说明 |
|---|---|
| `POST /priapi/v5/content/ugc/publish` | 短帖（引用帖也走它：加 `channelId:"1014"`、`quotedContentId`） |
| `POST /priapi/v5/content/article/publish` | 长文 |
| `POST /priapi/v5/content/ugc/draft` | 短帖草稿：`{draftId?, content, imageList?, contentTags?, quotedContentId?, pluginList?}`（**不带** group / publishId / title / scheduledAt） |
| `POST /priapi/v5/content/ugc/articleDraft` | 长文草稿：`{draftId?, title, articleBody, coverPhoto?}`（不带 publishId） |
| `GET /priapi/v5/content/ugc/drafts?category=4\|6` | 草稿列表（4=短帖草稿，6=长文草稿） |
| `GET /priapi/v5/content/ugc/draft/{draftId}` | 单条草稿详情 |
| `POST /priapi/v5/content/ugc/deleteDraft`、`/ugc/deleteDraft/{draftId}` | 批量 `{draftIdList:[...]}` / 单条删除（需 x-sec-token，无需 OK 签名） |
| `GET /priapi/v5/content/ugc/scheduled/list`、`/ugc/scheduled/detail/{contentId}`；`POST /ugc/deleteScheduled {contentIdList}` | 定时帖列表 / 详情 / 删除 |
| `POST /priapi/v5/content/image/presign` | 图片上传预签名 `{requestId}` → `{presignUrl, imageUrl}`；`PUT presignUrl`（原始二进制，**不要带 Content-Type**）后 `imageUrl` 即 `imageList[].url` |
| `GET /priapi/v5/content/ugc/publishPermission`；`POST /ugc/agreeTnc {agree:true}` | 发帖权限 / 同意条款 |
| `POST /priapi/v5/content/ugc/delete {contentId}` | 删除自己的帖子（无额外安全头） |
| `GET /priapi/v5/content/ugc/activityTagList?keyword=&scene=1` | 话题联想 / 活动话题（取 activityKey、linkUrl） |
| `POST /priapi/v5/content/user/comment`、`/follower/like`、`/user/follow-batch` | 评论 / 点赞 / 批量关注（需 x-sec-token，无 OK 签名；未深挖字段） |
| `POST /priapi/v5/content/user/onboarding/activate {level:1}` | 成为星球居民（本账号不需要，见 §5） |
| `GET /priapi/v5/content/orbiter/*` | 创作者中心收益/任务等（见 §1） |

**`/ugc/publish` 请求体**（来自 `Io()`，`chunks/47993-q0wSXNgF.js`）：

```jsonc
{
  "content": "正文（≤500字）",
  "title": "可选标题（短帖编辑器不发）",
  "imageList": [{"url": "<presign 返回的 imageUrl>", "width": "1200", "height": "800", "fileSize": "345678"}],
  "contentTags": {
    "cashTagList": [{"tag": "$BTC", "coinName": "BTC", "position": [1]}],
    "hashTagList": [{"tag": "#话题", "type": 4, "authorId": "", "linkUrl": "", "deeplinkUrl": "", "activityKey": "", "position": [1]}]
  },
  "sentiment": "可选",
  "pluginList": [],
  "group": "USDT",
  "publishId": "<crypto.randomUUID()，36 位 UUID>",
  "scheduledAt": 1797660000000,     // 可选，毫秒
  "localTz": "Asia/Shanghai",        // 可选，随 scheduledAt
  "contentId": "可选，编辑已定时帖时传"
}
```

- `hashTagList[].type`：`4` = 话题 `#xxx`，`2` = @提及（`tag` 形如 `"@昵称 "`，带尾随空格、`authorId` 必填），`1` = 文本链接（`linkUrl` 需通过 URL 校验，且仅 `publishPermission.urlPermission=true` 时前端才上传）。
- `position`：标签在正文中**从 1 开始的第几次出现**（出现几次就有几个序号，严格递增、不可重复）——前端 `qk()`/`Fk()` 校验。
- 字段省略规则：`imageList` 空则不带；`contentTags` 两个列表都空则整个不带；`pluginList`/`sentiment` 仅非空才带；`publishId`、`group` 总是带。
- 币种标签最多 3 个、**话题标签最多 1 个**（前端代码）；短帖 ≤ 500 字、最多 4 图。
- `imageList` 的 width/height/fileSize 前端发字符串；`pluginList` 元素 `{type:'spot'|'futures'|'bots'|'shortVideo', createTime:String(ms), metaData:JSON字符串, ...}`（客户端暂未实现）。

**`/article/publish` 请求体**（来自 `ho()` + 长文编辑器 `chunks/29807-Dce2l9Gh.js`）：

```jsonc
{
  "title": "标题（必填，≤100 字）",
  "articleBody": {
    "version": 1,
    "blocks": [
      {"type": "paragraph", "children": [{"text": "...", "marks": ["strong"]}], "markDefs": []},
      {"type": "heading", "level": 2, "children": [{"text": "..."}], "markDefs": []},
      {"type": "blockquote", "blocks": [{"type": "paragraph", "children": [...], "markDefs": []}]},
      {"type": "bulletList", "items": [{"children": [...], "markDefs": []}]},
      {"type": "orderedList", "items": [...]},
      {"type": "divider"},
      {"type": "image", "url": "<imageUrl>", "width": "0", "height": "0", "fileSize": "0", "altText": "可选"},
      {"type": "tradingPlugin", "pluginType": "spot|futures|bots", "deepLink": "", "createTime": "ms", "metaData": "JSON字符串"}
    ]
  },
  "coverPhoto": {"url": "<imageUrl>", "width": "1200", "height": "675", "fileSize": "123456"},
  "draftId": "可选",
  "publishId": "<crypto.randomUUID()，36 位 UUID>",
  "scheduledAt": 0, "localTz": "Asia/Shanghai",
  "contentId": "可选"
}
```

已用一篇真实官方长文的 `contentOssUrl`（`https://static.okx.com/cdn/trade/content/article-body/{id}.json`）
对照验证：`{version:1, blocks:[...]}` 结构、block 类型、`image.url` 为 presign 返回的 `imageUrl`，完全一致。
正文上限 100,000 字（编辑器 `articleBodyTextLength <= 1e5`）、图片 block 最多 50、`$币种 ≤ 3`、`#话题 ≤ 1`。
span 的 marks 可取 `strong` / `em` / `underline` / `strikethrough`，或 markDefs 的 key（link / cashtag / topic / mention）。

**前端校验上限（客户端必须遵守）**

- 短帖：正文 charCount（JS `String.length`，UTF-16 码元）≤ 500 且 > 0（纯图无文字不能发）；图片 ≤ 4 张、单张 ≤ 10 MB；
  `$币种 ≤ 3`、`#话题 ≤ 1`；定时 `scheduledAt ≥ now + minTimeInterval` 分钟（默认 15）且 ≤ now + 1 年 - 1 天；
  客户端本地限频 30 分钟 100 条（localStorage `orbit_post_timestamps`）。
- 长文：title 必填且 ≤ 100 字；正文 ≤ 100000 字；图片块 ≤ 50；`$币种 ≤ 3`；`#话题 ≤ 1`；tradingPlugin ≤ 50。
- `$` 标签匹配正则 `/\$[A-Za-z][A-Za-z0-9]{0,20}/g`（`$BTC` 不会命中 `$BTCX`）；标签必须真的出现在正文里。
- 成功判定：`Number(resp.code) === 0`，`data.contentId` 即新帖 id；新帖先进入审核
  `reviewState=1 (REVIEWING)` → 2 APPROVED / 3 REJECTED（字符串枚举 reviewing/approved/harmful/risky/deleted/takedown/only_self）。
  审核中不可分享 / 引用。激励口径要求「已通过审核」。

**错误码（已见 / 已还原）**

| code | 含义 |
|---|---|
| `0` | 成功（其余任何 code 前端一律 reject，toast 显示 `resp.msg`，兜底「帖子未发布」，不重试） |
| `403` | 未登录 / 无权（HTTP 200 + `{"code":403,...,"msg":"Forbidden"}`，实测匿名访问写接口与 publishPermission/drafts/activityTagList 均如此） |
| `50026` | requiresLogin（需要登录） |
| `51000` | 通用「不可重试」错误 |
| `50008` | 未登录（分享权限等流程） |
| `50014` | 服务器繁忙（如 author/detail 传错参数时） |
| `50032` | 成为居民流程里的「先补资料」码（弹设置昵称/简介弹窗） |
| `50401` / `50402` / `50403` / `50405` | 拉黑相关：自己 / 超过 2000 上限 / 有 P2P 订单 / 已在黑名单 |
| `55013` | 粉丝数不足（社交联动功能） |
| `51045` | 持仓/模拟盘过期标的（非发帖路径） |

### 2.3 安全头 / 签名

发帖类 POST 必须带页面 SDK 动态生成的安全头：

1. **`x-sec-token`**：`generateSecToken({method, url})`（chunk `59255-dZUEuHG4.js` 导出）生成，
   约 800 字符、4 段 `<P>.<B>.<I>.web`：
   - `P = btoa(JSON.stringify({rid: UUIDv4, did: ont.getDevId(), st: String(Date.now()), v: 1}))`
   - `B` = 浏览器指纹（canvas/WebGL/plugins/自动化探针 等）加封；`I` = `SHA-256(method + url + st)` 加封
   - 入参 `url` 必须是纯路径（不能带 host、不能带 `?query`）；不绑定请求体。
   - 仅 POST 且 path ∈ {`/ugc/publish`, `/article/publish`, `/ugc/draft`, `/ugc/articleDraft`, `/user/comment`, `/follower/like`, `/user/follow-batch`, `/ugc/deleteDraft`(含 `/ugc/deleteDraft/` 前缀), `/ugc/deleteScheduled`} 才需要。
   → 只能在真实页面上下文里生成（已实测：在页面里 `import()` 该 chunk 调用成功）。
2. **`Ok-Verify-Token` / `Ok-Timestamp` / `Ok-Verify-Sign`**：ont SDK `needSign`。
   算法已反混淆并复现于 `orbit/signing.py`：
   - `token` = 随机 UUID；`hex = SHA-256(token)` 十六进制；
   - `l = timestamp_ms//1000`；`f=(l//600)%32`；`d=(l//3600)%32`；
     `key = ''.join(hex[(f+(d+p)*p)%32] for p in range(32))`；
   - 待签串：POST/PUT = `pathname`（去 query）+ **实际发送的 body 字符串**（逐字节一致）；其他方法 = `pathname+search` 去掉第一个 `?`；
   - `signature = base64(HMAC-SHA256(key, 待签串))`；`Ok-Timestamp` 为毫秒。
   - 仅 4 个接口需要：`ugc/publish`、`article/publish`、`ugc/draft`、`ugc/articleDraft`。
3. **`X-Client-Signature` / `X-Request-Timestamp` / `X-Client-Signature-Version`**：登录后 ont SDK 用设备密钥池对请求签名。
4. **`Authorization`** = cookie `token` 的值（ont SDK 从 `document.cookie` 读）；另外还有 `Devid`、`X-Site-Info`、`X-Id-Group`、`Platform: web`、`X-Utc`、`X-Locale`、`X-Cdn`、`App-Type: web` 等。
   ont 会给每个请求 URL 自动追加 `?t=<Date.now()>`。

→ 结论：写请求交给页面里的 **`window.utils.ont`（get/post/put/delete）** 发出最稳（它自动加 3、4 类头），
`x-sec-token` 用页面里的 `generateSecToken` 生成后放进自定义 header。
`orbit/bridge.py` 就是这样做的（通过 browser-harness 在页面上下文执行 JS）。
所有调用都带 `customToLogin` 拦截：未登录时返回错误而不会触发跳转登录页。

> 注意：`GET /priapi/v5/content/modify-info` 的 `orbitLevel`/`authorId` 字段**不参与**发帖门禁
> （实测 modify-info 返回 orbitLevel=0/authorId=""，而门禁真正读的 `public/user-info?uid=` 返回 orbitLevel=1）。
> 不要把 modify-info 当作「是否星球居民」的依据。

---

## 3. GitHub 生态调研

**结论：`official_api_found = false`** —— 没有任何官方的「OKX 星球发帖 HTTP API / MCP / Agent Skill」。
扫描覆盖：GitHub 搜索 API **68 组查询**（含 `org:okx` 全量 53 个仓库枚举）去重 **236 个仓库**；
npm 16 组关键词（只有官方 `@okx_ai/okx-trade-cli`、`@okx_ai/okx-trade-mcp` 等交易类包）；
Gitee 20 组、GitLab 3 组、Sourcegraph 公共代码搜索（`priapi/v5/content`、`content/ugc/publish`、`x-sec-token` 等均 0 命中，对照组 `okx.com/api/v5` 有命中）。
原始结果在 `_research/workflow/github-sweep/`。

**官方能力边界证据**

| 官方仓库 | 结论 |
|---|---|
| [okx/agent-trade-kit](https://github.com/okx/agent-trade-kit) | 官方唯一带 `orbit` 命名的 API 是 `/api/v5/orbit/*` **只读**接口（news-search / news-detail / news-platform / currency-sentiment-* / smartmoney 的 leaderboard、position-*、trade-records、top-trader-search），需 OK-ACCESS-KEY 签名（匿名 401），无任何 publish |
| [okx/ai-builder-openapi-md](https://github.com/okx/ai-builder-openapi-md) | 官方 v5 OpenAPI 文档 REST 分组只有 account/affiliate/announcement/cashier/convert/earning/fundings/market/public/savings/spotModeBorrow/status/subAccount/trade，全文 grep `orbit` 0 命中 |
| [okx/plugin-store](https://github.com/okx/plugin-store) | 官方插件市场 62 个插件全是 DeFi/交易/数据类，无内容发布类 |
| [okx/agent-skills](https://github.com/okx/agent-skills)、[okx/onchainos-skills](https://github.com/okx/onchainos-skills) | 官方 Agent Skills（9 + 8 个）均为交易/钱包/链上类，无 orbit / publisher / social 技能 |
| `org:okx` 其余仓库 | 53 个仓库中 `orbit` / `content` / `social` / `community` 关键词 0 命中 |

**社区相关仓库（13 个）**

| 仓库 | 是什么 | 方式 | 备注 |
|---|---|---|---|
| [Zacisnewuser/okx-orbit-publisher-skill](https://github.com/Zacisnewuser/okx-orbit-publisher-skill) | OKX 星球运营 Agent Skill（v2.0.1，MIT，非官方） | 浏览器自动化：驱动用户手动登录的可见 Chrome 走网页 UI；随包 Python 状态机做限流/去重/唯一执行许可，默认 dry-run | 明确不读/不导出 Cookie、不绕过登录验证码；仅 macOS 引导。**最值得参考** |
| [duclucky/okx-orbit-queue](https://github.com/duclucky/okx-orbit-queue) | 队列配置 + Muse 浏览器扩展 | 扩展打开 composer → DOM 填文本/图片 → 等预览 → 鼠标事件点 Post → 重试并复查草稿 | 扩展本体未开源；配置里 `minExtensionVersion 2.11.0`、composer 按钮正则等可参考 |
| [lianghua1/emotion-fetchers](https://github.com/lianghua1/emotion-fetchers) | 情绪抓取器（MIT） | **只读 JSON API**（`/priapi/v5/rubik/...`）+ `x-site-info` 头 | 本项目 `x-site-info` 编码方式的来源 |
| [tranhop26/square-orbit-queue](https://github.com/tranhop26/square-orbit-queue)、[hophaihoa2k6-arch/orbit-queue](https://github.com/hophaihoa2k6-arch/orbit-queue)、[Cca4/binance-orbit-queue](https://github.com/Cca4/binance-orbit-queue)、[duclucky/miu-x-queue](https://github.com/duclucky/miu-x-queue) | 纯文本帖子队列数据仓（无代码） | 无 | 说明「队列文件 + 浏览器扩展」工作流仍活跃 |
| [yansc153/twitter-binance-sync](https://github.com/yansc153/twitter-binance-sync) 等 | X → 币安广场自动同步（相邻参考，非 OKX） | 浏览器自动化 | OKX 星球没有对应的开源实现 |

与主调研一致：OKX 星球发帖没有可匿名/开放调用的 HTTP API（写接口要页面上下文签名 `x-sec-token` + `Ok-Verify-*`），
社区全部走浏览器自动化。本项目 = 读走匿名 JSON API，写走已登录页面的 `window.utils.ont`。

---

## 4. Windows 桌面客户端：存在，但不适合 Agent 自动化 → 继续用 web 端

- **存在**：OKX 有 Windows 桌面客户端（Electron 45.0.0 / Chromium 156，NSIS 安装包，版本 4.0.0.2906）。
  下载地址（官方 `GET https://www.okx.com/v3/users/support/common/list-download-url` 返回同一组）：
  - Win10/11 x64：`https://static.okx.com/upgradeapp/OKX_Setup_Win10_x64.exe`（134 MB）
  - Win10 32 位：`OKX_Setup_Win10.exe`；Win7/8 兼容版：`OKX_Setup.exe`；macOS：`OKX.dmg`
  - `link.okx.com/download?...` 只是移动端 App deeplink，不是 Windows 安装包地址
- **有星球**：官方英文 FAQ 写 "Orbit is now available on both Web, Desktop, and App"；本质是加载 `www.okx.com` 的多标签页 Chromium 壳。
- **不适合自动化**（对 4.0.0.2906 安装包的静态分析）：
  - 启动时检测 `--remote-debugging-port` / `--inspect` 等参数及 `ELECTRON_ENABLE_LOGGING` 等环境变量，
    命中即打印 `Detected debugging environment. Exiting application.` 并退出 —— 标准 Electron CDP 路子被封死；
  - 无 webdriver / puppeteer / 公开 HTTP API；`127.0.0.1:17000-17007` 的 "OKX Desktop Local Proxy" 只是转发代理；
  - 隐藏调试菜单需要输入 `sha256(YYYY-MM-DD+"OKX")` 的校验码才能开 DevTools，是给人用的；
  - `sandbox:true / nodeIntegration:false / contextIsolation:true`，闭源、自动更新。
- **结论**：继续用 **web 端（Chrome + CDP / browser-harness）**；客户端最多作为人工发帖的备选界面。

---

## 5. 发帖前账号门槛（实测）：本账号已通过 OrbitGuard 门禁，无需 onboarding

前端 `52592-B09fRN9t.js` 的 `OrbitGuard`（`Fe()` + `Pe.ensureLoaded()`）在发帖前按以下顺序检查：

1. 已登录（`ont.isLogin()`）；
2. 子账号 → `sub_account`；
3. KYC：`kycLevel >= 1`（否则 `kyc_incomplete`）；
4. `agreeTnc`（`publishPermission`，否则 `tnc_not_agreed`）；
5. **`orbitLevel` ∈ {1 (ORBITER), 2 (ORBITER_PLUS)}**（否则 `not_orbiter`）——数据来自
   `GET /priapi/v5/content/public/user-info?uid=<OKX uid>`（`uid` = 页面 profile 缓存的 `uuid`）；
6. 资料完整：`nickName` 非空、`isDefaultGeneratedNickname=false`、`bio` 或 `bioUnderEdit` 非空（否则 `profile_incomplete`）；
7. 未被禁言：`GET /priapi/v5/content/public/author/detail?authorId=<uid>` 的 `status === "banned"` → `banned`。

**2026-12-19 实测（`python -m orbit doctor` / `whoami`）**

| 项 | 值 | 是否通过 |
|---|---|---|
| 登录态 | `ont.isLogin() = true`；`token_expire_time ≈ 2027-01-02 14:06 UTC+8` | ✅ |
| 子账号 | `currentIsSub = false` | ✅ |
| KYC | `kycLevel = 2` | ✅ |
| 条款/权限 | `agreeTnc = true`、`permission = true`、`minTimeInterval = 15` 分钟 | ✅ |
| 星球等级 | `orbitLevel = 1`（ORBITER）、`authorId = 913845612310216704` | ✅ 已是居民 |
| 资料 | 昵称 `LinLey`（非默认昵称）、简介 52 字 | ✅ |
| 禁言 | `banned = false`（author/detail 返回 50014 → 前端按未禁言处理） | ✅ |

> ⚠️ **矛盾点说明**：`GET /priapi/v5/content/modify-info` 返回 `orbitLevel: 0, authorId: "", bio: ""`，
> 早期据此误判为「未入驻」。实际 `modify-info` 只用于资料修改（`modifiedNickName/Bio/Portrait` 等字段），
> **不参与 OrbitGuard 门禁**；门禁读的是 `public/user-info?uid=<profile.uuid>`（如上表）。
> 结论：**本账号早已是星球居民，不需要调 `POST /priapi/v5/content/user/onboarding/activate`**（也不会去调）。
> 浏览器里实际访问 `/zh-hans/orbit` 发帖编辑器时 OrbitGuard 会直接放行。

**登录持久性**：登录态存在 Agent Chrome 独立配置 `~/.chrome-harness-profile`（CDP 9333），
cookie `token` 与 `localStorage.token_expire_time` 均到 **2027-01-02 14:06 UTC+8** 过期（约 14 天）——
**不需要每次登录**；过期后由用户本人在 Agent Chrome 窗口里重登一次即可。
`window.utils.ont.getLoginRemainingTime()` 可用来提前预警（待接入 CLI）。不需要 / 也不能改用 Firefox（browser-harness 只连 Chrome CDP）。

---

## 6. 已实测链路 & 待办

**已实测通过（均未产生任何公开内容）**

| 步骤 | 结果 |
|---|---|
| `python -m orbit doctor` | 全绿：匿名 API、Agent Chrome、登录态、publishPermission、OrbitGuard 门禁 |
| `python -m orbit whoami` | 显示 modify-info + 星球账号状态（见 §5 表） |
| 短帖草稿 `POST /ugc/draft` | `code 0`，返回 `draftIdStr`（完整安全头：x-sec-token + Ok-Verify-* + ont 自动头） |
| 长文草稿 `POST /ugc/articleDraft` | `code 0`，9 个 block 的 articleBody 被接受 |
| 草稿列表 `GET /ugc/drafts` / 详情 / 删除 `POST /ugc/deleteDraft` | 正常；草稿列表已清空（0 条） |
| 图片 `POST /image/presign` → `PUT presignUrl`（不带 Content-Type）→ 带图草稿 → 回读 `imageList` | 正常，`displayUrl` 有值 |
| `tests/test_signing.py`、`tests/test_payload.py`、`tests/test_cli_helpers.py` | 全过（`python -m unittest discover -s tests -v`；数量以实际为准） |
| 正式发布 | **已发 3 条短帖**：`95856047931264`（2026-12-19 18:37）、`95865417491872`（2026-12-19 21:09）、`95874849761664`（2026-12-19 23:43，聊天贴 / #交易之声）；截至 12-19 22:45 快照前两条 41,021/1/0 与 46,646/1/0；旧帖 `83711507090912`（2026-08-04，1,215 浏览）。详见 `_research/style/published.md` |
| 只读工具（2026-12-19 晚） | `orbit detail` 已修（顶层 likeCount/reviewState + tagList/imageList/pluginInfo）；新增 `orbit comments`（只读评论）、`orbit lint`（发布前检查）、`timeline --full/--json`；`post/article` 支持 `--publish-id` |

**还没接 / 需要时再做**

- 删帖 / 评论 / 删评 / 定时帖：CLI 已接 `orbit delete`、`orbit comment`、`orbit comment-del`、`orbit scheduled`、`orbit unschedule`（写入都需 `--yes`；字段取自前端 JS，未做真实写测，首次用先小范围试；App 手动仍可）。
- 创作者中心 `orbiter/*`（earnings / getKeyMetrics / top-posts 等）还没接 CLI；每周复盘时再接。
- 长文 `article` 暂不支持 `$币种` / `#话题` / 插件；SOP 目前以短帖流程为主（长文可改写成聊天 / 唠嗑短帖）。
- 发布安全（2026-12-19 晚加固）：`--publish-id` + 发布尝试/结果台账 `_research/style/publish_attempts.jsonl`；图片上传移到登录/门禁/确认之后；`--topic` 反查失败时非 dry-run 直接拒绝；`--plugin-file` 校验恰好 1 个、type、prediction 的 cardStatus=active / tradingEndTime≥6h / eventId 一致 / pluginDateTime 提醒；`--schedule` 读 `minTimeInterval` 并核对距上一条发布 ≥ 间隔；发布前调用 OrbitGuard 门禁（`orbit_account_state`，fail-closed）；非交互未 `--yes` 返回 2。仍待办：bridge 占位符 `.replace` 顺序 bug、`orbit preflight` / 自动 watch。
- `sentiment` 合法枚举值未完全确认（一般不用）。
- 激励周期提示：每周一 00:00 ~ 周日 23:59 UTC+8（本周 2026-12-14 00:00 ~ 2026-12-20 23:59）；结算前最后 24h（周日 00:00–23:59）不发爆料/吃瓜/争议帖。
- 「帖子须为包含持仓信息、已通过审核的星球原创主帖，每个自然日最多计 1 天」是**星球牛人榜 / Top Traders' League（月度）**的规则，**不是周度创作者激励要求**；周激励只要当周有 Crypto 原创通过审核且在线、无违规，别为凑「有效」去挂持仓卡或编持仓。

---

## 7. 官方红线原文摘录（2026-12-19 增补）

> 本地文件：`_research/workflow/incentive/help/`（行号为 HTML 去标签后的自然段序号，因解析方式不同可能有 ±1；以原文片段为准）。各文档的合规规则以下面原文为依据；完整清单见 `docs/content-strategy.md` §6 与 `docs/posting-sop.md` §6。

**《星球社区准则》orbit-community-guidelines.html**

- 149–150 未经证实/虚假内容：「发布未经证实或没有事实依据的虚假内容，或者依据部分事实断章取义、拼凑剪接的信息」「散布谣言、恶意诽谤」。
- 151–152：「通过刻意夸大收益额或交易量博取关注」「虚构个人经历，打造虚假人设，编造故事」。
- 154–159：不发布其他社交媒体或即时通讯工具信息（WhatsApp、Telegram、QQ、微信、X 或 YouTube 等）；可疑链接或二维码；「提供或索要联系方式或其他敏感信息，包括 UID、电话号码、钱包地址或合约地址等」；侵犯他人隐私。
- 162：「通过昵称、头像、简介或帖文，展示或发布令人不适、诱导互动或博取眼球的内容」。
- 164：「高频次或持续发布结构雷同或相似的内容，使用同一文案模板、固定图片批量生成内容」。
- 165：「通过批量或异常高频互动（点赞、无意义水评、大规模关注等）获取流量曝光」。
- 170：「抄袭或未经原作者同意搬运已在星球社区或其他内容平台发布的原创内容」。
- 173：「大规模使用AI创作：包括但不限于直接使用 AI 工具批量生成、缺少个人判断或缺乏有效整理与分析的内容」。
- 175：「辱骂、人身攻击、煽动挑唆情绪、持续骚扰等扰乱社区正常交流环境的内容」。
- 182（提倡）：「妥善经营个人内容的评论区，及时清理违规评论或无意义的水评，维护有价值的讨论空间」。
- 186–197（处置）：违规内容撤回/删除；降低推荐；限制发帖/互动；**创作者激励资格被取消**。

**《内容审核常见问题》okx-orbit-content-moderation-faq.html**

- 196–201（降低触达的因素）：标题党或误导性呈现；缺少原创见解的大量 AI 生成内容；人为操纵互动；推广或广告内容；垃圾内容或抄袭。
- 294–295：「"非投资建议""仅供教育用途"或"测试"等免责声明，不能改变内容的实际性质」；改变呈现方式（谐音、拆字、符号、图片、多条消息）不会让违禁内容变得可接受。
- 334–338：「伪造盈利截图、链上数据或背书」「作出缺乏依据的主张」「夸大收益或将他人的结果据为己有」。
- 340–344：「使用 AI 本身不属于违规，但内容仍必须遵守社区规范」；可能违规：用 AI 制作误导性图片/公告；缺少原创见解或分析的大量 AI 生成内容；**使用 AI 改写或翻译他人的作品，并将其作为自己的原创内容发布**。
- 374–382（互动操纵）：交换关注或点赞；利用赠品或福利操纵点赞、评论、关注或转发；协调多账户；异常频繁互动；大量重复帖子或刷屏评论；**堆砌话题标签以获取无关流量**；大量低价值 AI 内容。
- 385–390（不当标题/资料）：标题与内容不符；故意夸大或制造焦虑的主张；通过夸大的收益、交易量或个人经历吸引注意。
- 394–400（原创与引用）：改写或翻译他人内容不会自动成为原创（重新措辞、替换同义词、调整段落顺序、拼接他人作品）；未注明来源或获许可使用 AI 改写/翻译他人内容；合理引用要注明作者和来源、控制引用比例；注明来源引用公开新闻、官方公告或公开数据通常与抄袭区分处理。

**《OKX 星球用户条款》okx-orbit-user-terms.html**

- 168：用户对发布的全部内容自行承担责任，并保证未侵犯第三方知识产权、隐私权等。
- 187–189：「星球及其相关内容仅供信息及教育用途。参与者在完成任务（包括创作内容或任何推广活动）过程中，不得提供投资建议、作出具体交易推荐或保证收益」；不得就数字资产作出具体推荐。

**《创作者激励》orbit-engage-your-community-earn-rewards.html**

- 170–172：与 Crypto 相关的原创帖（行情分析、交易心得、项目研究、链上数据解读、市场解读等）为有效内容；社区内原创权重更高；水帖、刷屏、复制粘贴不会拿到激励。
- 189–194（违规处理）：在帖文中添加无关的币种、话题标签，或 @ 不相关的账号蹭流量；以「发放奖励」「互关互赞」等方式诱导关注和互动；使用虚假收益截图，或刻意编造、夸大交易战绩；在他人评论区频繁「求赞」「求关注」→ 当期内容激励不予发放；情节严重取消后续资格并限制权限。
- 196–202（评估维度）：互动用户质量、社区活跃程度（点赞/评论/互动频率）、用户关系强度（粉丝忠诚度与长期互动）。
- 203–204：「结算时已被删除、下线或无法访问的帖子不参与奖励计算」；「奖励周期内若账号严重违反星球社区规范，平台将取消该账号的当期奖励资格」。
