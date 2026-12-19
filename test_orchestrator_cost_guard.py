import orchestrator


def test_text_only_ollama_recovery_route_passes_cost_gate_before_request(monkeypatch, tmp_path):
    state = {"attempts": []}
    project = tmp_path / "project"
    project.mkdir()
    settings = {
        "project_path": str(project),
        "ollama": {"model": "unapproved-model", "api_url": "http://127.0.0.1:11434/api/chat", "timeout_seconds": 1},
    }

    def forbidden_request(*_args, **_kwargs):
        raise AssertionError("blocked route must not issue a local model request")

    monkeypatch.setattr(orchestrator.urllib.request, "urlopen", forbidden_request)
    result = orchestrator.run_ollama_fallback("give recovery plan", state, settings)
    assert result["outcome"] == "unavailable"
    assert "policy" in result["error"].lower()
