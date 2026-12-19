# ENGINEERING AUDIT & ARCHITECTURE SPECIFICATION
**AI-Agent-Orchestrator Master Engineering Audit**  
**Date:** 2026-11-03  
**Auditor:** Senior Systems & Agent Architecture Engineer (Antigravity Workbench)  
**Project Path:** `C:\Users\heman\AI-Agent-Orchestrator`  
**Target User Workspace:** `C:\Users\heman\AI-Agent-Workspace`  
**Evaluation Scratch Workspace:** `C:\Users\heman\AI-Agent-Eval-Scratch`  
**Protected Project (Unrelated):** `C:\CloudLab\mybot` (Access strictly prohibited & guarded)

---

## 1. System Architecture Overview

The **AI-Agent-Orchestrator** is an enterprise-grade, zero-cost-first coding agent orchestration runtime designed to integrate seamlessly with **Continue in VS Code** (the primary user-facing interface). The orchestrator ensures that development tasks execute under strict ₹0 budget guarantees, interactive one-time tool approvals, airtight workspace containment, and multi-tier automatic fallback.

```mermaid
flowchart TD
    subgraph UserInterface ["User-Facing IDE Interface"]
        Continue["Continue in VS Code\n(http://127.0.0.1:8765/v1)"]
        CLI["CLI / Terminal\n(orchestrator.py)"]
    end

    subgraph OrchestrationCore ["AI-Agent-Orchestrator Engine"]
        MCPServer["MCP Server\n(orchestrator_mcp_server.py)"]
        TargetResolver["Target & Destination Resolver\n(target_resolver.py)\n- Explicit path priority\n- Fail-closed directory validation\n- Protected repo guards"]
        PolicyGate["Central Zero-Cost Policy\n(provider_policy.py)\n- ₹0 strict catalogue\n- Shared quota tracking\n- Credential isolation"]
        Router["Dynamic Router & Lineup\n(orchestrator.py)\n- Priority 1: OpenRouter Free\n- Priority 2: Direct Free (Groq/Gemini/Cohere)\n- Priority 3: Copilot CLI\n- Priority 4: Local Ollama Coding Agents\n- Priority 5: Ollama Recovery Plan"]
        ACPClient["ACP Process Manager\n(ACPProcess in orchestrator.py)\n- Stdio JSON-RPC 2.0\n- Interactive one-time approval\n- Windows taskkill cleanup\n- 180s/900s Watchdog deadline"]
    end

    subgraph ExecutionBackends ["Execution Backends"]
        ClineRunner["Cline CLI Runner\n(v3.0.74, isolated env)\n- OpenRouter, Groq, Gemini,\n  Cohere, Cloudflare, NVIDIA"]
        OllamaCodingAgent["Native Local Ollama Coding Agent\n(ollama_coding_agent.py)\n- Loopback: 127.0.0.1:11434 only\n- OLLAMA_NO_CLOUD=1\n- Autonomous tool-calling loop\n- Atomic write & read-back verify"]
        OllamaRecovery["Local Ollama Text-Only Fallback\n(run_ollama_fallback)\n- Non-modifying recovery plan"]
    end

    Continue --> MCPServer
    CLI --> TargetResolver
    MCPServer --> TargetResolver
    TargetResolver --> PolicyGate
    PolicyGate --> Router
    Router --> ACPClient
    ACPClient -->|"Canonical Cloud Routes"| ClineRunner
    ACPClient -->|"canonical.provider == 'ollama'"| OllamaCodingAgent
    ACPClient -->|"All Agents Exhausted"| OllamaRecovery
```

---

## 2. Defects Discovered & Root Cause Analysis

### Defect 1: Cline CLI 3.0.74 ACP Mode Local Ollama Authentication Blocker
- **Symptom:** Running single-agent diagnostic with `cline-ollama-coder` and model `qwen2.5-coder-backup:3b` halted with:
  ```
  ACP initialized.
  Agent capabilities: loadSession true.
  Agent authentication is required.
  No login or fallback was started.
  ```
- **Root Cause Analysis:** Decompilation of the embedded Bun binary `cline.exe` (`node_modules/@cline/cli-windows-x64/bin/cline.exe`, v3.0.74) at bundle offset 100725800 revealed:
  ```javascript
  isSessionReady() {
      if (!this.authResult && !process.env.CLINE_API_KEY) {
          if (this.authResult = this.tryRestoreAuth(), !this.authResult)
              throw ve.authRequired(void 0, "Call authenticate before starting a session")
      }
  }
  ```
  `tryRestoreAuth()` only searches stored credentials for `cline`, `cline-pass`, and `openai-codex` (ChatGPT Subscription).
  For cloud providers (OpenRouter, Groq, Gemini, Cohere, Cloudflare, NVIDIA), the orchestrator legitimately sets `CLINE_API_KEY` to the provider's API key.
  For local Ollama, Ollama operates without an API key. Injecting fake API keys into `CLINE_API_KEY` violates orchestrator policy ("never inject fake credentials"). Because `CLINE_API_KEY` was correctly absent, Cline 3.0.74's ACP server unconditionally throws `authRequired`.
- **Conclusion:** Cline CLI 3.0.74 in ACP mode *fundamentally cannot execute local Ollama sessions without cloud authentication credentials*. A native local adapter is required for Ollama coding agent execution.

### Defect 2: CLI Project Argument Empty Value Handling & Silent Fallback
- **Symptom:** Running `python orchestrator.py --agent cline-ollama-coder --project "$smoke"` (where `$smoke` was unset in PowerShell) resulted in `chat_only` resolution and silent fallback to `effective_working_dir = C:\Users\heman\AI-Agent-Workspace`.
- **Root Cause Analysis:**
  1. In PowerShell, `"$smoke"` expanded to `""` (empty string).
  2. `target_resolver.py` evaluated `raw_workspace = payload.get("projectDir") or cli_project_dir`.
  3. When an empty string or non-existent path was provided, `cand.exists() and cand.is_dir()` evaluated to `False`.
  4. `target_resolver.py` swallowed the exception inside `except Exception: pass`, leaving `current_workspace = None`.
  5. In `CASE 4` (explanation/query/ask mode) or `CASE 7` (default fallback), it evaluated `effective_working_dir = current_workspace or configured_default`.
  6. This silently substituted `C:\Users\heman\AI-Agent-Workspace`, defying user intent.
- **Resolution:** `target_resolver.py` and `orchestrator.py` now track whether an explicit project directory was supplied. If supplied as empty string, whitespace, non-existent directory, blacklisted directory, or protected repository, execution **fails closed immediately** with `ValueError` / `OrchestratorError`. It never silently defaults to `AI-Agent-Workspace`.

### Defect 3: Absence of `C:\CloudLab\mybot` Guard in `resolve_project()`
- **Symptom:** While `target_resolver.py` had a substring check for `cloudlab\mybot`, `orchestrator.py:resolve_project()` only checked Windows system directories (`C:\Windows`, `System32`, `C:`).
- **Resolution:** Added explicit, canonical checks in `resolve_project()` to refuse `C:\CloudLab\mybot` and all descendant paths, as well as `is_blacklisted_directory(project)`.

### Defect 4: Single-Agent Diagnostic Workspace Protection Gap
- **Symptom:** A single-agent diagnostic test (`--agent <name>`) could run against `configured_default` (`AI-Agent-Workspace`) without warning if the user omitted `--project`.
- **Resolution:** Added a strict safeguard in `orchestrator.py`: if `--agent` is passed and resolves to `configured_default`, the orchestrator refuses to proceed unless the user explicitly passes `--confirm` or provides an explicit workspace destination via `--project` or `--project-dir`.

### Defect 5: Native Ollama ACP Dispatch Fall-Through & Command Resolution Defect in Orchestrator
- **Symptom:** During fallback chain testing or when attempting to execute local Ollama ACP coding agents, Ollama agents either triggered errors during Cline profile validation (`profile_dir` unbound) or had their client setup fall through and get overwritten by Cline's cloud setup. Additionally, in test harness environments, pre-attempt command resolution suppressed commands for non-Cline mock agents when `provider == "ollama"`.
- **Root Cause Analysis:**
  1. In `orchestrator.py` lines 4600–4685, the conditional block `if canonical.provider == "ollama":` created the native `ACPProcess` for `ollama_coding_agent.py`, but the subsequent Cline-specific setup (lines 4639–4684: `validate_isolated_profile`, `build_cline_isolated_env`, `resolve_command`, `verify_cline_launch_argv`, and `client = ACPProcess(cline_cmd, ...)`) was not enclosed in an `else:` branch. Consequently, execution fell through, attempted to validate an unassigned `profile_dir`, and overwrote the native Ollama client with Cline's ACPProcess.
  2. At line 4472, a pre-attempt guard `if provider == "ollama" or agent.get("type") == "cline_cli":` set `cmd = None`. While Cline agents resolve their final command inside the `type == "cline_cli"` branch (using `ollama_cmd` or `cline_cmd`), non-Cline agents (e.g. `type == "acp"` test mocks with `provider == "ollama"`) rely on `cmd` at line 4686. Setting `cmd = None` caused `TestACPProcess` to receive `cmd = None` and fail with `Missing --mock-mode in test client command`.
- **Resolution:**
  1. Refactored the `cline_cli` branch in `orchestrator.py` into two strictly exclusive branches: `if canonical.provider == "ollama":` (native Ollama ACP adapter) and `else:` (Cline cloud isolated environment, executable resolution, argv verification, and isolated ACPProcess).
  2. Bypassed `resolve_command(agent)` pre-attempt *only* for `agent.get("type") == "cline_cli"`, allowing all non-Cline agents with any provider (including Ollama test mocks) to resolve their command and launch properly. Both branches converge safely on the shared `ACPProcess` lifecycle.

---

## 3. Risk Assessment

| Risk Vector | Prior Likelihood | Severity | Mitigation Implemented |
| :--- | :--- | :--- | :--- |
| Accidental modification of `AI-Agent-Workspace` during smoke tests | Medium | High | Fail-closed explicit project validation + single-agent confirmation gate |
| Unauthorized access to `C:\CloudLab\mybot` | Low | Critical | Triple-layer path rejection (`target_resolver`, `resolve_project`, `workspace_guard`) |
| Unenforceable local coding execution (Cline auth blocker) | High (100% on Ollama) | High | Native `ollama_coding_agent.py` implementing full ACP stdio interface |
| Insecure file modifications / path traversal | Low | High | Bounded relative path validation, atomic temp files, read-back SHA256 verification |
| Unintended Cloud Inference / Billing | Low | Critical | `OLLAMA_NO_CLOUD=1` enforced; loopback IP check; central zero-cost policy gate |

---

## 4. Architectural Enhancements Summary

1. **Native Local Ollama Coding Agent (`ollama_coding_agent.py`):**
   - Implements full Agent Client Protocol (ACP) stdio JSON-RPC 2.0 interface.
   - Autonomous multi-turn coding loop using Ollama's native tool calling (`/api/chat`).
   - Four primary coding tools: `read_file`, `write_to_file`, `replace_file_content`, `list_directory`.
   - Every file modification requests interactive one-time approval (`session/request_permission`).
   - Atomic temporary file creation, `os.fsync()`, atomic replace, and read-back SHA256 verification.
   - Enforces `OLLAMA_NO_CLOUD=1` and `127.0.0.1:11434` strictly.

2. **Fail-Closed Workspace Containment:**
   - Empty or unset CLI/payload workspace flags immediately fail closed.
   - Non-existent directories fail closed instead of silently falling back.
   - Protection for `C:\CloudLab\mybot` enforced universally across all resolver functions.

3. **Orchestrator Transparent Routing:**
   - `orchestrator.py` dynamically routes `canonical.provider == "ollama"` to `ollama_coding_agent.py` over ACP without requiring changes to `config.json` or Cline cloud routes.
   - Preserves all timeout, watchdog, taskkill, and event recording logic in `ACPProcess`.

