$ErrorActionPreference = 'Stop'
$workerDir = $PSScriptRoot
$entry = Join-Path $workerDir 'hatchet_review_worker.cjs'
$runtime = 'C:\example\node\node.exe'
if (-not (Test-Path -LiteralPath $entry -PathType Leaf)) { throw 'The review worker file is missing.' }
if (-not (Test-Path -LiteralPath $runtime -PathType Leaf)) { throw 'The managed Node.js runtime is missing.' }

$task = @{ TaskPath = '\LocalAI\'; TaskName = 'Hatchet Zettel review worker' }
$description = 'Run the local Hatchet worker for the zettel-2 Notebook review workflow.'
$existing = Get-ScheduledTask @task -ErrorAction SilentlyContinue
if ($existing -and $existing.Description -ne $description) { throw 'The task name is already in use.' }

$owner = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$principal = New-ScheduledTaskPrincipal -UserId $owner -LogonType Interactive -RunLevel Limited
$shell = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
$launch = "-NoLogo -NoProfile -NonInteractive -WindowStyle Hidden -Command `"& '$runtime' '$entry' worker; exit `$LASTEXITCODE`""
$action = New-ScheduledTaskAction -Execute $shell -WorkingDirectory $workerDir -Argument $launch
if ($existing) {
    if ($existing.Actions.Count -ne 1 -or $existing.Actions[0].Execute -ne $shell -or
        $existing.Actions[0].Arguments -ne $launch -or $existing.Actions[0].WorkingDirectory -ne $workerDir) {
        throw 'The existing worker task has a different launch definition. Inspect it before replacing it.'
    }
    if ($existing.State -ne 'Running') { Start-ScheduledTask @task }
    Get-ScheduledTask @task | Select-Object TaskPath, TaskName, State
    return
}
$logon = New-ScheduledTaskTrigger -AtLogOn -User $owner
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -StartWhenAvailable -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
Register-ScheduledTask @task -Action $action -Trigger $logon -Principal $principal -Settings $settings `
    -Description $description | Out-Null
if ((Get-ScheduledTask @task).State -ne 'Running') { Start-ScheduledTask @task }
Get-ScheduledTask @task | Select-Object TaskPath, TaskName, State
