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
    "        for candidate in configured_agents:\n"
    "            eligible, reason = is_zero_cost_agent(candidate, cfg, evaluation_authorized=False)\n"
)

TEST_LOOP = '''        for candidate in configured_agents:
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
                eligible, reason = is_zero_cost_agent(candidate, cfg, evaluation_authorized=False)
'''

TEST_CODE = r'''
class TestACPProcess:
    """Test-only agent client. Never launches a real agent."""

    def __init__(self, cmd, project, timeout=900):
        self.cmd = cmd
        self.project = Path(project)
        self.timeout = timeout
        self.on_process_started = None

    def run_task(self, prompt):
        if self.on_process_started:
            self.on_process_started()
        parts = (
            list(self.cmd)
            if isinstance(self.cmd, (list, tuple))
            else [str(self.cmd)]
        )
        mode = next(
            (
                str(part).split("=", 1)[1]
                for part in parts
                if str(part).startswith("--mock-mode=")
            ),
            None,
        )
        if mode is None:
            raise AssertionError("Missing --mock-mode in test client command")

        case_dir = self.project.parent
        with (case_dir / "launches.log").open("a", encoding="utf-8") as log:
            log.write(mode + "\n")

        (case_dir / f"prompt-{mode}.txt").write_text(
            prompt, encoding="utf-8"
        )

        text = (
            f"MOCK_PROGRESS_{mode.upper()}\n"
            "ORCHESTRATOR_STATUS: HANDOFF"
        )
        return {
            "text": text,
            "result": {},
            "session_id": "local-chain-regression",
            "stop_reason": "end_turn",
            "stderr": [],
            "protocol_events": [],
            "user_denied": False,
            "safety_blocked": False,
            "metering": [],
            "model_request_sent": True,
            "agent_request_completed": True,
        }


class _FakeOllamaResponse:
    def __init__(self, data):
        self.data = data

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def read(self):
        return self.data


def _fake_ollama_urlopen(request, timeout=180):
    """Intercept the last-resort HTTP call; no network request is made."""
    body = json.loads(request.data.decode("utf-8"))
    case_dir = Path(__file__).resolve().parent.parent

    capture = {
        "url": request.full_url,
        "timeout": timeout,
        "body": body,
    }
    (case_dir / "ollama-request.json").write_text(
        json.dumps(capture, indent=2), encoding="utf-8"
    )

    response = {
        "message": {
            "content": (
                "MOCK_LOCAL_RECOVERY_PLAN\n"
                "ORCHESTRATOR_STATUS: NEEDS_USER"
            )
        },
        "prompt_eval_count": 17,
    }
    return _FakeOllamaResponse(json.dumps(response).encode("utf-8"))


# This assignment affects only the disposable copy of orchestrator.py.
urllib.request.urlopen = _fake_ollama_urlopen
'''


def run_test(root: Path) -> bool:
    case = root / "local-fallback-chain"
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
    shutil.copy2(SOURCE / "provider_policy.py", app / "provider_policy.py")
    if GUARD.is_file():
        shutil.copy2(GUARD, app / "safety_guard.py")

    sandbox_orch = app / "orchestrator.py"
    source = sandbox_orch.read_text(encoding="utf-8-sig")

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
    run_nodes = [
        node for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "run"
    ]
    if len(run_nodes) != 1:
        raise RuntimeError("Could not uniquely locate top-level run()")

    lines = source.splitlines()
    insert_at = run_nodes[0].lineno - 1
    lines[insert_at:insert_at] = TEST_CODE.strip("\n").splitlines() + [""]
    source = "\n".join(lines) + "\n"

    compile(source, str(sandbox_orch), "exec")
    sandbox_orch.write_text(source, encoding="utf-8", newline="\n")

    # Marker file for the test-only eligibility gate. Never executed.
    mock = app / "mock_failover_agent.py"
    mock.write_text("# Test marker only.\n", encoding="utf-8")

    specs = [
        ("cline-test-openrouter", "Mock OpenRouter", "openrouter", "cloud-openrouter"),
        ("cline-test-groq", "Mock Groq", "groq", "cloud-groq"),
        ("cline-ollama-vega", "Mock Vega", "ollama", "vega"),
        ("cline-ollama-qwen", "Mock Qwen", "ollama", "qwen"),
        ("cline-ollama-coder", "Mock Qwen Coder", "ollama", "coder"),
    ]

    agents = [
        {
            "name": name,
            "label": label,
            "type": "acp",
            "enabled": True,
            "test_mock": True,
            "command": sys.executable,
            "args": [str(mock), f"--mock-mode={mode}"],
            "provider": provider,
            "timeout_seconds": 5,
        }
        for name, label, provider, mode in specs
    ]

    task = (
        "Offline fallback-chain regression. Preserve all progress. "
        "Original task identifier: CONTEXT-KEEP-LOCAL-9902."
    )

    config = {
        "project_path": str(project),
        "agents": agents,
        "ollama": {
            "model": "qwen2.5-coder-backup:3b",
            "api_url": "http://127.0.0.1:1/api/chat",
            "timeout_seconds": 2,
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
            "--project", str(project), "--task", task,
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
    attempts = state.get("attempts", [])
    coding_attempts = [
        entry for entry in attempts if entry.get("agent") != "ollama"
    ]
    coding_names = [entry.get("agent") for entry in coding_attempts]
    local_order = [
        "cline-ollama-vega",
        "cline-ollama-qwen",
        "cline-ollama-coder",
    ]
    cloud_names = {"cline-test-openrouter", "cline-test-groq"}

    launch_file = case / "launches.log"
    launches = (
        launch_file.read_text(encoding="utf-8").splitlines()
        if launch_file.is_file() else []
    )

    request_path = case / "ollama-request.json"
    if not request_path.is_file():
        print(output)
        raise RuntimeError("Last-resort Ollama HTTP call was not captured")

    capture = json.loads(request_path.read_text(encoding="utf-8"))
    body = capture.get("body", {})
    messages = body.get("messages", [])
    prompt = messages[0].get("content", "") if messages else ""

    fallback_attempt = next(
        (entry for entry in attempts if entry.get("agent") == "ollama"),
        {},
    )

    checks = {
        "all cloud mocks ran before local agents":
            len(coding_names) == 5
            and set(coding_names[:2]) == cloud_names
            and coding_names[2:] == local_order,
        "all five coding routes handed off":
            len(coding_attempts) == 5
            and all(entry.get("outcome") == "handoff" for entry in coding_attempts),
        "local mocks ran in Vega, Qwen, Qwen Coder order":
            launches[2:5] == ["vega", "qwen", "coder"],
        "both cloud mocks ran before Vega":
            len(launches) == 5
            and set(launches[:2]) == {"cloud-openrouter", "cloud-groq"}
            and launches[2:5] == ["vega", "qwen", "coder"],
        "last-resort fallback was recorded":
            fallback_attempt.get("outcome") == "needs_user",
        "run paused for user review":
            state.get("status") == "needs_user",
        "fallback used configured local model":
            body.get("model") == "qwen2.5-coder-backup:3b",
        "fallback HTTP request disabled streaming":
            body.get("stream") is False,
        "fallback remained text-only":
            "FINAL LOCAL FALLBACK MODE: You cannot edit files or run tools" in prompt,
        "original task context reached fallback":
            "CONTEXT-KEEP-LOCAL-9902" in prompt,
        "last local agent's progress reached fallback":
            "MOCK_PROGRESS_CODER" in prompt,
        "mock recovery response was received":
            "MOCK_LOCAL_RECOVERY_PLAN" in output,
        "Ollama endpoint stayed local":
            capture.get("url") == "http://127.0.0.1:1/api/chat",
        "target project stayed empty":
            not any(item.name != ".git" for item in project.iterdir()),
    }

    print("\n===== LOCAL FALLBACK CHAIN REGRESSION =====")
    print(output.strip())
    for label, ok in checks.items():
        print(f"{'PASS' if ok else 'FAIL'}: {label}")

    print("Coding route order:", coding_names)
    print("Mock launches:", launches)
    print("Final state:", state.get("status"))
    print("Last-resort model:", body.get("model"))

    if all(checks.values()):
        print("\nLOCAL FALLBACK CHAIN TEST PASSED.")
        return True

    print("\nLOCAL FALLBACK CHAIN TEST FAILED.")
    print("Fallback prompt captured:", bool(prompt))
    return False


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="agent-local-chain-test-") as temp:
        passed = run_test(Path(temp))

    print("\nNo live cloud calls or real Ollama requests were made.")
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
