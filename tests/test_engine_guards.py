from __future__ import annotations

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient

from app.core import database
from app.core.access_key_service import AccessKeyService
from app.core.execution_service import (
    ExecutionCanceledError,
    ExecutionContext,
    ExecutionService,
    ExecutionTimeoutError,
)
from app.core.migrations import upgrade_metastore
from app.core.query_service import QueryExecutionResult, QueryService
from app.main import app
from tests.conftest import TEST_ADMIN_KEY


def _call(service, owner):
    return service.execute(
        owner_hash=owner,
        route_type="api",
        route_ref="/guards",
        http_method="PATCH",
        query_sql="UPDATE stock SET qty = 3",
        params={},
    )


def test_concurrent_first_use_shares_one_pool(monkeypatch):
    ready = threading.Barrier(8)
    factory = MagicMock()
    monkeypatch.setattr(database, "create_firebird_engine", factory)
    monkeypatch.setattr(database, "_firebird_engine", None)

    def connect(_):
        ready.wait(timeout=3)
        return database.get_firebird_engine()

    with ThreadPoolExecutor(max_workers=8) as pool:
        engines = list(pool.map(connect, range(8)))
    assert all(engine is engines[0] for engine in engines)
    factory.assert_called_once()
    database.dispose_engines()
    engines[0].dispose.assert_called_once()


@pytest.mark.parametrize("phase", ["begin", "commit", "rollback", "fetch"])
def test_connection_is_closed_and_uncertain_transactions_are_discarded(monkeypatch, phase):
    engine = MagicMock()
    connection = engine.connect.return_value.__enter__.return_value
    transaction = connection.begin.return_value
    result = connection.exec_driver_sql.return_value.__enter__.return_value
    result.returns_rows = True
    result.rowcount = 1
    result.mappings.return_value.fetchmany.return_value = []
    fault = {
        "begin": connection.begin,
        "commit": transaction.commit,
        "rollback": transaction.rollback,
        "fetch": result.mappings.return_value.fetchmany,
    }[phase]
    fault.side_effect = RuntimeError("synthetic")
    monkeypatch.setattr("app.core.query_service.get_firebird_engine", lambda: engine)
    context = ExecutionContext("test", "owner")
    with pytest.raises(RuntimeError, match="synthetic"):
        QueryService.execute_query(
            "UPDATE stock SET qty = 3 RETURNING id",
            method="PATCH",
            register_dbapi_connection=context.register,
            rollback=phase == "rollback",
        )
    engine.connect.return_value.__exit__.assert_called_once()
    assert context.dbapi_connection is None
    if phase in {"rollback", "commit"}:
        connection.invalidate.assert_called_once()
    if phase == "fetch":
        connection.exec_driver_sql.return_value.__exit__.assert_called_once()
        transaction.rollback.assert_called_once()
        transaction.commit.assert_not_called()


def test_delayed_cancel_cannot_target_the_next_pool_checkout():
    delayed = MagicMock()
    raw = MagicMock()
    context = ExecutionContext("previous", "owner")
    context.register(raw)
    assert context.cancel(delayed)
    assert context.canceled()
    context.register(None)
    delayed.submit.call_args.args[0]()
    assert not context.cancel()
    raw._att.cancel_operation.assert_not_called()


async def test_client_disconnected_while_queued_does_not_dispatch(monkeypatch):
    upgrade_metastore()
    service = ExecutionService()
    service.startup()
    execute = MagicMock()
    monkeypatch.setattr(QueryService, "execute_query", execute)
    request = SimpleNamespace(is_disconnected=AsyncMock(return_value=True))
    try:
        with pytest.raises(ExecutionCanceledError):
            await service.execute(
                owner_hash="queued-disconnect",
                route_type="api",
                route_ref="/guards",
                http_method="PATCH",
                query_sql="UPDATE stock SET qty = 3",
                params={},
                request=request,
            )
        execute.assert_not_called()
        assert not service.pending and not service.contexts
        assert service.list_executions("queued-disconnect")[0]["status"] == "canceled"
    finally:
        await service.shutdown()


def test_reload_never_stacks_application_lifespans():
    from app.core.dynamic_loader import dynamic_loader

    upgrade_metastore()
    lifespan = app.router.lifespan_context
    with TestClient(app) as client:
        initial = len(app.routes)
        for _ in range(4):
            dynamic_loader.reload_app(app)
        assert app.router.lifespan_context is lifespan
        assert len(app.routes) == initial
        schema = client.get("/openapi.json").json()["paths"]
        assert "/health" in schema and "/api/base/admin/query" not in schema


async def test_shutdown_interrupts_worker_and_waits_for_cleanup(monkeypatch):
    upgrade_metastore()
    service = ExecutionService()
    service.startup()
    entered = threading.Event()
    interrupted = threading.Event()
    cleaned = threading.Event()

    def run(*args, register_dbapi_connection, **kwargs):
        register_dbapi_connection(SimpleNamespace(cancel=interrupted.set))
        entered.set()
        try:
            assert interrupted.wait(timeout=3)
            raise RuntimeError("synthetic mock interruption")
        finally:
            register_dbapi_connection(None)
            cleaned.set()

    monkeypatch.setattr(QueryService, "execute_query", run)
    task = asyncio.create_task(_call(service, "shutdown"))
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        await service.shutdown()
        assert cleaned.is_set()
        with pytest.raises(ExecutionCanceledError):
            await task
        assert not service.contexts and not service.pending
        assert service.list_executions("shutdown")[0]["status"] == "canceled"
    finally:
        interrupted.set()
        await service.shutdown()


async def test_timeout_holds_capacity_and_observes_late_errors(monkeypatch, caplog):
    upgrade_metastore()
    service = ExecutionService()
    release = threading.Event()
    started = threading.Event()
    monkeypatch.setattr(service.settings, "query_max_concurrency_global", 1)
    monkeypatch.setattr("app.core.execution_service.EXECUTION_SECONDS", 0.15)

    def run(*args, **kwargs):
        started.set()
        assert release.wait(timeout=3)
        raise RuntimeError("driver-sentinel-private")

    monkeypatch.setattr(QueryService, "execute_query", run)
    service.startup()
    try:
        with pytest.raises(ExecutionTimeoutError):
            await _call(service, "late-error")
        assert started.is_set() and service.global_sem.locked()
        assert service.pending
    finally:
        release.set()
        await service.shutdown()
    assert not service.global_sem.locked()
    assert not service.pending
    assert service.list_executions("late-error")[0]["status"] == "timeout"
    assert "driver-sentinel-private" not in caplog.text


async def test_native_statement_timeout_is_a_timeout_not_a_database_failure(monkeypatch):
    upgrade_metastore()
    service = ExecutionService()
    service.startup()

    def run(*args, **kwargs):
        exc = RuntimeError("synthetic native timeout")
        exc.orig = SimpleNamespace(gds_codes=(335544794, 335545128))
        raise exc

    monkeypatch.setattr(QueryService, "execute_query", run)
    try:
        with pytest.raises(ExecutionTimeoutError):
            await _call(service, "native-timeout")
        assert service.list_executions("native-timeout")[0]["status"] == "timeout"
    finally:
        await service.shutdown()


def test_http_rejects_ambiguous_inputs_before_reserving_or_dispatching(monkeypatch):
    upgrade_metastore()
    query = QueryService.save_query_configuration(
        None,
        {"route_path": "/guards", "method": "PATCH", "query_sql": "update stock set qty=:v"},
        [{"name": "V", "source": "body", "required": True, "param_type": "integer"}],
    )
    key = AccessKeyService.create_key()
    auth = ("Authorization", "Bearer " + key["plain_key"])
    idem = ("Idempotency-Key", "guarded")
    calls = []

    async def run(**kwargs):
        calls.append(kwargs)
        return "execution-guard", QueryExecutionResult([], 1, "update")

    monkeypatch.setattr("app.core.dynamic_loader.execution_service.execute", run)
    try:
        with TestClient(app) as client:
            for body, suffix, headers, status in (
                ('{"v":1,"v":2}', "", [auth, idem], 400),
                ('{"v":1,"V":2}', "", [auth, idem], 422),
                ('{"v":NaN}', "", [auth, idem], 400),
                ('{"v":2}', "?LIMIT=1&LIMIT=2", [auth, idem], 422),
                ('{"v":2}', "?ORDER_BY=ID", [auth, idem], 422),
                ('{"v":2}', "", [auth, idem, idem], 409),
                ('{"v":2}', "", [auth, ("Idempotency-Key", "")], 409),
            ):
                assert (
                    client.patch("/api/guards" + suffix, headers=headers, content=body).status_code
                    == status
                )
            assert not calls
            response = client.patch("/api/guards", headers=[auth, idem], json={"v": 2})
            assert response.status_code == 200 and len(calls) == 1
    finally:
        QueryService.delete_query(query)
        AccessKeyService.delete_key(key["id"])


def test_admin_execution_never_echoes_driver_value_errors(monkeypatch, caplog):
    upgrade_metastore()
    query = QueryService.create_query(
        {"route_path": "/guards-error", "method": "GET", "query_sql": "select id from stock"}
    )

    async def run(**kwargs):
        raise ValueError("driver-sentinel-private")

    monkeypatch.setattr("app.admin.router.execution_service.execute", run)
    try:
        with TestClient(app) as client:
            response = client.post(
                f"/api/base/admin/query/{query}/test",
                headers={"Authorization": f"Bearer {TEST_ADMIN_KEY}"},
                json={},
            )
            assert response.status_code == 500
            assert "driver-sentinel-private" not in response.text + caplog.text
    finally:
        QueryService.delete_query(query)
