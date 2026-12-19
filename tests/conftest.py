from __future__ import annotations

import os
import tempfile
from pathlib import Path

import pytest

pytest_plugins = ["nicegui.testing.user_plugin"]

TEST_ADMIN_KEY = "test-admin-key-with-more-than-32-characters"
_test_dir = tempfile.TemporaryDirectory(prefix="fire2api-tests-")
TEST_DB = Path(_test_dir.name) / "metastore.db"
os.environ["ADMIN_API_KEY"] = TEST_ADMIN_KEY
os.environ["SQLITE_DB_PATH"] = str(TEST_DB)
os.environ["APP_ENV"] = "testing"
os.environ["API_DEBUG"] = "false"
os.environ["FIREBIRD_DB_PATH"] = ""
os.environ["FIREBIRD_PASSWORD"] = ""
os.environ["FIREBIRD_USER"] = ""


@pytest.fixture(autouse=True)
def reset_auth_rate_limiter():
    from app.core.rate_limit import auth_rate_limiter

    auth_rate_limiter.clear()
    yield
    auth_rate_limiter.clear()


def pytest_sessionfinish(session, exitstatus):
    from app.core.database import dispose_engines

    dispose_engines()
    _test_dir.cleanup()
