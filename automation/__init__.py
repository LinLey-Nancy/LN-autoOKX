# -*- coding: utf-8 -*-
"""OKX Orbit 自动化（阶段 1：配置、SQLite 状态库与只读采集层）。

模块：
    automation.config   环境变量 / 可选 .env 加载与配置
    automation.db       SQLite 连接、迁移与读写辅助
    automation.history  从 _research/style/published.md 导入历史帖子
    automation.health   只读健康检查
    automation.collect  只读采集（话题榜 / 搜索 / 行情）
    automation.metrics  已发帖流量、评论回采与告警
    automation.llm      LLM 封装（claude_cli / openai_compat、JSON repair、多候选盲评）
    automation.notify_tg Telegram 通知（发送消息、告警批量推送）
    automation.tg_bot   极简双向 Telegram Bot
    automation.rules    写作规范摘要加载 + 近期上下文聚合
    automation.market   OKX 公开只读行情快照 + 纯函数指标
    automation.similarity 纯 Python 反雷同 / 防机器人检查
    automation.pipeline 内容流水线（plan/outline/draft/review/gate/prepare，停在 ready）
    automation.media    图片校验（PNG/JPEG/WEBP 文件头解析、大小与分辨率）
    automation.publisher 多重门禁安全发布器（幂等 publish_id + 发后回读）
    automation.replies  评论分类、回复草稿与延迟自动回复执行
    automation.digest   近 N 天复盘摘要（指标聚合 + LLM 备忘 + 告警）
    automation.scheduler 可迁移单次心跳调度器（租约锁 + last_run_* 调度）
    automation.cli      命令行入口（python -m automation ...）

纯标准库实现，零第三方依赖。
"""

__version__ = "0.1.0"
