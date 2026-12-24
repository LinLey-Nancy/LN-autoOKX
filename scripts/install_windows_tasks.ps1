#Requires -Version 5.1
<#
.SYNOPSIS
  OKX Orbit 自动化 Windows 计划任务注册脚本（保存为 UTF-8 with BOM，兼容 PowerShell 5.1）。

.DESCRIPTION
  - 默认注册每 N 分钟（默认 2 分钟）执行一次 `python -m automation tick` 的计划任务；
  - 可选 -WithDashboard：额外注册登录时自启 `python -m dashboard` 的计划任务；
  - 仓库根目录由脚本所在位置自动推导（scripts\..），不硬编码盘符；
  - 支持 -DryRun 只打印计划、-Uninstall 卸载任务。

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File .\scripts\install_windows_tasks.ps1 -DryRun
  powershell -ExecutionPolicy Bypass -File .\scripts\install_windows_tasks.ps1
  powershell -ExecutionPolicy Bypass -File .\scripts\install_windows_tasks.ps1 -WithDashboard
  powershell -ExecutionPolicy Bypass -File .\scripts\install_windows_tasks.ps1 -Uninstall
#>
[CmdletBinding()]
param(
    [switch]$DryRun,
    [switch]$Uninstall,
    [switch]$WithDashboard,
    [string]$PythonExe = "",
    [int]$IntervalMinutes = 2,
    [string]$TickTaskName = "OKXOrbitAutomationTick",
    [string]$DashboardTaskName = "OKXOrbitDashboard",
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
    try {
        return New-ScheduledTaskAction -Execute $InstallPython -Argument $Arguments -WorkingDirectory $RepoRoot
    } catch {
        # 旧版本系统没有 -WorkingDirectory 时，改用 cmd /c 先切换目录
        $cmdLine = "/c cd /d `"$RepoRoot`" && `"$InstallPython`" $Arguments"
        return New-ScheduledTaskAction -Execute "cmd.exe" -Argument $cmdLine
    }
}

# ---------------------------------------------------------------------------
# 卸载
# ---------------------------------------------------------------------------
if ($Uninstall) {
    foreach ($taskName in @($TickTaskName, $DashboardTaskName)) {
        $existing = Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue
        if ($null -eq $existing) {
            Write-Info "计划任务不存在，跳过：$taskName"
            continue
        }
        if ($DryRun) {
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
if ($WithDashboard) {
    Write-Info "Dashboard 任务：用户 $userName 登录时自启 python -m dashboard"
}

if ($DryRun) {
    Write-Info "[DryRun] 不会修改系统计划任务。"
    Write-Info "[DryRun] 将注册任务：$TickTaskName"
    Write-Info ("[DryRun]   动作：`"{0}`" -m automation tick（工作目录：{1}）" -f $pythonPath, $RepoRoot)
    Write-Info ("[DryRun]   触发器：一次性启动后每 {0} 分钟重复（长期）" -f $IntervalMinutes)
    if ($WithDashboard) {
        Write-Info "[DryRun] 将注册任务：$DashboardTaskName"
        Write-Info ("[DryRun]   动作：`"{0}`" -m dashboard（工作目录：{1}）" -f $pythonPath, $RepoRoot)
        Write-Info ("[DryRun]   触发器：用户 {0} 登录时" -f $userName)
    } else {
        Write-Info "[DryRun] 未指定 -WithDashboard，不注册监控面板自启任务。"
    }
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

if ($WithDashboard) {
    $dashSettings = New-ScheduledTaskSettingsSet `
        -AllowStartIfOnBatteries `
        -DontStopIfGoingOnBatteries `
        -StartWhenAvailable `
        -MultipleInstances IgnoreNew `
        -ExecutionTimeLimit ([TimeSpan]::Zero)
    $dashAction = New-RepoTaskAction -InstallPython $pythonPath -Arguments "-m dashboard"
    $dashTrigger = New-ScheduledTaskTrigger -AtLogOn -User $userName

    Register-ScheduledTask `
        -TaskName $DashboardTaskName `
        -Action $dashAction `
        -Trigger $dashTrigger `
        -Settings $dashSettings `
        -Principal $principal `
        -Description "OKX Orbit 监控面板（登录自启 python -m dashboard）" `
        -Force | Out-Null
    Write-Info "已注册计划任务：$DashboardTaskName"
}

Write-Info "完成。可运行以下命令验证："
Write-Info "  python -m automation tick --dry-run"
Write-Info "  python -m automation status"
Write-Info "注意：默认安全设置 paused=0 / publish_mode=draft_only / auto_reply_enabled=0，不会自动发帖或回评；"
Write-Info "      如需自动发布，请先在面板或数据库把 publish_mode 切到 auto_publish（并确认登录态与代理/CDP）。"
