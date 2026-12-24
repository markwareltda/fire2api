from __future__ import annotations

import asyncio
import contextlib
import logging
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from weakref import WeakValueDictionary

from .database import get_db_connection
from .query_service import QueryExecutionResult, QueryService
from .settings import get_settings

logger = logging.getLogger(__name__)
ACQUIRE_SECONDS = 0.3
EXECUTION_SECONDS = 60
HISTORY_LIMIT = 500
TERMINAL = {"completed", "failed", "canceled", "timeout"}
# isc_lock_timeout and the configuration, attachment and statement timeout codes.
FIREBIRD_TIMEOUT_CODES = {335544510, 335545127, 335545128, 335545129}


class ExecutionCapacityError(Exception):
    def __init__(self, execution_id: str):
        self.execution_id = execution_id


class ExecutionTimeoutError(Exception):
    def __init__(self, execution_id: str):
        self.execution_id = execution_id


class ExecutionCanceledError(Exception):
    def __init__(self, execution_id: str):
        self.execution_id = execution_id


@dataclass
class ExecutionContext:
    execution_id: str
    owner_hash: str
    cancel_event: threading.Event = field(default_factory=threading.Event)
    dbapi_connection: Any = None
    slots: tuple[asyncio.Semaphore, asyncio.Semaphore] | None = None
    deadline: float | None = None
    finishing: bool = False
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _driver_lock: threading.Lock = field(default_factory=threading.Lock)
    request_id: str | None = None

    def expired(self) -> bool:
        return self.deadline is not None and time.monotonic() >= self.deadline

    def canceled(self) -> bool:
        return self.cancel_event.is_set() or self.expired()

    def register(self, connection: Any) -> None:
        # Wait for any in-flight native cancellation before releasing the attachment.
        with self._driver_lock, self._lock:
            self.dbapi_connection = connection
            self.finishing = connection is None

    def cancel(self, executor: ThreadPoolExecutor | None = None) -> bool:
        with self._lock:
            if self.finishing:
                return False
            if self.cancel_event.is_set():
                return True
            self.cancel_event.set()
            if self.dbapi_connection is None:
                return True
        if executor is not None:
            executor.submit(self._interrupt)
        else:
            self._interrupt()
        return True

    def _interrupt(self) -> None:
        with self._driver_lock:
            QueryService.request_cancel(self.dbapi_connection)


class ExecutionService:
    def __init__(self) -> None:
        self.settings = get_settings()
        self.executor: ThreadPoolExecutor | None = None
        self.interrupts: ThreadPoolExecutor | None = None
        self.global_sem: asyncio.Semaphore | None = None
        self.owner_sems: WeakValueDictionary[str, asyncio.Semaphore] = WeakValueDictionary()
        self.pending: set[asyncio.Future] = set()
        self.contexts: dict[str, ExecutionContext] = {}
        self.context_lock = threading.Lock()

    def startup(self) -> None:
        if self.executor:
            return
        workers = min(
            self.settings.query_max_concurrency_global,
            self.settings.firebird_pool_size + self.settings.firebird_max_overflow,
        )
        self.executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="f2a")
        self.interrupts = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="f2a-cancel")
        self.global_sem = asyncio.Semaphore(workers)
        self.owner_sems.clear()

    async def shutdown(self) -> None:
        executor, self.executor = self.executor, None
        with self.context_lock:
            active = list(self.contexts.values())
        for context in active:
            context.cancel(self.interrupts)
        if executor:
            executor.shutdown(wait=False)
        if self.pending:
            await asyncio.wait(tuple(self.pending), timeout=5)
        if self.interrupts:
            self.interrupts.shutdown(wait=False)
            self.interrupts = None

    async def execute(
        self,
        *,
        owner_hash: str,
        route_type: str,
        route_ref: str,
        http_method: str,
        query_sql: str,
        params: dict[str, Any],
        options: dict[str, Any] | None = None,
        request: Any = None,
        rollback: bool = False,
    ) -> tuple[str, QueryExecutionResult]:
        if not self.executor or not self.global_sem:
            raise RuntimeError("ExecutionService nao inicializado")
        execution_id = uuid.uuid4().hex
        context = ExecutionContext(execution_id, owner_hash)
        context.request_id = getattr(getattr(request, "state", None), "request_id", None)
        validation = QueryService.validate_query(query_sql, http_method)
        if not validation["valid"]:
            raise ValueError(validation["error"])
        statement_type = validation["statement_type"]
        with self.context_lock:
            self.contexts[execution_id] = context
        future = None
        try:
            # The insert may already be running on a SQLite thread when the caller
            # disconnects. Order the cancellation update after the insert commits.
            insert = asyncio.create_task(
                asyncio.to_thread(
                    self._insert_record, context, route_type, route_ref, http_method, statement_type
                )
            )
            await asyncio.shield(insert)
            acquired = await self._acquire(context)
            if acquired and request is not None and await request.is_disconnected():
                context.cancel(self.interrupts)
            if context.canceled() or not self.executor:
                await asyncio.to_thread(
                    self._status, execution_id, "canceled", "Cancelado", finished=True
                )
                raise ExecutionCanceledError(execution_id)
            if not acquired:
                await asyncio.to_thread(
                    self._status, execution_id, "failed", "Capacidade esgotada", finished=True
                )
                raise ExecutionCapacityError(execution_id)
            context.deadline = time.monotonic() + EXECUTION_SECONDS
            future = asyncio.get_running_loop().run_in_executor(
                self.executor,
                self._worker,
                context,
                http_method,
                query_sql,
                params,
                options,
                rollback,
            )
        except asyncio.CancelledError:
            await insert
            await asyncio.to_thread(
                self._status, execution_id, "canceled", "Cancelado", finished=True
            )
            raise
        finally:
            if future is None:
                self._release(context)
                with self.context_lock:
                    self.contexts.pop(execution_id, None)

        def done(worker: asyncio.Future) -> None:
            self.pending.discard(worker)
            self._release(context)
            # A timed-out caller no longer awaits this future. Retrieve any late
            # exception to avoid asyncio logging the driver's message and SQL.
            if not worker.cancelled():
                worker.exception()

        self.pending.add(future)
        future.add_done_callback(done)
        disconnect = None
        if request is not None:
            disconnect = asyncio.create_task(self._watch_disconnect(request, context))
        try:
            return execution_id, await asyncio.wait_for(
                asyncio.shield(future), timeout=EXECUTION_SECONDS
            )
        except asyncio.CancelledError:
            context.cancel(self.interrupts)
            raise
        except QueryService.QueryExecutionCanceledError as exc:
            raise ExecutionCanceledError(execution_id) from exc
        except TimeoutError as exc:
            context.cancel(self.interrupts)
            await asyncio.to_thread(
                self._status, execution_id, "timeout", "Tempo limite excedido", finished=True
            )
            raise ExecutionTimeoutError(execution_id) from exc
        finally:
            if disconnect:
                disconnect.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await disconnect

    def _worker(self, context, method, sql, params, options, rollback) -> QueryExecutionResult:
        try:
            if context.canceled():
                raise QueryService.QueryExecutionCanceledError()
            self._status(context.execution_id, "running", started=True)
            result = QueryService.execute_query(
                sql,
                params,
                method=method,
                options=options,
                max_rows=self.settings.query_max_rows_hard,
                fetch_chunk_size=self.settings.query_fetch_chunk_size,
                timeout_seconds=EXECUTION_SECONDS,
                is_canceled=context.canceled,
                register_dbapi_connection=context.register,
                rollback=rollback,
            )
            if context.canceled():
                raise QueryService.QueryExecutionCanceledError()
            self._status(
                context.execution_id,
                "completed",
                finished=True,
                affected_rows=result.affected_rows,
            )
            return result
        except Exception as exc:
            codes = getattr(getattr(exc, "orig", exc), "gds_codes", ()) or ()
            if context.expired() or FIREBIRD_TIMEOUT_CODES.intersection(codes):
                self._status(
                    context.execution_id, "timeout", "Tempo limite excedido", finished=True
                )
                raise ExecutionTimeoutError(context.execution_id) from None
            if context.canceled() or isinstance(exc, QueryService.QueryExecutionCanceledError):
                self._status(context.execution_id, "canceled", "Cancelado", finished=True)
                raise QueryService.QueryExecutionCanceledError() from None
            logger.error(
                "Execucao Firebird falhou execution_id=%s request_id=%s error_type=%s",
                context.execution_id,
                context.request_id,
                type(exc).__name__,
            )
            self._status(
                context.execution_id, "failed", "Erro ao executar no Firebird", finished=True
            )
            raise
        finally:
            with self.context_lock:
                self.contexts.pop(context.execution_id, None)

    async def _watch_disconnect(self, request: Any, context: ExecutionContext) -> None:
        while True:
            await asyncio.sleep(0.2)
            if await request.is_disconnected():
                context.cancel(self.interrupts)
                return
            with self.context_lock:
                if context.execution_id not in self.contexts:
                    return

    async def _acquire(self, context: ExecutionContext) -> bool:
        assert self.global_sem is not None
        owner_sem = self.owner_sems.setdefault(
            context.owner_hash, asyncio.Semaphore(self.settings.query_max_concurrency_per_token)
        )
        # A saturated token must not hold a global slot while waiting.
        try:
            async with asyncio.timeout(ACQUIRE_SECONDS):
                await owner_sem.acquire()
                try:
                    await self.global_sem.acquire()
                except BaseException:
                    owner_sem.release()
                    raise
        except TimeoutError:
            return False
        context.slots = (self.global_sem, owner_sem)
        return True

    def _release(self, context: ExecutionContext) -> None:
        if not context.slots:
            return
        for slot in context.slots:
            slot.release()
        context.slots = None

    def _insert_record(self, context, route_type, route_ref, method, statement_type) -> None:
        with get_db_connection() as conn:
            conn.execute(
                """
                INSERT INTO execution_history
                    (execution_id, owner_hash, route_type, route_ref, http_method,
                     statement_type, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, 'queued', ?)
            """,
                (
                    context.execution_id,
                    context.owner_hash,
                    route_type,
                    route_ref,
                    method,
                    statement_type,
                    self._now(),
                ),
            )
            conn.commit()

    def _status(
        self,
        execution_id: str,
        status: str,
        error: str | None = None,
        *,
        started: bool = False,
        finished: bool = False,
        affected_rows: int | None = None,
    ) -> bool:
        with get_db_connection() as conn:
            cursor = conn.execute(
                """
                UPDATE execution_history SET status = ?, error_message = ?,
                    started_at = CASE WHEN ? THEN COALESCE(started_at, ?) ELSE started_at END,
                    finished_at = CASE WHEN ? THEN ? ELSE finished_at END,
                    affected_rows = COALESCE(?, affected_rows)
                WHERE execution_id = ?
                  AND status NOT IN ('completed','failed','canceled','timeout')
            """,
                (
                    status,
                    error,
                    int(started),
                    self._now(),
                    int(finished),
                    self._now(),
                    affected_rows,
                    execution_id,
                ),
            )
            if status in TERMINAL and cursor.rowcount:
                conn.execute(
                    """
                    DELETE FROM execution_history WHERE execution_id IN (
                        SELECT execution_id FROM execution_history
                        WHERE status IN ('completed','failed','canceled','timeout')
                        ORDER BY created_at DESC LIMIT -1 OFFSET ?
                    )
                """,
                    (HISTORY_LIMIT,),
                )
            conn.commit()
            return cursor.rowcount == 1

    def list_executions(self, owner_hash: str, *, is_admin: bool = False, limit: int = 100):
        safe_limit = max(1, min(int(limit), 1000))
        with get_db_connection() as conn:
            if is_admin:
                rows = conn.execute(
                    "SELECT * FROM execution_history ORDER BY created_at DESC LIMIT ?",
                    (safe_limit,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM execution_history WHERE owner_hash = ? "
                    "ORDER BY created_at DESC LIMIT ?",
                    (owner_hash, safe_limit),
                ).fetchall()
        return [dict(row) for row in rows]

    def request_cancel(self, execution_id: str, *, owner_hash: str, is_admin: bool = False):
        with get_db_connection() as conn:
            row = conn.execute(
                "SELECT owner_hash, status FROM execution_history WHERE execution_id = ?",
                (execution_id,),
            ).fetchone()
        if not row or (not is_admin and row["owner_hash"] != owner_hash):
            return {"ok": False, "reason": "not_found"}
        if row["status"] in TERMINAL:
            return {"ok": False, "reason": "already_finished", "status": row["status"]}
        with self.context_lock:
            context = self.contexts.get(execution_id)
        if not context or not context.cancel(self.interrupts):
            return {"ok": False, "reason": "already_finished", "status": row["status"]}
        self._status(execution_id, "cancel_requested", "Cancelamento solicitado")
        return {"ok": True, "status": "cancel_requested"}

    @staticmethod
    def _now() -> str:
        return datetime.now(UTC).isoformat()


execution_service = ExecutionService()
