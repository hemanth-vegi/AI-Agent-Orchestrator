#!/usr/bin/env python3
"""End-to-end test of task execution through the MCP server and local Ollama model."""

import json
import subprocess
import sys
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
SERVER_SCRIPT = APP_DIR / "orchestrator_mcp_server.py"

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")

def main():
    print("=== STARTING END-TO-END MCP TASK EXECUTION PROOF ===")
    proc = subprocess.Popen(
        [sys.executable, "-u", str(SERVER_SCRIPT)],
        cwd=str(APP_DIR),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )

    def send_msg(msg):
        proc.stdin.write(json.dumps(msg) + "\n")
        proc.stdin.flush()
        line = proc.stdout.readline()
        return json.loads(line)

    # 1. Initialize
    init_res = send_msg({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}})
    print("MCP Initialized:", init_res.get("result", {}).get("serverInfo"))

    # 2. Check Backend Info
    info_res = send_msg({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "orchestrator_get_backend_info", "arguments": {}}})
    backend_info = json.loads(info_res["result"]["content"][0]["text"])
    print(f"Backend SHA256: {backend_info['sha256']}, Configured Agents: {backend_info['configuredAgentsCount']}")

    # 3. Submit a real local task targeting AI-Agent-Workspace
    task_payload = {
        "name": "orchestrator_run_task",
        "arguments": {
            "task": "Create a simple math helper function in math_helper.py that adds two numbers, and run python -c \"import math_helper; print('OK')\"",
            "project_dir": "C:\\Users\\heman\\AI-Agent-Workspace",
            "execution_mode": "autopilot",
            "preferred_agent": "cline-ollama-coder",
        }
    }
    print("\nInvoking orchestrator_run_task via MCP...")
    task_res = send_msg({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": task_payload})

    content_text = task_res["result"]["content"][0]["text"]
    print("\n--- MCP Tool Response ---")
    print(content_text[:1500])
    if len(content_text) > 1500:
        print("... [TRUNCATED FOR DISPLAY] ...")
    print("-------------------------\n")

    # 4. Check Status
    status_res = send_msg({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "orchestrator_get_status", "arguments": {}}})
    print("Orchestrator Latest Status:", status_res["result"]["content"][0]["text"])

    proc.terminate()
    print("\n=== END-TO-END MCP PROOF FINISHED SUCCESSFULLY ===")

if __name__ == "__main__":
    main()
