<#
.SYNOPSIS
  NOVA 2.0 M4 - every automatable Windows verification check, in one command.

.DESCRIPTION
  Runs lint, format, types, the test suite with coverage gates, run mode, real-window launch,
  native window and layouts, accessibility and contrast, CLI commands, database integrity,
  storage-failure handling, log redaction, a live network check of its own headless NOVA,
  screen-reader counterparts (announcements, names, states), the orb's states from the real
  backend, packaging (optional), screenshots and an idle-CPU report at 100/125/150/200 %.
  Each step's command, output, exit code, timestamps and status are written under
  C:\nova-verify\auto-m4\run-<timestamp>\.

  Statuses: PASS / FAIL (automated and judged), BLOCKED (could not run), SKIPPED (by
  option), OBSERVED (measured, not judged: CPU while other programs run), MANUAL REQUIRED
  (needs a person: Narrator speech, tray clicks, snapping, real scale changes) and
  UNSUPPORTED (this PC cannot do it, e.g. a second monitor that is not connected).
  Nothing that needs Narrator, a microphone or a Windows setting change is reported as PASS.

  Safety:
  - All NOVA data goes to isolated folders inside that run folder (NOVA_HOME is set per step;
    every pytest test also gets its own temporary NOVA_HOME). %LOCALAPPDATA%\NOVA and your
    manual-test data in C:\nova-verify are never opened or written; they are only listed
    (names, sizes, times) before and after, to prove they were not touched.
  - Your running NOVA is never inspected, signalled or stopped. The network check watches
    only the headless NOVA this script starts, and stops only that one.
  - No uv sync: every uv call uses --no-sync, so .venv and uv.lock are not changed.
    Tool caches (.ruff_cache, .pytest_cache, .coverage, __pycache__) are disabled or
    redirected into the run folder. Git is only read; nothing is committed or pushed.
  - The Windows Credential Manager test (marker "windows") is excluded: nothing is written
    to Credential Manager.
  - No network: uv runs with UV_OFFLINE=1 and its cache inside the run folder, Pyright's
    PyPI version check is off (PYRIGHT_PYTHON_IGNORE_WARNINGS=1), and packaging (which
    needs uv build) is skipped by default because Windows CI already covers it.
    -IncludePackaging turns it back on (it may then download uv_build from pypi.org).
  - No administrator rights needed. Written for Windows PowerShell 5.1 (also runs on 7).

  Real NOVA windows open for a few seconds during some steps. Do not type or click while
  the script runs.

.EXAMPLE
  cd C:\path\to\NOVA-2.0
  powershell -NoProfile -ExecutionPolicy Bypass -File scripts\verify-m4.ps1
#>
[CmdletBinding()]
param(
    [string]$Repo = '',
    [int]$NetworkSeconds = 60,
    [switch]$IncludePackaging,
    [switch]$SkipCpu,
    [switch]$CpuGate
)

$ErrorActionPreference = 'Continue'
if (-not $Repo) { $Repo = Split-Path -Parent $PSScriptRoot }   # the repository this script is in

$ExpectedBranch = 'm4-desktop-shell'
$OutRoot = 'C:\nova-verify\auto-m4'
$Stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
$Run = "$OutRoot\run-$Stamp"
$LogDir = "$Run\logs"
$Helpers = "$Run\helpers"
$Reports = "$Run\reports"
$Utf8 = New-Object System.Text.UTF8Encoding($false)
$Results = New-Object System.Collections.Generic.List[object]
$script:FailCount = 1

# Fail closed: every output path must be inside C:\nova-verify\auto-m4\run-<timestamp>.
if (-not $Run -or -not $Run.StartsWith('C:\nova-verify\auto-m4\run-')) { throw "refusing to write outside C:\nova-verify\auto-m4" }
foreach ($d in @($Run, $LogDir, $Helpers, $Reports, "$Run\tmp", "$Run\coverage", "$Run\pytest", "$Run\screenshots", "$Run\uv-cache")) {
    if (-not $d.StartsWith($Run)) { throw "refusing to create $d" }
    New-Item -ItemType Directory -Force -Path $d -ErrorAction Stop | Out-Null
}

function Add-Text([string]$Path, [string]$Text) { [System.IO.File]::AppendAllText($Path, $Text, $Utf8) }

function Save-Results {
    $Results | Export-Csv -Path "$Run\results.csv" -NoTypeInformation -Encoding UTF8
    $md = New-Object System.Text.StringBuilder
    [void]$md.AppendLine("# NOVA M4 automated Windows verification - run $Stamp")
    [void]$md.AppendLine('')
    [void]$md.AppendLine("Repository: $Repo  ")
    [void]$md.AppendLine("Output: $Run")
    [void]$md.AppendLine('')
    [void]$md.AppendLine('Statuses: PASS/FAIL = automated and judged; OBSERVED = measured, not judged; MANUAL REQUIRED = needs a person; UNSUPPORTED = not possible on this PC.')
    [void]$md.AppendLine('')
    [void]$md.AppendLine('| ID | Area | Test | Command | Exit | Status | Detail | Started | Seconds |')
    [void]$md.AppendLine('|---|---|---|---|---|---|---|---|---|')
    foreach ($r in $Results) {
        $cmd = ($r.Command -replace '\|', '\|')
        [void]$md.AppendLine("| $($r.Id) | $($r.Area) | $($r.Test) | ``$cmd`` | $($r.ExitCode) | **$($r.Status)** | $($r.Detail -replace '\|', '\|') | $($r.Started) | $($r.Seconds) |")
    }
    [System.IO.File]::WriteAllText("$Run\summary.md", $md.ToString(), $Utf8)
}

function Add-Result($Id, $Area, $Test, $Command, $ExitCode, $Status, $Detail, $Started, $Seconds) {
    $Results.Add([pscustomobject]@{
        Id = $Id; Area = $Area; Test = $Test; Command = $Command; ExitCode = $ExitCode
        Status = $Status; Detail = $Detail; Started = $Started; Seconds = $Seconds
        Log = "logs\$Id.log"
    })
    Save-Results
}

# Runs one step. $Run must leave $global:LASTEXITCODE set (native commands do this).
# $Check gets the step's output text and returns $null (pass) or a reason (fail).
function Invoke-Step {
    param(
        [string]$Id, [string]$Area, [string]$Title, [string]$Display, [scriptblock]$Body,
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
    $reason = $null
    if ($err) { $status = 'BLOCKED'; $reason = "could not run: $err" }
    elseif ($null -eq $code) { $status = 'BLOCKED'; $reason = 'no exit code was produced' }
    else {
        if ($code -ne 0) { $reason = "exit code $code" }
        elseif ($Check) { $reason = & $Check $text }
        if ($Mode -eq 'observe') {
            $status = 'OBSERVED (noisy)'
            if ($reason) { $reason = "measured; see the log ($reason). Other running programs make this noisy" }
            elseif ($text -match 'OVER TARGET') { $reason = 'measured: at least one median over 2 % (see the log); other running programs make this noisy' }
            else { $reason = 'measured: every median under 2 %; other running programs make this noisy' }
        } elseif ($reason) { $status = 'FAIL' } else { $status = 'PASS'; $reason = '' }
    }
    Add-Text $log ("----`r`nexit code: $code`r`nstatus:    $status $reason`r`nfinished:  " + (Get-Date).ToString('yyyy-MM-dd HH:mm:ss') + " ($seconds s)`r`n")
    $color = 'Green'; if ($status -eq 'FAIL') { $color = 'Red' } elseif ($status -ne 'PASS') { $color = 'Yellow' }
    Write-Host "--> $Id $status (exit $code) $reason" -ForegroundColor $color
    Add-Result $Id $Area $Title $Display $code $status $reason ($started.ToString('yyyy-MM-dd HH:mm:ss')) $seconds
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

# ---------------------------------------------------------------- helper scripts (Python)
$StorageHelper = @'
"""Storage failure handling: a write while another process holds the database lock."""
import subprocess
import sys
import time
from pathlib import Path

from nova.core.errors import NovaError
from nova.core.storage import Storage

home = Path(sys.argv[1])
db = home / "data" / "nova.db"
# The lock holder runs on the base interpreter (one process, no venv launcher), holds an
# exclusive lock and releases it when its stdin is closed (or after 60 s at the latest).
LOCK = (
    "import sqlite3,sys,threading,os; c=sqlite3.connect(sys.argv[1], isolation_level=None);"
    "c.execute('BEGIN EXCLUSIVE'); print('locked', flush=True);"
    "threading.Timer(60, lambda: os._exit(2)).start(); sys.stdin.read(); c.close(); os._exit(0)"
)
LOCK_PYTHON = getattr(sys, "_base_executable", None) or sys.executable
failures = []

storage = Storage.open(db, backups_dir=home / "data" / "backups")
print(f"opened isolated database: {db}")
storage.set_setting("ui:reduce_motion", "off")
print("baseline write: ok, ui:reduce_motion =", storage.get_setting("ui:reduce_motion"))

locker = subprocess.Popen(
    [LOCK_PYTHON, "-I", "-c", LOCK, str(db)],
    stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
)
print(f"lock holder: pid {locker.pid} ({LOCK_PYTHON})")
try:
    line = (locker.stdout.readline() if locker.stdout else "").strip()
    print("lock holder says:", line or "(no output)")
    if line != "locked":
        failures.append("could not take the lock")
    start = time.monotonic()
    try:
        storage.set_setting("ui:reduce_motion", "on")
        failures.append("the write succeeded while the database was locked")
        print("write while locked: SUCCEEDED (unexpected)")
    except NovaError as exc:
        print(f"write while locked: refused after {time.monotonic() - start:.1f}s -> {exc}")
    value = storage.get_setting("ui:reduce_motion")
    print("value after the refused write:", value)
    if value != "off":
        failures.append(f"previous value not kept (got {value!r})")
finally:
    if locker.stdin:
        locker.stdin.close()  # releases the lock
    try:
        print("lock holder exit code:", locker.wait(timeout=15))
    except subprocess.TimeoutExpired:
        locker.kill()  # our own child only (Popen handle)
        locker.wait()
        failures.append("lock holder did not exit; it was stopped")
print("lock released")

storage.set_setting("ui:reduce_motion", "on")
value = storage.get_setting("ui:reduce_motion")
print("write after release:", value)
if value != "on":
    failures.append("write after the lock was released failed")
integrity = storage.integrity_check()
print("integrity_check:", integrity)
if integrity != "ok":
    failures.append(f"integrity {integrity}")
storage.close()

print("RESULT:", "PASS" if not failures else "FAIL: " + "; ".join(failures))
sys.exit(0 if not failures else 1)
'@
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
"""Database integrity: open the isolated database read-only and run SQLite's own checks."""
import sqlite3
import sys
from pathlib import Path

db = Path(sys.argv[1])
if not db.exists():
    print("database not found:", db)
    sys.exit(1)
conn = sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)
results = {
    pragma: conn.execute(f"PRAGMA {pragma}").fetchone()[0]
    for pragma in ("integrity_check", "quick_check", "user_version", "journal_mode")
}
conn.close()
print("database:", db)
for name, value in results.items():
    print(f"{name}: {value}")
ok = results["integrity_check"] == "ok" and results["quick_check"] == "ok"
print("RESULT:", "PASS" if ok else "FAIL")
sys.exit(0 if ok else 1)
'@
$NetworkHelper = @'
"""Network check: start a headless NOVA (`python -m nova --run`) with an isolated NOVA_HOME,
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

venv_python, home, seconds = sys.argv[1], sys.argv[2], int(sys.argv[3])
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
# Stops each listed process only if its ID and start time still match the recording.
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
    [venv_python, "-m", "nova", "--run"],
    env=env,
    stdin=subprocess.DEVNULL,
    creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
)
print(f"started headless NOVA: pid {proc.pid} (own process group), NOVA_HOME={home}, watching {seconds}s")
seen = {}  # pid -> (name, start time): every process ever found in this tree
samples, external, udp_seen, listen, max_loopback, max_procs = 0, [], [], [], 0, 0
early_exit = None
code = None
try:
    time.sleep(3)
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
        for c in loop:
            print(f"    loopback: {c['local']} -> {c['remote']}:{c['rport']} {c['state']} pid {c['pid']}")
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
        proc.kill()  # the launcher we started (Popen handle), nothing else
        proc.wait()
        code = "did not stop within 30 s"
    print("headless NOVA exit code:", code)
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
[System.IO.File]::WriteAllText("$Helpers\storage_lock_check.py", $StorageHelper, $Utf8)
[System.IO.File]::WriteAllText("$Helpers\log_redaction_check.py", $LogHelper, $Utf8)
[System.IO.File]::WriteAllText("$Helpers\network_check.py", $NetworkHelper, $Utf8)
[System.IO.File]::WriteAllText("$Helpers\db_integrity_check.py", $DbHelper, $Utf8)

# ---------------------------------------------------------------- environment (restored at the end)
$EnvNames = @('TEMP', 'TMP', 'PYTHONDONTWRITEBYTECODE', 'COVERAGE_FILE', 'QT_SCALE_FACTOR', 'QT_QPA_PLATFORM', 'PYTHON_KEYRING_BACKEND',
              'UV_OFFLINE', 'UV_CACHE_DIR', 'UV_NO_SYNC', 'PYRIGHT_PYTHON_IGNORE_WARNINGS') +
    @(Get-ChildItem Env: | Where-Object { $_.Name -like 'NOVA_*' } | ForEach-Object { $_.Name })
$SavedEnv = @{}
foreach ($n in ($EnvNames | Select-Object -Unique)) { $SavedEnv[$n] = [Environment]::GetEnvironmentVariable($n, 'Process') }

$LocalNova = "$env:LOCALAPPDATA\NOVA"
$Transcript = "$Run\console-transcript.txt"
Start-Transcript -Path $Transcript | Out-Null
Push-Location -LiteralPath $Repo
try {
    foreach ($n in $SavedEnv.Keys) { if ($n -like 'NOVA_*') { Remove-Item "Env:\$n" -ErrorAction SilentlyContinue } }
    Remove-Item Env:\QT_SCALE_FACTOR, Env:\QT_QPA_PLATFORM, Env:\PYTHON_KEYRING_BACKEND -ErrorAction SilentlyContinue
    $env:TEMP = "$Run\tmp"; $env:TMP = "$Run\tmp"
    $env:PYTHONDONTWRITEBYTECODE = '1'
    $env:COVERAGE_FILE = "$Run\coverage\.coverage"
    $env:UV_OFFLINE = '1'                        # uv never uses the network
    $env:UV_CACHE_DIR = "$Run\uv-cache"           # uv writes nothing outside the run folder
    $env:PYRIGHT_PYTHON_IGNORE_WARNINGS = '1'    # no PyPI version check by Pyright
    $env:NOVA_REQUIRE_GUI = '1'   # as Windows CI: a skipped GUI test is a failure
    $env:NOVA_HOME = "$Run\home-unused"   # every step below sets its own

    $Py = Join-Path $Repo '.venv\Scripts\python.exe'
    $NovaExe = Join-Path $Repo '.venv\Scripts\nova.exe'

    # ------------------------------------------------------------ S00 prerequisites (read-only)
    $pre = @()
    if (-not (Test-Path (Join-Path $Repo 'pyproject.toml'))) { $pre += 'pyproject.toml not found: run from the NOVA-2.0 folder or pass -Repo' }
    if (-not (Test-Path $Py)) { $pre += '.venv\Scripts\python.exe missing (run uv sync once yourself; this script never syncs)' }
    if (-not (Test-Path $NovaExe)) { $pre += '.venv\Scripts\nova.exe missing' }
    if (-not (Get-Command uv -ErrorAction SilentlyContinue)) { $pre += 'uv not on PATH' }
    if (-not (Get-Command git -ErrorAction SilentlyContinue)) { $pre += 'git not on PATH' }
    $branch = ''; $head = ''
    if (-not $pre) {
        $branch = "$(git rev-parse --abbrev-ref HEAD 2>$null)".Trim()
        $head = "$(git rev-parse HEAD 2>$null)".Trim()
        if ($branch -ne $ExpectedBranch) { $pre += "branch is '$branch', expected '$ExpectedBranch'" }
    }
    $GitBefore = @(git status --porcelain=v1 --untracked-files=all 2>$null)
    $LocalBefore = @(Get-Snapshot $LocalNova)
    $ManualBefore = @(Get-Snapshot 'C:\nova-verify' 'C:\nova-verify\auto-m4')
    $UserNova = @(Get-NovaProcesses)   # your running NOVA: checked again at the end, never touched

    Invoke-Step 'S00' 'Setup' 'Environment and prerequisites (read-only)' 'git rev-parse; git status; tool versions; OS; running NOVA processes (listed only)' {
        "repository:   $Repo"
        "branch:       $branch"
        "HEAD:         $head"
        "git status:   $($GitBefore.Count) entries (porcelain)"
        $GitBefore | ForEach-Object { "    $_" }
        "PowerShell:   $($PSVersionTable.PSVersion)"
        $os = Get-CimInstance Win32_OperatingSystem
        "Windows:      $($os.Caption) $($os.Version) build $($os.BuildNumber)"
        Get-CimInstance Win32_VideoController | ForEach-Object { "display:      $($_.Name) $($_.CurrentHorizontalResolution)x$($_.CurrentVerticalResolution)" }
        if (Test-Path $Py) { "python:       $(& $Py --version 2>&1)" }
        if (Get-Command uv -ErrorAction SilentlyContinue) { "uv:           $(uv --version 2>&1)" }
        "NOVA processes already running (never touched; checked again in S22): $($UserNova.Count)"
        $UserNova | ForEach-Object { "    $_" }
        foreach ($p in $pre) { "PREREQUISITE MISSING: $p" }
        $global:LASTEXITCODE = [int]([bool]$pre)
    }
    if ($pre) {
        foreach ($id in 'S01','S02','S03','S04','S05','S06','S07','S08','S09','S10','S11','S12','S12b','S13','S14','S15','S16','S17','S18','S19','S20','S21','S22') {
            Add-Result $id '-' 'not run' '-' '' 'BLOCKED' ('prerequisites missing: ' + ($pre -join '; ')) '' 0
        }
        exit 1   # the finally block below still runs (restores the environment, writes the summary)
    }

    $Pt = @('-p', 'no:cacheprovider', '-o', 'junit_logging=all')

    # ------------------------------------------------------------ static checks
    Invoke-Step 'S01' 'Lint' 'Ruff lint' 'uv run --no-sync ruff check --no-cache .' { uv run --no-sync ruff check --no-cache . }
    Invoke-Step 'S02' 'Format' 'Ruff format check' 'uv run --no-sync ruff format --check --no-cache .' { uv run --no-sync ruff format --check --no-cache . }
    Invoke-Step 'S03' 'Types' 'Pyright (strict)' 'uv run --no-sync pyright' { uv run --no-sync pyright }

    # ------------------------------------------------------------ test suite and coverage
    Invoke-Step 'S04' 'Tests' 'Full suite with coverage (not cpu, not windows/Credential Manager; packaging runs in S19)' `
        'uv run --no-sync pytest -m "not cpu and not windows and not live" --ignore=tests/integration/test_packaging.py --cov --cov-report=term-missing' {
        uv run --no-sync pytest -m 'not cpu and not windows and not live' --ignore=tests/integration/test_packaging.py `
            --cov --cov-report=term-missing @Pt --basetemp="$Run\pytest\main" --junitxml="$Reports\main.xml"
    } -Check { param($t) if ($t -notmatch '\d+ passed') { 'no passed-test summary found' } elseif ($t -match '\d+ failed') { 'failures reported' } }
    Invoke-Step 'S05' 'Coverage' 'Coverage gate: core >= 85%' 'uv run --no-sync coverage report --include="*/nova/core/*" --fail-under=85' {
        uv run --no-sync coverage report --include='*/nova/core/*' --fail-under=85
    }
    Invoke-Step 'S06' 'Coverage' 'Coverage gate: overall >= 60%' 'uv run --no-sync coverage report --fail-under=60' {
        uv run --no-sync coverage report --fail-under=60
    }

    # ------------------------------------------------------------ run mode, GUI launch, window, layouts
    Invoke-Step 'S07' 'Shutdown' 'Run mode: Ctrl+C / Ctrl+Break, bounded exit, no data loss' 'uv run --no-sync pytest tests/integration/test_run_mode.py -v' {
        uv run --no-sync pytest tests/integration/test_run_mode.py -v @Pt --basetemp="$Run\pytest\run-mode" --junitxml="$Reports\run-mode.xml"
    }
    Invoke-Step 'S08' 'GUI launch' 'Real nova --gui window opens and stops cleanly (window visible briefly)' 'uv run --no-sync pytest tests/gui/test_launch.py -v -rA' {
        uv run --no-sync pytest tests/gui/test_launch.py -v -rA @Pt --basetemp="$Run\pytest\gui" --junitxml="$Reports\gui.xml"
    }
    Invoke-Step 'S09' 'Window/layout' 'Native window (min/max/restore, min size, off-screen, title bar) and layouts at 100-200% (windows visible briefly)' `
        'uv run --no-sync pytest tests/gui/test_native_window.py tests/gui/test_layout_sizes.py -v -rA' {
        uv run --no-sync pytest tests/gui/test_native_window.py tests/gui/test_layout_sizes.py -v -rA @Pt --basetemp="$Run\pytest\native" --junitxml="$Reports\native.xml"
    }
    Invoke-Step 'S10' 'Accessibility' 'Accessibility metadata: tab order, names, announcements, focus rings, WCAG AA contrast (offscreen)' `
        'uv run --no-sync pytest tests/gui/test_accessibility.py tests/gui/test_contrast.py -v' {
        uv run --no-sync pytest tests/gui/test_accessibility.py tests/gui/test_contrast.py -v @Pt --basetemp="$Run\pytest\a11y" --junitxml="$Reports\a11y.xml"
    }
    Invoke-Step 'S11' 'Secrets/network' 'Redaction, logging and no-network tests' `
        'uv run --no-sync pytest tests/unit/test_redaction.py tests/unit/test_logs.py tests/integration/test_no_network.py -v' {
        uv run --no-sync pytest tests/unit/test_redaction.py tests/unit/test_logs.py tests/integration/test_no_network.py -v @Pt --basetemp="$Run\pytest\secrets" --junitxml="$Reports\secrets.xml"
    }
    Invoke-Step 'S12' 'Storage/settings' 'Storage and Settings persistence tests' `
        'uv run --no-sync pytest tests/unit/test_storage.py tests/runtime/test_ui_preferences.py tests/runtime/test_ui_backend.py tests/gui/test_settings.py -v' {
        uv run --no-sync pytest tests/unit/test_storage.py tests/runtime/test_ui_preferences.py tests/runtime/test_ui_backend.py tests/gui/test_settings.py -v @Pt --basetemp="$Run\pytest\storage" --junitxml="$Reports\storage.xml"
    }

    Invoke-Step 'S12b' 'Manual counterparts' 'Screen-reader layer (notice once, page names, microphone, Saved, read-only config, no secrets) and orb states from the real backend' `
        'uv run --no-sync pytest tests/gui/test_screen_reader.py tests/gui/test_uia_tree.py tests/gui/test_orb_real_status.py tests/gui/test_cpu_report.py -v' {
        uv run --no-sync pytest tests/gui/test_screen_reader.py tests/gui/test_uia_tree.py tests/gui/test_orb_real_status.py tests/gui/test_cpu_report.py -v @Pt --basetemp="$Run\pytest\counterparts" --junitxml="$Reports\counterparts.xml"
    }

    # ------------------------------------------------------------ CLI on an isolated NOVA_HOME
    $CliHome = "$Run\home-cli"
    $env:NOVA_HOME = $CliHome
    Invoke-Step 'S13a' 'CLI' 'nova --version' ".venv\Scripts\nova.exe --version  (NOVA_HOME=$CliHome)" { & $NovaExe --version }
    Invoke-Step 'S13b' 'CLI' 'nova --help' ".venv\Scripts\nova.exe --help" { & $NovaExe --help } -Check { param($t) if ($t -notmatch '--diagnose' -or $t -notmatch '--gui' -or $t -notmatch '--run') { 'help does not list --diagnose, --run and --gui' } }
    Invoke-Step 'S13c' 'CLI' 'nova (one-shot start and clean stop)' ".venv\Scripts\nova.exe  (NOVA_HOME=$CliHome)" { & $NovaExe }
    Invoke-Step 'S13d' 'CLI' 'nova --diagnose (all OK on Windows)' ".venv\Scripts\nova.exe --diagnose  (NOVA_HOME=$CliHome)" { & $NovaExe --diagnose } `
        -Check { param($t) if ($t -notmatch 'Overall: OK') { "'Overall: OK' not found" } elseif ($t -notmatch 'integrity\s+ok') { 'storage integrity line is not ok' } }

    # ------------------------------------------------------------ database integrity (isolated DB, read-only)
    Invoke-Step 'S14' 'Database' 'Integrity of the isolated CLI database (read-only open)' "python helpers\db_integrity_check.py $CliHome\data\nova.db" {
        & $Py -B "$Helpers\db_integrity_check.py" "$CliHome\data\nova.db"
    }

    # ------------------------------------------------------------ storage failure, log redaction, live network
    Invoke-Step 'S15' 'Storage failure' 'Write refused while another process locks the database; previous value kept; recovers; integrity ok' `
        "python helpers\storage_lock_check.py $Run\home-storage" { & $Py -B "$Helpers\storage_lock_check.py" "$Run\home-storage" }
    Invoke-Step 'S16' 'Log redaction' "Fake secrets through NOVA's real log handlers are masked in the log file" `
        "python helpers\log_redaction_check.py $Run\home-redaction" { & $Py -B "$Helpers\log_redaction_check.py" "$Run\home-redaction" }
    Invoke-Step 'S17' 'Network' "Live check: headless NOVA (own process tree only) for $NetworkSeconds s: no external TCP, no UDP, at most one 127.0.0.1 pair; Ctrl+Break stops it with exit 0" `
        "python helpers\network_check.py .venv\Scripts\python.exe $Run\home-network $NetworkSeconds" { & $Py -B "$Helpers\network_check.py" $Py "$Run\home-network" $NetworkSeconds }
    $env:NOVA_HOME = "$Run\home-unused"

    Invoke-Step 'S18' 'Secrets' "Scan of NOVA's logs and the CLI/helper outputs for secret-like text" 'Select-String over home-*\logs\*.log and logs\S13a..S17.log' {
        $patterns = @('sk-[A-Za-z0-9_-]{16,}', 'Bearer\s+(?!\[REDACTED)[A-Za-z0-9._-]{12,}', '(?i)(api[_-]?key|token|password)\s*[=:]\s*(?!\[REDACTED)[^\s\[''"]{8,}', 'NOVA-CANARY-[0-9a-f]{8,}', 'FAKE(token|key|pass)[0-9a-f]{6,}')
        # NOVA's own log files plus the CLI and helper step logs. Pytest step logs are not
        # scanned: their test names deliberately contain fake secrets, and those tests
        # check their own redaction.
        $stepLogs = @('S13a', 'S13b', 'S13c', 'S13d', 'S14', 'S15', 'S16', 'S17') | ForEach-Object { "$LogDir\$_.log" }
        $files = @(Get-ChildItem -LiteralPath "$Run\home-cli", "$Run\home-storage", "$Run\home-redaction", "$Run\home-network" -Recurse -File -ErrorAction SilentlyContinue |
            Where-Object { $_.Extension -eq '.log' }) + @($stepLogs | Where-Object { Test-Path $_ } | ForEach-Object { Get-Item $_ })
        "files scanned: $($files.Count)"
        $hits = @($files | Select-String -Pattern $patterns)
        foreach ($h in $hits) { "MATCH: $($h.Path):$($h.LineNumber): $($h.Line)" }
        "matches: $($hits.Count)"
        $global:LASTEXITCODE = [int]($hits.Count -gt 0)
    }

    # ------------------------------------------------------------ packaging
    if (-not $IncludePackaging) {
        Add-Result 'S19' 'Packaging' 'Wheel contents and loading' 'not run (no -IncludePackaging)' '' 'SKIPPED' 'covered by Windows CI run 49324962231 (tests/integration/test_packaging.py passed); skipped locally to avoid downloads' '' 0
    } else {
        Remove-Item Env:\UV_OFFLINE -ErrorAction SilentlyContinue   # uv build may need pypi.org
        Invoke-Step 'S19' 'Packaging' 'Wheel builds; fonts, 21 icons, licences present and load from an unpacked copy (may use pypi.org)' `
            'uv run --no-sync pytest tests/integration/test_packaging.py -v' {
            uv run --no-sync pytest tests/integration/test_packaging.py -v @Pt --basetemp="$Run\pytest\packaging" --junitxml="$Reports\packaging.xml"
        }
        $env:UV_OFFLINE = '1'
    }

    # ------------------------------------------------------------ reference screenshots
    Invoke-Step 'S20' 'Screenshots' 'Reference screenshots at 100% and 200% (real Windows platform, windows visible briefly)' `
        'QT_SCALE_FACTOR=1 and 2: uv run --no-sync python -m tests.gui.screenshots <run>\screenshots' {
        $env:QT_SCALE_FACTOR = '1'; uv run --no-sync python -m tests.gui.screenshots "$Run\screenshots"; $c1 = $LASTEXITCODE
        $env:QT_SCALE_FACTOR = '2'; uv run --no-sync python -m tests.gui.screenshots "$Run\screenshots"; $c2 = $LASTEXITCODE
        Remove-Item Env:\QT_SCALE_FACTOR -ErrorAction SilentlyContinue
        $n = @(Get-ChildItem "$Run\screenshots" -Filter *.png -ErrorAction SilentlyContinue).Count
        "exit codes: 100% = $c1, 200% = $c2; images: $n"
        $global:LASTEXITCODE = [int](($c1 -ne 0) -or ($c2 -ne 0) -or ($n -lt 28))
    }

    # ------------------------------------------------------------ CPU at every supported scale
    if ($SkipCpu) {
        Add-Result 'S21' 'CPU' 'Idle CPU at 100/125/150/200 %' 'not run (-SkipCpu)' '' 'SKIPPED' 'skipped on request' '' 0
    } else {
        $cpuArgs = @('--json', "$Run\cpu-report.json")
        $cpuMode = 'gate'
        if (-not $CpuGate) { $cpuArgs += '--observational'; $cpuMode = 'observe' }
        Invoke-Step 'S21' 'CPU' 'Idle CPU of the orb and the whole window at 100/125/150/200 % (median of 5 x 5 s; offscreen rendering)' `
            "uv run --no-sync python -m tests.gui.cpu_report $($cpuArgs -join ' ')" {
            uv run --no-sync python -m tests.gui.cpu_report @cpuArgs
        } -Mode $cpuMode
    }

    # ------------------------------------------------------------ nothing else touched
    Invoke-Step 'S22' 'Isolation' 'Git and %LOCALAPPDATA%\NOVA unchanged; your running NOVA still running' 'git rev-parse/status; file listings and NOVA process list before vs after (names, sizes, times, ids only)' {
        $headAfter = (git rev-parse HEAD).Trim()
        $gitAfter = @(git status --porcelain=v1 --untracked-files=all 2>$null)
        $localAfter = @(Get-Snapshot $LocalNova)
        $manualAfter = @(Get-Snapshot 'C:\nova-verify' 'C:\nova-verify\auto-m4')
        $novaAfter = @(Get-NovaProcesses)
        $bad = 0
        "HEAD before/after: $head / $headAfter"; if ($headAfter -ne $head) { $bad++ }
        $gd = @(Get-Diff $GitBefore $gitAfter)
        "git status changes: $($gd.Count)"; $gd | ForEach-Object { "    $_" }; if ($gd.Count) { $bad++ }
        $ld = @(Get-Diff $LocalBefore $localAfter)
        "%LOCALAPPDATA%\NOVA changes: $($ld.Count) ($($LocalBefore.Count) entries before)"; $ld | ForEach-Object { "    $_" }; if ($ld.Count) { $bad++ }
        $gone = @($UserNova | Where-Object { $novaAfter -notcontains $_ })
        "your NOVA processes before: $($UserNova.Count); still running with the same start time: $($UserNova.Count - $gone.Count)"
        $gone | ForEach-Object { "    NO LONGER RUNNING: $_" }; if ($gone.Count) { $bad++ }
        $extra = @($novaAfter | Where-Object { $UserNova -notcontains $_ })
        "NOVA processes started during this run and still running: $($extra.Count) (listed only, never stopped)"
        $extra | ForEach-Object { "    LEFTOVER (stop it yourself in Task Manager if it is under auto-m4): $_" }; if ($extra.Count) { $bad++ }
        $md = @(Get-Diff $ManualBefore $manualAfter)
        "C:\nova-verify (outside auto-m4) changes: $($md.Count) - informational: your running NOVA writes its own log and window state there"
        $md | ForEach-Object { "    $_" }
        $global:LASTEXITCODE = [int]($bad -gt 0)
    }
}
catch {
    # Anything unexpected outside a step: recorded, never silently lost.
    Add-Result 'S99' 'Script' 'Run aborted by an unexpected error' '-' '' 'BLOCKED' ("$($_.Exception.Message) at line $($_.InvocationInfo.ScriptLineNumber)") '' 0
}
finally {
    Pop-Location
    foreach ($n in $SavedEnv.Keys) { [Environment]::SetEnvironmentVariable($n, $SavedEnv[$n], 'Process') }
    foreach ($n in @(Get-ChildItem Env: | Where-Object { $_.Name -like 'NOVA_*' } | ForEach-Object { $_.Name })) {
        if (-not $SavedEnv.ContainsKey($n)) { Remove-Item "Env:\$n" -ErrorAction SilentlyContinue }
    }

    # Manual and unsupported items are listed, never executed or marked as passed.
    $monitors = -1; $build = 0   # -1 = could not tell: stays MANUAL REQUIRED
    try { Add-Type -AssemblyName System.Windows.Forms; $monitors = [System.Windows.Forms.Screen]::AllScreens.Count } catch { }
    try { $build = [int](Get-CimInstance Win32_OperatingSystem).BuildNumber } catch { }
    $oneMonitor = "this PC has 1 monitor connected; connect a second one to check this"
    $manual = @(
        @('M-2.4', 'Snap Layouts flyout on the maximise button', $(if ($build -and $build -lt 22000) { "Windows 10 (build $build) has no Snap Layouts" } else { '' })),
        @('M-2.5', 'Drag to the screen edges / Win+Left and Win+Right', ''),
        @('M-2.6', 'Size, position and maximised state kept after a real restart (logic automated in S04)', ''),
        @('M-2.7', 'Second monitor: reopen and maximise there', $(if ($monitors -eq 1) { $oneMonitor } else { '' })),
        @('M-2.8', 'Monitors with different scales: drag NOVA across', $(if ($monitors -eq 1) { $oneMonitor } else { '' })),
        @('M-2.9', 'Monitor disconnected: NOVA opens on the remaining one (automated part in S09)', $(if ($monitors -eq 1) { $oneMonitor } else { '' })),
        @('M-3.1', 'Change the Windows display scale while NOVA is open', ''),
        @('M-3.3', 'Small screen work area, maximised (layout automated in S09)', ''),
        @('M-4.x', 'Real keyboard use on Windows (focus order, shortcuts and keys automated in S10)', ''),
        @('M-5.x', 'What Narrator actually says, and when (what it is given is automated in S12b)', ''),
        @('M-5.3b', "Windows' microphone-in-use indicator never appears (no microphone code: automated in S12b)", ''),
        @('M-6.1..6.3', "Windows 'Animation effects' setting with NOVA's Reduce motion (NOVA side automated in S04)", ''),
        @('M-6.4', 'Orb states watched live on the desktop (driven by the real backend in S12b)', ''),
        @('M-6.5', 'Task Manager idle CPU with nothing else running (S21 measures NOVA offscreen)', ''),
        @('M-7.1..7.3', 'Tray: click to hide and show, its menu, the tray switch', ''),
        @('M-8.2', 'Network and Privacy text read in the window (content automated in S04)', ''),
        @('M-8.4', 'Final screenshots of your own session (reference images in S20)', ''),
        @('M-8.5', 'Fake-secret Credential Manager test (excluded here: writes to Credential Manager)', '')
    )
    foreach ($m in $manual) {
        if ($m[2]) { Add-Result $m[0] 'Unsupported here' $m[1] '-' '' 'UNSUPPORTED' $m[2] '' 0 }
        else { Add-Result $m[0] 'Manual' $m[1] '-' '' 'MANUAL REQUIRED' 'needs a person; not executed by this script' '' 0 }
    }

    # Shareable copy with user and computer names replaced.
    $share = "$Run\share"
    New-Item -ItemType Directory -Force -Path $share | Out-Null
    try { Stop-Transcript | Out-Null } catch { }
    foreach ($f in @(Get-ChildItem -LiteralPath $Run -Recurse -File -ErrorAction SilentlyContinue |
            Where-Object { $_.Extension -in '.log', '.txt', '.md', '.csv', '.xml' -and -not $_.FullName.StartsWith($share) -and -not $_.FullName.StartsWith("$Run\pytest") -and -not $_.FullName.StartsWith("$Run\tmp") })) {
        $rel = $f.FullName.Substring($Run.Length + 1)
        $dest = "$share\$rel"
        New-Item -ItemType Directory -Force -Path (Split-Path $dest) | Out-Null
        $t = [System.IO.File]::ReadAllText($f.FullName)
        foreach ($pair in @(@($env:USERNAME, '<user>'), @($env:COMPUTERNAME, '<pc>'))) {
            if ($pair[0] -and $pair[0].Length -ge 3) { $t = $t -replace ('(?i)(?<![A-Za-z0-9])' + [regex]::Escape($pair[0]) + '(?![A-Za-z0-9])'), $pair[1] }
        }
        [System.IO.File]::WriteAllText($dest, $t, $Utf8)
    }
    $pass = @($Results | Where-Object { $_.Status -eq 'PASS' }).Count
    $fail = @($Results | Where-Object { $_.Status -eq 'FAIL' }).Count
    $blocked = @($Results | Where-Object { $_.Status -eq 'BLOCKED' }).Count
    $observed = @($Results | Where-Object { $_.Status -like 'OBSERVED*' }).Count
    $manualCount = @($Results | Where-Object { $_.Status -eq 'MANUAL REQUIRED' }).Count
    $skipped = @($Results | Where-Object { $_.Status -eq 'SKIPPED' }).Count
    $unsupported = @($Results | Where-Object { $_.Status -eq 'UNSUPPORTED' }).Count
    $script:FailCount = $fail + $blocked
    Write-Host ''
    Write-Host "Done. PASS $pass, FAIL $fail, BLOCKED $blocked, SKIPPED $skipped, OBSERVED $observed, MANUAL REQUIRED $manualCount, UNSUPPORTED $unsupported" -ForegroundColor Cyan
    Write-Host "Summary:   $Run\summary.md"
    Write-Host "Share:     $share   (user and computer names replaced; check before sending)"
}
if ($script:FailCount -gt 0) { exit 1 } else { exit 0 }
