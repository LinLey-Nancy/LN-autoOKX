#Requires -Version 5.1
<#
.SYNOPSIS
  OKX Orbit 自动化 Windows 计划任务注册脚本（保存为 UTF-8 with BOM，兼容 PowerShell 5.1）。

.DESCRIPTION
  - 默认注册每 N 分钟（默认 2 分钟）执行一次 `python -m automation tick` 的计划任务；
  - 同时注册登录后常驻的 `python -m automation tg-bot` 长轮询计划任务（隐藏窗口，
    每 5 分钟看门狗补起），TG 消息到达后立刻处理，不再等 2 分钟 tick；
  - 配合常驻 tg-bot 请把 .env 的 TG_BOT_ENABLED 设为 0（避免与 tick 短轮询冲突）；
  - 仓库根目录由脚本所在位置自动推导（scripts\..），不硬编码盘符；
  - 支持 -DryRun 只打印计划、-Uninstall 卸载任务。

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File .\scripts\install_windows_tasks.ps1 -DryRun
  powershell -ExecutionPolicy Bypass -File .\scripts\install_windows_tasks.ps1
  powershell -ExecutionPolicy Bypass -File .\scripts\install_windows_tasks.ps1 -Uninstall
#>
[CmdletBinding()]
param(
    [switch]$DryRun,
    [switch]$Uninstall,
    [string]$PythonExe = "",
    [int]$IntervalMinutes = 2,
    [string]$TickTaskName = "OKXOrbitAutomationTick",
    [string]$TgBotTaskName = "OKXOrbitTelegramBot",
    [string]$User = ""
)

$ErrorActionPreference = "Stop"

function Write-Info {
    param([string]$Message)
    Write-Host ("[OKX-Orbit] " + $Message)
}

# 仓库根目录：脚本位于 <repo>/scripts/ 下（按脚本自身位置推导，不硬编码盘符）
$ScriptDir = $PSScriptRoot
if (-not $ScriptDir) {
    $ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
}
try {
    $RepoRoot = (Resolve-Path -LiteralPath (Join-Path $ScriptDir "..")).Path
} catch {
    throw "无法推导仓库根目录（脚本路径：$ScriptDir）"
}

if (-not (Test-Path -LiteralPath (Join-Path $RepoRoot "automation\__main__.py"))) {
    throw "仓库根目录不正确：$RepoRoot（应包含 automation\__main__.py）"
}

function Resolve-PythonPath {
    param([string]$Requested)
    if ($Requested) {
        if (Test-Path -LiteralPath $Requested) {
            return (Resolve-Path -LiteralPath $Requested).Path
        }
        $cmd = Get-Command $Requested -ErrorAction SilentlyContinue
        if ($cmd -and $cmd.Source) {
            return $cmd.Source
        }
        throw "指定的 Python 不存在：$Requested"
    }
    $cmd = Get-Command python -ErrorAction SilentlyContinue
    if ($cmd -and $cmd.Source) {
        return $cmd.Source
    }
    throw "找不到 python：请安装 Python 3.9+ 或用 -PythonExe 指定 python.exe 的完整路径"
}

function Get-CurrentUserName {
    if ($User) { return $User }
    try {
        return [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
    } catch {
        return $env:USERNAME
    }
}

function New-RepoTaskAction {
    param(
        [string]$InstallPython,
        [string]$Arguments
    )
    # 通过 wscript + VBScript 隐藏启动，避免每 N 分钟闪一次黑色控制台窗口；
    # 子进程共享这个隐藏控制台，也不会各自弹窗。
    $launcher = Join-Path $RepoRoot "scripts\run_tick_hidden.vbs"
    if (-not (Test-Path -LiteralPath $launcher)) {
        throw "找不到隐藏启动脚本：$launcher"
    }
    $wscript = Join-Path $env:SystemRoot "System32\wscript.exe"
    $argLine = '//B //Nologo "{0}" "{1}" "{2}" {3}' -f $launcher, $InstallPython, $RepoRoot, $Arguments
    try {
        return New-ScheduledTaskAction -Execute $wscript -Argument $argLine -WorkingDirectory $RepoRoot
    } catch {
        return New-ScheduledTaskAction -Execute $wscript -Argument $argLine
    }
}

# ---------------------------------------------------------------------------
# 卸载
# ---------------------------------------------------------------------------
if ($Uninstall) {
    foreach ($taskName in @($TickTaskName, $TgBotTaskName)) {
        $existing = Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
        if ($null -eq $existing) {
            Write-Info "计划任务不存在，跳过：$taskName"
        } elseif ($DryRun) {
            Write-Info "[DryRun] 将删除计划任务：$taskName"
        } else {
            Unregister-ScheduledTask -TaskName $taskName -Confirm:$false
            Write-Info "已删除计划任务：$taskName"
        }
    }
    exit 0
}

# ---------------------------------------------------------------------------
# 参数校验与解析
# ---------------------------------------------------------------------------
if ($IntervalMinutes -lt 1 -or $IntervalMinutes -gt 1440) {
    throw "-IntervalMinutes 需在 1~1440 之间（当前：$IntervalMinutes）"
}
$pythonPath = Resolve-PythonPath -Requested $PythonExe
$userName = Get-CurrentUserName

Write-Info "仓库根目录：$RepoRoot"
Write-Info "Python：$pythonPath"
Write-Info "Tick 任务：每 $IntervalMinutes 分钟执行 python -m automation tick"
Write-Info "常驻 TG Bot 任务：登录后执行 python -m automation tg-bot（隐藏窗口 + 每 5 分钟看门狗）"

if ($DryRun) {
    Write-Info "[DryRun] 不会修改系统计划任务。"
    Write-Info "[DryRun] 将注册任务：$TickTaskName"
    Write-Info ("[DryRun]   动作：通过 wscript.exe 隐藏运行 `"{0}`" -m automation tick（工作目录：{1}）" -f $pythonPath, $RepoRoot)
    Write-Info ("[DryRun]   启动器：{0}" -f (Join-Path $RepoRoot "scripts\run_tick_hidden.vbs"))
    Write-Info ("[DryRun]   触发器：一次性启动后每 {0} 分钟重复（长期）" -f $IntervalMinutes)
    Write-Info "[DryRun] 将注册任务：$TgBotTaskName"
    Write-Info ("[DryRun]   动作：通过 wscript.exe 隐藏运行 `"{0}`" -m automation tg-bot（工作目录：{1}）" -f $pythonPath, $RepoRoot)
    Write-Info "[DryRun]   触发器：登录后延迟 20 秒启动 + 每 5 分钟看门狗（已在运行时自动跳过）"
    exit 0
}

# ---------------------------------------------------------------------------
# 注册计划任务
# ---------------------------------------------------------------------------
$principal = New-ScheduledTaskPrincipal -UserId $userName -LogonType Interactive -RunLevel Limited
$tickSettings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 15)

$tickAction = New-RepoTaskAction -InstallPython $pythonPath -Arguments "-m automation tick"
$startAt = (Get-Date).AddMinutes(1)
$tickTrigger = New-ScheduledTaskTrigger `
    -Once `
    -At $startAt `
    -RepetitionInterval (New-TimeSpan -Minutes $IntervalMinutes) `
    -RepetitionDuration (New-TimeSpan -Days 3650)

Register-ScheduledTask `
    -TaskName $TickTaskName `
    -Action $tickAction `
    -Trigger $tickTrigger `
    -Settings $tickSettings `
    -Principal $principal `
    -Description "OKX Orbit 自动化调度心跳（每 $IntervalMinutes 分钟执行 python -m automation tick）" `
    -Force | Out-Null
Write-Info "已注册计划任务：$TickTaskName"

# ---------------------------------------------------------------------------
# 注册常驻 TG Bot 计划任务（登录后自动启动 + 每 5 分钟看门狗补起）
# ---------------------------------------------------------------------------
$botAction = New-RepoTaskAction -InstallPython $pythonPath -Arguments "-m automation tg-bot"
$botSettings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -RestartCount 3 `
    -RestartInterval (New-TimeSpan -Minutes 1)
$botLogonTrigger = New-ScheduledTaskTrigger -AtLogOn -User $userName
try {
    # 登录后延迟 20 秒启动，等网络/代理就绪
    $botLogonTrigger.Delay = "PT20S"
} catch {
    # 老系统不支持 Delay 时忽略
}
$botWatchdogTrigger = New-ScheduledTaskTrigger `
    -Once `
    -At ((Get-Date).AddMinutes(1)) `
    -RepetitionInterval (New-TimeSpan -Minutes 5) `
    -RepetitionDuration (New-TimeSpan -Days 3650)

Register-ScheduledTask `
    -TaskName $TgBotTaskName `
    -Action $botAction `
    -Trigger @($botLogonTrigger, $botWatchdogTrigger) `
    -Settings $botSettings `
    -Principal $principal `
    -Description "OKX Orbit Telegram 双向 Bot 常驻长轮询（登录后自动启动，隐藏窗口）" `
    -Force | Out-Null
Write-Info "已注册计划任务：$TgBotTaskName"

# 若当前没有 tg-bot 进程在跑则立刻启动一次（已在跑就不重复启动，避免 409 冲突）
$botProcs = @(Get-CimInstance Win32_Process -Filter "Name = 'python.exe'" -ErrorAction SilentlyContinue | Where-Object {
    $_.CommandLine -and $_.CommandLine -like "*automation tg-bot*"
})
if ($botProcs.Count -gt 0) {
    Write-Info "检测到已有 tg-bot 常驻进程在运行（PID：$($botProcs.ProcessId -join ', ')），不重复启动"
} else {
    Start-ScheduledTask -TaskName $TgBotTaskName
    Write-Info "已启动常驻任务：$TgBotTaskName"
}

Write-Info "完成。可运行以下命令验证："
Write-Info "  python -m automation tick --dry-run"
Write-Info "  python -m automation status"
Write-Info "  Get-ScheduledTask -TaskName 'OKXOrbit*'"
Write-Info "注意：启用常驻 tg-bot 后请把 .env 的 TG_BOT_ENABLED 设为 0（避免与定时 tick 的短轮询冲突）；"
Write-Info "      默认安全设置 paused=0 / publish_mode=draft_only / auto_reply_enabled=0，不会自动发帖或回评；"
Write-Info "      如需自动发布，请先通过 Telegram Bot（/mode auto）或数据库把 publish_mode 切到 auto_publish（并确认登录态与代理/CDP）。"
