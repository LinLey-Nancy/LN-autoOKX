# OKX 星球（OKX Orbit）自动发帖工具

> 本目录专门用来操作 **OE / 欧易（OKX）的「星球」**——社区内容产品 **OKX Orbit**
> （网页：<https://www.okx.com/zh-hans/orbit>），目标是通过发帖获取创作者激励。

## 当前状态（2026-12-19 晚更新）

| 环节 | 状态 |
|---|---|
| 只读接口（话题榜 / 话题帖 / 搜索 / 帖子详情 / 时间线 / 评论 / 用户资料） | ✅ 已配通，匿名可调（经本地代理 `127.0.0.1:7897`） |
| 写接口的**账号登录态** | ✅ 已登录（Agent Chrome，`token_expire_time` ≈ 2027-01-02 14:06 UTC+8，**不用每次登录**） |
| 发帖门禁（OrbitGuard） | ✅ 已通过：`orbitLevel=1` 星球居民、KYC=2、非子账号、`agreeTnc=true`、`permission=true`、昵称/简介完整 → **无需 onboarding/activate** |
| 发帖接口 `POST /priapi/v5/content/ugc/publish` | ✅ 规格已还原 + 客户端写好 + 校验补齐（`python -m orbit post`） |
| 长文接口 `POST /priapi/v5/content/article/publish` | ✅ 规格已还原 + 客户端写好 + 校验补齐（`python -m orbit article`） |
| 草稿 / 图片上传 / 删除草稿 | ✅ **已实测**：短帖草稿、长文草稿（9 blocks）、图片 presign→PUT→带图草稿→回读、删除全部 `code 0`；测试草稿已清空 |
| 已发布帖子 | ✅ 已发 3 条短帖：`95856047931264`（2026-12-19 18:37，41,021 浏览 / 1 赞 / 0 评）、`95865417491872`（2026-12-19 21:09，46,646 / 1 / 0）、`95874849761664`（2026-12-19 23:43，聊天贴 / #交易之声，发布后约 1 分钟 2,399 浏览，reviewState=2）；另有旧帖 `83711507090912`（2026-08-04，1,215 浏览，不参与本周）。详见 `_research/style/published.md` |
| 工具（只读 + 值守写入） | ✅ `detail` 已修（likeCount / reviewState / tagList / imageList / pluginInfo）；`orbit comments`（只读评论）、`orbit lint`（发布前检查）、`timeline --full/--json`；`orbit delete` / `orbit comment` / `orbit comment-del` / `orbit scheduled` / `orbit unschedule`（写入需 `--yes`，字段来自前端 JS）；`post/article` 支持 `--publish-id`；发布尝试/结果写 `_research/style/publish_attempts.jsonl` |
| 创作者激励（Orbiter）规则与入口 | 📄 见 `docs/research.md` §1 |

> 说明：`GET /modify-info` 返回 `orbitLevel: 0` 是误导（它只用于资料修改，不参与门禁）；门禁真实口径是
> `GET /public/user-info?uid=<你的 uid>` → `orbitLevel=1`。`python -m orbit doctor` / `whoami` 会按真实口径显示。
> 激励周期：每周一 00:00 ~ 周日 23:59 UTC+8（本周 2026-12-14 00:00 ~ 2026-12-20 23:59）；结算前最后 24h（周日 00:00–23:59）不发爆料/吃瓜/争议帖。

---

## 目录结构

```
D:\Project\okx\
├── orbit\                      # 主程序（Python 3.9+，仅标准库）
│   ├── api.py                  #   只读 HTTP 接口（匿名，经代理）
│   ├── signing.py              #   ont SDK needSign 签名复现（Ok-Verify-* 三个头）
│   ├── bridge.py               #   通过 browser-harness 在已登录页面上下文调写接口
│   ├── cli.py                  #   命令行实现
│   └── __main__.py             #   python -m orbit 入口
├── tests\
│   ├── test_signing.py         #   签名算法单元测试（与 Node 参考实现对比过向量）
│   ├── test_payload.py         #   payload 构造 / 前端限制校验单元测试
│   ├── test_cli_helpers.py     #   detail 字段映射 / lint 检查等单元测试
│   └── fixtures\sample_article.md
├── docs\research.md            # 调研报告：接口清单、GitHub 项目、激励规则、客户端对比、官方红线原文摘录
├── docs\posting-sop.md         # 发帖 SOP（含 §3.5 发布前唯一检查表、§5.1 发后值守）
├── docs\topic-radar-and-content-mix.md  # 写前选题雷达（含 X 热搜、爆料 §3.1、相关性三环）
├── docs\format-library.md      # 格式库（内容形态轮换表：A1–A7、B–G、雷达类型 + 轻量写法；不是填空模板）
├── docs\content-strategy.md    # 内容大方向与写作方向（定位、内容矩阵、合规红线）
├── docs\writing-style-analysis.md  # 热门帖写作拆解 v2 大样本：30 作者 × 742 帖 → 风格原型 + 写法参考 + 去 AI 味清单
├── _research\                  # 调研过程产物（JS chunk、下载的仓库、截图、热门帖样本等）；_research/style/published.md 例外进 git（发帖台账）
└── README.md
```

---

## 快速开始

所有命令在 `D:\Project\okx` 目录下执行（Windows Git Bash / PowerShell 均可）。

```bash
# 1) 自检：代理 + 匿名 API + Agent Chrome + 登录态
python -m orbit doctor

# 2) 只读浏览
python -m orbit topics --size 10                 # 话题榜
python -m orbit topic 94737582999264             # 话题详情 + 热门帖（--latest 看最新）
python -m orbit search BTC --size 10             # 按币种搜帖
python -m orbit detail 95488854140512            # 帖子详情（含 reviewState / likeCount / tagList / imageList / pluginInfo）
python -m orbit comments 95488854140512          # 只读评论列表（--json 原样输出）
python -m orbit timeline 926106562207461376      # 某作者时间线（--full 打完整正文；--json 原样输出）
python -m orbit whoami                           # 账号 + 星球居民状态（OrbitGuard 真实口径）
python -m orbit drafts                           # 草稿列表

# 3) 发布前检查（只读、不联网）
python -m orbit lint --text-file drafts/2026-12-19-btc-a-3.md
#    输出：字数（JS UTF-16）/ $ 与 # 数量 / 风险句 / 问号结尾 / 红线词 / AI 味词 / 相对时间词（提示）/ 0x 地址 / 删帖评论高危词 等

# 4) 发短帖（先 dry-run 看请求体；确认后加 --yes 真正发出）
#    限制：正文 ≤500 字（JS UTF-16）；图片 ≤4 张；$币种标签 ≤3 个；#话题标签 ≤1 个（前端代码）；两次发帖间隔 ≥15 分钟
python -m orbit post --text 'BTC 今日观察 $BTC #CryptoPostQuantumShift' \
    --cash-tag BTC --topic CryptoPostQuantumShift --topic-id 94737582999264 --dry-run
python -m orbit post --text '...' --yes

# 5) 发长文（Markdown 文件 → articleBody；标题 ≤100 字，正文 ≤100000 字，图 ≤50 张）
python -m orbit article --title "标题" --file tests/fixtures/sample_article.md --dry-run
python -m orbit article --title "标题" --file article.md --yes

# 6) 草稿（低风险探针；不带 group/publishId/title）
python -m orbit draft-save --text '草稿内容 $BTC' --cash-tag BTC --dry-run

# 7) 发后值守 / 写操作（都会先登录 + 交互确认；非交互必须加 --yes）
python -m orbit scheduled                                   # 只读：定时帖列表（--json 原样）
python -m orbit unschedule <contentId> --yes                # 取消定时帖
python -m orbit comment <contentId> --text '回复内容' --yes  # 评论（--reply-to <commentId> 为回复某条评论）
python -m orbit comment-del --content-id <contentId> --comment-id <commentId> --yes  # 删评（帖主/本人）
python -m orbit delete <contentId> --yes                    # 删帖（不可逆；删前确认本周还有别的在线原创帖）
```

校验规则（`orbit/cli.py`，与前端编辑器一致）：`post` / `draft-save` 会检查 500 字、图片 ≤4、`$币种 ≤3`、`#话题 ≤1`、
标签必须出现在正文里、定时至少 15 分钟后；`article` 检查标题 ≤100 字、正文 ≤100000 字、图片 ≤50。
`publishId` 用 36 位 UUID（`crypto.randomUUID()` 同款），可用 `--publish-id` 复用（重试防重复发）；`imageList` 的 width/height/fileSize 为字符串。
`orbit lint` 只读检查字数、标签、风险句、问号结尾、红线词/相对时间词/AI 味词，并硬性拦截模板化/框架化写法（冒号标签含 `• 阻力：`/`一，关键位：`、问答体 `问：…答：…`/`Q：…A：…`/三问三答、模板化喊话问句「大家/你们…？」）（SOP §3.5 用）。
`post` / `article` 另支持 `--topic-id`、`--plugin-file`（预测卡等）、`--schedule`、`--content-id`。

环境变量（可选）：

| 变量 | 默认 | 说明 |
|---|---|---|
| `OKX_PROXY` | `http://127.0.0.1:7897` | 访问 okx.com 的本地代理；设 `direct` 强制直连 |
| `OKX_REGION` | `JP` | `x-site-info` 里的地区（搜索接口必须带对，`JP`/`SG`/`US`/`HK` 实测都能出结果） |
| `OKX_TZ` | `Asia/Shanghai` | 定时发布的 `localTz` |
| `OKX_BH_OWNER` | `okx` | browser-harness 的 owner 名（共享同一个标签页） |

---

## 登录（一次性，需要你本人操作）

> 2026-12-19 已登录 ✅：cookie `token` 与 `localStorage.token_expire_time` 到 **2027-01-02 14:06 UTC+8** 过期（约 14 天）。
> 登录态持久化在 Agent Chrome 的配置目录，**不需要每次登录**；到期后再按下面步骤重登一次即可。

写接口（发帖/发文章/草稿/图片）需要 OKX 登录态。登录态保存在 **Agent Chrome** 的独立配置里
（`~/.chrome-harness-profile`，CDP 端口 9333），与你平时用的 Chrome 互不影响。

1. 如果 Agent Chrome 没在运行：在 Git Bash 执行
   `~/.local/bin/browser-harness-chrome`（或在 cmd 里运行 `%USERPROFILE%\.local\bin\browser-harness-chrome.cmd`）。
2. 找到这个 Chrome 窗口（通常最小化在任务栏），打开 <https://www.okx.com/zh-hans/orbit>，
   点「登录」→ 用 OKX App 扫码（或账号 + 密码 + 2FA）完成登录，并完成可能弹出的人脸/验证码。
3. 回到终端执行 `python -m orbit doctor`，看到「已登录 ✅」即完成。

> 说明：登录态只存在这个 Chrome 配置目录里，本工具**不读取、不导出、不保存** Cookie 或密码。

---

## 接口说明（已实测/已还原）

### 一、只读接口（匿名 HTTP，经代理即可）

基址 `https://www.okx.com`；除特别说明外都返回 `{"code":"0","data":...}`。

| 接口 | 参数 | 说明 |
|---|---|---|
| `GET /priapi/v5/rubik/content/topic/list/1` | `size`, `cursor` | 话题榜（`contentTopicList[]`） |
| `GET /priapi/v5/rubik/content/topic/1` | `id` | 单个话题信息 |
| `GET /priapi/v5/rubik/content/topic/detail/1` | `id`, `group=USDT`, `size`, `type=1热/0最新`, `cursor` | 话题下的帖子（`contentDataList[]`） |
| `GET /priapi/v5/rubik/public/content/search/1` | `coinName`, `size`, `cursor`，**须带 `x-site-info` 头** | 按币种搜帖（不带 `x-site-info` 返回空列表） |
| `GET /priapi/v5/rubik/public/content/feed/1` | `cursor`, `size` | 推荐流 |
| `GET /priapi/v5/content/public/detail/1` | `contentId` | 帖子详情（`contentList[0]`；长文正文另见 `contentOssUrl` 指向的 JSON） |
| `GET /priapi/v5/content/public/timeline/1` | `queryName=<authorId>`, `type=3`, `cursor` | 作者时间线 |
| `GET /priapi/v5/content/public/comments` | `contentId`, `size`, `cursor` | 评论列表 |
| `GET /priapi/v5/content/public/user-info` | `authorId` | 作者公开资料 |

`x-site-info` = `base64({"region": "JP", "code": "OKX_GLOBAL", "entity": 1})` 再整体反转（见 `orbit/api.py:encode_site_info`）。

### 二、写接口（需要登录态 + 页面上下文调用）

| 接口 | 说明 |
|---|---|
| `POST /priapi/v5/content/ugc/publish` | 发短帖。字段：`content`（必填，≤500 字）、`title`（可选，短帖编辑器不发）、`imageList`（`[{url,width,height,fileSize}]`，width/height/fileSize 为字符串，≤4 张）、`contentTags.cashTagList`（`[{tag:"$BTC",coinName:"BTC",position:[1]}]`，≤3 个）、`contentTags.hashTagList`（`type`: 4=话题 `#xxx` / 2=@提及 / 1=链接；`position` 为从 1 开始的出现序号；**话题 ≤1 个**）、`sentiment`、`pluginList`、`group:"USDT"`、`publishId`（36 位 UUID，`crypto.randomUUID()`）、`scheduledAt`（毫秒）+ `localTz`（IANA 时区名）、`contentId`（编辑定时帖） |
| `POST /priapi/v5/content/article/publish` | 发长文。字段：`title`、`articleBody = {version:1, blocks:[...]}`（block 类型：paragraph / heading / blockquote / bulletList / orderedList / divider / image / tradingPlugin）、`coverPhoto`、`draftId`、`publishId`、`scheduledAt`+`localTz`、`contentId` |
| `POST /priapi/v5/content/ugc/draft`、`/ugc/articleDraft` | 存草稿 |
| `GET /priapi/v5/content/ugc/drafts`、`/ugc/draft/{id}`、`POST /ugc/deleteDraft` | 草稿列表/详情/删除 |
| `POST /priapi/v5/content/image/presign` | 图片上传：`{requestId}` → `{presignUrl, imageUrl}`，再 `PUT presignUrl` 传二进制，`imageUrl` 即 `imageList[].url` |
| `GET /priapi/v5/content/ugc/publishPermission`、`POST /ugc/agreeTnc` | 发帖权限 / 同意条款 |
| `POST /priapi/v5/content/ugc/delete {contentId}` | 删除自己的帖子（无额外安全头；**App 手动或后续接 CLI**；删除不可逆，删帖/下线帖不计奖） |
| `POST /priapi/v5/content/user/comment`、`/user/comment-del` | 评论 / 删评（需 x-sec-token；字段未完全验证，**目前 App 手动**） |
| `GET /priapi/v5/content/ugc/scheduled/list`、`/ugc/scheduled/detail/{contentId}`、`POST /ugc/deleteScheduled` | 定时帖列表 / 详情 / 删除（未接 CLI） |
| `GET /priapi/v5/content/orbiter/*` | 创作者（Orbiter）数据：`earnings`、`earnings-history`、`tasks`、`academy`、`profile-summary`、`profile-badges`、`top-posts`、`getKeyMetrics` 等（需登录） |

### 三、为什么写接口必须在「页面上下文」里调

发帖类 POST 除了登录 Cookie，还要站点 SDK 动态生成的 4 组安全头：

1. **`x-sec-token`** —— 页面 JS `generateSecToken({method,url})` 生成（含浏览器指纹 + 时间，800 字符左右）。
2. **`Ok-Verify-Token` / `Ok-Timestamp` / `Ok-Verify-Sign`** —— ont SDK 的 `needSign` 签名
   （token 的 SHA-256 十六进制串按时间窗口轮转取 32 位作 HMAC-SHA256 密钥，签名串 = 路径 + 请求体 JSON）。
   算法已在 `orbit/signing.py` 完整复现，并与 JS 参考实现做过向量比对（`tests/test_signing.py`）。
3. **`X-Client-Signature` / `X-Request-Timestamp` / `X-Client-Signature-Version`** —— 登录后 ont SDK 用设备密钥对请求签名。
4. **`Authorization`** —— 登录 token（Cookie `token`），以及 `Devid` / `X-Site-Info` / `X-Id-Group` / `Platform` 等。

这些由页面里的 `window.utils.ont` SDK 统一处理（`get/post/put/delete`）。所以
`orbit/bridge.py` 通过 `browser-harness` 在已登录的 OKX 页面上直接调用 `window.utils.ont.post(...)`，
同时用页面里的 `generateSecToken` 生成 `x-sec-token`——这是最稳、最贴近真实用户操作的路径。

未登录时 `window.utils.ont` 的调用会触发跳转登录页，所以 `bridge.py` 所有调用都带了
`customToLogin` 拦截：未登录只会返回错误，不会让页面跳走。

---

## GitHub 上的相关接口 / 工具（调研结论）

详见 `docs/research.md`。一句话结论：
- **没有**官方开放的「OKX 星球发帖 HTTP API / 官方 MCP」；
- 社区现有做法分两类：**浏览器自动化**（如 `Zacisnewuser/okx-orbit-publisher-skill`，MIT，聊天式运营 Skill，只操作已登录 Chrome，不碰 Cookie）和**只读 JSON API 抓取**（如 `lianghua1/emotion-fetchers`，其中记录了 `/priapi/v5/rubik/...` 读接口）；
- 本项目的做法 = 读走 JSON API（快）+ 写走已登录页面上下文的 `window.utils.ont`（稳）。

---

## 内容方向与写作（发帖前必读）

- [`docs/posting-sop.md`](docs/posting-sop.md) —— 发帖 SOP：发前回看上一条 → 选题 / 选格式 → 写稿 → `orbit lint` + dry-run → 定时 / 到点复核 → 发布 → 发后值守 → 登记；**§3.5 是唯一检查表**（含四个勾：去 AI 味 / 结尾跟最近两条 / 话题来源与相关性三环 / 该不该换非盘面）。
- [`docs/topic-radar-and-content-mix.md`](docs/topic-radar-and-content-mix.md) —— 写前雷达：内容类型掺着来（只有对当前行情/市场有重大冲击的重点内容才优先）；大事件判定；X/推特热搜与 CoinGecko trending；相关性三环；「其他内容」类型库；爆料/吃瓜 §3.1（红线 + 发后值守）。
- [`docs/format-library.md`](docs/format-library.md) —— 格式库（内容形态轮换表，不是填空模板）：盘面 A1–A7、B–G、雷达类型 + 轻量写法；轮换规则与「能相邻 / 要隔开」速查；问答体已淘汰。
- [`docs/content-strategy.md`](docs/content-strategy.md) —— 大方向：定位「4 年实盘交易者的 BTC/ETH 策略与风控笔记」；内容矩阵（方向性参考，不设周配额）；栏目参考；合规红线（官方原文摘录见 `docs/research.md`）。
- [`docs/writing-style-analysis.md`](docs/writing-style-analysis.md) —— 热门帖写作拆解 **v2 大样本**（30 位作者 × 每人最多 28 帖 = 742 条唯一帖 + 300 条代表帖逐条阅读；另附 v1 369 条候选池）：大盘量化、**10 种风格原型**、30 位作者榜单、首句钩子 8 式、语气画像、**A1–A7 / B–G 写法参考（§7 早期骨架中的冒号标签/问答体已作废，不要照抄）**、§6.4「去 AI 味」清单、「热帖外壳 + 我们的思考」公式；检查清单已合并至 `docs/posting-sop.md` §3.5。
- 样本原始数据与复现脚本：`_research/style/`（`raw/authors/` 30 个作者 JSON、`authors_report.txt` 统计报告、`author_digest.txt` 代表帖摘录、`collect.py` / `collect_authors.py` / `aggregate_authors.py`）。

---

## 安全与合规提醒

- 只操作星球内容区域；**不进入交易、资产、资金、账户设置**。
- **不绕过**登录、人脸、验证码；登录由你本人在 Agent Chrome 窗口完成。
- 发布是**公开动作**：`post` / `article` 默认需要 `--yes` 或在交互终端里确认；建议永远先 `--dry-run`。发后按 SOP §5.1 值守 / 删帖 / 评论区更正（删帖不可逆，删前先确认本周还有别的通过审核原创帖在线；CLI 暂无写入命令时在 App 手动）。
- 尊重平台规则与频率限制（每天有发帖上限），不发同质化内容、不刷量。
- 本项目不保存任何 Cookie、密码或 token 到文件。
