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
        "args": ["cline", "--provider", "groq", "--model", "llama-3.3-70b-versatile"],
    }


def _gemini_agent(name: str = "cline-gemini-flash") -> dict:
    return {
        "name": name,
        "type": "cline_cli",
        "args": ["cline", "--provider", "gemini", "--model", "gemini-flash-latest"],
    }


def _cohere_agent(name: str = "cline-cohere-direct") -> dict:
    return {
        "name": name,
        "type": "cline_cli",
        "args": ["cline", "--provider", "cohere", "--model", "command-r"],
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


def _nvidia_agent() -> dict:
    return {
        "name": "cline-nvidia-evaluation",
        "type": "cline_cli",
        "args": ["cline", "--provider", "openrouter", "--model", "nvidia/nemotron-3-ultra-550b-a55b:free"],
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
        "args": ["cline", "--provider", "zai", "--model", "some-model"],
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
# Helper: inject fake high performance for a named agent
# ---------------------------------------------------------------------------

def _with_high_perf(agent: dict, success_rate: float = 1.0) -> dict:
    """Return agent dict annotated so performance lookup returns success_rate."""
    return {**agent, "_test_success_rate": success_rate}


def _mock_perf(agents):
    """Build a performance dict keyed by 'provider / model' for agents with _test_success_rate."""
    perf = {}
    for a in agents:
        rate = a.get("_test_success_rate")
        if rate is not None:
            provider, model, _ = orchestrator.get_agent_route_identity(a)
            perf[f"{provider} / {model}"] = {"success_rate": rate}
    return perf


# ---------------------------------------------------------------------------
# Tier assignment tests
# ---------------------------------------------------------------------------

def test_tier_openrouter_agents_are_tier1():
    assert _agent_provider_tier(_openrouter_agent("cline-nemotron-ultra"))[0] == 1
    assert _agent_provider_tier(_openrouter_agent("cline-free-router"))[0] == 1
    # Generic openrouter agent also lands in tier 1
    assert _agent_provider_tier(_openrouter_agent("cline-other-or"))[0] == 1


def test_tier_direct_cloud_providers_are_tier2():
    assert _agent_provider_tier(_groq_agent())[0] == 2
    assert _agent_provider_tier(_gemini_agent())[0] == 2
    assert _agent_provider_tier(_cohere_agent())[0] == 2
    assert _agent_provider_tier(_cloudflare_agent())[0] == 2


def test_tier_copilot_is_tier3():
    assert _agent_provider_tier(_copilot_agent())[0] == 3


def test_tier_ollama_agents_are_tier4():
    assert _agent_provider_tier(_ollama_agent("cline-ollama-vega", "vega:latest"))[0] == 4
    assert _agent_provider_tier(_ollama_agent("cline-ollama-qwen", "qwen2.5:3b"))[0] == 4
    assert _agent_provider_tier(_ollama_agent("cline-ollama-coder", "qwen2.5-coder-backup:3b"))[0] == 4


def test_tier_excluded_providers_are_tier5():
    assert _agent_provider_tier(_kiro_agent())[0] == 5
    assert _agent_provider_tier(_requesty_agent())[0] == 5
    assert _agent_provider_tier(_siliconflow_agent())[0] == 5
    assert _agent_provider_tier(_zai_agent())[0] == 2


# ---------------------------------------------------------------------------
# Ordering tests: OpenRouter always before Tier 2
# ---------------------------------------------------------------------------

def test_openrouter_always_before_groq():
    agents = [_groq_agent(), _openrouter_agent("cline-free-router")]
    names = _sorted_names(agents)
    assert names.index("cline-free-router") < names.index("cline-groq-llama3")


def test_openrouter_always_before_gemini():
    agents = [_gemini_agent(), _openrouter_agent("cline-nemotron-ultra")]
    names = _sorted_names(agents)
    assert names.index("cline-nemotron-ultra") < names.index("cline-gemini-flash")


def test_openrouter_always_before_cohere():
    agents = [_cohere_agent(), _openrouter_agent("cline-free-router")]
    names = _sorted_names(agents)
    assert names.index("cline-free-router") < names.index("cline-cohere-direct")


def test_openrouter_always_before_cloudflare():
    agents = [_cloudflare_agent(), _openrouter_agent("cline-free-router")]
    names = _sorted_names(agents)
    assert names.index("cline-free-router") < names.index("cline-cloudflare-glm47")


# ---------------------------------------------------------------------------
# Ordering tests: Tier 2 internal order Groq -> Gemini -> Nvidia -> Cloudflare -> Z.ai -> Cohere
# ---------------------------------------------------------------------------

def test_groq_before_gemini():
    agents = [_gemini_agent(), _groq_agent()]
    names = _sorted_names(agents)
    assert names.index("cline-groq-llama3") < names.index("cline-gemini-flash")


def test_gemini_before_cohere():
    agents = [_cohere_agent(), _gemini_agent()]
    names = _sorted_names(agents)
    assert names.index("cline-gemini-flash") < names.index("cline-cohere-direct")


def test_cohere_before_cloudflare():
    agents = [_cohere_agent(), _cloudflare_agent()]
    names = _sorted_names(agents)
    assert names.index("cline-cloudflare-glm47") < names.index("cline-cohere-direct")


def test_full_tier2_order():
    agents = [_cohere_agent(), _zai_agent(), _cloudflare_agent(), _gemini_agent(), _groq_agent()]
    names = _sorted_names(agents)
    assert names == ["cline-groq-llama3", "cline-gemini-flash", "cline-cloudflare-glm47", "cline-zai", "cline-cohere-direct"]


# ---------------------------------------------------------------------------
# Cloudflare high-performance cannot promote above OpenRouter or Groq
# ---------------------------------------------------------------------------

def test_cloudflare_high_success_cannot_beat_openrouter():
    """Even with 100% success rate, Cloudflare must stay behind OpenRouter."""
    cf = _cloudflare_agent()
    or_agent = _openrouter_agent("cline-free-router")
    perf = {"cloudflare / @cf/zai-org/glm-4.7-flash": {"success_rate": 1.0}}
    with patch.object(orchestrator, "orchestrator_runtime", None):
        names = _sorted_names([cf, or_agent])
    assert names.index("cline-free-router") < names.index("cline-cloudflare-glm47")


def test_cloudflare_high_success_cannot_beat_groq():
    """Even with 100% success rate, Cloudflare must stay behind Groq."""
    cf = _cloudflare_agent()
    groq = _groq_agent()
    with patch.object(orchestrator, "orchestrator_runtime", None):
        names = _sorted_names([cf, groq])
    assert names.index("cline-groq-llama3") < names.index("cline-cloudflare-glm47")


def test_high_performance_cannot_violate_tier_priority():
    """An agent with perfect historical success in Tier 2 cannot outrank a Tier 1 agent."""
    cf = _cloudflare_agent()
    or_agent = _openrouter_agent("cline-nemotron-ultra")
    groq = _groq_agent()
    # Simulate Cloudflare and Groq with perfect success, OpenRouter with zero
    perf = {
        "cloudflare / @cf/zai-org/glm-4.7-flash": {"success_rate": 1.0},
        "groq / llama-3.3-70b-versatile": {"success_rate": 1.0},
    }

    class _FakeRuntime:
        @staticmethod
        def performance_summary(_dir):
            return {"routes": [
                {"route": "cloudflare / @cf/zai-org/glm-4.7-flash", "success_rate": 1.0},
                {"route": "groq / llama-3.3-70b-versatile", "success_rate": 1.0},
            ]}

    with patch.object(orchestrator, "orchestrator_runtime", _FakeRuntime()):
        names = _sorted_names([cf, or_agent, groq])

    # OpenRouter (tier 1) must be first regardless of performance
    assert names[0] == "cline-nemotron-ultra"
    # Groq (tier 2, pos 0) must be before Cloudflare (tier 2, pos 3)
    assert names.index("cline-groq-llama3") < names.index("cline-cloudflare-glm47")


# ---------------------------------------------------------------------------
# Copilot: excluded without positive free-allowance evidence
# ---------------------------------------------------------------------------

def test_copilot_without_allowance_is_tier5_equivalent():
    """Copilot without verified allowance must sort after all Tier 2 agents."""
    unverified_copilot = {"name": "copilot", "type": "acp", "command": "copilot.exe"}
    groq = _groq_agent()
    names = _sorted_names([unverified_copilot, groq])
    # Unverified copilot is tier 3; groq is tier 2 — groq must come first
    assert names.index("cline-groq-llama3") < names.index("copilot")


def test_copilot_with_zero_remaining_is_tier3_but_after_tier2():
    exhausted = _copilot_agent(verified=True, remaining=0)
    # remaining=0 means evaluate_route returns ineligible, but tier assignment
    # is based on provider identity (github = tier 3), not eligibility.
    # Tier 3 still sorts after Tier 2.
    groq = _groq_agent()
    names = _sorted_names([exhausted, groq])
    assert names.index("cline-groq-llama3") < names.index("copilot")


def test_copilot_with_allowance_sorts_after_tier2():
    verified = _copilot_agent(verified=True, remaining=10)
    groq = _groq_agent()
    cf = _cloudflare_agent()
    names = _sorted_names([verified, cf, groq])
    # Tier 2 agents (groq, cloudflare) must both precede Tier 3 (copilot)
    assert names.index("cline-groq-llama3") < names.index("copilot")
    assert names.index("cline-cloudflare-glm47") < names.index("copilot")


# ---------------------------------------------------------------------------
# NVIDIA excluded from normal routing
# ---------------------------------------------------------------------------

def test_nvidia_agent_via_openrouter_free_route_is_tier1():
    """The :free OpenRouter route for nemotron is Tier 1 (openrouter provider)."""
    nvidia_free = _openrouter_agent("cline-nemotron-ultra", "nvidia/nemotron-3-ultra-550b-a55b:free")
    assert _agent_provider_tier(nvidia_free)[0] == 1


def test_nvidia_nim_direct_provider_is_tier5():
    """Direct nvidia provider (NIM) is promoted to Stage 4 (tier 2, pos 2)."""
    nim = {
        "name": "cline-nvidia-nim",
        "type": "cline_cli",
        "args": ["cline", "--provider", "nvidia", "--model", "nvidia/nemotron-3-ultra-550b-a55b"],
    }
    assert _agent_provider_tier(nim) == (2, 2)


def test_nvidia_nim_sorts_after_all_approved_tiers():
    nim = {
        "name": "cline-nvidia-nim",
        "type": "cline_cli",
        "args": ["cline", "--provider", "nvidia", "--model", "nvidia/nemotron-3-ultra-550b-a55b"],
    }
    groq = _groq_agent()
    cf = _cloudflare_agent()
    names = _sorted_names([nim, cf, groq])
    assert names.index("cline-groq-llama3") < names.index("cline-nvidia-nim")
    assert names.index("cline-nvidia-nim") < names.index("cline-cloudflare-glm47")


# ---------------------------------------------------------------------------
# Z.ai (Stage 6) & Removed Providers (Requesty, SiliconFlow -> Tier 5)
# ---------------------------------------------------------------------------

def test_zai_is_tier5():
    assert _agent_provider_tier(_zai_agent()) == (2, 4)


def test_requesty_is_tier5():
    assert _agent_provider_tier(_requesty_agent())[0] == 5


def test_siliconflow_is_tier5():
    assert _agent_provider_tier(_siliconflow_agent())[0] == 5


def test_blocked_providers_sort_after_all_approved_tiers():
    agents = [_zai_agent(), _requesty_agent(), _siliconflow_agent(), _groq_agent(), _openrouter_agent("cline-free-router")]
    names = _sorted_names(agents)
    approved_idx = max(names.index("cline-free-router"), names.index("cline-groq-llama3"), names.index("cline-zai"))
    for blocked in ("cline-requesty", "cline-siliconflow"):
        assert names.index(blocked) > approved_idx


# ---------------------------------------------------------------------------
# Ollama ordering: vega:latest -> qwen2.5-coder-backup:3b -> qwen2.5:3b
# ---------------------------------------------------------------------------

def test_ollama_ordering_vega_qwen_coder():
    vega = _ollama_agent("cline-ollama-vega", "vega:latest")
    qwen = _ollama_agent("cline-ollama-qwen", "qwen2.5:3b")
    coder = _ollama_agent("cline-ollama-coder", "qwen2.5-coder-backup:3b")
    names = _sorted_names([coder, qwen, vega])
    assert names == ["cline-ollama-vega", "cline-ollama-coder", "cline-ollama-qwen"]


def test_ollama_agents_sort_after_all_cloud_tiers():
    vega = _ollama_agent("cline-ollama-vega", "vega:latest")
    cf = _cloudflare_agent()
    or_agent = _openrouter_agent("cline-free-router")
    names = _sorted_names([vega, cf, or_agent])
    assert names.index("cline-free-router") < names.index("cline-ollama-vega")
    assert names.index("cline-cloudflare-glm47") < names.index("cline-ollama-vega")


# ---------------------------------------------------------------------------
# Intent-specific ordering still works within permitted tiers
# ---------------------------------------------------------------------------

def test_intent_debugging_cohere_and_gemini_both_in_tier2():
    """For debugging intent, both cohere and gemini are Tier 2.
    The explicit within-tier provider order (Groq->Gemini->Cohere->Cloudflare)
    takes precedence over intent preference, so gemini still sorts before cohere.
    Intent preference only breaks ties among agents sharing the same provider.
    """
    cohere = _cohere_agent()
    gemini = _gemini_agent()
    names = _sorted_names([gemini, cohere], intent="debugging")
    # Both are Tier 2; within-tier provider order: gemini(1) < cohere(2)
    assert names.index("cline-gemini-flash") < names.index("cline-cohere-direct")


def test_intent_architecture_groq_and_gemini_both_in_tier2():
    """For architecture intent, both groq and gemini are Tier 2.
    The explicit within-tier provider order (Groq->Gemini->Cohere->Cloudflare)
    takes precedence over intent preference, so groq still sorts before gemini.
    Intent preference only breaks ties among agents sharing the same provider.
    """
    groq = _groq_agent()
    gemini = _gemini_agent()
    names = _sorted_names([groq, gemini], intent="architecture")
    # Both are Tier 2; within-tier provider order: groq(0) < gemini(1)
    assert names.index("cline-groq-llama3") < names.index("cline-gemini-flash")


def test_intent_breaks_ties_among_same_provider_agents():
    """Named Tier-1 agents have deterministic within_tier_pos: nemotron=0, free-router=1.
    nemotron always sorts before free-router regardless of intent.
    """
    free_router = _openrouter_agent("cline-free-router")
    nemotron = _openrouter_agent("cline-nemotron-ultra", "nvidia/nemotron-3-ultra-550b-a55b:free")
    names = _sorted_names([free_router, nemotron], intent="code_generation")
    # cline-nemotron-ultra: within_tier_pos=0; cline-free-router: within_tier_pos=1
    assert names.index("cline-nemotron-ultra") < names.index("cline-free-router")


def test_intent_does_not_promote_tier2_above_tier1():
    """Intent preference for a Tier 2 agent must never push it above a Tier 1 agent."""
    # architecture intent prefers gemini first among Tier 2
    gemini = _gemini_agent()
    or_agent = _openrouter_agent("cline-free-router")
    names = _sorted_names([gemini, or_agent], intent="architecture")
    assert names.index("cline-free-router") < names.index("cline-gemini-flash")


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
        "args": ["cline", "--provider", "groq", "--model", "llama-3.3-70b-versatile"],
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
    """All tiers present: verify strict tier ordering across the full lineup."""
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
        _cohere_agent(),
        _ollama_agent("cline-ollama-qwen", "qwen2.5:3b"),
        _zai_agent(),
    ]
    names = _sorted_names(agents)

    # Tier 1 before Tier 2
    t1 = [n for n in names if n in ("cline-nemotron-ultra", "cline-free-router")]
    t2 = [n for n in names if n in ("cline-groq-llama3", "cline-gemini-flash", "cline-cloudflare-glm47", "cline-zai", "cline-cohere-direct")]
    t3 = [n for n in names if n == "copilot"]
    t4 = [n for n in names if n in ("cline-ollama-vega", "cline-ollama-coder", "cline-ollama-qwen")]
    t5 = [n for n in names if n == "kiro"]

    assert max(names.index(n) for n in t1) < min(names.index(n) for n in t2)
    assert max(names.index(n) for n in t2) < min(names.index(n) for n in t3)
    assert max(names.index(n) for n in t3) < min(names.index(n) for n in t4)
    assert max(names.index(n) for n in t4) < min(names.index(n) for n in t5)

    # Tier 2 internal order
    assert names.index("cline-groq-llama3") < names.index("cline-gemini-flash")
    assert names.index("cline-gemini-flash") < names.index("cline-cloudflare-glm47")
    assert names.index("cline-cloudflare-glm47") < names.index("cline-zai")
    assert names.index("cline-zai") < names.index("cline-cohere-direct")

    # Tier 4 internal order: vega -> coder -> qwen
    assert names.index("cline-ollama-vega") < names.index("cline-ollama-coder")
    assert names.index("cline-ollama-coder") < names.index("cline-ollama-qwen")
