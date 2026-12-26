"""Offline regression tests for deterministic provider-tier priority in sort_agents_for_intent().

All tests use mocks/fixtures only. No live network requests or model inference.
"""
from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import orchestrator
from orchestrator import sort_agents_for_intent, _agent_provider_tier


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

def _openrouter_agent(name: str, model: str = "openrouter/free") -> dict:
    return {
        "name": name,
        "type": "cline_cli",
        "args": ["cline", "--provider", "openrouter", "--model", model],
    }


def _groq_agent(name: str = "cline-groq-llama3") -> dict:
    return {
        "name": name,
        "type": "cline_cli",
        "args": ["cline", "--provider", "groq", "--model", "openai/gpt-oss-120b"],
    }


def _gemini_agent(name: str = "cline-gemini-flash") -> dict:
    return {
        "name": name,
        "type": "cline_cli",
        "args": ["cline", "--provider", "gemini", "--model", "gemini-3.5-flash-lite"],
    }


def _cohere_agent(name: str = "cline-cohere-direct") -> dict:
    return {
        "name": name,
        "type": "cline_cli",
        "args": ["cline", "--provider", "cohere", "--model", "north-mini-code-1-0"],
    }


def _cloudflare_agent(name: str = "cline-cloudflare-glm47") -> dict:
    return {
        "name": name,
        "type": "cline_cli",
        "args": ["cline", "--provider", "openai-compatible", "--model", "@cf/zai-org/glm-4.7-flash"],
    }


def _copilot_agent(verified: bool = True, remaining: int = 5) -> dict:
    agent: dict = {"name": "copilot", "type": "acp", "command": "copilot.exe"}
    if verified:
        agent["included_allowance_verified"] = True
        agent["remaining_included_requests"] = remaining
    return agent


def _nvidia_nim_agent(name: str = "cline-nvidia-evaluation") -> dict:
    return {
        "name": name,
        "type": "cline_cli",
        "args": ["cline", "--provider", "nvidia", "--model", "nvidia/nemotron-3.5-super-vl-120b-a12b"],
    }


def _ollama_agent(name: str, model: str) -> dict:
    return {
        "name": name,
        "type": "cline_cli",
        "local_only": True,
        "zero_cost_only": True,
        "args": ["cline", "--provider", "ollama", "--model", model],
    }


def _zai_agent() -> dict:
    return {
        "name": "cline-zai",
        "type": "cline_cli",
        "args": ["cline", "--provider", "zai", "--model", "glm-4.5-flash"],
    }


def _requesty_agent() -> dict:
    return {
        "name": "cline-requesty",
        "type": "cline_cli",
        "args": ["cline", "--provider", "requesty", "--model", "some-model"],
    }


def _siliconflow_agent() -> dict:
    return {
        "name": "cline-siliconflow",
        "type": "cline_cli",
        "args": ["cline", "--provider", "siliconflow", "--model", "some-model"],
    }


def _kiro_agent() -> dict:
    return {"name": "kiro", "type": "acp", "command": "kiro-cli.exe"}


def _sorted_names(agents, intent="code_generation"):
    return [a["name"] for a in sort_agents_for_intent(agents, intent)]


# ---------------------------------------------------------------------------
# Tier assignment tests (Best Models First)
# ---------------------------------------------------------------------------

def test_tier_gemini_and_copilot_are_tier1():
    assert _agent_provider_tier(_gemini_agent()) == (1, 0)
    assert _agent_provider_tier(_copilot_agent()) == (1, 1)


def test_tier_direct_cloud_providers_are_tier2():
    assert _agent_provider_tier(_groq_agent()) == (2, 0)
    assert _agent_provider_tier(_cloudflare_agent()) == (2, 1)
    assert _agent_provider_tier(_nvidia_nim_agent()) == (2, 2)


def test_tier_openrouter_cohere_zai_are_tier3():
    assert _agent_provider_tier(_openrouter_agent("cline-nemotron-ultra")) == (3, 0)
    assert _agent_provider_tier(_openrouter_agent("cline-free-router")) == (3, 1)
    assert _agent_provider_tier(_openrouter_agent("cline-other-or")) == (3, 2)
    assert _agent_provider_tier(_cohere_agent()) == (3, 3)
    assert _agent_provider_tier(_zai_agent()) == (3, 4)


def test_tier_ollama_agents_are_tier4():
    assert _agent_provider_tier(_ollama_agent("cline-ollama-vega", "vega:latest")) == (4, 0)
    assert _agent_provider_tier(_ollama_agent("cline-ollama-coder", "qwen2.5-coder-backup:3b")) == (4, 1)
    assert _agent_provider_tier(_ollama_agent("cline-ollama-qwen", "qwen2.5:3b")) == (4, 2)


def test_tier_excluded_providers_are_tier5():
    assert _agent_provider_tier(_kiro_agent())[0] == 5
    assert _agent_provider_tier(_requesty_agent())[0] == 5
    assert _agent_provider_tier(_siliconflow_agent())[0] == 5


# ---------------------------------------------------------------------------
# Ordering tests: Best Models First
# ---------------------------------------------------------------------------

def test_gemini_and_copilot_always_before_groq_cloudflare_nvidia():
    agents = [
        _nvidia_nim_agent(),
        _cloudflare_agent(),
        _groq_agent(),
        _copilot_agent(),
        _gemini_agent(),
    ]
    assert _sorted_names(agents) == [
        "cline-gemini-flash",
        "copilot",
        "cline-groq-llama3",
        "cline-cloudflare-glm47",
        "cline-nvidia-evaluation",
    ]


def test_tier2_before_tier3_openrouter_cohere_zai():
    agents = [
        _zai_agent(),
        _cohere_agent(),
        _openrouter_agent("cline-free-router"),
        _nvidia_nim_agent(),
        _cloudflare_agent(),
        _groq_agent(),
    ]
    assert _sorted_names(agents) == [
        "cline-groq-llama3",
        "cline-cloudflare-glm47",
        "cline-nvidia-evaluation",
        "cline-free-router",
        "cline-cohere-direct",
        "cline-zai",
    ]


# ---------------------------------------------------------------------------
# Historical performance cannot violate tier priority
# ---------------------------------------------------------------------------

def test_high_performance_cannot_violate_tier_priority():
    """An agent with perfect historical success in a lower tier cannot outrank a higher tier."""
    cf = _cloudflare_agent()
    or_agent = _openrouter_agent("cline-free-router")
    groq = _groq_agent()
    gemini = _gemini_agent()
    copilot = _copilot_agent()

    class _FakeRuntime:
        @staticmethod
        def performance_summary(_dir):
            return {"routes": [
                {"route": "cloudflare / @cf/zai-org/glm-4.7-flash", "success_rate": 1.0},
                {"route": "openrouter / openrouter/free", "success_rate": 1.0},
                {"route": "groq / openai/gpt-oss-120b", "success_rate": 1.0},
            ]}

    with patch.object(orchestrator, "orchestrator_runtime", _FakeRuntime()):
        names = _sorted_names([cf, or_agent, groq, copilot, gemini])

    assert names == [
        "cline-gemini-flash",
        "copilot",
        "cline-groq-llama3",
        "cline-cloudflare-glm47",
        "cline-free-router",
    ]


# ---------------------------------------------------------------------------
# Copilot tier placement (eligibility is gated by filter_zero_cost_agents)
# ---------------------------------------------------------------------------

def test_copilot_sorts_immediately_after_gemini_and_before_groq_and_cloudflare():
    verified = _copilot_agent(verified=True, remaining=10)
    gemini = _gemini_agent()
    groq = _groq_agent()
    cf = _cloudflare_agent()
    names = _sorted_names([cf, groq, verified, gemini])
    assert names == ["cline-gemini-flash", "copilot", "cline-groq-llama3", "cline-cloudflare-glm47"]


# ---------------------------------------------------------------------------
# Blocked/unknown providers remain Tier 5
# ---------------------------------------------------------------------------

def test_blocked_providers_sort_after_all_approved_tiers():
    agents = [
        _requesty_agent(),
        _siliconflow_agent(),
        _zai_agent(),
        _groq_agent(),
        _openrouter_agent("cline-free-router"),
    ]
    names = _sorted_names(agents)
    approved_idx = max(
        names.index("cline-groq-llama3"),
        names.index("cline-free-router"),
        names.index("cline-zai"),
    )
    for blocked in ("cline-requesty", "cline-siliconflow"):
        assert names.index(blocked) > approved_idx


# ---------------------------------------------------------------------------
# Ollama ordering: vega:latest -> qwen2.5-coder-backup:3b -> qwen2.5:3b
# ---------------------------------------------------------------------------

def test_ollama_ordering_vega_coder_qwen():
    vega = _ollama_agent("cline-ollama-vega", "vega:latest")
    qwen = _ollama_agent("cline-ollama-qwen", "qwen2.5:3b")
    coder = _ollama_agent("cline-ollama-coder", "qwen2.5-coder-backup:3b")
    assert _sorted_names([coder, qwen, vega]) == [
        "cline-ollama-vega",
        "cline-ollama-coder",
        "cline-ollama-qwen",
    ]


def test_ollama_agents_sort_after_all_cloud_tiers():
    vega = _ollama_agent("cline-ollama-vega", "vega:latest")
    cohere = _cohere_agent()
    or_agent = _openrouter_agent("cline-free-router")
    names = _sorted_names([vega, cohere, or_agent])
    assert names.index("cline-free-router") < names.index("cline-cohere-direct") < names.index("cline-ollama-vega")


# ---------------------------------------------------------------------------
# Intent tie-breaking and OpenRouter named order
# ---------------------------------------------------------------------------

def test_intent_does_not_override_provider_tier():
    cohere = _cohere_agent()
    gemini = _gemini_agent()
    groq = _groq_agent()
    for intent in ("debugging", "architecture", "testing", "code_generation"):
        names = _sorted_names([cohere, groq, gemini], intent=intent)
        assert names == ["cline-gemini-flash", "cline-groq-llama3", "cline-cohere-direct"]


def test_openrouter_named_routes_keep_deterministic_order():
    free_router = _openrouter_agent("cline-free-router")
    nemotron = _openrouter_agent("cline-nemotron-ultra", "nvidia/nemotron-3-ultra-550b-a55b:free")
    names = _sorted_names([free_router, nemotron], intent="code_generation")
    assert names == ["cline-nemotron-ultra", "cline-free-router"]


# ---------------------------------------------------------------------------
# Shared quota exhaustion: OpenRouter pool still enforced
# ---------------------------------------------------------------------------

def test_shared_quota_pool_key_openrouter():
    agent = {
        "type": "cline_cli",
        "args": ["cline", "--provider", "openrouter", "--model", "openrouter/free"],
    }
    assert orchestrator.provider_pool_key(agent) == "openrouter"


def test_shared_quota_pool_key_groq():
    agent = {
        "type": "cline_cli",
        "args": ["cline", "--provider", "groq", "--model", "openai/gpt-oss-120b"],
    }
    assert orchestrator.provider_pool_key(agent) == "groq"


def test_is_shared_provider_pool_failure_openrouter():
    assert orchestrator.is_shared_provider_pool_failure("free-models-per-day limit reached")
    assert orchestrator.is_shared_provider_pool_failure("error 3036")
    assert not orchestrator.is_shared_provider_pool_failure("context window exceeded")


# ---------------------------------------------------------------------------
# Full mixed lineup: complete tier ordering
# ---------------------------------------------------------------------------

def test_full_lineup_tier_order():
    """All tiers present: verify strict Best-Models-First ordering across the full lineup."""
    agents = [
        _ollama_agent("cline-ollama-coder", "qwen2.5-coder-backup:3b"),
        _kiro_agent(),
        _cloudflare_agent(),
        _copilot_agent(verified=True, remaining=5),
        _groq_agent(),
        _openrouter_agent("cline-nemotron-ultra", "nvidia/nemotron-3-ultra-550b-a55b:free"),
        _ollama_agent("cline-ollama-vega", "vega:latest"),
        _gemini_agent(),
        _openrouter_agent("cline-free-router"),
        _nvidia_nim_agent(),
        _cohere_agent(),
        _ollama_agent("cline-ollama-qwen", "qwen2.5:3b"),
        _zai_agent(),
    ]
    assert _sorted_names(agents) == [
        "cline-gemini-flash",
        "copilot",
        "cline-groq-llama3",
        "cline-cloudflare-glm47",
        "cline-nvidia-evaluation",
        "cline-nemotron-ultra",
        "cline-free-router",
        "cline-cohere-direct",
        "cline-zai",
        "cline-ollama-vega",
        "cline-ollama-coder",
        "cline-ollama-qwen",
        "kiro",
    ]
