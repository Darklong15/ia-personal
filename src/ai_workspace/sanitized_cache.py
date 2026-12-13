"""Local cache for sanitized orchestration evidence only.

Cache keys bind every policy and permission input that can change whether an
execution is authorized.  Files never contain prompts, responses, credentials,
environment variables, approval keys, or the unhashed key context.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from typing import Callable
from uuid import uuid4


CACHE_SCHEMA_VERSION = 1
SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")


class SanitizedCacheError(ValueError):
    """Raised when a cache request is malformed or cannot be persisted safely."""


@dataclass(frozen=True, slots=True)
class CacheKeyContext:
    policy_version: str
    policy_sha256: str
    registry_version: str
    catalog_sha256: str
    provider: str
    model_program: str
    mode: str
    capabilities: tuple[str, ...]
    allow_remote: bool
    private_context: bool
    local_only: bool
    external_write: bool
    destructive_action: bool
    secret_access: bool
    branch: str
    prompt_sha256: str

    def key(self) -> str:
        if not SHA256_PATTERN.fullmatch(self.prompt_sha256):
            raise SanitizedCacheError("prompt_sha256 must be a lowercase SHA-256")
        _validate_sha256("policy_sha256", self.policy_sha256)
        _validate_sha256("catalog_sha256", self.catalog_sha256)
        values = (
            self.allow_remote,
            self.private_context,
            self.local_only,
            self.external_write,
            self.destructive_action,
            self.secret_access,
        )
        if any(type(value) is not bool for value in values):
            raise SanitizedCacheError("permission context values must be booleans")
        if self.local_only == self.allow_remote:
            raise SanitizedCacheError("local_only must be the inverse of allow_remote")
        text_values = (
            self.policy_version,
            self.registry_version,
            self.provider,
            self.model_program,
            self.mode,
            self.branch,
        )
        if any(not isinstance(value, str) or not value for value in text_values):
            raise SanitizedCacheError("cache key text values cannot be empty")
        if any(not isinstance(item, str) or not item for item in self.capabilities):
            raise SanitizedCacheError("capabilities must contain non-empty strings")
        payload = {
            "allow_remote": self.allow_remote,
            "branch": self.branch,
            "capabilities": sorted(set(self.capabilities)),
            "destructive_action": self.destructive_action,
            "external_write": self.external_write,
            "local_only": self.local_only,
            "mode": self.mode,
            "model_program": self.model_program,
            "policy_sha256": self.policy_sha256,
            "policy_version": self.policy_version,
            "private_context": self.private_context,
            "prompt_sha256": self.prompt_sha256,
            "provider": self.provider,
            "catalog_sha256": self.catalog_sha256,
            "registry_version": self.registry_version,
            "secret_access": self.secret_access,
        }
        return sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class CacheUsage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cost_usd: Decimal = Decimal("0")

    def __post_init__(self) -> None:
        for name in ("input_tokens", "output_tokens", "cache_read_tokens"):
            value = getattr(self, name)
            if type(value) is not int or value < 0:
                raise SanitizedCacheError(f"{name} must be a non-negative integer")
        if not self.cost_usd.is_finite() or self.cost_usd < 0:
            raise SanitizedCacheError("cost_usd must be finite and non-negative")

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens + self.cache_read_tokens

    def to_dict(self) -> dict[str, object]:
        return {
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cache_read_tokens": self.cache_read_tokens,
            "cost_usd": _decimal_text(self.cost_usd),
        }


@dataclass(frozen=True, slots=True)
class CacheEntry:
    evidence_sha256: str
    output_sha256: str
    usage: CacheUsage
    created_at: str
    expires_at: str


Clock = Callable[[], datetime]


class SanitizedCache:
    """One-file-per-key cache under a caller-controlled local directory."""

    def __init__(self, directory: str | Path, *, clock: Clock | None = None) -> None:
        self.directory = Path(directory)
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    def read(self, key: str) -> CacheEntry | None:
        _validate_key(key)
        path = self.directory / f"{key}.json"
        if not path.exists():
            return None
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            entry = _parse_entry(raw, key)
            if _parse_timestamp(entry.expires_at) <= self._now():
                path.unlink(missing_ok=True)
                return None
            return entry
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, SanitizedCacheError):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
            return None

    def write(
        self,
        key: str,
        *,
        evidence_sha256: str,
        output_sha256: str,
        usage: CacheUsage,
        ttl_seconds: int,
    ) -> CacheEntry:
        _validate_key(key)
        _validate_sha256("evidence_sha256", evidence_sha256)
        _validate_sha256("output_sha256", output_sha256)
        if type(ttl_seconds) is not int or ttl_seconds <= 0:
            raise SanitizedCacheError("ttl_seconds must be a positive integer")
        created = self._now()
        entry = CacheEntry(
            evidence_sha256=evidence_sha256,
            output_sha256=output_sha256,
            usage=usage,
            created_at=_timestamp(created),
            expires_at=_timestamp(created + timedelta(seconds=ttl_seconds)),
        )
        record = {
            "schema_version": CACHE_SCHEMA_VERSION,
            "key_sha256": key,
            "evidence_sha256": entry.evidence_sha256,
            "output_sha256": entry.output_sha256,
            "usage": entry.usage.to_dict(),
            "created_at": entry.created_at,
            "expires_at": entry.expires_at,
        }
        self.directory.mkdir(parents=True, exist_ok=True)
        temporary = self.directory / f".{key}.{uuid4().hex}.tmp"
        try:
            with temporary.open("x", encoding="utf-8", newline="\n") as stream:
                stream.write(_canonical_json(record) + "\n")
                stream.flush()
                os.fsync(stream.fileno())
            try:
                temporary.chmod(0o600)
            except OSError:
                pass
            os.replace(temporary, self.directory / f"{key}.json")
        except OSError as error:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
            raise SanitizedCacheError("unable to persist sanitized cache entry") from error
        return entry

    def stats(self) -> dict[str, int]:
        if not self.directory.exists():
            return {"entries": 0, "expired_removed": 0, "invalid_removed": 0}
        entries = expired = invalid = 0
        for path in self.directory.glob("*.json"):
            key = path.stem
            try:
                _validate_key(key)
                raw = json.loads(path.read_text(encoding="utf-8"))
                entry = _parse_entry(raw, key)
                if _parse_timestamp(entry.expires_at) <= self._now():
                    path.unlink(missing_ok=True)
                    expired += 1
                else:
                    entries += 1
            except (OSError, UnicodeDecodeError, json.JSONDecodeError, SanitizedCacheError):
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
                invalid += 1
        return {
            "entries": entries,
            "expired_removed": expired,
            "invalid_removed": invalid,
        }

    def clear(self) -> int:
        if not self.directory.exists():
            return 0
        removed = 0
        for path in self.directory.glob("*.json"):
            try:
                path.unlink()
                removed += 1
            except FileNotFoundError:
                pass
        return removed

    def _now(self) -> datetime:
        value = self.clock()
        if not isinstance(value, datetime) or value.tzinfo is None:
            raise SanitizedCacheError("cache clock must return a timezone-aware datetime")
        return value.astimezone(timezone.utc)


def _parse_entry(raw: object, expected_key: str) -> CacheEntry:
    fields = {
        "schema_version",
        "key_sha256",
        "evidence_sha256",
        "output_sha256",
        "usage",
        "created_at",
        "expires_at",
    }
    if not isinstance(raw, dict) or set(raw) != fields:
        raise SanitizedCacheError("cache entry fields do not match schema")
    if raw["schema_version"] != CACHE_SCHEMA_VERSION or raw["key_sha256"] != expected_key:
        raise SanitizedCacheError("cache entry identity does not match")
    _validate_sha256("evidence_sha256", raw["evidence_sha256"])
    _validate_sha256("output_sha256", raw["output_sha256"])
    usage = raw["usage"]
    if not isinstance(usage, dict) or set(usage) != {
        "input_tokens",
        "output_tokens",
        "cache_read_tokens",
        "cost_usd",
    }:
        raise SanitizedCacheError("cache usage fields do not match schema")
    try:
        parsed_usage = CacheUsage(
            input_tokens=usage["input_tokens"],
            output_tokens=usage["output_tokens"],
            cache_read_tokens=usage["cache_read_tokens"],
            cost_usd=Decimal(usage["cost_usd"]),
        )
    except (InvalidOperation, TypeError) as error:
        raise SanitizedCacheError("cache usage is invalid") from error
    if parsed_usage.to_dict() != usage:
        raise SanitizedCacheError("cache usage is not canonical")
    created = _parse_timestamp(raw["created_at"])
    expires = _parse_timestamp(raw["expires_at"])
    if expires <= created:
        raise SanitizedCacheError("cache expiry must follow creation")
    return CacheEntry(
        evidence_sha256=raw["evidence_sha256"],
        output_sha256=raw["output_sha256"],
        usage=parsed_usage,
        created_at=raw["created_at"],
        expires_at=raw["expires_at"],
    )


def _validate_key(value: object) -> None:
    _validate_sha256("cache key", value)


def _validate_sha256(name: str, value: object) -> None:
    if not isinstance(value, str) or not SHA256_PATTERN.fullmatch(value):
        raise SanitizedCacheError(f"{name} must be a lowercase SHA-256")


def _parse_timestamp(value: object) -> datetime:
    if not isinstance(value, str) or not value.endswith("Z"):
        raise SanitizedCacheError("cache timestamps must be UTC ISO-8601 values")
    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError as error:
        raise SanitizedCacheError("cache timestamp is invalid") from error
    if parsed.tzinfo is None:
        raise SanitizedCacheError("cache timestamp requires a timezone")
    return parsed.astimezone(timezone.utc)


def _timestamp(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace(
        "+00:00", "Z"
    )


def _decimal_text(value: Decimal) -> str:
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _canonical_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"), sort_keys=True)
