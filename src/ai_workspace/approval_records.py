"""HMAC-signed, narrowly scoped human approval records.

Approval records authorize one exact sanitized execution contract. They never
contain prompts, responses, credentials, or free-form approval conversations.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import hmac
import json
import os
from pathlib import Path
import re
from secrets import token_bytes
from typing import Any, Mapping
from uuid import uuid4

from .policy import DEPTH_VALUES, MODE_VALUES, RISK_VALUES, SCOPE_VALUES


APPROVAL_SCHEMA_VERSION = 1
MIN_KEY_BYTES = 32
MAX_KEY_BYTES = 4096
MAX_EXPIRY_MINUTES = 1440
SAFE_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
HEX_SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")
BRANCH_PATTERN = re.compile(
    r"^(?:develob|(?:feature|fix|chore|docs|test|refactor|release|hotfix)/"
    r"[a-z0-9][a-z0-9._-]*)$"
)


class ApprovalRecordError(ValueError):
    """Raised when approval material is malformed or unsafe."""


@dataclass(frozen=True, slots=True)
class ApprovalScope:
    """Exact task, route, permissions, and budget covered by an approval."""

    task_id: str
    task_sha256: str
    branch: str
    provider: str
    mode: str
    policy_version: str
    registry_version: str
    capabilities: tuple[str, ...]
    allow_remote: bool
    risk: str
    scope: str
    depth: str
    critical: bool
    external_write: bool
    destructive_action: bool
    secret_access: bool
    estimated_input_tokens: int
    estimated_output_tokens: int
    estimated_cost_usd: Decimal

    def __post_init__(self) -> None:
        _validate_safe_id("task_id", self.task_id)
        _validate_sha256("task_sha256", self.task_sha256)
        if not BRANCH_PATTERN.fullmatch(self.branch):
            raise ApprovalRecordError(f"approval branch is not allowed: {self.branch}")
        _validate_safe_id("provider", self.provider)
        _validate_safe_id("policy_version", self.policy_version)
        _validate_safe_id("registry_version", self.registry_version)
        if self.mode not in MODE_VALUES:
            raise ApprovalRecordError(f"unknown mode: {self.mode}")
        if not isinstance(self.capabilities, tuple):
            raise ApprovalRecordError("capabilities must be a canonical tuple")
        for capability in self.capabilities:
            _validate_safe_id("capability", capability)
        if self.capabilities != tuple(sorted(set(self.capabilities))):
            raise ApprovalRecordError("capabilities must be sorted and unique")
        if self.risk not in RISK_VALUES:
            raise ApprovalRecordError(f"unknown risk: {self.risk}")
        if self.scope not in SCOPE_VALUES:
            raise ApprovalRecordError(f"unknown scope: {self.scope}")
        if self.depth not in DEPTH_VALUES:
            raise ApprovalRecordError(f"unknown depth: {self.depth}")
        for name in (
            "allow_remote",
            "critical",
            "external_write",
            "destructive_action",
            "secret_access",
        ):
            if type(getattr(self, name)) is not bool:
                raise ApprovalRecordError(f"{name} must be a boolean")
        for name in ("estimated_input_tokens", "estimated_output_tokens"):
            value = getattr(self, name)
            if type(value) is not int or value < 0:
                raise ApprovalRecordError(f"{name} must be a non-negative integer")
        cost = _decimal(self.estimated_cost_usd)
        if not cost.is_finite() or cost < 0:
            raise ApprovalRecordError(
                "estimated_cost_usd must be a finite non-negative value"
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "task_sha256": self.task_sha256,
            "branch": self.branch,
            "provider": self.provider,
            "mode": self.mode,
            "policy_version": self.policy_version,
            "registry_version": self.registry_version,
            "capabilities": list(self.capabilities),
            "allow_remote": self.allow_remote,
            "risk": self.risk,
            "scope": self.scope,
            "depth": self.depth,
            "critical": self.critical,
            "external_write": self.external_write,
            "destructive_action": self.destructive_action,
            "secret_access": self.secret_access,
            "estimated_input_tokens": self.estimated_input_tokens,
            "estimated_output_tokens": self.estimated_output_tokens,
            "estimated_cost_usd": _canonical_decimal(self.estimated_cost_usd),
        }

    @classmethod
    def from_dict(cls, value: object) -> "ApprovalScope":
        if not isinstance(value, dict) or set(value) != {
            "task_id",
            "task_sha256",
            "branch",
            "provider",
            "mode",
            "policy_version",
            "registry_version",
            "capabilities",
            "allow_remote",
            "risk",
            "scope",
            "depth",
            "critical",
            "external_write",
            "destructive_action",
            "secret_access",
            "estimated_input_tokens",
            "estimated_output_tokens",
            "estimated_cost_usd",
        }:
            raise ApprovalRecordError("scope fields do not match approval schema")
        try:
            result = cls(
                task_id=value["task_id"],
                task_sha256=value["task_sha256"],
                branch=value["branch"],
                provider=value["provider"],
                mode=value["mode"],
                policy_version=value["policy_version"],
                registry_version=value["registry_version"],
                capabilities=tuple(value["capabilities"]),
                allow_remote=value["allow_remote"],
                risk=value["risk"],
                scope=value["scope"],
                depth=value["depth"],
                critical=value["critical"],
                external_write=value["external_write"],
                destructive_action=value["destructive_action"],
                secret_access=value["secret_access"],
                estimated_input_tokens=value["estimated_input_tokens"],
                estimated_output_tokens=value["estimated_output_tokens"],
                estimated_cost_usd=Decimal(value["estimated_cost_usd"]),
            )
        except (InvalidOperation, TypeError) as error:
            raise ApprovalRecordError("scope contains invalid value types") from error
        if result.to_dict() != value:
            raise ApprovalRecordError("scope values are not canonical")
        return result


@dataclass(frozen=True, slots=True)
class ApprovalRecord:
    """Signed approval metadata suitable for local storage."""

    approval_id: str
    approver_reference: str
    issued_at: str
    expires_at: str
    scope: ApprovalScope
    signature: str

    def __post_init__(self) -> None:
        _validate_safe_id("approval_id", self.approval_id)
        _validate_safe_id("approver_reference", self.approver_reference)
        _parse_utc(self.issued_at, "issued_at")
        _parse_utc(self.expires_at, "expires_at")
        if not isinstance(self.signature, str) or not HEX_SHA256_PATTERN.fullmatch(
            self.signature
        ):
            raise ApprovalRecordError("signature must be a lowercase SHA-256 value")

    def signed_payload(self) -> dict[str, Any]:
        return {
            "schema_version": APPROVAL_SCHEMA_VERSION,
            "approval_id": self.approval_id,
            "approver_reference": self.approver_reference,
            "issued_at": self.issued_at,
            "expires_at": self.expires_at,
            "scope": self.scope.to_dict(),
        }

    def to_dict(self) -> dict[str, Any]:
        return {**self.signed_payload(), "signature": self.signature}

    @classmethod
    def from_dict(cls, value: object) -> "ApprovalRecord":
        if not isinstance(value, dict) or set(value) != {
            "schema_version",
            "approval_id",
            "approver_reference",
            "issued_at",
            "expires_at",
            "scope",
            "signature",
        }:
            raise ApprovalRecordError("record fields do not match approval schema")
        if value["schema_version"] != APPROVAL_SCHEMA_VERSION:
            raise ApprovalRecordError("unsupported approval schema version")
        try:
            return cls(
                approval_id=value["approval_id"],
                approver_reference=value["approver_reference"],
                issued_at=value["issued_at"],
                expires_at=value["expires_at"],
                scope=ApprovalScope.from_dict(value["scope"]),
                signature=value["signature"],
            )
        except TypeError as error:
            raise ApprovalRecordError("record contains invalid value types") from error


@dataclass(frozen=True, slots=True)
class ApprovalVerification:
    """Machine-readable approval verification result."""

    valid: bool
    approval_id: str | None
    approver_reference: str | None
    expires_at: str | None
    reasons: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "valid": self.valid,
            "approval_id": self.approval_id,
            "approver_reference": self.approver_reference,
            "expires_at": self.expires_at,
            "reasons": list(self.reasons),
        }


class ApprovalAuthority:
    """Issue and verify records using one local HMAC key."""

    def __init__(self, key: bytes) -> None:
        if not isinstance(key, bytes) or not MIN_KEY_BYTES <= len(key) <= MAX_KEY_BYTES:
            raise ApprovalRecordError(
                f"approval key must contain {MIN_KEY_BYTES}-{MAX_KEY_BYTES} bytes"
            )
        self._key = key

    @classmethod
    def from_key_file(cls, path: str | Path) -> "ApprovalAuthority":
        try:
            key = Path(path).read_bytes()
        except OSError as error:
            raise ApprovalRecordError(f"cannot read approval key: {error}") from error
        return cls(key)

    def issue(
        self,
        scope: ApprovalScope,
        approver_reference: str,
        *,
        expires_in_minutes: int = 60,
        now: datetime | None = None,
    ) -> ApprovalRecord:
        _validate_safe_id("approver_reference", approver_reference)
        if type(expires_in_minutes) is not int or not 1 <= expires_in_minutes <= MAX_EXPIRY_MINUTES:
            raise ApprovalRecordError(
                f"expires_in_minutes must be between 1 and {MAX_EXPIRY_MINUTES}"
            )
        issued = _normalize_now(now)
        expires = issued + timedelta(minutes=expires_in_minutes)
        payload = {
            "schema_version": APPROVAL_SCHEMA_VERSION,
            "approval_id": uuid4().hex,
            "approver_reference": approver_reference,
            "issued_at": _format_utc(issued),
            "expires_at": _format_utc(expires),
            "scope": scope.to_dict(),
        }
        signature = self._sign(payload)
        return ApprovalRecord(
            approval_id=payload["approval_id"],
            approver_reference=approver_reference,
            issued_at=payload["issued_at"],
            expires_at=payload["expires_at"],
            scope=scope,
            signature=signature,
        )

    def verify(
        self,
        record: ApprovalRecord,
        expected_scope: ApprovalScope,
        *,
        now: datetime | None = None,
    ) -> ApprovalVerification:
        reasons: list[str] = []
        expected_signature = self._sign(record.signed_payload())
        if not hmac.compare_digest(record.signature, expected_signature):
            reasons.append("signature_mismatch")
        current = _normalize_now(now)
        issued = _parse_utc(record.issued_at, "issued_at")
        expires = _parse_utc(record.expires_at, "expires_at")
        if expires <= issued:
            reasons.append("invalid_expiry_window")
        if issued > current + timedelta(minutes=5):
            reasons.append("issued_in_future")
        if current >= expires:
            reasons.append("approval_expired")
        if record.scope.to_dict() != expected_scope.to_dict():
            reasons.append("scope_mismatch")
        return ApprovalVerification(
            valid=not reasons,
            approval_id=record.approval_id,
            approver_reference=record.approver_reference,
            expires_at=record.expires_at,
            reasons=tuple(reasons),
        )

    def _sign(self, payload: Mapping[str, Any]) -> str:
        return hmac.new(
            self._key,
            _canonical_json(payload).encode("utf-8"),
            sha256,
        ).hexdigest()


def create_approval_key(path: str | Path) -> Path:
    """Create a new 256-bit local key without overwriting an existing key."""

    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    try:
        descriptor = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except OSError as error:
        raise ApprovalRecordError(f"cannot create approval key: {error}") from error
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(token_bytes(MIN_KEY_BYTES))
            stream.flush()
            os.fsync(stream.fileno())
    except Exception:
        destination.unlink(missing_ok=True)
        raise
    return destination


def read_approval_record(path: str | Path) -> ApprovalRecord:
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ApprovalRecordError(f"cannot read approval record: {error}") from error
    return ApprovalRecord.from_dict(value)


def write_approval_record(path: str | Path, record: ApprovalRecord) -> Path:
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    try:
        with destination.open("x", encoding="utf-8", newline="\n") as stream:
            json.dump(record.to_dict(), stream, ensure_ascii=False, indent=2, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
    except OSError as error:
        raise ApprovalRecordError(f"cannot create approval record: {error}") from error
    return destination


def _validate_safe_id(name: str, value: object) -> None:
    if not isinstance(value, str) or not SAFE_ID_PATTERN.fullmatch(value):
        raise ApprovalRecordError(
            f"{name} must be 1-64 safe characters and start with a letter or digit"
        )


def _validate_sha256(name: str, value: object) -> None:
    if not isinstance(value, str) or not HEX_SHA256_PATTERN.fullmatch(value):
        raise ApprovalRecordError(f"{name} must be a lowercase SHA-256 value")


def _decimal(value: Decimal | str | int) -> Decimal:
    try:
        return value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError) as error:
        raise ApprovalRecordError("estimated_cost_usd must be a decimal value") from error


def _canonical_decimal(value: Decimal | str | int) -> str:
    decimal_value = _decimal(value)
    text = format(decimal_value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _normalize_now(value: datetime | None) -> datetime:
    current = value or datetime.now(timezone.utc)
    if current.tzinfo is None:
        raise ApprovalRecordError("approval time must include a timezone")
    return current.astimezone(timezone.utc).replace(microsecond=0)


def _format_utc(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _parse_utc(value: object, name: str) -> datetime:
    if not isinstance(value, str) or not value.endswith("Z"):
        raise ApprovalRecordError(f"{name} must be an UTC timestamp ending in Z")
    try:
        parsed = datetime.fromisoformat(value.removesuffix("Z") + "+00:00")
    except ValueError as error:
        raise ApprovalRecordError(f"{name} is not a valid timestamp") from error
    if parsed.tzinfo != timezone.utc:
        raise ApprovalRecordError(f"{name} must use UTC")
    return parsed


def _canonical_json(value: Mapping[str, Any]) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
