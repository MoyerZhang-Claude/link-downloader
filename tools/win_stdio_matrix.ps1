# Native Windows stdio matrix for the packaged windowed exe in --cli mode.
#
# Run from the repo root in Windows PowerShell 5.1 or PowerShell 7:
#   powershell -ExecutionPolicy Bypass -File tools\win_stdio_matrix.ps1
#   pwsh -File tools\win_stdio_matrix.ps1 -Python .venv\Scripts\python.exe
#
# Every case also appends stage-by-stage diagnostics to stdio-debug.log
# (LINKDL_STDIO_DEBUG_LOG), so a failing case can be matched to what the
# exe actually saw: inherited handle types, AttachConsole, stream build,
# flush result.
#
# This file is ASCII-only on purpose: Windows PowerShell 5.1 reads a
# BOM-less .ps1 in the ANSI code page.

param(
    [string]$Exe = '',
    [string]$Python = '.venv\Scripts\python.exe',
    [string]$OutDir = 'stdio-matrix'
)

$ErrorActionPreference = 'Continue'

if (-not $Exe) {
    $found = Get-ChildItem -Path 'dist' -Filter 'LinkDownloader.exe' -Recurse -ErrorAction SilentlyContinue |
        Select-Object -First 1
    if (-not $found) { throw 'LinkDownloader.exe not found under dist\; pass -Exe' }
    $Exe = $found.FullName
}
$Exe = (Resolve-Path $Exe).Path
New-Item -ItemType Directory -Force -Path $OutDir | Out-Null
$OutDir = (Resolve-Path $OutDir).Path
$log = Join-Path $OutDir 'stdio-debug.log'
Remove-Item $log -ErrorAction SilentlyContinue

$results = New-Object System.Collections.Generic.List[object]
function Add-Result($name, $pass, $detail) {
    $results.Add([pscustomobject]@{ Case = $name; Pass = $pass; Detail = $detail })
    Add-Content -Path $log -Value "===== end of case: $name" -Encoding UTF8
}
function Mark($name) { Add-Content -Path $log -Value "===== case: $name" -Encoding UTF8 }

# Saved caller state, restored in the finally block below so that an error
# or interruption cannot leak the matrix's encoding or debug-log setting.
$prevEnc = $null
$prevDebugLog = $null
$hadDebugLog = $false

try {
    # PowerShell decodes a native command's stdout with [Console]::OutputEncoding.
    # The exe writes UTF-8; on a cp950/cp936/cp1252 system the default would
    # garble CJK text in captured strings (no error, just wrong characters).
    try { $prevEnc = [Console]::OutputEncoding } catch { $prevEnc = $null }
    $hadDebugLog = Test-Path Env:\LINKDL_STDIO_DEBUG_LOG
    if ($hadDebugLog) { $prevDebugLog = $env:LINKDL_STDIO_DEBUG_LOG }
    $env:LINKDL_STDIO_DEBUG_LOG = $log
    [Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)

    Write-Host "exe:  $Exe"
    Write-Host "PS:   $($PSVersionTable.PSVersion)"
    Write-Host "log:  $log"
    Write-Host ''

    # 1. Bare capture. EXPECTED TO BE EMPTY on current PowerShell: it
    #    backgrounds a GUI-subsystem exe that is the last pipeline element,
    #    never reads its pipe, never waits, and never updates $LASTEXITCODE.
    #    Informational only: a future PowerShell that waits and captures
    #    instead would report len > 0 / exit 0, which is not a failure.
    Mark 'bare-capture'
    $global:LASTEXITCODE = -999
    $x = & $Exe --cli --help 2>&1
    $code = $LASTEXITCODE
    Start-Sleep -Seconds 2   # let the backgrounded child finish before the next case
    $len = ("$x").Length
    Add-Result 'bare $x = & exe (PS limitation)' $null "len=$len LASTEXITCODE=$code (informational; expect 0 / -999 on current PS, len > 0 / 0 would mean a future PS waits and captures)"

    # 2. Pipeline capture: exe is no longer last, so PowerShell waits and reads.
    Mark 'pipeline-capture'
    $global:LASTEXITCODE = -999
    $x = & $Exe --cli --help 2>&1 | Out-String
    $code = $LASTEXITCODE
    Add-Result '$x = & exe ... | Out-String' ($x -match 'usage:' -and $code -eq 0) "len=$($x.Length) exit=$code"

    # 3. Separate stdout / stderr, usage error (no URL) -> exit 2, error on stderr.
    Mark 'separate-streams-exit2'
    $errFile = Join-Path $OutDir 'ps-stderr.txt'
    Remove-Item -Path @($errFile) -ErrorAction SilentlyContinue
    $global:LASTEXITCODE = -999
    $o = & $Exe --cli parse 'hello no link' 2> $errFile | Out-String
    $code = $LASTEXITCODE
    $e = Get-Content $errFile -Raw -ErrorAction SilentlyContinue
    Add-Result 'no-URL parse: exit 2, stderr only' ($code -eq 2 -and "$o".Trim() -eq '' -and "$e" -match 'no URL') "exit=$code stdout=$("$o".Trim().Length) stderr=[$("$e".Trim())]"

    # 4. --json: stdout must be exactly one JSON document.
    Mark 'json'
    $global:LASTEXITCODE = -999
    $j = & $Exe --cli parse 'hello no link' --json 2>$null | Out-String
    $code = $LASTEXITCODE
    $ok = $false
    try { $obj = $j | ConvertFrom-Json; $ok = ($obj.exit_code -eq 2) } catch { $ok = $false }
    Add-Result '--json stdout parses' ($ok -and $code -eq 2) "exit=$code len=$($j.Length)"

    # 5. CJK + emoji in input; human mode must not turn into exit 1.
    Mark 'cjk-emoji'
    $cjk = 'test ' + [char]0x6E2C + [char]0x8A66 + ' ' + [char]::ConvertFromUtf32(0x1F600) + ' no link'
    $global:LASTEXITCODE = -999
    $o = & $Exe --cli parse $cjk 2>&1 | Out-String
    $code = $LASTEXITCODE
    Add-Result 'CJK/emoji arg, human mode' ($code -eq 2 -and $o -notmatch 'UnicodeEncodeError') "exit=$code"

    # 6. Start-Process with file redirection.
    Mark 'start-process'
    $so = Join-Path $OutDir 'start-stdout.txt'; $se = Join-Path $OutDir 'start-stderr.txt'
    Remove-Item -Path @($so, $se) -ErrorAction SilentlyContinue
    $p = Start-Process -FilePath $Exe -ArgumentList @('--cli', '--help') -Wait -PassThru `
        -NoNewWindow -RedirectStandardOutput $so -RedirectStandardError $se
    $t = Get-Content $so -Raw -ErrorAction SilentlyContinue
    Add-Result 'Start-Process -Wait -Redirect*' ($p.ExitCode -eq 0 -and "$t" -match 'usage:') "exit=$($p.ExitCode) stdout=$((Get-Item $so).Length)B"

    # 7. cmd.exe file redirection. cmd /c waits synchronously for the GUI
    #    exe, so the output files are complete when the command returns.
    #    The whole command line travels in one environment variable and
    #    PowerShell passes only the space- and quote-free token
    #    %LINKDL_MATRIX_CMD% to cmd: PowerShell 5.1 has nothing to re-quote
    #    (its stop-parsing --% form strips the quotes around %VAR% and
    #    truncates paths at the first space). cmd expands %VAR% before it
    #    parses the line, so its own quotes and redirections apply and
    #    paths with spaces or Unicode reach the exe intact.
    Mark 'cmd-redirect'
    $co = Join-Path $OutDir 'cmd-stdout.txt'; $ce = Join-Path $OutDir 'cmd-stderr.txt'
    Remove-Item -Path @($co, $ce) -ErrorAction SilentlyContinue
    $env:LINKDL_MATRIX_CMD = '"' + $Exe + '" --cli --help > "' + $co + '" 2> "' + $ce + '"'
    try {
        & cmd.exe /d /c %LINKDL_MATRIX_CMD%
    } finally {
        Remove-Item Env:\LINKDL_MATRIX_CMD -ErrorAction SilentlyContinue
    }
    $t = Get-Content $co -Raw -ErrorAction SilentlyContinue
    Add-Result 'cmd /c exe > file 2> file' ("$t" -match 'usage:') "stdout=$((Get-Item $co).Length)B"

    # 8. Python subprocess with real, separate pipes (what agents use).
    if (Test-Path $Python) {
        Mark 'python-subprocess'
        $py = @'
import json, subprocess, sys
exe = sys.argv[1]
a = subprocess.run([exe, "--cli", "--help"], capture_output=True, timeout=60)
b = subprocess.run([exe, "--cli", "parse", "hello no link", "--json"], capture_output=True, timeout=60)
ok_a = a.returncode == 0 and b"usage:" in a.stdout
try:
    ok_b = b.returncode == 2 and json.loads(b.stdout.decode("utf-8"))["exit_code"] == 2
except Exception:
    ok_b = False
print(json.dumps({"help_ok": ok_a, "help_rc": a.returncode, "help_len": len(a.stdout),
                  "json_ok": ok_b, "json_rc": b.returncode, "json_stderr": b.stderr.decode("utf-8", "replace")}))
'@
        $r = $py | & $Python - $Exe | Out-String
        $ok = $false
        try { $obj = $r | ConvertFrom-Json; $ok = ($obj.help_ok -and $obj.json_ok) } catch {}
        Add-Result 'python subprocess pipes' $ok $r.Trim()
    } else {
        Add-Result 'python subprocess pipes' $null "skipped: $Python not found"
    }

    Write-Host ''
    $results | Format-Table -AutoSize -Wrap
    Write-Host "Diagnostics: $log"
} finally {
    if ($null -ne $prevEnc) { [Console]::OutputEncoding = $prevEnc }
    if ($hadDebugLog) {
        $env:LINKDL_STDIO_DEBUG_LOG = $prevDebugLog
    } else {
        Remove-Item Env:\LINKDL_STDIO_DEBUG_LOG -ErrorAction SilentlyContinue
    }
    Remove-Item Env:\LINKDL_MATRIX_CMD -ErrorAction SilentlyContinue
}
