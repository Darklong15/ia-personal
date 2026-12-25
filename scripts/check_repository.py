"""Fast, dependency-free repository policy checks for local use and CI."""

from __future__ import annotations

from fnmatch import fnmatchcase
from pathlib import Path
import re
import subprocess
import sys
import tomllib


ROOT = Path(__file__).resolve().parents[1]
REQUIRED_PATHS = (
    ".agents/skills/automatic-mode/SKILL.md",
    ".agents/skills/repository-development/SKILL.md",
    ".github/CODEOWNERS",
    ".github/PULL_REQUEST_TEMPLATE.md",
    ".github/workflows/branch-policy.yml",
    ".github/workflows/ci.yml",
    "CHANGELOG.md",
    "CONTRIBUTING.md",
    "SECURITY.md",
    "config/automatic.toml",
    "config/chatgpt.toml",
    "config/gemini_cli.toml",
    "config/local_execution.toml",
    "config/local_llm.toml",
    "config/providers.toml",
    "docs/approval-records.md",
    "docs/chatgpt-execution.md",
    "docs/execution-audit.md",
    "docs/gemini-cli-execution.md",
    "docs/local-execution.md",
    "docs/local-llm-execution.md",
    "docs/operations.md",
    "docs/provider-adapters.md",
)
TEXT_SUFFIXES = {
    ".css",
    ".html",
    ".js",
    ".md",
    ".py",
    ".svg",
    ".toml",
    ".txt",
    ".yaml",
    ".yml",
}
TEXT_NAMES = {".editorconfig", ".gitignore"}
SECRET_PATTERNS = {
    "GitHub personal token": re.compile(r"ghp_[A-Za-z0-9]{20,}"),
    "GitHub fine-grained token": re.compile(r"github_pat_[A-Za-z0-9_]{40,}"),
    "Google API key": re.compile(r"AIza[0-9A-Za-z_-]{25,}"),
    "private key": re.compile(
        r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"
    ),
    "assigned credential": re.compile(
        r"(?i)(?:api[_-]?key|token|password)\s*[:=]\s*[\"'][^\"'\s]{8,}[\"']"
    ),
}


def tracked_files() -> list[Path]:
    result = subprocess.run(
        ["git", "ls-files", "-z"],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
    return [ROOT / item for item in result.stdout.split("\0") if item]


def main() -> int:
    errors: list[str] = []
    for relative_path in REQUIRED_PATHS:
        if not (ROOT / relative_path).is_file():
            errors.append(f"missing required file: {relative_path}")

    config_path = ROOT / "config" / "automatic.toml"
    if config_path.is_file():
        with config_path.open("rb") as stream:
            config = tomllib.load(stream)
        patterns = config["workspace"]["allowed_branch_patterns"]
        if "develob" not in patterns:
            errors.append("develob must be an allowed branch")
        if any(fnmatchcase("main", pattern) for pattern in patterns):
            errors.append("main cannot match an allowed branch pattern")
        if "main" not in config["workspace"]["protected_branches"]:
            errors.append("main must remain protected")

    checked = 0
    for path in tracked_files():
        if path.suffix.lower() not in TEXT_SUFFIXES and path.name not in TEXT_NAMES:
            continue
        checked += 1
        relative = path.relative_to(ROOT).as_posix()
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            errors.append(f"not valid UTF-8: {relative}")
            continue
        if text and not text.endswith("\n"):
            errors.append(f"missing final newline: {relative}")
        for line_number, line in enumerate(text.splitlines(), start=1):
            if line != line.rstrip(" \t"):
                errors.append(f"trailing whitespace: {relative}:{line_number}")
        for name, pattern in SECRET_PATTERNS.items():
            if pattern.search(text):
                errors.append(f"possible {name}: {relative}")

    if errors:
        print("Repository checks failed:", file=sys.stderr)
        for error in errors:
            print(f"- {error}", file=sys.stderr)
        return 1
    print(f"Repository checks passed ({checked} text files).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
