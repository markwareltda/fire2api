from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.openapi.utils import get_openapi
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text

from .admin.router import router as admin_router
from .core.auth_middleware import AuthMiddleware
from .core.database import dispose_engines, get_firebird_engine, get_metastore_engine
from .core.dynamic_loader import dynamic_loader
from .core.execution_service import execution_service
from .core.middleware import RequestBodyTooLarge, RequestSecurityMiddleware, oversized_body_response
from .core.migrations import current_revision, head_revision, upgrade_metastore
from .core.settings import get_settings
from .ui import install_ui

settings = get_settings()
logging.basicConfig(
    level=getattr(logging, settings.log_level.upper(), logging.INFO),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    upgrade_metastore()
    execution_service.startup()
    try:
        dynamic_loader.reload_app(app)
        yield
    finally:
        await execution_service.shutdown()
        dispose_engines()


app = FastAPI(
    title=settings.api_title,
    version=settings.api_version,
    description="Transforme consultas Firebird em APIs HTTP seguras e dinamicas.",
    lifespan=lifespan,
    docs_url="/docs",
    redoc_url="/redoc",
    openapi_url="/openapi.json",
)
app.include_router(admin_router, prefix="/api/base/admin", include_in_schema=False)
app.mount("/assets", StaticFiles(directory=Path(__file__).parent / "assets"), name="assets")

app.add_middleware(AuthMiddleware)
app.add_middleware(RequestSecurityMiddleware)
app.add_exception_handler(RequestBodyTooLarge, oversized_body_response)


@app.exception_handler(RequestValidationError)
async def validation_error(_request: Request, exc: RequestValidationError):
    # Preserve FastAPI's error structure without echoing keys, SQL or request bodies.
    return JSONResponse(
        {"detail": [
            {key: error[key] for key in ("loc", "msg", "type")} for error in exc.errors()
        ]},
        status_code=422,
    )


@app.exception_handler(Exception)
async def unhandled_exception(_request: Request, exc: Exception):
    logging.getLogger(__name__).error("Erro nao tratado error_type=%s", type(exc).__name__)
    return JSONResponse(
        {
            "success": False,
            "message": "Erro interno",
            "data": [],
            "errors": [{"detail": "INTERNAL_ERROR"}],
            "meta": {},
        },
        status_code=500,
    )


@app.get("/health", tags=["System"], responses={503: {"description": "Serviço indisponível"}})
def health():
    """Verifica o metastore, a revisão do schema e a conexão Firebird."""
    checks = {"metastore": False, "migration": False, "firebird": False}
    try:
        with get_metastore_engine().connect() as connection:
            connection.execute(text("SELECT 1")).scalar_one()
        checks["metastore"] = True
        checks["migration"] = current_revision() == head_revision()
    except Exception:
        checks["migration"] = False
    try:
        with get_firebird_engine().connect() as connection:
            connection.execute(text("SELECT 1 FROM RDB$DATABASE")).scalar_one()
        checks["firebird"] = True
    except Exception:
        checks["firebird"] = False
    errors = [name for name, ok in checks.items() if not ok]
    return JSONResponse(
        {
            "status": "unhealthy" if errors else "healthy",
            "version": settings.api_version,
            "checks": checks,
            "errors": errors,
        },
        status_code=503 if errors else 200,
        headers={"Cache-Control": "no-store"},
    )


@app.get("/admin", include_in_schema=False)
@app.get("/admin/{path:path}", include_in_schema=False)
def admin_compat_redirect(path: str = ""):
    return RedirectResponse("/", status_code=307)


def custom_openapi():
    if app.openapi_schema:
        return app.openapi_schema
    routes = app.routes
    schema = get_openapi(
        title=app.title, version=app.version, description=app.description, routes=routes
    )
    schema.setdefault("components", {}).setdefault("securitySchemes", {})["BearerAuth"] = {
        "type": "http",
        "scheme": "bearer",
        "bearerFormat": "Access Key",
    }
    # Avoid caching a retired snapshot if an admin refreshed routes during generation.
    if routes is app.routes:
        app.openapi_schema = schema
    return schema


app.openapi = custom_openapi  # type: ignore[method-assign]
install_ui(app)
