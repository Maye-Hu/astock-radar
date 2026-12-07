param(
    [switch]$Uninstall,
    [string]$Time = "16:30"
)

$TaskName = "AShareValuationRadarDaily"
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$VbsPath = Join-Path $ScriptDir "run-hidden.vbs"

if ($Uninstall) {
    schtasks /delete /tn $TaskName /f 2>$null
    Write-Output "已卸载计划任务: $TaskName"
    exit 0
}

$CurrentUser = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$ActionCmd = "wscript.exe //nologo `"$VbsPath`""

schtasks /create /tn $TaskName /tr $ActionCmd /sc WEEKLY /d MON,TUE,WED,THU,FRI /st $Time /ru $CurrentUser /rl HIGHEST /f
if ($LASTEXITCODE -eq 0) {
    Write-Output "已注册静默盘后计划任务: $TaskName (每个交易日工作日 $Time 执行，无弹窗)"
} else {
    Write-Error "计划任务注册失败，退出码: $LASTEXITCODE"
    exit $LASTEXITCODE
}
