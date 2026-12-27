# AI Agent Orchestrator

[![CI](https://github.com/hemanth/AI-Agent-Orchestrator/actions/workflows/ci.yml/badge.svg)](https://github.com/hemanth/AI-Agent-Orchestrator/actions/workflows/ci.yml)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Docker Ready](https://img.shields.io/badge/docker-ready-2496ED.svg?logo=docker&logoColor=white)](Dockerfile)
[![Code Style: Ruff](https://img.shields.io/badge/code%20style-ruff-000000.svg)](https://github.com/astral-sh/ruff)

> **Autonomous Multi-Brain Failover Proxy, Circuit Breaker & Safety Guard System for VS Code & Continue Coding Agents.**

---

## 🎯 Overview

Modern AI coding agents (Continue, Cline, Copilot) frequently run into common developer pain points:
- **Rate-limit gridlock:** Hitting HTTP `429 Too Many Requests` mid-task stalls developer momentum.
- **Midstream context & token exhaustion:** Agents truncate code generation when token limits are reached.
- **Rogue terminal commands:** Agents inadvertently running dangerous commands (`git reset --hard`, `git clean -f`, `rm -rf`, `pip install --force-reinstall`).
- **Workspace escapes:** Agents reading or modifying sensitive files outside the project root (`.ssh/id_rsa`, `.env`, certificates).
- **Accidental paid cloud charges:** Unchecked routing falling back to metered cloud APIs.

**AI-Agent-Orchestrator** solves these problems by providing an intelligent, local OpenAI-compatible proxy layer (port `8765`) between your IDE coding agent and LLM inference providers. It automatically cascades requests across verified zero-cost cloud providers and local offline models in **0ms**, while strictly enforcing workspace boundaries and terminal command safety.

---

## 🏗️ Architecture

```mermaid
flowchart TD
    IDE["💻 VS Code / Continue IDE Agent"]
    
    subgraph Proxy ["🛡️ AI-Agent-Orchestrator (Port 8765)"]
        direction TB
        Endpoint["OpenAI-Compatible HTTP Server<br/>(/v1/chat/completions, /v1/models, /health)"]
        Safety["🛡️ Safety Guard<br/>Blocks destructive shell commands (rm -rf, git reset)"]
        Workspace["📁 Workspace Guard<br/>Enforces workspace boundary & blocks .env / .ssh"]
        Circuit["⚡ Smart Quota Circuit Breaker<br/>HTTP 429 tracking & fast in-memory skip (&lt;1ms)"]
        Router["🔀 Multi-Brain Cascade Router<br/>Strict zero-cost policy enforcement"]
    end
    
    subgraph Providers ["🌐 Multi-Brain Inference Providers"]
        CloudFree["☁️ Cloud Zero-Cost Providers<br/>(OpenRouter, Groq, Gemini, Cloudflare, Cohere)"]
        LocalOllama["🖥️ Local Offline Ollama<br/>(Qwen 2.5 Coder 3B / Vega)"]
    end

    IDE -->|OpenAI SSE Stream / POST| Endpoint
    Endpoint --> Safety
    Safety --> Workspace
    Workspace --> Circuit
    Circuit --> Router
    Router -->|Primary Request| CloudFree
    CloudFree -.->|HTTP 429 / Timeout / 500| Circuit
    Circuit -->|Fast Failover Cascade| LocalOllama
    LocalOllama -->|Progressive SSE Stream| IDE
```

---

## ✨ Key Capabilities

### ⚡ 1. Smart Quota Circuit Breaker & 0ms Fast Skip
- When a cloud provider returns HTTP `429 Rate Limit Exceeded`, `502/503`, or connection timeout, the circuit breaker instantly marks the provider into cooldown (>= 180s).
- Subsequent requests check provider health in-memory in **< 1ms**, skipping depleted models without wasting time on dead network calls.
- Cooldown state persists across sessions in `logs/cooldown_state.json`.

### 🔄 2. Midstream Token Depletion Relay
- If an agent runs out of output tokens or disconnects mid-generation, the orchestrator seamlessly captures partial output and feeds it to the next candidate model in the cascade with a continuation prompt, preventing truncated code blocks.

### 🛡️ 3. Command Safety Guardrails (`safety_guard.py`)
- **Instantly Blocked:** High-risk, irreversible shell commands (`git reset --hard`, `git clean -f`, `rm -rf`, `rmdir /s /q`, `format`, `diskpart`, `Drop database`, `pip install --force-reinstall`).
- **Whitelisted & Auto-Approved:** Safe inspection commands (`git status`, `git diff`, `git log`, `python ...`, `pytest`, `ls`, `dir`).
- **Interactive Confirmation (`ASK`):** Unrecognized commands prompt the user for interactive approval rather than running blindly.

### 📁 4. Workspace Boundary Enforcement (`workspace_guard.py`)
- Prevents path traversal attacks (`..\`, `../../etc/passwd`).
- Blocks access to sensitive files and credentials (`.env*`, `.ssh/`, `.aws/`, `.kube/`, `*.pem`, `*.key`).
- Prevents tampering with protected repository roots or system directories.

### 💰 5. Strict Zero-Cost Policy Enforcement (`provider_policy.py`)
- Fails closed: only explicitly approved zero-cost provider/model pairs are eligible for inference.
- Eliminates surprise billing by never auto-discovering or invoking metered cloud models.

### 🖥️ 6. Offline Local Model Immunity
- Local Ollama models (`qwen2.5-coder-backup:3b`, `vega:latest`, `qwen2.5:3b`) are permanently immune from quota cooldowns, ensuring a 100% reliable local fallback when internet access is lost.

### 🧪 7. Post-Edit Test Runs (`project_tests.py`)
After an agent edits code, the project's own tests run in a temporary copy that includes the edits still waiting for
review. Your files are not changed.
- **Command:** `.venv\Scripts\python.exe -m pytest` when that environment has pytest, otherwise `pytest`; `npm test` for Node projects.
- **Permission:** runs on its own under Auto-Approve Safe and asks once under Ask Before Edits.
- **On failure:** the last 40 lines go back to the same model for one repair attempt, then to one other agent, and then the failure is shown to you. Tests that already failed before the edit are not blamed on it, unless they run the code that was edited.
- **Left out of the copy:** `.env` files. Variables that look like keys or tokens are removed from the test environment.
- **Settings:** `post_edit_tests.enabled` and `post_edit_tests.timeout_seconds` (45) in `config.json`, or `ORCHESTRATOR_POST_EDIT_TESTS=0`.

### 🤝 8. GitHub Copilot Fallback
Copilot runs after the free cloud routes, or first when you pick it.
- **Free credits only:** the balance is read with `gh` before use. Copilot is skipped when the credits are used up, the balance cannot be read, or the account allows paid overage.
- **Review mode:** Copilot works in a temporary copy without shell access, and its edits wait for your review.

### 🏭 9. Specialist Pipeline for Multi-File Edits (`specialist_pipeline.py`)
In Review Mode, a request that names two or more files, or asks for a multi-file change, is split over several models.
- **Scout** reads the relevant files into a brief of at most 3,000 tokens, without a model when the files are named.
- **Architect** returns a checked JSON plan of up to 8 files inside the workspace.
- **Editor** changes one file per call and stages it for your review at once.
- **Verifier** checks that every planned file is there and parses, runs the project's tests, and allows one repair per file. A repair goes to another model than the one that wrote the file (Gemini, Cohere, Groq, then Copilot), with the failing lines and what the code returns.
- **One-file plans** take the same steps. When a test file causes a failure, the Verifier may correct that test file, once, without removing checks.
- **Standard path instead:** Ask, Plan, requests that name only one file, a chosen agent, runs outside Review Mode, and requests without a valid plan. There, an agent that only describes an edit counts as failed (`NO_EDITS_PRODUCED`), and the next agent takes over. Local Ollama models never take part in multi-file requests.
- **Settings:** `specialist_pipeline` in `config.json`. Turn it off with `enabled: false`, `--no-specialist-pipeline`, `ORCHESTRATOR_SPECIALIST_PIPELINE=0`, or "without the specialist pipeline" in the request.

---

## 🚀 Quickstart Guide

### Option A: Local Python Setup

1. **Clone and enter repository:**
   ```bash
   git clone https://github.com/hemanth/AI-Agent-Orchestrator.git
   cd AI-Agent-Orchestrator
   ```

2. **Set up virtual environment (Python 3.10+):**
   ```bash
   python -m venv .venv
   # Windows:
   .venv\Scripts\activate
   # Linux / macOS:
   source .venv/bin/activate
   ```

3. **Install dependencies:**
   ```bash
   pip install -r requirements.txt
   ```

4. **Configure environment variables:**
   ```bash
   cp .env.example .env
   # Edit .env and supply your API keys (all optional)
   ```

5. **Start the orchestrator proxy:**
   ```bash
   python orchestrator_proxy.py
   ```
   The proxy starts on `http://127.0.0.1:8765/v1`.

---

### Option B: Docker & Docker Compose

Run the orchestrator proxy in a secure, non-root isolated container:

```bash
# Using Docker Compose
docker compose up -d

# Check health
curl http://localhost:8765/health
```

Or build and run manually with Docker:
```bash
docker build -t ai-agent-orchestrator:latest .
docker run -d -p 8765:8765 --env-file .env --name orchestrator ai-agent-orchestrator:latest
```

---

## 🔌 IDE Integration (VS Code / Continue)

Add the Orchestrator as a custom model in your `~/.continue/config.json`:

```json
{
  "models": [
    {
      "title": "Auto-Failover Orchestrator",
      "provider": "openai",
      "model": "auto-failover-orchestrator",
      "apiBase": "http://127.0.0.1:8765/v1",
      "apiKey": "local-orchestrator"
    },
    {
      "title": "Local Fast (Ollama)",
      "provider": "openai",
      "model": "local-fast",
      "apiBase": "http://127.0.0.1:8765/v1",
      "apiKey": "local-orchestrator"
    }
  ]
}
```

---

## ⚙️ Configuration Reference

All configuration is managed via environment variables (or `.env` file):

| Variable | Default | Description |
| :--- | :--- | :--- |
| `HOST` | `127.0.0.1` | Proxy bind host (`0.0.0.0` for Docker) |
| `PORT` | `8765` | Proxy HTTP port |
| `OPENROUTER_API_KEY` | *(empty)* | Key for OpenRouter (`openrouter/free`, `nemotron`) |
| `GROQ_API_KEY` | *(empty)* | Key for Groq (`openai/gpt-oss-120b`) |
| `GEMINI_API_KEY` | *(empty)* | Key for Google Gemini (`gemini-flash-latest`) |
| `COHERE_API_KEY` | *(empty)* | Key for Cohere (`command-r`) |
| `CLOUDFLARE_API_TOKEN` | *(empty)* | Token for Cloudflare Workers AI |
| `CLOUDFLARE_ACCOUNT_ID`| *(empty)* | Account ID for Cloudflare Workers AI |
| `NVIDIA_API_KEY` | *(empty)* | Key for NVIDIA NIM evaluation models |
| `ORCHESTRATOR_AUTO_APPROVE` | `0` | Set to `1` to auto-approve non-destructive commands |
| `ORCHESTRATOR_PROTECTED_REPOS`| *(empty)*| Semicolon-delimited paths to protected repositories |

---

## 🧪 Testing & Verification

The test suite is 100% hermetic and runs offline without external dependencies or live keys:

```bash
# Run unit & integration test suite
pytest tests/ -v

# Run linting check
ruff check .

# Validate Python bytecode compilation
python -m compileall -q -x "(backups|\.venv|venv)" .
```

### Test Suite Structure

- `tests/test_safety_guard.py`: Validates command safety rules, regex blocklists, safe command whitelists, auto-approval overrides, and unattended sentinels.
- `tests/test_workspace_guard.py`: Validates path traversal boundaries, sensitive credential shields (`.env`, `.ssh`), and external destination locks.
- `tests/test_proxy_failover.py`: Validates circuit breaker cooldowns, sub-millisecond fast-skips, local Ollama immunity, loopback `/health` and `/v1/models` HTTP endpoints, SSE streaming format, and zero-cost policy enforcement.

---

## 🔒 Security & Privacy

1. **Non-Root Container:** Dockerfile provisions and runs as a dedicated non-root `orchestrator` user (UID `10001`).
2. **Zero Hardcoded Secrets:** Enforced via strict `.gitignore` and `.dockerignore`.
3. **No Unsanctioned Outbound Traffic:** The orchestrator never pings analytics, telemetry, or unapproved paid endpoints.
4. **Local Data Persistence:** State and logs remain strictly on local disk (`state/` and `logs/`).

---

## 📄 License

This project is licensed under the MIT License — see the [LICENSE](LICENSE) file for details.
