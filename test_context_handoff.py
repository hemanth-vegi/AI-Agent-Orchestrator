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
    """Local test double: captures prompts without launching a real agent."""

    def __init__(self, cmd, project, timeout=900):
        self.cmd = cmd
        self.project = Path(project)
        self.timeout = timeout
        self.on_process_started = None

    def run_task(self, prompt):
        if self.on_process_started:
            self.on_process_started()
        command_text = (
            " ".join(str(part) for part in self.cmd)
            if isinstance(self.cmd, (list, tuple))
            else str(self.cmd)
        )

        modes = ("handoff", "complete")
        mode = next(
            (item for item in modes if f"--mock-mode={item}" in command_text),
            None,
        )
        if mode is None:
            raise AssertionError("Unknown test mode in sandbox client command")

        # Evidence is written outside the target project.
        case_dir = self.project.parent
        with (case_dir / "launches.log").open("a", encoding="utf-8") as log:
            log.write(mode + "\n")

        (case_dir / f"prompt-{mode}.txt").write_text(
            prompt, encoding="utf-8"
        )

        if mode == "handoff":
            text = (
                "PHASE_ALPHA_PROGRESS_MARKER_7F39: reviewed existing files; "
                "phase alpha inspected; continuing requires another agent.\n"
                "ORCHESTRATOR_STATUS: HANDOFF"
            )
        else:
            text = (
                "MOCK_PHASE_BETA_COMPLETE\n"
                "ORCHESTRATOR_STATUS: COMPLETE"
            )

        return {
            "text": text,
            "result": {},
            "session_id": "context-handoff-test-session",
            "stop_reason": "end_turn",
            "stderr": [],
            "protocol_events": [],
            "user_denied": False,
            "safety_blocked": False,
            "metering": [],
            "model_request_sent": True,
            "agent_request_completed": True,
        }
'''


def run_case(root: Path) -> bool:
    case = root / "context-handoff"
    app = case / "orchestrator"
    project = case / "project"
    app.mkdir(parents=True)
    project.mkdir(parents=True)

    init = subprocess.run(
        ["git", "init", "--quiet"],
        cwd=project, capture_output=True, text=True, timeout=10,
    )
    if init.returncode:
        raise RuntimeError(f"Temporary Git init failed: {init.stderr}")

    shutil.copy2(ORCH, app / "orchestrator.py")
    shutil.copy2(SOURCE / "provider_policy.py", app / "provider_policy.py")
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
        'client = TestACPProcess(cmd, project, '
        'timeout=int(agent.get("timeout_seconds", 900)))',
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
    lines[run_functions[0].lineno - 1:
          run_functions[0].lineno - 1] = TEST_CLIENT.strip("\n").splitlines()
    source = "\n".join(lines) + "\n"

    compile(source, str(sandbox_orch), "exec")
    sandbox_orch.write_text(source, encoding="utf-8", newline="\n")

    # Marker file for the test-only eligibility gate.
    mock = app / "mock_failover_agent.py"
    mock.write_text("# Test marker; never executed.\n", encoding="utf-8")

    agents = [
        {
            "name": "cline-test-openrouter-a",
            "label": "Mock OpenRouter A",
            "type": "acp",
            "enabled": True,
            "test_mock": True,
            "command": sys.executable,
            "args": [str(mock), "--mock-mode=handoff"],
            "provider": "openrouter",
            "timeout_seconds": 5,
        },
        {
            "name": "cline-test-openrouter-b",
            "label": "Mock OpenRouter B",
            "type": "acp",
            "enabled": True,
            "test_mock": True,
            "command": sys.executable,
            "args": [str(mock), "--mock-mode=complete"],
            "provider": "openrouter",
            "timeout_seconds": 5,
        },
    ]

    original_task = (
        "LOCAL CONTEXT TEST. Preserve progress. "
        "Original task identifier: CONTEXT-KEEP-7741."
    )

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
            "--project", str(project), "--task", original_task,
        ],
        cwd=app,
        capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=30,
    )
    output = (result.stdout or "") + "\n" + (result.stderr or "")

    state_path = app / "state" / "latest.json"
    if not state_path.is_file():
        print(output)
        raise RuntimeError("Orchestrator did not save state")

    state = json.loads(state_path.read_text(encoding="utf-8"))
    attempts = [
        (item.get("agent"), item.get("outcome"))
        for item in state.get("attempts", [])
    ]

    first_prompt_path = case / "prompt-handoff.txt"
    second_prompt_path = case / "prompt-complete.txt"
    launches_path = case / "launches.log"

    if not second_prompt_path.is_file():
        print(output)
        raise RuntimeError("Second mock was not invoked; no second prompt was captured")

    first_prompt = (
        first_prompt_path.read_text(encoding="utf-8")
        if first_prompt_path.is_file() else ""
    )
    second_prompt = second_prompt_path.read_text(encoding="utf-8")
    launches = (
        launches_path.read_text(encoding="utf-8").splitlines()
        if launches_path.is_file() else []
    )

    first_attempt = (
        next((item for item in state.get("attempts", [])
              if item.get("agent") == "cline-test-openrouter-a"), {})
    )

    checks = {
        "run exited successfully": result.returncode == 0,
        "task state is completed": state.get("status") == "completed",
        "agent A handed off": first_attempt.get("outcome") == "handoff",
        "agent B completed": any(
            name == "cline-test-openrouter-b" and outcome == "complete"
            for name, outcome in attempts
        ),
        "original task survived handoff": "CONTEXT-KEEP-7741" in second_prompt,
        "first agent progress reached second prompt":
            "PHASE_ALPHA_PROGRESS_MARKER_7F39" in second_prompt,
        "previous attempt history reached second prompt":
            "PREVIOUS AGENT ATTEMPTS" in second_prompt
            and "cline-test-openrouter-a" in second_prompt,
        "handoff briefing reached second prompt":
            "MANDATORY HANDOFF CONTEXT FROM PREVIOUS AGENT" in second_prompt,
        "project-state section reached second prompt":
            "PROJECT STATE" in second_prompt
            and "git status --short" in second_prompt,
        "only the expected two mock routes launched":
            launches == ["handoff", "complete"],
        "target project stayed empty":
            not any(p.name != ".git" for p in project.iterdir()),
    }

    print("\n===== CONTEXT HANDOFF REGRESSION =====")
    print(output.strip())
    for label, ok in checks.items():
        print(f"{'PASS' if ok else 'FAIL'}: {label}")

    print("Recorded attempts:", attempts)
    print("Mock route launches:", launches)
    print(f"First prompt captured: {bool(first_prompt)}")
    print(f"Second prompt length: {len(second_prompt)} characters")

    if all(checks.values()):
        print("\nCONTEXT HANDOFF TEST PASSED.")
        return True

    print("\nCONTEXT HANDOFF TEST FAILED.")
    # Show only useful context markers, not the full prompt.
    for marker in (
        "CONTEXT-KEEP-7741",
        "PHASE_ALPHA_PROGRESS_MARKER_7F39",
        "PREVIOUS AGENT ATTEMPTS",
        "MANDATORY HANDOFF CONTEXT FROM PREVIOUS AGENT",
        "PROJECT STATE",
    ):
        print(f"Second prompt contains {marker!r}: {marker in second_prompt}")
    return False


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="agent-context-test-") as temp:
        ok = run_case(Path(temp))

    print("\nNo live cloud requests were made.")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
