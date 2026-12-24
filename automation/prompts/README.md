# 提示词文件说明（automation/prompts）

本目录存放所有发给 LLM 的提示词，均为 UTF-8 的 `.md` 文件。代码通过
`automation/prompts_loader.py` 的 `load_prompt()` / `render_prompt()` 读取。

- **占位符写法**：`{{variable_name}}`（双花括号）。提示词里的 JSON 示例只有单花括号
  `{ ... }`，不会触发替换，也不使用 `str.format()`，可以放心改 JSON 格式示例。
- **缺变量行为**：默认 `strict=True`，模板里出现未提供的 `{{占位符}}` 会抛出清晰的
  `ValueError`；`strict=False` 时未提供的占位符原样保留。
- **覆盖目录**：默认读取 `<仓库根>/automation/prompts`；可在 `.env` 设置
  `OKX_PROMPTS_DIR=<目录>` 指向自定义目录（同名文件优先用自定义目录）。
- 改完文本不需要改代码，但请保留原有 JSON 输出格式契约与占位符，否则解析会失败。

## 提示词清单

| 文件 | 对应步骤 / 用途 | 包含的占位符 |
|---|---|---|
| `pipeline_plan_system.md` | 流水线 `plan_day`：系统约束 | 无 |
| `pipeline_plan_user.md` | 流水线 `plan_day`：生成某天发帖计划（JSON） | `post_date`、`min_posts`、`max_posts`、`min_interval`、`quiet_start`、`quiet_end`、`guidelines_summary`、`recent_context`、`topic_lines`、`material_lines` |
| `pipeline_outline_system.md` | 流水线 `outline`：系统约束 | 无 |
| `pipeline_outline_user.md` | 流水线 `outline`：生成 3 个结构骨架 | `post_meta`、`topic_line`、`materials_block`、`recent_context`、`guidelines_summary` |
| `pipeline_outline_rubric.md` | 流水线 `outline`：独立盲评打分标准 | 无 |
| `pipeline_draft_system.md` | 流水线 `draft`：写稿人设与约束 | 无 |
| `pipeline_draft_user.md` | 流水线 `draft`：按骨架写 2 篇初稿 | `post_meta`、`outline_text`、`snapshot_text`、`recent_ctx_text`、`guidelines_summary`、`ending_hint`、`tag_hint` |
| `pipeline_draft_rubric.md` | 流水线 `draft`：独立盲评选出更自然的一篇 | 无 |
| `pipeline_review_system.md` | 流水线 `review`：独立审稿人系统约束 | 无 |
| `pipeline_review_user.md` | 流水线 `review`：逐项审稿清单 + JSON 输出 | `post_date`、`target_at`、`post_meta`、`draft_text`、`snapshot_text`、`recent_block`、`guidelines_summary` |
| `pipeline_rewrite_system.md` | 流水线 `review` 未通过时的定向返修系统约束 | 无 |
| `pipeline_rewrite_user.md` | 流水线 `review` 定向返修正文 | `post_meta`、`draft_text`、`issue_lines`、`snapshot_text`、`guidelines_summary` |
| `replies_classify_system.md` | 评论分类 `classify_and_queue_comments`：系统约束与五类定义 | 无 |
| `replies_classify_user.md` | 评论分类：单条评论输入 | `post_text`、`comment_text` |
| `replies_draft_system.md` | 评论回复草稿 `_generate_reply_draft`：系统约束 | 无 |
| `replies_draft_user.md` | 评论回复草稿：帖子 + 评论者 + 评论内容 | `post_text`、`author`、`comment_text` |
| `replies_suggest_system.md` | 评论 AI 回复建议 `/ai`：结合帖子的分析与回复策略 | 无 |
| `replies_suggest_user.md` | 评论 AI 回复建议 `/ai`：帖子上下文 + 评论 + 分类 | `post_context`、`comment_author`、`comment_text`、`comment_classification` |
| `digest_summary_system.md` | 复盘摘要 `build_digest`：系统约束 | 无 |
| `digest_summary_user.md` | 复盘摘要：统计数据 JSON 输入 | `payload_json` |
| `tg_bot_qa_system.md` | Telegram Bot 自由文本问答 `LLM_SYSTEM_PROMPT` | 无 |

> 说明：`README.md` 本身仅作说明，不会被 `render_prompt()` 渲染。
