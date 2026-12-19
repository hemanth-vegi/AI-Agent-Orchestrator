# verify_vega_stack.ps1 - One-command wiring gate for the Vega-IDE stack.
# Exits 0 only when EVERY check passes; exits 1 on any failure.
# Checks: (1) py_compile + core pytest, (2) extension compile + npm test + webview
# <script> parse, (3) SHA-256 parity of out/ + package.json vs BOTH installed
# targets, (4) /health, /v1/models, /v1/status (valid JSON, no STOPPED_BY_SAFETY_GUARD),
# (5) PASS/FAIL summary table.

$ErrorActionPreference = 'Continue'
$BackendRoot    = $PSScriptRoot
$ExtensionRoot  = Join-Path $BackendRoot 'orchestrator-chat-extension'
$Target1 = 'C:\CloudLab\Vega-IDE-Build\vscode-win32-x64\resources\app\extensions\orchestrator-chat'
$Target2 = Join-Path $HOME '.vega\extensions\orchestrator-chat'
$BaseUrl = 'http://127.0.0.1:8765'

$script:rows   = New-Object System.Collections.Generic.List[object]
$script:failed = $false

function Add-Result {
    param([string]$Name, [bool]$Ok, [string]$Detail)
    if (-not $Ok) { $script:failed = $true }
    $script:rows.Add([pscustomobject]@{ Check = $Name; Result = $(if ($Ok) { 'PASS' } else { 'FAIL' }); Detail = $Detail }) | Out-Null
}

function Invoke-Checked {
    # Run an executable, return $true iff exit code 0; keep output tail in Detail.
    param([string]$Name, [string]$WorkingDir, [scriptblock]$Command)
    $out = $null
    try {
        if ($WorkingDir) { Push-Location $WorkingDir }
        $out = & $Command 2>&1
    } catch {
        if ($WorkingDir) { Pop-Location }
        Add-Result -Name $Name -Ok $false -Detail ("EXCEPTION: " + $_.Exception.Message)
        return
    }
    if ($WorkingDir) { Pop-Location }
    $code = $LASTEXITCODE
    $tail = ($out | Select-Object -Last 4) -join ' | '
    Add-Result -Name $Name -Ok ($code -eq 0) -Detail ("exit=$code " + $tail)
}

Write-Host '=== [1/4] Python: py_compile all repo .py + core pytest ==='
# Compile via a small temp .py runner that resolves full paths itself
# (passing raw filenames on the command line fails when the cwd differs:
# "No such file or directory: 'math_demo.py'").
$pyScript = @'
import sys
from pathlib import Path
import py_compile

root = Path(sys.argv[1]).resolve()
skip = {".venv", "node_modules", "backups", "__pycache__", ".git", ".exvisit"}
files = [p for p in root.rglob("*.py") if not (set(p.parts) & skip)]
errors = []
for p in files:
    try:
        py_compile.compile(str(p), doraise=True)
    except py_compile.PyCompileError as exc:
        errors.append(str(exc).splitlines()[0])
if errors:
    print("PY_COMPILE FAILURES:")
    for e in errors[:5]:
        print(" ", e)
    sys.exit(2)
print("py_compile OK:", len(files), "files")
'@
$tmpPy = Join-Path $env:TEMP 'vega_gate_pycompile.py'
[System.IO.File]::WriteAllText($tmpPy, $pyScript)
Invoke-Checked -Name 'py_compile (all repo .py)' -WorkingDir $BackendRoot -Command { python $tmpPy $BackendRoot }
Invoke-Checked -Name 'core pytest (tests/ + workspace_guard + ide_file_handling + runtime routing + acp bridge)' -WorkingDir $BackendRoot -Command {
    python -m pytest -q tests/ test_workspace_guard.py test_ide_file_handling.py test_active_runtime_routing.py test_acp_provider_bridge.py }

Write-Host '=== [2/4] Extension: npm compile + test + webview <script> parse ==='
Invoke-Checked -Name 'npm test (tsc compile + node --test out/test)' -WorkingDir $ExtensionRoot -Command { npm test }
$parseScript = @'
const { createWebviewHtml } = require(process.argv[2] + '/out/src/webviewContent.js');
const html = createWebviewHtml('https://', 'gate-nonce');
const m = html.match(/<script nonce="[^"]+">([\s\S]*?)<\/script>/);
if (!m) { console.error('NO INLINE SCRIPT FOUND'); process.exit(2); }
try { new Function(m[1]); console.log('webview script parses OK'); }
catch (e) { console.error('SYNTAX ERROR: ' + e.message); process.exit(3); }
'@
$tmpJs = Join-Path $env:TEMP 'vega_gate_webview_parse.cjs'
[System.IO.File]::WriteAllText($tmpJs, $parseScript)
Invoke-Checked -Name 'webview <script> parses (new Function)' -WorkingDir $BackendRoot -Command { node $tmpJs $ExtensionRoot }

Write-Host '=== [3/4] Sync parity: out/ + package.json vs BOTH installed targets ==='
function Get-TreeHashes {
    param([string]$Root)
    $map = @{}
    if (-not (Test-Path (Join-Path $Root 'out'))) { return $map }
    Get-ChildItem -Path (Join-Path $Root 'out') -Recurse -File | ForEach-Object {
        $rel = $_.FullName.Substring((Join-Path $Root 'out').Length + 1)
        $map[$rel] = (Get-FileHash -Path $_.FullName -Algorithm SHA256).Hash
    }
    if (Test-Path (Join-Path $Root 'package.json')) {
        $map['package.json'] = (Get-FileHash -Path (Join-Path $Root 'package.json') -Algorithm SHA256).Hash
    }
    return $map
}
$srcHashes = Get-TreeHashes -Root $ExtensionRoot
foreach ($t in @(@{ P = $Target1; N = 'target1 Vega-IDE-Build (active vega.exe)' }, @{ P = $Target2; N = 'target2 ~/.vega/extensions' })) {
    if (-not (Test-Path $t.P)) {
        Add-Result -Name "hash parity $($t.N)" -Ok $false -Detail "MISSING TREE: $($t.P)"
        continue
    }
    $tHashes = Get-TreeHashes -Root $t.P
    $missing  = $srcHashes.Keys | Where-Object { -not $tHashes.ContainsKey($_) }
    $extra    = $tHashes.Keys | Where-Object { -not $srcHashes.ContainsKey($_) }
    $mismatch = $srcHashes.Keys | Where-Object { $tHashes.ContainsKey($_) -and $tHashes[$_] -ne $srcHashes[$_] }
    $ok = (-not $missing) -and (-not $extra) -and (-not $mismatch)
    $detail = "files=$($srcHashes.Count)" +
        $(if ($missing)  { "; missing: " + ($missing  | Select-Object -First 3) -join ', ' } else { '' }) +
        $(if ($extra)    { "; extra: "   + ($extra    | Select-Object -First 3) -join ', ' } else { '' }) +
        $(if ($mismatch) { "; differs: " + ($mismatch | Select-Object -First 3) -join ', ' } else { '' })
    Add-Result -Name "hash parity $($t.N)" -Ok $ok -Detail $detail
    $entryRel = 'out\src\extension.js'
    Add-Result -Name "entry point exists ($($t.N))" -Ok (Test-Path (Join-Path $t.P $entryRel)) -Detail $entryRel
}

Write-Host '=== [4/4] Proxy endpoints on http://127.0.0.1:8765 ==='
try {
    $h = Invoke-WebRequest -Uri "$BaseUrl/health" -UseBasicParsing -TimeoutSec 10
    Add-Result -Name 'GET /health -> 200' -Ok ($h.StatusCode -eq 200) -Detail ("status=" + $h.StatusCode)
} catch {
    Add-Result -Name 'GET /health -> 200' -Ok $false -Detail $_.Exception.Message
}
try {
    $m = Invoke-RestMethod -Uri "$BaseUrl/v1/models" -TimeoutSec 10
    $count = @($m.data).Count
    Add-Result -Name 'GET /v1/models valid JSON list' -Ok ($count -gt 0) -Detail ("models=" + $count)
} catch {
    Add-Result -Name 'GET /v1/models valid JSON list' -Ok $false -Detail $_.Exception.Message
}
try {
    $raw = (Invoke-WebRequest -Uri "$BaseUrl/v1/status" -UseBasicParsing -TimeoutSec 30).Content
    $bomHit = $raw -match 'STOPPED_BY_SAFETY_GUARD'
    $j = $raw | ConvertFrom-Json
    $st = [string]$j.status
    $ok = (-not $bomHit) -and ($st -match '^(?i)(IDLE|READY|OK)$')
    Add-Result -Name 'GET /v1/status valid JSON, IDLE/READY, no safety-guard stop' -Ok $ok -Detail ("status=$st raw_hit_guard=$bomHit")
} catch {
    Add-Result -Name 'GET /v1/status valid JSON, IDLE/READY, no safety-guard stop' -Ok $false -Detail $_.Exception.Message
}

Write-Host ''
Write-Host '================ VERIFY VEGA STACK: SUMMARY ================'
$script:rows | Format-Table -AutoSize | Out-String | ForEach-Object { Write-Host $_ }
if ($script:failed) {
    Write-Host 'RESULT: FAIL (one or more wiring checks failed)'
    exit 1
}
Write-Host 'RESULT: PASS (all wiring checks green)'
exit 0
