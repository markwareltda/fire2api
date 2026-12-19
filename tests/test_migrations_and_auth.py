from __future__ import annotations

import tomllib

import pytest
from pydantic import ValidationError
from sqlalchemy import create_engine, inspect

from app.core.access_key_service import AccessKeyService
from app.core.migrations import current_revision, head_revision, upgrade_metastore
from app.core.settings import (
    API_VERSION,
    PYPROJECT_PATH,
    Settings,
    load_project_version,
)


def test_empty_database_migrates_and_second_upgrade_is_idempotent():
    upgrade_metastore()
    assert current_revision() == head_revision() == "0001_initial"
    upgrade_metastore()
    assert current_revision() == "0001_initial"


def test_pre_release_legacy_database_is_rejected_without_mutation(monkeypatch, tmp_path):
    from app.core import migrations

    engine = create_engine(f"sqlite:///{(tmp_path / 'legacy.db').as_posix()}")
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE TABLE queries (id INTEGER PRIMARY KEY, query_sql TEXT NOT NULL)"
        )
        connection.exec_driver_sql(
            "INSERT INTO queries (id, query_sql) VALUES (1, 'select 1 from rdb$database')"
        )

    monkeypatch.setattr(migrations, "get_metastore_engine", lambda: engine)
    with pytest.raises(RuntimeError, match="remova o banco SQLite antigo"):
        migrations.upgrade_metastore()

    with engine.connect() as connection:
        assert set(inspect(connection).get_table_names()) == {"queries"}
        assert connection.exec_driver_sql("SELECT COUNT(*) FROM queries").scalar_one() == 1
    engine.dispose()


def test_access_keys_are_hashed_and_manual_key_requires_32_chars():
    upgrade_metastore()
    created = AccessKeyService.create_key(description="test")
    assert created["plain_key"].startswith("f2a_")
    assert "key_hash" not in created
    assert AccessKeyService.validate_token(created["plain_key"])["id"] == created["id"]

    try:
        AccessKeyService.create_key(description="weak", plain_key="short")
    except ValueError as exc:
        assert "32" in str(exc)
    else:
        raise AssertionError("weak key accepted")

    assert AccessKeyService.delete_key(created["id"])
    assert AccessKeyService.validate_token(created["plain_key"]) is None


def test_insecure_example_admin_key_is_rejected(monkeypatch):
    monkeypatch.delenv("ADMIN_API_KEY", raising=False)
    with pytest.raises(ValidationError, match="exemplo"):
        Settings(_env_file=PYPROJECT_PATH.with_name("stack.env"))


def test_execution_limits_match_example_and_validate_positive_values(monkeypatch):
    defaults = {
        "QUERY_MAX_CONCURRENCY_GLOBAL": 8,
        "QUERY_MAX_CONCURRENCY_PER_TOKEN": 2,
        "QUERY_MAX_ROWS_HARD": 10_000,
        "QUERY_FETCH_CHUNK_SIZE": 200,
        "AUTH_RATE_LIMIT_ATTEMPTS": 10,
    }
    example = PYPROJECT_PATH.with_name("stack.env").read_text(encoding="utf-8")
    limits = example.split("# Execucao e limites", 1)[1].strip().splitlines()
    assert limits == [f"{name}={value}" for name, value in defaults.items()]
    for name in defaults:
        monkeypatch.delenv(name, raising=False)
    settings = Settings(_env_file=None)
    for name, value in defaults.items():
        assert getattr(settings, name.lower()) == value
        with pytest.raises(ValidationError, match=name.lower()):
            Settings(_env_file=None, **{name.lower(): 0})


def test_rate_limit_window_and_lockout(monkeypatch):
    from types import SimpleNamespace

    from app.core import rate_limit
    from app.core.settings import get_settings

    monkeypatch.setattr(get_settings(), "auth_rate_limit_attempts", 2)
    now = 0
    monkeypatch.setattr(rate_limit, "time", SimpleNamespace(monotonic=lambda: now))
    limiter = rate_limit.AuthRateLimiter()
    assert limiter.register_failure("admin", "client") == 0
    now = 60
    assert limiter.register_failure("admin", "client") == 0
    assert limiter.register_failure("admin", "client") == 300
    now += 299
    assert limiter.retry_after("admin", "client") == 1
    now += 1
    assert limiter.retry_after("admin", "client") == 0


def test_runtime_version_comes_from_pyproject_and_cannot_be_overridden(monkeypatch):
    with PYPROJECT_PATH.open("rb") as pyproject_file:
        expected = tomllib.load(pyproject_file)["project"]["version"]

    monkeypatch.setenv("API_VERSION", "99.99.99")
    settings = Settings(admin_api_key="valid-admin-key-with-at-least-32-characters")

    assert API_VERSION == expected
    assert settings.api_version == expected

    dockerfile = PYPROJECT_PATH.with_name("Dockerfile").read_text(encoding="utf-8")
    assert "alembic.ini main.py pyproject.toml" in dockerfile


def test_project_version_loader_rejects_missing_or_invalid_metadata(tmp_path):
    missing = tmp_path / "missing.toml"
    with pytest.raises(RuntimeError, match="Não foi possível carregar"):
        load_project_version(missing)

    invalid = tmp_path / "invalid.toml"
    invalid.write_text("[project\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="Não foi possível carregar"):
        load_project_version(invalid)

    without_version = tmp_path / "without-version.toml"
    without_version.write_text('[project]\nname = "synthetic"\n', encoding="utf-8")
    with pytest.raises(RuntimeError, match=r"\[project\]\.version"):
        load_project_version(without_version)


def test_admin_credential_validation():
    from app.core.auth_service import AuthService

    assert not AuthService.validate_admin_token("inválida")
    with pytest.raises(ValidationError) as exc:
        Settings(admin_api_key="secret-sentinel")
    assert "secret-sentinel" not in str(exc.value)
