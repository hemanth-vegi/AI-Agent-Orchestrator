from __future__ import annotations

import ast
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

SOURCE = Path(__file__).resolve().parent
ORCH = SOURCE / "orchestrator.py"
GUARD = SOURCE / "safety_guard.py"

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

TEST_CLIENT = r'''
class TestACPProcess:
    """Injected sandbox-only client; no child agent or network is launched."""

    def __init__(self, cmd, project, timeout=900):
        self.cmd = cmd
        self.project = Path(project)
        self.timeout = timeout

    def run_task(self, prompt):
        command_text = (
            " ".join(str(part) for part in self.cmd)
            if isinstance(self.cmd, (list, tuple))
            else str(self.cmd)
        )

        modes = ("user_denied", "safety_blocked", "complete")
        mode = next(
            (item for item in modes if f"--mock-mode={item}" in command_text),
            None,
        )
        if mode is None:
            raise AssertionError("Unknown test mode in sandbox client command")

        # Log outside the target project to prove which routes were launched.
        log_path = self.project.parent / "launches.log"
        with log_path.open("a", encoding="utf-8") as log:
            log.write(mode + "\n")

        texts = {
            "user_denied": "MOCK_DENIED\nORCHESTRATOR_STATUS: FAILED",
            "safety_blocked": "MOCK_SAFETY_BLOCK\nORCHESTRATOR_STATUS: FAILED",
            "complete": "MOCK_NEXT_AGENT\nORCHESTRATOR_STATUS: COMPLETE",
        }

        return {
            "text": texts[mode],
            "result": {},
            "session_id": "offline-regression-session",
            "stop_reason": "end_turn",
            "stderr": [],
            "protocol_events": [],
            "user_denied": mode == "user_denied",
            "safety_blocked": mode == "safety_blocked",
            "metering": [],
        }
'''


def run_case(root: Path, mode: str, expected_status: str,
             expected_outcome: str) -> bool:
    case = root / mode
    app = case / "orchestrator"
    project = case / "project"
    app.mkdir(parents=True)
    project.mkdir(parents=True)

    git = subprocess.run(
        ["git", "init", "--quiet"],
        cwd=project, capture_output=True, text=True, timeout=10,
    )
    if git.returncode:
        raise RuntimeError(f"Temporary Git init failed: {git.stderr}")

    shutil.copy2(ORCH, app / "orchestrator.py")
    if GUARD.is_file():
        shutil.copy2(GUARD, app / "safety_guard.py")

    sandbox_orch = app / "orchestrator.py"
    source = sandbox_orch.read_text(encoding="utf-8")

    if source.count(COST_LOOP) != 1:
        raise RuntimeError("Could not uniquely locate sandbox cost-gate insertion point")

    source = source.replace(COST_LOOP, TEST_LOOP, 1)

    client_line = (
        "client = ACPProcess(\n"
        "                    cmd,\n"
        "                    project,\n"
        "                    timeout=int(agent.get(\"timeout_seconds\", 900)),\n"
        "                    explicit_destination=external_destination,\n"
        "                )"
    )
    if source.count(client_line) != 1:
        raise RuntimeError("Could not uniquely locate ACP client construction")

    source = source.replace(
        client_line,
        "client = TestACPProcess(cmd, project, "
        "timeout=int(agent.get(\"timeout_seconds\", 900)))",
        1,
    )

    tree = ast.parse(source)
    run_functions = [
        node for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name == "run"
    ]
    if len(run_functions) != 1:
        raise RuntimeError("Could not uniquely locate top-level run()")

    lines = source.splitlines()
    insert_at = run_functions[0].lineno - 1
    lines[insert_at:insert_at] = TEST_CLIENT.strip("\n").splitlines() + [""]
    source = "\n".join(lines) + "\n"

    # Compile the disposable copy before executing it.
    compile(source, str(sandbox_orch), "exec")
    sandbox_orch.write_text(source, encoding="utf-8", newline="\n")

    # Marker file required by the test-only cost-gate replacement.
    mock = app / "mock_failover_agent.py"
    mock.write_text("# Marker only; the injected client never executes this file.\n",
                    encoding="utf-8")

    agents = []
    for name, label, agent_mode in [
        ("cline-test-openrouter-a", "Mock OpenRouter A", mode),
        ("cline-test-openrouter-b", "Mock OpenRouter B", "complete"),
    ]:
        agents.append({
            "name": name,
            "label": label,
            "type": "acp",
            "enabled": True,
            "test_mock": True,
            "command": sys.executable,
            "args": [str(mock), f"--mock-mode={agent_mode}"],
            "provider": "openrouter",
            "timeout_seconds": 5,
        })

    config = {
        "project_path": str(project),
        "agents": agents,
        "ollama": {
            "model": "not-used",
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
    (app / "config.json").write_text(
        json.dumps(config, indent=2), encoding="utf-8"
    )

    result = subprocess.run(
        [
            sys.executable, str(sandbox_orch), "--confirm",
            "--project", str(project),
            "--task", "Offline regression: verify denial/safety stops immediately.",
        ],
        cwd=app,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )

    output = (result.stdout or "") + "\n" + (result.stderr or "")
    state_path = app / "state" / "latest.json"
    if not state_path.is_file():
        print(output)
        raise RuntimeError(f"{mode}: orchestrator did not save state")

    state = json.loads(state_path.read_text(encoding="utf-8"))
    attempts = state.get("attempts", [])
    observed = [(item.get("agent"), item.get("outcome")) for item in attempts]

    launches_path = case / "launches.log"
    launches = (
        launches_path.read_text(encoding="utf-8").splitlines()
        if launches_path.exists() else []
    )

    expected = [("cline-test-openrouter-a", expected_outcome)]
    checks = {
        "exit code indicates stop": result.returncode == 2,
        "only the first route was recorded": observed == expected,
        "correct stopped state was saved": state.get("status") == expected_status,
        "only the first mock client was invoked": launches == [mode],
        "second agent was not launched": "complete" not in launches,
        "target project stayed empty": not any(
            item.name != ".git" for item in project.iterdir()
        ),
    }

    print(f"\n===== {mode.upper()} END-TO-END CASE =====")
    print(output.strip())
    for label, ok in checks.items():
        print(f"{'PASS' if ok else 'FAIL'}: {label}")
    print("Recorded attempts:", observed)
    print("Mock client launches:", launches)

    if not all(checks.values()):
        print("CASE FAILED.")
        return False

    print(f"PASS: {mode} stops the actual orchestration loop.")
    return True


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="agent-stop-test-") as temp:
        root = Path(temp)
        denied_ok = run_case(
            root, "user_denied",
            "stopped_by_user_denial", "user_denied",
        )
        safety_ok = run_case(
            root, "safety_blocked",
            "stopped_by_safety_guard", "safety_blocked",
        )

    if denied_ok and safety_ok:
        print("\nDENIAL AND SAFETY END-TO-END MOCK TEST PASSED.")
        return 0

    print("\nDENIAL AND SAFETY END-TO-END MOCK TEST FAILED.")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
