# AI Agent Orchestrator — Environment Credentials Guide

This guide explains where and how to configure API credentials for the AI Agent Orchestrator.

**Primary Secrets File:**  
`C:\Users\heman\AI-Agent-Orchestrator\.env`

> **Security Note:**  
> The `.env` file is excluded from Git tracking via `.gitignore`. Never commit, share, or log your API keys.

---

## 1. Quick One-Command Setup

Run the setup script from any terminal:

```powershell
powershell -ExecutionPolicy Bypass -File C:\Users\heman\AI-Agent-Orchestrator\setup_env.ps1
```

The script will:
1. Ensure `.env` exists without overwriting any existing keys.
2. Check `.gitignore` and confirm `.env` is untracked by Git.
3. Print a real-time key location map showing line numbers and status.
4. Automatically open `C:\Users\heman\AI-Agent-Orchestrator\.env` in VS Code or Notepad.

---

## 2. Configured Providers & Key Map

The following credentials are wired directly to the orchestrator routes in `config.json`:

| Provider | Associated Route(s) | Environment Variable | Current Line | Required / Optional | Route Status |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **Groq** | `cline-groq-llama3` | `GROQ_API_KEY` | Line 8 | Optional (Fast Free Tier) | **Enabled** |
| **Google Gemini** | `cline-gemini-flash` | `GEMINI_API_KEY` | Line 12 | Optional (Generous Free Quota) | **Enabled** |
| **OpenRouter** | `cline-nemotron-ultra`<br>`cline-free-router`<br>`cline-ling-3.0-flash` | `OPENROUTER_API_KEY` | Line 16 | Optional (Free Models) | **Enabled** (`nemotron`, `free-router`)<br>Disabled (`ling`) |
| **Cohere** | `cline-cohere-direct` | `COHERE_API_KEY` | Line 20 | Optional (Trial / Free Tier) | **Enabled** |
| **Local Ollama** | `cline-ollama-vega`<br>`cline-ollama-qwen`<br>`cline-ollama-coder`<br>`ollama` text recovery | *None required* | N/A | N/A (Local `http://127.0.0.1:11434`) | **Enabled** |
| **GitHub Copilot** | `copilot` | *None required* | N/A | Uses VS Code Copilot CLI token | **Enabled** |

---

## 3. How to Paste Your API Keys

When editing `C:\Users\heman\AI-Agent-Orchestrator\.env`:

1. **`OPENROUTER_API_KEY`**: Paste your OpenRouter key (`sk-or-v1-...`) immediately after the `=` sign on line 2.
2. **`GROQ_API_KEY`**: Paste your Groq key (`gsk_...`) immediately after the `=` sign on line 5.
3. **`GEMINI_API_KEY`**: Paste your Google AI Studio key (`AIza...`) immediately after the `=` sign on line 8.
4. **`COHERE_API_KEY`**: Paste your Cohere key immediately after the `=` sign on line 11.

**Formatting Rules:**
- Do not put quotes (`"` or `'`) around the key.
- Do not leave spaces before or after the equals sign.
- Example:
  ```env
  GROQ_API_KEY=gsk_your_actual_key_here
  ```

---

## 4. Zero-Cost Fallback Cascade

The orchestrator enforces a **₹0 budget policy** (`zero_cost_only: true`). It will never incur paid usage. The execution chain prioritizes free cloud tiers and automatically fails over to local models:

```mermaid
flowchart TD
    Start["User Prompt in Continue"] --> OR["1. OpenRouter Free Tier\n(Nemotron / Free Router)"]
    OR -->|Fail or Quota Exhausted| Cloud["2. Direct Cloud Free Tier\n(Groq Llama 3.3 -> Gemini Flash -> Cohere)"]
    Cloud -->|Fail or Missing Key| Copilot["3. GitHub Copilot CLI\n(Included Free Allowance)"]
    Copilot -->|Fail| LocalOllama["4. Local Ollama Chain\n(Vega -> Qwen 2.5 3B -> Qwen Coder 3B)"]
    LocalOllama -->|Fail| Recovery["5. Direct Ollama Text Recovery"]
    Recovery --> Complete["Task Complete"]
```
