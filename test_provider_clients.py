import pytest

import provider_clients
from provider_policy import Eligibility


def test_unknown_or_paid_route_is_blocked_before_credential_or_request(monkeypatch):
    calls = []
    monkeypatch.setattr(provider_clients, "_credential", lambda provider: calls.append(("credential", provider)))
    monkeypatch.setattr(provider_clients, "_json_request", lambda *a, **k: calls.append(("request", a, k)))

    with pytest.raises(provider_clients.ProviderRequestError, match="policy_blocked"):
        provider_clients.chat("openrouter", "vendor/paid-model", [{"role": "user", "content": "hello"}])
    assert calls == []


def test_openai_compatible_response_parsing_and_request_shape(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "test-key-not-a-real-credential")
    captured = {}

    def fake_request(url, **kwargs):
        captured["url"] = url
        captured.update(kwargs)
        return {"id": "req-1", "choices": [{"message": {"content": "hello"}}], "usage": {"total_tokens": 7}}, "header-id", 12

    monkeypatch.setattr(provider_clients, "_json_request", fake_request)
    result = provider_clients.chat("groq", "llama-3.3-70b-versatile", [{"role": "user", "content": "hello"}])
    assert result.text == "hello"
    assert result.request_id == "header-id"
    assert result.usage["total_tokens"] == 7
    assert captured["url"].endswith("/chat/completions")
    assert captured["body"]["model"] == "llama-3.3-70b-versatile"
    assert captured["body"]["stream"] is False


def test_user_reviewed_config_entry_is_required_for_new_provider(monkeypatch):
    monkeypatch.setenv("ZAI_API_KEY", "test-key-not-a-real-credential")
    calls = []

    def fake_request(url, **kwargs):
        calls.append(url)
        return {"choices": [{"message": {"content": "plan"}}]}, None, 5

    monkeypatch.setattr(provider_clients, "_json_request", fake_request)
    reviewed = {
        "approved_model_catalog": [{
            "provider": "zai", "model": "glm-free-reviewed",
            "pricing_status": "zero", "free_eligibility": "user_verified", "approval_source": "user",
        }]
    }
    result = provider_clients.chat("zai", "glm-free-reviewed", [{"role": "user", "content": "plan"}], config=reviewed)
    assert result.text == "plan"
    assert len(calls) == 1


def test_http_error_bodies_are_not_retained():
    from urllib.error import HTTPError

    error = provider_clients._error("groq", HTTPError("https://example.invalid", 403, "forbidden", {}, None))
    assert error.category == "authentication"
    assert "body omitted" in str(error)
    assert "user prompt" not in str(error)
