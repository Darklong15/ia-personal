"""Tamper-evident, sanitized execution audit records.

The ledger stores bounded metadata only. It deliberately has no field for raw
prompts, model responses, credentials, or free-form notes.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from typing import Any, Mapping
from uuid import uuid4

from .policy import MODE_VALUES


AUDIT_SCHEMA_VERSION = 2
SUPPORTED_AUDIT_SCHEMA_VERSIONS = (1, 2)
GENESIS_HASH = "0" * 64
STATUS_VALUES = (
    "prepared",
    "succeeded",
    "failed",
    "blocked",
    "cancelled",
    "timed-out",
)
APPROVAL_VALUES = ("not-required", "required", "approved", "denied", "expired")
SAFE_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
REASON_CODE_PATTERN = re.compile(r"^[a-z][a-z0-9._-]{0,63}$")
HEX_SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")
MONTH_PATTERN = re.compile(r"^[0-9]{4}-(0[1-9]|1[0-2])$")


class AuditLedgerError(ValueError):
    """Raised when an audit entry or ledger cannot be trusted."""


@dataclass(frozen=True, slots=True)
class AuditUsage:
    """Provider-reported usage stored without floating-point rounding."""

    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cost_usd: Decimal = Decimal("0")
    rounds: int = 0
    agents: int = 1

    def __post_init__(self) -> None:
        for name in (
            "input_tokens",
            "output_tokens",
            "cache_read_tokens",
            "rounds",
            "agents",
        ):
            value = getattr(self, name)
            if type(value) is not int or value < 0:
                raise AuditLedgerError(f"{name} must be a non-negative integer")
        if self.agents < 1:
            raise AuditLedgerError("agents must be at least 1")
        cost = _decimal(self.cost_usd)
        if not cost.is_finite() or cost < 0:
            raise AuditLedgerError("cost_usd must be a finite non-negative value")

    def to_dict(self) -> dict[str, Any]:
        return {
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cache_read_tokens": self.cache_read_tokens,
            "cost_usd": _canonical_decimal(self.cost_usd),
            "rounds": self.rounds,
            "agents": self.agents,
        }


@dataclass(frozen=True, slots=True)
class AuditExecution:
    """Sanitized process metrics without command, prompt, or response content."""

    duration_ms: int = 0
    exit_code: int | None = None
    input_bytes: int = 0
    stdout_bytes: int = 0
    stderr_bytes: int = 0
    timed_out: bool = False
    cancelled: bool = False
    output_limited: bool = False
    simulated: bool = False
    stdout_sha256: str | None = None
    stderr_sha256: str | None = None

    def __post_init__(self) -> None:
        for name in (
            "duration_ms",
            "input_bytes",
            "stdout_bytes",
            "stderr_bytes",
        ):
            value = getattr(self, name)
            if type(value) is not int or value < 0:
                raise AuditLedgerError(f"{name} must be a non-negative integer")
        if self.exit_code is not None and type(self.exit_code) is not int:
            raise AuditLedgerError("exit_code must be an integer or null")
        for name in ("timed_out", "cancelled", "output_limited", "simulated"):
            if type(getattr(self, name)) is not bool:
                raise AuditLedgerError(f"{name} must be a boolean")
        for name in ("stdout_sha256", "stderr_sha256"):
            value = getattr(self, name)
            if value is not None:
                _validate_sha256(name, value)

    def to_dict(self) -> dict[str, Any]:
        return {
            "duration_ms": self.duration_ms,
            "exit_code": self.exit_code,
            "input_bytes": self.input_bytes,
            "stdout_bytes": self.stdout_bytes,
            "stderr_bytes": self.stderr_bytes,
            "timed_out": self.timed_out,
            "cancelled": self.cancelled,
            "output_limited": self.output_limited,
            "simulated": self.simulated,
            "stdout_sha256": self.stdout_sha256,
            "stderr_sha256": self.stderr_sha256,
        }

    @classmethod
    def from_dict(cls, value: object) -> "AuditExecution":
        if not isinstance(value, dict) or set(value) != {
            "duration_ms",
            "exit_code",
            "input_bytes",
            "stdout_bytes",
            "stderr_bytes",
            "timed_out",
            "cancelled",
            "output_limited",
            "simulated",
            "stdout_sha256",
            "stderr_sha256",
        }:
            raise AuditLedgerError("execution fields do not match audit schema")
        try:
            result = cls(**value)
        except TypeError as error:
            raise AuditLedgerError("execution contains invalid value types") from error
        if result.to_dict() != value:
            raise AuditLedgerError("execution values are not canonical")
        return result


@dataclass(frozen=True, slots=True)
class AuditEvent:
    """Validated metadata for one execution lifecycle event."""

    task_id: str
    task_sha256: str
    policy_version: str
    provider: str
    mode: str
    status: str
    approval_status: str
    usage: AuditUsage
    approval_reference: str | None = None
    reason_codes: tuple[str, ...] = ()
    summary_sha256: str | None = None
    execution: AuditExecution | None = None

    def __post_init__(self) -> None:
        for name in ("task_id", "policy_version", "provider"):
            _validate_safe_id(name, getattr(self, name))
        _validate_sha256("task_sha256", self.task_sha256)
        if self.summary_sha256 is not None:
            _validate_sha256("summary_sha256", self.summary_sha256)
        if self.mode not in MODE_VALUES:
            raise AuditLedgerError(f"unknown mode: {self.mode}")
        if self.status not in STATUS_VALUES:
            raise AuditLedgerError(f"unknown status: {self.status}")
        if self.approval_status not in APPROVAL_VALUES:
            raise AuditLedgerError(
                f"unknown approval status: {self.approval_status}"
            )
        if self.approval_reference is not None:
            _validate_safe_id("approval_reference", self.approval_reference)
        if self.approval_status == "approved" and not self.approval_reference:
            raise AuditLedgerError(
                "approved events require a sanitized approval_reference"
            )
        if self.status in {"prepared", "succeeded"} and self.approval_status in {
            "required",
            "denied",
            "expired",
        }:
            raise AuditLedgerError(
                "authorized execution cannot use an unapproved approval status"
            )
        if len(set(self.reason_codes)) != len(self.reason_codes):
            raise AuditLedgerError("reason_codes cannot contain duplicates")
        for code in self.reason_codes:
            if not REASON_CODE_PATTERN.fullmatch(code):
                raise AuditLedgerError(f"unsafe reason code: {code!r}")
        if self.execution is not None:
            if self.status == "succeeded" and self.execution.exit_code != 0:
                raise AuditLedgerError("successful process events require exit_code 0")
            if self.status == "timed-out" and not self.execution.timed_out:
                raise AuditLedgerError("timed-out events require timed_out metrics")
            if self.status == "cancelled" and not self.execution.cancelled:
                raise AuditLedgerError("cancelled events require cancelled metrics")


@dataclass(frozen=True, slots=True)
class AuditVerification:
    """Machine-readable integrity result for one ledger."""

    valid: bool
    entries: int
    head_hash: str
    errors: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "valid": self.valid,
            "entries": self.entries,
            "head_hash": self.head_hash,
            "errors": list(self.errors),
        }


class ExecutionAuditLedger:
    """Append and verify a local JSON Lines hash chain."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def append(self, event: AuditEvent) -> dict[str, Any]:
        records, verification = self._load()
        if not verification.valid:
            raise AuditLedgerError(
                "refusing to append to an invalid ledger: "
                + "; ".join(verification.errors)
            )
        previous_hash = records[-1]["record_hash"] if records else GENESIS_HASH
        record: dict[str, Any] = {
            "schema_version": AUDIT_SCHEMA_VERSION,
            "sequence": len(records) + 1,
            "event_id": uuid4().hex,
            "recorded_at": _utc_now(),
            "task_id": event.task_id,
            "task_sha256": event.task_sha256,
            "policy_version": event.policy_version,
            "provider": event.provider,
            "mode": event.mode,
            "status": event.status,
            "approval": {
                "status": event.approval_status,
                "reference": event.approval_reference,
            },
            "usage": event.usage.to_dict(),
            "reason_codes": list(event.reason_codes),
            "summary_sha256": event.summary_sha256,
            "execution": (
                event.execution.to_dict() if event.execution is not None else None
            ),
            "previous_hash": previous_hash,
        }
        record["record_hash"] = _record_hash(record)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8", newline="\n") as stream:
            stream.write(_canonical_json(record) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        return record

    def verify(self) -> AuditVerification:
        return self._load()[1]

    def summary(self, month: str) -> dict[str, Any]:
        if not MONTH_PATTERN.fullmatch(month):
            raise AuditLedgerError("month must use YYYY-MM")
        records, verification = self._load()
        if not verification.valid:
            raise AuditLedgerError(
                "cannot summarize an invalid ledger: "
                + "; ".join(verification.errors)
            )
        selected = [
            record for record in records if record["recorded_at"].startswith(month)
        ]
        input_tokens = sum(record["usage"]["input_tokens"] for record in selected)
        output_tokens = sum(record["usage"]["output_tokens"] for record in selected)
        cache_tokens = sum(
            record["usage"]["cache_read_tokens"] for record in selected
        )
        cost = sum(
            (Decimal(record["usage"]["cost_usd"]) for record in selected),
            start=Decimal("0"),
        )
        return {
            "valid": True,
            "month": month,
            "entries": len(selected),
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "total_tokens": input_tokens + output_tokens,
            "cache_read_tokens": cache_tokens,
            "cost_usd": _canonical_decimal(cost),
            "rounds": sum(record["usage"]["rounds"] for record in selected),
            "by_provider": _counts(selected, "provider"),
            "by_mode": _counts(selected, "mode"),
            "by_status": _counts(selected, "status"),
            "ledger_entries": verification.entries,
            "head_hash": verification.head_hash,
        }

    def _load(self) -> tuple[list[dict[str, Any]], AuditVerification]:
        if not self.path.exists():
            return [], AuditVerification(True, 0, GENESIS_HASH, ())
        if not self.path.is_file():
            return [], AuditVerification(
                False, 0, GENESIS_HASH, ("ledger path is not a file",)
            )

        records: list[dict[str, Any]] = []
        errors: list[str] = []
        previous_hash = GENESIS_HASH
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
        except (OSError, UnicodeDecodeError) as error:
            return [], AuditVerification(
                False, 0, GENESIS_HASH, (f"cannot read ledger: {error}",)
            )

        for line_number, line in enumerate(lines, start=1):
            if not line.strip():
                errors.append(f"line {line_number}: blank records are forbidden")
                continue
            try:
                candidate = json.loads(line)
            except json.JSONDecodeError as error:
                errors.append(f"line {line_number}: invalid JSON: {error.msg}")
                continue
            try:
                _validate_record(candidate, len(records) + 1, previous_hash)
            except AuditLedgerError as error:
                errors.append(f"line {line_number}: {error}")
                continue
            records.append(candidate)
            previous_hash = candidate["record_hash"]

        return records, AuditVerification(
            not errors,
            len(records),
            previous_hash,
            tuple(errors),
        )


def _validate_record(
    candidate: object, expected_sequence: int, expected_previous_hash: str
) -> None:
    if not isinstance(candidate, dict):
        raise AuditLedgerError("record must be a JSON object")
    common = {
        "schema_version",
        "sequence",
        "event_id",
        "recorded_at",
        "task_id",
        "task_sha256",
        "policy_version",
        "provider",
        "mode",
        "status",
        "approval",
        "usage",
        "reason_codes",
        "summary_sha256",
        "previous_hash",
        "record_hash",
    }
    schema_version = candidate.get("schema_version")
    if schema_version == 1:
        required = common
    elif schema_version == 2:
        required = common | {"execution"}
    else:
        raise AuditLedgerError("unsupported schema version")
    if set(candidate) != required:
        raise AuditLedgerError("record fields do not match audit schema")
    if candidate["sequence"] != expected_sequence:
        raise AuditLedgerError("sequence is not contiguous")
    _validate_safe_id("event_id", candidate["event_id"])
    _validate_timestamp(candidate["recorded_at"])
    if candidate["previous_hash"] != expected_previous_hash:
        raise AuditLedgerError("previous_hash does not match the chain head")
    _validate_sha256("previous_hash", candidate["previous_hash"])
    _validate_sha256("record_hash", candidate["record_hash"])
    expected_hash = _record_hash(candidate)
    if candidate["record_hash"] != expected_hash:
        raise AuditLedgerError("record_hash does not match record content")

    approval = candidate["approval"]
    usage = candidate["usage"]
    if not isinstance(approval, dict) or set(approval) != {"status", "reference"}:
        raise AuditLedgerError("approval fields do not match audit schema")
    if not isinstance(usage, dict) or set(usage) != {
        "input_tokens",
        "output_tokens",
        "cache_read_tokens",
        "cost_usd",
        "rounds",
        "agents",
    }:
        raise AuditLedgerError("usage fields do not match audit schema")
    try:
        parsed_usage = AuditUsage(
            input_tokens=usage["input_tokens"],
            output_tokens=usage["output_tokens"],
            cache_read_tokens=usage["cache_read_tokens"],
            cost_usd=Decimal(usage["cost_usd"]),
            rounds=usage["rounds"],
            agents=usage["agents"],
        )
    except (InvalidOperation, TypeError) as error:
        raise AuditLedgerError("usage contains an invalid cost_usd") from error
    if parsed_usage.to_dict() != usage:
        raise AuditLedgerError("usage values are not canonical")
    reason_codes = candidate["reason_codes"]
    if not isinstance(reason_codes, list) or not all(
        isinstance(code, str) for code in reason_codes
    ):
        raise AuditLedgerError("reason_codes must be a string list")
    execution = None
    if schema_version == 2 and candidate["execution"] is not None:
        execution = AuditExecution.from_dict(candidate["execution"])
    try:
        AuditEvent(
            task_id=candidate["task_id"],
            task_sha256=candidate["task_sha256"],
            policy_version=candidate["policy_version"],
            provider=candidate["provider"],
            mode=candidate["mode"],
            status=candidate["status"],
            approval_status=approval["status"],
            approval_reference=approval["reference"],
            usage=parsed_usage,
            reason_codes=tuple(reason_codes),
            summary_sha256=candidate["summary_sha256"],
            execution=execution,
        )
    except TypeError as error:
        raise AuditLedgerError("record contains invalid value types") from error


def _record_hash(record: Mapping[str, Any]) -> str:
    payload = {key: value for key, value in record.items() if key != "record_hash"}
    return sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


def _canonical_json(value: Mapping[str, Any]) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )


def _counts(records: list[dict[str, Any]], field: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    for record in records:
        value = record[field]
        counts[value] = counts.get(value, 0) + 1
    return dict(sorted(counts.items()))


def _validate_safe_id(name: str, value: object) -> None:
    if not isinstance(value, str) or not SAFE_ID_PATTERN.fullmatch(value):
        raise AuditLedgerError(
            f"{name} must be 1-64 safe characters and start with a letter or digit"
        )


def _validate_sha256(name: str, value: object) -> None:
    if not isinstance(value, str) or not HEX_SHA256_PATTERN.fullmatch(value):
        raise AuditLedgerError(f"{name} must be a lowercase SHA-256 value")


def _validate_timestamp(value: object) -> None:
    if not isinstance(value, str) or not value.endswith("Z"):
        raise AuditLedgerError("recorded_at must be an UTC timestamp ending in Z")
    try:
        parsed = datetime.fromisoformat(value.removesuffix("Z") + "+00:00")
    except ValueError as error:
        raise AuditLedgerError("recorded_at is not a valid timestamp") from error
    if parsed.tzinfo != timezone.utc:
        raise AuditLedgerError("recorded_at must use UTC")


def _decimal(value: Decimal | str | int) -> Decimal:
    try:
        return value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError) as error:
        raise AuditLedgerError("cost_usd must be a decimal value") from error


def _canonical_decimal(value: Decimal | str | int) -> str:
    decimal_value = _decimal(value)
    text = format(decimal_value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _utc_now() -> str:
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )
