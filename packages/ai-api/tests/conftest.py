"""
Shared test configuration and fixtures.

Sets environment variables and patches module-level side effects before
any production code imports.
"""

import os
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

# Set required env vars BEFORE any production import.
# Use a PostgreSQL-style URL to avoid SQLite pool arg incompatibility
# in database.py's module-level create_engine() call.
os.environ.setdefault("DATABASE_URL", "postgresql://test:test@localhost:5432/test")
os.environ.setdefault("GEMINI_API_KEY", "test-key-placeholder")
os.environ.setdefault("AI_API_KEY", "test-api-key")
os.environ.setdefault("WHATSAPP_API_KEY", "test-wa-key")
os.environ.setdefault("REDIS_HOST", "localhost")
# Force Logfire off in tests. Hard assignment, not setdefault: a developer (or CI)
# with a real LOGFIRE_TOKEN exported must not ship telemetry from a test run.
# setup_instrumentation() returns early on a falsy token, so this is the live guard.
# (LOGFIRE_SEND_TO_LOGFIRE has no effect here — instrument.py passes
# send_to_logfire as an explicit kwarg, which short-circuits the env lookup.)
os.environ["LOGFIRE_TOKEN"] = ""
# Same for DeepSeek: model_chain builds its provider at import when the key is set,
# so a developer's real DEEPSEEK_API_KEY must not reach tests (they install their
# own provider where they need one). Empty -> falsy -> Gemini-only chain.
os.environ["DEEPSEEK_API_KEY"] = ""

# Patch create_engine at the sqlalchemy level BEFORE database.py is imported.
# This prevents actual DB connection attempts while accepting all pool args.
_mock_engine = MagicMock()
_mock_session_factory = MagicMock()

_engine_patch = patch("sqlalchemy.create_engine", return_value=_mock_engine)
_engine_patch.start()

# Also patch the import in database.py directly (Python caches the name binding)
_db_engine_patch = patch("ai_api.database.create_engine", return_value=_mock_engine)


@pytest.fixture(scope="session", autouse=True)
def patch_google_provider():
    """Patch GoogleProvider before agent/core.py is first imported."""
    with patch("pydantic_ai.providers.google.GoogleProvider") as mock:
        mock.return_value = MagicMock()
        yield mock


@pytest.fixture(autouse=True)
def no_process_heartbeats():
    """No Redis in tests: /admin/settings and /admin/processes see no live
    heartbeats unless a test patches ``ai_api.routes.admin.read_processes``."""
    with patch("ai_api.routes.admin.read_processes", AsyncMock(return_value=[])):
        yield


@pytest.fixture(autouse=True)
def no_llama_credit_reads():
    """No network in tests: the LlamaCloud balance reads as unknown (check
    skipped, fail-open) unless a test patches ``ai_api.llama_credits._fetch_balance``."""
    from ai_api import llama_credits

    llama_credits.reset_cache()
    with patch("ai_api.llama_credits._fetch_balance", AsyncMock(return_value=None)):
        yield
    llama_credits.reset_cache()


@pytest.fixture
def llamaparse_parser(monkeypatch):
    """LlamaParse is the parser that will run (``PDF_PARSER=llamaparse`` + a key), so
    the KB credit check applies. Returns the dict of runtime-setting overrides it
    reads (``llama_credits_reserve``, ``llamaparse_tier``), defaults 0 and ``cost_effective``."""
    from ai_api.config import settings
    from ai_api.runtime_config import runtime_config

    values = {
        "pdf_parser": "llamaparse",
        "llama_credits_reserve": 0,
        "llamaparse_tier": "cost_effective",
    }
    # Patch the class, not the instance: undoing an instance patch would leave the
    # bound method behind as an instance attribute and shadow later class patches.
    cls = type(runtime_config)
    real_get = cls.get
    monkeypatch.setattr(settings, "llama_cloud_api_key", "llx-test")
    monkeypatch.setattr(
        cls, "get", lambda self, key: values[key] if key in values else real_get(self, key)
    )
    return values
