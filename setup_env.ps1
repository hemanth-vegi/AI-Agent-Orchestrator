<#
.SYNOPSIS
    Automated and Safe Environment Setup for AI Agent Orchestrator.
.DESCRIPTION
    - Resolves orchestrator root reliably.
    - Preserves existing credentials in .env.
    - Appends missing required provider variables safely.
    - Verifies Git ignore and tracking status.
    - Prints provider-to-line mapping without leaking secrets.
    - Opens .env in VS Code or Notepad.
#>

$ErrorActionPreference = "Stop"

# 1. Resolve Orchestrator Root reliably
$scriptDir = $PSScriptRoot
if (-not $scriptDir) {
    $scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
}
if (-not $scriptDir) {
    $scriptDir = (Get-Location).Path
}

$orchestratorDir = (Resolve-Path $scriptDir).Path
$envPath = Join-Path $orchestratorDir ".env"
$envExamplePath = Join-Path $orchestratorDir ".env.example"
$gitignorePath = Join-Path $orchestratorDir ".gitignore"

Write-Host "==========================================================" -ForegroundColor Cyan
Write-Host "   AI AGENT ORCHESTRATOR - SAFE ENVIRONMENT SETUP        " -ForegroundColor Cyan
Write-Host "==========================================================" -ForegroundColor Cyan
Write-Host "Orchestrator Root: $orchestratorDir" -ForegroundColor Gray
Write-Host "Target Env File  : $envPath" -ForegroundColor Gray

# Canonical key definitions
$canonicalKeys = @(
    @{
        Key = "OPENROUTER_API_KEY"
        Provider = "OpenRouter"
        Agent = "cline-nemotron-ultra, cline-free-router"
        Required = "Optional (Enables free OpenRouter routes)"
        Comment = "# OpenRouter credentials (Used by cline-nemotron-ultra, cline-free-router)"
    },
    @{
        Key = "GROQ_API_KEY"
        Provider = "Groq"
        Agent = "cline-groq-llama3"
        Required = "Optional (Enables fast Groq Llama 3.3 70B)"
        Comment = "# Groq credentials (Used by cline-groq-llama3)"
    },
    @{
        Key = "GEMINI_API_KEY"
        Provider = "Google Gemini"
        Agent = "cline-gemini-flash"
        Required = "Optional (Enables Google Gemini 1.5 Flash)"
        Comment = "# Google Gemini credentials (Used by cline-gemini-flash)"
    },
    @{
        Key = "COHERE_API_KEY"
        Provider = "Cohere"
        Agent = "cline-cohere-direct"
        Required = "Optional (Enables Cohere Command R)"
        Comment = "# Cohere credentials (Used by cline-cohere-direct)"
    }
)

# 2. Create from example if .env does not exist
if (-not (Test-Path $envPath)) {
    if (Test-Path $envExamplePath) {
        Copy-Item -Path $envExamplePath -Destination $envPath
        Write-Host "`n[+] Created .env from .env.example" -ForegroundColor Green
    } else {
        $initialContent = @()
        foreach ($item in $canonicalKeys) {
            $initialContent += $item.Comment
            $initialContent += "$($item.Key)="
            $initialContent += ""
        }
        Set-Content -Path $envPath -Value $initialContent -Encoding utf8
        Write-Host "`n[+] Created fresh .env template" -ForegroundColor Green
    }
} else {
    Write-Host "`n[i] Existing .env file found. Preserving all existing values..." -ForegroundColor Yellow
}

# 3 & 4. Parse existing .env, preserve existing values, and append missing variables
$rawLines = Get-Content -Path $envPath -Encoding utf8
$existingKeys = @{}
foreach ($line in $rawLines) {
    $trimmed = $line.Trim()
    if ($trimmed -and -not $trimmed.StartsWith("#") -and $trimmed.Contains("=")) {
        $parts = $trimmed.Split("=", 2)
        $k = $parts[0].Trim()
        $v = $parts[1].Trim().Trim('"').Trim("'")
        if ($k) {
            $existingKeys[$k] = $v
        }
    }
}

$missingKeys = @()
foreach ($item in $canonicalKeys) {
    if (-not $existingKeys.ContainsKey($item.Key)) {
        $missingKeys += $item
    }
}

if ($missingKeys.Count -gt 0) {
    Write-Host "[+] Appending $($missingKeys.Count) missing variable(s) to .env..." -ForegroundColor Green
    $appendLines = @()
    foreach ($m in $missingKeys) {
        $appendLines += ""
        $appendLines += $m.Comment
        $appendLines += "$($m.Key)="
    }
    Add-Content -Path $envPath -Value $appendLines -Encoding utf8
    $rawLines = Get-Content -Path $envPath -Encoding utf8
}

# 5 & 6. Verify Git Ignore
if (Test-Path $gitignorePath) {
    $gitignoreContent = Get-Content -Path $gitignorePath -Raw
    if ($gitignoreContent -notmatch "(?m)^\s*\.env\b") {
        Add-Content -Path $gitignorePath -Value "`n.env" -Encoding utf8
        Write-Host "[+] Added .env to .gitignore" -ForegroundColor Green
    } else {
        Write-Host "[OK] .env is properly ignored in .gitignore" -ForegroundColor Green
    }
}

# 7. Check if .env is already tracked by Git
try {
    $gitTracked = git -C $orchestratorDir ls-files --error-unmatch .env 2>$null
    if ($LASTEXITCODE -eq 0) {
        Write-Host "[WARNING] .env is currently TRACKED by Git! Run: git rm --cached .env" -ForegroundColor Red
    } else {
        Write-Host "[OK] .env is NOT tracked by Git." -ForegroundColor Green
    }
} catch {
    # Git command not available or not in a repo
}

# 8. Sync non-empty keys to Cline providers.json if accessible
try {
    $clineProvidersPath = "$HOME\.cline\data\settings\providers.json"
    if (Test-Path $clineProvidersPath) {
        $jsonRaw = [System.IO.File]::ReadAllText($clineProvidersPath, [System.Text.Encoding]::UTF8)
        $jsonContent = ConvertFrom-Json $jsonRaw
        $updated = $false
        if ($existingKeys["OPENROUTER_API_KEY"] -and $jsonContent.providers.openrouter) {
            $jsonContent.providers.openrouter.settings.apiKey = $existingKeys["OPENROUTER_API_KEY"]
            $updated = $true
        }
        if ($existingKeys["GROQ_API_KEY"] -and $jsonContent.providers.groq) {
            $jsonContent.providers.groq.settings.apiKey = $existingKeys["GROQ_API_KEY"]
            $updated = $true
        }
        if ($existingKeys["GEMINI_API_KEY"] -and $jsonContent.providers.gemini) {
            $jsonContent.providers.gemini.settings.apiKey = $existingKeys["GEMINI_API_KEY"]
            $updated = $true
        }
        if ($updated) {
            $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
            $newJson = $jsonContent | ConvertTo-Json -Depth 10
            [System.IO.File]::WriteAllText($clineProvidersPath, $newJson, $utf8NoBom)
            Write-Host "[OK] Synced available keys to Cline providers.json (UTF-8 No BOM)" -ForegroundColor Green
        }
    }
} catch {
    # Non-blocking sync
}

# 9 & 10. Map line numbers and print status table (NEVER printing actual key values)
$finalLines = Get-Content -Path $envPath -Encoding utf8
Write-Host "`nPROVIDER KEY LOCATION MAP (Line Numbers in $envPath):" -ForegroundColor Cyan
Write-Host ("-" * 80) -ForegroundColor Gray
Write-Host ("{0,-5} | {1,-24} | {2,-16} | {3,-12} | {4}" -f "LINE", "ENVIRONMENT VARIABLE", "PROVIDER", "STATUS", "ASSOCIATED AGENT")
Write-Host ("-" * 80) -ForegroundColor Gray

for ($i = 0; $i -lt $finalLines.Count; $i++) {
    $lineNum = $i + 1
    $l = $finalLines[$i].Trim()
    if ($l -and -not $l.StartsWith("#") -and $l.Contains("=")) {
        $keyName = $l.Split("=", 2)[0].Trim()
        $canonical = $canonicalKeys | Where-Object { $_.Key -eq $keyName }
        if ($canonical) {
            $val = $l.Split("=", 2)[1].Trim().Trim('"').Trim("'")
            $status = if ($val.Length -gt 0) { "[CONFIGURED]" } else { "[MISSING]" }
            $statusColor = if ($val.Length -gt 0) { "Green" } else { "Red" }
            
            Write-Host ("{0,-5} | {1,-24} | {2,-16} | " -f $lineNum, $keyName, $canonical.Provider) -NoNewline
            Write-Host ("{0,-12}" -f $status) -ForegroundColor $statusColor -NoNewline
            Write-Host (" | {0}" -f $canonical.Agent)
        }
    }
}
Write-Host ("-" * 80) -ForegroundColor Gray

Write-Host "`nHOW TO ADD OR UPDATE API KEYS:" -ForegroundColor Yellow
Write-Host "1. Locate the variable name on its reported line number above."
Write-Host "2. Paste your API key immediately after the '=' sign with no spaces or quotes."
Write-Host "3. Save the file (Ctrl+S)."
Write-Host "Example: GROQ_API_KEY=gsk_your_actual_key_here`n" -ForegroundColor Gray

# 11. Open in VS Code or Notepad
$codeCmd = Get-Command code -ErrorAction SilentlyContinue
if ($codeCmd) {
    Write-Host "Opening .env in VS Code..." -ForegroundColor Cyan
    & code -g "$($envPath):1"
} else {
    Write-Host "Opening .env in Notepad..." -ForegroundColor Cyan
    Start-Process "notepad.exe" $envPath
}

Write-Host "[SUCCESS] Setup complete. Your .env file is ready." -ForegroundColor Green
