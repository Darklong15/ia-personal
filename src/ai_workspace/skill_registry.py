"""Portable Agent Skills discovery and validation.

The registry reads skill metadata and instructions, but never executes bundled
scripts. Execution remains the responsibility of an authorized orchestrator.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
import json
from pathlib import Path
import re
from typing import Any, Iterable, Mapping


SKILL_NAME = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
MARKDOWN_LINK = re.compile(r"\[[^\]]+\]\(([^)]+)\)")
REQUIRED_FIELDS = ("name", "description")


class SkillFormatError(ValueError):
    """Raised when a SKILL.md document cannot be parsed safely."""


class SkillRegistryError(ValueError):
    """Raised when registry errors prevent reliable discovery."""

    def __init__(self, issues: Iterable["SkillValidationIssue"]) -> None:
        self.issues = tuple(issues)
        detail = "; ".join(issue.message for issue in self.issues)
        super().__init__(detail or "skill registry validation failed")


@dataclass(frozen=True, slots=True)
class SkillMetadata:
    name: str
    description: str
    path: Path
    license: str | None = None
    compatibility: str | None = None
    allowed_tools: str | None = None
    metadata: Mapping[str, str] | None = None

    def to_dict(self) -> dict[str, Any]:
        result = asdict(self)
        result["path"] = str(self.path)
        return result


@dataclass(frozen=True, slots=True)
class SkillDocument:
    metadata: SkillMetadata
    instructions: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "metadata": self.metadata.to_dict(),
            "instructions": self.instructions,
        }


@dataclass(frozen=True, slots=True)
class SkillValidationIssue:
    path: Path
    message: str
    severity: str = "error"

    def to_dict(self) -> dict[str, str]:
        return {
            "path": str(self.path),
            "message": self.message,
            "severity": self.severity,
        }


class SkillRegistry:
    """Discover compatible skills from one or more ordered roots."""

    def __init__(self, roots: Iterable[str | Path]) -> None:
        self.roots = tuple(Path(root).resolve() for root in roots)
        if not self.roots:
            raise ValueError("at least one skill root is required")

    def validate(self) -> tuple[SkillValidationIssue, ...]:
        _, issues = self._scan()
        return issues

    def catalog(self) -> tuple[SkillMetadata, ...]:
        documents, issues = self._scan()
        errors = tuple(issue for issue in issues if issue.severity == "error")
        if errors:
            raise SkillRegistryError(errors)
        return tuple(document.metadata for document in documents)

    def load(self, name: str) -> SkillDocument:
        documents, issues = self._scan()
        errors = tuple(issue for issue in issues if issue.severity == "error")
        if errors:
            raise SkillRegistryError(errors)
        for document in documents:
            if document.metadata.name == name:
                return document
        raise KeyError(f"unknown skill: {name}")

    def _scan(
        self,
    ) -> tuple[tuple[SkillDocument, ...], tuple[SkillValidationIssue, ...]]:
        documents: list[SkillDocument] = []
        issues: list[SkillValidationIssue] = []
        names: dict[str, Path] = {}

        for root in self.roots:
            if not root.is_dir():
                issues.append(SkillValidationIssue(root, "skill root does not exist"))
                continue
            skill_directories = sorted(
                (path for path in root.iterdir() if path.is_dir()),
                key=lambda path: path.name,
            )
            for skill_directory in skill_directories:
                skill_path = skill_directory / "SKILL.md"
                if not skill_path.is_file():
                    issues.append(
                        SkillValidationIssue(
                            skill_directory,
                            "skill directory is missing SKILL.md",
                        )
                    )
                    continue
                try:
                    document = parse_skill(skill_path)
                except (OSError, UnicodeError, SkillFormatError) as error:
                    issues.append(SkillValidationIssue(skill_path, str(error)))
                    continue

                issues.extend(_validate_document(document, skill_directory))
                previous = names.get(document.metadata.name)
                if previous is not None:
                    issues.append(
                        SkillValidationIssue(
                            skill_path,
                            f"duplicate skill name also declared at {previous}",
                        )
                    )
                else:
                    names[document.metadata.name] = skill_path
                documents.append(document)

        return tuple(documents), tuple(issues)


def parse_skill(path: str | Path) -> SkillDocument:
    skill_path = Path(path).resolve()
    text = skill_path.read_text(encoding="utf-8")
    frontmatter, body = _split_frontmatter(text)
    fields = _parse_frontmatter(frontmatter)
    missing = [field for field in REQUIRED_FIELDS if field not in fields]
    if missing:
        raise SkillFormatError(f"missing required frontmatter fields: {missing}")

    raw_metadata = fields.get("metadata")
    if raw_metadata is not None and not isinstance(raw_metadata, dict):
        raise SkillFormatError("metadata must be a string-to-string mapping")
    metadata = SkillMetadata(
        name=_require_string(fields, "name"),
        description=_require_string(fields, "description"),
        path=skill_path,
        license=_optional_string(fields, "license"),
        compatibility=_optional_string(fields, "compatibility"),
        allowed_tools=_optional_string(fields, "allowed-tools"),
        metadata=raw_metadata,
    )
    return SkillDocument(metadata=metadata, instructions=body)


def _split_frontmatter(text: str) -> tuple[str, str]:
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        raise SkillFormatError("SKILL.md must start with YAML frontmatter")
    try:
        closing = next(
            index for index, line in enumerate(lines[1:], start=1) if line.strip() == "---"
        )
    except StopIteration as error:
        raise SkillFormatError("SKILL.md frontmatter is not closed") from error
    frontmatter = "\n".join(lines[1:closing])
    body = "\n".join(lines[closing + 1 :]).strip()
    return frontmatter, body


def _parse_frontmatter(frontmatter: str) -> dict[str, Any]:
    lines = frontmatter.splitlines()
    fields: dict[str, Any] = {}
    current_mapping: str | None = None
    index = 0
    while index < len(lines):
        raw = lines[index]
        index += 1
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        if raw[:1].isspace():
            if current_mapping != "metadata":
                raise SkillFormatError("nested frontmatter is only supported for metadata")
            key, value = _split_field(raw.strip())
            mapping = fields[current_mapping]
            if key in mapping:
                raise SkillFormatError(f"duplicate metadata key: {key}")
            mapping[key] = _decode_scalar(value)
            continue

        key, value = _split_field(raw)
        if key in fields:
            raise SkillFormatError(f"duplicate frontmatter field: {key}")
        current_mapping = None
        if key == "metadata" and not value:
            fields[key] = {}
            current_mapping = key
            continue
        if value in {"|", "|-", "|+", ">", ">-", ">+"}:
            block: list[str] = []
            while index < len(lines) and (
                not lines[index].strip() or lines[index][:1].isspace()
            ):
                block.append(lines[index].lstrip())
                index += 1
            fields[key] = (
                "\n".join(block).strip()
                if value.startswith("|")
                else " ".join(line.strip() for line in block).strip()
            )
            continue
        fields[key] = _decode_scalar(value)
    return fields


def _split_field(line: str) -> tuple[str, str]:
    key, separator, value = line.partition(":")
    if not separator or not key.strip():
        raise SkillFormatError(f"invalid frontmatter line: {line!r}")
    return key.strip(), value.strip()


def _decode_scalar(value: str) -> str:
    if not value:
        return ""
    if value.startswith("'") or value.endswith("'"):
        if not (value.startswith("'") and value.endswith("'")):
            raise SkillFormatError("unbalanced single-quoted frontmatter value")
        return value[1:-1].replace("''", "'")
    if value.startswith('"') or value.endswith('"'):
        if not (value.startswith('"') and value.endswith('"')):
            raise SkillFormatError("unbalanced double-quoted frontmatter value")
        try:
            decoded = json.loads(value)
        except json.JSONDecodeError as error:
            raise SkillFormatError("invalid double-quoted frontmatter value") from error
        if not isinstance(decoded, str):
            raise SkillFormatError("frontmatter scalar must be a string")
        return decoded
    return value


def _require_string(fields: Mapping[str, Any], key: str) -> str:
    value = fields[key]
    if not isinstance(value, str):
        raise SkillFormatError(f"{key} must be a string")
    return value


def _optional_string(fields: Mapping[str, Any], key: str) -> str | None:
    value = fields.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise SkillFormatError(f"{key} must be a string")
    return value


def _validate_document(
    document: SkillDocument, skill_directory: Path
) -> list[SkillValidationIssue]:
    issues: list[SkillValidationIssue] = []
    metadata = document.metadata
    if not SKILL_NAME.fullmatch(metadata.name) or len(metadata.name) > 64:
        issues.append(
            SkillValidationIssue(
                metadata.path,
                "name must use 1-64 lowercase letters, digits, and single hyphens",
            )
        )
    if metadata.name != skill_directory.name:
        issues.append(
            SkillValidationIssue(
                metadata.path,
                f"name must match parent directory {skill_directory.name!r}",
            )
        )
    if not 10 <= len(metadata.description) <= 1024:
        issues.append(
            SkillValidationIssue(
                metadata.path,
                "description must contain 10-1024 characters",
            )
        )
    if metadata.compatibility and len(metadata.compatibility) > 500:
        issues.append(
            SkillValidationIssue(metadata.path, "compatibility exceeds 500 characters")
        )
    if metadata.metadata and any(
        not isinstance(key, str) or not isinstance(value, str)
        for key, value in metadata.metadata.items()
    ):
        issues.append(
            SkillValidationIssue(metadata.path, "metadata keys and values must be strings")
        )
    if not document.instructions:
        issues.append(SkillValidationIssue(metadata.path, "skill instructions are empty"))
    if len(document.instructions.splitlines()) > 500:
        issues.append(
            SkillValidationIssue(
                metadata.path,
                "SKILL.md exceeds the recommended 500 instruction lines",
                severity="warning",
            )
        )
    issues.extend(_validate_links(document, skill_directory))
    return issues


def _validate_links(
    document: SkillDocument, skill_directory: Path
) -> list[SkillValidationIssue]:
    issues: list[SkillValidationIssue] = []
    root = skill_directory.resolve()
    for raw_target in MARKDOWN_LINK.findall(document.instructions):
        target = raw_target.strip().strip("<>").split("#", maxsplit=1)[0]
        if not target or "://" in target or target.startswith(("#", "mailto:")):
            continue
        resolved = (root / target).resolve()
        if not resolved.is_relative_to(root):
            issues.append(
                SkillValidationIssue(
                    document.metadata.path,
                    f"relative link escapes the skill directory: {raw_target}",
                )
            )
        elif not resolved.exists():
            issues.append(
                SkillValidationIssue(
                    document.metadata.path,
                    f"referenced resource does not exist: {raw_target}",
                )
            )
    return issues
