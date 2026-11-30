"""Single-admin authentication, sessions, and persistent login throttling."""

from __future__ import annotations

import argparse
import base64
import binascii
import getpass
import hashlib
import hmac
import ipaddress
import json
import math
import os
import secrets
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

from argon2 import PasswordHasher, Type
from argon2.exceptions import InvalidHashError, VerificationError
from argon2.low_level import ARGON2_VERSION
from sqlalchemy import (
    CheckConstraint,
    Column,
    DateTime,
    Index,
    Integer,
    LargeBinary,
    PrimaryKeyConstraint,
    Table,
    Text,
    delete,
    func,
    insert,
    select,
    text,
    tuple_,
)
from sqlalchemy.engine import Engine

from client_identity import railway_client_ip
from timeline import metadata, store_engine

SESSION_HOURS = 12
RATE_WINDOW_MINUTES = 15
IP_FAILURE_LIMIT = 5
# No account-wide lock for requests with an IP: it let a few IPs lock Henry out. The global
# ceiling only caps distributed guessing; argon2 verifies run at most LOGIN_VERIFY_CONCURRENCY
# at once (app.py).
GLOBAL_FAILURE_LIMIT = 1000
# A request with no usable client IP has no per-IP bucket, so it keeps the stricter limits:
# an account bucket counted only by such requests, and a lower cap on the shared global counter.
NO_IP_ACCOUNT_FAILURE_LIMIT = 30
NO_IP_GLOBAL_FAILURE_LIMIT = 300
# Rows removed per table by one cleanup pass; each pass adds at most a few rows.
CLEANUP_BATCH = 100
PRODUCTION_COOKIE = "__Host-ween_session"
DEVELOPMENT_COOKIE = "ween_session_dev"
CSRF_HEADER = "X-CSRF-Token"
_PASSWORD_HASHER = PasswordHasher(
    memory_cost=65_536,
    time_cost=3,
    parallelism=4,
    salt_len=16,
    hash_len=32,
    type=Type.ID,
)
_DUMMY_HASH = _PASSWORD_HASHER.hash("invalid-configuration")
_MAX_PASSWORD_HASH_LENGTH = 128

admin_sessions = Table(
    "admin_sessions",
    metadata,
    Column("token_digest", LargeBinary(32), primary_key=True),
    Column("csrf_digest", LargeBinary(32), nullable=False),
    Column("expires_at", DateTime(timezone=True), nullable=False),
    Column("password_hash_identity", LargeBinary(32), nullable=False),
)
Index("ix_admin_sessions_expires_at", admin_sessions.c.expires_at)

admin_login_failures = Table(
    "admin_login_failures",
    metadata,
    Column("bucket_key", LargeBinary(32), nullable=False),
    Column("bucket_type", Text, nullable=False),
    Column("window_start", DateTime(timezone=True), nullable=False),
    Column("failure_count", Integer, nullable=False),
    PrimaryKeyConstraint("bucket_key", "bucket_type"),
    CheckConstraint("octet_length(bucket_key) = 32", name="ck_admin_login_failures_bucket_key_length"),
    CheckConstraint("bucket_type IN ('ip', 'account', 'global')", name="ck_admin_login_failures_bucket_type"),
    CheckConstraint("failure_count > 0", name="ck_admin_login_failures_count_positive"),
)


@dataclass(frozen=True)
class AdminConfig:
    password_hash: str | None = field(repr=False)
    rate_limit_key: bytes | None
    origin: str | None
    secure_cookie: bool
    cookie_name: str
    _password_hash_valid: bool = field(init=False, repr=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "_password_hash_valid", _valid_password_hash(self.password_hash))

    @classmethod
    def from_env(cls) -> AdminConfig:
        origin = os.environ.get("ADMIN_ORIGIN")
        secure = _origin_uses_secure_cookie(origin)
        return cls(
            password_hash=os.environ.get("ADMIN_PASSWORD_HASH"),
            rate_limit_key=_decode_rate_limit_key(os.environ.get("RATE_LIMIT_KEY")),
            origin=origin,
            secure_cookie=secure,
            cookie_name=PRODUCTION_COOKIE if secure else DEVELOPMENT_COOKIE,
        )

    @property
    def origin_valid(self) -> bool:
        return bool(self.origin and (self.secure_cookie or _is_loopback_http(self.origin)))

    @property
    def valid(self) -> bool:
        return bool(
            self.origin_valid
            and self._password_hash_valid
            and self.rate_limit_key is not None
        )

    def rate_identity(self, raw_headers: list[tuple[bytes, bytes]]) -> RateIdentity | None:
        if self.rate_limit_key is None:
            return None
        return RateIdentity.from_headers(self.rate_limit_key, raw_headers)


def _decode_phc_payload(value: str, expected_length: int) -> bool:
    if "=" in value:
        return False
    try:
        encoded = value.encode("ascii")
        decoded = base64.b64decode(encoded + b"=" * (-len(encoded) % 4), validate=True)
    except (UnicodeEncodeError, binascii.Error):
        return False
    return len(decoded) == expected_length and base64.b64encode(decoded).rstrip(b"=") == encoded


def _valid_password_hash(value: str | None) -> bool:
    if not value or len(value) > _MAX_PASSWORD_HASH_LENGTH:
        return False
    fields = value.split("$")
    if len(fields) != 6:
        return False
    empty, algorithm, version, parameters, salt, digest = fields
    expected_parameters = (
        f"m={_PASSWORD_HASHER.memory_cost},"
        f"t={_PASSWORD_HASHER.time_cost},"
        f"p={_PASSWORD_HASHER.parallelism}"
    )
    return bool(
        empty == ""
        and algorithm == "argon2id"
        and version == f"v={ARGON2_VERSION}"
        and parameters == expected_parameters
        and _decode_phc_payload(salt, _PASSWORD_HASHER.salt_len)
        and _decode_phc_payload(digest, _PASSWORD_HASHER.hash_len)
    )


RATE_LIMIT_KEY_ERROR = (
    "RATE_LIMIT_KEY is missing or invalid: it must be exactly 32 ASCII characters; "
    "generate it with `openssl rand -hex 16`"
)


def _decode_rate_limit_key(value: str | None) -> bytes | None:
    if value is None:
        return None
    encoded = value.encode("utf-8")
    return encoded if len(encoded) == 32 else None


@dataclass(frozen=True)
class RateIdentity:
    ip: bytes | None
    account: bytes
    global_: bytes

    @classmethod
    def from_headers(cls, secret: bytes, raw_headers: list[tuple[bytes, bytes]]) -> RateIdentity:
        canonical_ip = railway_client_ip(raw_headers)
        return cls(
            ip=_rate_bucket(secret, b"ip", canonical_ip.encode("ascii")) if canonical_ip else None,
            account=_rate_bucket(secret, b"account", b"admin"),
            global_=_rate_bucket(secret, b"global", b"all"),
        )

    def buckets(self) -> tuple[tuple[str, bytes, int], ...]:
        if self.ip is not None:
            return (("ip", self.ip, IP_FAILURE_LIMIT), ("global", self.global_, GLOBAL_FAILURE_LIMIT))
        return (("account", self.account, NO_IP_ACCOUNT_FAILURE_LIMIT), ("global", self.global_, NO_IP_GLOBAL_FAILURE_LIMIT))


@dataclass(frozen=True)
class FailureReservation:
    """Result of AuthStore.reserve_failure: retry_after when limited, else the windows it counted in."""

    retry_after: int | None
    counted: tuple[tuple[str, bytes, datetime], ...] = ()


def _rate_bucket(secret: bytes, domain: bytes, value: bytes) -> bytes:
    return hmac.new(secret, b"ween-rate-limit\0" + domain + b"\0" + value, hashlib.sha256).digest()


def _is_loopback_http(origin: str) -> bool:
    try:
        parsed = urlsplit(origin)
        host = parsed.hostname
        loopback = host == "localhost" or bool(host and ipaddress.ip_address(host).is_loopback)
        return (
            parsed.scheme == "http"
            and loopback
            and parsed.username is None
            and parsed.password is None
            and parsed.path == ""
            and parsed.query == ""
            and parsed.fragment == ""
        )
    except ValueError:
        return False


def _origin_uses_secure_cookie(origin: str | None) -> bool:
    if not origin:
        return False
    try:
        parsed = urlsplit(origin)
        return (
            parsed.scheme == "https"
            and parsed.hostname is not None
            and parsed.username is None
            and parsed.password is None
            and parsed.path == ""
            and parsed.query == ""
            and parsed.fragment == ""
        )
    except ValueError:
        return False


def verify_password(password: str, configured_hash: str | None) -> bool:
    using_configured_hash = bool(configured_hash and configured_hash.startswith("$argon2id$"))
    candidate = configured_hash if using_configured_hash else _DUMMY_HASH
    try:
        verified = _PASSWORD_HASHER.verify(candidate, password)
    except (InvalidHashError, VerificationError):
        verified = False
    return using_configured_hash and verified


def hash_password(password: str) -> str:
    return _PASSWORD_HASHER.hash(password)


def token_digest(token: str) -> bytes:
    return hashlib.sha256(token.encode("utf-8")).digest()


def csrf_token_for(session_token: str) -> str:
    digest = hashlib.sha256(b"ween-csrf\0" + session_token.encode("utf-8")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def hash_identity(password_hash: str) -> bytes:
    return hashlib.sha256(password_hash.encode("utf-8")).digest()


@dataclass(frozen=True)
class Session:
    csrf_token: str
    expires_at: datetime


def valid_csrf(session: Session, supplied_token: str | None) -> bool:
    return bool(
        supplied_token
        and hmac.compare_digest(token_digest(supplied_token), token_digest(session.csrf_token))
    )


class AuthStore:
    """Own all session and login-throttle database state."""

    def __init__(self, database_url: str, engine: Engine | None = None):
        self.engine = engine or store_engine(database_url)

    def create_session(self, password_hash: str, identity: RateIdentity) -> tuple[str, Session]:
        token = secrets.token_urlsafe(32)
        csrf_token = csrf_token_for(token)
        expires_at = datetime.now(timezone.utc) + timedelta(hours=SESSION_HOURS)
        with self.engine.begin() as connection:
            self._lock_failures(connection)
            cleared = [identity.account]
            if identity.ip is not None:
                cleared.append(identity.ip)
            connection.execute(delete(admin_login_failures).where(admin_login_failures.c.bucket_key.in_(cleared)))
            # Login reserves one global failure before verify; a success gives it back.
            is_global = (admin_login_failures.c.bucket_key == identity.global_) & (admin_login_failures.c.bucket_type == "global")
            connection.execute(delete(admin_login_failures).where(is_global, admin_login_failures.c.failure_count == 1))
            connection.execute(
                admin_login_failures.update()
                .where(is_global)
                .values(failure_count=admin_login_failures.c.failure_count - 1)
            )
            self._cleanup(connection)
            connection.execute(
                insert(admin_sessions).values(
                    token_digest=token_digest(token),
                    csrf_digest=token_digest(csrf_token),
                    expires_at=expires_at,
                    password_hash_identity=hash_identity(password_hash),
                )
            )
        return token, Session(csrf_token, expires_at)

    def session(self, token: str, password_hash: str) -> Session | None:
        digest = token_digest(token)
        csrf_token = csrf_token_for(token)
        now = datetime.now(timezone.utc)
        with self.engine.begin() as connection:
            row = connection.execute(
                select(admin_sessions).where(admin_sessions.c.token_digest == digest)
            ).mappings().one_or_none()
            if row is None:
                return None
            if row["expires_at"] <= now or not hmac.compare_digest(row["password_hash_identity"], hash_identity(password_hash)):
                connection.execute(delete(admin_sessions).where(admin_sessions.c.token_digest == digest))
                return None
            return Session(csrf_token, row["expires_at"])

    def delete_session(self, token: str) -> None:
        with self.engine.begin() as connection:
            connection.execute(delete(admin_sessions).where(admin_sessions.c.token_digest == token_digest(token)))

    def retry_after(self, identity: RateIdentity) -> int | None:
        with self.engine.begin() as connection:
            self._lock_failures(connection)
            now = connection.execute(select(func.now())).scalar_one()
            return self._retry_after(connection, identity, now)

    def record_failure(self, identity: RateIdentity) -> int | None:
        return self.reserve_failure(identity).retry_after

    def reserve_failure(self, identity: RateIdentity) -> FailureReservation:
        """Count one failure in each bucket, unless one is already at its limit (then retry_after is set)."""
        with self.engine.begin() as connection:
            self._lock_failures(connection)
            now = connection.execute(select(func.now())).scalar_one()
            self._cleanup(connection)
            retry = self._retry_after(connection, identity, now)
            if retry is not None:
                return FailureReservation(retry_after=retry)
            counted = []
            for bucket_type, bucket_key, _limit in identity.buckets():
                is_bucket = (admin_login_failures.c.bucket_key == bucket_key) & (admin_login_failures.c.bucket_type == bucket_type)
                row = connection.execute(select(admin_login_failures).where(is_bucket)).mappings().one_or_none()
                if row is None:
                    connection.execute(insert(admin_login_failures).values(
                        bucket_key=bucket_key,
                        bucket_type=bucket_type,
                        window_start=now,
                        failure_count=1,
                    ))
                    window_start = now
                elif row["window_start"] + timedelta(minutes=RATE_WINDOW_MINUTES) > now:
                    connection.execute(
                        admin_login_failures.update().where(is_bucket).values(failure_count=row["failure_count"] + 1)
                    )
                    window_start = row["window_start"]
                else:
                    connection.execute(
                        admin_login_failures.update().where(is_bucket).values(window_start=now, failure_count=1)
                    )
                    window_start = now
                counted.append((bucket_type, bucket_key, window_start))
            return FailureReservation(retry_after=None, counted=tuple(counted))

    def refund_failure(self, reservation: FailureReservation) -> None:
        """Give back a reserved failure for an attempt that never reached verify.

        Only rows still in the window the reservation counted in are touched, so a window that
        rolled over or was cleared since then keeps its newer, real failures.
        """
        with self.engine.begin() as connection:
            self._lock_failures(connection)
            for bucket_type, bucket_key, window_start in reservation.counted:
                same_window = (
                    (admin_login_failures.c.bucket_key == bucket_key)
                    & (admin_login_failures.c.bucket_type == bucket_type)
                    & (admin_login_failures.c.window_start == window_start)
                )
                connection.execute(delete(admin_login_failures).where(same_window, admin_login_failures.c.failure_count == 1))
                connection.execute(
                    admin_login_failures.update()
                    .where(same_window)
                    .values(failure_count=admin_login_failures.c.failure_count - 1)
                )

    @staticmethod
    def _lock_failures(connection) -> None:
        connection.execute(text("SELECT pg_advisory_xact_lock(843921770)"))

    @staticmethod
    def _cleanup(connection) -> None:
        """Delete a bounded batch of expired sessions and ended failure windows.

        Runs under the failure lock. A failure row whose window has ended counts
        for nothing (retry_after skips it and record_failure restarts it), so
        removing it never changes a limit, the global bucket included.
        """
        expired_sessions = (
            select(admin_sessions.c.token_digest)
            .where(admin_sessions.c.expires_at < func.now())
            .limit(CLEANUP_BATCH)
        )
        connection.execute(delete(admin_sessions).where(admin_sessions.c.token_digest.in_(expired_sessions)))
        failure_key = tuple_(admin_login_failures.c.bucket_key, admin_login_failures.c.bucket_type)
        ended_failures = (
            select(admin_login_failures.c.bucket_key, admin_login_failures.c.bucket_type)
            .where(admin_login_failures.c.window_start < func.now() - timedelta(minutes=RATE_WINDOW_MINUTES))
            .limit(CLEANUP_BATCH)
        )
        connection.execute(delete(admin_login_failures).where(failure_key.in_(ended_failures)))

    @staticmethod
    def _retry_after(connection, identity: RateIdentity, now: datetime) -> int | None:
        relevant = []
        for bucket_type, bucket_key, limit in identity.buckets():
            row = connection.execute(
                select(admin_login_failures).where(
                    admin_login_failures.c.bucket_key == bucket_key,
                    admin_login_failures.c.bucket_type == bucket_type,
                )
            ).mappings().one_or_none()
            if row is None or row["failure_count"] < limit:
                continue
            expires_at = row["window_start"] + timedelta(minutes=RATE_WINDOW_MINUTES)
            if expires_at > now:
                relevant.append(expires_at)
        if not relevant:
            return None
        return max(1, math.ceil((max(relevant) - now).total_seconds()))

    def close(self) -> None:
        self.engine.dispose()


def _hash_password_command() -> int:
    if not sys.stdin.isatty():
        print("password input requires an interactive terminal", file=sys.stderr)
        return 2
    first = getpass.getpass("password: ", stream=sys.stderr)
    second = getpass.getpass("confirm password: ", stream=sys.stderr)
    if not first:
        print("password must not be empty", file=sys.stderr)
        return 2
    if not hmac.compare_digest(first.encode("utf-8"), second.encode("utf-8")):
        print("passwords do not match", file=sys.stderr)
        return 2
    print(hash_password(first))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["hash-password", "validate-ssh-keys"])
    args = parser.parse_args(argv)
    if args.command == "hash-password":
        return _hash_password_command()
    from machine_auth import safe_config_summary

    try:
        print(json.dumps(safe_config_summary(), separators=(",", ":")))
        return 0
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
