import os

import pytest
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError


def pytest_configure(config):
    # Runs before test modules import app, which builds stores from DATABASE_URL; DB tests drop and truncate tables.
    url = os.environ.get("DATABASE_URL")
    if not url:
        return
    try:
        parsed = make_url(url)
    except ArgumentError as error:
        pytest.exit(f"DATABASE_URL is not a valid database URL: {error}", returncode=1)
    # The psycopg dialect passes query arguments to connect, so a dbname there overrides the path.
    for name in (parsed.database or "", parsed.query.get("dbname", "_test")):
        if isinstance(name, tuple) or not name.endswith("_test"):
            pytest.exit(f"refusing to run tests against database {name!r}: the DATABASE_URL database name must end in _test", returncode=1)


def pytest_collection_modifyitems(config, items):
    # Only fail when collected tests need the database, so DB-free runs (the macos job) pass under CI.
    if os.environ.get("DATABASE_URL") or os.environ.get("CI", "").lower() in ("", "0", "false"):
        return
    if any("database_url" in item.fixturenames for item in items):
        pytest.exit("DATABASE_URL is not set under CI: database tests would skip", returncode=1)


@pytest.fixture
def database_url():
    url = os.environ.get("DATABASE_URL")
    if not url:
        pytest.skip("DATABASE_URL not configured")
    return url
