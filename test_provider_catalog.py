from provider_catalog import normalize_catalog_models


def test_openrouter_keeps_free_and_paid_model_variants_distinct():
    rows = normalize_catalog_models("openrouter", [
        {"model": "vendor/example:free", "pricing": {"prompt": "0", "completion": "0"}},
        {"model": "vendor/example", "pricing": {"prompt": "0.000001", "completion": "0.000002"}},
    ])
    assert [row["model"] for row in rows] == ["vendor/example:free", "vendor/example"]
    assert rows[0]["advertised_status"] == "VERIFIED FREE"
    assert rows[0]["eligible_for_routing"] is False
    assert rows[1]["advertised_status"] == "PAID"


def test_incomplete_or_conflicting_price_metadata_is_not_free():
    rows = normalize_catalog_models("openrouter", [
        {"model": "vendor/example:free", "pricing": {"prompt": "0"}},
        {"model": "vendor/conflict:free", "pricing": {"prompt": "0", "completion": "0", "image": "0.01"}},
    ])
    assert rows[0]["advertised_status"] == "FREE ACCESS UNCONFIRMED"
    assert rows[1]["advertised_status"] == "PAID"


def test_non_openrouter_model_without_price_is_unconfirmed():
    row = normalize_catalog_models("groq", [{"model": "model-x"}])[0]
    assert row["advertised_status"] == "FREE ACCESS UNCONFIRMED"
    assert row["account_eligibility"] == "UNCONFIRMED"
    assert row["remaining_quota"] == "UNKNOWN"
