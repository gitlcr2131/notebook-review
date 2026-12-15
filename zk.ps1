param([Parameter(ValueFromRemainingArguments = $true)][string[]]$ZkArguments)
$ErrorActionPreference = 'Stop'
$interpreter = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $interpreter)) {
    throw 'Set up the environment in 08-System/Code first; see 08-System/Docs/README.md.'
}
$vaultRoot = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..\..'))
& $interpreter -m zk --vault $vaultRoot @ZkArguments
exit $LASTEXITCODE
