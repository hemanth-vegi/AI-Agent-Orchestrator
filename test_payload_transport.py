"""Regression tests for payload transport and CLI argument handling in orchestrator.py."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ORCHESTRATOR_PY = Path(__file__).parent / "orchestrator.py"


class TestPayloadTransport(unittest.TestCase):
    def test_task_file_with_complex_payload(self):
        payload = {
            "task": "Fix bug in <component name=\"header\">\nUse `console.log('test')` and \"quotes\"\nUnicode: 🚀, 日本語, ñoño",
            "chatMode": "agent",
            "executionMode": "interactive",
            "optimizeTier": "standard",
            "preferredAgent": "openrouter-free",
            "attachedFiles": [{"name": "example.ts", "content": "const x = 1;"}],
            "conversationHistory": [{"role": "user", "content": "hello"}],
        }
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".json", delete=False) as f:
            json.dump(payload, f, ensure_ascii=False)
            tmp_path = f.name

        try:
            cmd = [
                sys.executable,
                str(ORCHESTRATOR_PY),
                "--check",
                "--task-file",
                tmp_path,
                "--unknown-extension-arg",
                "foo",
            ]
            res = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                cwd=str(ORCHESTRATOR_PY.parent),
                timeout=30,
            )
            self.assertIn("Preflight completed", res.stdout)
            self.assertIn(res.returncode, (0, 1), f"Unexpected exit code: {res.returncode}. {res.stderr}")
            self.assertIn("Unrecognized CLI arguments", res.stderr)
        finally:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)

    def test_env_var_payload_file(self):
        payload = {
            "task": "Test payload via ORCHESTRATOR_PAYLOAD_FILE\n<tag>test</tag>",
            "chatMode": "ask",
        }
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".json", delete=False) as f:
            json.dump(payload, f, ensure_ascii=False)
            tmp_path = f.name

        try:
            env = os.environ.copy()
            env["ORCHESTRATOR_PAYLOAD_FILE"] = tmp_path
            cmd = [sys.executable, str(ORCHESTRATOR_PY), "--check"]
            res = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
                cwd=str(ORCHESTRATOR_PY.parent),
                timeout=30,
            )
            self.assertIn("Preflight completed", res.stdout)
            self.assertIn(res.returncode, (0, 1), f"Unexpected exit code: {res.returncode}. {res.stderr}")
        finally:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)

    def test_invalid_json_payload_diagnostic(self):
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", suffix=".json", delete=False) as f:
            f.write("{ invalid json")
            tmp_path = f.name

        try:
            cmd = [sys.executable, str(ORCHESTRATOR_PY), "--check", "--task-file", tmp_path]
            res = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                cwd=str(ORCHESTRATOR_PY.parent),
                timeout=30,
            )
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("invalid JSON", res.stderr)
        finally:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)

    def test_missing_payload_file_diagnostic(self):
        missing_path = "C:/tmp/non_existent_payload_12345.json"
        cmd = [sys.executable, str(ORCHESTRATOR_PY), "--check", "--task-file", missing_path]
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            cwd=str(ORCHESTRATOR_PY.parent),
            timeout=30,
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("not found", res.stderr)

    def test_git_snapshot_unicode_and_none_safety(self):
        import orchestrator
        # Test git snapshot with current repository (which has utf-8 commits and status)
        snapshot = orchestrator.git_snapshot(Path("."))
        self.assertIsInstance(snapshot, dict)
        self.assertIn("status", snapshot)
        self.assertIn("diff", snapshot)
        self.assertIsInstance(snapshot["diff"], str)
        # Verify slicing on None is avoided
        self.assertTrue(len(snapshot["diff"]) <= 16000)

    def test_windows_paths_and_unicode_payload(self):
        import orchestrator
        # Verify load_context_files safely handles unicode and Windows path objects
        context = orchestrator.load_context_files(
            None,
            active_file={"path": "C:\\Users\\heman\\AI-Agent-Orchestrator\\orchestrator.py", "selection": "1-10"},
            attached_files=[{"name": "test_🚀.txt", "content": "Hello 世界! ñoño"}],
        )
        self.assertIn("orchestrator.py", context)
        self.assertIn("test_🚀.txt", context)
        self.assertIn("Hello 世界!", context)


if __name__ == "__main__":
    unittest.main()
