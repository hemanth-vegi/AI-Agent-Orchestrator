# OPERATIONS GUIDE
**AI-Agent-Orchestrator Operational Manual & Runbook**  
**Project Path:** `C:\Users\heman\AI-Agent-Orchestrator`  

---

## 1. System Quick Start

### Starting the Local Proxy Server (For Continue in VS Code)
The Continue extension communicates with the orchestrator via the local OpenAI-compatible proxy:
```powershell
Set-Location -Path "C:\Users\heman\AI-Agent-Orchestrator"
python orchestrator_proxy.py
```
- Listens on: `http://127.0.0.1:8765/v1`
- Continue model configuration in `C:\Users\heman\.continue\config.yaml` points to this endpoint.

### Running a Task via CLI
To run an interactive task in the default workspace:
```powershell
python orchestrator.py --task "Implement binary search in algorithms.py"
```

To run a task targeting an explicit project workspace:
```powershell
python orchestrator.py --project-dir "C:\Users\heman\MyProject" --task "Add unit tests for auth module"
```
*(Note: `--project` and `--project-dir` are canonical aliases.)*

### Running in Clean UI Mode (VS Code Extension)
```powershell
python orchestrator.py --ui-mode --task "Explain how routing works"
```

---

## 2. Continue IDE Integration

### Configuration Verification
Inspect `C:\Users\heman\.continue\config.yaml`:
```yaml
models:
  - name: "⚡ Auto-Failover Orchestrator (10-Model Cascade)"
    provider: openai
    model: auto-failover-orchestrator
    apiBase: http://127.0.0.1:8765/v1
    apiKey: local-orchestrator
    roles:
      - chat
      - edit
      - apply

mcpServers:
  - name: orchestrator
    command: C:\Users\heman\AppData\Local\Programs\Python\Python311\python.exe
    args:
      - C:\Users\heman\AI-Agent-Orchestrator\orchestrator_mcp_server.py
```

### How Continue Invokes the Orchestrator
1. When chatting or editing in Continue, requests route to `http://127.0.0.1:8765/v1`.
2. Continue accesses tools via the MCP Server (`orchestrator_mcp_server.py`), providing:
   - `orchestrator_run_task`: Dispatches tasks to the orchestrator engine.
   - `orchestrator_get_status`: Queries run progress.
   - `orchestrator_get_output`: Retrieves sanitized agent responses.
   - `orchestrator_get_changed_files`: Lists verified modified files.
   - `orchestrator_cancel`: Cancels an active run.
   - `orchestrator_get_health`: Returns system diagnostic reports.

---

## 3. Provider Routing & Hierarchy

The orchestrator executes agents in strict zero-cost order:

```
[Intent Classifier] -> Sorts agents based on task complexity & type
        │
        ▼
1. Curated Free OpenRouter routes:
   - cline-nemotron-ultra (nvidia/nemotron-3-ultra-550b-a55b:free)
   - cline-free-router (openrouter/free)
        │ (on quota / rate limit)
        ▼
2. Approved Direct Free Providers:
   - cline-groq-llama3 (llama-3.3-70b-versatile)
   - cline-gemini-flash (gemini-flash-latest)
   - cline-cohere-direct (command-r)
   - cline-cloudflare-glm47-flash (@cf/zai-org/glm-4.7-flash)
        │ (on failure / exhaustion)
        ▼
3. GitHub Copilot CLI (acp mode; included allowance only)
        │ (on failure)
        ▼
4. Native Local Ollama Coding Agents:
   - cline-ollama-vega (vega:latest)
   - cline-ollama-qwen (qwen2.5:3b)
   - cline-ollama-coder (qwen2.5-coder-backup:3b)
        │ (if all coding agents fail)
        ▼
5. Local Ollama Text-Only Recovery:
   - run_ollama_fallback (non-modifying recovery plan; NEEDS_USER)
```

---

## 4. Local Ollama Operation & Verification

### Verifying Ollama Health
Ensure Ollama is running locally with cloud features disabled:
```powershell
$env:OLLAMA_NO_CLOUD = "1"
curl http://127.0.0.1:11434/api/tags
```

### Starting Ollama (If Offline)
```powershell
$env:OLLAMA_NO_CLOUD = "1"
ollama serve
```

### Approved Local Models
- `vega:latest`
- `qwen2.5:3b`
- `qwen2.5-coder-backup:3b` (verified distinct digest; supports tools and insert)

---

## 5. System Diagnostics & Preflight

### Read-Only Preflight Check
Does not send AI prompts or modify any project files:
```powershell
python orchestrator.py --check
```

### Complete System Diagnostics Report
Displays IDE host status, agent statuses, provider inventory, and timeline:
```powershell
python orchestrator.py --status
```

### Standalone Local Self-Test
Runs network-free self-test:
```powershell
python orchestrator.py --self-test
```

---

## 6. Safe Rollback Procedures

All modified files have timestamped backups stored under `backups/`:

### Master Repair Baseline (`backups/master-repair-20261103-204600/`)
```powershell
Copy-Item "backups\master-repair-20261103-204600\target_resolver.py" "target_resolver.py" -Force
Copy-Item "backups\master-repair-20261103-204600\test_ide_file_handling.py" "test_ide_file_handling.py" -Force
```

### Dispatch Fix Backups (`backups/dispatch-fix-20261103-214800/` & `214000`)
```powershell
Copy-Item "backups\dispatch-fix-20261103-214800\orchestrator.py" "orchestrator.py" -Force
Copy-Item "backups\dispatch-fix-20261103-214000\test_cline_env_isolation.py" "test_cline_env_isolation.py" -Force
```

---

## 7. Controlled Local Acceptance Testing (Eval Scratch)

Before running real coding tasks against active projects, verify the native local Ollama coding adapter using the dedicated evaluation scratch directory:

```powershell
# Step 1: Ensure Ollama is running with cloud access disabled
$env:OLLAMA_NO_CLOUD = "1"

# Step 2: Ensure the evaluation scratch directory is clean
New-Item -ItemType Directory -Path "C:\Users\heman\AI-Agent-Eval-Scratch" -Force | Out-Null
Get-ChildItem -Path "C:\Users\heman\AI-Agent-Eval-Scratch" | Remove-Item -Recurse -Force

# Step 3: Run single-agent coding test in the scratch directory
python orchestrator.py --agent cline-ollama-coder --project-dir "C:\Users\heman\AI-Agent-Eval-Scratch" --task "Create a hello.py file that prints 'Hello from Native Ollama ACP!'"
```
- Interactive one-time approval will prompt in the terminal for the file creation tool.
- Verified file changes will be reported with read-back SHA256 hashes.
- Target user workspace `C:\Users\heman\AI-Agent-Workspace` and protected repository `C:\CloudLab\mybot` remain 100% untouched.

