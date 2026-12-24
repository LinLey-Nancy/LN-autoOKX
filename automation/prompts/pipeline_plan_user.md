请为 OKX 星球账号规划 {{post_date}} 的发帖日计划。

【硬性排期要求】
- 篇数：{{min_posts}}–{{max_posts}} 篇（不要超出范围）。
- 任意两篇间隔 ≥ {{min_interval}} 分钟；不要排整点（分钟带随机抖动，如 09:17、11:42）。
- 静默时段 {{quiet_start}}–{{quiet_end}} 内不得发布；时间均在 {{post_date}} 当天（UTC+8）。
- 最近 2 条内不重复结尾（问句 / 陈述）；has_images 不要连续 3 篇相同（有时加图、有时不加）。
- 话题只能从下方存活话题中选，累计已用 ≥2 次或标注不可用的不再使用；每条最多 1 个话题，尽量都挂 1 个贴合话题。
- 内容类型掺着来，别连续 3 篇同一种；避开最近 12 篇用过的题材、钩子、格式与时间点。
- 每条给出明确角度/核心判断（summary），有可用的新数据或新事实切入点；不编造经历/持仓/数字。

【写作与合规底线】
{{guidelines_summary}}

【最近帖子与累计上下文】
{{recent_context}}

【候选话题（仅存活，按热度排序）】
{{topic_lines}}

【近 24h 素材】
{{material_lines}}

【输出 JSON 格式（只输出 JSON，不要解释）】
{
  "posts": [
    {
      "target_at": "{{post_date}}T09:17:00+08:00",
      "format_type": "盘面 A1 关键位速评",
      "ending_type": "问句 或 陈述",
      "topic_id": "话题id或空字符串",
      "topic_title": "话题中文标题或空字符串",
      "topic_source": "常规盘面 / 事件 / 数据 / 热点 / 其他",
      "has_images": 0,
      "summary": "这一条的核心角度与判断（1-2句）",
      "first_hand_note": "可核验的一手观察/公开数据切入点，没有写空字符串"
    }
  ]
}
