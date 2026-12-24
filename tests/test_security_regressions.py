from __future__ import annotations

import logging
import threading
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from nicegui import app as nicegui_app
from nicegui.testing import User

from app.core import access_key_service, rate_limit
from app.core.access_key_service import AccessKeyService
from app.core.auth_middleware import AuthMiddleware
from app.core.database import get_db_connection
from app.core.middleware import BODY_LIMIT_BYTES
from app.core.migrations import upgrade_metastore
from app.core.settings import get_settings
from app.main import app
from tests.conftest import TEST_ADMIN_KEY


def test_admin_auth_uses_router_path_and_rejects_ambiguous_headers():
    path = "/gateway/api/base/admin/query"
    bearer = ("Authorization", f"Bearer {TEST_ADMIN_KEY}")
    with TestClient(app, root_path="/gateway") as client:
        assert client.get(path).status_code == 401
        assert client.get(path, headers=[bearer, bearer]).status_code == 401
        response = client.get(path, headers=[bearer])
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"


def test_consumer_auth_uses_one_connection_outside_the_event_loop(monkeypatch):
    upgrade_metastore()
    key = AccessKeyService.create_key(description="synthetic usage")
    headers = {"Authorization": "Bearer " + key["plain_key"]}
    db_threads = []
    app_threads = []
    api = FastAPI()
    api.add_middleware(AuthMiddleware)

    @api.get("/api/usage")
    async def usage():
        app_threads.append(threading.get_ident())

    def tracked_connection():
        db_threads.append(threading.get_ident())
        return get_db_connection()

    try:
        with TestClient(api) as client:
            with monkeypatch.context() as patch:
                patch.setattr(access_key_service, "get_db_connection", tracked_connection)
                assert client.get("/api/usage", headers=headers).status_code == 200
            assert len(db_threads) == len(app_threads) == 1
            assert db_threads[0] != app_threads[0]
            AccessKeyService.update_key(key["id"], description="disabled", is_active=False)
            expected = 401 if AccessKeyService.count_active_keys() else 503
            assert client.get("/api/usage", headers=headers).status_code == expected
            assert len(app_threads) == 1
            updated = AccessKeyService.get_key_by_id(key["id"])
            assert updated["usage_count"] == 1
            assert updated["last_used_path"] == "/api/usage"
    finally:
        AccessKeyService.delete_key(key["id"])


@pytest.mark.parametrize("invalid", ["  ", "x" * 513, "x" * 32 + "\ry"])
def test_unusable_manual_access_keys_are_rejected(invalid):
    with pytest.raises(ValueError, match="Access Key"):
        AccessKeyService.create_key(plain_key=invalid)


def test_failed_consumer_auth_is_throttled_and_audited_without_credentials(monkeypatch):
    monkeypatch.setattr(get_settings(), "auth_rate_limit_attempts", 2)
    with TestClient(app) as client:
        key = AccessKeyService.create_key(description="synthetic audit")
        try:
            invalid = "sentinel-invalid-consumer"
            headers = {"Authorization": "Bearer " + invalid, "X-Request-ID": "auth-audit-001"}
            first = client.get("/api/audit", headers=headers)
            blocked = client.get("/api/audit", headers=headers)
            assert first.status_code == 401
            assert blocked.status_code == 429 and blocked.headers["retry-after"] == "300"
            with get_db_connection() as conn:
                rows = conn.execute(
                    "SELECT * FROM admin_audit WHERE request_id = 'auth-audit-001'"
                ).fetchall()
            assert len(rows) == 2
            assert all(
                row["resource_type"] == "api_auth" and row["outcome"] == "failure" for row in rows
            )
            assert all(invalid not in str(dict(row)) for row in rows)
        finally:
            AccessKeyService.delete_key(key["id"])


def test_chunked_admin_body_limit_preserves_envelope_and_headers():
    headers = {
        "Authorization": f"Bearer {TEST_ADMIN_KEY}",
        "Content-Type": "application/json",
        "X-Request-ID": "chunked-limit",
    }
    with TestClient(app) as client:
        response = client.post(
            "/api/base/admin/query",
            headers=headers,
            content=iter([b" " * BODY_LIMIT_BYTES, b"{}"]),
        )
        assert response.status_code == 413
        assert response.json()["errors"] == [{"detail": "REQUEST_TOO_LARGE"}]
        assert response.json()["meta"]["request_id"] == "chunked-limit"
        assert response.headers["x-request-id"] == "chunked-limit"
        assert response.headers["cache-control"] == "no-store"


def test_https_session_cookie_and_request_logging(caplog):
    with TestClient(app, base_url="https://testserver") as client:
        response = client.get("/")
        cookie = response.headers["set-cookie"].lower()
        assert "httponly" in cookie and "samesite=" in cookie and "; secure" in cookie
        assert TEST_ADMIN_KEY not in cookie
        with caplog.at_level(logging.INFO, logger="fire2api.request"):
            client.get("/api/base/admin/path%0D%0Aline-break")
        messages = [r.getMessage() for r in caplog.records if r.name == "fire2api.request"]
        assert any("line-break" in message for message in messages)
        assert all(len(message.splitlines()) == 1 for message in messages)


def test_throttle_prunes_inactive_clients_and_preserves_concurrent_lockout(monkeypatch):
    now = 1000.0
    monkeypatch.setattr(rate_limit, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(get_settings(), "auth_rate_limit_attempts", 2)
    limiter = rate_limit.AuthRateLimiter()
    limiter.register_failure("api", "first")
    limiter.register_failure("api", "blocked")
    limiter.register_failure("api", "blocked")
    now += 10
    limiter.register_success("api", "blocked")
    assert limiter.register_failure("api", "blocked") == 290
    now += 300
    limiter.register_failure("api", "other")
    assert not limiter._blocked_until
    assert list(limiter._failures) == [("api", "other")]


@pytest.mark.nicegui_main_file("tests/ui_main.py")
async def test_login_failure_clears_input_and_records_only_metadata(user: User):
    await user.open("/")
    invalid = "invalid-synthetic-token"
    user.find(marker="login-key").type(invalid)
    user.find(marker="login-submit").click()
    await user.should_see("A chave administrativa é inválida.")
    with get_db_connection() as conn:
        row = conn.execute(
            "SELECT * FROM admin_audit WHERE resource_type='admin_ui' ORDER BY id DESC LIMIT 1"
        ).fetchone()
    assert row["action"] == "auth.failure" and row["outcome"] == "failure"
    assert row["request_id"] and row["remote_addr_hash"].startswith("sha256:")
    assert invalid not in str(dict(row))
    # The failed entry must not be prefixed to the next key typed into the same input.
    user.find(marker="login-key").type(TEST_ADMIN_KEY)
    user.find(marker="login-submit").click()
    await user.should_see("Dashboard")


@pytest.mark.nicegui_main_file("tests/ui_main.py")
async def test_session_expires_at_the_signed_deadline(user: User, monkeypatch):
    from app import ui as panel

    await user.open("/")
    user.find(marker="login-key").type(TEST_ADMIN_KEY)
    user.find(marker="login-submit").click()
    await user.should_see("Dashboard")
    with user:
        expiry = int(nicegui_app.storage.user["admin_marker"].split(".")[0])
    monkeypatch.setattr(panel, "time", SimpleNamespace(time=lambda: expiry))
    user.find(marker="nav-routes").click()
    await user.should_see("Acesse o painel")


@pytest.mark.nicegui_main_file("tests/ui_main.py")
async def test_editor_does_not_save_if_session_expires_during_validation(user: User, monkeypatch):
    from nicegui import ui

    from app import ui_editor
    from app.core.query_service import QueryService

    await user.open("/")
    user.find(marker="login-key").type(TEST_ADMIN_KEY)
    user.find(marker="login-submit").click()
    await user.should_see("Dashboard")
    user.find(marker="nav-routes").click()
    await user.should_see("Nova rota")
    user.find(kind=ui.button, content="Nova rota").click()
    await user.should_see(marker="route-sql")
    user.find(marker="route-path").clear().type("/expired-during-save")
    user.find(marker="route-sql").clear().type("select 1 from rdb$database")
    schema = ui_editor.QueryCreateSchema

    def expire_after_validation(**kwargs):
        validated = schema(**kwargs)
        nicegui_app.storage.user.clear()
        return validated

    monkeypatch.setattr(ui_editor, "QueryCreateSchema", expire_after_validation)
    user.find(marker="route-save").click()
    await user.should_see("Acesse o painel")
    assert QueryService.get_query_by_path("/expired-during-save") is None
