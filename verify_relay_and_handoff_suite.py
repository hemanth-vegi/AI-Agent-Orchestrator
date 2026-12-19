"""Master Verification Suite for Non-Disruptive Mid-Generation Relay & Smart Quota Handoff.

Runs and asserts all 4 mandatory checks:
1. Syntax & Backup Check (Confirm .bak files exist and py_compile succeeds with 0 errors).
2. Simulated Mid-Stream Token Depletion Test (Agent 1 cuts off, Agent 2 completes without repeating 'def', produces working code and relay badge).
3. Circuit Breaker Cooldown Check (HTTP 429 marked in cooldown, skipped in 0ms, local models immune).
4. Live Proxy Restart & Endpoints Check (/v1/models and live chat completion return HTTP 200).
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
PYTHON_EXE = r"C:\Users\heman\AppData\Local\Programs\Python\Python311\python.exe"


def verify_check_1_backups_and_syntax():
    print("\n--- [CHECK 1/4] Checking Backups and Python Syntax ---")
    backups = ["orchestrator.py.bak", "orchestrator_proxy.py.bak", "config.json.bak"]
    for b in backups:
        bp = BASE_DIR / b
        assert bp.exists(), f"Backup file missing: {b}"
        assert bp.stat().st_size > 0, f"Backup file is empty: {b}"
        print(f" Backup verified: {b} ({bp.stat().st_size:,} bytes)")

    cmd = [PYTHON_EXE, "-m", "py_compile", str(BASE_DIR / "orchestrator.py"), str(BASE_DIR / "orchestrator_proxy.py")]
    res = subprocess.run(cmd, capture_output=True, text=True)
    assert res.returncode == 0, f"py_compile failed:\n{res.stderr}"
    print(" Syntax check passed: 0 errors in orchestrator.py and orchestrator_proxy.py")
    print(">>> CHECK 1 PASSED!")


def verify_check_2_midstream_token_depletion():
    print("\n--- [CHECK 2/4] Testing Simulated Mid-Stream Token Depletion Relay ---")
    cmd = [PYTHON_EXE, str(BASE_DIR / "test_midstream_token_depletion.py")]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    print(res.stdout.strip())
    assert res.returncode == 0, f"Token depletion test failed:\n{res.stderr}"
    assert "CHECK 2: Mid-Stream Token Depletion Relay Test PASSED!" in res.stdout
    print(">>> CHECK 2 PASSED!")


def verify_check_3_circuit_breaker():
    print("\n--- [CHECK 3/4] Testing Smart Quota Cooldown Circuit Breaker ---")
    cmd = [PYTHON_EXE, str(BASE_DIR / "test_circuit_breaker_cooldown.py")]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
    print(res.stdout.strip())
    assert res.returncode == 0, f"Circuit breaker test failed:\n{res.stderr}"
    assert "CHECK 3: Circuit Breaker Cooldown Check PASSED!" in res.stdout
    print(">>> CHECK 3 PASSED!")


def verify_check_4_live_proxy():
    print("\n--- [CHECK 4/4] Verifying Live Proxy Endpoints on Port 8765 ---")
    # 1. Models endpoint
    models_url = "http://127.0.0.1:8765/v1/models"
    req_models = urllib.request.Request(models_url)
    resp_models = urllib.request.urlopen(req_models, timeout=5)
    assert resp_models.status == 200, f"Models endpoint returned status {resp_models.status}"
    models_data = json.loads(resp_models.read().decode("utf-8"))
    model_ids = [m["id"] for m in models_data.get("data", [])]
    assert "auto-failover-orchestrator" in model_ids
    print(f" GET /v1/models returned HTTP 200 with {len(model_ids)} models: {model_ids}")

    # 2. Live streaming chat completion
    chat_url = "http://127.0.0.1:8765/v1/chat/completions"
    stream_payload = {
        "model": "auto-failover-orchestrator",
        "messages": [{"role": "user", "content": "hi"}],
        "stream": True,
    }
    req_stream = urllib.request.Request(
        chat_url,
        data=json.dumps(stream_payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    resp_stream = urllib.request.urlopen(req_stream, timeout=5)
    assert resp_stream.status == 200, f"Streaming chat returned status {resp_stream.status}"
    stream_lines = resp_stream.readlines()
    assert any(b"data: [DONE]" in l for l in stream_lines), "Stream missing data: [DONE]"
    print(f" POST /v1/chat/completions (stream=True) returned HTTP 200 with {len(stream_lines)} SSE events")

    # 3. Live non-streaming chat completion
    json_payload = {
        "model": "auto-failover-orchestrator",
        "messages": [{"role": "user", "content": "hi"}],
        "stream": False,
    }
    req_json = urllib.request.Request(
        chat_url,
        data=json.dumps(json_payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    resp_json = urllib.request.urlopen(req_json, timeout=5)
    assert resp_json.status == 200, f"Non-streaming chat returned status {resp_json.status}"
    chat_obj = json.loads(resp_json.read().decode("utf-8"))
    content = chat_obj["choices"][0]["message"]["content"]
    assert len(content) > 0, "Non-streaming chat returned empty content"
    print(f" POST /v1/chat/completions (stream=False) returned HTTP 200: '{content[:40]}...'")
    print(">>> CHECK 4 PASSED!")


def main():
    print("==================================================================")
    print(" AI-Agent-Orchestrator Mid-Generation Relay & Handoff Test Suite")
    print("==================================================================")
    verify_check_1_backups_and_syntax()
    verify_check_2_midstream_token_depletion()
    verify_check_3_circuit_breaker()
    verify_check_4_live_proxy()
    print("\n==================================================================")
    print(" ALL 4 VERIFICATION CHECKS COMPLETED AND FULLY GREEN!")
    print("==================================================================")


if __name__ == "__main__":
    main()

