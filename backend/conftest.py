import os

import pytest
from sqlalchemy.engine import make_url


def pytest_configure(config):
    # Runs before test modules import app, which builds stores from DATABASE_URL; DB tests drop and truncate tables.
    url = os.environ.get("DATABASE_URL")
    if not url:
        if os.environ.get("CI"):
            pytest.exit("DATABASE_URL is not set under CI: database tests would skip", returncode=1)
        return
    name = make_url(url).database or ""
    if not name.endswith("_test"):
        pytest.exit(f"refusing to run tests against database {name!r}: the DATABASE_URL database name must end in _test", returncode=1)


@pytest.fixture
def database_url():
    url = os.environ.get("DATABASE_URL")
    if not url:
        pytest.skip("DATABASE_URL not configured")
    return url
