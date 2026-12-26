"""Focused offline regression tests for cloud reliability, token-depletion failover, and handoff."""
from __future__ import annotations

import io
import json
import urllib.error
from pathlib import Path
from types import SimpleNamespace

import pytest

import acp_provider_bridge
import cooldown_manager
import orchestrator
import orchestrator_proxy
import orchestrator_runtime
import provider_policy


class _FakeHTTPResponse:
    def __init__(self, body: dict, status: int = 200):
        self._raw = json.dumps(body).encode("utf-8")
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None

    def read(self):
        return self._raw


def _http_error(url: str, code: int, body: dict | str, headers: dict | None = None, reason: str = "Error") -> urllib.error.HTTPError:
    raw = json.dumps(body).encode("utf-8") if isinstance(body, dict) else body.encode("utf-8")
    return urllib.error.HTTPError(url, code, reason, headers or {}, io.BytesIO(raw))


def test_is_local_model_excludes_cloud_qwen_and_allows_ollama():
    assert cooldown_manager.is_local_model("qwen/qwen3-32b") is False
    assert cooldown_manager.is_local_model("qwen/qwen3-32b", "groq") is False
    assert cooldown_manager.is_local_model("cline-ollama-qwen", "ollama") is True
    assert cooldown_manager.is_local_model("ollama") is True
    assert orchestrator.is_local_model_route("qwen/qwen3-32b", "groq") is False
    assert orchestrator.is_local_model_route("cline-ollama-qwen", "ollama") is True


def test_sort_agents_for_intent_honors_explicit_preferred_agent_and_max_tier():
    agents = [
        {
            "name": "cline-free-router",
            "type": "cline_cli",
            "args": ["cline", "--provider", "openrouter", "--model", "openrouter/free"],
        },
        {
            "name": "cline-groq-llama3",
            "type": "cline_cli",
            "args": ["cline", "--provider", "groq", "--model", "llama-3.3-70b-versatile"],
        },
        {
            "name": "cline-cloudflare-glm47-flash",
            "type": "cline_cli",
            "provider": "cloudflare",
            "model": "@cf/zai-org/glm-4.7-flash",
            "args": ["cline", "--provider", "openai-compatible", "--model", "@cf/zai-org/glm-4.7-flash"],
        },
        {
            "name": "cline-gemini-flash",
            "type": "cline_cli",
            "args": ["cline", "--provider", "gemini", "--model", "gemini-3.5-flash-lite"],
        },
        {
            "name": "cline-nemotron-ultra",
            "type": "cline_cli",
            "args": ["cline", "--provider", "openrouter", "--model", "nvidia/nemotron-3-ultra-550b-a55b:free"],
        },
    ]

    ordered = orchestrator.sort_agents_for_intent(
        agents,
        "code_generation",
        preferred_agent="cline-cloudflare-glm47-flash",
    )
    assert ordered[0]["name"] == "cline-cloudflare-glm47-flash"

    ordered_max = orchestrator.sort_agents_for_intent(
        agents,
        "architecture",
        optimize_tier="max",
    )
    assert [a["name"] for a in ordered_max] == [
        "cline-gemini-flash",
        "cline-groq-llama3",
        "cline-cloudflare-glm47-flash",
        "cline-nemotron-ultra",
        "cline-free-router",
    ]


def test_partial_edit_with_429_and_503_trips_circuit_breaker_and_writes_handoff_checkpoint(tmp_path):
    for code, err_cat, err_summary in (
        (429, "rate_limit", "OpenRouter HTTP 429: rate limit exceeded"),
        (503, "transient_server_error", "Groq HTTP 503: upstream overloaded"),
    ):
        cb_path = tmp_path / f"cb_{code}.json"
        store = orchestrator_runtime.CircuitBreakerStore(cb_path)
        state = {
            "original_task": "Implement feature X and verify tests",
            "attempts": [],
            "exhausted_provider_pools": [],
        }
        attempt = {
            "agent": "cline-free-router",
            "provider": "openrouter",
            "model_id": "openrouter/free",
            "response": "Completed parser scaffolding.\nORCHESTRATOR_STATUS: HANDOFF",
            "error_category": err_cat,
            "error_summary": err_summary,
            "status_code": code,
            "retry_after": None,
            "finish_reason": "stop",
            "staged_files": [str(tmp_path / "feature_x.py")],
        }
        agent = {
            "name": "cline-free-router",
            "type": "cline_cli",
            "args": ["cline", "--provider", "openrouter", "--model", "openrouter/free"],
        }
        final_outcome, _final_err, handoff_note, recorded = orchestrator.record_attempt_failure_and_checkpoint(
            state=state,
            attempt=attempt,
            agent=agent,
            result={"stderr": [err_summary]},
            outcome="provider_failure",
            classification_error=err_summary,
            has_workspace_changes=True,
            change_desc="modified feature_x.py",
            is_uncertain=False,
            had_tool_approval=False,
            staged_files=[str(tmp_path / "feature_x.py")],
            auto_approve=True,
            enable_midstream_relay=True,
            enable_circuit_breaker=True,
            circuit_store=store,
            exhausted_provider_pools=set(),
            quota_group="openrouter-account",
            attempt_baseline_workspace={"content_hashes": {"feature_x.py": "aaa"}},
            post_attempt_workspace={"content_hashes": {"feature_x.py": "bbb"}},
            target_file=tmp_path / "feature_x.py",
            ui_mode=True,
        )

        assert recorded is True
        assert final_outcome == "handoff"
        assert attempt["outcome"] == "handoff"
        assert attempt["original_outcome"] == "provider_failure"
        assert attempt["provider_diagnostic"]
        is_open, reason = store.is_open("openrouter", "openrouter/free", "openrouter-account")
        assert is_open is True
        assert reason is not None

        cp = state["handoff_checkpoint"]
        assert cp["goal"] == "Implement feature X and verify tests"
        assert "Completed parser scaffolding." in cp["completed_steps"]
        assert any(f["path"].endswith("feature_x.py") and f["status"] == "staged" for f in cp["files_modified_or_staged"])
        assert cp["remaining_work"]
        assert str(code) in cp["last_failure_reason"]

        model_b_prompt = orchestrator.compose_prompt(
            "Continue task",
            [attempt],
            {"status": "M feature_x.py", "diff_stat": "", "diff": ""},
            tmp_path,
            original_task=state["original_task"],
            handoff_note=handoff_note,
            handoff_checkpoint=cp,
        )
        assert "[STRUCTURED HANDOFF CHECKPOINT]" in model_b_prompt
        assert "[staged]" in model_b_prompt
        assert "feature_x.py" in model_b_prompt


@pytest.mark.parametrize("finish_reason", ["length", "MAX_TOKENS"])
def test_finish_reason_length_triggers_handoff_not_complete(monkeypatch, tmp_path, finish_reason):
    # 1. Orchestrator classifier must always hand off on length/MAX_TOKENS even if response says COMPLETE.
    outcome, reason = orchestrator.classify_agent_response(
        "def foo():\n    return 1\nORCHESTRATOR_STATUS: COMPLETE",
        "end_turn",
        [],
        finish_reason=finish_reason,
    )
    assert outcome == "handoff"
    assert reason and finish_reason.lower() in reason.lower()

    # 2. Bridge must NOT apply half-file edits and must emit ORCHESTRATOR_STATUS: HANDOFF.
    monkeypatch.setenv("ORCHESTRATOR_STAGED_REVIEW", "0")
    monkeypatch.setattr(
        acp_provider_bridge,
        "call_provider_messages",
        lambda *_args, **_kwargs: acp_provider_bridge.ProviderCallResult(
            text="### FILE: partial.py\n```python\ndef broken(\n",
            usage={"total_tokens": 4096},
            finish_reason=finish_reason,
            status_code=200,
            provider="openrouter",
            model="openrouter/free",
        ),
    )
    server = acp_provider_bridge.ACPBridgeServer("openrouter", "openrouter/free")
    server.cwd = tmp_path
    out = server.handle_prompt("Create a file named partial.py with a function.")
    assert "ORCHESTRATOR_STATUS: HANDOFF" in out
    assert "ORCHESTRATOR_STATUS: COMPLETE" not in out
    assert not (tmp_path / "partial.py").exists()
    assert server.last_call_meta["token_depleted"] is True
    assert server.last_call_meta["finish_reason"] == finish_reason


def test_http_retries_only_transient_5xx_and_fails_over_immediately_on_401_402_403_404_429(monkeypatch, tmp_path):
    store = orchestrator_runtime.CircuitBreakerStore(tmp_path / "cb.json")
    monkeypatch.setattr(acp_provider_bridge, "_CIRCUIT_STORE", store)
    monkeypatch.setattr(acp_provider_bridge, "authorize_model_request", lambda *_args: SimpleNamespace(eligible=True))
    sleeps = []
    monkeypatch.setattr(acp_provider_bridge, "_retry_sleep", lambda s: sleeps.append(s))

    # Transient 503 retries twice then succeeds.
    calls = {"n": 0}

    def fake_503_then_ok(req, timeout=30):
        calls["n"] += 1
        if calls["n"] <= 2:
            raise _http_error(req.full_url, 503, {"error": {"message": "overloaded"}})
        return _FakeHTTPResponse({"choices": [{"message": {"content": "recovered"}, "finish_reason": "stop"}]})

    monkeypatch.setattr(acp_provider_bridge.urllib.request, "urlopen", fake_503_then_ok)
    res_ok = acp_provider_bridge.call_openai_compatible(
        "https://provider.invalid/chat/completions",
        "m",
        [{"role": "user", "content": "hi"}],
        "sk-secret-value-1234567890",
        provider="groq",
    )
    assert res_ok.ok and res_ok.text == "recovered"
    assert calls["n"] == 3
    assert len(sleeps) == 2

    # 401/402/404/429 (no Retry-After) fail over immediately with 0 retries and sanitized body preserved.
    for code, expected_cat in ((401, "auth_error"), (402, "quota_exhausted"), (404, "model_not_found"), (429, "rate_limit")):
        store.reset_all()
        sleeps.clear()
        calls["n"] = 0

        def fake_immediate(req, timeout=30, _code=code):
            calls["n"] += 1
            raise _http_error(req.full_url, _code, {"error": {"message": f"upstream detail {_code} Bearer sk-secret-123456789012345"}})

        monkeypatch.setattr(acp_provider_bridge.urllib.request, "urlopen", fake_immediate)
        res_err = acp_provider_bridge.call_openai_compatible(
            "https://provider.invalid/chat/completions",
            "m",
            [{"role": "user", "content": "hi"}],
            "sk-secret-123456789012345",
            provider="groq",
        )
        assert not res_err.ok
        assert calls["n"] == 1
        assert sleeps == []
        assert res_err.status_code == code
        assert res_err.error_category == expected_cat
        assert f"upstream detail {code}" in (res_err.error_summary or "")
        assert "sk-secret-123456789012345" not in (res_err.error_summary or "")

    # 429 with Retry-After: 1 retries exactly once.
    store.reset_all()
    sleeps.clear()
    calls["n"] = 0

    def fake_429_short(req, timeout=30):
        calls["n"] += 1
        if calls["n"] == 1:
            raise _http_error(req.full_url, 429, {"error": {"message": "slow down"}}, headers={"Retry-After": "1"})
        return _FakeHTTPResponse({"choices": [{"message": {"content": "ok-after-wait"}, "finish_reason": "stop"}]})

    monkeypatch.setattr(acp_provider_bridge.urllib.request, "urlopen", fake_429_short)
    res_ra = acp_provider_bridge.call_openai_compatible(
        "https://provider.invalid/chat/completions",
        "m",
        [{"role": "user", "content": "hi"}],
        "key",
        provider="groq",
    )
    assert res_ra.ok and res_ra.text == "ok-after-wait"
    assert calls["n"] == 2
    assert sleeps == [1.0]


def test_openrouter_never_clears_cooldown_on_error(monkeypatch, tmp_path):
    store = orchestrator_runtime.CircuitBreakerStore(tmp_path / "cb.json")
    monkeypatch.setattr(acp_provider_bridge, "_CIRCUIT_STORE", store)
    cleared = []
    monkeypatch.setattr(acp_provider_bridge, "clear_provider_cooldowns", lambda *a, **kw: cleared.append((a, kw)))
    monkeypatch.setattr(
        acp_provider_bridge,
        "call_openai_compatible",
        lambda *_a, **_kw: acp_provider_bridge.ProviderCallResult(
            status_code=429,
            error_category="rate_limit",
            error_summary="OpenRouter HTTP 429: rate limited",
            provider="openrouter",
            model="nvidia/nemotron-3-ultra-550b-a55b:free",
        ),
    )

    res = acp_provider_bridge.call_openrouter("nvidia/nemotron-3-ultra-550b-a55b:free", "hi", "key")
    assert not res.ok
    assert res.status_code == 429
    assert cleared == []


def test_quota_detector_avoids_prose_false_positives_and_catches_structured_errors():
    assert not orchestrator.is_quota_or_provider_failure("Explain how an api key works in authentication flows.")
    assert not orchestrator.is_quota_or_provider_failure("The variable has insufficient precision for float32.")
    assert orchestrator.is_quota_or_provider_failure("", error_category="rate_limit")
    assert orchestrator.is_quota_or_provider_failure("", status_code=402)
    assert orchestrator.is_quota_or_provider_failure("HTTP 503 Service Unavailable")
    assert orchestrator.is_quota_or_provider_failure("[PROVIDER_ERROR category=auth_error status=401] bad key")


def test_proxy_conversation_history_and_relay_no_double_injection():
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "turn 1 question"},
        {"role": "assistant", "content": "turn 1 answer"},
        {"role": "user", "content": "turn 2 question"},
    ]
    history = orchestrator_proxy._extract_conversation_history(messages, latest_user_prompt="turn 2 question")
    assert history == [
        {"role": "user", "content": "turn 1 question"},
        {"role": "assistant", "content": "turn 1 answer"},
    ]

    partial = "UNIQUE_PARTIAL_MARKER_9911"
    relay_msgs = orchestrator_proxy.build_relay_messages(messages, partial)
    occurrences = sum(str(m.get("content", "")).count(partial) for m in relay_msgs)
    assert occurrences == 1
    assert relay_msgs[-1]["role"] == "assistant"
    assert relay_msgs[-1]["content"] == partial


def test_config_copilot_enabled_after_gemini_deprecated_models_removed_and_single_store(tmp_path, monkeypatch):
    root = Path(__file__).resolve().parent.parent
    cfg = json.loads((root / "config.json").read_text(encoding="utf-8"))
    copilot = next(a for a in cfg["agents"] if a["name"] == "copilot")
    assert copilot["enabled"] is True
    assert {"--acp", "--disable-builtin-mcps"} <= set(copilot["args"])
    names = [a["name"] for a in cfg["agents"]]
    assert names.index("copilot") == names.index("cline-gemini-flash") + 1
    # The balance is looked up at run time. Written here, it would keep the route open after the credits ran out.
    assert not {"included_allowance_verified", "remaining_included_requests"} & set(copilot)
    funded = {**copilot, "included_allowance_verified": True, "remaining_included_requests": 5}
    enabled = [funded if a is copilot else a for a in cfg["agents"] if a["enabled"]]
    for intent in ("code_generation", "debugging", "refactoring", "testing", "architecture"):
        order = [a["name"] for a in orchestrator.sort_agents_for_intent(enabled, intent)]
        assert order == [
            "cline-gemini-flash",
            "copilot",
            "cline-groq-llama3",
            "cline-cloudflare-glm47-flash",
            "cline-nvidia-evaluation",
            "cline-free-router",
            "cline-cohere-direct",
            "cline-ollama-vega",
            "cline-ollama-coder",
            "cline-ollama-qwen",
        ]
    chosen = orchestrator.sort_agents_for_intent(enabled, "code_generation", preferred_agent="copilot")
    assert chosen[0]["name"] == "copilot"
    disabled = {a["name"] for a in cfg["agents"] if not a["enabled"]}
    assert "cline-zai-glm" in disabled
    zai = next(a for a in cfg["agents"] if a["name"] == "cline-zai-glm")
    assert zai["enabled"] is False
    cohere = next(a for a in cfg["agents"] if a["name"] == "cline-cohere-direct")
    assert cohere["enabled"] is True
    assert "north-mini-code-1-0" in cohere["args"]
    assert "command-r-08-2024" not in cohere["args"]
    assert provider_policy.evaluate_route(cohere).eligible is True
    gemini_agent = next(a for a in cfg["agents"] if a["name"] == "cline-gemini-flash")
    assert "gemini-3.5-flash-lite" in gemini_agent["args"]

    # Cloudflare route resolves policy_provider == "cloudflare" even though provider == "openai-compatible".
    cf_agent = next(a for a in cfg["agents"] if a["name"] == "cline-cloudflare-glm47-flash")
    canonical = provider_policy.parse_canonical_cline_route(cf_agent)
    assert canonical.valid is True
    assert canonical.provider == "openai-compatible"
    assert canonical.policy_provider == "cloudflare"

    # Deprecated/non-existent models removed from APPROVED_FREE_MODELS.
    gemini_models = provider_policy.APPROVED_FREE_MODELS["gemini"]
    groq_models = provider_policy.APPROVED_FREE_MODELS["groq"]
    for bad in ("gemini-1.5-flash", "gemini-2.5-flash", "gemini-2.5-flash-lite", "gemini-helium"):
        assert bad not in gemini_models
    for current in ("gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.5-flash-lite"):
        assert current in gemini_models
        decision = provider_policy.evaluate_route({
            "name": f"gemini-{current}",
            "type": "cline_cli",
            "args": ["--provider", "gemini", "--model", current],
        })
        assert decision.eligible is True
    assert "qwen/qwen3.8-27b" not in groq_models

    # Single persistent cooldown store. Production keeps it in state/, and conftest.py moves it to a temp folder,
    # so this must not depend on a state/ folder in the checkout.
    live_file = root / "state" / "circuit_breakers.json"
    assert cooldown_manager.STATE_FILE == orchestrator_runtime.DEFAULT_CIRCUIT_BREAKERS_PATH == live_file
    fresh_file = tmp_path / "clean-checkout" / "state" / "circuit_breakers.json"
    monkeypatch.setattr(cooldown_manager, "_store", orchestrator_runtime.CircuitBreakerStore(fresh_file))
    cooldown_manager.record_failure("test-single-store", "groq", "HTTP 429 rate limit")
    assert "test-single-store" in fresh_file.read_text(encoding="utf-8")  # the missing folder was created
    assert cooldown_manager.is_in_cooldown("test-single-store", "groq")[0]
    assert [p for p in (tmp_path / "clean-checkout").rglob("*") if p.is_file()] == [fresh_file]
    # The running app may update its own files meanwhile, so look for this test's entry and not at their dates.
    for real_file in (live_file, root / "logs" / "cooldown_state.json"):
        assert not real_file.exists() or "test-single-store" not in real_file.read_text(encoding="utf-8")
