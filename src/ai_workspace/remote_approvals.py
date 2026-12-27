"""Atomic, local anti-replay storage for remote approval nonces."""

from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
import sqlite3


class NonceRegistryError(RuntimeError):
    """Raised when nonce state cannot be updated safely."""


class NonceRegistry:
    """Persist only nonce hashes and expiry times in an atomic SQLite registry."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def consume(
        self,
        nonce: str,
        *,
        expires_at: datetime,
        now: datetime,
    ) -> bool:
        nonce_hash = sha256(nonce.encode("utf-8")).hexdigest()
        current = _utc_timestamp(now)
        expiry = _utc_timestamp(expires_at)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with closing(self._connect()) as connection:
                connection.execute("PRAGMA busy_timeout = 5000")
                connection.execute("BEGIN IMMEDIATE")
                connection.execute(
                    "DELETE FROM consumed_nonces WHERE expires_at <= ?",
                    (current,),
                )
                try:
                    connection.execute(
                        "INSERT INTO consumed_nonces (nonce_hash, expires_at) VALUES (?, ?)",
                        (nonce_hash, expiry),
                    )
                except sqlite3.IntegrityError:
                    connection.rollback()
                    return False
                connection.commit()
        except sqlite3.Error as error:
            raise NonceRegistryError("nonce registry is unavailable") from error
        return True

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path)
        try:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS consumed_nonces (
                    nonce_hash TEXT PRIMARY KEY CHECK(length(nonce_hash) = 64),
                    expires_at INTEGER NOT NULL
                )
                """
            )
            connection.commit()
        except sqlite3.Error:
            connection.close()
            raise
        return connection

    def ensure_ready(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with closing(self._connect()):
                pass
        except sqlite3.Error as error:
            raise NonceRegistryError("nonce registry is unavailable") from error


def _utc_timestamp(value: datetime) -> int:
    if value.tzinfo is None:
        raise NonceRegistryError("nonce timestamps must include a timezone")
    return int(value.astimezone(timezone.utc).timestamp())
