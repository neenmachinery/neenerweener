import os
import socket
import subprocess
import sys
import threading
from pathlib import Path

BACKEND = Path(__file__).parent


def run_pytest(test_file, database_name=None, **env):
    # A fake server on a free port counts connection attempts; it closes each one so the client fails fast.
    attempts = []
    server = socket.create_server(("127.0.0.1", 0))
    port = server.getsockname()[1]

    def accept():
        while True:
            try:
                connection, _ = server.accept()
            except OSError:
                return
            attempts.append(1)
            connection.close()

    thread = threading.Thread(target=accept, daemon=True)
    thread.start()
    base = {key: value for key, value in os.environ.items() if key not in ("DATABASE_URL", "CI")}
    if database_name:
        base["DATABASE_URL"] = f"postgresql+psycopg://user:pass@127.0.0.1:{port}/{database_name}"
    try:
        result = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", test_file],
            cwd=BACKEND, env={**base, **env}, capture_output=True, text=True, timeout=120,
        )
    finally:
        server.close()
        thread.join(10)
    return result, len(attempts)


def test_refuses_database_not_named_test_before_connecting():
    result, attempts = run_pytest("test_admin_moderation.py", "ween_prod")
    assert attempts == 0
    assert result.returncode != 0
    assert "refusing to run tests against database 'ween_prod'" in result.stderr


def test_ci_without_database_url_fails_instead_of_skipping():
    result, _ = run_pytest("test_posts.py", CI="true")
    assert result.returncode != 0
    assert "DATABASE_URL is not set under CI" in result.stdout + result.stderr


def test_ci_without_database_url_passes_when_no_database_tests_are_collected():
    result, _ = run_pytest("test_sshsig_portable.py", CI="true")
    assert result.returncode == 0, result.stdout + result.stderr


def test_ci_false_counts_as_not_ci():
    result, _ = run_pytest("test_posts.py", CI="false")
    assert result.returncode == 0, result.stdout + result.stderr


def test_refuses_query_dbname_not_named_test_before_connecting():
    result, attempts = run_pytest("test_admin_moderation.py", "ween_test?dbname=ween_prod")
    assert attempts == 0
    assert result.returncode != 0
    assert "refusing to run tests against database 'ween_prod'" in result.stderr


def test_malformed_database_url_exits_cleanly():
    result, _ = run_pytest("test_posts.py", DATABASE_URL="garbage")
    assert result.returncode != 0
    assert "INTERNALERROR" not in result.stdout + result.stderr
    assert "DATABASE_URL is not a valid database URL" in result.stderr


def test_test_database_is_allowed_to_connect():
    result, attempts = run_pytest("test_posts.py", "ween_test")
    assert attempts > 0, result.stdout + result.stderr
