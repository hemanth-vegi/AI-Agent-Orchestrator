from provider_policy import evaluate_route, provider_inventory


def test_cached_paid_openrouter_variant_blocks_only_that_exact_variant():
    catalog = {"providers": {"openrouter": {"models": [
        {"model": "vendor/example", "advertised_free": False},
        {"model": "vendor/example:free", "advertised_free": True},
    ]}}}
    paid = evaluate_route({"provider": "openrouter", "model": "vendor/example"}, catalog=catalog)
    free = evaluate_route({"provider": "openrouter", "model": "vendor/example:free"}, catalog=catalog)
    assert (paid.eligible, paid.status) == (False, "PAID")
    assert (free.eligible, free.status) == (False, "FREE ACCESS UNCONFIRMED")
    inventory = provider_inventory({"agents": [{
        "name": "new-free-variant", "provider": "openrouter", "model": "vendor/example:free",
    }]}, catalog=catalog)
    route = next(row for row in inventory if row["provider_id"] == "openrouter")["routes"][0]
    assert route["advertised_free_availability"] == "VERIFIED FREE"
    assert route["account_free_eligibility"] == "UNCONFIRMED"


def test_route_inventory_keeps_account_quota_and_request_evidence_separate():
    config = {"agents": [{
        "name": "router", "enabled": True, "provider": "openrouter", "model": "openrouter/free",
    }]}
    rows = provider_inventory(config)
    router = next(row for row in rows if row["provider_id"] == "openrouter")["routes"][0]
    assert router["status"] == "VERIFIED FREE"
    assert router["advertised_free_availability"] == "NOT TESTED"
    assert router["account_free_eligibility"] == "UNCONFIRMED"
    assert router["remaining_quota"] is None
    assert router["zero_cost_request_verified"] is False
    assert router["tool_execution"] == "NOT TESTED"


def test_explicit_openrouter_free_limit_error_proves_prior_account_free_access_only():
    config = {"agents": [
        {"name": "router", "enabled": True, "provider": "openrouter", "model": "openrouter/free"},
        {"name": "nvidia-free", "enabled": True, "provider": "openrouter", "model": "nvidia/nemotron-3-ultra-550b-a55b:free"},
    ]}
    evidence = {"router": {
        "agent_status": "QUOTA EXHAUSTED",
        "latest_error": "Rate limit exceeded: free-models-per-day.",
    }}
    rows = provider_inventory(config, route_evidence=evidence)
    router = next(row for row in rows if row["provider_id"] == "openrouter")
    assert all(route["account_free_eligibility"] == "VERIFIED FREE" for route in router["routes"])
    assert all(route["remaining_quota"] is None for route in router["routes"])
    assert all("current quota is unknown" in route["quota_note"].lower() for route in router["routes"])
    assert router["account_eligibility"] == "VERIFIED FREE"


def test_local_response_and_coding_tools_are_reported_independently():
    model = "qwen2.5-coder-backup:3b"
    config = {"agents": [{
        "name": "local-coder", "enabled": True, "provider": "ollama", "model": model,
        "local_only": True, "zero_cost_only": True,
    }]}
    evidence = {"local-coder": {
        "model_id": model,
        "model_request_completed": True,
        "model_response_status": "WORKING",
        "tool_execution_status": "NOT TESTED",
    }}
    rows = provider_inventory(config, route_evidence=evidence)
    route = next(row for row in rows if row["provider_id"] == "ollama")["routes"][0]
    assert route["status"] == "VERIFIED FREE"
    assert route["advertised_free_availability"] == "NOT APPLICABLE"
    assert route["account_free_eligibility"] == "NOT APPLICABLE"
    assert route["remaining_quota"] == "NOT APPLICABLE"
    assert route["zero_cost_request_verified"] is True
    assert route["model_response_status"] == "VERIFIED FREE"
    assert route["tool_execution"] == "NOT TESTED"
