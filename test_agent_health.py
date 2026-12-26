"""Evidence and privacy regressions for the local health report."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import agent_health


def _attempt(agent: str, response: str, *, outcome: str = "complete", **extra):
    return {
        "agent": agent,
        "outcome": outcome,
        "response": response,
        "session_id": "test-session",
        "finished_at": "2026-10-31T12:00:00+00:00",
        **extra,
    }


def test_provider_error_classification_distinguishes_shared_quota_and_model_limit():
    assert agent_health.classify_provider_error("free-models-per-day exhausted") == "QUOTA EXHAUSTED"
    assert agent_health.classify_provider_error("429 rate limit for this model") == "RATE-LIMITED"
    assert agent_health.classify_provider_error("HTTP 403 Forbidden") == "AUTH ERROR"
    assert agent_health.classify_provider_error("connection reset") == "UNAVAILABLE"
    assert agent_health.classify_provider_error("request failed") is None


def test_health_does_not_reuse_old_success_when_route_is_now_unavailable(tmp_path, monkeypatch):
    state_dir = tmp_path / "state"
    logs_dir = tmp_path / "logs"
    state_dir.mkdir()
    logs_dir.mkdir()
    monkeypatch.setattr(agent_health, "APP_DIR", tmp_path)
    monkeypatch.setattr(agent_health, "STATE_DIR", state_dir)
    monkeypatch.setattr(agent_health, "LOG_DIR", logs_dir)
    monkeypatch.setattr(agent_health, "HEALTH_CHECKS_PATH", state_dir / "agent_health_checks.json")
    monkeypatch.setattr(agent_health, "load_orchestrator_env", lambda _path=None: {})
    monkeypatch.setattr(agent_health, "get_ollama_local_models", lambda: (True, ["qwen2.5:3b"]))
    monkeypatch.delenv("GROQ_API_KEY", raising=False)

    config = {
        "project_path": str(tmp_path),
        "agents": [
            {
                "name": "old-success-missing-cli",
                "provider": "github",
                "model": "not reported by ACP",
                "command": str(tmp_path / "missing-cli.exe"),
                "args": [],
                "enabled": True,
            },
            {
                "name": "old-success-missing-key",
                "provider": "groq",
                "model": "llama-3.3-70b-versatile",
                "command": sys.executable,
                "args": [],
                "enabled": True,
            },
            {
                "name": "local-model",
                "provider": "ollama",
                "model": "qwen2.5:3b",
                "command": sys.executable,
                "args": [],
                "enabled": True,
            },
            {
                "name": "recorded-success",
                "provider": "test-provider",
                "model": "test-model-v1",
                "command": sys.executable,
                "args": [],
                "enabled": True,
            },
        ],
    }
    attempts = [
        _attempt("old-success-missing-cli", "Worked before.\nORCHESTRATOR_STATUS: COMPLETE"),
        _attempt("old-success-missing-key", "Worked before.\nORCHESTRATOR_STATUS: COMPLETE"),
        _attempt(
            "recorded-success",
            "Worked on exact model.\nORCHESTRATOR_STATUS: COMPLETE",
            provider="test-provider",
            model_id="test-model-v1",
        ),
    ]
    (state_dir / "latest.json").write_text(
        json.dumps({"run_id": "old", "status": "completed", "attempts": attempts}),
        encoding="utf-8",
    )

    report = agent_health.get_orchestrator_agents_health(config=config)
    routes = {item["name"]: item for item in report["routes"]}
    assert routes["old-success-missing-cli"]["status"] == "UNAVAILABLE"
    assert routes["old-success-missing-cli"]["real_request_completed"] is True
    assert routes["old-success-missing-cli"]["executable_available"] is False
    assert routes["old-success-missing-key"]["status"] == "AUTH ERROR"
    assert routes["old-success-missing-key"]["credential_status"] == "MISSING"
    assert routes["old-success-missing-cli"]["model_status"] == "NOT TESTED"
    assert routes["local-model"]["model_status"] == "NOT TESTED"
    assert routes["recorded-success"]["model_status"] == "WORKING"
    assert routes["recorded-success"]["model_identity_verified"] is True


def test_provider_diagnostic_is_reported_instead_of_generic_classifier_text(tmp_path, monkeypatch):
    state_dir = tmp_path / "state"
    logs_dir = tmp_path / "logs"
    state_dir.mkdir()
    logs_dir.mkdir()
    monkeypatch.setattr(agent_health, "APP_DIR", tmp_path)
    monkeypatch.setattr(agent_health, "STATE_DIR", state_dir)
    monkeypatch.setattr(agent_health, "LOG_DIR", logs_dir)
    monkeypatch.setattr(agent_health, "HEALTH_CHECKS_PATH", state_dir / "agent_health_checks.json")
    monkeypatch.setattr(agent_health, "load_orchestrator_env", lambda _path=None: {})
    monkeypatch.setattr(agent_health, "get_ollama_local_models", lambda: (False, []))
    monkeypatch.setenv("GROQ_API_KEY", "gsk_1234567890abcdefghijklmno")

    config = {
        "agents": [{
            "name": "groq-route",
            "provider": "groq",
            "model": "llama-3.3-70b-versatile",
            "command": sys.executable,
            "args": [],
            "enabled": True,
        }]
    }
    attempt = _attempt(
        "groq-route",
        "HTTP 403 Forbidden\nORCHESTRATOR_STATUS: FAILED",
        outcome="provider_failure",
        error="Provider/quota failure detected in response or agent stderr",
        provider_diagnostic="HTTP 403 Forbidden",
    )
    (state_dir / "latest.json").write_text(
        json.dumps({"run_id": "error", "status": "failed", "attempts": [attempt]}),
        encoding="utf-8",
    )

    route = agent_health.get_orchestrator_agents_health(config=config)["routes"][0]
    assert route["status"] == "AUTH ERROR"
    assert route["model_request_sent"] is True
    assert route["agent_response_received"] is True
    assert route["real_request_completed"] is False
    assert "HTTP 403" in route["latest_error"]
    assert "Provider/quota failure detected" not in route["latest_error"]
    assert "gsk_1234567890abcdefghijklmno" not in route["latest_error"]


def test_opt_in_health_probe_calls_enabled_local_routes_only(tmp_path, monkeypatch):
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    monkeypatch.setattr(agent_health, "STATE_DIR", state_dir)
    monkeypatch.setattr(agent_health, "HEALTH_CHECKS_PATH", state_dir / "agent_health_checks.json")
    calls = []

    def fake_probe(model_id: str):
        calls.append(model_id)
        return {
            "status": "WORKING",
            "model_id": model_id,
            "checked_at": "2026-10-31T12:00:00+00:00",
            "request_completed": True,
            "response_chars": 12,
            "error": None,
        }

    monkeypatch.setattr(agent_health, "_probe_local_model", fake_probe)
    config = {"agents": [
        {"name": "local", "provider": "ollama", "model": "qwen2.5:3b", "enabled": True},
        {"name": "disabled-local", "provider": "ollama", "model": "vega:latest", "enabled": False},
        {"name": "cloud", "provider": "groq", "model": "llama", "enabled": True},
    ]}

    checks = agent_health.probe_local_ollama_agents(config)
    assert calls == ["qwen2.5:3b"]
    assert checks["routes"]["local"]["request_completed"] is True
    assert "cloud" not in checks["routes"]
    saved = json.loads((state_dir / "agent_health_checks.json").read_text(encoding="utf-8"))
    assert saved["routes"]["local"]["response_chars"] == 12


def test_text_without_acp_request_evidence_is_not_counted_as_agent_response():
    assert not agent_health._is_real_agent_response({
        "outcome": "complete",
        "response": "I completed the task.\nORCHESTRATOR_STATUS: COMPLETE",
    })
    assert agent_health._is_real_agent_response(_attempt(
        "route", "I completed the task.\nORCHESTRATOR_STATUS: COMPLETE"
    ))


def test_copilot_acp_bridge_reports_working_when_verified(tmp_path, monkeypatch):
    state_dir = tmp_path / "state"
    logs_dir = tmp_path / "logs"
    state_dir.mkdir()
    logs_dir.mkdir()
    monkeypatch.setattr(agent_health, "APP_DIR", tmp_path)
    monkeypatch.setattr(agent_health, "STATE_DIR", state_dir)
    monkeypatch.setattr(agent_health, "LOG_DIR", logs_dir)
    monkeypatch.setattr(agent_health, "HEALTH_CHECKS_PATH", state_dir / "agent_health_checks.json")
    monkeypatch.setattr(agent_health, "load_orchestrator_env", lambda _path=None: {})
    monkeypatch.setattr(agent_health, "get_ollama_local_models", lambda: (True, ["vega:latest"]))
    monkeypatch.setattr(
        agent_health,
        "check_copilot_acp_bridge",
        lambda _cmd, _args: (True, "ACP Bridge Verified (copilot --acp --disable-builtin-mcps)"),
    )
    (state_dir / "latest.json").write_text(
        json.dumps({"run_id": "prev", "status": "idle", "attempts": [_attempt("copilot", "old error", outcome="failed")]}),
        encoding="utf-8",
    )

    config = {
        "agents": [{
            "name": "copilot",
            "provider": "github",
            "model": "not reported by ACP",
            "command": sys.executable,
            "args": ["--acp", "--stdio", "--disable-builtin-mcps"],
            "enabled": True,
        }]
    }
    report = agent_health.get_orchestrator_agents_health(config=config)
    copilot_row = report["routes"][0]
    assert copilot_row["status"] == "WORKING"
    assert "copilot --acp --disable-builtin-mcps" in copilot_row["credential_status"]


def test_attempt_history_cache_reuses_unchanged_and_invalidates_on_change(tmp_path, monkeypatch):
    state_dir = tmp_path / "state"
    logs_dir = tmp_path / "logs"
    state_dir.mkdir()
    logs_dir.mkdir()
    monkeypatch.setattr(agent_health, "STATE_DIR", state_dir)
    monkeypatch.setattr(agent_health, "LOG_DIR", logs_dir)

    latest = state_dir / "latest.json"
    latest.write_text(
        json.dumps({"run_id": "r1", "attempts": [_attempt("a1", "first")]}),
        encoding="utf-8",
    )
    h1 = agent_health._load_attempt_history()
    assert h1["a1"][0]["response"] == "first"

    orig_read_text = Path.read_text
    reads = []

    def counting_read_text(self, *args, **kwargs):
        if self == latest:
            reads.append(self)
        return orig_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", counting_read_text)
    h2 = agent_health._load_attempt_history()
    assert h2["a1"][0]["response"] == "first"
    assert reads == []

    # Mutate file with a different size/mtime so cache invalidates
    latest.write_text(
        json.dumps({"run_id": "r2", "attempts": [_attempt("a1", "second updated reply")]}),
        encoding="utf-8",
    )
    h3 = agent_health._load_attempt_history()
    assert h3["a1"][0]["response"] == "second updated reply"
    assert len(reads) == 1


def test_copilot_acp_health_check_caches_failures_briefly(monkeypatch):
    agent_health._COPILOT_ACP_HEALTH_CACHE.update({"expires": 0.0, "ok": False, "detail": ""})
    calls = []

    def fake_popen(*_args, **_kwargs):
        calls.append(1)
        raise OSError("boom")

    monkeypatch.setattr(agent_health.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(agent_health, "shutil_which", lambda _cmd: "copilot.exe")

    ok1, _ = agent_health.check_copilot_acp_bridge("copilot.exe", ["--acp"])
    ok2, _ = agent_health.check_copilot_acp_bridge("copilot.exe", ["--acp"])
    assert ok1 is False and ok2 is False
    assert len(calls) == 1
