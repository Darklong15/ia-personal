"""Structured, sanitized context summaries stored only in local workspace state."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
from typing import Any, Mapping
from uuid import uuid4

from .policy import AutomaticPolicy, MODE_VALUES


REQUIRED_SUMMARY_FIELDS = (
    "workspace",
    "task_id",
    "created_at",
    "objective",
    "decisions",
    "constraints",
    "approvals",
    "modified_files",
    "tests_run",
    "results",
    "pending_items",
    "open_risks",
)
LIST_FIELDS = REQUIRED_SUMMARY_FIELDS[4:]
SAFE_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
PRIVATE_CONTENT_PATTERN = re.compile(
    r"(?i)\b(?:private|raw|full)\s+(?:prompt|response)\s*[:=]"
)
SECRET_PATTERNS = (
    re.compile(
        r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?"
        r"-----END [A-Z0-9 ]*PRIVATE KEY-----",
        re.DOTALL,
    ),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(
        r"(?i)\b(?:api[_ -]?key|access[_ -]?token|auth[_ -]?token|hmac[_ -]?key|client[_ -]?secret|password|secret)\b\s*[:=]\s*[^\s,;]+"
    ),
    re.compile(
        r"(?i)\b(?:AWS_SECRET_ACCESS_KEY|OPENAI_API_KEY|ANTHROPIC_API_KEY|GEMINI_API_KEY|HMAC_KEY|GITHUB_TOKEN)\s*=\s*[^\s]+"
    ),
    re.compile(
        r"\b(?:sk-[A-Za-z0-9_-]{16,}|ghp_[A-Za-z0-9]{16,}|"
        r"github_pat_[A-Za-z0-9_]{16,}|AIza[A-Za-z0-9_-]{20,}|"
        r"xox[baprs]-[A-Za-z0-9-]{10,})\b"
    ),
    re.compile(
        r"\beyJ[A-Za-z0-9_-]{8,}\."
        r"[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"
    ),
)
PII_PATTERNS = (
    re.compile(r"(?<![\w.+-])[\w.+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}(?![\w.-])"),
    re.compile(r"(?<!\w)(?:\+?\d[\d ()-]{8,}\d)(?!\w)"),
)
# Limit the exception to short geometry values with no international phone prefix.
_SVG_NUMBER = r"-?(?:[0-9]{1,3}(?:\.[0-9]+)?|\.[0-9]+)"
_REPLY_PHONE_PATTERN = re.compile(
    rf"""(?P<viewbox>\bviewBox\s*=\s*(?P<quote>["'])\s*{_SVG_NUMBER}"""
    rf"""(?:\s*,\s*{_SVG_NUMBER}|\s+{_SVG_NUMBER}){{3}}\s*(?P=quote))|"""
    + PII_PATTERNS[1].pattern
)
_SHORT_COORDINATES = re.compile(
    r"0 +0(?: +[0-9]{1,4}){2}|(?:[0-9] +[0-9]{1,2}|[0-9]{2} +[0-9])(?: +[0-9]{1,3}){2}"
)
REDACTED = "[REDACTED]"
MAX_TEXT_LENGTH = 4_000
MAX_LIST_ITEMS = 100


class ContextSummaryError(ValueError):
    """Raised when context cannot be persisted safely."""


@dataclass(frozen=True, slots=True)
class ContextSummary:
    workspace: str
    task_id: str
    created_at: str
    objective: str
    decisions: tuple[str, ...]
    constraints: tuple[str, ...]
    approvals: tuple[str, ...]
    modified_files: tuple[str, ...]
    tests_run: tuple[str, ...]
    results: tuple[str, ...]
    pending_items: tuple[str, ...]
    open_risks: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        for field in LIST_FIELDS:
            payload[field] = list(payload[field])
        return payload


def _redact_reply_phone(match: re.Match[str]) -> str:
    candidate = match[0]
    if match["viewbox"] or _SHORT_COORDINATES.fullmatch(candidate):
        return candidate
    return REDACTED


def sanitize_text(value: str, *, preserve_coordinates: bool = False) -> str:
    """Redact credentials/PII and reject explicitly marked private transcripts."""
    if not isinstance(value, str):
        raise ContextSummaryError("summary text values must be strings")
    if PRIVATE_CONTENT_PATTERN.search(value):
        raise ContextSummaryError(
            "complete private prompts or responses cannot be persisted"
        )
    sanitized = value
    for pattern in SECRET_PATTERNS:
        sanitized = pattern.sub(REDACTED, sanitized)
    email_pattern, phone_pattern = PII_PATTERNS
    sanitized = email_pattern.sub(REDACTED, sanitized)
    if preserve_coordinates:
        return _REPLY_PHONE_PATTERN.sub(_redact_reply_phone, sanitized)
    return phone_pattern.sub(REDACTED, sanitized)


def summary_from_mapping(value: Mapping[str, Any]) -> ContextSummary:
    """Validate an exact summary schema and return only sanitized values."""
    if not isinstance(value, Mapping) or set(value) != set(REQUIRED_SUMMARY_FIELDS):
        raise ContextSummaryError(
            f"summary fields must be exactly {REQUIRED_SUMMARY_FIELDS}"
        )
    workspace = _safe_id("workspace", value["workspace"])
    task_id = _safe_id("task_id", value["task_id"])
    created_at = _timestamp(value["created_at"])
    objective = _bounded_text("objective", value["objective"])
    if not objective.strip():
        raise ContextSummaryError("objective cannot be empty")
    lists = {field: _text_list(field, value[field]) for field in LIST_FIELDS}
    return ContextSummary(
        workspace=workspace,
        task_id=task_id,
        created_at=created_at,
        objective=objective,
        **lists,
    )


def load_summary(path: str | Path) -> ContextSummary:
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ContextSummaryError("unable to read a valid summary JSON file") from error
    if not isinstance(raw, dict):
        raise ContextSummaryError("summary JSON must be an object")
    return summary_from_mapping(raw)


def save_summary(
    summary: ContextSummary,
    memory_root: str | Path,
) -> Path:
    """Persist and index a prevalidated summary under its isolated workspace."""
    from .local_memory import LocalMemory

    validated = summary_from_mapping(summary.to_dict())
    memory = LocalMemory(memory_root, validated.workspace)
    stamp = validated.created_at.replace(":", "").replace("-", "")
    destination = memory.summary_path(f"{validated.task_id}-{stamp}.json")
    summaries_dir = destination.parent
    summaries_dir.mkdir(parents=True, exist_ok=True)
    temporary = summaries_dir / f".{destination.name}.{uuid4().hex}.tmp"
    existed = destination.exists()
    replaced = False
    try:
        with temporary.open("x", encoding="utf-8", newline="\n") as stream:
            json.dump(
                validated.to_dict(),
                stream,
                ensure_ascii=False,
                indent=2,
                sort_keys=True,
            )
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        try:
            temporary.chmod(0o600)
        except OSError:
            pass
        os.replace(temporary, destination)
        replaced = True
        memory.index_summary(validated, destination)
    except Exception:
        temporary.unlink(missing_ok=True)
        if replaced and not existed:
            destination.unlink(missing_ok=True)
        raise
    return destination


def should_summarize(
    used_tokens: int,
    mode: str,
    config_path: str | Path,
) -> bool:
    """Return whether usage reached the configured mode summary threshold."""
    if type(used_tokens) is not int or used_tokens < 0:
        raise ContextSummaryError("used_tokens must be a non-negative integer")
    if mode not in MODE_VALUES:
        raise ContextSummaryError(f"unknown mode: {mode}")
    policy = AutomaticPolicy.from_file(config_path)
    limits = policy._limits(mode)
    return used_tokens >= limits.max_total_tokens * limits.summary_trigger_ratio


def _safe_id(name: str, value: object) -> str:
    if not isinstance(value, str) or not SAFE_ID_PATTERN.fullmatch(value):
        raise ContextSummaryError(
            f"{name} must be 1-64 safe characters and start with a letter or digit"
        )
    if sanitize_text(value) != value:
        raise ContextSummaryError(f"{name} cannot contain sensitive data")
    return value


def _timestamp(value: object) -> str:
    if not isinstance(value, str) or not value.endswith("Z"):
        raise ContextSummaryError("created_at must be a UTC timestamp ending in Z")
    try:
        parsed = datetime.fromisoformat(value.removesuffix("Z") + "+00:00")
    except ValueError as error:
        raise ContextSummaryError("created_at is not a valid timestamp") from error
    if parsed.tzinfo != timezone.utc:
        raise ContextSummaryError("created_at must use UTC")
    return value


def _bounded_text(name: str, value: object) -> str:
    if not isinstance(value, str):
        raise ContextSummaryError(f"{name} must be a string")
    if len(value) > MAX_TEXT_LENGTH:
        raise ContextSummaryError(f"{name} exceeds {MAX_TEXT_LENGTH} characters")
    return sanitize_text(value)


def _text_list(name: str, value: object) -> tuple[str, ...]:
    if not isinstance(value, list) or len(value) > MAX_LIST_ITEMS:
        raise ContextSummaryError(
            f"{name} must be a list with at most {MAX_LIST_ITEMS} items"
        )
    return tuple(_bounded_text(name, item) for item in value)
