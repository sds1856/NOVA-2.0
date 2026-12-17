<#
.SYNOPSIS
  NOVA 2.0 M4-M7 - one Windows verification run: every reliable check automated, the
  rest listed for a person. No paid service, no API key, no billing.

.DESCRIPTION
  Covers the desktop shell (M4), the AI layer (M5), the free cloud adapters (M6) and the
  chat integration (M7):

    1  automated checks       lint, format, types, the full test suite, coverage gates
    2  startup and shutdown   nova --run (Ctrl+C / Ctrl+Break), nova --gui, CLI, restarts
    3  accessibility          tab order, names, announcements, UI Automation tree, contrast
    4  chat streaming         a scripted test service (labelled "not AI") in NOVA's window
    5  Stop, Retry, New chat, History
    6  history after restarting NOVA (also after an abrupt end)
    7  Delete all: confirmation, Cancel, delete, still empty after a restart
    8  local_only: a configured service with a saved (fake) key is never contacted
    9  no network without explicit configuration (in-process audit and OS socket table)
   10  keys never in logs, config, database, chat history or the window
   11  Settings and the AI services card controls
   12  display scales 100/125/150/200 % and idle CPU

  Result statuses (results.csv and summary.md, grouped):
    AUTOMATED PASS   run here and judged passed
    FAIL             run here and judged failed (see logs\<id>.log)
    BLOCKED          could not run (a prerequisite is missing; the reason is given)
    MANUAL REQUIRED  needs a person (what Narrator says, tray clicks, snapping, ...)
    UNSUPPORTED      this PC cannot do it (for example a second monitor is not connected)
    NOT VERIFIED     needs something deliberately not used here: a real free-tier key
    OBSERVED         measured but not judged (idle CPU while other programs run)
    SKIPPED          left out by an option you gave
  Nothing that needs a person or a real key is ever reported as AUTOMATED PASS.

  Safety:
  - Everything is written under C:\nova-verify\auto-m4-m7\run-<timestamp>\. Every NOVA
    started here gets its own NOVA_HOME in that folder. %LOCALAPPDATA%\NOVA and your
    manual-test data are never opened or written; they are only listed (names, sizes,
    times) before and after, to prove they were not touched.
  - No real API key: the chat checks use a scripted test service and an in-memory key
    store; the "key" they save is a random fake value made for this run, never shown,
    and searched for afterwards in every file this run wrote.
  - Windows Credential Manager: only the existing round-trip test writes to it, a
    throw-away entry "test/nova-ci-<random>" with a dummy value that it deletes again
    (-SkipCredentialManager leaves it out). NOVA's own entries (ai/...) are never read
    or written, except with -LiveProviders (below). The names of NOVA's entries
    (never their values) are compared before and after.
  - No network: uv runs offline from a cache inside the run folder; the chat probe blocks
    and records every non-loopback connection; the network steps watch only the NOVA
    processes this script starts. -LiveProviders is the only exception (opt-in).
  - Your running NOVA is never inspected, signalled or stopped. Git is only read.
  - No administrator rights. Windows PowerShell 5.1 (also runs on PowerShell 7).

  NOVA windows open for a few seconds during several steps. Do not type or click while
  the script runs (about 15-25 minutes).

  Options:
    -LiveProviders          also run the opt-in live tests: for each free service whose key
                            you saved yourself (nova --set-key groq), at most two small
                            requests to that service's free tier. Reads those keys from
                            Credential Manager (read only). Without it, live use is
                            reported NOT VERIFIED. Never needs billing.
    -SkipCredentialManager  leave out the throw-away Credential Manager round trip.
    -SkipCpu, -CpuGate      leave out the CPU steps, or judge them (default: observed).
    -IncludePackaging       also build the wheel (may download uv_build from pypi.org).
    -NetworkSeconds N       how long each network watch lasts (default 45).
    -ExpectedBranch NAME    the branch to verify (default m7-chat-integration; CI passes
                            HEAD for its detached checkout).

.EXAMPLE
  cd C:\path\to\NOVA-2.0
  powershell -NoProfile -ExecutionPolicy Bypass -File scripts\verify-m4-m7.ps1
#>
[CmdletBinding()]
param(
    [string]$Repo = '',
    [string]$ExpectedBranch = 'm7-chat-integration',
    [int]$NetworkSeconds = 45,
    [switch]$LiveProviders,
    [switch]$SkipCredentialManager,
    [switch]$SkipCpu,
    [switch]$CpuGate,
    [switch]$IncludePackaging
)

$ErrorActionPreference = 'Continue'
if (-not $Repo) { $Repo = Split-Path -Parent $PSScriptRoot }   # the repository this script is in

$OutRoot = 'C:\nova-verify\auto-m4-m7'
$Stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
$Run = "$OutRoot\run-$Stamp"
$LogDir = "$Run\logs"
$Helpers = "$Run\helpers"
$Reports = "$Run\reports"
$Homes = "$Run\homes"
$ProbeState = "$Run\probe"
$Utf8 = New-Object System.Text.UTF8Encoding($false)
$Results = New-Object System.Collections.Generic.List[object]
$script:FailCount = 1
$script:LastText = ''

# Fail closed: every output path must be inside C:\nova-verify\auto-m4-m7\run-<timestamp>.
if (-not $Run -or -not $Run.StartsWith('C:\nova-verify\auto-m4-m7\run-')) { throw 'refusing to write outside C:\nova-verify\auto-m4-m7' }
foreach ($d in @($Run, $LogDir, $Helpers, $Reports, $Homes, $ProbeState, "$Run\tmp", "$Run\coverage", "$Run\pytest", "$Run\screenshots", "$Run\uv-cache")) {
    if (-not $d.StartsWith($Run)) { throw "refusing to create $d" }
    New-Item -ItemType Directory -Force -Path $d -ErrorAction Stop | Out-Null
}

$Requirements = [ordered]@{
    '1'  = 'Automated checks (lint, types, test suite)'
    '2'  = 'Desktop startup and shutdown'
    '3'  = 'Narrator accessibility and keyboard navigation'
    '4'  = 'Chat streaming (scripted test service, not AI)'
    '5'  = 'Stop, Retry, New chat and History'
    '6'  = 'History persists after restarting NOVA'
    '7'  = 'Delete all: confirmation and behaviour'
    '8'  = 'local_only prevents all network requests'
    '9'  = 'No network activity without explicit configuration'
    '10' = 'API keys never in logs, config, database or chat history'
    '11' = 'Settings and AI service controls'
    '12' = 'Display scales and CPU'
    'L'  = 'Live free-tier AI service (optional)'
}
$StatusOrder = @('FAIL', 'BLOCKED', 'AUTOMATED PASS', 'OBSERVED', 'NOT VERIFIED', 'MANUAL REQUIRED', 'UNSUPPORTED', 'SKIPPED')

function Add-Text([string]$Path, [string]$Text) { [System.IO.File]::AppendAllText($Path, $Text, $Utf8) }
function Esc([string]$Text) { return ($Text -replace '\|', '\|') }

function Save-Results {
    $Results | Export-Csv -Path "$Run\results.csv" -NoTypeInformation -Encoding UTF8
    $md = New-Object System.Text.StringBuilder
    [void]$md.AppendLine("# NOVA M4-M7 Windows verification - run $Stamp")
    [void]$md.AppendLine('')
    [void]$md.AppendLine("Repository: $Repo  ")
    [void]$md.AppendLine("Branch: $script:Branch, HEAD $script:Head  ")
    [void]$md.AppendLine("Output: $Run")
    [void]$md.AppendLine('')
    [void]$md.AppendLine('## Coverage by requirement')
    [void]$md.AppendLine('')
    [void]$md.AppendLine('| # | Requirement | ' + ($StatusOrder -join ' | ') + ' |')
    [void]$md.AppendLine('|---|---|' + (($StatusOrder | ForEach-Object { '---' }) -join '|') + '|')
    foreach ($key in $Requirements.Keys) {
        $row = "| $key | $($Requirements[$key]) |"
        foreach ($s in $StatusOrder) {
            $n = @($Results | Where-Object { $_.Status -eq $s -and ((' ' + $_.Req + ' ') -match "[ ,]$key[ ,]") }).Count
            $row += " $(if ($n) { $n } else { '' }) |"
        }
        [void]$md.AppendLine($row)
    }
    foreach ($s in $StatusOrder) {
        $rows = @($Results | Where-Object { $_.Status -eq $s })
        if (-not $rows.Count) { continue }
        [void]$md.AppendLine('')
        [void]$md.AppendLine("## $s ($($rows.Count))")
        [void]$md.AppendLine('')
        [void]$md.AppendLine('| ID | Req | Area | Check | Detail | Exit | Seconds |')
        [void]$md.AppendLine('|---|---|---|---|---|---|---|')
        foreach ($r in $rows) {
            [void]$md.AppendLine("| $($r.Id) | $($r.Req) | $($r.Area) | $(Esc $r.Test) | $(Esc $r.Detail) | $($r.ExitCode) | $($r.Seconds) |")
        }
    }
    [void]$md.AppendLine('')
    [void]$md.AppendLine('Commands, output and timestamps of every step: logs\<id>.log. Probe checks: logs\<step>.log and probe\*.json.')
    [System.IO.File]::WriteAllText("$Run\summary.md", $md.ToString(), $Utf8)
}

function Add-Result($Id, $Req, $Area, $Test, $Command, $ExitCode, $Status, $Detail, $Started, $Seconds) {
    $Results.Add([pscustomobject]@{
        Id = $Id; Req = $Req; Area = $Area; Test = $Test; Command = $Command; ExitCode = $ExitCode
        Status = $Status; Detail = $Detail; Started = $Started; Seconds = $Seconds
    })
    Save-Results
}

# Runs one step. $Body must leave $global:LASTEXITCODE set (native commands do this).
# $Check gets the step's output text and returns $null (pass) or a reason (fail).
function Invoke-Step {
    param(
        [string]$Id, [string]$Req, [string]$Area, [string]$Title, [string]$Display, [scriptblock]$Body,
        [ValidateSet('gate', 'observe')][string]$Mode = 'gate',
        [scriptblock]$Check = $null
    )
    $log = "$LogDir\$Id.log"
    $started = Get-Date
    Write-Host ''
    Write-Host "=== $Id  $Title" -ForegroundColor Cyan
    Write-Host "    $Display" -ForegroundColor DarkGray
    Add-Text $log ("step:    $Id - $Title`r`ncommand: $Display`r`nstarted: " + $started.ToString('yyyy-MM-dd HH:mm:ss') + "`r`n----`r`n")
    $lines = New-Object System.Collections.Generic.List[string]
    $code = $null
    $err = $null
    try {
        $global:LASTEXITCODE = $null
        & $Body 2>&1 | ForEach-Object {
            if ($_ -is [System.Management.Automation.ErrorRecord]) { $line = $_.Exception.Message } else { $line = "$_" }
            $lines.Add($line)
            Write-Host $line
            Add-Text $log ($line + "`r`n")
        }
        $code = $global:LASTEXITCODE
    } catch {
        $err = $_.Exception.Message
    }
    $seconds = [math]::Round(((Get-Date) - $started).TotalSeconds, 1)
    $text = $lines -join "`n"
    $script:LastText = $text
    $reason = $null
    if ($err) { $status = 'BLOCKED'; $reason = "could not run: $err" }
    elseif ($null -eq $code) { $status = 'BLOCKED'; $reason = 'no exit code was produced' }
    else {
        if ($code -ne 0) { $reason = "exit code $code" }
        elseif ($Check) { $reason = & $Check $text }
        if ($Mode -eq 'observe') {
            $status = 'OBSERVED'
            if ($reason) { $reason = "measured; see the log ($reason). Other running programs make this noisy" }
            elseif ($text -match 'OVER TARGET') { $reason = 'measured: at least one median over 2 % (see the log); other running programs make this noisy' }
            else { $reason = 'measured: every median under 2 %; other running programs make this noisy' }
        } elseif ($reason) { $status = 'FAIL' } else { $status = 'AUTOMATED PASS'; $reason = '' }
    }
    Add-Text $log ("----`r`nexit code: $code`r`nstatus:    $status $reason`r`nfinished:  " + (Get-Date).ToString('yyyy-MM-dd HH:mm:ss') + " ($seconds s)`r`n")
    $color = 'Green'; if ($status -eq 'FAIL') { $color = 'Red' } elseif ($status -ne 'AUTOMATED PASS') { $color = 'Yellow' }
    Write-Host "--> $Id $status (exit $code) $reason" -ForegroundColor $color
    Add-Result $Id $Req $Area $Title $Display $code $status $reason ($started.ToString('yyyy-MM-dd HH:mm:ss')) $seconds
}

# Requirement numbers of each probe check (see tests\gui\m7_probe.py).
$ProbeReq = @{
    'audit-control' = '9'; 'startup' = '2'; 'shutdown' = '2'; 'network' = '9'
    'key-window' = '10'; 'key-files' = '10'; 'key-in-chat' = '10'
    'default-no-ai' = '9'; 'offline-reply' = '4'; 'streaming' = '4'; 'announce' = '3'
    'stop' = '5'; 'retry' = '5'; 'new-chat' = '5'; 'history' = '5'; 'delete-cancel' = '7'
    'close-streaming' = '2,6'; 'crash-streaming' = '6'; 'history-persists' = '6'
    'interrupted-close' = '6'; 'interrupted-crash' = '6'; 'retry-restart' = '5,6'
    'delete-all' = '7'; 'deleted-stays' = '7'
    'local-only-note' = '8,11'; 'save-key' = '10,11'; 'check-refused' = '8'; 'local-only-chat' = '8'
    'provider-controls' = '11'; 'no-key-chat' = '9'; 'no-key-check' = '9'
    'scale-streaming' = '4,12'; 'scale-layout' = '12'; 'phase' = '4'
}

# One window-probe phase: one result row for the process, one per check it printed.
function Invoke-Probe([string]$Id, [string]$Req, [string]$Phase, [string]$HomeDir, [string]$Scale, [string]$Title) {
    $env:QT_SCALE_FACTOR = $Scale
    $env:NOVA_VERIFY_CANARY = $Canary   # the fake key: passed by environment, never printed
    Invoke-Step $Id $Req 'Chat probe' $Title "python -m tests.gui.m7_probe $Phase --home $HomeDir --state probe  (QT_SCALE_FACTOR=$Scale; a NOVA window shows briefly)" {
        & $Py -B -m tests.gui.m7_probe $Phase --home $HomeDir --state $ProbeState
    } -Check { param($t) if ($t -notmatch 'RESULT: PASS') { 'the probe did not report RESULT: PASS' } }
    Remove-Item Env:\NOVA_VERIFY_CANARY, Env:\QT_SCALE_FACTOR -ErrorAction SilentlyContinue
    foreach ($line in ($script:LastText -split "`n")) {
        if ($line -match '^CHECK (\S+) (PASS|FAIL) \| (.*?) \| (.*)$') {
            $cid = $Matches[1]
            $req = $ProbeReq[$cid]; if (-not $req) { $req = $Req }
            $status = 'FAIL'; if ($Matches[2] -eq 'PASS') { $status = 'AUTOMATED PASS' }
            Add-Result "$Id.$cid" $req "Chat probe ($Phase, $($Scale)x)" $Matches[3] "see logs\$Id.log" '' $status $Matches[4].Trim() '' ''
        }
    }
}

# Lines only in $Before ('<= ') or only in $After ('=> '). Works with empty lists.
function Get-Diff($Before, $After) {
    $b = New-Object 'System.Collections.Generic.HashSet[string]'
    $a = New-Object 'System.Collections.Generic.HashSet[string]'
    foreach ($x in @($Before)) { if ($null -ne $x) { [void]$b.Add([string]$x) } }
    foreach ($x in @($After)) { if ($null -ne $x) { [void]$a.Add([string]$x) } }
    $out = @()
    foreach ($x in $b) { if (-not $a.Contains($x)) { $out += "<= $x" } }
    foreach ($x in $a) { if (-not $b.Contains($x)) { $out += "=> $x" } }
    return $out
}

function Get-NovaProcesses {
    try {
        @(Get-CimInstance Win32_Process -ErrorAction Stop | Where-Object { $_.Name -in 'nova.exe', 'python.exe', 'pythonw.exe' -and $_.CommandLine -like '*nova*' } |
            ForEach-Object { '{0}|{1}|{2}' -f $_.ProcessId, $_.Name, $_.CreationDate.ToUniversalTime().ToString('o') })
    } catch { @("(process list unavailable: $($_.Exception.Message))") }
}

function Get-Snapshot([string]$Path, [string]$Exclude = '') {
    if (-not $Path -or -not (Test-Path -LiteralPath $Path)) { return @('(folder absent)') }
    @(Get-ChildItem -LiteralPath $Path -Recurse -Force -File -ErrorAction SilentlyContinue |
        Where-Object { -not $Exclude -or -not $_.FullName.StartsWith($Exclude) } |
        Sort-Object FullName |
        ForEach-Object { '{0}|{1}|{2}' -f $_.FullName, $_.Length, $_.LastWriteTimeUtc.ToString('o') })
}

# Names (never values) of NOVA's entries in Windows Credential Manager.
function Get-NovaCredentialNames {
    try { @(cmdkey /list 2>$null | Where-Object { $_ -match 'NOVA' } | ForEach-Object { $_.Trim() } | Sort-Object) }
    catch { @('(cmdkey unavailable)') }
}

# ---------------------------------------------------------------- helper scripts (Python)
$LogHelper = @'
"""Log redaction: secrets reach NOVA's real log handlers and must be masked in the file."""
import logging
import secrets
import sys
from pathlib import Path

from nova.core.config import LoggingSettings
from nova.core.logs import configure_logging, shutdown_logging
from nova.core.redaction import REDACTOR

log_file = Path(sys.argv[1]) / "logs" / "nova.log"
canary = "NOVA-CANARY-" + secrets.token_hex(12)  # a fake value, never a real key
REDACTOR.register(canary, "verify/canary")
fake = {
    "registered secret": canary,
    "bearer token": "Bearer FAKEtoken" + secrets.token_hex(10),
    "api key setting": "api_key=FAKEkey" + secrets.token_hex(10),
    "groq-shaped key": "gsk_" + secrets.token_hex(20),
    "url password": "https://user:FAKEpass" + secrets.token_hex(6) + "@example.invalid/x",
}
configure_logging(LoggingSettings(), log_file)
log = logging.getLogger("nova.verify")
for label, value in fake.items():
    log.warning("redaction probe (%s): %s", label, value)
try:
    raise RuntimeError(f"probe failure carrying {canary}")
except RuntimeError:
    log.exception("redaction probe: exception with a secret in its message")
shutdown_logging()

text = log_file.read_text(encoding="utf-8")
raw = {
    "registered secret": canary,
    "bearer token": fake["bearer token"].split()[1],
    "api key setting": fake["api key setting"].split("=", 1)[1],
    "groq-shaped key": fake["groq-shaped key"],
    "url password": fake["url password"].split(":")[2].split("@")[0],
}
failures = [label for label, value in raw.items() if value in text]
print(f"log file: {log_file} ({len(text.splitlines())} lines)")
print("[REDACTED] markers:", text.count("[REDACTED"))
for label, value in raw.items():
    print(f"  {label}: {'LEAKED' if value in text else 'masked'}")
print("RESULT:", "PASS" if not failures and "[REDACTED" in text else "FAIL")
sys.exit(0 if not failures and "[REDACTED" in text else 1)
'@
$DbHelper = @'
"""Database integrity: open each isolated database read-only and run SQLite's own checks."""
import sqlite3
import sys
from pathlib import Path

bad = 0
for arg in sys.argv[1:]:
    db = Path(arg)
    if not db.exists():
        print("database not found:", db)
        bad += 1
        continue
    conn = sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)
    results = {
        pragma: conn.execute(f"PRAGMA {pragma}").fetchone()[0]
        for pragma in ("integrity_check", "quick_check", "user_version", "journal_mode")
    }
    results["foreign_key_problems"] = len(conn.execute("PRAGMA foreign_key_check").fetchall())
    conn.close()
    ok = results["integrity_check"] == "ok" and results["quick_check"] == "ok" and not results["foreign_key_problems"]
    print(f"{db}: " + ", ".join(f"{k}={v}" for k, v in results.items()) + ("" if ok else "  <-- PROBLEM"))
    bad += 0 if ok else 1
print("RESULT:", "PASS" if not bad else "FAIL")
sys.exit(1 if bad else 0)
'@
$ScanHelper = @'
"""Secret scan: the run's fake key (from NOVA_VERIFY_CANARY, never printed) must be in no
file of this run, in any encoding; NOVA's own logs and CLI/probe outputs must hold no
key-shaped text. Pytest logs are scanned for the fake key only: their test names
deliberately contain fake key-shaped values."""
import os
import re
import sys
from pathlib import Path

canary = os.environ["NOVA_VERIFY_CANARY"]
run = Path(sys.argv[1])
pattern_roots = [Path(p) for p in sys.argv[2:]]
needles = (canary.encode(), canary.encode("utf-16-le"), canary.encode("utf-16-be"))
patterns = [
    re.compile(r"sk-[A-Za-z0-9_-]{16,}"),
    re.compile(r"gsk_[A-Za-z0-9]{20,}"),
    re.compile(r"AIza[0-9A-Za-z_-]{30,}"),
    re.compile(r"Bearer\s+(?!\[REDACTED)[A-Za-z0-9._-]{12,}"),
    re.compile(r"(?i)(api[_-]?key|token|password)\s*[=:]\s*(?!\[REDACTED)[^\s\['\"]{8,}"),
    re.compile(r"NOVA-CANARY-[0-9a-f]{8,}"),
    re.compile(r"FAKE(token|key|pass)[0-9a-f]{6,}"),
]
files = [p for p in run.rglob("*") if p.is_file()]
leaks, unreadable = [], []
for path in files:
    try:
        data = path.read_bytes()
    except OSError as exc:
        unreadable.append(f"{path.relative_to(run)} ({type(exc).__name__})")
        continue
    if any(n in data for n in needles):
        leaks.append(str(path.relative_to(run)))
print(f"fake key: {len(files)} files searched under the run folder (text, logs, databases, WAL, PNG, JSON)")
for leak in leaks:
    print("  FAKE KEY FOUND IN:", leak)
for name in unreadable:
    print("  COULD NOT READ:", name)
hits = []
scanned = 0
for root in pattern_roots:
    for path in [root] if root.is_file() else root.rglob("*"):
        if not path.is_file() or path.suffix.lower() not in {".log", ".txt", ".toml", ".json"}:
            continue
        scanned += 1
        text = path.read_text(encoding="utf-8", errors="replace")
        for number, line in enumerate(text.splitlines(), 1):
            if any(p.search(line) for p in patterns):
                hits.append(f"{path}:{number}: {line[:160]}")
print(f"key-shaped text: {scanned} NOVA log/config/output files searched")
for hit in hits:
    print("  MATCH:", hit)
ok = not leaks and not hits and not unreadable
print("RESULT:", "PASS" if ok else "FAIL")
sys.exit(0 if ok else 1)
'@
$NetworkHelper = @'
"""Network check: start NOVA (`python -m nova --run` or `--gui`) with an isolated NOVA_HOME,
watch only that process tree's TCP/UDP endpoints, then stop it with Ctrl+Break.

Safety: the Ctrl+Break goes only to the new process group this helper creates for its own
NOVA (CREATE_NEW_PROCESS_GROUP). Processes are counted as part of that tree only if their
parent is in the tree AND they started after its root, so a reused process ID can never pull
in an unrelated process. Cleanup, if ever needed, stops only processes whose ID and start
time both match what this helper recorded. Other NOVA processes are never touched."""
import base64
import json
import os
import signal
import subprocess
import sys
import time

venv_python, home, seconds, mode = sys.argv[1], sys.argv[2], int(sys.argv[3]), sys.argv[4]
LOOPBACK = {"127.0.0.1", "::1"}
SAMPLE = r"""
$ErrorActionPreference = 'SilentlyContinue'
$root = Get-CimInstance Win32_Process -Filter "ProcessId = __ROOT__"
if (-not $root) { '{"alive":[],"tcp":[],"udp":[]}'; exit 0 }
$t0 = $root.CreationDate
$all = @(Get-CimInstance Win32_Process | Select-Object ProcessId, ParentProcessId, Name, CreationDate)
$ids = @($root.ProcessId); $grew = $true
while ($grew) { $grew = $false
  foreach ($p in $all) {
    if (($ids -contains $p.ParentProcessId) -and -not ($ids -contains $p.ProcessId) -and $p.CreationDate -ge $t0) { $ids += $p.ProcessId; $grew = $true } } }
$alive = @($all | Where-Object { $ids -contains $_.ProcessId } | ForEach-Object {
  [pscustomobject]@{ pid = [int]$_.ProcessId; name = [string]$_.Name; created = $_.CreationDate.ToUniversalTime().ToString('o') } })
$tcp = @(Get-NetTCPConnection | Where-Object { $ids -contains $_.OwningProcess } | ForEach-Object {
  [pscustomobject]@{ local = "$($_.LocalAddress):$($_.LocalPort)"; remote = [string]$_.RemoteAddress; rport = [int]$_.RemotePort; state = [string]$_.State; pid = [int]$_.OwningProcess } })
$udp = @(Get-NetUDPEndpoint | Where-Object { $ids -contains $_.OwningProcess } | ForEach-Object {
  [pscustomobject]@{ local = "$($_.LocalAddress):$($_.LocalPort)"; pid = [int]$_.OwningProcess } })
ConvertTo-Json -Compress -Depth 4 -InputObject @{ alive = $alive; tcp = $tcp; udp = $udp }
"""
STOP = r"""
$ErrorActionPreference = 'SilentlyContinue'
foreach ($entry in ('__LIST__' -split ';')) {
  $parts = $entry -split '\|'
  $procId = [int]$parts[0]; $started = $parts[1]
  $p = Get-CimInstance Win32_Process -Filter "ProcessId = $procId"
  if ($p -and $p.CreationDate.ToUniversalTime().ToString('o') -eq $started) {
    Stop-Process -Id $procId -Force; "stopped leftover test process $procId $($p.Name)"
  } }
"""


def powershell(script):
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    return subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
        capture_output=True, text=True, timeout=60,
    )


def as_list(value):
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


env = dict(os.environ, NOVA_HOME=home)
proc = subprocess.Popen(
    [venv_python, "-m", "nova", f"--{mode}"],
    env=env,
    stdin=subprocess.DEVNULL,
    creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
)
print(f"started NOVA --{mode}: pid {proc.pid} (own process group), NOVA_HOME={home}, watching {seconds}s")
seen = {}
samples, external, udp_seen, listen, max_loopback, max_procs = 0, [], [], [], 0, 0
early_exit = None
code = None
try:
    time.sleep(4)
    end = time.monotonic() + seconds
    while time.monotonic() < end and proc.poll() is None:
        out = powershell(SAMPLE.replace("__ROOT__", str(proc.pid)))
        lines = [line for line in out.stdout.splitlines() if line.startswith("{")]
        try:
            data = json.loads(lines[-1]) if lines else {}
        except json.JSONDecodeError:
            data = {}
        if not data:
            print("sample could not be read:", out.stdout[-300:], out.stderr[-300:])
            time.sleep(2)
            continue
        samples += 1
        alive, tcp, udp = as_list(data.get("alive")), as_list(data.get("tcp")), as_list(data.get("udp"))
        for a in alive:
            seen[a["pid"]] = (a["name"], a["created"])
        loop = [c for c in tcp if c["state"] == "Bound" or c["remote"] in LOOPBACK]
        ext = [c for c in tcp if c not in loop]
        lis = [c for c in tcp if c["state"] == "Listen"]
        max_loopback, max_procs = max(max_loopback, len(loop)), max(max_procs, len(alive))
        external += ext
        udp_seen += udp
        listen += lis
        names = ", ".join(f"{a['pid']}:{a['name']}" for a in alive)
        print(f"{time.strftime('%H:%M:%S')}  processes={len(alive)} [{names}]  loopback={len(loop)}  external={len(ext)}  udp={len(udp)}")
        for c in ext + lis + udp:
            print(f"    NOT ALLOWED: {c}")
        time.sleep(2)
    early_exit = proc.poll()
finally:
    if proc.poll() is None:
        print("sending Ctrl+Break to this helper's own NOVA process group only (group id", proc.pid, ")")
        proc.send_signal(signal.CTRL_BREAK_EVENT)
    try:
        code = proc.wait(timeout=30)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        code = "did not stop within 30 s"
    print("NOVA exit code:", code)
    time.sleep(1)
    leftovers = [(pid, created) for pid, (_name, created) in seen.items()]
    if leftovers:
        listing = ";".join(f"{pid}|{created}" for pid, created in leftovers)
        result = powershell(STOP.replace("__LIST__", listing))
        stopped = [line for line in result.stdout.splitlines() if line.strip()]
        for line in stopped:
            print(line)
        if stopped:
            code = f"{code}; leftover processes had to be stopped"

failures = []
if early_exit is not None:
    failures.append(f"NOVA exited early with code {early_exit}")
if samples == 0 or max_procs == 0:
    failures.append("no sample found the NOVA process tree")
if external:
    failures.append(f"{len(external)} external TCP rows")
if udp_seen:
    failures.append(f"{len(udp_seen)} UDP endpoints")
if listen:
    failures.append(f"{len(listen)} listening sockets")
if max_loopback > 3:
    failures.append(f"more than one loopback pair (max {max_loopback} rows)")
if code != 0:
    failures.append(f"shutdown exit code {code}")
print(f"samples={samples} max_processes={max_procs} max_loopback_rows={max_loopback} processes_seen={sorted(seen)}")
print("RESULT:", "PASS" if not failures else "FAIL: " + "; ".join(failures))
sys.exit(0 if not failures else 1)
'@
[System.IO.File]::WriteAllText("$Helpers\log_redaction_check.py", $LogHelper, $Utf8)
[System.IO.File]::WriteAllText("$Helpers\db_integrity_check.py", $DbHelper, $Utf8)
[System.IO.File]::WriteAllText("$Helpers\secret_scan.py", $ScanHelper, $Utf8)
[System.IO.File]::WriteAllText("$Helpers\network_check.py", $NetworkHelper, $Utf8)

# ---------------------------------------------------------------- environment (restored at the end)
$EnvNames = @('TEMP', 'TMP', 'PYTHONDONTWRITEBYTECODE', 'COVERAGE_FILE', 'QT_SCALE_FACTOR', 'QT_QPA_PLATFORM', 'PYTHON_KEYRING_BACKEND',
              'UV_OFFLINE', 'UV_CACHE_DIR', 'UV_NO_SYNC', 'PYRIGHT_PYTHON_IGNORE_WARNINGS', 'LIVE_AI_TESTS') +
    @(Get-ChildItem Env: | Where-Object { $_.Name -like 'NOVA_*' } | ForEach-Object { $_.Name })
$SavedEnv = @{}
foreach ($n in ($EnvNames | Select-Object -Unique)) { $SavedEnv[$n] = [Environment]::GetEnvironmentVariable($n, 'Process') }

# A fake key made for this run only. Never printed; passed to the probe by environment.
$Canary = 'nova-verify-canary-' + [guid]::NewGuid().ToString('N')
$LocalNova = "$env:LOCALAPPDATA\NOVA"
$script:Branch = ''; $script:Head = ''
$Transcript = "$Run\console-transcript.txt"
Start-Transcript -Path $Transcript | Out-Null
Push-Location -LiteralPath $Repo
try {
    foreach ($n in $SavedEnv.Keys) { if ($n -like 'NOVA_*') { Remove-Item "Env:\$n" -ErrorAction SilentlyContinue } }
    Remove-Item Env:\QT_SCALE_FACTOR, Env:\QT_QPA_PLATFORM, Env:\PYTHON_KEYRING_BACKEND, Env:\LIVE_AI_TESTS -ErrorAction SilentlyContinue
    $env:TEMP = "$Run\tmp"; $env:TMP = "$Run\tmp"
    $env:PYTHONDONTWRITEBYTECODE = '1'
    $env:COVERAGE_FILE = "$Run\coverage\.coverage"
    $env:UV_OFFLINE = '1'                        # uv never uses the network
    $env:UV_CACHE_DIR = "$Run\uv-cache"           # uv writes nothing outside the run folder
    $env:PYRIGHT_PYTHON_IGNORE_WARNINGS = '1'    # no PyPI version check by Pyright
    $env:NOVA_REQUIRE_GUI = '1'                  # as Windows CI: a skipped GUI test is a failure
    $env:NOVA_HOME = "$Homes\unused"             # every step below sets its own

    $Py = Join-Path $Repo '.venv\Scripts\python.exe'
    $NovaExe = Join-Path $Repo '.venv\Scripts\nova.exe'

    # ------------------------------------------------------------ V00 prerequisites (read-only)
    $pre = @()
    if (-not (Test-Path (Join-Path $Repo 'pyproject.toml'))) { $pre += 'pyproject.toml not found: run from the NOVA-2.0 folder or pass -Repo' }
    if (-not (Test-Path $Py)) { $pre += '.venv\Scripts\python.exe missing (run "uv sync --frozen" once yourself; this script never syncs)' }
    if (-not (Test-Path $NovaExe)) { $pre += '.venv\Scripts\nova.exe missing (run "uv sync --frozen")' }
    if (-not (Get-Command uv -ErrorAction SilentlyContinue)) { $pre += 'uv not on PATH' }
    if (-not (Get-Command git -ErrorAction SilentlyContinue)) { $pre += 'git not on PATH' }
    if (-not $pre) {
        $script:Branch = "$(git rev-parse --abbrev-ref HEAD 2>$null)".Trim()
        $script:Head = "$(git rev-parse HEAD 2>$null)".Trim()
        if ($script:Branch -ne $ExpectedBranch) { $pre += "branch is '$($script:Branch)', expected '$ExpectedBranch' (git switch $ExpectedBranch)" }
        & $Py -c 'import httpx, keyring, PySide6, tzdata, pytest, nova' 2>$null
        if ($LASTEXITCODE -ne 0) { $pre += '.venv is missing packages this branch needs (run "uv sync --frozen")' }
    }
    $GitBefore = @(git status --porcelain=v1 --untracked-files=all 2>$null)
    $LocalBefore = @(Get-Snapshot $LocalNova)
    $ManualBefore = @(Get-Snapshot 'C:\nova-verify' $OutRoot)
    $CredBefore = @(Get-NovaCredentialNames)
    $UserNova = @(Get-NovaProcesses)   # your running NOVA: checked again at the end, never touched

    Invoke-Step 'V00' '1' 'Setup' 'Environment and prerequisites (read-only)' 'git rev-parse; git status; tool versions; OS; running NOVA processes (listed only)' {
        "repository:   $Repo"
        "branch:       $($script:Branch)"
        "HEAD:         $($script:Head)"
        "git status:   $($GitBefore.Count) entries (porcelain)"
        $GitBefore | ForEach-Object { "    $_" }
        "PowerShell:   $($PSVersionTable.PSVersion)"
        $os = Get-CimInstance Win32_OperatingSystem
        "Windows:      $($os.Caption) $($os.Version) build $($os.BuildNumber)"
        Get-CimInstance Win32_VideoController | ForEach-Object { "display:      $($_.Name) $($_.CurrentHorizontalResolution)x$($_.CurrentVerticalResolution)" }
        if (Test-Path $Py) { "python:       $(& $Py --version 2>&1)" }
        if (Get-Command uv -ErrorAction SilentlyContinue) { "uv:           $(uv --version 2>&1)" }
        "NOVA entries in Credential Manager (names only): $($CredBefore.Count)"
        "NOVA processes already running (never touched; checked again in V99): $($UserNova.Count)"
        foreach ($p in $pre) { "PREREQUISITE MISSING: $p" }
        $global:LASTEXITCODE = [int]([bool]$pre)
    }
    if ($pre) {
        Add-Result 'V01-V99' '1,2,3,4,5,6,7,8,9,10,11,12' '-' 'all other checks' '-' '' 'BLOCKED' ('prerequisites missing: ' + ($pre -join '; ')) '' 0
        exit 1   # the finally block below still runs (restores the environment, writes the summary)
    }

    $Pt = @('-p', 'no:cacheprovider', '-o', 'junit_logging=all')

    # ------------------------------------------------------------ 1. static checks and the whole suite
    Invoke-Step 'V01' '1' 'Lint' 'Ruff lint' 'uv run --no-sync ruff check --no-cache .' { uv run --no-sync ruff check --no-cache . }
    Invoke-Step 'V02' '1' 'Format' 'Ruff format check' 'uv run --no-sync ruff format --check --no-cache .' { uv run --no-sync ruff format --check --no-cache . }
    Invoke-Step 'V03' '1' 'Types' 'Pyright (strict)' 'uv run --no-sync pyright' { uv run --no-sync pyright }
    Invoke-Step 'V04' '1,2,3,4,5,6,7,8,9,10,11' 'Tests' 'Full suite with coverage (not cpu, windows or live; packaging in V19)' `
        'uv run --no-sync pytest -m "not cpu and not windows and not live" --ignore=tests/integration/test_packaging.py --cov' {
        uv run --no-sync pytest -m 'not cpu and not windows and not live' --ignore=tests/integration/test_packaging.py `
            --cov --cov-report=term-missing @Pt --basetemp="$Run\pytest\main" --junitxml="$Reports\main.xml"
    } -Check { param($t) if ($t -notmatch '\d+ passed') { 'no passed-test summary found' } elseif ($t -match '\d+ failed') { 'failures reported' } elseif ($t -match '\d+ error') { 'errors reported' } }
    Invoke-Step 'V05' '1' 'Coverage' 'Coverage gate: core >= 85%' 'uv run --no-sync coverage report --include="*/nova/core/*" --fail-under=85' {
        uv run --no-sync coverage report --include='*/nova/core/*' --fail-under=85
    }
    Invoke-Step 'V06' '1' 'Coverage' 'Coverage gate: overall >= 60%' 'uv run --no-sync coverage report --fail-under=60' {
        uv run --no-sync coverage report --fail-under=60
    }

    # ------------------------------------------------------------ 2. startup and shutdown
    Invoke-Step 'V07' '2' 'Shutdown' 'nova --run: Ctrl+C / Ctrl+Break, bounded exit, no data loss' 'uv run --no-sync pytest tests/integration/test_run_mode.py -v' {
        uv run --no-sync pytest tests/integration/test_run_mode.py -v @Pt --basetemp="$Run\pytest\run-mode" --junitxml="$Reports\run-mode.xml"
    }
    Invoke-Step 'V08' '2' 'GUI launch' 'nova --gui: a real window opens and stops cleanly (window visible briefly)' 'uv run --no-sync pytest tests/gui/test_launch.py tests/integration/test_gui_launcher.py -v -rA' {
        uv run --no-sync pytest tests/gui/test_launch.py tests/integration/test_gui_launcher.py -v -rA @Pt --basetemp="$Run\pytest\gui" --junitxml="$Reports\gui.xml"
    }
    $CliHome = "$Homes\cli"
    $env:NOVA_HOME = $CliHome
    Invoke-Step 'V09a' '2' 'CLI' 'nova --version' ".venv\Scripts\nova.exe --version  (NOVA_HOME=$CliHome)" { & $NovaExe --version }
    Invoke-Step 'V09b' '2' 'CLI' 'nova (one-shot start and clean stop)' ".venv\Scripts\nova.exe  (NOVA_HOME=$CliHome)" { & $NovaExe }
    Invoke-Step 'V09c' '2,9' 'CLI' 'nova --diagnose: all OK; no AI service set up' ".venv\Scripts\nova.exe --diagnose  (NOVA_HOME=$CliHome)" { & $NovaExe --diagnose } `
        -Check { param($t) if ($t -notmatch 'Overall: OK') { "'Overall: OK' not found" } elseif ($t -notmatch 'integrity\s+ok') { 'storage integrity line is not ok' } elseif ($t -notmatch 'no AI provider is set up') { 'the AI line does not say that no provider is set up' } }
    Invoke-Step 'V09d' '4,9' 'CLI' 'nova --ask "hello" with no AI service: NOVA answers itself, labelled not AI (exit code 1)' ".venv\Scripts\nova.exe --ask hello  (NOVA_HOME=$CliHome)" {
        & $NovaExe --ask hello
        $global:LASTEXITCODE = [int]($LASTEXITCODE -ne 1)   # 1 = no AI answered, as documented
    } -Check { param($t) if ($t -notmatch '\[NOVA, not AI\]') { 'the answer is not labelled [NOVA, not AI]' } }

    # ------------------------------------------------------------ 12. window, layouts and scales
    Invoke-Step 'V10' '2,12' 'Window/layout' 'Native window (min/max/restore, minimum size, off-screen) and layouts at 100/125/150/200% (windows visible briefly)' `
        'uv run --no-sync pytest tests/gui/test_native_window.py tests/gui/test_layout_sizes.py -v -rA' {
        uv run --no-sync pytest tests/gui/test_native_window.py tests/gui/test_layout_sizes.py -v -rA @Pt --basetemp="$Run\pytest\native" --junitxml="$Reports\native.xml"
    }

    # ------------------------------------------------------------ 3. accessibility and keyboard
    Invoke-Step 'V11' '3' 'Accessibility' 'Keyboard: tab order, shortcuts, focus rings; names, roles, announcements; WCAG AA contrast' `
        'uv run --no-sync pytest tests/gui/test_accessibility.py tests/gui/test_screen_reader.py tests/gui/test_contrast.py -v' {
        uv run --no-sync pytest tests/gui/test_accessibility.py tests/gui/test_screen_reader.py tests/gui/test_contrast.py -v @Pt --basetemp="$Run\pytest\a11y" --junitxml="$Reports\a11y.xml"
    }
    Invoke-Step 'V12' '3,11' 'Accessibility' 'What Windows UI Automation (used by Narrator) receives from a real NOVA window, incl. the AI services switches' `
        'uv run --no-sync pytest tests/gui/test_uia_tree.py tests/gui/test_orb_real_status.py -v' {
        uv run --no-sync pytest tests/gui/test_uia_tree.py tests/gui/test_orb_real_status.py -v @Pt --basetemp="$Run\pytest\uia" --junitxml="$Reports\uia.xml"
    }

    # ------------------------------------------------------------ 4-11. chat, history, privacy, keys (focused suites)
    Invoke-Step 'V13' '4,5,6,7,10,11' 'Chat tests' 'Chat engine, runtime across threads, history storage, chat window, AI services card (scripted services only)' `
        'uv run --no-sync pytest tests/unit/test_ai_chat.py tests/unit/test_storage.py tests/unit/test_chat_history_storage.py tests/runtime/test_chat_runtime.py tests/runtime/test_chat_across_threads.py tests/gui/test_chat.py tests/gui/test_chat_real_backend.py tests/gui/test_providers_card.py tests/gui/test_settings.py -v' {
        uv run --no-sync pytest tests/unit/test_ai_chat.py tests/unit/test_storage.py tests/unit/test_chat_history_storage.py tests/runtime/test_chat_runtime.py tests/runtime/test_chat_across_threads.py `
            tests/gui/test_chat.py tests/gui/test_chat_real_backend.py tests/gui/test_providers_card.py tests/gui/test_settings.py -v @Pt --basetemp="$Run\pytest\chat" --junitxml="$Reports\chat.xml"
    }
    Invoke-Step 'V14' '8,9,10' 'AI/privacy tests' 'Router local_only, cloud adapter contract (in-process HTTP only), key commands, redaction, logging, no-network guard' `
        'uv run --no-sync pytest tests/unit/test_ai_router.py tests/unit/test_ai_service.py tests/unit/test_ai_offline.py tests/unit/test_ai_chat_completions.py tests/integration/test_ai_commands.py tests/unit/test_redaction.py tests/unit/test_logs.py tests/integration/test_no_network.py -v' {
        uv run --no-sync pytest tests/unit/test_ai_router.py tests/unit/test_ai_service.py tests/unit/test_ai_offline.py tests/unit/test_ai_chat_completions.py `
            tests/integration/test_ai_commands.py tests/unit/test_redaction.py tests/unit/test_logs.py tests/integration/test_no_network.py -v @Pt --basetemp="$Run\pytest\privacy" --junitxml="$Reports\privacy.xml"
    }

    # ------------------------------------------------------------ 4-12. NOVA's real window driven like a person (one process per phase)
    $ChatHome = "$Homes\chat"
    Invoke-Probe 'V20' '4,5,7,9,10' 'chat' $ChatHome '1' 'Chat: default settings, scripted streaming, Stop, Retry, New chat, History, Delete all cancelled, closed mid-reply'
    Invoke-Probe 'V21' '6' 'crash' $ChatHome '1' 'Chat: the process ends abruptly while a reply streams'
    Invoke-Probe 'V22' '5,6,7' 'reopen' $ChatHome '1' 'After restarting NOVA: history kept, cut-off replies marked, Retry, Delete all confirmed'
    Invoke-Probe 'V23' '6,7' 'final' $ChatHome '1' 'After another restart: deleted history stays deleted'
    Invoke-Probe 'V24' '8,10,11' 'privacy' "$Homes\privacy" '1' 'local_only = true with Groq on and a fake key saved in the card: nothing sent; card controls'
    Invoke-Probe 'V25' '9' 'nokey' "$Homes\nokey" '1' 'Groq listed in config.toml without a key: NOVA explains, nothing sent'
    $i = 0
    foreach ($scale in @('1', '1.25', '1.5', '2')) {
        $i++
        Invoke-Probe "V26.$i" '4,12' 'scale' "$Homes\scale-$scale" $scale "Streaming and the Chat/Settings layout at $([int]([double]$scale * 100))% (screenshots in probe\)"
    }

    # ------------------------------------------------------------ 9. network seen by Windows (only the NOVA processes started here)
    Invoke-Step 'V30' '9' 'Network' "nova --run for $NetworkSeconds s with default settings: no external TCP, no UDP, at most one 127.0.0.1 pair; Ctrl+Break stops it (exit 0)" `
        "python helpers\network_check.py .venv\Scripts\python.exe homes\net-run $NetworkSeconds run" { & $Py -B "$Helpers\network_check.py" $Py "$Homes\net-run" $NetworkSeconds 'run' }
    Invoke-Step 'V31' '2,9' 'Network' "nova --gui for $NetworkSeconds s with default settings (window visible): same rules; Ctrl+Break closes it (exit 0)" `
        "python helpers\network_check.py .venv\Scripts\python.exe homes\net-gui $NetworkSeconds gui" { & $Py -B "$Helpers\network_check.py" $Py "$Homes\net-gui" $NetworkSeconds 'gui' }
    $env:NOVA_HOME = "$Homes\unused"

    # ------------------------------------------------------------ 10. keys and storage
    Invoke-Step 'V40' '10' 'Log redaction' "Fake keys through NOVA's real log handlers are masked in the log file" `
        "python helpers\log_redaction_check.py homes\redaction" { & $Py -B "$Helpers\log_redaction_check.py" "$Homes\redaction" }
    if ($SkipCredentialManager) {
        Add-Result 'V41' '10' 'Credential Manager' 'Real Windows Credential Manager round trip' 'not run (-SkipCredentialManager)' '' 'SKIPPED' 'skipped on request; Windows CI runs it on every push' '' 0
    } else {
        Invoke-Step 'V41' '10' 'Credential Manager' 'Real Windows Credential Manager: a throw-away entry test/nova-ci-<random> (dummy value) saved, read, deleted; local-machine persistence' `
            'uv run --no-sync pytest tests/integration/test_windows_credential_manager.py -m windows -v' {
            uv run --no-sync pytest tests/integration/test_windows_credential_manager.py -m windows -v @Pt --basetemp="$Run\pytest\credman" --junitxml="$Reports\credman.xml"
        } -Check { param($t) if ($t -notmatch '2 passed') { 'expected 2 passed' } }
    }
    $dbs = @("$CliHome\data\nova.db", "$ChatHome\data\nova.db", "$Homes\privacy\data\nova.db") | Where-Object { Test-Path $_ }
    Invoke-Step 'V42' '6,7' 'Database' 'Integrity of the isolated databases (CLI, chat after restarts and Delete all, privacy), opened read-only' "python helpers\db_integrity_check.py $($dbs -join ' ')" {
        & $Py -B "$Helpers\db_integrity_check.py" @dbs
    }

    # ------------------------------------------------------------ packaging (optional)
    if (-not $IncludePackaging) {
        Add-Result 'V19' '1' 'Packaging' 'Wheel contents and loading' 'not run (no -IncludePackaging)' '' 'SKIPPED' 'covered by Windows CI (tests/integration/test_packaging.py); skipped locally to avoid downloads' '' 0
    } else {
        Remove-Item Env:\UV_OFFLINE -ErrorAction SilentlyContinue
        Invoke-Step 'V19' '1' 'Packaging' 'Wheel builds; fonts, icons, licences present and load (may use pypi.org)' 'uv run --no-sync pytest tests/integration/test_packaging.py -v' {
            uv run --no-sync pytest tests/integration/test_packaging.py -v @Pt --basetemp="$Run\pytest\packaging" --junitxml="$Reports\packaging.xml"
        }
        $env:UV_OFFLINE = '1'
    }

    # ------------------------------------------------------------ 12. screenshots and CPU at every supported scale
    Invoke-Step 'V50' '12' 'Screenshots' 'Reference screenshots at 100% and 200% (real Windows platform, windows visible briefly)' `
        'QT_SCALE_FACTOR=1 and 2: uv run --no-sync python -m tests.gui.screenshots <run>\screenshots' {
        $env:QT_SCALE_FACTOR = '1'; uv run --no-sync python -m tests.gui.screenshots "$Run\screenshots"; $c1 = $LASTEXITCODE
        $env:QT_SCALE_FACTOR = '2'; uv run --no-sync python -m tests.gui.screenshots "$Run\screenshots"; $c2 = $LASTEXITCODE
        Remove-Item Env:\QT_SCALE_FACTOR -ErrorAction SilentlyContinue
        $n = @(Get-ChildItem "$Run\screenshots" -Filter *.png -ErrorAction SilentlyContinue).Count
        "exit codes: 100% = $c1, 200% = $c2; images: $n"
        $global:LASTEXITCODE = [int](($c1 -ne 0) -or ($c2 -ne 0) -or ($n -lt 2))
    }
    if ($SkipCpu) {
        Add-Result 'V51' '12' 'CPU' 'Idle CPU at 100/125/150/200 %' 'not run (-SkipCpu)' '' 'SKIPPED' 'skipped on request' '' 0
        Add-Result 'V52' '12' 'CPU' 'Idle CPU tests (orb, window, chat with 20 messages)' 'not run (-SkipCpu)' '' 'SKIPPED' 'skipped on request' '' 0
    } else {
        $cpuArgs = @('--json', "$Run\cpu-report.json")
        $cpuMode = 'gate'
        if (-not $CpuGate) { $cpuArgs += '--observational'; $cpuMode = 'observe' }
        Invoke-Step 'V51' '12' 'CPU' 'Idle CPU of the orb and the whole window at 100/125/150/200 % (median of 5 x 5 s)' `
            "uv run --no-sync python -m tests.gui.cpu_report $($cpuArgs -join ' ')" { uv run --no-sync python -m tests.gui.cpu_report @cpuArgs } -Mode $cpuMode
        Invoke-Step 'V52' '12' 'CPU' 'Idle CPU tests: orb, empty window and a 20-message conversation at 100 % and 200 % (the CI gate)' `
            'uv run --no-sync pytest -m cpu -v' {
            uv run --no-sync pytest -m cpu -v @Pt --basetemp="$Run\pytest\cpu" --junitxml="$Reports\cpu.xml"
        } -Mode $cpuMode
    }

    # ------------------------------------------------------------ L. live free-tier service (opt-in only)
    if ($LiveProviders) {
        $env:LIVE_AI_TESTS = '1'
        Remove-Item Env:\UV_OFFLINE -ErrorAction SilentlyContinue   # pytest itself is local; the live tests reach the services
        Invoke-Step 'V60' 'L' 'Live AI' 'Live free tier: each service whose key you saved gets at most two small requests (keys read from Credential Manager, read only)' `
            'LIVE_AI_TESTS=1 uv run --no-sync pytest tests/live -m live -v -rs' {
            uv run --no-sync pytest tests/live -m live -v -rs @Pt --basetemp="$Run\pytest\live" --junitxml="$Reports\live.xml"
        } -Check { param($t) if ($t -match '\d+ failed') { 'a live test failed' } }
        $env:UV_OFFLINE = '1'
        Remove-Item Env:\LIVE_AI_TESTS -ErrorAction SilentlyContinue
        if ($script:LastText -notmatch '\d+ passed') {
            $last = $Results[$Results.Count - 1]
            if ($last.Status -eq 'AUTOMATED PASS') { $last.Status = 'NOT VERIFIED'; $last.Detail = 'no free-tier key is saved (every live test skipped): live use is NOT VERIFIED'; Save-Results }
        }
    } else {
        Add-Result 'V60' 'L' 'Live AI' 'A real free-tier AI service answers (Groq, Gemini or OpenRouter)' 'not run (no -LiveProviders)' '' 'NOT VERIFIED' 'no real API key was used. Optional: save a free key (nova --set-key groq), then run this script with -LiveProviders. Never needs billing.' '' 0
    }

    # ------------------------------------------------------------ 10. the fake key and key-shaped text, everywhere this run wrote
    try { Stop-Transcript | Out-Null } catch { }   # closed, so the scan reads it too
    $env:NOVA_VERIFY_CANARY = $Canary
    # Key-shaped text is looked for in NOVA's own homes and in the CLI, probe, network and
    # helper step logs; not in pytest logs, whose test names hold fake key-shaped values.
    $patternRoots = @(Get-ChildItem -LiteralPath $Homes -Directory | ForEach-Object { $_.FullName })
    foreach ($id in @('V09a', 'V09b', 'V09c', 'V09d', 'V20', 'V21', 'V22', 'V23', 'V24', 'V25', 'V30', 'V31', 'V40', 'V42')) {
        if (Test-Path "$LogDir\$id.log") { $patternRoots += "$LogDir\$id.log" }
    }
    $patternRoots += @(Get-ChildItem "$LogDir\V26.*.log" -ErrorAction SilentlyContinue | ForEach-Object { $_.FullName })
    Invoke-Step 'V43' '10' 'Secrets' "The run's fake key is in no file (homes, databases, logs, probe output, transcript); no key-shaped text in NOVA's logs and outputs" `
        'python helpers\secret_scan.py <run> <homes and step logs>' { & $Py -B "$Helpers\secret_scan.py" $Run @patternRoots }
    Remove-Item Env:\NOVA_VERIFY_CANARY -ErrorAction SilentlyContinue
    Start-Transcript -Path "$Run\console-transcript-2.txt" | Out-Null

    # ------------------------------------------------------------ nothing else touched
    Invoke-Step 'V99' '1' 'Isolation' 'Git, %LOCALAPPDATA%\NOVA and NOVA''s Credential Manager entries unchanged; your running NOVA still running' 'git rev-parse/status; listings before vs after (names, sizes, times, ids only)' {
        $headAfter = (git rev-parse HEAD).Trim()
        $gitAfter = @(git status --porcelain=v1 --untracked-files=all 2>$null)
        $localAfter = @(Get-Snapshot $LocalNova)
        $manualAfter = @(Get-Snapshot 'C:\nova-verify' $OutRoot)
        $credAfter = @(Get-NovaCredentialNames)
        $novaAfter = @(Get-NovaProcesses)
        $bad = 0
        "HEAD before/after: $($script:Head) / $headAfter"; if ($headAfter -ne $script:Head) { $bad++ }
        $gd = @(Get-Diff $GitBefore $gitAfter)
        "git status changes: $($gd.Count)"; $gd | ForEach-Object { "    $_" }; if ($gd.Count) { $bad++ }
        $ld = @(Get-Diff $LocalBefore $localAfter)
        "%LOCALAPPDATA%\NOVA changes: $($ld.Count) ($($LocalBefore.Count) entries before)"; $ld | ForEach-Object { "    $_" }; if ($ld.Count) { $bad++ }
        $cd = @(Get-Diff $CredBefore $credAfter)
        "Credential Manager NOVA entries (names): $($CredBefore.Count) before, $($credAfter.Count) after, changes: $($cd.Count)"; $cd | ForEach-Object { "    $_" }; if ($cd.Count) { $bad++ }
        $gone = @($UserNova | Where-Object { $novaAfter -notcontains $_ })
        "your NOVA processes before: $($UserNova.Count); still running with the same start time: $($UserNova.Count - $gone.Count)"
        $gone | ForEach-Object { "    NO LONGER RUNNING: $_" }; if ($gone.Count) { $bad++ }
        $extra = @($novaAfter | Where-Object { $UserNova -notcontains $_ })
        "NOVA processes started during this run and still running: $($extra.Count) (listed only, never stopped)"
        $extra | ForEach-Object { "    LEFTOVER (stop it yourself in Task Manager if it is under auto-m4-m7): $_" }; if ($extra.Count) { $bad++ }
        $md = @(Get-Diff $ManualBefore $manualAfter)
        "C:\nova-verify (outside auto-m4-m7) changes: $($md.Count) - informational: a NOVA you run yourself writes its own log and window state there"
        $md | ForEach-Object { "    $_" }
        $global:LASTEXITCODE = [int]($bad -gt 0)
    }
}
catch {
    # Anything unexpected outside a step: recorded, never silently lost.
    Add-Result 'V98' '1' 'Script' 'Run aborted by an unexpected error' '-' '' 'BLOCKED' ("$($_.Exception.Message) at line $($_.InvocationInfo.ScriptLineNumber)") '' 0
}
finally {
    Pop-Location
    foreach ($n in $SavedEnv.Keys) { [Environment]::SetEnvironmentVariable($n, $SavedEnv[$n], 'Process') }
    foreach ($n in @(Get-ChildItem Env: | Where-Object { $_.Name -like 'NOVA_*' } | ForEach-Object { $_.Name })) {
        if (-not $SavedEnv.ContainsKey($n)) { Remove-Item "Env:\$n" -ErrorAction SilentlyContinue }
    }
    $Canary = $null

    # Manual, unsupported and not-verified items are listed, never executed or marked as passed.
    $monitors = -1; $build = 0   # -1 = could not tell: stays MANUAL REQUIRED
    try { Add-Type -AssemblyName System.Windows.Forms; $monitors = [System.Windows.Forms.Screen]::AllScreens.Count } catch { }
    try { $build = [int](Get-CimInstance Win32_OperatingSystem).BuildNumber } catch { }
    $oneMonitor = 'this PC has 1 monitor connected; connect a second one to check this'
    $checklist = 'docs\windows-manual-checklist.md'
    $manual = @(
        @('M-3.1', '3', "Narrator (Win+Ctrl+Enter): Chat page - message field, Send, Stop, Retry, New chat, History menu, the Delete all question; a finished reply is read once with who wrote it ($checklist 5 and 10.4)", ''),
        @('M-3.2', '3,11', "Narrator: Settings > AI services - each switch 'Use ...', the key field read as a password field, Save key / Remove key / Check key, status lines ($checklist 10.4)", ''),
        @('M-3.3', '3', "Keyboard only on the real desktop: Tab through every page, Enter sends, Space presses buttons, Esc closes the status drawer ($checklist 4)", ''),
        @('M-2.1', '2', 'Tray icon: click to hide and show, its menu, Quit from the tray', ''),
        @('M-2.2', '2', 'Size, position and maximised state kept after a real restart from the Start menu or console', ''),
        @('M-12.1', '12', 'Snap Layouts flyout on the maximise button', $(if ($build -and $build -lt 22000) { "Windows 10 (build $build) has no Snap Layouts" } else { '' })),
        @('M-12.2', '12', 'Drag to the screen edges / Win+Left and Win+Right', ''),
        @('M-12.3', '12', 'Second monitor: open and maximise NOVA there', $(if ($monitors -eq 1) { $oneMonitor } else { '' })),
        @('M-12.4', '12', 'Monitors with different scales: drag NOVA across', $(if ($monitors -eq 1) { $oneMonitor } else { '' })),
        @('M-12.5', '12', 'Change the Windows display scale while NOVA is open (each scale itself is automated in V10 and V26)', ''),
        @('M-12.6', '12', 'Task Manager: NOVA idle CPU with nothing else running (measured in V51/V52)', ''),
        @('M-12.7', '3,12', "Windows 'Animation effects' setting together with NOVA's Reduce motion", ''),
        @('M-9.1', '9', "Resource Monitor > Network on your own NOVA for a minute (the processes started here are watched in V30/V31) ($checklist 8.1)", '')
    )
    foreach ($m in $manual) {
        if ($m[3]) { Add-Result $m[0] $m[1] 'Unsupported here' $m[2] '-' '' 'UNSUPPORTED' $m[3] '' 0 }
        else { Add-Result $m[0] $m[1] 'Manual' $m[2] '-' '' 'MANUAL REQUIRED' 'needs a person; not executed by this script' '' 0 }
    }
    $live = 'needs a real free-tier key (no billing); without one this stays NOT VERIFIED. Offline behaviour is verified above.'
    Add-Result 'N-L.1' 'L,4' 'Real key' "A real free service streams a reply in NOVA's window, labelled with its name ($checklist 10.5-10.7)" '-' '' 'NOT VERIFIED' $live '' 0
    Add-Result 'N-L.2' 'L,11' 'Real key' "Save key with a real key in Settings > AI services, then Check key ($checklist 10.5-10.6)" '-' '' 'NOT VERIFIED' $live '' 0

    # Shareable copy with user and computer names replaced.
    $share = "$Run\share"
    New-Item -ItemType Directory -Force -Path $share | Out-Null
    try { Stop-Transcript | Out-Null } catch { }
    foreach ($f in @(Get-ChildItem -LiteralPath $Run -Recurse -File -ErrorAction SilentlyContinue |
            Where-Object { $_.Extension -in '.log', '.txt', '.md', '.csv', '.xml', '.json' -and -not $_.FullName.StartsWith($share) -and -not $_.FullName.StartsWith("$Run\pytest") -and -not $_.FullName.StartsWith("$Run\tmp") -and -not $_.FullName.StartsWith($Homes) })) {
        $rel = $f.FullName.Substring($Run.Length + 1)
        $dest = "$share\$rel"
        New-Item -ItemType Directory -Force -Path (Split-Path $dest) | Out-Null
        $t = [System.IO.File]::ReadAllText($f.FullName)
        foreach ($pair in @(@($env:USERNAME, '<user>'), @($env:COMPUTERNAME, '<pc>'))) {
            if ($pair[0] -and $pair[0].Length -ge 3) { $t = $t -replace ('(?i)(?<![A-Za-z0-9])' + [regex]::Escape($pair[0]) + '(?![A-Za-z0-9])'), $pair[1] }
        }
        [System.IO.File]::WriteAllText($dest, $t, $Utf8)
    }
    Save-Results
    $counts = @{}
    foreach ($s in $StatusOrder) { $counts[$s] = @($Results | Where-Object { $_.Status -eq $s }).Count }
    $script:FailCount = $counts['FAIL'] + $counts['BLOCKED']
    Write-Host ''
    Write-Host ('Done. ' + (($StatusOrder | ForEach-Object { "$_ $($counts[$_])" }) -join ', ')) -ForegroundColor Cyan
    if ($script:FailCount -gt 0) {
        Write-Host 'Not passed:' -ForegroundColor Red
        $Results | Where-Object { $_.Status -in 'FAIL', 'BLOCKED' } | ForEach-Object { Write-Host "  $($_.Id) $($_.Status): $($_.Test) - $($_.Detail)" -ForegroundColor Red }
    }
    Write-Host "Summary:   $Run\summary.md"
    Write-Host "Share:     $share   (user and computer names replaced; check before sending)"
}
if ($script:FailCount -gt 0) { exit 1 } else { exit 0 }
