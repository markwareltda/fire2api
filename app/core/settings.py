from __future__ import annotations

import tomllib
from functools import lru_cache
from pathlib import Path

from pydantic import Field, PositiveInt, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

APP_ID = "fire2api"
DEFAULT_MAX_ROWS = 10_000
DEFAULT_FETCH_SIZE = 200
API_TITLE = "Fire2API by Markware"
INVALID_ADMIN_API_KEY = "replace-with-at-least-32-random-characters"
PYPROJECT_PATH = Path(__file__).resolve().parents[2] / "pyproject.toml"


def load_project_version(pyproject_path: Path = PYPROJECT_PATH) -> str:
    try:
        with pyproject_path.open("rb") as pyproject_file:
            document = tomllib.load(pyproject_file)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise RuntimeError(f"Não foi possível carregar a versão de {pyproject_path}.") from exc

    project = document.get("project")
    version = project.get("version") if isinstance(project, dict) else None
    if not isinstance(version, str) or not version:
        raise RuntimeError(f"A chave [project].version não foi encontrada em {pyproject_path}.")
    return version


API_VERSION = load_project_version()


class Settings(BaseSettings):
    """Runtime configuration. `stack.env` lists the public example values."""

    app_id: str = APP_ID
    api_title: str = API_TITLE
    api_debug: bool = False
    app_env: str = "production"
    host: str = "127.0.0.1"
    port: PositiveInt = 8000
    log_level: str = "INFO"

    admin_api_key: str = Field(default="", min_length=32, validate_default=True)

    firebird_user: str | None = None
    firebird_password: str | None = None
    firebird_host: str = "localhost"
    firebird_port: PositiveInt = 3050
    firebird_db_path: str | None = None
    firebird_charset: str = "UTF8"
    firebird_pool_size: PositiveInt = 8
    firebird_max_overflow: PositiveInt = 16

    sqlite_db_path: str = "data/metastore.db"
    sqlite_busy_timeout_ms: PositiveInt = 5000

    query_max_concurrency_global: PositiveInt = 8
    query_max_concurrency_per_token: PositiveInt = 2
    query_max_rows_hard: PositiveInt = DEFAULT_MAX_ROWS
    query_fetch_chunk_size: PositiveInt = DEFAULT_FETCH_SIZE
    auth_rate_limit_attempts: PositiveInt = 10

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        hide_input_in_errors=True,
        case_sensitive=False,
    )

    @field_validator("admin_api_key")
    @classmethod
    def reject_example_admin_key(cls, value: str) -> str:
        if not value.strip() or value != value.strip():
            raise ValueError("ADMIN_API_KEY vazia ou com espaços nas extremidades")
        if value == INVALID_ADMIN_API_KEY:
            raise ValueError("ADMIN_API_KEY de exemplo nao pode ser usada")
        return value

    @property
    def sqlite_path(self) -> Path:
        return Path(self.sqlite_db_path).expanduser().resolve()

    @property
    def api_version(self) -> str:
        return API_VERSION

    @property
    def firebird_configured(self) -> bool:
        return bool(self.firebird_user and self.firebird_password and self.firebird_db_path)


@lru_cache
def get_settings() -> Settings:
    return Settings()
