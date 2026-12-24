"""Opt in with FIRE2API_TEST_FBCLIENT pointing to a Firebird 3/4/5 embedded client."""

from __future__ import annotations

import asyncio
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from firebird.driver import connect, create_database, driver_config
from sqlalchemy import event
from sqlalchemy.exc import DBAPIError

from app.core import database
from app.core.access_key_service import AccessKeyService
from app.core.execution_service import ExecutionCanceledError, ExecutionService
from app.core.migrations import upgrade_metastore
from app.core.query_service import QueryService
from app.core.settings import Settings
from app.main import app
from tests.conftest import TEST_ADMIN_KEY

pytestmark = [
    pytest.mark.skipif(
        not os.getenv("FIRE2API_TEST_FBCLIENT"),
        reason="Defina FIRE2API_TEST_FBCLIENT para testar com o Firebird embedded",
    ),
    # Firebird 5 uses the configuration from the first attachment on this file.
    pytest.mark.filterwarnings("ignore:Secondary attachment - config data from DPB ignored"),
]


def _read(observer, sql):
    # Finish the transaction each time so MON$ exposes a fresh snapshot.
    try:
        with observer.cursor() as cursor:
            cursor.execute(sql)
            return cursor.fetchall()
    finally:
        observer.rollback()


def _assert_idle(engine, observer):
    assert engine.pool.checkedout() == 0
    transactions = _read(
        observer,
        """SELECT t.MON$TRANSACTION_ID FROM MON$TRANSACTIONS t
           JOIN MON$ATTACHMENTS a ON a.MON$ATTACHMENT_ID = t.MON$ATTACHMENT_ID
           WHERE a.MON$SYSTEM_FLAG = 0 AND a.MON$ATTACHMENT_ID <> CURRENT_CONNECTION""",
    )
    assert transactions == []


@pytest.fixture
def embedded(tmp_path, monkeypatch):
    client = Path(os.environ["FIRE2API_TEST_FBCLIENT"]).resolve(strict=True)
    monkeypatch.setattr(driver_config.fb_client_library, "value", str(client))
    db = driver_config.register_database(uuid4().hex)
    db.dsn.value = str(tmp_path / "synthetic.fdb")
    # No Remote or Loopback provider. Never fall back to a running server.
    db.config.value = "Providers = Engine13,Engine12"
    db.user.value = "SYSDBA"
    db.password.value = uuid4().hex
    db.charset.value = "UTF8"
    try:
        observer = create_database(db.name, overwrite=False)
        try:
            observer.execute_immediate("CREATE TABLE stock (id INT PRIMARY KEY, qty INT)")
            observer.commit()
            observer.execute_immediate("INSERT INTO stock VALUES (1, 10)")
            observer.commit()
            # Use the production factory without its singleton cache or TCP-only settings.
            settings = Settings.model_construct(
                firebird_user=db.user.value,
                firebird_password=db.password.value,
                firebird_db_path=db.name,
                firebird_host=None,
                firebird_port=None,
                firebird_pool_size=1,
                firebird_max_overflow=0,
            )
            engine = database.create_firebird_engine(settings)
            monkeypatch.setattr("app.core.query_service.get_firebird_engine", lambda: engine)
            try:
                yield engine, observer, db.name
                _assert_idle(engine, observer)
            finally:
                engine.dispose()
            attachments = _read(
                observer,
                """SELECT MON$ATTACHMENT_ID FROM MON$ATTACHMENTS
                   WHERE MON$SYSTEM_FLAG = 0 AND MON$ATTACHMENT_ID <> CURRENT_CONNECTION""",
            )
            assert attachments == []
        finally:
            observer.drop_database()
    finally:
        driver_config.databases.value.remove(db)


def test_real_read_write_and_admin_rollback(embedded):
    engine, observer, _ = embedded
    run = QueryService.execute_query
    inserted = run(
        "INSERT INTO stock VALUES (:id, :Qty) RETURNING id",
        {"ID": 2, "QTY": 20},
        method="POST",
    )
    assert inserted.affected_rows == 1
    assert _read(observer, "SELECT qty FROM stock WHERE id = 2") == [(20,)]
    _assert_idle(engine, observer)
    tested = run("UPDATE stock SET qty = 0", method="PUT", rollback=True)
    assert tested.affected_rows == 2
    assert _read(observer, "SELECT qty FROM stock ORDER BY id") == [(10,), (20,)]
    _assert_idle(engine, observer)
    page = run(
        "SELECT id, ':ignored' AS marker FROM stock WHERE id >= :id OR id = :Id /* :more */",
        {"ID": 1},
        options={"order_by": "id DESC", "offset": 1, "limit": 1},
        fetch_chunk_size=1,
    )
    assert page.rows == [{"id": 1, "marker": ":ignored"}]
    _assert_idle(engine, observer)
    transaction = run(
        "SELECT MON$READ_ONLY AS ro, MON$LOCK_TIMEOUT AS wait_secs FROM MON$TRANSACTIONS "
        "WHERE MON$TRANSACTION_ID = CURRENT_TRANSACTION",
        timeout_seconds=60,
    )
    assert transaction.rows == [{"ro": 1, "wait_secs": 5}]
    # Reuse the single pooled attachment. A SELECT-based ping would start a snapshot here.
    with engine.connect() as connection:
        raw = connection.connection.dbapi_connection
        assert not raw.is_active()
        if raw.info.engine_version >= 4:
            assert raw._att.get_statement_timeout() == 60_000
    # Stop reading before EOF even though this SQL already has explicit pagination.
    assert len(run("SELECT FIRST 2 id FROM stock", max_rows=1).rows) == 1


def test_http_to_firebird_and_back_with_one_pool_slot(embedded, monkeypatch):
    engine, observer, _ = embedded
    monkeypatch.setattr("app.main.get_firebird_engine", lambda: engine)
    upgrade_metastore()
    customer = AccessKeyService.create_key()
    headers = {"Authorization": "Bearer " + customer["plain_key"]}
    path = "/real-stock/{id}"
    methods = {
        "POST": "INSERT INTO stock (id, qty) VALUES (:iD, :qty) RETURNING id",
        "GET": "SELECT qty FROM stock WHERE id=:Id",
        "PUT": "UPDATE stock SET qty=:qty WHERE id=:ID",
        "PATCH": "UPDATE stock SET qty=qty+:qty WHERE id=:id RETURNING qty",
        "DELETE": "DELETE FROM stock WHERE id=:id",
    }
    ids = {}
    try:
        for method, sql in methods.items():
            params = [{"name": "id", "source": "path", "required": True, "param_type": "integer"}]
            if ":qty" in sql:
                params.append(
                    {"name": "qty", "source": "body", "required": True, "param_type": "integer"}
                )
            ids[method] = QueryService.save_query_configuration(
                None, {"route_path": path, "method": method, "query_sql": sql}, params
            )
        with TestClient(app) as client:
            assert client.get("/health").status_code == 200
            _assert_idle(engine, observer)
            url = "/api/real-stock/2"
            create = client.post(url, headers=headers, json={"Qty": 4})
            assert create.status_code == 200
            assert create.json()["data"] == {"rows": [{"id": 2}], "affected_rows": 1}
            assert client.put(url, headers=headers, json={"qty": 10}).status_code == 200
            admin = client.post(
                f"/api/base/admin/query/{ids['PATCH']}/test",
                headers={"Authorization": f"Bearer {TEST_ADMIN_KEY}"},
                json={"path": {"id": 2}, "body": {"qty": 100}},
            )
            assert admin.json()["data"]["rolled_back"] is True
            _assert_idle(engine, observer)
            patch_headers = {**headers, "Idempotency-Key": "sample-stock-update"}
            for expected in [200, 409]:
                result = client.patch(url, headers=patch_headers, json={"QTY": 5})
                assert result.status_code == expected
                _assert_idle(engine, observer)
            read = client.get(url + "?LIMIT=1", headers=headers).json()
            assert read["data"] == [{"qty": 15}]
            assert read["meta"]["count"] == 1 and read["meta"]["execution_id"]
            assert client.delete(url, headers=headers).json()["data"]["affected_rows"] == 1
            assert _read(observer, "SELECT id FROM stock") == [(1,)]
    finally:
        for query_id in ids.values():
            QueryService.delete_query(query_id)
        AccessKeyService.delete_key(customer["id"])


def test_real_returning_distinguishes_nullable_row_from_missing_row(embedded):
    run = QueryService.execute_query
    nullable = run("UPDATE stock SET qty = NULL WHERE id = 1 RETURNING qty", method="PATCH")
    assert nullable.affected_rows == 1
    assert nullable.rows == [{"qty": None}]
    for method, sql in (
        ("PATCH", "UPDATE stock SET qty = 0 WHERE id = 2 RETURNING qty"),
        ("DELETE", "DELETE FROM stock WHERE id = 2 RETURNING qty"),
    ):
        missing = run(sql, method=method)
        assert missing.affected_rows == 0
        assert missing.rows == []
    deleted = run("DELETE FROM stock WHERE id = 1 RETURNING qty", method="DELETE")
    assert deleted.affected_rows == 1
    assert deleted.rows == [{"qty": None}]


def test_real_error_and_precommit_cancellation_rollback(embedded):
    engine, observer, _ = embedded
    run = QueryService.execute_query
    with pytest.raises(DBAPIError):
        run("INSERT INTO stock VALUES (1, 999)", method="POST")
    _assert_idle(engine, observer)
    cancel = threading.Event()

    @event.listens_for(engine, "after_cursor_execute", once=True)
    def cancel_before_commit(*args):
        cancel.set()

    with pytest.raises(QueryService.QueryExecutionCanceledError):
        run("UPDATE stock SET qty = 999", method="PUT", is_canceled=cancel.is_set)
    _assert_idle(engine, observer)
    assert _read(observer, "SELECT qty FROM stock") == [(10,)]
    assert run("UPDATE stock SET qty = 20", method="PUT").affected_rows == 1


def test_real_lock_wait_is_bounded(embedded):
    engine, observer, name = embedded
    with connect(name) as blocker, ThreadPoolExecutor(max_workers=1) as pool:
        blocker.execute_immediate("UPDATE stock SET qty = 20")
        try:
            future = pool.submit(
                QueryService.execute_query,
                "UPDATE stock SET qty = 30",
                method="PUT",
                timeout_seconds=1,
            )
            with pytest.raises(DBAPIError) as error:
                future.result(timeout=4)
            # FB3 can report an update conflict, FB4+ an attachment statement timeout.
            assert {335544451, 335544510, 335545128}.intersection(error.value.orig.gds_codes)
        finally:
            # Also unblock the worker if a regression disabled the lock timeout.
            blocker.rollback()
    _assert_idle(engine, observer)
    assert _read(observer, "SELECT qty FROM stock") == [(10,)]


@pytest.mark.asyncio
async def test_real_cancel_interrupts_locked_worker_before_blocker_releases(embedded):
    engine, observer, name = embedded
    upgrade_metastore()
    service = ExecutionService()
    service.startup()
    owner = uuid4().hex
    with connect(name) as blocker:
        blocker.execute_immediate("UPDATE stock SET qty = 20")
        task = asyncio.create_task(
            service.execute(
                owner_hash=owner,
                route_type="api",
                route_ref="/stock",
                http_method="PATCH",
                query_sql="UPDATE stock SET qty = 30",
                params={},
            )
        )
        try:
            async with asyncio.timeout(3):
                while not _read(
                    observer,
                    """SELECT MON$STATEMENT_ID FROM MON$STATEMENTS
                       WHERE MON$ATTACHMENT_ID <> CURRENT_CONNECTION AND MON$STATE = 1""",
                ):
                    if task.done():
                        await task
                        pytest.fail("A escrita não aguardou o bloqueio")
                    await asyncio.sleep(0.01)
            execution_id = service.list_executions(owner)[0]["execution_id"]
            assert service.request_cancel(execution_id, owner_hash=owner)["ok"]
            with pytest.raises(ExecutionCanceledError):
                await asyncio.wait_for(task, timeout=2)
            assert service.list_executions(owner)[0]["status"] == "canceled"
            assert engine.pool.checkedout() == 0
        finally:
            blocker.rollback()
            await service.shutdown()
            await asyncio.gather(task, return_exceptions=True)
    _assert_idle(engine, observer)
    assert _read(observer, "SELECT qty FROM stock") == [(10,)]
    assert QueryService.execute_query("UPDATE stock SET qty = 40", method="PUT").affected_rows == 1
