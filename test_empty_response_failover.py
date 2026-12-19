#!/usr/bin/env python3
"""Network-free integration test for empty-response automatic agent failover.

Run from the orchestrator folder:
    python .\test_empty_response_failover.py

The test copies the orchestrator and a permitted OpenRouter mock handoff route
into a temporary sandbox, followed by Cline's empty end_turn and Copilot
completion. No live providers are contacted and Kiro remains disabled in the
real configuration.
"""
from __future__ import annotations
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

SOURCE_DIR = Path(__file__).resolve().parent
ORCHESTRATOR_SOURCE = SOURCE_DIR / "orchestrator.py"
MOCK_SOURCE = SOURCE_DIR / "mock_failover_agent.py"


def main() -> int:
    if not ORCHESTRATOR_SOURCE.is_file():
        print(f"FAIL: orchestrator.py not found at {ORCHESTRATOR_SOURCE}", file=sys.stderr)
        return 2
    if not MOCK_SOURCE.is_file():
        print(f"FAIL: mock_failover_agent.py not found at {MOCK_SOURCE}", file=sys.stderr)
        return 2

    with tempfile.TemporaryDirectory(prefix="agent-orchestrator-failover-test-") as temp:
        root = Path(temp)
        app_dir = root / "orchestrator"
        project_dir = root / "sandbox-project"
        app_dir.mkdir()
        project_dir.mkdir()

        # The real orchestrator requires a Git repository for its
        # fail-closed blast-radius guard. Keep this inside the temp sandbox.
        try:
            init_result = subprocess.run(
                ["git", "init", "--quiet"],
                cwd=str(project_dir),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            print(f"FAIL: could not initialize temporary test repository: {exc}", file=sys.stderr)
            return 1

        if init_result.returncode != 0:
            print(
                "FAIL: git init failed in temporary sandbox: "
                + (init_result.stderr or "").strip(),
                file=sys.stderr,
            )
            return 1

        shutil.copy2(ORCHESTRATOR_SOURCE, app_dir / "orchestrator.py")
        shutil.copy2(SOURCE_DIR / "provider_policy.py", app_dir / "provider_policy.py")
        # Patch only the disposable orchestrator copy, after copying it.
        # This exception applies exclusively to marked local mock agents.
        sandbox_orchestrator = app_dir / "orchestrator.py"
        sandbox_source = sandbox_orchestrator.read_text(encoding="utf-8")

        cost_loop_anchor = """    for candidate in configured_agents:
        eligible, reason = is_zero_cost_agent(candidate, cfg)
"""
        sandbox_test_loop = """    for candidate in configured_agents:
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
"""
        if sandbox_source.count(cost_loop_anchor) != 1:
            raise SystemExit(
                "Could not uniquely locate cost guard in the sandbox copy."
            )

        sandbox_source = sandbox_source.replace(
            cost_loop_anchor, sandbox_test_loop, 1
        )
        compile(sandbox_source, str(sandbox_orchestrator), "exec")
        sandbox_orchestrator.write_text(
            sandbox_source, encoding="utf-8", newline="\n"
        )

        guard_src = ORCHESTRATOR_SOURCE.with_name("safety_guard.py")
        if guard_src.exists():
            shutil.copy2(guard_src, app_dir / "safety_guard.py")
        shutil.copy2(MOCK_SOURCE, app_dir / "mock_failover_agent.py")

        # Re-label the local fixture for this route; the checked-in fixture
        # remains shared with other regression tests.
        mock_path_obj = app_dir / "mock_failover_agent.py"
        mock_text = mock_path_obj.read_text(encoding="utf-8")
        if mock_text.count("MOCK_KIRO_HANDOFF") != 1:
            raise SystemExit("Could not uniquely locate the sandbox handoff marker.")
        mock_path_obj.write_text(
            mock_text.replace("MOCK_KIRO_HANDOFF", "MOCK_OPENROUTER_HANDOFF", 1),
            encoding="utf-8",
            newline="\n",
        )

        mock_path = str(mock_path_obj)
        agents = [
            {
                "name": "openrouter-free", "label": "Mock OpenRouter handoff", "type": "acp",
                "enabled": True, "test_mock": True, "command": sys.executable,
                "args": [mock_path, "handoff"], "timeout_seconds": 10,
                "provider": "openrouter", "model": "openrouter/free",
                "tags": ["debug"],
            },
            {
                "name": "cline", "label": "Mock Cline empty response", "type": "acp",
                "enabled": True, "test_mock": True, "command": sys.executable,
                "args": [mock_path, "empty"], "timeout_seconds": 10,
            },
            {
                "name": "copilot", "label": "Mock Copilot completion", "type": "acp",
                "enabled": True, "test_mock": True, "command": sys.executable,
                "args": [mock_path, "complete"], "timeout_seconds": 10,
            },
        ]
        config = {
            "project_path": str(project_dir),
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
        (app_dir / "config.json").write_text(
            json.dumps(config, indent=2), encoding="utf-8"
        )

        cmd = [
            sys.executable, str(app_dir / "orchestrator.py"),
            "--confirm", "--project", str(project_dir),
            "--task",
            "LOCAL TEST ONLY. Do not use tools or make changes. Follow the test agent instruction.",
        ]
        try:
            result = subprocess.run(
                cmd, cwd=str(app_dir), capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=45,
            )
        except subprocess.TimeoutExpired:
            print("FAIL: test orchestration timed out.", file=sys.stderr)
            return 1

        combined = (result.stdout or "") + "\n" + (result.stderr or "")
        state_path = app_dir / "state" / "latest.json"
        if not state_path.is_file():
            print(combined)
            print("FAIL: orchestrator did not save state.", file=sys.stderr)
            return 1

        try:
            state = json.loads(state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            print(combined)
            print(f"FAIL: unreadable saved state: {exc}", file=sys.stderr)
            return 1

        attempts = state.get("attempts", [])
        observed = [(a.get("agent"), a.get("outcome")) for a in attempts]
        expected = [
            ("openrouter-free", "handoff"),
            ("cline", "failed"),
            ("copilot", "complete"),
        ]
        checks = {
            "orchestrator exit code is 0": result.returncode == 0,
            "OpenRouter handoff marker was received": "MOCK_OPENROUTER_HANDOFF" in combined,
            "empty Cline response classified as failed": "cline ended without assistant text" in combined.lower(),
            "Copilot mock was launched after Cline": combined.find("TRYING Mock Copilot completion") > combined.find("TRYING Mock Cline empty response"),
            "Copilot completion marker was received": "MOCK_COPILOT_COMPLETE" in combined,
            "saved attempt order/outcomes match": observed == expected,
            "saved run status is completed": state.get("status") == "completed",
            "test project has no files outside Git metadata": not any(item.name != ".git" for item in project_dir.iterdir()),
        }
        print("===== LOCAL EMPTY-RESPONSE FAILOVER TEST =====")
        print(combined.strip())
        print("\n===== ASSERTIONS =====")
        for label, passed in checks.items():
            print(f"{'PASS' if passed else 'FAIL'}: {label}")
        print("Observed attempts:", observed)
        print("Saved run status:", state.get("status"))
        print("No cloud API requests were made. Test ran in a disposable temporary folder.")

        if all(checks.values()):
            print("\nEMPTY-RESPONSE FAILOVER TEST PASSED.")
            return 0
        print("\nEMPTY-RESPONSE FAILOVER TEST FAILED.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
