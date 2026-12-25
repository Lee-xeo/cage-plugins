# Regression: a stale presence.json that points at an unrelated process must not
# be killed when the plugin installs or upgrades the character, and the bundled
# content stamp must change when any packaged file changes.
$ErrorActionPreference = 'Stop'
$root = Split-Path $PSScriptRoot -Parent
$tempRoot = Join-Path ([IO.Path]::GetTempPath()) ('cn-test-' + [Guid]::NewGuid().ToString('N'))
$tempState = Join-Path $tempRoot 'state'
$tempProgram = Join-Path $tempRoot 'program'
$tempPlugin = Join-Path $tempRoot 'plugin'
$null = New-Item -ItemType Directory -Path $tempState, $tempProgram, $tempPlugin -Force

$env:CLAUDE_NIANG_STATE_DIR = $tempState
$env:CLAUDE_NIANG_PROGRAM_DIR = $tempProgram
$failed = $false
try {
    . (Join-Path $root 'server.ps1')

    $utf8 = New-Object System.Text.UTF8Encoding $false
    $payload = [ordered]@{ pid = $PID; at = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds(); visible = $false }
    [IO.File]::WriteAllText((Join-Path $tempState 'presence.json'), ($payload | ConvertTo-Json), $utf8)

    Stop-Widget

    if (Get-Process -Id $PID -ErrorAction SilentlyContinue) {
        Write-Host 'PASS: an unrelated process survives Stop-Widget'
    } else {
        Write-Host 'FAIL: Stop-Widget killed an unrelated process'
        $failed = $true
    }

    Remove-Item -LiteralPath (Join-Path $tempState 'presence.json') -Force
    Stop-Widget
    Write-Host 'PASS: a missing presence file is a no-op'

    # Work on a throwaway copy of the whole plugin so the stamp is computed from
    # that copy's widget folder.
    Copy-Item -Path (Join-Path $root '*') -Destination $tempPlugin -Recurse -Force
    $env:CLAUDE_NIANG_PROGRAM_DIR = $tempProgram
    . (Join-Path $tempPlugin 'server.ps1')
    $before = Get-WidgetStamp

    . (Join-Path $tempPlugin 'server.ps1')
    $after = Get-WidgetStamp
    if ($before -eq $after -and $before) { Write-Host 'PASS: identical tree gives the same stamp' } else { Write-Host 'FAIL: stamp is not stable'; $failed = $true }

    Add-Content -LiteralPath (Join-Path $tempPlugin 'widget\assets\claude-niang.png') -Value 'x' -NoNewline
    # A record without a stamp (older plugin) must be treated as outdated, and
    # Install-Widget must replace the files and write the new stamp.
    [IO.File]::WriteAllText((Join-Path $tempProgram 'installation.json'), '{"widgetVersion":"1.4.1"}', $utf8)
    if ((Get-InstalledWidgetStamp) -ne (Get-WidgetStamp)) { Write-Host 'PASS: a record without a stamp is outdated' } else { Write-Host 'FAIL: stamp check missed a legacy record'; $failed = $true }
    Install-Widget
    $record = Get-Content -LiteralPath (Join-Path $tempProgram 'installation.json') -Raw -Encoding UTF8 | ConvertFrom-Json
    $sourceSize = (Get-Item (Join-Path $tempPlugin 'widget\assets\claude-niang.png')).Length
    $copiedSize = (Get-Item (Join-Path $tempProgram 'assets\claude-niang.png')).Length
    if ($record.widgetStamp -and $copiedSize -eq $sourceSize) { Write-Host 'PASS: install copies the bundled image and records its stamp' } else { Write-Host 'FAIL: install did not refresh the bundled files'; $failed = $true }
    . (Join-Path $tempPlugin 'server.ps1')
    $changed = Get-WidgetStamp
    if ($changed -ne $after) { Write-Host 'PASS: a changed file changes the stamp' } else { Write-Host 'FAIL: stamp ignored a changed file'; $failed = $true }
} finally {
    Remove-Item -Path $tempRoot -Recurse -Force -ErrorAction SilentlyContinue
    Remove-Item Env:CLAUDE_NIANG_STATE_DIR -ErrorAction SilentlyContinue
    Remove-Item Env:CLAUDE_NIANG_PROGRAM_DIR -ErrorAction SilentlyContinue
}
if ($failed) { exit 1 }
Write-Host 'all checks passed'
