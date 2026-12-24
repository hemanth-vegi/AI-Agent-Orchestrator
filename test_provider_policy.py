from provider_policy import evaluate_route, provider_inventory


def test_exact_user_approved_cloud_pairs_are_eligible():
    assert evaluate_route({
        "name": "router",
        "type": "cline_cli",
        "args": ["--provider", "openrouter", "--model", "openrouter/free"],
    }).eligible

    assert evaluate_route({
        "name": "groq",
        "type": "cline_cli",
        "args": ["--provider", "groq", "--model", "llama-3.3-70b-versatile"],
    }).eligible

    assert evaluate_route({
        "name": "gemini",
        "type": "cline_cli",
        "args": ["--provider", "gemini", "--model", "gemini-3.5-flash-lite"],
    }).eligible


def test_unknown_model_and_provider_only_labels_fail_closed():
    result = evaluate_route({
        "name": "unknown-groq-model",
        "type": "cline_cli",
        "zero_cost_only": True,
        "args": ["--provider", "groq", "--model", "unknown-model"],
    })
    assert not result.eligible
    assert result.status == "FREE ACCESS UNCONFIRMED"


def test_copilot_requires_explicit_entitlement_and_remaining_allowance():
    agent = {"name": "copilot", "type": "acp", "zero_cost_only": True}
    assert not evaluate_route(agent).eligible
    verified = {**agent, "included_allowance_verified": True, "remaining_included_requests": 1}
    assert evaluate_route(verified).eligible
    exhausted = {**verified, "remaining_included_requests": 0}
    assert not evaluate_route(exhausted).eligible


def test_nvidia_is_evaluation_only_and_unknown_models_never_run():
    result = evaluate_route({"provider": "nvidia", "model": "unknown"}, evaluation_task=True)
    assert not result.eligible
    assert result.status == "FREE ACCESS UNCONFIRMED"


def test_inventory_contains_every_selected_provider_without_network_access():
    rows = provider_inventory({"agents": []})
    ids = {row["provider_id"] for row in rows}
    assert ids == {"openrouter", "gemini", "groq", "zai", "cloudflare", "cohere", "nvidia", "github", "ollama"}
    assert all(
        row["remaining_quota"] == ("NOT APPLICABLE" if row["provider_id"] == "ollama" else None)
        for row in rows
    )
    assert all(row["last_zero_cost_request"] == "NOT TESTED" for row in rows)

