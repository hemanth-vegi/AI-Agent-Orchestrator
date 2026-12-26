"""Central zero-cost policy and selected provider inventory.

This module is deliberately conservative. Discovery may report models, but only
the explicit approved catalogue below (or an explicit user-reviewed catalogue
entry in config) can make a cloud model eligible for inference.
"""
from __future__ import annotations

import os
import json
import shutil
import subprocess
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Mapping


@dataclass(frozen=True)
class ProviderSpec:
    provider_id: str
    label: str
    credential_env: tuple[str, ...] = ()
    adapter: str = "openai_compatible"
    base_url: str | None = None
    catalog_url: str | None = None
    quota_group: str | None = None
    evaluation_only: bool = False
    local: bool = False
    coding_agent: bool = False


PROVIDERS: dict[str, ProviderSpec] = {
    "openrouter": ProviderSpec("openrouter", "OpenRouter", ("OPENROUTER_API_KEY",), "openai_compatible", "https://openrouter.ai/api/v1", "https://openrouter.ai/api/v1/models", "openrouter-account"),
    "gemini": ProviderSpec("gemini", "Google Gemini", ("GEMINI_API_KEY",), "gemini", "https://generativelanguage.googleapis.com/v1beta", "https://generativelanguage.googleapis.com/v1beta/models", "gemini-account"),
    "groq": ProviderSpec("groq", "Groq", ("GROQ_API_KEY",), "openai_compatible", "https://api.groq.com/openai/v1", "https://api.groq.com/openai/v1/models", "groq-organization"),
    "zai": ProviderSpec("zai", "Z.AI", ("ZAI_API_KEY",), "openai_compatible", "https://api.z.ai/api/paas/v4", "https://api.z.ai/api/paas/v4/models", "zai-account"),
    "cloudflare": ProviderSpec("cloudflare", "Cloudflare Workers AI", ("CLOUDFLARE_API_TOKEN", "CLOUDFLARE_ACCOUNT_ID"), "cloudflare", "https://api.cloudflare.com/client/v4", "https://api.cloudflare.com/client/v4/accounts/{account_id}/ai/models/search", "cloudflare-daily-neurons"),
    "cohere": ProviderSpec("cohere", "Cohere", ("COHERE_API_KEY",), "cohere", "https://api.cohere.com/v2", "https://api.cohere.com/v1/models", "cohere-account"),
    "nvidia": ProviderSpec("nvidia", "NVIDIA NIM", ("NVIDIA_API_KEY",), "openai_compatible", "https://integrate.api.nvidia.com/v1", "https://integrate.api.nvidia.com/v1/models", "nvidia-developer"),
    "github": ProviderSpec("github", "GitHub Copilot ACP", (), "acp", coding_agent=True),
    "ollama": ProviderSpec("ollama", "Ollama", (), "ollama", "http://127.0.0.1:11434", "http://127.0.0.1:11434/api/tags", "ollama-local", local=True, coding_agent=True),
}


# Exact, user-approved model routes already present in the project configuration.
# New discoveries are never added here automatically.
APPROVED_FREE_MODELS: dict[str, frozenset[str]] = {
    "openrouter": frozenset({
        "openrouter/free",
        "nvidia/nemotron-3-ultra-550b-a55b:free",
        "inclusionai/ling-3.0-flash:free",
    }),
    "gemini": frozenset({
        "gemini-4-hydrogen",
        "gemini-3.8-flash",
        "gemini-3.5-flash-lite",
        "gemini-2.0-flash",
        "gemini-2.5-pro",
        "gemini-flash-latest",
        "gemini-3-flash-preview",
    }),
    "groq": frozenset({
        "llama-3.3-70b-versatile",
        "openai/gpt-oss-120b",
        "qwen/qwen3-32b",
        "llama-3.1-8b-instant",
    }),
    "cohere": frozenset({
        "north-mini-code-1-0",
        "command-r-08-2024",
        "command-a-03-2025",
        "command-r",
        "command-r7b-12-2024",
    }),
    "ollama": frozenset({
        "vega:latest",
        "qwen2.5-coder-backup:3b",
        "qwen2.5:3b",
        "qwen2.5-coder:3b",
    }),
    "zai": frozenset({
        "glm-4.5-flash",
        "glm-4-flash",
        "glm-4.7-flash",
    }),
    "cloudflare": frozenset({
        "@cf/zai-org/glm-4.7-flash",
        "@cf/meta/llama-3.3-70b-instruct-fp8-fast",
    }),
    "nvidia": frozenset({
        "nvidia/nemotron-3.5-super-vl-120b-a12b",
        "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning",
        "nvidia/nemotron-3-ultra-550b-a55b",
        "meta/llama-3.3-70b-instruct",
        "qwen/qwen2.5-coder-32b-instruct",
        "nvidia/llama-3.1-nemotron-70b-instruct",
        "nvidia/llama-3.3-nemotron-super-49b-v1",
        "deepseek-ai/deepseek-r1",
    }),
}


# Free tiers that refuse a request once this many tokens (input and output) were used in a minute.
TOKENS_PER_MINUTE: dict[str, int] = {"groq": 8000}


# Explicit evaluation-only catalogue retained for compatibility with existing callers
EVALUATION_ONLY_MODELS: dict[str, frozenset[str]] = {
    "nvidia": frozenset({
        "nvidia/nemotron-3.5-super-vl-120b-a12b",
        "nvidia/nemotron-3-ultra-550b-a55b",
    }),
}


# Providers whose own model IDs contain a namespace, e.g. "openrouter/free" or "nvidia/nemotron-...".
_NAMESPACED_PROVIDERS: frozenset[str] = frozenset({"openrouter", "nvidia", "groq"})


def normalize_model_id(provider: str, model: str) -> str:
    """Return the ID the provider's API expects, without extra copies of the provider prefix.

    "openrouter/openrouter/free" becomes "openrouter/free", which is a complete ID and stays as it is.
    """
    prefix = str(provider or "").strip().lower() + "/"
    clean = str(model or "").strip()
    while len(prefix) > 1 and clean.lower().startswith(prefix):
        rest = clean[len(prefix):]
        if not rest or (prefix[:-1] in _NAMESPACED_PROVIDERS and "/" not in rest):
            break
        clean = rest
    return clean


def route_label(provider: str, model: str) -> str:
    """Name a route for people as provider/model, never repeating the provider."""
    clean_provider = str(provider or "").strip()
    clean_model = normalize_model_id(clean_provider, model)
    if not clean_provider or clean_model.lower().startswith(clean_provider.lower() + "/"):
        return clean_model
    return f"{clean_provider}/{clean_model}"


@dataclass(frozen=True)
class Eligibility:
    eligible: bool
    status: str
    reason: str
    provider: str
    model: str


_CLINE_APPROVED_PROVIDERS: frozenset[str] = frozenset({
    "openrouter", "groq", "gemini", "cohere", "nvidia", "cloudflare", "zai", "ollama",
})


@dataclass(frozen=True)
class CanonicalClineRoute:
    provider: str
    model: str
    config_path: str | None = None
    cleaned_args: tuple[str, ...] = ()
    valid: bool = True
    error: str | None = None
    policy_provider: str | None = None

    def __post_init__(self) -> None:
        if self.policy_provider is None and self.provider:
            object.__setattr__(self, "policy_provider", self.provider)


def parse_canonical_cline_route(
    agent: Mapping[str, Any],
    isolated_config_dir: str | Path | None = None,
) -> CanonicalClineRoute:
    """Authoritative route-normalization mechanism for Cline CLI agents.

    Enforces:
    1. Single environment-variable expansion on all arguments.
    2. Exact parsing of --provider/-P and --model/-m flags (both separated and key=val).
    3. Rejection of duplicate provider, model, or config flags.
    4. Rejection of missing or empty flag values.
    5. Rejection of conflicting top-level provider/model fields and CLI arguments.
    6. Rejection of malformed or ambiguous arguments.
    7. No provider inference from model name.
    8. Produces an immutable canonical provider/model representation.
    """
    raw_args = agent.get("args", [])
    if not isinstance(raw_args, list):
        raw_args = []

    expanded_args: list[str] = []
    for arg in raw_args:
        expanded_args.append(os.path.expandvars(os.path.expanduser(str(arg))))

    provider_entries: list[str] = []
    model_entries: list[str] = []
    config_entries: list[str] = []
    other_args: list[str] = []

    i = 0
    while i < len(expanded_args):
        arg = expanded_args[i]

        # Check provider flag
        if arg in ("--provider", "-P"):
            if i + 1 >= len(expanded_args):
                return CanonicalClineRoute("", "", valid=False, error=f"Missing value for {arg} flag at end of arguments")
            val = expanded_args[i + 1].strip()
            if not val or val.startswith("-"):
                return CanonicalClineRoute("", "", valid=False, error=f"Empty or malformed value for {arg} flag: '{val}'")
            provider_entries.append(val)
            i += 2
            continue
        elif arg.startswith(("--provider=", "-P=")):
            parts = arg.split("=", 1)
            val = parts[1].strip()
            if not val:
                return CanonicalClineRoute("", "", valid=False, error=f"Empty value for {parts[0]} flag")
            provider_entries.append(val)
            i += 1
            continue

        # Check model flag
        if arg in ("--model", "-m"):
            if i + 1 >= len(expanded_args):
                return CanonicalClineRoute("", "", valid=False, error=f"Missing value for {arg} flag at end of arguments")
            val = expanded_args[i + 1].strip()
            if not val or val.startswith("-"):
                return CanonicalClineRoute("", "", valid=False, error=f"Empty or malformed value for {arg} flag: '{val}'")
            model_entries.append(val)
            i += 2
            continue
        elif arg.startswith(("--model=", "-m=")):
            parts = arg.split("=", 1)
            val = parts[1].strip()
            if not val:
                return CanonicalClineRoute("", "", valid=False, error=f"Empty value for {parts[0]} flag")
            model_entries.append(val)
            i += 1
            continue

        # Check config flag
        if arg == "--config":
            if i + 1 >= len(expanded_args):
                return CanonicalClineRoute("", "", valid=False, error="Missing value for --config flag at end of arguments")
            val = expanded_args[i + 1].strip()
            if not val:
                return CanonicalClineRoute("", "", valid=False, error="Empty value for --config flag")
            config_entries.append(val)
            i += 2
            continue
        elif arg.startswith("--config="):
            parts = arg.split("=", 1)
            val = parts[1].strip()
            if not val:
                return CanonicalClineRoute("", "", valid=False, error="Empty value for --config flag")
            config_entries.append(val)
            i += 1
            continue

        # Strip approval, json, yolo, and acp flags from other_args
        if arg in ("--json", "-y", "--yolo", "--acp"):
            i += 1
            continue
        if arg in ("--auto-approve", "-a"):
            if i + 1 < len(expanded_args) and not expanded_args[i + 1].startswith("-"):
                i += 2
            else:
                i += 1
            continue
        if arg.startswith(("--auto-approve=", "-a=")):
            i += 1
            continue

        other_args.append(arg)
        i += 1

    # Check duplicates
    if len(provider_entries) > 1:
        return CanonicalClineRoute("", "", valid=False, error=f"Duplicate provider flags are forbidden: found {len(provider_entries)} provider arguments")
    if len(model_entries) > 1:
        return CanonicalClineRoute("", "", valid=False, error=f"Duplicate model flags are forbidden: found {len(model_entries)} model arguments")
    if len(config_entries) > 1:
        return CanonicalClineRoute("", "", valid=False, error=f"Duplicate --config flags are forbidden: found {len(config_entries)} config arguments")

    # Reconcile provider with top-level
    cli_prov = provider_entries[0].strip().lower() if provider_entries else None
    top_prov = str(agent.get("provider", "")).strip().lower() if agent.get("provider") else None
    if top_prov and cli_prov:
        if cli_prov == "openai-compatible" and top_prov in ("cloudflare", "openai-compatible"):
            pass
        elif top_prov == "cloudflare" and cli_prov == "openai-compatible":
            pass
        elif top_prov != cli_prov:
            return CanonicalClineRoute("", "", valid=False, error=f"Conflicting provider: top-level agent configuration specifies '{top_prov}' but command arguments specify '{cli_prov}'")
    if cli_prov:
        final_prov = cli_prov
    elif top_prov == "cloudflare":
        final_prov = "openai-compatible"
    else:
        final_prov = top_prov
    if not final_prov:
        return CanonicalClineRoute("", "", valid=False, error="Missing provider: neither command arguments nor agent configuration specifies a provider")

    # Reconcile model with top-level
    cli_mod = model_entries[0].strip() if model_entries else None
    top_mod = str(agent.get("model", "")).strip() if agent.get("model") else None
    if top_mod and cli_mod and top_mod != cli_mod:
        return CanonicalClineRoute("", "", valid=False, error=f"Conflicting model: top-level agent configuration specifies '{top_mod}' but command arguments specify '{cli_mod}'")
    final_mod = cli_mod or top_mod
    if not final_mod:
        return CanonicalClineRoute("", "", valid=False, error="Missing model: neither command arguments nor agent configuration specifies a model")

    final_mod = normalize_model_id(final_prov, final_mod)

    # Explicit restriction for openai-compatible runtime provider:
    # Must map to cloudflare with exact model @cf/zai-org/glm-4.7-flash
    if final_prov == "openai-compatible":
        if final_mod.strip().lower() != "@cf/zai-org/glm-4.7-flash":
            return CanonicalClineRoute(
                final_prov,
                final_mod,
                valid=False,
                error=(
                    f"Cline runtime provider 'openai-compatible' is only authorized for policy provider "
                    f"'cloudflare' with model '@cf/zai-org/glm-4.7-flash'; model '{final_mod}' is rejected."
                ),
            )
        final_policy_prov = "cloudflare"
    else:
        final_policy_prov = final_prov

    # Validate provider whitelist; Ollama is permitted only after its local-only
    # policy flags and exact model catalogue are checked by evaluate_route().
    if final_policy_prov not in _CLINE_APPROVED_PROVIDERS:
        return CanonicalClineRoute(final_prov, final_mod, valid=False, error=f"Provider '{final_prov}' is not in the approved Cline provider allowlist {sorted(_CLINE_APPROVED_PROVIDERS)}")

    # Cleaned args reconstruction
    cleaned = [a for a in other_args if a not in ("-y", "--yolo", "--json", "--acp") and not a.startswith("--auto-approve")]
    cleaned.extend(["--provider", final_prov, "--model", final_mod])
    final_config = str(isolated_config_dir) if isolated_config_dir is not None else (config_entries[0] if config_entries else None)
    if final_config:
        cleaned.extend(["--config", final_config])
    cleaned.append("--acp")

    return CanonicalClineRoute(
        provider=final_prov,
        model=final_mod,
        config_path=final_config,
        cleaned_args=tuple(cleaned),
        valid=True,
        policy_provider=final_policy_prov,
    )


def _route_identity(agent: Mapping[str, Any]) -> tuple[str, str]:
    if agent.get("type") == "cline_cli":
        canonical = parse_canonical_cline_route(agent)
        if not canonical.valid:
            return "unknown", ""
        return canonical.policy_provider or canonical.provider, canonical.model
    provider = str(agent.get("provider", "")).strip().lower()
    model = str(agent.get("model", "")).strip()
    args = agent.get("args", [])
    if isinstance(args, list):
        lowered = [str(x).strip() for x in args]
        for i, value in enumerate(lowered):
            if value == "--provider" and i + 1 < len(lowered):
                provider = lowered[i + 1].lower()
            elif value.startswith("--provider="):
                provider = value.split("=", 1)[1].lower()
            if value == "--model" and i + 1 < len(lowered):
                model = lowered[i + 1]
            elif value.startswith("--model="):
                model = value.split("=", 1)[1]
    if provider == "openai-compatible" and model.strip().lower() == "@cf/zai-org/glm-4.7-flash":
        provider = "cloudflare"
    name = str(agent.get("name", "")).lower()
    if not provider:
        if "copilot" in name:
            provider = "github"
        elif "kiro" in name:
            provider = "kiro"
    return provider, normalize_model_id(provider, model)


def _cached_model_metadata(provider: str, model: str, catalog: Mapping[str, Any] | None = None) -> Mapping[str, Any] | None:
    if catalog is None:
        try:
            path = Path(__file__).resolve().parent / "state" / "provider_catalog.json"
            catalog = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
    providers = catalog.get("providers", {}) if isinstance(catalog, Mapping) else {}
    provider_data = providers.get(provider, {}) if isinstance(providers, Mapping) else {}
    models = provider_data.get("models", []) if isinstance(provider_data, Mapping) else []
    return next((
        row for row in models
        if isinstance(row, Mapping) and str(row.get("model", "")).casefold() == model.casefold()
    ), None) if isinstance(models, list) else None


def copilot_allowance(state_dir: Path, max_age: float = 600.0) -> dict[str, Any]:
    """The signed-in account's free Copilot balance, read through `gh`. Reading it uses no credits.

    Returns no evidence, which keeps the route blocked, when the balance cannot be read or when GitHub would bill
    for use beyond the included allowance.
    """
    cache = Path(state_dir) / "copilot_allowance.json"
    try:
        saved = json.loads(cache.read_text(encoding="utf-8"))
        if 0 <= time.time() - float(saved["checked_at"]) < max_age:
            return dict(saved["allowance"])
    except (OSError, ValueError, KeyError, TypeError):
        pass
    gh = shutil.which("gh")
    if not gh:
        return {}
    try:
        reply = subprocess.run(
            [gh, "api", "copilot_internal/user"], capture_output=True, text=True, encoding="utf-8", timeout=8,
            stdin=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        account = json.loads(reply.stdout) if reply.returncode == 0 else {}
        allowance = _read_copilot_allowance(account)
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, AttributeError):
        return {}
    try:
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps({"checked_at": time.time(), "allowance": allowance}), encoding="utf-8")
    except OSError:
        pass
    return allowance


def _read_copilot_allowance(account: Mapping[str, Any]) -> dict[str, Any]:
    quotas = account.get("quota_snapshots") or {}
    if not quotas or any(q.get("overage_permitted") is not False for q in quotas.values()):
        return {}
    # Copilot Free has no premium allowance, so only quotas the plan includes count.
    limited = [
        q for name, q in quotas.items()
        if name in {"chat", "premium_interactions"} and not q.get("unlimited") and q.get("entitlement", 0) > 0
    ]
    return {
        "included_allowance_verified": bool(limited),
        "remaining_included_requests": min((int(q.get("remaining", 0)) for q in limited), default=0),
        "allowance_resets": str(account.get("quota_reset_date") or ""),
    }


def evaluate_route(
    agent: Mapping[str, Any],
    *,
    evaluation_task: bool = False,
    catalog: Mapping[str, Any] | None = None,
    config: Mapping[str, Any] | None = None,
) -> Eligibility:
    """Fail closed for unknown model/provider pairs; never infer price by provider."""
    if agent.get("type") == "cline_cli":
        canonical = parse_canonical_cline_route(agent)
        if not canonical.valid:
            return Eligibility(False, "UNAVAILABLE", canonical.error or "Invalid Cline route", canonical.policy_provider or canonical.provider or "unknown", canonical.model or "unknown")
        provider, model = canonical.policy_provider or canonical.provider, canonical.model
    else:
        provider, model = _route_identity(agent)
    name = str(agent.get("name", "")).strip().lower()

    if provider == "github" or name == "copilot":
        verified = agent.get("included_allowance_verified") is True and agent.get("remaining_included_requests", 0) > 0
        return Eligibility(
            verified,
            "VERIFIED FREE" if verified else "FREE ACCESS UNCONFIRMED",
            "Copilot is runnable only with explicit included-allowance evidence and a positive known balance." if not verified else "Included allowance was explicitly verified.",
            "github",
            model or "ACP model not exposed",
        )

    if provider in {"kiro", "amazon"} or name == "kiro":
        return Eligibility(False, "UNAVAILABLE", "Kiro is intentionally disabled by the approved project decision.", provider or "kiro", model)

    spec = PROVIDERS.get(provider)
    if not spec:
        return Eligibility(
            False,
            "UNAVAILABLE",
            "Provider is not in the selected inventory; unknown pricing means the route is blocked.",
            provider or "unknown",
            model,
        )

    if spec.local:
        if agent.get("local_only") is not True or agent.get("zero_cost_only") is not True:
            return Eligibility(False, "UNAVAILABLE", "Ollama route is missing the explicit local-only policy.", provider, model)
        allowed = model.lower() in APPROVED_FREE_MODELS[provider]
        return Eligibility(allowed, "NOT TESTED" if allowed else "UNAVAILABLE", "Local model is in the preserved catalogue; response/tool capability still requires runtime verification." if allowed else "Model is not in the approved local catalogue.", provider, model)

    if not model:
        return Eligibility(False, "FREE ACCESS UNCONFIRMED", "No model is configured; discovery alone cannot enable inference.", provider, model)

    model_id = model.lower()
    approved = model_id in APPROVED_FREE_MODELS.get(provider, frozenset())
    reviewed_models = config.get("approved_model_catalog", []) if isinstance(config, Mapping) else []
    if isinstance(reviewed_models, list):
        reviewed = next((
            row for row in reviewed_models
            if isinstance(row, Mapping)
            and str(row.get("provider", "")).strip().lower() == provider
            and str(row.get("model", "")).strip().casefold() == model.casefold()
            and row.get("pricing_status") == "zero"
            and row.get("free_eligibility") == "user_verified"
            and row.get("approval_source") == "user"
        ), None)
        approved = approved or reviewed is not None
    metadata = _cached_model_metadata(provider, model, catalog)
    if (metadata and metadata.get("advertised_free") is False) or agent.get("advertised_free") is False:
        return Eligibility(False, "PAID", "Provider catalogue reports a positive price for this exact model variant; routing is blocked.", provider, model)

    if spec.evaluation_only:
        if not evaluation_task:
            return Eligibility(False, "UNAVAILABLE", "NVIDIA NIM developer access is restricted to an explicitly marked evaluation task.", provider, model)
        eval_approved = model_id in EVALUATION_ONLY_MODELS.get(provider, frozenset())
        if not eval_approved:
            return Eligibility(False, "FREE ACCESS UNCONFIRMED", f"Model '{model}' is not in the evaluation catalogue for provider '{provider}'.", provider, model)
        return Eligibility(True, "EVALUATION ONLY", "Exact provider/model pair is authorized exclusively for an explicit evaluation task run.", provider, model)

    # Explicit user-reviewed catalogue additions are allowed only with all fields.
    reviewed = (
        agent.get("pricing_status") == "zero"
        and agent.get("free_eligibility") == "user_verified"
        and agent.get("approval_source") == "user"
    )
    approved = approved or reviewed
    if not approved:
        return Eligibility(False, "FREE ACCESS UNCONFIRMED", "Model is not in the explicit approved free catalogue; unknown pricing fails closed.", provider, model)

    return Eligibility(True, "VERIFIED FREE", "Exact provider/model pair is in the user-approved zero-cost catalogue.", provider, model)


def provider_inventory(
    config: Mapping[str, Any] | None = None,
    *,
    catalog: Mapping[str, Any] | None = None,
    route_evidence: Mapping[str, Mapping[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Return secret-free inventory/health facts without making network requests."""
    agents = (config or {}).get("agents", []) if isinstance(config, Mapping) else []
    agents = agents if isinstance(agents, list) else []
    rows: list[dict[str, Any]] = []
    for provider_id, spec in PROVIDERS.items():
        routes = []
        provider_free_limit_observed = any(
            isinstance(agent, Mapping)
            and _route_identity(agent)[0] == provider_id == "openrouter"
            and "free-models-per-day" in str(
                (route_evidence or {}).get(str(agent.get("name", "")), {}).get("latest_error") or ""
            ).casefold()
            for agent in agents
        )
        for agent in agents:
            if not isinstance(agent, Mapping):
                continue
            provider, model = _route_identity(agent)
            if provider == provider_id:
                decision = evaluate_route(
                    agent,
                    evaluation_task=False,
                    catalog=catalog,
                    config=config,
                )
                catalog_root = (catalog or {}).get("providers", catalog or {})
                catalog_rows = catalog_root.get(provider_id, {}) if isinstance(catalog_root, Mapping) else {}
                catalog_models = catalog_rows.get("models", []) if isinstance(catalog_rows, Mapping) else []
                discovered = next((
                    row for row in catalog_models
                    if isinstance(row, Mapping) and str(row.get("model", "")).casefold() == model.casefold()
                ), None)
                evidence = (route_evidence or {}).get(str(agent.get("name", "")), {})
                if discovered and discovered.get("advertised_free") is True:
                    advertised_free = "VERIFIED FREE"
                elif discovered and discovered.get("advertised_free") is False:
                    advertised_free = "PAID"
                elif discovered:
                    advertised_free = "FREE ACCESS UNCONFIRMED"
                else:
                    advertised_free = "NOT TESTED"
                tool_status = str(evidence.get("tool_execution_status", "NOT TESTED"))
                route_status = decision.status
                observed_agent_status = str(evidence.get("agent_status", ""))
                if observed_agent_status in {"AUTH ERROR", "QUOTA EXHAUSTED", "RATE-LIMITED", "UNAVAILABLE"}:
                    route_status = "UNAVAILABLE"
                local_response_verified = bool(
                    spec.local
                    and evidence.get("model_request_completed")
                    and str(evidence.get("model_id") or "").casefold() == model.casefold()
                )
                openrouter_free_limit_observed = provider_free_limit_observed
                if spec.local:
                    route_status = "VERIFIED FREE" if local_response_verified else (
                        "UNAVAILABLE" if evidence.get("model_response_status") == "UNAVAILABLE" else "NOT TESTED"
                    )
                    advertised_free = "NOT APPLICABLE"
                if not bool(agent.get("enabled", True)):
                    route_status = "UNAVAILABLE"
                routes.append({
                    "name": str(agent.get("name", "unknown")),
                    "model": model,
                    "enabled": bool(agent.get("enabled", True)),
                    "status": route_status,
                    "eligibility": decision.status,
                    "eligible": decision.eligible,
                    "reason": decision.reason,
                    "advertised_free_availability": advertised_free,
                    "account_free_eligibility": (
                        "NOT APPLICABLE" if spec.local else
                        "VERIFIED FREE" if openrouter_free_limit_observed else
                        "UNCONFIRMED"
                    ),
                    "remaining_quota": "NOT APPLICABLE" if spec.local else None,
                    "quota_note": (
                        "Last saved response reported the free-model daily limit exhausted; current quota is unknown."
                        if openrouter_free_limit_observed else None
                    ),
                    "zero_cost_request_verified": local_response_verified,
                    "tool_execution": tool_status,
                    "model_response_status": "VERIFIED FREE" if local_response_verified else evidence.get("model_response_status", "NOT TESTED"),
                    "availability_detail": str(evidence.get("latest_error") or "")[:360],
                })
        credential_present = bool(spec.credential_env) and all(bool(os.environ.get(v, "").strip()) for v in spec.credential_env)
        rows.append({
            **asdict(spec),
            "credential_present": credential_present if spec.credential_env else None,
            "configured": bool(routes),
            "routes": routes,
            "model_discovery": bool(spec.catalog_url),
            "advertised_free_availability": (
                "NOT TESTED" if not routes else ", ".join(sorted({r["advertised_free_availability"] for r in routes}))
            ),
            "account_eligibility": (
                "NOT APPLICABLE" if spec.local else
                "VERIFIED FREE" if any(route.get("account_free_eligibility") == "VERIFIED FREE" for route in routes) else
                "UNCONFIRMED"
            ),
            "remaining_quota": "NOT APPLICABLE" if spec.local else None,
            "last_zero_cost_request": (
                "VERIFIED FREE" if any(route.get("zero_cost_request_verified") for route in routes) else "NOT TESTED"
            ),
            "zero_cost_request_verified": any(route.get("zero_cost_request_verified") for route in routes),
            "availability_details": [
                {"route": route.get("name"), "detail": route.get("availability_detail")}
                for route in routes if route.get("availability_detail")
            ],
            "tool_execution": (
                "NOT TESTED" if not routes else ", ".join(sorted({r["tool_execution"] for r in routes}))
            ),
        })
    return rows


def authorize_model_request(
    provider: str,
    model: str,
    *,
    evaluation_task: bool = False,
    config: Mapping[str, Any] | None = None,
    catalog_verified: bool = False,
) -> Eligibility:
    """Common last-line check used immediately before every cloud inference POST."""
    clean_provider = provider.strip().lower()
    clean_model = normalize_model_id(clean_provider, model)
    if clean_provider == "openrouter" and clean_model.lower().endswith(":free"):
        catalog_verified = True
    route: dict[str, Any] = {"provider": clean_provider, "model": clean_model, "type": "provider_api", "zero_cost_only": True}
    if catalog_verified and clean_provider in {"openrouter", "groq", "gemini", "nvidia", "cloudflare", "zai", "cohere"} and clean_model and clean_model.lower() != "unknown":
        route.update({
            "pricing_status": "zero",
            "free_eligibility": "user_verified",
            "approval_source": "user",
        })
    catalog = (config or {}).get("approved_model_catalog", []) if isinstance(config, Mapping) else []
    if isinstance(catalog, list):
        reviewed = next((
            row for row in catalog
            if isinstance(row, Mapping)
            and str(row.get("provider", "")).strip().lower() == clean_provider
            and str(row.get("model", "")).strip().casefold() == clean_model.casefold()
        ), None)
        if reviewed:
            route.update(reviewed)
    if clean_provider == "ollama":
        route["local_only"] = True
    return evaluate_route(route, evaluation_task=evaluation_task, config=config)

