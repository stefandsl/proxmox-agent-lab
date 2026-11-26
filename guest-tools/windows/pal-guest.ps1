# pal-guest: the lab's agent inside a Windows computer VM (docs/PLAN-AGENT-API.md 2.7).
#
# Runs in the logged-in user's session (logon task made by install.ps1). It polls the lab console's guest channel
# and runs one job at a time:
#   desktop  agent-desktop.exe <argv...>   (the accessibility tree of the user's apps)
#   shell    powershell.exe -EncodedCommand <command>   (as this user)
# It opens no port. It never logs the token, job text or output.
#
# Settings (first match wins):
#   console URL  $env:PAL_GUEST_URL, else SMBIOS family "pal-guest <url>" (Win32_ComputerSystem.SystemFamily)
#   token        content of $env:PAL_GUEST_TOKEN_FILE, else SMBIOS serial (Win32_BIOS.SerialNumber)
#   agent        $env:PAL_GUEST_AGENT_DESKTOP, else agent-desktop.exe beside this script
# Windows PowerShell 5.1, no modules.

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version 2.0

$Agent = 'pal-guest/1 windows'
$PollTimeout = 40
$DesktopTimeout = 90
$MaxOutput = 1048576
$MaxBackoff = 30

function Write-Log([string]$Message) { [Console]::Error.WriteLine("pal-guest: $Message") }

function Get-ConsoleUrl {
    $url = $env:PAL_GUEST_URL
    if (-not $url) {
        try {
            $family = (Get-CimInstance -ClassName Win32_ComputerSystem).SystemFamily
            if ($family -and $family.StartsWith('pal-guest ')) { $url = $family.Substring(10).Trim() }
        } catch { $url = '' }
    }
    if (-not $url -or $url -notmatch '^https?://[^\s]+$') { return '' }
    return $url.TrimEnd('/')
}

function Get-GuestToken {
    $value = ''
    if ($env:PAL_GUEST_TOKEN_FILE) {
        if (Test-Path -LiteralPath $env:PAL_GUEST_TOKEN_FILE) { $value = (Get-Content -LiteralPath $env:PAL_GUEST_TOKEN_FILE -TotalCount 1) }
    } else {
        try { $value = (Get-CimInstance -ClassName Win32_BIOS).SerialNumber } catch { $value = '' }
    }
    if ($value) { $value = $value.Trim() }
    if ($value -and $value.StartsWith('pg_') -and $value.Length -lt 200) { return $value }
    return ''
}

function ConvertTo-WindowsArgument([string]$Value) {
    # One argument quoted by the rules of CommandLineToArgvW: the program receives exactly $Value.
    if ($Value -ne '' -and $Value -notmatch '[\s"]') { return $Value }
    $out = New-Object System.Text.StringBuilder
    [void]$out.Append('"')
    $slashes = 0
    foreach ($ch in $Value.ToCharArray()) {
        if ($ch -eq '\') { $slashes++; continue }
        if ($ch -eq '"') { [void]$out.Append('\' * (2 * $slashes + 1)); [void]$out.Append('"') }
        else { [void]$out.Append('\' * $slashes); [void]$out.Append($ch) }
        $slashes = 0
    }
    [void]$out.Append('\' * (2 * $slashes))
    [void]$out.Append('"')
    return $out.ToString()
}

function Limit-Text([string]$Text, [int]$Max) {
    if ($null -eq $Text) { return '' }
    if ($Text.Length -gt $Max) { return $Text.Substring(0, $Max) + "`n[pal-guest: output cut]" }
    return $Text
}

function Invoke-Program([string]$FileName, [string[]]$Arguments, [string]$StdinText, [int]$TimeoutSeconds) {
    $info = New-Object System.Diagnostics.ProcessStartInfo
    $info.FileName = $FileName
    $info.Arguments = (($Arguments | ForEach-Object { ConvertTo-WindowsArgument $_ }) -join ' ')
    $info.UseShellExecute = $false
    $info.CreateNoWindow = $true
    $info.RedirectStandardOutput = $true
    $info.RedirectStandardError = $true
    $info.RedirectStandardInput = $true
    $info.StandardOutputEncoding = [System.Text.Encoding]::UTF8
    $info.StandardErrorEncoding = [System.Text.Encoding]::UTF8
    try { $process = [System.Diagnostics.Process]::Start($info) }
    catch { return @{ exit = 127; stdout = ''; stderr = "cannot start $([System.IO.Path]::GetFileName($FileName))" } }
    $stdout = $process.StandardOutput.ReadToEndAsync()
    $stderr = $process.StandardError.ReadToEndAsync()
    if ($null -ne $StdinText) {
        $bytes = [System.Text.Encoding]::UTF8.GetBytes($StdinText)
        $process.StandardInput.BaseStream.Write($bytes, 0, $bytes.Length)
    }
    $process.StandardInput.Close()
    if (-not $process.WaitForExit($TimeoutSeconds * 1000)) {
        try { $process.Kill() } catch { }
        return @{ exit = 124; stdout = ''; stderr = "timed out after $TimeoutSeconds s" }
    }
    $process.WaitForExit()
    return @{ exit = $process.ExitCode; stdout = (Limit-Text $stdout.Result $MaxOutput); stderr = (Limit-Text $stderr.Result 8000) }
}

function Invoke-Job($Job, [string]$AgentDesktop) {
    if ($Job.kind -eq 'desktop') {
        $argv = @($Job.argv)
        if ($argv.Count -lt 1) { return @{ exit = 2; stdout = ''; stderr = 'bad job' } }
        $stdin = $null
        if ($Job.PSObject.Properties['stdin'] -and $null -ne $Job.stdin) { $stdin = [string]$Job.stdin }
        return Invoke-Program $AgentDesktop ([string[]]$argv) $stdin $DesktopTimeout
    }
    if ($Job.kind -eq 'shell') {
        $timeout = [int]$Job.timeout_s
        if ($timeout -lt 1 -or $timeout -gt 120 -or -not $Job.command) { return @{ exit = 2; stdout = ''; stderr = 'bad job' } }
        # The command travels base64 encoded: PowerShell runs exactly this text, nothing is re-parsed on the way.
        $encoded = [Convert]::ToBase64String([System.Text.Encoding]::Unicode.GetBytes([string]$Job.command))
        $shell = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
        return Invoke-Program $shell @('-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass', '-EncodedCommand', $encoded) $null $timeout
    }
    return @{ exit = 2; stdout = ''; stderr = 'unknown job kind' }
}

function Send-Json([string]$Url, [string]$Token, [string]$Path, $Body, [int]$Timeout) {
    $json = $Body | ConvertTo-Json -Depth 6 -Compress
    $bytes = [System.Text.Encoding]::UTF8.GetBytes($json)
    return Invoke-RestMethod -Uri ($Url + $Path) -Method Post -Body $bytes -ContentType 'application/json; charset=utf-8' `
        -Headers @{ Authorization = "Bearer $Token" } -TimeoutSec $Timeout -UseBasicParsing -MaximumRedirection 0
}

$agentDesktop = $env:PAL_GUEST_AGENT_DESKTOP
if (-not $agentDesktop) { $agentDesktop = Join-Path $PSScriptRoot 'agent-desktop.exe' }
$once = [bool]$env:PAL_GUEST_ONCE
$backoff = 1
$hello = $null
while ($true) {
    $url = Get-ConsoleUrl
    $token = Get-GuestToken
    if (-not $url -or -not $token) {
        Write-Log 'no console address or token yet (SMBIOS); waiting'
        Start-Sleep -Seconds ([Math]::Min($backoff, $MaxBackoff)); $backoff = [Math]::Min($backoff * 2, $MaxBackoff)
        if ($once) { break } else { continue }
    }
    if ($null -eq $hello) {
        $version = Invoke-Program $agentDesktop @('--version') $null 15
        $adVersion = 'missing'
        if ($version.exit -eq 0) { $adVersion = (Limit-Text $version.stdout.Trim() 60) }
        $osText = [string](Get-CimInstance -ClassName Win32_OperatingSystem).Caption
        $hello = @{ agent = $Agent; os = (Limit-Text $osText 100); agent_desktop = $adVersion }
    }
    try {
        $answer = Send-Json $url $token '/guest/v1/poll' $hello $PollTimeout
        $backoff = 1
        foreach ($job in @($answer.jobs)) {
            if ($null -eq $job -or -not ($job.id -is [string])) { continue }
            $result = Invoke-Job $job $agentDesktop
            $result.id = $job.id
            [void](Send-Json $url $token '/guest/v1/result' $result 30)
        }
    } catch {
        Write-Log ("console not reachable or refused the request ({0})" -f $_.Exception.GetType().Name)
        Start-Sleep -Seconds ([Math]::Min($backoff, $MaxBackoff)); $backoff = [Math]::Min($backoff * 2, $MaxBackoff)
    }
    if ($once) { break }
}
