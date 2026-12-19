import json

import orchestrator_runtime


def test_task_classification_and_complexity_are_deterministic():
    assert orchestrator_runtime.classify_task("Review security vulnerabilities")["category"] == "security_review"
    profile = orchestrator_runtime.classify_task("Build architecture and then refactor the database layer. " * 10)
    assert profile["complexity"] == "high"
    assert 0 <= profile["complexity_score"] <= 100


def test_circuit_breakers_separate_shared_quota_from_model_rate_limit(tmp_path):
    store = orchestrator_runtime.CircuitBreakerStore(tmp_path / "circuits.json")
    shared = store.record_failure("openrouter", "vendor/a:free", "free-models-per-day quota exhausted", "openrouter-account", now=100)
    assert shared["shared"] is True
    assert store.is_open("openrouter", "vendor/b:free", "openrouter-account", now=101)[0]

    model_only = orchestrator_runtime.CircuitBreakerStore(tmp_path / "model.json")
    model_only.record_failure("groq", "model-a", "429 rate limit for this model", "groq-organization", now=100)
    assert model_only.is_open("groq", "model-a", "groq-organization", now=101)[0]
    assert not model_only.is_open("groq", "model-b", "groq-organization", now=101)[0]


def test_performance_store_is_idempotent_and_omits_prompt_and_response(tmp_path):
    state = {
        "run_id": "run-1",
        "task_profile": {"category": "debugging", "complexity": "low"},
        "context_chars_estimate": 400,
        "original_task": "PRIVATE_TASK_TEXT",
        "attempts": [{
            "agent": "route-a", "provider": "groq", "model_id": "llama-3.3-70b-versatile",
            "started_at": "2026-10-31T10:00:00+00:00", "finished_at": "2026-10-31T10:00:02+00:00",
            "outcome": "complete", "response": "PRIVATE_RESPONSE_TEXT", "provider_usage_metadata": [{"total_tokens": 9}],
            "tool_use_observed": True, "file_editing_verified": True,
        }],
    }
    orchestrator_runtime.record_finished_attempts(tmp_path, state)
    orchestrator_runtime.record_finished_attempts(tmp_path, state)
    saved = (tmp_path / "route_performance.json").read_text(encoding="utf-8")
    data = json.loads(saved)
    assert len(data["attempts"]) == 1
    assert data["attempts"][0]["exact_tokens"] == 9
    assert "PRIVATE_TASK_TEXT" not in saved
    assert "PRIVATE_RESPONSE_TEXT" not in saved
    assert orchestrator_runtime.performance_summary(tmp_path)["routes"][0]["success_rate"] == 1.0
