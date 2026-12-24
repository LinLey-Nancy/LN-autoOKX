请独立审稿下面这篇 OKX 星球短帖（发布日 {{post_date}}，目标时间 {{target_at}}）。

【帖子元信息】
{{post_meta}}

【待审正文】
<<<DRAFT
{{draft_text}}
DRAFT>>>

【实时行情快照（核对正文数字是否一致；缺失项不应被编造）】
{{snapshot_text}}

【最近 10 篇历史正文（检查是否雷同：钩子/结构/核心判断/句式）】
{{recent_block}}

【写作与合规规范摘要】
{{guidelines_summary}}

【逐项检查清单（任何一项不过则 pass=false 并写进 issues）】
1) fact：事实与实时数字一致性（行情数字、时间、来源/日期、不编造持仓/经历/事件）；
2) judgement：是否有个人判断与失效条件（「如果…就…」「破了…作废」等）；
3) template：是否又是千篇一律的「空仓等回踩 + 止损」套路、缺乏具体角度或新数据；
4) compliance：无喊单/无收益承诺/无诱导互动/无站外引流/无联系方式链接二维码/无编造持仓/无隐私；
5) ai_flavor：去 AI 味——无冒号标签小标题（如「我的看法：」）、无问答体/Q&A、无对仗排比/生造词/套话（综合来看、值得注意的是等）、长短句自然、像真人；
6) time：相对时间词（今晚/今天/明天/昨晚/本周等）是否与发布日一致、绝对日期是否指对；
7) similarity：是否与近 10 篇雷同（开头钩子、结构、核心判断、句式）；
8) format：中文 ≤500 字（JS UTF-16）、$币种 ≤3、#话题 ≤1 且与登记话题原样一致、风险提示句完整、结尾是否符合元信息（最近2条问过则不能问号收尾）、话题是否贴合正文。

【输出 JSON 格式（只输出 JSON，不要解释）】
{
  "pass": true,
  "issues": [
    {"type": "fact|judgement|template|compliance|ai_flavor|time|similarity|format",
     "severity": "error|warn", "quote": "原文片段", "problem": "问题", "suggestion": "具体改法"}
  ],
  "scores": {"fact": 0-10, "judgement": 0-10, "compliance": 0-10, "naturalness": 0-10, "freshness": 0-10},
  "summary": "一句话结论"
}
只有全部硬项通过时才可 pass=true；有任一 error 级问题必须 pass=false。
