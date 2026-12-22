#!/usr/bin/env python3
"""Automated regression test suite for Orchestrator MCP stdio server."""

import json
import tempfile
import shutil
import os
import subprocess
import sys
import unittest
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
SERVER_SCRIPT = APP_DIR / "orchestrator_mcp_server.py"


class TestOrchestratorMCP(unittest.TestCase):
    def setUp(self):
        # Run a copy, so the async launch below cannot touch the live state, run lock or providers.
        temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(temp.cleanup)
        app = Path(temp.name) / "app"
        self.project = Path(temp.name) / "project"
        app.mkdir()
        self.project.mkdir()
        for source in (*APP_DIR.glob("*.py"), APP_DIR / "config.json"):
            if not source.name.startswith("test_"):
                shutil.copy(source, app)
        env = {k: v for k, v in os.environ.items() if not k.endswith(("_API_KEY", "_TOKEN"))}
        self.proc = subprocess.Popen(
            [sys.executable, "-u", str(app / SERVER_SCRIPT.name)],
            cwd=str(app),
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )

    def tearDown(self):
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.proc.kill()

    def _rpc(self, method: str, params: dict | None = None, req_id: int = 1) -> dict:
        req = {
            "jsonrpc": "2.0",
            "id": req_id,
            "method": method,
        }
        if params is not None:
            req["params"] = params
        line = json.dumps(req) + "\n"
        self.proc.stdin.write(line)
        self.proc.stdin.flush()
        out_line = self.proc.stdout.readline()
        self.assertTrue(out_line, "Server closed stdout unexpectedly")
        return json.loads(out_line)

    def test_01_initialize_handshake(self):
        resp = self._rpc("initialize", {"protocolVersion": "2024-11-05"})
        self.assertEqual(resp.get("id"), 1)
        res = resp.get("result", {})
        self.assertEqual(res.get("protocolVersion"), "2024-11-05")
        self.assertEqual(res.get("serverInfo", {}).get("name"), "ai-agent-orchestrator")

    def test_02_tools_list(self):
        self._rpc("initialize", {"protocolVersion": "2024-11-05"})
        resp = self._rpc("tools/list", {}, req_id=2)
        tools = resp.get("result", {}).get("tools", [])
        tool_names = [t["name"] for t in tools]
        expected = [
            "orchestrator_run_task",
            "orchestrator_get_status",
            "orchestrator_get_output",
            "orchestrator_get_changed_files",
            "orchestrator_cancel",
            "orchestrator_get_health",
            "orchestrator_get_backend_info",
        ]
        for exp in expected:
            self.assertIn(exp, tool_names, f"Expected tool {exp} not found in tools/list")
        run_tool = next(tool for tool in tools if tool["name"] == "orchestrator_run_task")
        props = run_tool["inputSchema"]["properties"]
        self.assertIn("confirm", props)
        self.assertEqual(props["confirm"]["type"], "boolean")
        self.assertIn("async_mode", props)
        self.assertEqual(props["async_mode"]["type"], "boolean")

        health_tool = next(tool for tool in tools if tool["name"] == "orchestrator_get_health")
        self.assertEqual(
            health_tool["inputSchema"]["properties"]["probe_local_models"]["type"],
            "boolean",
        )

    def test_03_get_backend_info(self):
        self._rpc("initialize", {"protocolVersion": "2024-11-05"})
        resp = self._rpc("tools/call", {"name": "orchestrator_get_backend_info", "arguments": {}}, req_id=3)
        self.assertFalse(resp.get("result", {}).get("isError"))
        content = resp["result"]["content"][0]["text"]
        info = json.loads(content)
        self.assertIn("orchestrator.py", info["backendPath"])
        self.assertTrue(len(info["sha256"]) >= 8)

    def test_04_get_status(self):
        self._rpc("initialize", {"protocolVersion": "2024-11-05"})
        resp = self._rpc("tools/call", {"name": "orchestrator_get_status", "arguments": {}}, req_id=4)
        self.assertFalse(resp.get("result", {}).get("isError"))
        content = resp["result"]["content"][0]["text"]
        self.assertTrue("status" in content)

    def test_05_cancel_idle(self):
        self._rpc("initialize", {"protocolVersion": "2024-11-05"})
        resp = self._rpc("tools/call", {"name": "orchestrator_cancel", "arguments": {}}, req_id=5)
        self.assertFalse(resp.get("result", {}).get("isError"))
        content = json.loads(resp["result"]["content"][0]["text"])
        self.assertFalse(content["cancelled"])

    def test_06_async_task_launch_prevents_timeout(self):
        self._rpc("initialize", {"protocolVersion": "2024-11-05"})
        resp = self._rpc(
            "tools/call",
            {
                "name": "orchestrator_run_task",
                "arguments": {
                    "task": "Test async launch pattern",
                    "async_mode": True,
                    "project_dir": str(self.project),
                    "preferred_agent": "cline-ollama-coder",
                },
            },
            req_id=6,
        )
        self.assertFalse(resp.get("result", {}).get("isError"))
        content = resp["result"]["content"][0]["text"]
        self.assertIn("Run ID", content)
        self.assertIn("Async", content)
        # Cancel running task to clean up
        cancel_resp = self._rpc("tools/call", {"name": "orchestrator_cancel", "arguments": {}}, req_id=7)
        self.assertFalse(cancel_resp.get("result", {}).get("isError"))


if __name__ == "__main__":
    unittest.main()
