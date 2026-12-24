from __future__ import annotations

import asyncio
import json
import logging
import threading
from typing import Any

from fastapi import APIRouter, FastAPI, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from starlette.routing import Mount

from ..utils.response import error_response, success_response
from .execution_service import (
    ExecutionCanceledError,
    ExecutionCapacityError,
    ExecutionTimeoutError,
    execution_service,
)
from .idempotency import IdempotencyConflict, IdempotencyService
from .query_service import QueryService

logger = logging.getLogger(__name__)


def _unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("Campo repetido")
    return obj


def _reject_constant(_value: str) -> None:
    raise ValueError("Numero JSON invalido")


class DynamicRouteLoader:
    def __init__(self) -> None:
        self.router = APIRouter()
        self.loaded_routes: set[tuple[str, str]] = set()
        self._lock = threading.RLock()

    def load_routes(self) -> int:
        router = APIRouter()
        loaded: set[tuple[str, str]] = set()
        for query in QueryService.get_all_queries(active_only=True):
            try:
                self._validate_configuration(query)
                self._add_route(router, query)
                loaded.add((query["route_path"], query["method"]))
            except Exception as exc:
                logger.error(
                    "Rota dinamica ignorada id=%s error_type=%s",
                    query.get("id"),
                    type(exc).__name__,
                )
        with self._lock:
            self.router = router
            self.loaded_routes = loaded
        return len(loaded)

    @staticmethod
    def _validate_configuration(query: dict[str, Any]) -> None:
        QueryService.validate_parameter_configuration(
            query["route_path"],
            query["query_sql"],
            query["method"],
            query["parameters"],
        )

    def _add_route(self, router: APIRouter, query: dict[str, Any]) -> None:
        method = query["method"]
        definitions = query["parameters"]

        async def endpoint(request: Request):
            # A leading path parameter must never capture the reserved /api/base namespace.
            if not getattr(request.state, "access_key_id", None):
                raise HTTPException(404)
            body: dict[str, Any] = {}
            if method != "GET":
                raw = await request.body()
                if raw:
                    try:
                        parsed = json.loads(
                            raw, object_pairs_hook=_unique_fields, parse_constant=_reject_constant
                        )
                    except (ValueError, RecursionError):
                        return JSONResponse(
                            error_response("Body deve ser JSON valido"), status_code=400
                        )
                    if not isinstance(parsed, dict):
                        return JSONResponse(
                            error_response("Body deve ser um objeto JSON plano"), status_code=422
                        )
                    if any(isinstance(value, (dict, list)) for value in parsed.values()):
                        return JSONResponse(
                            error_response("Body deve conter somente valores JSON escalares"),
                            status_code=422,
                        )
                    body = parsed
            if len(request.query_params.multi_items()) != len(request.query_params):
                return JSONResponse(error_response("Parametro query repetido"), status_code=422)
            sources = {
                "path": dict(request.path_params),
                "query": dict(request.query_params),
                "body": body,
            }
            try:
                params, options = QueryService.bind_parameters(definitions, sources)
                if method == "GET":
                    QueryService.apply_query_options(
                        query["query_sql"],
                        params,
                        options,
                        execution_service.settings.query_max_rows_hard,
                    )
                elif any(value is not None for value in options.values()):
                    raise ValueError("LIMIT, OFFSET e ORDER_BY sao exclusivos de GET")
            except ValueError as exc:
                return JSONResponse(error_response(str(exc)), status_code=422)

            idempotency = None
            idempotency_keys = request.headers.getlist("Idempotency-Key")
            if method != "GET" and idempotency_keys:
                try:
                    if len(idempotency_keys) != 1:
                        raise ValueError("Idempotency-Key repetida")
                    idempotency = await asyncio.to_thread(
                        IdempotencyService.begin,
                        access_key_id=request.state.access_key_id,
                        method=method,
                        route_path=query["route_path"],
                        idempotency_key=idempotency_keys[0],
                        request_hash=IdempotencyService.request_hash(
                            {"params": params, "options": options}
                        ),
                    )
                except (IdempotencyConflict, ValueError) as exc:
                    return JSONResponse(error_response(str(exc)), status_code=409)
            try:
                execution_id, result = await execution_service.execute(
                    owner_hash=request.state.owner_hash,
                    route_type="api",
                    route_ref=query["route_path"],
                    http_method=method,
                    query_sql=query["query_sql"],
                    params=params,
                    options=options,
                    request=request,
                )
                data: Any = (
                    result.rows
                    if method == "GET"
                    else {
                        "rows": result.rows,
                        "affected_rows": result.affected_rows,
                    }
                )
                payload = success_response(
                    data=data,
                    message="Consulta executada com sucesso",
                    meta={
                        "execution_id": execution_id,
                        **({"count": len(result.rows)} if method == "GET" else {}),
                    },
                )
                payload = jsonable_encoder(payload)
                if idempotency:
                    await asyncio.to_thread(
                        IdempotencyService.complete, idempotency.record_id, payload, execution_id
                    )
                return JSONResponse(payload, status_code=200)
            except ExecutionCapacityError as exc:
                # Only pre-dispatch failure guarantees the write never started.
                if idempotency:
                    await asyncio.to_thread(IdempotencyService.abandon, idempotency.record_id)
                response = JSONResponse(
                    error_response(
                        "Capacidade de execucao esgotada", meta={"execution_id": exc.execution_id}
                    ),
                    status_code=429,
                )
            except ExecutionTimeoutError as exc:
                response = JSONResponse(
                    error_response(
                        "Tempo limite de execucao excedido", meta={"execution_id": exc.execution_id}
                    ),
                    status_code=504,
                )
            except ExecutionCanceledError as exc:
                response = JSONResponse(
                    error_response("Execucao cancelada", meta={"execution_id": exc.execution_id}),
                    status_code=409,
                )
            except Exception as exc:
                logger.error(
                    "Falha na rota dinamica query_id=%s error_type=%s",
                    query["id"],
                    type(exc).__name__,
                )
                response = JSONResponse(
                    error_response("Erro ao executar consulta"), status_code=500
                )
            return response

        openapi_extra = self._openapi(definitions, method)
        router.add_api_route(
            query["route_path"],
            endpoint,
            methods=[method],
            name=f"dynamic_{query['id']}_{method.lower()}",
            operation_id=f"fire2api_{query['id']}_{method.lower()}",
            summary=query.get("description") or f"{method} {query['route_path']}",
            tags=[
                tag.strip() for tag in (query.get("tags") or "Fire2API").split(",") if tag.strip()
            ],
            openapi_extra=openapi_extra,
        )

    @staticmethod
    def _openapi(definitions: list[dict[str, Any]], method: str) -> dict[str, Any]:
        type_map = {
            "string": {"type": "string"},
            "integer": {"type": "integer"},
            "float": {"type": "number"},
            "boolean": {"type": "boolean"},
            "date": {"type": "string", "format": "date"},
            "datetime": {"type": "string", "format": "date-time"},
        }
        parameters = []
        body_properties = {}
        body_required = []
        for item in definitions:
            field_schema = type_map[item["param_type"]]
            if item["source"] == "body":
                body_properties[item["name"]] = field_schema
                if item["required"]:
                    body_required.append(item["name"])
            else:
                parameters.append(
                    {
                        "name": item["name"],
                        "in": item["source"],
                        "required": True if item["source"] == "path" else bool(item["required"]),
                        "description": item.get("description") or "",
                        "schema": field_schema,
                    }
                )
        if method == "GET":
            parameters.extend(
                [
                    {
                        "name": "LIMIT",
                        "in": "query",
                        "required": False,
                        "description": (
                            "Máximo de linhas retornadas, limitado por "
                            "QUERY_MAX_ROWS_HARD."
                        ),
                        "schema": {"type": "integer", "minimum": 1},
                    },
                    {
                        "name": "OFFSET",
                        "in": "query",
                        "required": False,
                        "description": (
                            "Quantidade de linhas ignoradas antes do primeiro resultado."
                        ),
                        "schema": {"type": "integer", "minimum": 0},
                    },
                    {
                        "name": "ORDER_BY",
                        "in": "query",
                        "required": False,
                        "description": "Ordenação segura, por exemplo: nome ASC, id DESC.",
                        "schema": {"type": "string"},
                    },
                ]
            )
        extra: dict[str, Any] = {
            "parameters": parameters,
            "security": [{"BearerAuth": []}],
        }
        if body_properties:
            body_schema: dict[str, Any] = {
                "type": "object",
                "properties": body_properties,
                "additionalProperties": False,
            }
            if body_required:
                body_schema["required"] = body_required
            extra["requestBody"] = {
                "required": bool(body_required),
                "content": {"application/json": {"schema": body_schema}},
            }
        return extra

    def apply_to_app(self, app: FastAPI) -> int:
        with self._lock:
            kept = []
            for route in app.router.routes:
                original_router = getattr(route, "original_router", None)
                if getattr(original_router, "_fire2api_dynamic", False):
                    continue
                if isinstance(route, APIRoute) and str(route.name).startswith("dynamic_"):
                    continue
                kept.append(route)
            # Prepare off-app. FastAPI's include_router also composes lifespan
            # handlers, which would accumulate on every editor save or refresh.
            self.router._fire2api_dynamic = True  # type: ignore[attr-defined]
            staged = APIRouter()
            staged.include_router(self.router, prefix="/api")
            insertion = next(
                (
                    index
                    for index, route in enumerate(kept)
                    if isinstance(route, Mount) and route.path in ("", "/")
                ),
                len(kept),
            )
            app.router.routes = kept[:insertion] + staged.routes + kept[insertion:]
            app.openapi_schema = None
            return len(self.loaded_routes)

    def reload_app(self, app: FastAPI) -> int:
        # Serialize snapshot + installation so a slower, stale reload can't win.
        with self._lock:
            self.load_routes()
            return self.apply_to_app(app)


dynamic_loader = DynamicRouteLoader()
