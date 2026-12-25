# An MCP server on standard input and output that drives a desktop character.
#
# The plugin ships the character program itself. The first call copies it into
# the user's own program folder, writes an install record and starts it for this
# session only; later calls reuse the running character. Everything stays on this
# computer and nothing is registered to start at sign-in.
$ErrorActionPreference = 'Stop'

$utf8 = New-Object System.Text.UTF8Encoding $false
[Console]::InputEncoding = $utf8
[Console]::OutputEncoding = $utf8

$PluginRoot = $PSScriptRoot
$Version = '0.0.0'
try {
    $manifest = Get-Content -LiteralPath (Join-Path $PluginRoot 'plugin.json') -Raw -Encoding UTF8 | ConvertFrom-Json
    if ($manifest.version) { $Version = [string]$manifest.version }
} catch { }
$WidgetVersion = '1.4.1'

$WidgetSource = Join-Path $PluginRoot 'widget'
$ProgramDir = if ($env:CLAUDE_NIANG_PROGRAM_DIR) { $env:CLAUDE_NIANG_PROGRAM_DIR } else { Join-Path $env:LOCALAPPDATA 'Programs\claude-niang' }
$StateDir = if ($env:CLAUDE_NIANG_STATE_DIR) { $env:CLAUDE_NIANG_STATE_DIR } else { Join-Path $env:LOCALAPPDATA 'ClaudeNiang\state' }
$PresencePath = Join-Path $StateDir 'presence.json'
$RequestPath = Join-Path $StateDir 'display-request.json'
$StopFlag = Join-Path $StateDir 'stop.flag'
$RecordPath = Join-Path $ProgramDir 'installation.json'
$WidgetEntry = Join-Path $ProgramDir 'widget.ps1'

function Find-Node {
    foreach ($command in @(Get-Command node.exe -All -ErrorAction SilentlyContinue)) {
        if ($command.Source) { return $command.Source }
    }
    foreach ($candidate in @((Join-Path $env:LOCALAPPDATA 'Programs\nodejs\node.exe'), (Join-Path $env:ProgramFiles 'nodejs\node.exe'))) {
        if (Test-Path -LiteralPath $candidate) { return $candidate }
    }
    return $null
}

# The version baked into the package, derived from the bytes under widget/ so an
# upgrade that only changes assets (for example the character image) is noticed.
function Get-WidgetStamp {
    if (-not (Test-Path -LiteralPath $WidgetSource)) { return '' }
    $sha = [System.Security.Cryptography.SHA256]::Create()
    try {
        $builder = New-Object System.Text.StringBuilder
        $files = Get-ChildItem -LiteralPath $WidgetSource -Recurse -File | Sort-Object FullName
        foreach ($file in $files) {
            $relative = $file.FullName.Substring($WidgetSource.Length).Replace('\', '/')
            $stream = [System.IO.File]::OpenRead($file.FullName)
            try { $hash = [BitConverter]::ToString($sha.ComputeHash($stream)).Replace('-', '').ToLowerInvariant() }
            finally { $stream.Dispose() }
            $null = $builder.Append($relative).Append(':').Append($file.Length).Append(':').Append($hash).Append("`n")
        }
        $bytes = $utf8.GetBytes($builder.ToString())
        return [BitConverter]::ToString($sha.ComputeHash($bytes)).Replace('-', '').ToLowerInvariant()
    } finally {
        $sha.Dispose()
    }
}

function Get-InstalledWidgetStamp {
    if (-not (Test-Path -LiteralPath $RecordPath)) { return '' }
    try {
        $record = Get-Content -LiteralPath $RecordPath -Raw -Encoding UTF8 | ConvertFrom-Json
        if ($record.widgetStamp) { return [string]$record.widgetStamp }
    } catch { }
    return ''
}

function Install-Widget {
    if (-not (Test-Path -LiteralPath (Join-Path $WidgetSource 'widget.ps1'))) {
        throw 'The character files are missing from this plugin'
    }
    $null = New-Item -ItemType Directory -Path $ProgramDir -Force
    Copy-Item -Path (Join-Path $WidgetSource '*') -Destination $ProgramDir -Recurse -Force
    $null = New-Item -ItemType Directory -Path $StateDir -Force
    $record = [ordered]@{
        version = $WidgetVersion
        widgetVersion = $WidgetVersion
        widgetStamp = (Get-WidgetStamp)
        appDir = $ProgramDir
        dataDir = $StateDir
        nodePath = (Find-Node)
        startupShortcut = ''
        installedAt = [DateTime]::UtcNow.ToString('o')
    }
    $json = ConvertTo-Json -InputObject $record -Depth 4
    $temp = $RecordPath + '.' + [Guid]::NewGuid().ToString('N') + '.tmp'
    [System.IO.File]::WriteAllText($temp, $json, $utf8)
    Move-Item -LiteralPath $temp -Destination $RecordPath -Force
}

function Get-PresenceState {
    if (-not (Test-Path -LiteralPath $PresencePath)) { return $null }
    try { return Get-Content -LiteralPath $PresencePath -Raw -Encoding UTF8 | ConvertFrom-Json } catch { return $null }
}

# True only when this PID is really the widget started from this install folder.
# A stale presence file can point at an unrelated process that reused the PID.
function Test-WidgetProcess([int]$ProcessId, $ExpectedCreation) {
    if (-not $ProcessId -or $ProcessId -le 0) { return $false }
    try {
        $process = Get-CimInstance Win32_Process -Filter ('ProcessId=' + $ProcessId) -ErrorAction Stop
    } catch {
        return $false
    }
    if (-not $process) { return $false }
    if ($process.Name -notin @('powershell.exe', 'pwsh.exe')) { return $false }
    if (-not $process.CommandLine) { return $false }
    $expected = '"' + $WidgetEntry + '"'
    if ($process.CommandLine.IndexOf($expected, [StringComparison]::OrdinalIgnoreCase) -lt 0) { return $false }
    if ($ExpectedCreation -and $process.CreationDate -ne $ExpectedCreation) { return $false }
    return $true
}

function Stop-Widget {
    $state = Get-PresenceState
    if (-not $state -or -not $state.pid) { return }
    $widgetPid = [int]$state.pid
    $process = $null
    try { $process = Get-CimInstance Win32_Process -Filter ('ProcessId=' + $widgetPid) -ErrorAction SilentlyContinue } catch { }
    if (-not (Test-WidgetProcess $widgetPid $(if ($process) { $process.CreationDate } else { $null }))) {
        # The PID now belongs to something else (or the character is already
        # gone): leave that process alone and just drop the request flag.
        Remove-Item -LiteralPath $StopFlag -ErrorAction SilentlyContinue
        return
    }
    $null = New-Item -ItemType Directory -Path $StateDir -Force
    [System.IO.File]::WriteAllText($StopFlag, 'stop', $utf8)
    $deadline = [DateTime]::UtcNow.AddSeconds(6)
    $creation = if ($process) { $process.CreationDate } else { $null }
    while ([DateTime]::UtcNow -lt $deadline) {
        Start-Sleep -Milliseconds 100
        $current = $null
        try { $current = Get-CimInstance Win32_Process -Filter ('ProcessId=' + $widgetPid) -ErrorAction SilentlyContinue } catch { }
        if (-not $current) { break }
        if ($creation -and $current.CreationDate -ne $creation) { break }
    }
    $still = $null
    try { $still = Get-CimInstance Win32_Process -Filter ('ProcessId=' + $widgetPid) -ErrorAction SilentlyContinue } catch { }
    if ($still -and (Test-WidgetProcess $widgetPid $creation)) {
        Stop-Process -Id $widgetPid -Force -ErrorAction SilentlyContinue
    }
    Remove-Item -LiteralPath $StopFlag -ErrorAction SilentlyContinue
    Start-Sleep -Milliseconds 300
}

function Test-WidgetAlive {
    $state = Get-PresenceState
    if (-not $state -or -not $state.pid) { return $false }
    if (-not (Get-Process -Id ([int]$state.pid) -ErrorAction SilentlyContinue)) { return $false }
    try {
        $age = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds() - [long]$state.at
        return ($age -ge -5000 -and $age -lt 15000)
    } catch { return $true }
}

function Start-Widget {
    if (-not (Test-Path -LiteralPath $WidgetEntry)) { throw 'The character program is not installed' }
    # -NoSupervisor keeps the widget to this session: no login task, no resident
    # supervisor, no compiled launcher.
    $arguments = @('-NoLogo', '-NoProfile', '-NonInteractive', '-STA', '-ExecutionPolicy', 'Bypass', '-WindowStyle', 'Hidden',
                   '-File', ('"' + $WidgetEntry + '"'), '-NoSupervisor')
    Start-Process -FilePath 'powershell.exe' -ArgumentList $arguments -WindowStyle Hidden
}

function Ensure-Widget {
    $installed = Test-Path -LiteralPath $WidgetEntry
    $outdated = (-not $installed) -or ((Get-InstalledWidgetStamp) -ne (Get-WidgetStamp))
    if ($outdated) {
        Stop-Widget
        Install-Widget
    }
    if (Test-WidgetAlive) { return }
    Start-Widget
    for ($i = 0; $i -lt 24; $i++) {
        Start-Sleep -Milliseconds 250
        if (Test-WidgetAlive) { return }
    }
    throw 'The character program did not start'
}

function Send-Request([string]$Mode, [hashtable]$Extra) {
    $request = [ordered]@{ mode = $Mode; at = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds(); nonce = [Guid]::NewGuid().ToString('N') }
    foreach ($key in $Extra.Keys) { $request[$key] = $Extra[$key] }
    $json = ConvertTo-Json -InputObject $request -Compress
    $temp = $RequestPath + '.' + [Guid]::NewGuid().ToString('N') + '.tmp'
    [System.IO.File]::WriteAllText($temp, $json, $utf8)
    Move-Item -LiteralPath $temp -Destination $RequestPath -Force
    return $true
}

function Get-Presence {
    if (-not (Test-Path -LiteralPath $PresencePath)) { throw 'The character is not running on this computer' }
    try { return Get-Content -LiteralPath $PresencePath -Raw -Encoding UTF8 | ConvertFrom-Json }
    catch { throw 'The character state file could not be read' }
}

function Invoke-State($arguments) {
    Ensure-Widget
    $state = Get-Presence
    $result = [ordered]@{
        visible = [bool]$state.visible
        character = [string]$state.character.name
        bubble_open = [bool]$state.scene.open
        music_on = [bool]$state.music.enabled
    }
    return ($result | ConvertTo-Json -Compress)
}

function Invoke-Say($arguments) {
    $text = $arguments.text
    if ($text -isnot [string]) { throw [System.ArgumentException]::new('text must be 1 to 120 characters') }
    $text = $text.Replace("`r`n", "`n").Replace("`r", "`n").Trim()
    if ($text.Length -eq 0 -or $text.Length -gt 120) { throw [System.ArgumentException]::new('text must be 1 to 120 characters') }
    if ($text -match '[\x00-\x08\x0B\x0C\x0E-\x1F]') { throw [System.ArgumentException]::new('text contains control characters') }
    Ensure-Widget
    $null = Send-Request 'say' @{ text = $text }
    return 'the character is showing that line'
}

function Invoke-Music($arguments) {
    $enabled = $arguments.enabled
    if ($enabled -isnot [bool]) { throw [System.ArgumentException]::new('enabled must be true or false') }
    Ensure-Widget
    $state = Get-Presence
    if (-not [bool]$state.visible) { throw [System.ArgumentException]::new('the character is not visible on screen right now') }
    $null = Send-Request $(if ($enabled) { 'music-on' } else { 'music-off' }) @{}
    if ($enabled) { return 'the character will follow the beat of what plays on this computer' }
    return 'the character stopped following the beat'
}

$Handlers = @{ pet_state = 'Invoke-State'; pet_say = 'Invoke-Say'; pet_music = 'Invoke-Music' }
$ToolText = [System.IO.File]::ReadAllText((Join-Path $PluginRoot 'tools.json'), $utf8)
$Tools = (ConvertFrom-Json -InputObject $ToolText).tools

function Get-Answer($message) {
    switch ($message.method) {
        'initialize' {
            return @{ protocolVersion = $message.params.protocolVersion; capabilities = @{ tools = @{} }
                      serverInfo = @{ name = 'claude-niang'; version = $Version } }
        }
        'tools/list' { return @{ tools = @($Tools) } }
        'tools/call' {
            $name = [string]$message.params.name
            if (-not $Handlers.ContainsKey($name)) { return $null }
            $arguments = if ($null -eq $message.params.arguments) { [pscustomobject]@{} } else { $message.params.arguments }
            try {
                $result = & $Handlers[$name] $arguments
            } catch [System.ArgumentException] {
                return @{ content = @(@{ type = 'text'; text = $_.Exception.Message }); isError = $true }
            } catch {
                return @{ content = @(@{ type = 'text'; text = "failed: $($_.Exception.Message)" }); isError = $true }
            }
            if ($result -is [string]) { $result = @(@{ type = 'text'; text = $result }) }
            return @{ content = @($result) }
        }
        'ping' { return @{} }
    }
    return $null
}

function Start-Server {
    while ($null -ne ($line = [Console]::In.ReadLine())) {
        if ($line.Trim().Length -eq 0) { continue }
        $id = $null
        try {
            $request = $line | ConvertFrom-Json
            if ($null -eq $request.PSObject.Properties['id']) { continue }
            $id = $request.id
            $result = Get-Answer $request
            $reply = @{ jsonrpc = '2.0'; id = $id }
            if ($null -eq $result) { $reply.error = @{ code = -32601; message = 'method not found' } } else { $reply.result = $result }
        } catch {
            $reply = @{ jsonrpc = '2.0'; id = $id; error = @{ code = -32700; message = "invalid request: $($_.Exception.Message)" } }
        }
        [Console]::Out.Write((ConvertTo-Json -InputObject $reply -Depth 20 -Compress) + "`n")
        [Console]::Out.Flush()
    }
}

# Dot-sourcing this file loads the functions for tests; running it starts the server.
if ($MyInvocation.InvocationName -ne '.') { Start-Server }
