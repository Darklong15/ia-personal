"""Reviewable, bounded edits to existing local source files."""

from __future__ import annotations

from dataclasses import dataclass
import difflib
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile
from threading import RLock
from time import monotonic, time_ns
from uuid import uuid4

from .code_context import (
    CodeContextError, _file_path, _git, _git_repo, _ignored, _linked, _text_is_safe,
)
from .code_test_runner import _root


MAX_FILES = 5
MAX_BYTES = 64 * 1024
MAX_REPLY_BYTES = 2 * 1024 * 1024
_ID = re.compile(r"[0-9a-f]{32}")
_LOCK = RLock()


class CodePatchError(CodeContextError):
    """Fixed public error code, without source or absolute paths."""


def _fail(code="unsafe_code_patch"):
    raise CodePatchError(code)


def _sha(raw):
    return hashlib.sha256(raw).hexdigest()


def _text(raw):
    try:
        text = raw.decode("utf-8")
        if any(ord(c) < 32 and c not in "\n\r\t" for c in text) or not _text_is_safe(text):
            _fail()
        return text
    except UnicodeError:
        _fail()


def _encode(value):
    if type(value) is not str:
        _fail()
    try:
        raw = value.encode("utf-8")
    except UnicodeError:
        _fail()
    if len(raw) > MAX_BYTES:
        _fail("patch_size_limit")
    _text(raw)
    return raw


def _branch(root):
    # Reject subdirectory associations and Git pointer files rather than
    # accidentally treating a checkout on main as a non-Git directory.
    if not _git_repo(root):
        if any(os.path.lexists(parent / ".git") for parent in root.parents):
            _fail("patch_branch_unavailable")
        return None
    head = root / ".git" / "HEAD"
    info = head.lstat()
    if _linked(info) or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        _fail("patch_branch_unavailable")
    ref = _git(root, "symbolic-ref", "--quiet", "HEAD").decode("utf-8").strip()
    if not ref.startswith("refs/heads/"):
        _fail("patch_branch_unavailable")
    branch = ref.removeprefix("refs/heads/")
    if not branch or branch.casefold() == "main":
        _fail("patch_branch_forbidden")
    return branch


def _read(root, relative):
    path, info = _file_path(root, relative)
    if any(part.casefold() in {".ssh", ".aws", ".gnupg", ".codex", ".credentials", ".gitignore",
                               "credentials.json", "secrets.json"} for part in Path(relative).parts):
        _fail()
    # Nested repositories have their own branch and ignore policy.
    if any(os.path.lexists(parent / ".git") for parent in path.parents if parent != root and root in parent.parents):
        _fail()
    if _ignored(root, [relative]):
        _fail()
    with os.fdopen(os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0)
                           | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)), "rb") as stream:
        opened = os.fstat(stream.fileno())
        _, checked = _file_path(root, relative)
        if not os.path.samestat(info, opened) or not os.path.samestat(checked, opened):
            _fail()
        raw = stream.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        _fail("patch_size_limit")
    _text(raw)
    return path, raw, stat.S_IMODE(info.st_mode)


def _diff(relative, before, after):
    lines = difflib.unified_diff(before.splitlines(True), after.splitlines(True),
                                 "a/" + relative, "b/" + relative)
    result = []
    added = removed = 0
    for index, line in enumerate(lines):
        if index >= 2:
            added += line.startswith("+")
            removed += line.startswith("-")
        result.append(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n")
    return "".join(result), added, removed


@dataclass(frozen=True, slots=True)
class PatchFile:
    path: str
    before_sha256: str
    after: bytes
    diff: str
    added: int
    removed: int


@dataclass(frozen=True, slots=True)
class PatchProposal:
    patch_id: str
    root: Path
    branch: str | None
    title: str
    files: tuple[PatchFile, ...]

    def preview(self):
        return self.summary() | {"title": self.title, "diff": "".join(f.diff for f in self.files)}

    def summary(self):
        return {"patch_id": self.patch_id, "files": [f.path for f in self.files],
                "added": sum(f.added for f in self.files), "removed": sum(f.removed for f in self.files)}


def build_patch_proposal(repo_path, edits, *, title="Parche de código"):
    """Only existing regular UTF-8 files; never write during proposal creation."""
    try:
        root = _root(repo_path)
        branch = _branch(root)
        if type(title) is not str or not 1 <= len(title) <= 120 or not title.isprintable() or not _text_is_safe(title):
            _fail()
        if type(edits) is not list or not 1 <= len(edits) <= MAX_FILES:
            _fail("patch_file_limit")
        files = []
        seen = set()
        for edit in edits:
            if type(edit) is not dict or edit.keys() not in (
                {"path", "new_content"}, {"path", "old_text", "new_text"},
            ):
                _fail()
            relative = edit["path"]
            path, before, _ = _read(root, relative)
            canonical = path.resolve().as_posix().casefold()
            if canonical in seen:
                _fail()
            seen.add(canonical)
            if "new_content" in edit:
                after = _encode(edit["new_content"])
            else:
                old, new = _encode(edit["old_text"]), _encode(edit["new_text"])
                first = before.find(old)
                if not old or first < 0 or before.find(old, first + 1) >= 0:
                    _fail("patch_match_not_unique")
                after = before[:first] + new + before[first + len(old):]
                _encode(_text(after))
            if before == after:
                _fail("patch_no_change")
            diff, added, removed = _diff(relative, _text(before), _text(after))
            files.append(PatchFile(relative, _sha(before), after, diff, added, removed))
        return PatchProposal(uuid4().hex, root, branch, title, tuple(files))
    except CodeContextError:
        raise
    except (OSError, UnicodeError, RuntimeError, ValueError):
        raise CodePatchError("unsafe_code_patch") from None


class PendingPatchStore:
    def __init__(self, *, ttl=180, clock=monotonic):
        if not 0 < ttl <= 180:
            raise ValueError("invalid patch TTL")
        self.ttl, self.clock = ttl, clock
        self._pending = {}
        self._lock = RLock()

    def _prune(self):
        now = self.clock()
        for key, (expiry, _, _) in list(self._pending.items()):
            if expiry <= now:
                del self._pending[key]

    def propose(self, proposal, *, scope=None):
        with self._lock:
            self._prune()
            if len(self._pending) >= 16 or proposal.patch_id in self._pending:
                _fail("patch_store_full")
            self._pending[proposal.patch_id] = (self.clock() + self.ttl, proposal, scope)
        return proposal.preview() | {"expires_in": self.ttl}

    def _consume(self, patch_id, scope):
        with self._lock:
            self._prune()
            entry = self._pending.pop(patch_id, None) if type(patch_id) is str else None
            if entry is None or entry[2] != scope:
                _fail("patch_expired_or_used")
            return entry[1]

    def confirm(self, patch_id, *, scope=None):
        return self._consume(patch_id, scope)

    def cancel(self, patch_id, *, scope=None):
        self._consume(patch_id, scope)
        return {"cancelled": True}

    def invalidate(self):
        with self._lock:
            self._pending.clear()


def _directory(path, *, create=False):
    if create:
        path.mkdir(exist_ok=True)
    info = path.lstat()
    if _linked(info) or not stat.S_ISDIR(info.st_mode):
        _fail()
    return path


def _backups(root, *, create=False, backups_dir=None):
    base = root / ".ai-workspace" / "code-patches" / "backups"
    if backups_dir is not None and Path(backups_dir).absolute() != base:
        _fail()
    # Never put private backup data in an unignored Git worktree.
    if _git_repo(root) and (
        ".ai-workspace/" not in _ignored(root, [".ai-workspace/"])
        or _git(root, "ls-files", "--", ".ai-workspace/code-patches", literal=True)
    ):
        _fail("patch_backup_not_ignored")
    for path in (base.parent.parent, base.parent, base):
        _directory(path, create=create)
    return base


def _atomic(path, raw, mode=0o600, *, verify=None):
    fd, name = tempfile.mkstemp(prefix=".patch-", dir=path.parent)
    tmp = Path(name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        tmp.chmod(mode)
        if verify:
            verify()
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _manifest(directory, data):
    _atomic(directory / "manifest.json", json.dumps(data, ensure_ascii=False).encode("utf-8"))


def _private_read(path, limit):
    info = path.lstat()
    if _linked(info) or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        _fail()
    with os.fdopen(os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0)
                           | getattr(os, "O_NOFOLLOW", 0)), "rb") as stream:
        if not os.path.samestat(info, os.fstat(stream.fileno())):
            _fail()
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        _fail()
    return raw


def _replace_checked(root, relative, expected, content, mode, branch):
    path, _, _ = _read(root, relative)

    def verify():
        if _branch(root) != branch or _sha(_read(root, relative)[1]) != expected:
            _fail("patch_conflict")

    _atomic(path, content, mode, verify=verify)


def _transaction(root, changes, branch, directory, manifest, terminal):
    done = []
    try:
        for relative, before, after, mode in changes:
            _replace_checked(root, relative, _sha(before), after, mode, branch)
            done.append((relative, before, after, mode))
        manifest["state"] = terminal
        _manifest(directory, manifest)
    except (OSError, ValueError, RuntimeError):
        rollback_ok = True
        for relative, before, after, mode in reversed(done):
            try:
                _replace_checked(root, relative, _sha(after), before, mode, branch)
            except (OSError, ValueError, RuntimeError):
                rollback_ok = False
        manifest["state"] = ("failed" if terminal == "applied" else "applied") if rollback_ok else "recovery_required"
        _manifest(directory, manifest)
        _fail("patch_write_failed" if rollback_ok else "patch_recovery_required")


def apply_patch_proposal(proposal):
    with _LOCK:
        try:
            root = _root(proposal.root)
            branch = _branch(root)
            if branch != proposal.branch or not _ID.fullmatch(proposal.patch_id):
                _fail("patch_scope_changed")
            if not 1 <= len(proposal.files) <= MAX_FILES:
                _fail("patch_file_limit")
            changes, entries, seen = [], [], set()
            for index, file in enumerate(proposal.files):
                path, before, mode = _read(root, file.path)
                canonical = path.resolve().as_posix().casefold()
                if canonical in seen or type(file.after) is not bytes or len(file.after) > MAX_BYTES:
                    _fail()
                seen.add(canonical)
                _text(file.after)
                if _sha(before) != file.before_sha256:
                    _fail("patch_conflict")
                changes.append((file.path, before, file.after, mode))
                entries.append({"path": file.path, "before": _sha(before), "after": _sha(file.after),
                                "backup": str(index), "mode": mode})
            directory = _backups(root, create=True) / proposal.patch_id
            directory.mkdir(mode=0o700)
            _directory(directory)
            for entry, (_, before, _, _) in zip(entries, changes):
                _atomic(directory / entry["backup"], before)
            manifest = {"patch_id": proposal.patch_id, "branch": branch, "created": time_ns(),
                        "state": "prepared", "files": entries}
            _manifest(directory, manifest)
            _transaction(root, changes, branch, directory, manifest, "applied")
            return proposal.summary() | {"undo_available": True}
        except CodeContextError:
            raise
        except (OSError, ValueError, RuntimeError):
            raise CodePatchError("patch_write_failed") from None


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            _fail()
        result[key] = value
    return result


def undo_last_patch(repo_path, *, patch_id=None, backups_dir=None):
    with _LOCK:
        try:
            root = _root(repo_path)
            branch = _branch(root)
            base = _backups(root, backups_dir=backups_dir)
            if patch_id is not None and (type(patch_id) is not str or not _ID.fullmatch(patch_id)):
                _fail()
            candidates = []
            directories = [base / patch_id] if patch_id else list(base.iterdir())
            for directory in directories:
                if not _ID.fullmatch(directory.name):
                    continue
                _directory(directory)
                data = json.loads(_private_read(directory / "manifest.json", 16384), object_pairs_hook=_unique)
                if data["patch_id"] != directory.name:
                    _fail()
                if data["state"] == "applied":
                    candidates.append((data["created"], directory, data))
            if not candidates:
                _fail("patch_undo_unavailable")
            _, directory, manifest = max(candidates, key=lambda item: item[0])
            if manifest["branch"] != branch or not 1 <= len(manifest["files"]) <= MAX_FILES:
                _fail("patch_scope_changed")
            changes, seen = [], set()
            for index, entry in enumerate(manifest["files"]):
                relative = entry["path"]
                path, current, mode = _read(root, relative)
                canonical = path.resolve().as_posix().casefold()
                if canonical in seen or entry["backup"] != str(index) or _sha(current) != entry["after"]:
                    _fail("patch_conflict")
                seen.add(canonical)
                before = _private_read(directory / str(index), MAX_BYTES)
                if _sha(before) != entry["before"]:
                    _fail("patch_backup_corrupt")
                _text(before)
                changes.append((relative, current, before, mode))
            manifest["state"] = "reverting"
            _manifest(directory, manifest)
            _transaction(root, changes, branch, directory, manifest, "reverted")
            return {"patch_id": directory.name, "files": [item[0] for item in changes],
                    "reverted": True, "undo_available": False}
        except CodeContextError:
            raise
        except (OSError, ValueError, RuntimeError, KeyError, TypeError):
            raise CodePatchError("patch_undo_unavailable") from None


def extract_patch_edits_from_reply(text):
    """Accept exactly one fenced JSON object with a closed patch schema."""
    try:
        if type(text) is not str or len(text.encode("utf-8")) > MAX_REPLY_BYTES:
            return None
        blocks = re.findall(r"(?ms)^`{3}json[ \t]*\r?\n(.*?)^\x60{3}[ \t]*\r?$", text)
        if len(blocks) != 1:
            return None
        value = json.loads(blocks[0], object_pairs_hook=_unique)
        if type(value) is not dict or value.keys() != {"code_patch"}:
            return None
        patch = value["code_patch"]
        if type(patch) is not dict or patch.keys() != {"title", "edits"}:
            return None
        if type(patch["title"]) is not str or not 1 <= len(patch["title"]) <= 120:
            return None
        edits = patch["edits"]
        if type(edits) is not list or not 1 <= len(edits) <= MAX_FILES:
            return None
        for edit in edits:
            if type(edit) is not dict or edit.keys() not in (
                {"path", "new_content"}, {"path", "old_text", "new_text"},
            ) or any(type(value) is not str for value in edit.values()):
                return None
            for field in edit.keys() - {"path"}:
                _encode(edit[field])
        return patch
    except (ValueError, UnicodeError, RecursionError):
        return None
