# 提示词文件说明（automation/prompts）

本目录存放发送给 LLM 的大部分提示词，均为 UTF-8 的 `.md` 文件。代码通过
`automation/prompts_loader.py` 的 `load_prompt()` / `render_prompt()` 读取。

- **占位符写法**：`{{variable_name}}`（双花括号）。提示词里的 JSON 示例只有单花括号
  `{ ... }`，不会触发替换，也不使用 `str.format()`，可以放心改 JSON 格式示例。
- **缺变量行为**：默认 `strict=True`，模板里出现未提供的 `{{占位符}}` 会抛出清晰的
  `ValueError`；`strict=False` 时未提供的占位符原样保留。新增/修改占位符时必须同步
  所有调用处和本 README 的占位符表。
- **覆盖目录**：默认读取 `<仓库根>/automation/prompts`；可在 `.env` 设置
  `OKX_PROMPTS_DIR=<目录>` 指向自定义目录（同名文件优先用自定义目录，缺失时回退包内默认目录）。
- 改完文本不需要改代码，但请保留原有 JSON 输出格式契约与占位符，否则解析会失败。

## 提示词清单（含占位符）

| 文件 | 对应步骤 / 用途 | 包含的占位符 |
|---|---|---|
| `pipeline_plan_system.md` | 流水线 `plan_day`：系统约束（BTC/ETH 交易者视角） | 无 |
| `pipeline_plan_user.md` | 流水线 `plan_day`：生成某天发帖计划（JSON，含读者提问/个人观点/预测卡/长文试验） | `post_date`、`weekday`、`is_settlement_window`、`min_posts`、`max_posts`、`min_interval`、`quiet_start`、`quiet_end`、`now_hhmm`、`post_kind_plan_hint`、`comment_seeds_block`、`user_notes_block`、`prediction_cards_block`、`guidelines_summary`、`recent_context`、`topic_lines`、`material_lines` |
| `pipeline_outline_system.md` | 流水线 `outline`：系统约束 | 无 |
| `pipeline_outline_user.md` | 流水线 `outline`：生成 3 个结构骨架 | `post_meta`、`length_hint`、`topic_line`、`materials_block`、`user_notes_block`、`recent_context`、`guidelines_summary` |
| `pipeline_outline_rubric.md` | 流水线 `outline`：独立盲评打分标准 | 无 |
| `pipeline_draft_system.md` | 流水线 `draft`：写稿人设与约束 | 无 |
| `pipeline_draft_user.md` | 流水线 `draft`：按骨架写 2 篇初稿 | `post_meta`、`outline_text`、`snapshot_text`、`materials_block`、`user_notes_block`、`recent_ctx_text`、`guidelines_summary`、`ending_hint`、`tag_hint`、`now_local`、`disclaimer_hint`、`length_hint` |
| `pipeline_draft_rubric.md` | 流水线 `draft`：独立盲评选出更自然的一篇 | 无 |
| `pipeline_review_system.md` | 流水线 `review`：独立审稿人系统约束 | 无 |
| `pipeline_review_user.md` | 流水线 `review`：逐项审稿清单（[硬]/[软]）+ JSON 输出 | `post_date`、`target_at`、`now_local`、`post_meta`、`draft_text`、`snapshot_text`、`materials_block`、`user_notes_block`、`recent_block`、`recent_endings`、`guidelines_summary`、`length_hint` |
| `pipeline_rewrite_system.md` | 流水线 `review` 未通过时的定向返修系统约束 | 无 |
| `pipeline_rewrite_user.md` | 流水线 `review` 定向返修正文（只改 error 级问题） | `post_meta`、`draft_text`、`issue_lines`、`snapshot_text`、`materials_block`、`user_notes_block`、`recent_ctx_text`、`outline_text`、`now_local`、`ending_hint`、`disclaimer_hint`、`guidelines_summary`、`length_hint` |
| `user_note_freshness_system.md` | 个人观点 LLM 时效复核：系统约束 | 无 |
| `user_note_freshness_user.md` | 个人观点 LLM 时效复核：结合当前时间/目标发布时间/最新快照/帖子主题判断是否过期 | `now_local`、`target_at`、`post_theme`、`snapshot_text`、`note_text`、`note_created_at`、`note_scope`、`note_expires_at`、`note_anchors` |
| `replies_classify_system.md` | 评论分类 `classify_and_queue_comments`：系统约束与五类定义 | 无 |
| `replies_classify_user.md` | 评论分类：单条评论输入 | `post_text`、`comment_text` |
| `replies_draft_system.md` | 评论回复草稿 `_generate_reply_draft`：系统约束 | 无 |
| `replies_draft_user.md` | 评论回复草稿：帖子 + 评论者 + 评论内容 | `post_text`、`author`、`comment_text` |
| `replies_suggest_system.md` | 评论 AI 回复建议 `/ai`：结合帖子的分析与回复策略 | 无 |
| `replies_suggest_user.md` | 评论 AI 回复建议 `/ai`：帖子上下文 + 评论 + 分类（中文标签+建议策略） | `post_context`、`comment_author`、`comment_text`、`comment_classification` |
| `digest_summary_system.md` | 复盘摘要 `build_digest`：系统约束 | 无 |
| `digest_summary_user.md` | 复盘摘要：统计数据 JSON 输入（含 by_post_kind / by_topic_source） | `payload_json`、`days` |
| `tg_bot_qa_system.md` | Telegram Bot 自由文本问答 `_answer_free_text` | 无 |

> 说明：`README.md` 本身仅作说明，不会被 `render_prompt()` 渲染。

## 内联提示词（不在本目录）

以下提示词仍内联在 Python 代码中，修改时请同步检查：

- `automation/llm.py`：
  - `DEFAULT_JUDGE_SYSTEM`（盲评评委系统提示词）
  - `_build_repair_prompt()`（JSON 修复提示词）
  - `_candidate_prompt()`（候选 2/3 的差异化写作方向）
  - `_build_judge_prompt()`（盲评 prompt：完整 rubric + `judge_context` 精简上下文，不截断 2000 字）
- `automation/tg_bot.py`：`_answer_free_text()` 里 `【当前数据库摘要】/【用户问题】` 的外层定界包装
  （核心约束在 `tg_bot_qa_system.md`）。

## 个人观点投喂（user_notes）与时效校验

- Telegram `/note`（别名 `/idea`、`/投喂`）录入个人看盘原话，自动分类为
  `price`（8h）/ `event`（18h）/ `evergreen`（7d）/ `general`（24h），并提取币种与价位锚点。
- 每次用于成稿前由 `automation/user_notes.py::select_fresh_notes_for_post()` 做双层核验：
  1) 硬规则：过期 / 已用 / 已删除直接跳过；价位锚点与最新行情快照现价偏离超过阈值
     （默认 3.5%，`OKX_NOTE_MAX_DEVIATION_PCT` / `OKX_NOTE_PRICE_MAX_DEVIATION_PCT` 覆盖）自动标 `expired`；
  2) LLM 复核：使用 `user_note_freshness_system.md` / `user_note_freshness_user.md`，失效同样标 `expired`。
- 通过核验的观点以 `user_notes_block` 注入 `plan_day`（仅作选题/立场参考）与
  `outline` / `draft` / `review` / `rewrite`；**只允许理顺表达、核对最新客观数字，严禁歪曲立场或编造新持仓/经历**。
- 注意区分：`public_data_angle` / `first_hand_note` 只写公开可核验数据切入点，不是用户原话，
  禁止编造个人看盘时间/持仓/盈亏。
- 观点只在帖子进入 `ready` 或 `published` 后标记 `used`；draft 失败只释放预留，不提前消费。

## 读者评论种子（comment_seeds）

- `replies.extract_comment_topic_seeds()` 只从 `classification IN ('normal','correction')`
  的真实评论中筛选并脱敏（不含账号 ID / 联系方式 / @），按提问/纠错/数据/点赞/信息量打分去重。
- `pipeline_plan_user.md` 的 `comment_seeds_block` 鼓励每天酌情吸纳 0–1 条作选题，
  `topic_source` 标「读者提问」；`pipeline_draft_user.md` 要求自然承接但不编造评论、不挂 @。

## 预测卡与栏目名

- **预测卡**：`automation/predictions.py` 只读扫描本地 `drafts/plugin_prediction_<eventId>.json`
  做格式/过期校验，把可用候选通过 `prediction_cards_block` 提供给 `plan_day`（`pipeline_plan_user.md`
  仅在与选题高度匹配时才填 `prediction_event_id`，否则留空），并在 TG `/cards`、CLI `cards` 中只读查看。
  OKX 匿名只读远端发现为可选能力（默认不猜测端点，不可用安全跳过）；发布仍由
  `publisher._resolve_plugin_file` 读取本地文件，不碰登录态写接口。
- **栏目名**：`column_tag` 由 `plan_day` 生成并受 `rules.LOW_FREQ_COLUMNS` 约束：
  「【LinLey 风控笔记】」适度使用（单日约 1/3 且 ≤3 篇、一周 ≤7 篇）；「【周数据复盘】」每周最多 1 次。
- **长文试验**：`posts.post_kind` 默认 `short`（≤500 字）；`long` 每周最多 1 篇、每天最多 1 篇，
  仅限高信息量复盘/专题/清单（`pipeline.py::LONG_POST_MAX_CHARS = 1200`）。短帖仍严格保持 500 字上限。

## 规则摘要（rules.py）

`load_writing_guidelines(config, for_stage=...)` 按阶段手写稳定摘要
（`plan` / `outline` / `draft` / `review` / `rewrite`，不传返回通用完整规则集），
不再从 docs/ 正则抽取并 160 字截断；风险提示句、引流/荐单红线词、常驻避开话题 123/157、
低频栏目上限、扩展资产别名（`ASSET_ALIASES`）与题材标签（`TOPIC_TAG_PATTERNS`）
等常量为 `automation/rules.py` 的单一真相，prompt 与 `pipeline.run_gate` 共用。
