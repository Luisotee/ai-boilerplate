"""
Integration tests for /chat/* endpoints.

Tests cover:
- POST /chat/enqueue with a command message (e.g., "/help") returns command response
- POST /chat/enqueue with missing required fields returns 422
- POST /chat/enqueue requires API key authentication
- POST /chat/save saves a message successfully
- POST /chat/save with missing required fields returns 422
- GET /chat/job/{id} returns job status
- GET /chat/job/{id} requires API key authentication
"""

import uuid
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch

from httpx import ASGITransport, AsyncClient

from tests.helpers.factories import make_conversation_message, make_user


# Patch the whitelist check so tests are not affected by env-level WHITELIST_PHONES.
# _is_whitelisted reads the whitelist at request time via
# runtime_config.get("whitelist_phones"), which falls back to the root .env value;
# patching it to always return True isolates tests. TestWhitelistEnforcement below
# deliberately does NOT patch it, and exercises the real matcher instead.
def _patch_whitelist():
    """Return a fresh patch for the whitelist check on each use."""
    return patch("ai_api.routes.chat._is_whitelisted", return_value=True)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

API_KEY = "test-api-key"
AUTH_HEADERS = {"X-API-Key": API_KEY}

TEST_JID = "5511999999999@s.whatsapp.net"


def _make_mock_db():
    """Create a mock database session with standard query chain support."""
    db = MagicMock()
    db.commit = MagicMock()
    db.refresh = MagicMock()
    db.add = MagicMock()
    db.rollback = MagicMock()
    return db


def _get_app_with_db_override(mock_db):
    """Import the app and override the get_db dependency."""
    from ai_api.database import get_db
    from ai_api.main import app

    def override_get_db():
        yield mock_db

    app.dependency_overrides[get_db] = override_get_db
    return app


def _cleanup_overrides():
    """Remove all dependency overrides from the app."""
    from ai_api.main import app

    app.dependency_overrides.clear()


# ---------------------------------------------------------------------------
# POST /chat/enqueue — Command messages
# ---------------------------------------------------------------------------


class TestEnqueueCommand:
    """Tests for POST /chat/enqueue with slash commands."""

    @patch("ai_api.main.init_db")
    @patch("ai_api.main.get_arq_redis", new_callable=AsyncMock)
    @patch("ai_api.main.cleanup_expired_documents")
    async def test_help_command_returns_command_response(
        self, mock_cleanup, mock_redis, mock_init_db
    ):
        """POST /chat/enqueue with '/help' returns is_command=True and help text."""
        mock_db = _make_mock_db()
        mock_user = make_user(whatsapp_jid=TEST_JID)

        with (
            _patch_whitelist(),
            patch("ai_api.routes.chat.get_or_create_user", return_value=mock_user),
        ):
            app = _get_app_with_db_override(mock_db)
            try:
                transport = ASGITransport(app=app)
                async with AsyncClient(transport=transport, base_url="http://test") as client:
                    response = await client.post(
                        "/chat/enqueue",
                        json={
                            "whatsapp_jid": TEST_JID,
                            "message": "/help",
                            "conversation_type": "private",
                        },
                        headers=AUTH_HEADERS,
                    )

                assert response.status_code == 200
                data = response.json()
                assert data["is_command"] is True
                assert "response" in data
                assert "/settings" in data["response"]
                assert "/tts" in data["response"]
                assert "/help" in data["response"]
            finally:
                _cleanup_overrides()

    @patch("ai_api.main.init_db")
    @patch("ai_api.main.get_arq_redis", new_callable=AsyncMock)
    @patch("ai_api.main.cleanup_expired_documents")
    async def test_settings_command_returns_preferences(
        self, mock_cleanup, mock_redis, mock_init_db
    ):
        """POST /chat/enqueue with '/settings' returns current user preferences."""
        mock_db = _make_mock_db()
        mock_user = make_user(whatsapp_jid=TEST_JID)

        # Mock preferences object for settings command
        mock_prefs = MagicMock()
        mock_prefs.tts_enabled = False
        mock_prefs.tts_language = "en"
        mock_prefs.stt_language = None

        with (
            _patch_whitelist(),
            patch("ai_api.routes.chat.get_or_create_user", return_value=mock_user),
            patch("ai_api.commands.get_or_create_preferences", return_value=mock_prefs),
        ):
            app = _get_app_with_db_override(mock_db)
            try:
                transport = ASGITransport(app=app)
                async with AsyncClient(transport=transport, base_url="http://test") as client:
                    response = await client.post(
                        "/chat/enqueue",
                        json={
                            "whatsapp_jid": TEST_JID,
                            "message": "/settings",
                            "conversation_type": "private",
                        },
                        headers=AUTH_HEADERS,
                    )

                assert response.status_code == 200
                data = response.json()
                assert data["is_command"] is True
                assert "TTS" in data["response"]
            finally:
                _cleanup_overrides()


# ---------------------------------------------------------------------------
# POST /chat/enqueue — Validation errors
# ---------------------------------------------------------------------------


class TestEnqueueValidation:
    """Tests for POST /chat/enqueue request validation."""

    @patch("ai_api.main.init_db")
    @patch("ai_api.main.get_arq_redis", new_callable=AsyncMock)
    @patch("ai_api.main.cleanup_expired_documents")
    async def test_missing_whatsapp_jid_returns_422(self, mock_cleanup, mock_redis, mock_init_db):
        """POST /chat/enqueue without whatsapp_jid returns 422."""
        from ai_api.main import app

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.post(
                "/chat/enqueue",
                json={
                    "message": "Hello",
                    "conversation_type": "private",
                },
                headers=AUTH_HEADERS,
            )

        assert response.status_code == 422

    @patch("ai_api.main.init_db")
    @patch("ai_api.main.get_arq_redis", new_callable=AsyncMock)
    @patch("ai_api.main.cleanup_expired_documents")
    async def test_missing_message_returns_422(self, mock_cleanup, mock_redis, mock_init_db):
        """POST /chat/enqueue without message field returns 422."""
        from ai_api.main import app

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.post(
                "/chat/enqueue",
                json={
                    "whatsapp_jid": TEST_JID,
                    "conversation_type": "private",
                },
                headers=AUTH_HEADERS,
            )

        assert response.status_code == 422

    @patch("ai_api.main.init_db")
    @patch("ai_api.main.get_arq_redis", new_callable=AsyncMock)
    @patch("ai_api.main.cleanup_expired_documents")
    async def test_missing_conversation_type_returns_422(
        self, mock_cleanup, mock_redis, mock_init_db
    ):
        """POST /chat/enqueue without conversation_type returns 422."""
        from ai_api.main import app

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.post(
                "/chat/enqueue",
                json={
                    "whatsapp_jid": TEST_JID,
                    "message": "Hello",
                },
                headers=AUTH_HEADERS,
            )

        assert response.status_code == 422

    @patch("ai_api.main.init_db")
    @patch("ai_api.main.get_arq_redis", new_callable=AsyncMock)
    @patch("ai_api.main.cleanup_expired_documents")
    async def test_invalid_conversation_type_returns_422(
        self, mock_cleanup, mock_redis, mock_init_db
    ):
        """POST /chat/enqueue with invalid conversation_type returns 422."""
        from ai_api.main import app

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.post(
                "/chat/enqueue",
                json={
                    "whatsapp_jid": TEST_JID,
                    "message": "Hello",
                    "conversation_type": "invalid_type",
                },
                headers=AUTH_HEADERS,
            )

        assert response.status_code == 422

    @patch("ai_api.main.init_db")
    @patch("ai_api.main.get_arq_redis", new_callable=AsyncMock)
    @patch("ai_api.main.cleanup_expired_documents")
    async def test_empty_body_returns_422(self, mock_cleanup, mock_redis, mock_init_db):
        """POST /chat/enqueue with empty JSON body returns 422."""
        from ai_api.main import app

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.post(
                "/chat/enqueue",
                json={},
                headers=AUTH_HEADERS,
            )

        assert response.status_code == 422


# ---------------------------------------------------------------------------
# POST /chat/enqueue — Authentication
# ---------------------------------------------------------------------------


class TestEnqueueAuth:
    """Tests for POST /chat/enqueue authentication requirements."""

    @patch("ai_api.main.init_db")
    @patch("ai_api.main.get_arq_redis", new_callable=AsyncMock)
    @patch("ai_api.main.cleanup_expired_documents")
    async def test_missing_api_key_returns_401(self, mock_cleanup, mock_redis, mock_init_db):
        """POST /chat/enqueue without API key returns 401."""
        from ai_api.main import app

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.post(
                "/chat/enqueue",
                json={
                    "whatsapp_jid": TEST_JID,
                    "message": "/help",
                    "conversation_type": "private",
                },
            )

        assert response.status_code == 401
        assert "API key" in response.json()["detail"]

    @patch("ai_api.main.init_db")
    @patch("ai_api.main.get_arq_redis", new_callable=AsyncMock)
    @patch("ai_api.main.cleanup_expired_documents")
    async def test_wrong_api_key_returns_401(self, mock_cleanup, mock_redis, mock_init_db):
        """POST /chat/enqueue with incorrect API key returns 401."""
        from ai_api.main import app

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.post(
                "/chat/enqueue",
                json={
                    "whatsapp_jid": TEST_JID,
                    "message": "/help",
                    "conversation_type": "private",
                },
                headers={"X-API-Key": "wrong-key-value"},
            )

        assert response.status_code == 401


# ---------------------------------------------------------------------------
# POST /chat/save
# ---------------------------------------------------------------------------


class TestSaveMessage:
    """Tests for POST /chat/save endpoint."""

    @patch("ai_api.main.init_db")
    @patch("ai_api.main.get_arq_redis", new_callable=AsyncMock)
    @patch("ai_api.main.cleanup_expired_documents")
    async def test_save_message_success(self, mock_cleanup, mock_redis, mock_init_db):
        """POST /chat/save with valid payload returns success."""
        mock_db = _make_mock_db()
        mock_msg = make_conversation_message(role="user", content="Hello world")

        with (
            _patch_whitelist(),
            patch("ai_api.routes.chat.create_embedding_service", return_value=None),
            patch("ai_api.routes.chat.save_message", return_value=mock_msg),
        ):
            app = _get_app_with_db_override(mock_db)
            try:
                transport = ASGITransport(app=app)
                async with AsyncClient(transport=transport, base_url="http://test") as client:
                    response = await client.post(
                        "/chat/save",
                        json={
                            "whatsapp_jid": TEST_JID,
                            "message": "Hello world",
                            "conversation_type": "private",
                        },
                        headers=AUTH_HEADERS,
                    )

                assert response.status_code == 200
                data = response.json()
                assert data["success"] is True
            finally:
                _cleanup_overrides()

    @patch("ai_api.main.init_db")
    @patch("ai_api.main.get_arq_redis", new_callable=AsyncMock)
    @patch("ai_api.main.cleanup_expired_documents")
    async def test_save_message_with_group_context(self, mock_cleanup, mock_redis, mock_init_db):
        """POST /chat/save with group context (sender_name) prepends name to content."""
        mock_db = _make_mock_db()
        mock_msg = make_conversation_message(
            role="user", content="Alice: Hello group", sender_name="Alice"
        )

        with (
            _patch_whitelist(),
            patch("ai_api.routes.chat.create_embedding_service", return_value=None),
            patch("ai_api.routes.chat.save_message", return_value=mock_msg) as mock_save,
        ):
            app = _get_app_with_db_override(mock_db)
            try:
                transport = ASGITransport(app=app)
                async with AsyncClient(transport=transport, base_url="http://test") as client:
                    response = await client.post(
                        "/chat/save",
                        json={
                            "whatsapp_jid": "120363001@g.us",
                            "message": "Hello group",
                            "conversation_type": "group",
                            "sender_jid": "456@s.whatsapp.net",
                            "sender_name": "Alice",
                        },
                        headers=AUTH_HEADERS,
                    )

                assert response.status_code == 200
                # Verify save_message was called with content prefixed by sender_name
                call_args = mock_save.call_args
                saved_content = (
                    call_args[0][3]
                    if len(call_args[0]) > 3
                    else call_args[1].get("content", call_args[0][3])
                )
                assert "Alice" in saved_content
            finally:
                _cleanup_overrides()

    @patch("ai_api.main.init_db")
    @patch("ai_api.main.get_arq_redis", new_callable=AsyncMock)
    @patch("ai_api.main.cleanup_expired_documents")
    async def test_save_message_missing_fields_returns_422(
        self, mock_cleanup, mock_redis, mock_init_db
    ):
        """POST /chat/save with missing required fields returns 422."""
        from ai_api.main import app

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.post(
                "/chat/save",
                json={
                    "whatsapp_jid": TEST_JID,
                    # missing message and conversation_type
                },
                headers=AUTH_HEADERS,
            )

        assert response.status_code == 422

    @patch("ai_api.main.init_db")
    @patch("ai_api.main.get_arq_redis", new_callable=AsyncMock)
    @patch("ai_api.main.cleanup_expired_documents")
    async def test_save_message_requires_auth(self, mock_cleanup, mock_redis, mock_init_db):
        """POST /chat/save without API key returns 401."""
        from ai_api.main import app

        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.post(
                "/chat/save",
                json={
                    "whatsapp_jid": TEST_JID,
                    "message": "Hello",
                    "conversation_type": "private",
                },
            )

        assert response.status_code == 401


# ---------------------------------------------------------------------------
# GET /chat/job/{job_id}
# ---------------------------------------------------------------------------


class TestGetJobStatus:
    """Tests for GET /chat/job/{job_id} endpoint."""

    @patch("ai_api.main.init_db")
    @patch("ai_api.main.get_arq_redis", new_callable=AsyncMock)
    @patch("ai_api.main.cleanup_expired_documents")
    async def test_queued_job_returns_status(self, mock_cleanup, mock_redis_init, mock_init_db):
        """GET /chat/job/{id} for a new (queued) job returns status=queued."""
        job_id = str(uuid.uuid4())

        mock_redis = AsyncMock()
        mock_redis.get = AsyncMock(return_value=None)  # no metadata
        mock_redis.lrange = AsyncMock(return_value=[])  # no chunks
        mock_redis.close = AsyncMock()

        @asynccontextmanager
        async def mock_get_redis_client():
            yield mock_redis

        with patch("ai_api.routes.chat.get_redis_client", mock_get_redis_client):
            from ai_api.main import app

            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                response = await client.get(
                    f"/chat/job/{job_id}",
                    headers=AUTH_HEADERS,
                )

        assert response.status_code == 200
        data = response.json()
        assert data["job_id"] == job_id
        assert data["status"] == "queued"
        assert data["complete"] is False
        assert data["chunks"] == []
        assert data["total_chunks"] == 0
        assert data["full_response"] is None

    @patch("ai_api.main.init_db")
    @patch("ai_api.main.get_arq_redis", new_callable=AsyncMock)
    @patch("ai_api.main.cleanup_expired_documents")
    async def test_complete_job_returns_full_response(
        self, mock_cleanup, mock_redis_init, mock_init_db
    ):
        """GET /chat/job/{id} for a complete job includes full_response."""
        job_id = str(uuid.uuid4())

        import json

        chunks_data = [
            json.dumps({"index": 0, "content": "Hello ", "timestamp": "2025-01-01T00:00:00"}),
            json.dumps({"index": 1, "content": "world!", "timestamp": "2025-01-01T00:00:01"}),
        ]

        metadata = json.dumps(
            {
                "user_id": str(uuid.uuid4()),
                "whatsapp_jid": TEST_JID,
                "message": "Hi",
                "conversation_type": "private",
            }
        )

        mock_redis = AsyncMock()
        mock_redis.get = AsyncMock(return_value=metadata)  # metadata exists -> complete
        mock_redis.lrange = AsyncMock(return_value=[c.encode() for c in chunks_data])
        mock_redis.close = AsyncMock()

        @asynccontextmanager
        async def mock_get_redis_client():
            yield mock_redis

        with patch("ai_api.routes.chat.get_redis_client", mock_get_redis_client):
            from ai_api.main import app

            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                response = await client.get(
                    f"/chat/job/{job_id}",
                    headers=AUTH_HEADERS,
                )

        assert response.status_code == 200
        data = response.json()
        assert data["job_id"] == job_id
        assert data["status"] == "complete"
        assert data["complete"] is True
        assert data["total_chunks"] == 2
        assert data["full_response"] == "Hello world!"
        assert len(data["chunks"]) == 2
        assert data["chunks"][0]["content"] == "Hello "
        assert data["chunks"][1]["content"] == "world!"

    @patch("ai_api.main.init_db")
    @patch("ai_api.main.get_arq_redis", new_callable=AsyncMock)
    @patch("ai_api.main.cleanup_expired_documents")
    async def test_in_progress_job_returns_partial_chunks(
        self, mock_cleanup, mock_redis_init, mock_init_db
    ):
        """GET /chat/job/{id} for an in-progress job returns chunks but not complete."""
        job_id = str(uuid.uuid4())

        import json

        chunks_data = [
            json.dumps({"index": 0, "content": "Partial ", "timestamp": "2025-01-01T00:00:00"}),
        ]

        mock_redis = AsyncMock()
        mock_redis.get = AsyncMock(return_value=None)  # no metadata yet
        mock_redis.lrange = AsyncMock(return_value=[c.encode() for c in chunks_data])
        mock_redis.close = AsyncMock()

        @asynccontextmanager
        async def mock_get_redis_client():
            yield mock_redis

        with patch("ai_api.routes.chat.get_redis_client", mock_get_redis_client):
            from ai_api.main import app

            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                response = await client.get(
                    f"/chat/job/{job_id}",
                    headers=AUTH_HEADERS,
                )

        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "in_progress"
        assert data["complete"] is False
        assert data["total_chunks"] == 1
        assert data["full_response"] is None

    @patch("ai_api.main.init_db")
    @patch("ai_api.main.get_arq_redis", new_callable=AsyncMock)
    @patch("ai_api.main.cleanup_expired_documents")
    async def test_failed_job_surfaces_error(self, mock_cleanup, mock_redis_init, mock_init_db):
        """GET /chat/job/{id} for a failed job returns status=failed + error.

        Guards the fast-fail path: when the processor writes terminal metadata
        with status='failed', the route must (a) report 'failed' (not 'complete'),
        (b) keep complete=False, and (c) include the error string so TS clients
        can log it before throwing.
        """
        job_id = str(uuid.uuid4())

        import json

        metadata = json.dumps(
            {
                "user_id": str(uuid.uuid4()),
                "whatsapp_jid": TEST_JID,
                "message": "Hi",
                "conversation_type": "private",
                "status": "failed",
                "error": "404 model not found",
            }
        )

        mock_redis = AsyncMock()
        mock_redis.get = AsyncMock(return_value=metadata)
        mock_redis.lrange = AsyncMock(return_value=[])  # no chunks (failed early)
        mock_redis.close = AsyncMock()

        @asynccontextmanager
        async def mock_get_redis_client():
            yield mock_redis

        with patch("ai_api.routes.chat.get_redis_client", mock_get_redis_client):
            from ai_api.main import app

            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                response = await client.get(
                    f"/chat/job/{job_id}",
                    headers=AUTH_HEADERS,
                )

        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "failed"
        assert data["complete"] is False
        assert data["full_response"] is None
        assert data["error"] == "404 model not found"

    @patch("ai_api.main.init_db")
    @patch("ai_api.main.get_arq_redis", new_callable=AsyncMock)
    @patch("ai_api.main.cleanup_expired_documents")
    async def test_job_status_requires_auth(self, mock_cleanup, mock_redis_init, mock_init_db):
        """GET /chat/job/{id} without API key returns 401."""
        from ai_api.main import app

        job_id = str(uuid.uuid4())
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.get(f"/chat/job/{job_id}")

        assert response.status_code == 401


# ---------------------------------------------------------------------------
# POST /chat/enqueue — Regular message queueing
# ---------------------------------------------------------------------------


class TestEnqueueRegularMessage:
    """Tests for POST /chat/enqueue with non-command messages."""

    @patch("ai_api.main.init_db")
    @patch("ai_api.main.get_arq_redis", new_callable=AsyncMock)
    @patch("ai_api.main.cleanup_expired_documents")
    async def test_regular_message_returns_job_id(
        self, mock_cleanup, mock_redis_init, mock_init_db
    ):
        """POST /chat/enqueue with regular text returns job_id and status=queued."""
        mock_db = _make_mock_db()
        mock_user = make_user(whatsapp_jid=TEST_JID)
        mock_msg = make_conversation_message(
            role="user", content="Hello AI", user_id=str(mock_user.id)
        )

        mock_redis = AsyncMock()
        mock_redis.xadd = AsyncMock(return_value=b"1234567890-0")
        mock_redis.set = AsyncMock()
        mock_redis.close = AsyncMock()

        @asynccontextmanager
        async def mock_get_redis_client():
            yield mock_redis

        with (
            _patch_whitelist(),
            patch("ai_api.routes.chat.get_or_create_user", return_value=mock_user),
            patch("ai_api.routes.chat.create_embedding_service", return_value=None),
            patch("ai_api.routes.chat.save_message", return_value=mock_msg),
            patch("ai_api.routes.chat.get_redis_client", mock_get_redis_client),
            patch("ai_api.routes.chat.add_message_to_stream", new_callable=AsyncMock),
        ):
            app = _get_app_with_db_override(mock_db)
            try:
                transport = ASGITransport(app=app)
                async with AsyncClient(transport=transport, base_url="http://test") as client:
                    response = await client.post(
                        "/chat/enqueue",
                        json={
                            "whatsapp_jid": TEST_JID,
                            "message": "Hello AI",
                            "conversation_type": "private",
                        },
                        headers=AUTH_HEADERS,
                    )

                assert response.status_code == 200
                data = response.json()
                assert "job_id" in data
                assert data["status"] == "queued"
                assert data["message"] == "Job queued successfully"
            finally:
                _cleanup_overrides()


# ---------------------------------------------------------------------------
# POST /chat (synchronous) — model errors
# ---------------------------------------------------------------------------


class TestSyncChatModelErrors:
    """A failed model chain answers 503 (retryable) without leaking provider detail;
    anything else stays a generic 500. Neither saves an assistant turn."""

    @staticmethod
    def _failing_agent(exc):
        async def failing(*_args, **_kwargs):
            raise exc
            yield  # unreachable — makes this an async generator

        return failing

    async def _post(self, exc):
        mock_db = _make_mock_db()
        mock_user = make_user(whatsapp_jid=TEST_JID)
        with (
            _patch_whitelist(),
            patch("ai_api.routes.chat.get_conversation_history", return_value=[]),
            patch("ai_api.routes.chat.get_or_create_user", return_value=mock_user),
            patch("ai_api.routes.chat.create_embedding_service", return_value=None),
            patch("ai_api.routes.chat.save_message") as mock_save,
            patch("ai_api.routes.chat.get_ai_response", self._failing_agent(exc)),
        ):
            app = _get_app_with_db_override(mock_db)
            try:
                transport = ASGITransport(app=app)
                async with AsyncClient(transport=transport, base_url="http://test") as client:
                    response = await client.post(
                        "/chat",
                        json={
                            "whatsapp_jid": TEST_JID,
                            "message": "Hi",
                            "conversation_type": "private",
                        },
                        headers=AUTH_HEADERS,
                    )
            finally:
                _cleanup_overrides()
        roles = [c.args[2] for c in mock_save.call_args_list]
        return response, roles

    @patch("ai_api.main.init_db")
    @patch("ai_api.main.get_arq_redis", new_callable=AsyncMock)
    @patch("ai_api.main.cleanup_expired_documents")
    async def test_model_error_returns_503(self, *_):
        from pydantic_ai.exceptions import ModelHTTPError

        exc = ModelHTTPError(status_code=503, model_name="gemini-x", body={"secret": "detail"})
        response, roles = await self._post(exc)

        assert response.status_code == 503
        assert response.json()["detail"] == "AI model temporarily unavailable"
        assert "secret" not in response.text
        assert "assistant" not in roles

    @patch("ai_api.main.init_db")
    @patch("ai_api.main.get_arq_redis", new_callable=AsyncMock)
    @patch("ai_api.main.cleanup_expired_documents")
    async def test_other_error_returns_500(self, *_):
        response, roles = await self._post(RuntimeError("boom"))

        assert response.status_code == 500
        assert response.json()["detail"] == "Internal server error"
        assert "assistant" not in roles


class TestSyncChatMarkdownSanitising:
    """The sync /chat path applies the same Markdown → WhatsApp backstop as the
    stream processor, to both the returned and the saved reply."""

    @patch("ai_api.main.init_db")
    @patch("ai_api.main.get_arq_redis", new_callable=AsyncMock)
    @patch("ai_api.main.cleanup_expired_documents")
    async def test_reply_is_converted_before_return_and_save(self, *_):
        async def streaming(*_args, **_kwargs):
            yield "## Result\n"
            yield "**Yes** — see [docs](https://example.com)"

        mock_db = _make_mock_db()
        mock_user = make_user(whatsapp_jid=TEST_JID)
        with (
            _patch_whitelist(),
            patch("ai_api.routes.chat.get_conversation_history", return_value=[]),
            patch("ai_api.routes.chat.get_or_create_user", return_value=mock_user),
            patch("ai_api.routes.chat.create_embedding_service", return_value=None),
            patch("ai_api.routes.chat.save_message") as mock_save,
            patch("ai_api.routes.chat.get_ai_response", streaming),
        ):
            app = _get_app_with_db_override(mock_db)
            try:
                transport = ASGITransport(app=app)
                async with AsyncClient(transport=transport, base_url="http://test") as client:
                    response = await client.post(
                        "/chat",
                        json={
                            "whatsapp_jid": TEST_JID,
                            "message": "Hi",
                            "conversation_type": "private",
                        },
                        headers=AUTH_HEADERS,
                    )
            finally:
                _cleanup_overrides()

        expected = "*Result*\n*Yes* — see docs: https://example.com"
        assert response.status_code == 200
        assert response.json()["response"] == expected
        saved = [c.args[3] for c in mock_save.call_args_list if c.args[2] == "assistant"]
        assert saved == [expected]


class TestSyncChatMessageId:
    """The sync /chat path saves the platform message id like /chat/save and
    /chat/enqueue, so /chat/revoke and /chat/edit can find the row."""

    @patch("ai_api.main.init_db")
    @patch("ai_api.main.get_arq_redis", new_callable=AsyncMock)
    @patch("ai_api.main.cleanup_expired_documents")
    async def test_user_message_is_saved_with_its_message_id(self, *_):
        async def streaming(*_args, **_kwargs):
            yield "ok"

        mock_db = _make_mock_db()
        mock_user = make_user(whatsapp_jid=TEST_JID)
        with (
            _patch_whitelist(),
            patch("ai_api.routes.chat.get_conversation_history", return_value=[]),
            patch("ai_api.routes.chat.get_or_create_user", return_value=mock_user),
            patch("ai_api.routes.chat.create_embedding_service", return_value=None),
            patch("ai_api.routes.chat.save_message") as mock_save,
            patch("ai_api.routes.chat.get_ai_response", streaming),
        ):
            app = _get_app_with_db_override(mock_db)
            try:
                transport = ASGITransport(app=app)
                async with AsyncClient(transport=transport, base_url="http://test") as client:
                    response = await client.post(
                        "/chat",
                        json={
                            "whatsapp_jid": TEST_JID,
                            "message": "Hi",
                            "conversation_type": "private",
                            "whatsapp_message_id": "MSG-1",
                        },
                        headers=AUTH_HEADERS,
                    )
            finally:
                _cleanup_overrides()

        assert response.status_code == 200
        user_saves = [c for c in mock_save.call_args_list if c.args[2] == "user"]
        assert len(user_saves) == 1
        assert user_saves[0].kwargs["whatsapp_message_id"] == "MSG-1"


# ---------------------------------------------------------------------------
# Whitelist — exercised for real (no _is_whitelisted patch)
# ---------------------------------------------------------------------------


class TestWhitelistEnforcement:
    """End-to-end check of the real matcher on the route.

    Under Baileys v7 the chat is LID-addressed, so `whatsapp_jid` is an
    anonymized `@lid` whose digits are not a phone. A bare-phone whitelist entry
    can only admit it via the `phone` field the client already sends.
    """

    PHONE = "4915755945319"
    LID_JID = "109994229891095@lid"

    @staticmethod
    def _patch_runtime_whitelist(value: str):
        """Route only whitelist_phones through `value`; other keys stay real."""
        from ai_api import runtime_config as rc_module
        from ai_api.routes.chat import _parse_whitelist

        _parse_whitelist.cache_clear()
        real_get = rc_module.runtime_config.get

        def fake_get(key, *args, **kwargs):
            if key == "whitelist_phones":
                return value
            return real_get(key, *args, **kwargs)

        return patch("ai_api.routes.chat.runtime_config.get", side_effect=fake_get)

    async def _post(self, body):
        mock_db = _make_mock_db()
        mock_user = make_user(whatsapp_jid=self.LID_JID)
        with patch("ai_api.routes.chat.get_or_create_user", return_value=mock_user):
            app = _get_app_with_db_override(mock_db)
            try:
                transport = ASGITransport(app=app)
                async with AsyncClient(transport=transport, base_url="http://test") as client:
                    return await client.post("/chat/enqueue", json=body, headers=AUTH_HEADERS)
            finally:
                _cleanup_overrides()

    @patch("ai_api.main.init_db")
    @patch("ai_api.main.get_arq_redis", new_callable=AsyncMock)
    @patch("ai_api.main.cleanup_expired_documents")
    async def test_bare_phone_admits_a_lid_chat(self, _cleanup, _redis, _init_db):
        with self._patch_runtime_whitelist(self.PHONE):
            response = await self._post(
                {
                    "whatsapp_jid": self.LID_JID,
                    "message": "/help",
                    "conversation_type": "private",
                    "phone": f"+{self.PHONE}",
                }
            )
        assert response.status_code == 200

    @patch("ai_api.main.init_db")
    @patch("ai_api.main.get_arq_redis", new_callable=AsyncMock)
    @patch("ai_api.main.cleanup_expired_documents")
    async def test_same_chat_without_phone_is_blocked(self, _cleanup, _redis, _init_db):
        # Fail closed when the LID<->PN mapping has not resolved yet.
        with self._patch_runtime_whitelist(self.PHONE):
            response = await self._post(
                {
                    "whatsapp_jid": self.LID_JID,
                    "message": "/help",
                    "conversation_type": "private",
                }
            )
        assert response.status_code == 403


# ---------------------------------------------------------------------------
# Inbound dedup (platform redeliveries)
# ---------------------------------------------------------------------------


def _fake_redis_client(fake):
    """Patchable stand-in for get_redis_client() yielding one fakeredis client."""

    @asynccontextmanager
    async def _client():
        yield fake

    return _client


class TestInboundDedup:
    @patch("ai_api.main.init_db")
    @patch("ai_api.main.get_arq_redis", new_callable=AsyncMock)
    @patch("ai_api.main.cleanup_expired_documents")
    async def test_redelivered_enqueue_is_dropped(self, mock_cleanup, mock_redis, mock_init_db):
        import fakeredis

        fake = fakeredis.FakeAsyncRedis()
        mock_db = _make_mock_db()
        user = make_user(whatsapp_jid=TEST_JID)
        saved = make_conversation_message(role="user", content="hi")
        with (
            _patch_whitelist(),
            patch("ai_api.routes.chat.get_redis_client", _fake_redis_client(fake)),
            patch("ai_api.routes.chat.get_or_create_user", return_value=user),
            patch("ai_api.routes.chat._record_client"),
            patch("ai_api.routes.chat.create_embedding_service", return_value=None),
            patch("ai_api.routes.chat.save_message", return_value=saved) as mock_save,
            patch("ai_api.routes.chat.add_message_to_stream", new_callable=AsyncMock) as mock_xadd,
        ):
            app = _get_app_with_db_override(mock_db)
            try:
                body = {
                    "whatsapp_jid": TEST_JID,
                    "message": "hi",
                    "conversation_type": "private",
                    "whatsapp_message_id": "WAMID-1",
                }
                async with AsyncClient(
                    transport=ASGITransport(app=app), base_url="http://test"
                ) as client:
                    first = await client.post("/chat/enqueue", json=body, headers=AUTH_HEADERS)
                    second = await client.post("/chat/enqueue", json=body, headers=AUTH_HEADERS)
            finally:
                _cleanup_overrides()

        assert first.status_code == 200 and "job_id" in first.json()
        assert second.status_code == 200
        assert second.json()["duplicate"] is True
        assert mock_save.call_count == 1
        assert mock_xadd.await_count == 1

    @patch("ai_api.main.init_db")
    @patch("ai_api.main.get_arq_redis", new_callable=AsyncMock)
    @patch("ai_api.main.cleanup_expired_documents")
    async def test_failed_enqueue_releases_the_claim(self, mock_cleanup, mock_redis, mock_init_db):
        import fakeredis

        fake = fakeredis.FakeAsyncRedis()
        mock_db = _make_mock_db()
        with (
            _patch_whitelist(),
            patch("ai_api.routes.chat.get_redis_client", _fake_redis_client(fake)),
            patch("ai_api.routes.chat.get_or_create_user", side_effect=RuntimeError("db down")),
        ):
            app = _get_app_with_db_override(mock_db)
            try:
                body = {
                    "whatsapp_jid": TEST_JID,
                    "message": "hi",
                    "conversation_type": "private",
                    "whatsapp_message_id": "WAMID-2",
                }
                async with AsyncClient(
                    transport=ASGITransport(app=app), base_url="http://test"
                ) as client:
                    response = await client.post("/chat/enqueue", json=body, headers=AUTH_HEADERS)
            finally:
                _cleanup_overrides()

        assert response.status_code == 500
        from ai_api.services.dedup import dedup_key

        assert await fake.exists(dedup_key(TEST_JID, "WAMID-2")) == 0

    @patch("ai_api.main.init_db")
    @patch("ai_api.main.get_arq_redis", new_callable=AsyncMock)
    @patch("ai_api.main.cleanup_expired_documents")
    async def test_failed_command_releases_the_claim(self, mock_cleanup, mock_redis, mock_init_db):
        import fakeredis

        fake = fakeredis.FakeAsyncRedis()
        mock_db = _make_mock_db()
        with (
            _patch_whitelist(),
            patch("ai_api.routes.chat.get_redis_client", _fake_redis_client(fake)),
            patch("ai_api.routes.chat.get_or_create_user", side_effect=RuntimeError("db down")),
        ):
            app = _get_app_with_db_override(mock_db)
            try:
                body = {
                    "whatsapp_jid": TEST_JID,
                    "message": "/help",
                    "conversation_type": "private",
                    "whatsapp_message_id": "WAMID-CMD",
                }
                async with AsyncClient(
                    transport=ASGITransport(app=app, raise_app_exceptions=False),
                    base_url="http://test",
                ) as client:
                    response = await client.post("/chat/enqueue", json=body, headers=AUTH_HEADERS)
            finally:
                _cleanup_overrides()

        assert response.status_code == 500
        from ai_api.services.dedup import dedup_key

        assert await fake.exists(dedup_key(TEST_JID, "WAMID-CMD")) == 0

    @patch("ai_api.main.init_db")
    @patch("ai_api.main.get_arq_redis", new_callable=AsyncMock)
    @patch("ai_api.main.cleanup_expired_documents")
    async def test_redelivered_save_is_dropped(self, mock_cleanup, mock_redis, mock_init_db):
        import fakeredis

        fake = fakeredis.FakeAsyncRedis()
        mock_db = _make_mock_db()
        saved = make_conversation_message(role="user", content="chatter")
        with (
            _patch_whitelist(),
            patch("ai_api.routes.chat.get_redis_client", _fake_redis_client(fake)),
            patch("ai_api.routes.chat.create_embedding_service", return_value=None),
            patch("ai_api.routes.chat.save_message", return_value=saved) as mock_save,
        ):
            app = _get_app_with_db_override(mock_db)
            try:
                body = {
                    "whatsapp_jid": "120363000000000000@g.us",
                    "message": "chatter",
                    "conversation_type": "group",
                    "whatsapp_message_id": "WAMID-3",
                }
                async with AsyncClient(
                    transport=ASGITransport(app=app), base_url="http://test"
                ) as client:
                    first = await client.post("/chat/save", json=body, headers=AUTH_HEADERS)
                    second = await client.post("/chat/save", json=body, headers=AUTH_HEADERS)
            finally:
                _cleanup_overrides()

        assert first.json() == {"success": True}
        assert second.json() == {"success": True, "duplicate": True}
        assert mock_save.call_count == 1


class TestEnqueueAlbum:
    @patch("ai_api.main.init_db")
    @patch("ai_api.main.get_arq_redis", new_callable=AsyncMock)
    @patch("ai_api.main.cleanup_expired_documents")
    async def test_several_images_are_one_job(self, mock_cleanup, mock_redis, mock_init_db):
        import fakeredis

        fake = fakeredis.FakeAsyncRedis()
        user = make_user(whatsapp_jid="tg:123")
        saved = make_conversation_message(role="user", content="x")
        with (
            _patch_whitelist(),
            patch("ai_api.routes.chat.get_redis_client", _fake_redis_client(fake)),
            patch("ai_api.routes.chat.get_or_create_user", return_value=user),
            patch("ai_api.routes.chat._record_client"),
            patch("ai_api.routes.chat.create_embedding_service", return_value=None),
            patch("ai_api.routes.chat.save_message", return_value=saved) as mock_save,
            patch("ai_api.routes.chat.add_message_to_stream", new_callable=AsyncMock) as mock_xadd,
        ):
            app = _get_app_with_db_override(_make_mock_db())
            try:
                body = {
                    "whatsapp_jid": "tg:123",
                    "message": "our trip",
                    "conversation_type": "private",
                    "client_id": "telegram",
                    "images": [
                        {"data": "aGk=", "mimetype": "image/jpeg"},
                        {"data": "aG8=", "mimetype": "image/jpeg"},
                    ],
                }
                async with AsyncClient(
                    transport=ASGITransport(app=app), base_url="http://test"
                ) as client:
                    response = await client.post("/chat/enqueue", json=body, headers=AUTH_HEADERS)
            finally:
                _cleanup_overrides()

        assert response.status_code == 200
        job_data = mock_xadd.await_args.kwargs["job_data"]
        assert job_data["has_image"] == "true" and job_data["image_count"] == "2"
        assert mock_save.call_args.args[3] == "[2 images: our trip]"
        from ai_api.queue.utils import get_job_images

        stored = await get_job_images(fake, job_data["job_id"], "image/jpeg", 2)
        assert [data for data, _ in stored] == ["aGk=", "aG8="]


class TestChatPdfSizeCap:
    @patch("ai_api.main.init_db")
    @patch("ai_api.main.get_arq_redis", new_callable=AsyncMock)
    @patch("ai_api.main.cleanup_expired_documents")
    async def test_oversized_pdf_is_answered_and_the_dedup_claim_is_kept(
        self, mock_cleanup, mock_redis, mock_init_db
    ):
        import base64

        import fakeredis

        from ai_api.config import settings

        fake = fakeredis.FakeAsyncRedis()
        user = make_user(whatsapp_jid=TEST_JID)
        saved = make_conversation_message(role="user", content="x")
        body = {
            "whatsapp_jid": TEST_JID,
            "message": "read this",
            "conversation_type": "private",
            "whatsapp_message_id": "WAMID-BIG",
            # A real PDF header, so the size check is what refuses it.
            "document_data": base64.b64encode(b"%PDF-1.7\n" + b"x" * (2 * 1024 * 1024)).decode(),
            "document_mimetype": "application/pdf",
            "document_filename": "big.pdf",
        }
        with (
            _patch_whitelist(),
            patch.object(settings, "chat_pdf_max_mb", 2),
            patch("ai_api.routes.chat.get_redis_client", _fake_redis_client(fake)),
            patch("ai_api.routes.chat.get_or_create_user", return_value=user),
            patch("ai_api.routes.chat._record_client"),
            patch("ai_api.routes.chat.create_embedding_service", return_value=None),
            patch("ai_api.routes.chat.save_message", return_value=saved) as mock_save,
            patch("ai_api.routes.chat.add_message_to_stream", new_callable=AsyncMock) as mock_xadd,
        ):
            app = _get_app_with_db_override(_make_mock_db())
            try:
                async with AsyncClient(
                    transport=ASGITransport(app=app), base_url="http://test"
                ) as client:
                    response = await client.post("/chat/enqueue", json=body, headers=AUTH_HEADERS)
                    from ai_api.services.dedup import claim_inbound

                    # Kept: the refusal is a delivered reply, not a failure, so a
                    # redelivery of the same message id must not answer twice.
                    assert await claim_inbound(fake, TEST_JID, "WAMID-BIG") is False
            finally:
                _cleanup_overrides()

        # The refusal reaches the user as a normal reply, before the turn is
        # saved and without queueing a job.
        assert response.status_code == 200
        payload = response.json()
        assert payload["is_command"] is True
        assert "2 MB" in payload["response"]
        mock_save.assert_not_called()
        mock_xadd.assert_not_awaited()


# ---------------------------------------------------------------------------
# Reply images: media on GET /chat/job/{id} and GET /chat/job/{id}/media/{i}
# ---------------------------------------------------------------------------

_MEDIA_META = {
    "user_id": "u",
    "whatsapp_jid": TEST_JID,
    "message": "Hi",
    "conversation_type": "private",
    "media": [
        {
            "index": 0,
            "caption": "Fire map",
            "mimetype": "image/png",
            "url": "https://maps.example.com/fire.png",
        }
    ],
}
_PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 10


def _media_redis(metadata: dict | None, media: dict[str, bytes]):
    import json

    async def get(key):
        if key.startswith("job:meta:"):
            return json.dumps(metadata) if metadata is not None else None
        return media.get(key)

    mock_redis = AsyncMock()
    mock_redis.get = AsyncMock(side_effect=get)
    mock_redis.lrange = AsyncMock(
        return_value=[
            json.dumps({"index": 0, "content": "", "timestamp": "2026-01-01T00:00:00"}).encode()
        ]
    )

    @asynccontextmanager
    async def mock_get_redis_client():
        yield mock_redis

    return mock_get_redis_client


@patch("ai_api.main.init_db")
@patch("ai_api.main.get_arq_redis", new_callable=AsyncMock)
@patch("ai_api.main.cleanup_expired_documents")
class TestJobMedia:
    async def _get(self, path, metadata, media, headers=AUTH_HEADERS):
        with patch("ai_api.routes.chat.get_redis_client", _media_redis(metadata, media)):
            from ai_api.main import app

            transport = ASGITransport(app=app)
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                return await client.get(path, headers=headers)

    async def test_status_lists_media_when_complete(self, *_mocks):
        response = await self._get("/chat/job/j1", _MEDIA_META, {})
        data = response.json()
        assert data["complete"] is True
        assert data["full_response"] == ""
        assert data["media"] == _MEDIA_META["media"]

    async def test_status_without_media_has_null_media(self, *_mocks):
        meta = {k: v for k, v in _MEDIA_META.items() if k != "media"}
        response = await self._get("/chat/job/j1", meta, {})
        assert response.json()["media"] is None

    async def test_media_route_returns_bytes(self, *_mocks):
        response = await self._get("/chat/job/j1/media/0", _MEDIA_META, {"job:media:j1:0": _PNG})
        assert response.status_code == 200
        assert response.content == _PNG
        assert response.headers["content-type"] == "image/png"

    async def test_media_route_404_for_unknown_index(self, *_mocks):
        response = await self._get("/chat/job/j1/media/3", _MEDIA_META, {"job:media:j1:0": _PNG})
        assert response.status_code == 404

    async def test_media_route_404_when_bytes_expired(self, *_mocks):
        response = await self._get("/chat/job/j1/media/0", _MEDIA_META, {})
        assert response.status_code == 404

    async def test_media_route_404_for_unknown_job(self, *_mocks):
        response = await self._get("/chat/job/nope/media/0", None, {})
        assert response.status_code == 404

    async def test_media_route_requires_api_key(self, *_mocks):
        response = await self._get(
            "/chat/job/j1/media/0", _MEDIA_META, {"job:media:j1:0": _PNG}, headers={}
        )
        assert response.status_code == 401
