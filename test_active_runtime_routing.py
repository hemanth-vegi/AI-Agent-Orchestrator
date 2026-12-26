"""Regression tests pinned to the implementation launched by Continue."""
from __future__ import annotations

import ast
import importlib.util
import inspect
import json
import sys
from pathlib import Path
from types import ModuleType
from unittest.mock import patch


ROOT = Path(__file__).resolve().parent
POLICY_PATH = (ROOT / "provider_policy.py").resolve()
ORCHESTRATOR_PATH = (ROOT / "orchestrator.py").resolve()


def _load_path(module_name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise AssertionError(f"Unable to load active source at {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


ACTIVE_POLICY = _load_path("_continue_active_provider_policy", POLICY_PATH)
_previous_policy = sys.modules.get("provider_policy")
sys.modules["provider_policy"] = ACTIVE_POLICY
try:
    ACTIVE_ORCHESTRATOR = _load_path(
        "_continue_active_orchestrator",
        ORCHESTRATOR_PATH,
    )
finally:
    if _previous_policy is None:
        sys.modules.pop("provider_policy", None)
    else:
        sys.modules["provider_policy"] = _previous_policy


def _cline(name: str, provider: str, model: str, **fields: object) -> dict:
    return {
        "name": name,
        "type": "cline_cli",
        "args": ["cline", "--provider", provider, "--model", model],
        **fields,
    }


def _ollama(name: str, model: str) -> dict:
    return _cline(
        name,
        "ollama",
        model,
        local_only=True,
        zero_cost_only=True,
    )


def test_continue_runtime_modules_are_loaded_from_the_explicit_active_paths():
    assert Path(ACTIVE_ORCHESTRATOR.__file__).resolve() == ORCHESTRATOR_PATH
    assert Path(ACTIVE_POLICY.__file__).resolve() == POLICY_PATH
    assert ACTIVE_ORCHESTRATOR.provider_policy is ACTIVE_POLICY


def test_missing_required_policy_is_not_silently_converted_to_none():
    source = ORCHESTRATOR_PATH.read_text(encoding="utf-8")
    assert "provider_policy = None" not in source
    assert ACTIVE_ORCHESTRATOR.provider_policy is not None
    assert Path(ACTIVE_ORCHESTRATOR.provider_policy.__file__).resolve() == POLICY_PATH


def test_copilot_is_evaluated_and_rejected_without_stopping_eligible_fallback():
    copilot_missing = {
        "name": "copilot",
        "type": "acp",
        "command": "copilot.exe",
    }
    copilot_exhausted = {
        **copilot_missing,
        "included_allowance_verified": True,
        "remaining_included_requests": 0,
    }
    groq = _cline("cline-groq-llama3", "groq", "llama-3.3-70b-versatile")
    evaluations: list[str] = []
    evaluate_route = ACTIVE_POLICY.evaluate_route

    def track_evaluation(agent, **kwargs):
        evaluations.append(str(agent.get("name")))
        return evaluate_route(agent, **kwargs)

    with patch.object(ACTIVE_POLICY, "evaluate_route", side_effect=track_evaluation):
        eligible, rejected = ACTIVE_ORCHESTRATOR.filter_zero_cost_agents(
            [copilot_missing, copilot_exhausted, groq],
            {},
        )

    assert evaluations == ["copilot", "copilot", "cline-groq-llama3"]
    assert [agent["name"] for agent in eligible] == ["cline-groq-llama3"]
    assert [agent["name"] for agent, _reason in rejected] == ["copilot", "copilot"]


def test_run_filters_candidates_before_iterating_dispatch_routes():
    source = inspect.getsource(ACTIVE_ORCHESTRATOR.run)
    tree = ast.parse(source)
    filter_line = min(
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "filter_zero_cost_agents"
    )
    dispatch_loop = next(
        node
        for node in ast.walk(tree)
        if (
            (
                isinstance(node, ast.For)
                and isinstance(node.target, ast.Name)
                and node.target.id == "agent"
                and isinstance(node.iter, ast.Name)
                and node.iter.id == "agents"
            )
            or isinstance(node, ast.While)
        )
        and any(
            isinstance(child, ast.Call)
            and isinstance(child.func, ast.Attribute)
            and child.func.attr == "run_task"
            for child in ast.walk(node)
        )
    )
    assert filter_line < dispatch_loop.lineno


def test_copilot_requires_verified_positive_included_allowance():
    unverified = {"name": "copilot", "type": "acp", "command": "copilot.exe"}
    exhausted = {
        **unverified,
        "included_allowance_verified": True,
        "remaining_included_requests": 0,
    }
    available = {
        **unverified,
        "included_allowance_verified": True,
        "remaining_included_requests": 1,
    }

    assert not ACTIVE_ORCHESTRATOR.is_zero_cost_agent(unverified)[0]
    assert not ACTIVE_ORCHESTRATOR.is_zero_cost_agent(exhausted)[0]
    assert ACTIVE_ORCHESTRATOR.is_zero_cost_agent(available)[0]


def test_normal_high_and_preferred_routes_keep_tier_and_provider_position_primary():
    agents = [
        _cline("cline-cohere-direct", "cohere", "north-mini-code-1-0"),
        _cline("cline-cloudflare-glm47", "cloudflare", "@cf/zai-org/glm-4.7-flash"),
        _cline("cline-nvidia-evaluation", "nvidia", "nvidia/nemotron-3.5-super-vl-120b-a12b"),
        _cline("cline-groq-llama3", "groq", "openai/gpt-oss-120b"),
        _cline("cline-free-router", "openrouter", "openrouter/free"),
        _cline("cline-gemini-flash", "gemini", "gemini-3.5-flash-lite"),
        {
            "name": "copilot",
            "type": "acp",
            "command": "copilot.exe",
            "included_allowance_verified": True,
            "remaining_included_requests": 4,
        },
        _ollama("cline-ollama-coder", "qwen2.5-coder-backup:3b"),
        _ollama("cline-ollama-qwen", "qwen2.5:3b"),
        _ollama("cline-ollama-vega", "vega:latest"),
    ]

    class HistoricalPerformance:
        @staticmethod
        def performance_summary(_directory):
            return {
                "routes": [
                    {"route": "cloudflare / @cf/zai-org/glm-4.7-flash", "success_rate": 1.0},
                    {"route": "github / ACP model not exposed", "success_rate": 1.0},
                    {"route": "ollama / qwen2.5-coder-backup:3b", "success_rate": 1.0},
                ]
            }

    with patch.object(ACTIVE_ORCHESTRATOR, "orchestrator_runtime", HistoricalPerformance):
        for options in ({}, {"optimize_tier": "high"}):
            ordered = ACTIVE_ORCHESTRATOR.sort_agents_for_intent(
                agents,
                "code_generation",
                **options,
            )
            route_positions = [
                ACTIVE_ORCHESTRATOR._agent_provider_tier(agent)
                for agent in ordered
            ]
            assert route_positions == sorted(route_positions)
            names = [agent["name"] for agent in ordered]
            assert names == [
                "cline-gemini-flash",
                "copilot",
                "cline-groq-llama3",
                "cline-cloudflare-glm47",
                "cline-nvidia-evaluation",
                "cline-free-router",
                "cline-cohere-direct",
                "cline-ollama-vega",
                "cline-ollama-coder",
                "cline-ollama-qwen",
            ]

        preferred_ordered = ACTIVE_ORCHESTRATOR.sort_agents_for_intent(
            agents,
            "code_generation",
            preferred_agent="copilot",
        )
        assert preferred_ordered[0]["name"] == "copilot"


def test_excluded_providers_paid_routes_and_unknown_models_stay_blocked():
    for provider in ("zai", "requesty", "siliconflow", "nvidia"):
        assert not ACTIVE_POLICY.evaluate_route(
            {"provider": provider, "model": "unapproved-model"}
        ).eligible
    assert not ACTIVE_POLICY.evaluate_route(
        {"provider": "openrouter", "model": "openrouter/free", "advertised_free": False}
    ).eligible
    nvidia_approved = {
        "provider": "nvidia",
        "model": "nvidia/nemotron-3-ultra-550b-a55b",
    }
    assert ACTIVE_POLICY.evaluate_route(nvidia_approved).eligible
    assert not ACTIVE_POLICY.evaluate_route(
        {"name": "kiro", "type": "acp", "command": "kiro-cli.exe"}
    ).eligible

    config = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
    agents = {agent["name"]: agent for agent in config["agents"]}
    assert agents["kiro"]["enabled"] is False
    assert agents["cline-ling-3.0-flash"]["enabled"] is False


def test_ollama_sorting_preserves_the_approved_local_route_order():
    agents = [
        _ollama("cline-ollama-coder", "qwen2.5-coder-backup:3b"),
        _ollama("cline-ollama-qwen", "qwen2.5:3b"),
        _ollama("cline-ollama-vega", "vega:latest"),
    ]
    for options in ({}, {"optimize_tier": "high"}):
        ordered = ACTIVE_ORCHESTRATOR.sort_agents_for_intent(
            agents,
            "code_generation",
            **options,
        )
        assert [agent["name"] for agent in ordered] == [
            "cline-ollama-vega",
            "cline-ollama-coder",
            "cline-ollama-qwen",
        ]
    preferred_local = ACTIVE_ORCHESTRATOR.sort_agents_for_intent(
        agents,
        "code_generation",
        preferred_agent="coder",
    )
    assert preferred_local[0]["name"] == "cline-ollama-coder"
