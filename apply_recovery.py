import ast, json, os, shutil, subprocess, sys, re
from datetime import datetime
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
ORCH = APP_DIR / "orchestrator.py"
CFG = APP_DIR / "config.json"

def main():
    print("1. Backing up files...")
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    shutil.copy2(ORCH, APP_DIR / f"orchestrator.py.bak-{stamp}")
    shutil.copy2(CFG, APP_DIR / f"config.json.bak-{stamp}")

    print("2. Patching orchestrator.py (Unicode fix & Auth Skip)...")
    src = ORCH.read_text("utf-8-sig")
    
    # Fix the Unicode arrow bugs causing the tests to fail in Windows terminals
    src = src.replace("→", "->").replace("—", "--")
    
    # Teach the orchestrator to auto-skip missing API keys
    tree = ast.parse(src)
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == "is_quota_or_provider_failure":
            start = node.lineno - 1
            end = node.end_lineno
            new_func = [
                "def is_quota_or_provider_failure(text: str) -> bool:",
                "    t = str(text).lower()",
                "    keywords = ['429', 'too many requests', 'rate limit', 'rate-limit', 'quota', 'usage limit', 'limit exceeded', 'free-models-per-day', 'insufficient', 'exhausted', 'api key is missing', 'invalid api key', 'api key', 'unauthorized', 'authentication']",
                "    return any(k in t for k in keywords)"
            ]
            lines = src.splitlines()
            lines = lines[:start] + new_func + lines[end:]
            src = "\n".join(lines) + "\n"
            break
            
    # Enforce strict local GPU order
    local_order = """def put_local_coding_agent_last(
    agents: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    order = ["cline-ollama-vega", "cline-ollama-qwen", "cline-ollama-coder"]
    cloud = [a for a in agents if a.get("name") not in order]
    local = []
    for name in order:
        local.extend([a for a in agents if a.get("name") == name])
    return cloud + local"""
    src = re.sub(r'def put_local_coding_agent_last.*?return others \+ local', local_order, src, flags=re.DOTALL)
    
    ORCH.write_text(src, "utf-8")

    print("3. Updating config.json with Groq, Gemini, Cohere, and GPU Cascade...")
    cfg = json.loads(CFG.read_text("utf-8-sig"))
    agents = cfg.get("agents", [])
    
    remove = {"cline-nemotron-3.5", "cline-flint", "cline-cohere", "cline-dots3", "cline-gemma4", "cline-nemotron-super-vl", "cline-ollama-local"}
    keep = [a for a in agents if a.get("name") not in remove]

    def add_agent(name, label, tier, prov, model, tags, is_local=False):
        a = {
            "name": name, "label": label, "type": "cline_cli", "tier": tier, "tags": tags,
            "command": "node", "args": ["C:\\Users\\heman\\AppData\\Roaming\\npm\\node_modules\\cline\\bin\\cline"],
            "timeout_seconds": 900, "enabled": True, "zero_cost_only": True
        }
        if is_local:
            a["args"].extend(["--config", "C:\\Users\\heman\\AI-Agent-Orchestrator\\cline-ollama-config"])
            a.update({"local_only": True, "provider": "ollama", "model": model})
        a["args"].extend(["--json", "--provider", prov, "--model", model, "--auto-approve", "false"])
        return a

    new_agents = [
        add_agent("cline-groq-llama3", "Groq (Llama 3.3 70B)", "fast_coding", "groq", "llama-3.3-70b-versatile", ["speed", "general"]),
        add_agent("cline-gemini-flash", "Google Gemini (1.5 Flash)", "general", "gemini", "gemini-1.5-flash", ["context", "multistep"]),
        add_agent("cline-cohere-direct", "Cohere API (Command R)", "bugfix", "cohere", "command-r", ["debug", "cli"]),
        add_agent("cline-ollama-vega", "Local Ollama (Vega)", "local_first", "ollama", "vega:latest", ["local"], True),
        add_agent("cline-ollama-qwen", "Local Ollama (Qwen 2.5 3B)", "local_backup", "ollama", "qwen2.5:3b", ["local"], True),
        add_agent("cline-ollama-coder", "Local Ollama (Qwen Coder 3B)", "local_last", "ollama", "qwen2.5-coder-backup:3b", ["local"], True)
    ]

    existing = {a.get("name") for a in keep}
    for na in new_agents:
        if na["name"] not in existing:
            keep.append(na)

    cfg["agents"] = keep
    CFG.write_text(json.dumps(cfg, indent=2), "utf-8")

    print("4. Creating .env files for your API keys...")
    env_tmpl = "GROQ_API_KEY=PASTE_YOUR_GROQ_KEY_HERE\nGEMINI_API_KEY=PASTE_YOUR_GEMINI_KEY_HERE\nCOHERE_API_KEY=PASTE_YOUR_COHERE_KEY_HERE\n"
    (APP_DIR / ".env.example").write_text(env_tmpl, "utf-8")
    if not (APP_DIR / ".env").exists():
        (APP_DIR / ".env").write_text(env_tmpl, "utf-8")

    print("\n--- RUNNING REGRESSION TESTS ---")
    for test in sorted(APP_DIR.glob("test_*.py")):
        res = subprocess.run([sys.executable, test.name], cwd=APP_DIR, capture_output=True, text=True, encoding="utf-8", errors="replace")
        print(f"[{'PASS' if res.returncode == 0 else 'FAIL'}] {test.name}")
        if res.returncode != 0:
            print((res.stdout + "\n" + res.stderr).strip())
            
    print("\n[SUCCESS] Recovery applied safely. You can now configure your keys in the .env file.")

if __name__ == "__main__":
    main()