from pathlib import Path


ROOT = Path(__file__).parents[1]


def test_container_start_migrates_before_starting_the_server():
    dockerfile = (ROOT / "Dockerfile").read_text()
    command = (
        'CMD ["sh", "-c", "cd /app/backend && '
        "/app/backend/.venv/bin/alembic upgrade head && "
        "/app/backend/.venv/bin/python -c 'import app; app.require_post_catalog_ready()' && exec "
        '/app/backend/.venv/bin/uvicorn app:app --host 0.0.0.0 '
        '--port ${PORT:-8000} --no-access-log --no-proxy-headers"]'
    )

    assert command in dockerfile
    assert "uv run" not in command


def test_image_installs_and_checks_toronto_zone_data():
    # python:slim has no IANA zone database; timeline.TORONTO needs it.
    dockerfile = (ROOT / "Dockerfile").read_text()
    assert "apt-get install -y --no-install-recommends openssh-client tzdata" in dockerfile
    assert """ZoneInfo("America/Toronto")""" in dockerfile


def test_image_context_leaves_out_env_files_and_tests():
    # COPY backend/ and frontend/ would otherwise ship a local .env (secrets) and the test files.
    ignored = (ROOT / ".dockerignore").read_text().splitlines()
    for pattern in ("**/.env", "**/.env.*", "!**/.env.example", "backend/test_*.py", "backend/conftest.py"):
        assert pattern in ignored, pattern


def test_image_context_leaves_out_drafts_and_caches():
    ignored = (ROOT / ".dockerignore").read_text().splitlines()
    for pattern in ("drafts/", ".git", "**/__pycache__", "**/.venv", "**/node_modules"):
        assert pattern in ignored, pattern


def test_dependencies_install_before_backend_code_is_copied():
    # A backend .py change must not reinstall every dependency.
    dockerfile = (ROOT / "Dockerfile").read_text()
    lock_copy = dockerfile.index("COPY backend/pyproject.toml backend/uv.lock ./")
    sync = dockerfile.index("RUN uv sync --frozen --no-dev --no-install-project")
    code_copy = dockerfile.index("COPY backend/ /app/backend/")
    assert lock_copy < sync < code_copy
    assert "UV_NO_CACHE=1" in dockerfile
    assert "UV_COMPILE_BYTECODE=1" in dockerfile


def test_app_code_stays_root_owned():
    # The runtime user must not be able to rewrite the app, and a recursive chown duplicates every file.
    dockerfile = (ROOT / "Dockerfile").read_text()
    assert "chown" not in dockerfile
    user = dockerfile.index("USER app")
    assert all(dockerfile.index(line) < user for line in ("COPY posts/", "COPY code/", "COPY --from=frontend"))
