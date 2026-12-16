<#
.SYNOPSIS
  将 Agent Usage Hub 注册为当前用户的 Windows 登录静默自启后台服务（无黑框常驻）。
  优先注册任务计划程序；无管理员权限时自动回退至当前用户 HKCU\...\Run 启动项。
.EXAMPLE
  powershell -ExecutionPolicy Bypass -File .\install_autostart.ps1
  powershell -ExecutionPolicy Bypass -File .\install_autostart.ps1 -Uninstall
#>
param(
    [switch]$Uninstall
)

$TaskName = "AgentUsageHub"
$RunKey = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Run"
$AppDir = Split-Path -Parent $MyInvocation.MyCommand.Path

if ($Uninstall) {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
    Remove-ItemProperty -Path $RunKey -Name $TaskName -ErrorAction SilentlyContinue
    Write-Output "Removed auto-start entries for: $TaskName"
    exit 0
}

$PythonW = (Get-Command pythonw.exe -ErrorAction SilentlyContinue).Source
if (-not $PythonW) {
    $PythonExe = (Get-Command python.exe -ErrorAction Stop).Source
    $PythonW = Join-Path (Split-Path -Parent $PythonExe) "pythonw.exe"
    if (-not (Test-Path $PythonW)) { $PythonW = $PythonExe }
}

$WrapperScript = Join-Path $AppDir "run_hub_silent.pyw"
if (-not (Test-Path $WrapperScript)) {
    throw "Missing launcher script: $WrapperScript"
}

$RegisteredVia = ""
try {
    $Action = New-ScheduledTaskAction -Execute $PythonW -Argument "`"$WrapperScript`"" -WorkingDirectory $AppDir
    $Trigger = New-ScheduledTaskTrigger -AtLogOn
    $Settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit (New-TimeSpan -Days 365)
    Register-ScheduledTask -TaskName $TaskName -Action $Action -Trigger $Trigger -Settings $Settings -Description "Multi-Agent Real-time Usage Hub (Codex, Antigravity, Kimi, Hanako, Claude)" -Force -ErrorAction Stop | Out-Null
    Remove-ItemProperty -Path $RunKey -Name $TaskName -ErrorAction SilentlyContinue
    $RegisteredVia = "ScheduledTask ($TaskName)"
} catch {
    $Cmd = "`"$PythonW`" `"$WrapperScript`""
    Set-ItemProperty -Path $RunKey -Name $TaskName -Value $Cmd
    $RegisteredVia = "HKCU Run Registry ($RunKey\$TaskName)"
}

Write-Output "Registered Windows auto-start via $RegisteredVia"
Write-Output "Runner: $PythonW $WrapperScript"
