# Windows PowerShell 5.1. Only JSON-RPC is written to stdout.
$ErrorActionPreference = 'Stop'
$utf8 = New-Object System.Text.UTF8Encoding($false)
[Console]::InputEncoding = $utf8
[Console]::OutputEncoding = $utf8
try {
    $sources = @(Get-ChildItem -LiteralPath (Join-Path $PSScriptRoot src) -Filter '*.cs' -File | Sort-Object Name)
    $sha = [Security.Cryptography.SHA256]::Create()
    $parts = foreach ($file in $sources) {
        $file.Name + '/' + [BitConverter]::ToString($sha.ComputeHash([IO.File]::ReadAllBytes($file.FullName)))
    }
    $loader = [BitConverter]::ToString($sha.ComputeHash([IO.File]::ReadAllBytes($PSCommandPath)))
    $key = ($parts -join '/') + '/' + $loader + '/' + [Environment]::Version + '/' + $env:PROCESSOR_ARCHITECTURE
    $hash = [BitConverter]::ToString($sha.ComputeHash($utf8.GetBytes($key))).Replace('-', '').ToLowerInvariant()
    $sha.Dispose()
    $cache = Join-Path $env:LOCALAPPDATA 'Computer Use\cache'
    [void][IO.Directory]::CreateDirectory($cache)
    $dll = Join-Path $cache ("computer-use-" + $hash + ".dll")
    # A shared file lock also covers concurrent desktop sessions using this user's cache.
    $gate = $null
    $deadline = [DateTime]::UtcNow.AddSeconds(60)
    do {
        try { $gate = [IO.File]::Open($dll+'.lock',[IO.FileMode]::OpenOrCreate,[IO.FileAccess]::ReadWrite,[IO.FileShare]::None) }
        catch [IO.IOException] { if ([DateTime]::UtcNow -ge $deadline) { throw }; Start-Sleep -Milliseconds 50 }
    } until ($null -ne $gate)
    try {
        if ([IO.File]::Exists($dll)) {
            try { [void][Reflection.AssemblyName]::GetAssemblyName($dll) }
            catch [BadImageFormatException] { [IO.File]::Delete($dll) }
        }
        if (-not [IO.File]::Exists($dll)) {
            $wpf = Join-Path ([Runtime.InteropServices.RuntimeEnvironment]::GetRuntimeDirectory()) WPF
            $refs = @('System.dll','System.Core.dll','Accessibility.dll','System.Drawing.dll','System.Windows.Forms.dll','System.Web.Extensions.dll','Microsoft.CSharp.dll',
                (Join-Path $wpf WindowsBase.dll),(Join-Path $wpf UIAutomationClient.dll),(Join-Path $wpf UIAutomationTypes.dll))
            Add-Type -Path $sources.FullName -ReferencedAssemblies $refs -OutputAssembly $dll -OutputType Library
        }
        [void][Reflection.Assembly]::LoadFrom($dll)
    } finally {
        $gate.Dispose()
    }
    foreach ($old in Get-ChildItem -LiteralPath $cache -Filter 'computer-use-*.dll' -File -ErrorAction SilentlyContinue) {
        if ($old.FullName -eq $dll -or $old.Name -notmatch '^computer-use-[a-f0-9]{64}\.dll$') { continue }
        $oldGate = $null
        try {
            $oldGate = [IO.File]::Open($old.FullName+'.lock',[IO.FileMode]::OpenOrCreate,[IO.FileAccess]::ReadWrite,[IO.FileShare]::None)
            [IO.File]::Delete($old.FullName)
        } catch [IO.IOException] {
        } catch [UnauthorizedAccessException] {
        } finally {
            if ($oldGate) { $oldGate.Dispose() }
        }
    }
    [ComputerUse.Server]::Run($PSScriptRoot)
} catch {
    [Console]::Error.WriteLine($_.Exception.ToString())
    exit 1
}
