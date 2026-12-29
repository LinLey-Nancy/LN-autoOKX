<div align="center">

# LN-autoOKX

**OKX 星球（Orbit）内容运营自动化工具集**

只读数据接口 + 浏览器上下文写入 + 全链路 LLM 内容流水线（纯标准库，零第三方依赖）

</div>

---

> [!CAUTION]
> ## ⚠️ 免责声明
>
> 使用本项目前请务必阅读。打开、下载、运行本仓库的任何代码，即视为您已理解并同意以下全部条款。
>
> 1. **不构成投资建议**
>    本项目及其生成的任何内容（包括但不限于行情分析、选题计划、草稿与观点）仅用于技术研究与个人学习，**不构成任何形式的投资建议、要约或承诺**。加密资产价格波动剧烈，风险极高，据此操作产生的任何盈亏由使用者自行承担。
>
> 2. **仅供学习和参考**
>    本项目是一次自动化与内容流水线的技术试验，提供的代码与文档仅供学习和参考。使用者须自行评估其适用性与风险，因使用本项目产生的一切后果由使用者自行承担，作者概不负责。
>
> 3. **严禁违反平台与社区规则**
>    使用者必须严格遵守 OKX 平台用户协议、OKX 星球社区规范及所在司法辖区的法律法规。**严禁**利用本项目刷量、发布同质化内容、规避风控、绕过登录/人脸/验证码，或从事任何违反社区规则的行为。因违规使用导致的一切后果由使用者本人承担。
>
> 4. **风险自担**
>    本项目按"现状（AS IS）"提供，不附带任何明示或默示的担保。作者不对接口变更、数据准确性、账号安全或任何直接或间接损失承担责任。

---

## 📖 这是什么

围绕 OKX「星球」（OKX Orbit，<https://www.okx.com/zh-hans/orbit>）的一套内容运营自动化工具集，目标是以最少人工干预完成 **选题 → 写稿 → 审稿 → 发布 → 流量复盘** 的完整闭环。

仓库包含两个相互独立、又可衔接的部分：

| 模块 | 作用 | 一句话说明 |
|---|---|---|
| **`orbit/`** | 手动操作 CLI | 星球只读接口 + 经「已登录浏览器页面上下文」的安全写接口 |
| **`automation/`** | 自动化系统 | SQLite 存储 + 采集 + LLM 内容流水线 + 多重门禁安全发布 + 调度 |

> 社区没有官方开放的发帖 HTTP API；本项目的做法是 **读走公开 JSON 接口（快）+ 写走已登录页面上下文（稳）**，不读取、不导出、不保存任何 Cookie 或密码。

---

## 🏗️ 系统架构

```
orbit/                       # 主程序（Python 3.9+，仅标准库）
├── api.py                   #   只读 HTTP 接口（匿名，经本地代理）
├── signing.py               #   ont SDK needSign 签名复现（Ok-Verify-* 头）
├── bridge.py                #   经 browser-harness 在已登录页面上下文调写接口
├── cli.py                   #   命令行实现
└── __main__.py              #   python -m orbit 入口

automation/                  # 自动化系统（纯标准库）
├── config.py                #   环境变量 / .env 加载
├── db.py                    #   SQLite 连接、迁移与读写
├── collect.py               #   只读采集（话题榜 / 搜索 / 行情）
├── metrics.py               #   已发帖流量、评论回采与告警
├── llm.py                   #   LLM 封装（claude_cli / openai_compat，JSON 修复，多候选盲评）
├── pipeline.py              #   内容流水线（plan/outline/draft/review/gate/prepare）
├── publisher.py             #   多重门禁安全发布（幂等 publish_id + 发后回读）
├── replies.py               #   评论分类、回复草稿与延迟自动回复
├── capture.py               #   公开网页自动截图（黑名单 + 空白图检测）
├── media.py                 #   图片格式 / 大小 / 分辨率校验
├── digest.py                #   近 N 天复盘摘要
├── scheduler.py             #   可迁移单次心跳调度器（租约锁）
├── tg_bot.py                #   极简双向 Telegram Bot
├── notify_tg.py             #   Telegram 通知
├── market.py / rules.py / similarity.py / health.py / history.py
├── prompts/                 #   各步骤 LLM 提示词（可直接改文本调优）
└── cli.py                   #   python -m automation 入口

docs/                        # 调研报告与写作/运营规范（发帖前必读）
scripts/                     # Windows 计划任务安装、数据库迁移
tests/                       # 单元测试（签名、payload、流水线等）
drafts/                      # 草稿与已产出内容（含配图）
_research/                   # 调研过程产物（JS chunk、样本、截图等）
```

---

## 🚀 快速开始

> 以下命令在仓库根目录执行（Windows Git Bash / PowerShell 均可）。**默认建议先 `--dry-run`，确认无误后再加 `--yes` 真正发出。**

### `orbit` 手动操作

```bash
# 自检：代理 + 匿名接口 + Agent Chrome + 登录态
python -m orbit doctor

# 只读浏览
python -m orbit topics --size 10              # 话题榜
python -m orbit search BTC --size 10          # 按币种搜帖
python -m orbit detail <contentId>            # 帖子详情（reviewState / likeCount / …）
python -m orbit whoami                        # 账号 + 星球居民状态（OrbitGuard 真实口径）
python -m orbit drafts                        # 草稿列表

# 发布前检查（只读、不联网）
python -m orbit lint --text-file drafts/xxx.md

# 发短帖 / 长文（先 dry-run 看请求体，确认后加 --yes）
python -m orbit post --text '…' --cash-tag BTC --dry-run
python -m orbit article --title "标题" --file article.md --dry-run

# 发后值守（写操作需 --yes）
python -m orbit comment <contentId> --text '…' --yes
python -m orbit delete <contentId> --yes      # 删帖，不可逆
```

### `automation` 自动化流水线

```bash
python -m automation init              # 建库 + 默认设置
python -m automation health            # 只读健康检查
python -m automation collect           # 采集话题榜 / 行情
python -m automation plan              # 生成当日发帖计划
python -m automation prepare           # outline → draft → review → gate（停在 ready）
python -m automation capture           # 自动截取公开配图
python -m automation publish           # 全部门禁通过后安全发布
python -m automation metrics           # 回采流量与评论
python -m automation digest            # 近 N 天复盘摘要
python -m automation tick              # 单次调度心跳（供计划任务唤起）
python -m automation run-loop          # 前台常驻循环调度
```

---

## 🔑 登录（一次性，需本人操作）

写接口（发帖 / 长文 / 草稿 / 图片）需要 OKX 登录态，保存在 **Agent Chrome** 的独立配置（`~/.chrome-harness-profile`，CDP 端口 9333），与日常 Chrome 互不影响，**不需要每次登录**。

1. 启动 Agent Chrome：`~/.local/bin/browser-harness-chrome`（或 `%USERPROFILE%\.local\bin\browser-harness-chrome.cmd`）；
2. 在该窗口打开 <https://www.okx.com/zh-hans/orbit>，扫码 / 账号密码 + 2FA 完成登录与可能的人脸验证；
3. 终端执行 `python -m orbit doctor`，看到「已登录 ✅」即完成。

> 登录态只存在该 Chrome 配置目录里，工具本身不读取、不导出、不保存任何 Cookie 或密码。

---

## 🔌 接口概览

- **只读接口（匿名，经本地代理）**：话题榜 / 话题帖 / 按币种搜索 / 推荐流 / 帖子详情 / 作者时间线 / 评论 / 公开资料。基址 `https://www.okx.com`，除搜索须带 `x-site-info` 头外均可直接调用。
- **写接口（需登录 + 页面上下文）**：短帖 `POST /content/ugc/publish`、长文 `POST /content/article/publish`、草稿与图片上传、删帖、评论、定时帖等。
- 发帖类 POST 除登录 Cookie 外还需页面 SDK 动态生成的多组安全头（`x-sec-token`、`Ok-Verify-*`、`X-Client-Signature` 等）。`orbit/signing.py` 已复现 `needSign` 签名（含测试向量比对），`orbit/bridge.py` 通过已登录页面的 `window.utils.ont.post(...)` 发起请求，是最稳、最贴近真实用户操作的路径。

> 完整接口字段、限制与调研结论见 [`docs/research.md`](docs/research.md)。

---

## ⚙️ 配置

所有配置通过环境变量或 `.env`（已被 `.gitignore` 忽略）提供，完整可选项见 [`.env.example`](.env.example)。常用项：

| 变量 | 默认 | 说明 |
|---|---|---|
| `OKX_PROXY` | `http://127.0.0.1:7897` | 访问 okx.com 的本地代理；`direct` 强制直连 |
| `OKX_CDP_URL` | `http://127.0.0.1:9333` | Agent Chrome CDP 地址 |
| `OKX_AUTHOR_ID` | — | OKX 星球作者 authorId |
| `LLM_BACKEND` | `claude_cli` | LLM 后端（`claude_cli` 或 `openai_compat`） |
| `TG_BOT_TOKEN` / `TG_CHAT_ID` | — | Telegram 通知（真实值只放 `.env`） |

---

## 📝 内容方向与写作规范

发布公开内容前建议通读 `docs/` 下的运营文档：

- [`docs/posting-sop.md`](docs/posting-sop.md) — 发帖 SOP（§3.5 发布前唯一检查表、§5.1 发后值守）
- [`docs/content-strategy.md`](docs/content-strategy.md) — 内容定位与合规红线
- [`docs/topic-radar-and-content-mix.md`](docs/topic-radar-and-content-mix.md) — 选题雷达与内容配比
- [`docs/format-library.md`](docs/format-library.md) — 格式模板轮换表
- [`docs/writing-style-analysis.md`](docs/writing-style-analysis.md) — 热门帖风格拆解

---

## 🛡️ 安全与合规红线

- 只操作星球内容区域，**不进入交易、资产、资金、账户设置**；
- **不绕过**登录、人脸、验证码，登录由本人在 Agent Chrome 窗口完成；
- 发布是**公开动作**：写操作默认需 `--yes` 或交互确认，建议永远先 `--dry-run`；
- 尊重平台规则与频率限制，不发同质化内容、不刷量；
- 本项目不保存任何 Cookie、密码或 token 到文件。

---

## 📄 许可与责任

本项目仅供学习与研究参考，**不构成投资建议**。使用者应自行遵守 OKX 平台规则与所在辖区的法律法规；因使用本项目（含违反平台规则、触发风控等）产生的一切后果由使用者本人承担，作者不承担任何责任。详见顶部 [⚠️ 免责声明](#️-免责声明)。
