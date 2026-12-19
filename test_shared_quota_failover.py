from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

SOURCE = Path(__file__).resolve().parent
ORCH = SOURCE / "orchestrator.py"
GUARD = SOURCE / "safety_guard.py"

MOCK_SOURCE = r'''
import json
import sys

mode = sys.argv[1] if len(sys.argv) > 1 else "complete"
responses = {
    "shared_quota": (
        "MOCK_SHARED_QUOTA\n"
        "Rate limit exceeded: free-models-per-day"
    ),
    "model_limit": (
        "MOCK_MODEL_LIMIT\n"
        "429 rate limit for this model only"
    ),
    "complete": (
        "MOCK_ROUTE_COMPLETE\n"
        "ORCHESTRATOR_STATUS: COMPLETE"
    ),
}

if mode not in responses:
    raise SystemExit("Unknown test mode")

for raw in sys.stdin:
    try:
        message = json.loads(raw)
    except json.JSONDecodeError:
        continue

    method = message.get("method")
    request_id = message.get("id")

    if method == "initialize":
        print(json.dumps({
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {
                "protocolVersion": 1,
                "agentInfo": {"name": "quota-mock", "version": "1.0"},
                "agentCapabilities": {},
            },
        }), flush=True)

    elif method == "initialized":
        pass

    elif method == "session/new":
        print(json.dumps({
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {"sessionId": "quota-mock-session"},
        }), flush=True)

    elif method == "session/prompt":
        text = responses[mode]
        print(json.dumps({
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {
                "sessionId": "quota-mock-session",
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": text},
                },
            },
        }), flush=True)
        print(json.dumps({
            "jsonrpc": "2.0",
            "id": request_id,
            "result": {"stopReason": "end_turn"},
        }), flush=True)
'''

COST_LOOP = (
    "    for candidate in configured_agents:\n"
    "        eligible, reason = is_zero_cost_agent(candidate, cfg)\n"
)

TEST_LOOP = '''    for candidate in configured_agents:
        local_args = candidate.get("args", [])
        is_sandbox_mock = (
            candidate.get("test_mock") is True
            and Path(str(candidate.get("command", ""))).resolve()
                == Path(sys.executable).resolve()
            and isinstance(local_args, list)
            and len(local_args) >= 2
            and Path(str(local_args[0])).resolve()
                == Path(__file__).with_name("mock_failover_agent.py").resolve()
        )
        if is_sandbox_mock:
            eligible, reason = True, "test-only mock in disposable sandbox"
        else:
            eligible, reason = is_zero_cost_agent(candidate)
'''


def run_case(root: Path, case: str, first_mode: str,
             second_mode: str, expected: list[tuple[str, str]]) -> bool:
    app = root / case / "orchestrator"
    project = root / case / "project"
    app.mkdir(parents=True)
    project.mkdir(parents=True)

    init = subprocess.run(
        ["git", "init", "--quiet"],
        cwd=project, capture_output=True, text=True, timeout=10,
    )
    if init.returncode:
        raise RuntimeError(f"Git init failed: {init.stderr}")

    shutil.copy2(ORCH, app / "orchestrator.py")
    if GUARD.is_file():
        shutil.copy2(GUARD, app / "safety_guard.py")

    sandbox_orch = app / "orchestrator.py"
    source = sandbox_orch.read_text(encoding="utf-8")
    if source.count(COST_LOOP) != 1:
        raise RuntimeError("Could not uniquely locate sandbox cost-guard insertion point")

    source = source.replace(COST_LOOP, TEST_LOOP, 1)
    compile(source, str(sandbox_orch), "exec")
    sandbox_orch.write_text(source, encoding="utf-8", newline="\n")

    mock = app / "mock_failover_agent.py"
    mock.write_text(MOCK_SOURCE, encoding="utf-8", newline="\n")
    mock_path = str(mock)

    agent_specs = [
        ("cline-test-openrouter-a", "Mock OpenRouter A", "openrouter", first_mode),
        ("cline-test-openrouter-b", "Mock OpenRouter B", "openrouter", second_mode),
        ("cline-test-groq", "Mock independent Groq route", "groq", "complete"),
    ]
    agents = [
        {
            "name": name,
            "label": label,
            "type": "acp",
            "enabled": True,
            "test_mock": True,
            "command": sys.executable,
            "args": [mock_path, mode],
            "provider": provider,
            "timeout_seconds": 10,
        }
        for name, label, provider, mode in agent_specs
    ]

    config = {
        "project_path": str(project),
        "agents": agents,
        "ollama": {
            "model": "not-used-in-this-test",
            "api_url": "http://127.0.0.1:1/api/chat",
            "timeout_seconds": 1,
        },
        "safety": {
            "paid_fallback": False,
            "auto_approve_tools": False,
            "persist_tool_approvals": False,
            "continue_after_user_denial": False,
            "project_mutation_requires_confirmation": True,
        },
    }
    (app / "config.json").write_text(json.dumps(config, indent=2), encoding="utf-8")

    result = subprocess.run(
        [
            sys.executable, str(sandbox_orch), "--confirm",
            "--project", str(project), "--task",
            "LOCAL REGRESSION TEST ONLY. Simulate quota failover. Do not modify files.",
        ],
        cwd=app, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=60,
    )
    output = (result.stdout or "") + "\n" + (result.stderr or "")
    state_path = app / "state" / "latest.json"
    if not state_path.is_file():
        print(output)
        raise RuntimeError(f"{case}: orchestrator did not save state")

    state = json.loads(state_path.read_text(encoding="utf-8"))
    attempts = state.get("attempts", [])
    observed = [(a.get("agent"), a.get("outcome")) for a in attempts]

    checks = {
        "exit code is zero": result.returncode == 0,
        "attempt order/outcomes match": observed == expected,
        "run completed": state.get("status") == "completed",
        "no project files created": not any(p.name != ".git" for p in project.iterdir()),
    }

    if case == "shared-quota":
        checks["pool was recorded exhausted"] = (
            state.get("exhausted_provider_pools") == ["openrouter"]
        )
        checks["second OpenRouter route was skipped"] = (
            "shared provider pool 'openrouter' is exhausted" in output
        )
        checks["independent Groq mock completed"] = "MOCK_ROUTE_COMPLETE" in output
    else:
        checks["model-specific limit did not exhaust pool"] = (
            not state.get("exhausted_provider_pools")
        )
        checks["second OpenRouter route actually ran"] = (
            "===== TRYING Mock OpenRouter B =====" in output
        )

    print(f"\n=== {case.upper()} CASE ===")
    print(output.strip())
    for label, ok in checks.items():
        print(f"{'PASS' if ok else 'FAIL'}: {label}")
    print("Observed attempts:", observed)
    return all(checks.values())


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="agent-quota-test-") as temp:
        root = Path(temp)

        shared_ok = run_case(
            root,
            "shared-quota",
            "shared_quota",
            "complete",
            [
                ("cline-test-openrouter-a", "provider_failure"),
                ("cline-test-openrouter-b", "skipped_provider_pool_exhausted"),
                ("cline-test-groq", "complete"),
            ],
        )

        model_ok = run_case(
            root,
            "model-specific",
            "model_limit",
            "complete",
            [
                ("cline-test-openrouter-a", "provider_failure"),
                ("cline-test-openrouter-b", "complete"),
            ],
        )

        print("\nNo live cloud calls were made; tests ran in temporary sandboxes.")
        if shared_ok and model_ok:
            print("SHARED QUOTA FAILOVER TEST PASSED.")
            return 0

        print("SHARED QUOTA FAILOVER TEST FAILED.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
