# 迁移指南：Windows ↔ Windows / Linux 云服务器

自动化模块（`automation/`）纯标准库、Python 3.9+、零第三方依赖；所有路径默认由仓库根目录推导，不硬编码绝对路径，可整体迁移到另一台 Windows 电脑或 Linux 云服务器。

## 1. 需要打包的文件

| 内容 | 说明 |
|---|---|
| 代码目录 | 整个仓库（至少包含 `automation/`、`orbit/`、`docs/`、`scripts/`、`_research/`、`drafts/`） |
| `.env` | 本机环境变量/密钥（代理、LLM、Telegram 等）；**含密钥，请通过安全渠道传输，不要提交到 git** |
| `data/orbit_auto.db` | SQLite 状态库（帖子、指标、评论、话题、设置、告警）；**建议用在线备份，不要直接拷贝正在写入的 WAL 数据库** |
| `data/captures/` | 自动截图产物（`<data_dir>/captures/<post_date>/post_<id>_<idx>_<kind>.png`）；`image_paths_json` 存的是相对仓库根的路径，需随 `data/` 一并迁移 |
| `logs/` | 可选（排障日志） |
| 待发帖引用的图片 | 若 `posts.image_paths_json` 里有尚未发布的相对路径（如 `drafts/img/xxx.png`、`data/captures/...`），需一并带过去 |
| 预测卡 JSON | 如 `drafts/plugin_prediction_*.json`（发布时按 `prediction_event_id` 自动查找） |

### SQLite 在线备份命令

数据库开启 WAL，运行中直接复制 `.db` 可能拿到不一致快照。任选其一：

```bash
# 方法 A：python 标准库在线备份（Windows / Linux 通用，推荐）
python -c "import sqlite3; src=sqlite3.connect('data/orbit_auto.db'); dst=sqlite3.connect('backup/orbit_auto.db'); src.backup(dst); dst.close(); src.close()"

# 方法 B：sqlite3 命令行
sqlite3 data/orbit_auto.db ".backup 'backup/orbit_auto.db'"
```

恢复时把 `backup/orbit_auto.db` 放回新的 `data/orbit_auto.db` 即可（首次启动会自动执行幂等迁移与默认 settings）。

## 2. 新机器需要改的配置（`.env`）

在仓库根目录建 `.env`（键值对，`KEY=VALUE`，不覆盖已有系统环境变量），按目标机器调整：

```dotenv
# ---- 基础 / 时区 ----
OKX_TZ=Asia/Shanghai

# ---- 网络：云服务器通常直连，填 direct ----
OKX_PROXY=direct
TG_PROXY=direct

# ---- LLM：迁云推荐 openai_compat（claude_cli 需要本机安装并登录 Claude CLI） ----
LLM_BACKEND=openai_compat
LLM_BASE_URL=https://api.example.com/v1
LLM_API_KEY=sk-xxxxxxxxxxxxxxxx
LLM_MODEL=your-model-name
# 如留在有 Claude CLI 的 Windows 本机，也可保持 LLM_BACKEND=claude_cli

# ---- Telegram 通知 / 双向 Bot（可选） ----
TG_BOT_TOKEN=123456:ABC...
TG_CHAT_ID=123456789
TG_BOT_ENABLED=0

# 可选：Agent Chrome CDP（默认 http://127.0.0.1:9333）
# OKX_CDP_URL=http://127.0.0.1:9333

# ---- 提示词与自动截图（阶段 6，可选） ----
# 自定义提示词目录（覆盖同名 .md；默认 <仓库根>/automation/prompts）
# OKX_PROMPTS_DIR=
# 流水线 / 调度器自动截图开关与 CHROME 行为
OKX_CAPTURE_ENABLED=1
OKX_CAPTURE_OWNER=claude
OKX_CAPTURE_AUTO_STOP_CHROME=1
```

说明：
- `OKX_PROXY` / `TG_PROXY` 设为 `direct`（或 `none`/`off`）表示强制直连，忽略系统代理；本机走 Clash 时可填 `http://127.0.0.1:7897`。
- 真实发帖 / 回评依赖 `orbit` 的 Agent Chrome（`browser-harness`）且 `okx.com` 已登录。迁到 Linux 云服务器时，需要自行部署 Chrome + CDP + `browser-harness` 并完成登录；否则可先只跑采集 / 计划 / 摘要 / 回采，把 `publish_mode` 保持 `draft_only`。
- 自动截图（`capture`）与发布会自己检查/启动 Agent Chrome，并在用完后按 `OKX_CAPTURE_AUTO_STOP_CHROME=1` 关闭；需要本机存在 `browser-harness-chrome` / `browser-harness-chrome-stop` 脚本（Windows 在 `~/.local/bin`）。
- 迁移后先核对安全开关（默认即安全）：`paused=0`、`publish_mode=draft_only`、`auto_reply_enabled=0`；确认登录态、代理、图片后再通过 Telegram `/mode auto` 切换自动发布。

## 3. 迁移后自检

```bash
python -m automation status          # 各表数量 / settings / 最新健康
python -m automation health --skip-chrome   # 或 python -m orbit doctor
python -m automation llm-test        # 测试 LLM 通道
python -m automation tick --dry-run  # 查看当前到期任务
```

## 4. 调度器部署

调度器采用「单次心跳」`python -m automation tick`，自带 SQLite 租约锁与心跳，可被任意定时器每 1–2 分钟唤起一次；也提供前台常驻 `python -m automation run-loop --interval 60`。

### 4.1 Windows 新电脑

```powershell
# 只预览
powershell -ExecutionPolicy Bypass -File .\scripts\install_windows_tasks.ps1 -DryRun

# 注册每 2 分钟执行 tick 的计划任务（同时注册登录后常驻的 tg-bot 长轮询任务）
powershell -ExecutionPolicy Bypass -File .\scripts\install_windows_tasks.ps1

# 卸载（两个任务一起删）
powershell -ExecutionPolicy Bypass -File .\scripts\install_windows_tasks.ps1 -Uninstall
```

脚本自动按自身位置推导仓库根目录，不写死盘符；使用 `-PythonExe` 可指定解释器完整路径（例如 `/usr/bin/python3` 或本机 Python 安装路径）。

脚本会注册两个计划任务：
- `OKXOrbitAutomationTick`：每 2 分钟执行 `python -m automation tick`，负责发帖/抓评论/健康检查等定时任务；
- `OKXOrbitTelegramBot`：登录后常驻 `python -m automation tg-bot`（长轮询，隐藏窗口，进程优先级 BelowNormal，每 5 分钟看门狗补起），TG 消息到达后立刻处理。

注意：使用常驻 `tg-bot` 时请把 `.env` 的 `TG_BOT_ENABLED` 设为 `0`（避免与 tick 的短轮询同时拉 `getUpdates` 报 409 冲突）；告警推送由 tick 每轮 flush，不受影响。

### 4.2 Linux cron（每 2 分钟一次 tick）

```cron
# crontab -e
*/2 * * * * cd /opt/okx && mkdir -p logs && /usr/bin/python3 -m automation tick >> logs/cron_tick.log 2>&1
```

想每分钟一次把 `*/2` 改成 `*` 即可。`tick` 自带租约锁，偶尔重叠也不会并发执行。

### 4.3 Linux systemd service 示例

**常驻调度循环** `/etc/systemd/system/okx-scheduler.service`：

```ini
[Unit]
Description=OKX Orbit Scheduler Loop
After=network-online.target

[Service]
Type=simple
WorkingDirectory=/opt/okx
ExecStart=/usr/bin/python3 -m automation run-loop --interval 60
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
```

**或使用 systemd timer 调单次 tick（二选一，更贴近计划任务模式）**

`/etc/systemd/system/okx-tick.service`：

```ini
[Unit]
Description=OKX Orbit Scheduler Tick
After=network-online.target

[Service]
Type=oneshot
WorkingDirectory=/opt/okx
ExecStart=/usr/bin/python3 -m automation tick
TimeoutStartSec=15min
```

`/etc/systemd/system/okx-tick.timer`：

```ini
[Unit]
Description=Run OKX Orbit tick every 2 minutes

[Timer]
OnBootSec=1min
OnUnitActiveSec=2min
AccuracySec=15s
Persistent=true

[Install]
WantedBy=timers.target
```

启用：

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now okx-scheduler.service     # 或：okx-tick.timer
# systemctl status okx-scheduler && journalctl -u okx-scheduler -f
```

环境变量可通过 `/etc/systemd/system/xxx.service` 的 `EnvironmentFile=/opt/okx/.env` 提供（也可把 `.env` 放在 `/opt/okx/.env`，程序默认会自动读取）。

## 5. 注意事项

- **不要同时** 在两台机器上开自动发布 / 自动回复（会共用同一份数据库拷贝但各自发帖）；迁移完成确认新机器正常后再停旧机器。
- 变更 `publish_mode`、`auto_reply_enabled` 需要显式切换，默认永不自动发帖或回评。
- 迁到 Linux 后相对路径仍以仓库根目录为基准；只要保持目录结构（`drafts/img/...`、`data/captures/...`、`.env`、`data/`、`logs/`）即可无缝运行。
- 若从 Windows 复制文本文件到 Linux，注意 `.env` 与稿件文件保持 UTF-8（无 BOM 更稳妥）；PowerShell 安装脚本仅 Windows 使用。
