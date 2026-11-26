# Install the lab's guest agent into a Windows computer TEMPLATE (docs/PLAN-AGENT-API.md 2.7).
# Run once in an elevated PowerShell inside the template VM, before converting it to a template:
#
#   powershell -ExecutionPolicy Bypass -File install.ps1 -User <desktop user> -Archive <agent-desktop archive>
#
# The archive is agent-desktop-v1.3.1-x86_64-pc-windows-msvc.tar.gz from
# https://github.com/vercel-labs/agent-desktop/releases/tag/v1.3.1 . Its SHA-256 is checked before anything is
# installed. agent-desktop supports Windows 10 1809 or later.
#
# What it installs:
#   C:\Program Files\pal-guest\agent-desktop.exe and pal-guest.ps1   writable only by administrators
#   a scheduled task "pal-guest" that starts the agent at logon of <desktop user>, in that user's session
# Nothing here knows the lab: every clone reads its token and the console address from its own SMBIOS.
param(
    [Parameter(Mandatory = $true)][string]$User,
    [Parameter(Mandatory = $true)][string]$Archive,
    [string]$Agent = (Join-Path $PSScriptRoot 'pal-guest.ps1')
)
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version 2.0

$AdSha256 = '6ee4b1e078f4e78792e79f16e32e4a78b9919464aa3c55629b7e27ed53a08c13'
$Target = Join-Path $env:ProgramFiles 'pal-guest'

$principal = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) { throw 'run in an elevated PowerShell' }
if (-not (Test-Path -LiteralPath $Archive)) { throw "archive not found: $Archive" }
if (-not (Test-Path -LiteralPath $Agent)) { throw "pal-guest.ps1 not found: $Agent" }

$actual = (Get-FileHash -LiteralPath $Archive -Algorithm SHA256).Hash.ToLowerInvariant()
if ($actual -ne $AdSha256) { throw "agent-desktop archive digest mismatch: $actual" }

$work = Join-Path $env:TEMP ('pal-guest-' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $work | Out-Null
try {
    & "$env:SystemRoot\System32\tar.exe" -xzf $Archive -C $work
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path (Join-Path $work 'agent-desktop.exe'))) { throw 'agent-desktop.exe missing in the archive' }
    New-Item -ItemType Directory -Path $Target -Force | Out-Null
    Copy-Item -LiteralPath (Join-Path $work 'agent-desktop.exe') -Destination $Target -Force
    Copy-Item -LiteralPath $Agent -Destination (Join-Path $Target 'pal-guest.ps1') -Force
} finally {
    Remove-Item -LiteralPath $work -Recurse -Force -ErrorAction SilentlyContinue
}

# Program Files is writable only by administrators: a standard user cannot change what the task runs.
$script = Join-Path $Target 'pal-guest.ps1'
$action = New-ScheduledTaskAction -Execute "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe" `
    -Argument ('-NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File "{0}"' -f $script)
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $User
$taskPrincipal = New-ScheduledTaskPrincipal -UserId $User -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName 'pal-guest' -Action $action -Trigger $trigger -Principal $taskPrincipal -Settings $settings -Force | Out-Null

Write-Output "Installed in $Target. After the next logon of ${User}: Get-Process powershell; & '$Target\agent-desktop.exe' status"
Write-Output 'Then shut down and convert this VM to a template (qm template <vmid>).'
