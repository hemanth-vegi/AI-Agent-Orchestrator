"""Explicit metadata-only provider catalogue refresh.

This module is never called by task routing. A refresh can make a GET request to
the selected provider's model-list endpoint, but it never calls an inference
endpoint and never promotes a discovered model into the approved catalogue.
"""
from __future__ import annotations

import argparse
import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

import provider_clients
from provider_policy import PROVIDERS

APP_DIR = Path(__file__).resolve().parent
STATE_DIR = APP_DIR / "state"
CATALOG_PATH = STATE_DIR / "provider_catalog.json"


def _safe_price_metadata(row: Mapping[str, Any]) -> dict[str, str]:
    pricing = row.get("pricing")
    if not isinstance(pricing, Mapping):
        return {}
    # Preserve numeric price fields only. Other response metadata can contain
    # provider supplied text and is unnecessary for availability reporting.
    result: dict[str, str] = {}
    for key, value in pricing.items():
        if isinstance(value, (str, int, float)):
            rendered = str(value)
            if len(rendered) <= 32 and all(c in "0123456789.eE+-" for c in rendered):
                result[str(key)[:60]] = rendered
    return result


def normalize_catalog_models(provider: str, rows: list[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Keep variants distinct and report provider metadata without eligibility claims."""
    normalized: list[dict[str, Any]] = []
    for row in rows:
        model = str(row.get("model", "")).strip()
        if provider == "gemini" and model.startswith("models/"):
            model = model[len("models/"):]
        if not model:
            continue
        price = _safe_price_metadata(row)
        complete_zero_price = bool(price) and {"prompt", "completion"}.issubset(price) and all(
            value in {"0", "0.0", "0.00", "0.000000"} for value in price.values()
        )
        positive_price = any(
            _positive_number(value) for value in price.values()
        )
        variant_is_free = provider == "openrouter" and (
            model.casefold() == "openrouter/free" or model.casefold().endswith(":free")
        )
        if positive_price:
            advertised_free: bool | None = False
            advertised = "PAID"
        elif complete_zero_price or (variant_is_free and not price):
            advertised_free = True
            advertised = "VERIFIED FREE"
        elif variant_is_free:
            # The provider advertises a distinct free-labelled variant, but
            # conflicting or incomplete price fields prevent a zero-price claim.
            advertised_free = None
            advertised = "FREE ACCESS UNCONFIRMED"
        else:
            advertised_free = None
            advertised = "FREE ACCESS UNCONFIRMED"
        normalized.append({
            "provider": provider,
            "model": model,
            "variant": "free" if variant_is_free else "provider-listed",
            "advertised_free": advertised_free,
            "advertised_status": advertised,
            "reported_price_fields": price,
            "pricing_status": "provider_reported_zero" if complete_zero_price else ("provider_reported_paid" if positive_price else "unknown"),
            "account_eligibility": "UNCONFIRMED",
            "remaining_quota": "UNKNOWN",
            "zero_cost_request_verified": False,
            "tool_execution": "NOT TESTED",
            "eligible_for_routing": False,
        })
    return normalized


def _positive_number(value: str) -> bool:
    try:
        return float(value) > 0
    except (TypeError, ValueError, OverflowError):
        return False


def load_catalog(path: Path = CATALOG_PATH) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return {"schema_version": 1, "providers": {}}
    if not isinstance(value, dict) or not isinstance(value.get("providers"), dict):
        return {"schema_version": 1, "providers": {}}
    return value


def save_catalog(catalog: Mapping[str, Any], path: Path = CATALOG_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix="provider-catalog-", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(catalog, handle, indent=2, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
    except BaseException:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise


def refresh_provider(provider: str, *, path: Path = CATALOG_PATH, timeout: int = 15) -> dict[str, Any]:
    provider = provider.strip().lower()
    if provider not in PROVIDERS or not PROVIDERS[provider].catalog_url:
        raise ValueError(f"No model catalogue is registered for {provider!r}.")
    raw_models = provider_clients.discover_models(provider, timeout=timeout)
    models = normalize_catalog_models(provider, raw_models)
    catalog = load_catalog(path)
    providers = catalog.setdefault("providers", {})
    providers[provider] = {
        "refreshed_at": datetime.now(timezone.utc).isoformat(),
        "source": "provider-model-metadata",
        "inference_requests_made": 0,
        "models": models,
    }
    catalog["schema_version"] = 1
    save_catalog(catalog, path)
    return providers[provider]


def main() -> int:
    parser = argparse.ArgumentParser(description="Refresh provider model metadata without enabling routes.")
    parser.add_argument("--provider", choices=sorted(PROVIDERS), required=True)
    parser.add_argument("--timeout", type=int, default=15)
    args = parser.parse_args()
    if not 1 <= args.timeout <= 60:
        parser.error("--timeout must be between 1 and 60 seconds")
    try:
        result = refresh_provider(args.provider, timeout=args.timeout)
    except Exception as exc:
        # ProviderRequestError messages are already redacted; never print response bodies or env values.
        print(f"Catalog refresh failed: {type(exc).__name__}: {str(exc)[:300]}")
        return 1
    print(json.dumps({
        "provider": args.provider,
        "refreshed_at": result["refreshed_at"],
        "model_count": len(result["models"]),
        "catalog_path": str(CATALOG_PATH),
        "inference_requests_made": 0,
        "eligible_models_added": 0,
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
