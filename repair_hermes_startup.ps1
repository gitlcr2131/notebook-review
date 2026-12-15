# Operator-only repair, launched by the assistant after Windows elevation approval.
# The notebook user does not execute this script or any other command.
$ErrorActionPreference = 'Stop'
$taskName = 'Hermes_Gateway_16350908'
$vaultRoot = Split-Path -Parent (Split-Path -Parent $PSScriptRoot)
$reportPath = Join-Path $vaultRoot '08-System/Reports/hermes-startup-repair.json'
$backupPath = Join-Path $vaultRoot '08-System/Backups/hermes-gateway-task-elevated-before.xml'
$stage = 'preflight'
try {
@{ passed = $false; status = 'started'; task = $taskName; stage = $stage; checked_at = [DateTimeOffset]::UtcNow.ToString('o') } |
    ConvertTo-Json | Set-Content -LiteralPath $reportPath -Encoding UTF8
$task = Get-ScheduledTask -TaskName $taskName
if ($task.Principal.UserId -notlike "*$env:USERNAME") {
    throw 'Unexpected task owner; refusing to change the task.'
}
if ($task.Principal.LogonType -notin @('S4U', 'Interactive')) {
    throw 'Unexpected task logon type; refusing to change the task.'
}
$gatewayState = Get-Content -LiteralPath 'C:/example/hermes/gateway_state.json' -Raw | ConvertFrom-Json
if ($gatewayState.active_agents -gt 0 -or $null -ne $gatewayState.active_work) {
    throw 'Hermes has active work; refusing to interrupt it.'
}
$stateAge = [DateTimeOffset]::UtcNow - [DateTimeOffset]::Parse($gatewayState.updated_at)
if ($stateAge.TotalSeconds -gt 120) {
    throw 'Gateway status is stale; refusing to assume it is idle.'
}
if (-not (Test-Path -LiteralPath $backupPath)) {
    Export-ScheduledTask -TaskName $taskName | Set-Content -LiteralPath $backupPath -Encoding Unicode
}
    $stage = 'guarded_gateway_stop'
    # Hermes performs its own live-work guard. Do not pass --yes or --interrupt.
    & 'C:/example/hermes/bin/hermes.exe' gateway stop --all *> (Join-Path $vaultRoot '08-System/Reports/hermes-startup-stop.txt')
    if ($LASTEXITCODE -ne 0) { throw 'Hermes refused or failed the guarded stop.' }
    $stage = 'update_startup_task'
    $principal = New-ScheduledTaskPrincipal -UserId $task.Principal.UserId -LogonType Interactive -RunLevel $task.Principal.RunLevel
    Set-ScheduledTask -TaskName $taskName -Principal $principal | Out-Null
    $verified = Get-ScheduledTask -TaskName $taskName
    if ($verified.Principal.LogonType -ne 'Interactive') { throw 'Task change could not be verified.' }
    Start-ScheduledTask -TaskName $taskName
    $stage = 'verify_interactive_gateway'
    $session = [System.Diagnostics.Process]::GetCurrentProcess().SessionId
    $deadline = [DateTime]::UtcNow.AddSeconds(60)
    $ready = $false
    do {
        Start-Sleep -Seconds 2
        $gatewayState = Get-Content -LiteralPath 'C:/example/hermes/gateway_state.json' -Raw | ConvertFrom-Json
        $gatewayProcess = Get-Process -Id $gatewayState.pid -ErrorAction SilentlyContinue
        $ready = $gatewayState.gateway_state -eq 'running' -and $gatewayProcess -and $gatewayProcess.SessionId -eq $session
    } until ($ready -or [DateTime]::UtcNow -ge $deadline)
    if (-not $ready) { throw 'Task repaired, but the interactive gateway did not become ready within 60 seconds.' }
    @{ passed = $true; task = $taskName; logon = [string]$verified.Principal.LogonType; restart_performed = $true; session = $session; pid = $gatewayState.pid; backup = $backupPath } |
        ConvertTo-Json | Set-Content -LiteralPath $reportPath -Encoding UTF8
} catch {
    @{ passed = $false; status = 'failed'; task = $taskName; stage = $stage; error = $_.Exception.Message; backup = $backupPath; checked_at = [DateTimeOffset]::UtcNow.ToString('o') } |
        ConvertTo-Json | Set-Content -LiteralPath $reportPath -Encoding UTF8
    throw
}
