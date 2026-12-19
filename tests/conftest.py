"""Pytest configuration and shared fixtures for AI-Agent-Orchestrator tests."""
from __future__ import annotations

import sys
from pathlib import Path

# Ensure repository root is on sys.path
REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import pytest
import cooldown_manager


@pytest.fixture(autouse=True)
def clean_cooldown_state():
    """Reset circuit breaker cooldowns before each test to prevent cross-test contamination."""
    cooldown_manager.reset_all()
    yield
    cooldown_manager.reset_all()
