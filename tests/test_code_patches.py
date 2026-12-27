from pathlib import Path
import json
import os
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from ai_workspace.code_context import CodeContextError
from ai_workspace.code_patches import (
    MAX_BYTES, PendingPatchStore, apply_patch_proposal, build_patch_proposal,
    extract_patch_edits_from_reply, undo_last_patch,
)


class CodePatchTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.file = self.root / "example.py"
        self.original = b"one\r\ntwo\r\n"
        self.file.write_bytes(self.original)

    def proposal(self, **edit):
        return build_patch_proposal(self.root, [{"path": "example.py", **edit}])

    def test_diff_and_unique_match(self):
        proposal = self.proposal(old_text="two", new_text="three")
        preview = proposal.preview()
        self.assertIn("-two", preview["diff"])
        self.assertIn("+three", preview["diff"])
        self.assertEqual((preview["added"], preview["removed"]), (1, 1))
        self.assertEqual(self.file.read_bytes(), self.original)
        for old in ("missing", "o", ""):
            with self.assertRaises(CodeContextError):
                self.proposal(old_text=old, new_text="x")

    def test_unsafe_paths_and_limits(self):
        for name in (".env", ".git/config", "../example.py", ".venv/a", "secret.pem"):
            with self.assertRaises(CodeContextError):
                build_patch_proposal(self.root, [{"path": name, "new_content": "x"}])
        with self.assertRaises(CodeContextError):
            self.proposal(new_content="x" * (MAX_BYTES + 1))
        with self.assertRaises(CodeContextError):
            build_patch_proposal(self.root, [{"path": "example.py", "new_content": "x"}] * 6)
        with self.assertRaises(CodeContextError):
            self.proposal(new_content="\ud800")

    def test_links_blocked(self):
        canonical_file = self.file.resolve(strict=True)
        hard = self.root / "hard.py"
        try:
            os.link(self.file, hard)
        except OSError:
            # Sandboxed Windows can prohibit even local hardlink creation.
            # Exercise the original validator using a synthetic lstat result.
            lstat = Path.lstat
            def fake_lstat(path):
                info = lstat(path)
                if path == canonical_file:
                    return SimpleNamespace(st_mode=info.st_mode, st_nlink=2, st_file_attributes=0)
                return info
            with patch.object(Path, "lstat", fake_lstat):
                with self.assertRaises(CodeContextError):
                    self.proposal(new_content="x")
        else:
            with self.assertRaises(CodeContextError):
                self.proposal(new_content="x")
            hard.unlink()
        link = self.root / "link.py"
        try:
            link.symlink_to(self.file)
        except OSError:
            # Simulate the same lstat guard when the host disallows symlinks.
            lstat = Path.lstat
            def fake_lstat(path):
                info = lstat(path)
                if path == canonical_file:
                    return SimpleNamespace(st_mode=0o120777, st_nlink=1, st_file_attributes=0)
                return info
            with patch.object(Path, "lstat", fake_lstat):
                with self.assertRaises(CodeContextError):
                    self.proposal(new_content="x")
            return
        with self.assertRaises(CodeContextError):
            build_patch_proposal(self.root, [{"path": "link.py", "new_content": "x"}])

    def init_git(self, branch):
        env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
        result = subprocess.run(
            ["git", "init", "--quiet", "--template=", "-b", branch],
            cwd=self.root, env=env, capture_output=True, timeout=5,
        )
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))

    @unittest.skipUnless(shutil.which("git"), "Git unavailable")
    def test_main_and_unconfirmed_branch(self):
        self.init_git("main")
        with self.assertRaises(CodeContextError):
            self.proposal(new_content="x")
        (self.root / ".git" / "HEAD").write_text("invalid", encoding="utf-8")
        with self.assertRaises(CodeContextError):
            self.proposal(new_content="x")

    @unittest.skipUnless(shutil.which("git"), "Git unavailable")
    def test_git_backup_ignored_and_branch_rechecked(self):
        self.init_git("develob")
        proposal = self.proposal(new_content="changed")
        with self.assertRaises(CodeContextError):
            apply_patch_proposal(proposal)
        (self.root / ".gitignore").write_text(".ai-workspace/\n", encoding="utf-8")
        (self.root / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
        with self.assertRaises(CodeContextError):
            apply_patch_proposal(proposal)
        (self.root / ".git" / "HEAD").write_text("ref: refs/heads/develob\n", encoding="utf-8")
        self.assertTrue(apply_patch_proposal(proposal)["undo_available"])
        self.assertTrue(undo_last_patch(self.root)["reverted"])

    def test_optimistic_lock_preflight_all_files(self):
        second = self.root / "second.py"
        second.write_bytes(b"old")
        proposal = build_patch_proposal(self.root, [
            {"path": "example.py", "new_content": "new"},
            {"path": "second.py", "new_content": "new"},
        ])
        second.write_bytes(b"external")
        with self.assertRaises(CodeContextError):
            apply_patch_proposal(proposal)
        self.assertEqual(self.file.read_bytes(), self.original)
        self.assertEqual(second.read_bytes(), b"external")
        self.assertFalse((self.root / ".ai-workspace").exists())

    def test_backup_atomic_undo_and_replay(self):
        proposal = self.proposal(old_text="two", new_text="three")
        with patch("ai_workspace.code_patches.os.replace", wraps=os.replace) as atomic:
            result = apply_patch_proposal(proposal)
        self.assertTrue(atomic.called)
        self.assertTrue(result["undo_available"])
        directory = self.root / ".ai-workspace/code-patches/backups" / proposal.patch_id
        self.assertEqual((directory / "0").read_bytes(), self.original)
        manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["state"], "applied")
        modified = self.file.read_bytes()
        self.file.write_bytes(b"external")
        with self.assertRaises(CodeContextError):
            undo_last_patch(self.root)
        self.assertEqual(self.file.read_bytes(), b"external")
        self.file.write_bytes(modified)
        self.assertTrue(undo_last_patch(self.root, patch_id=proposal.patch_id)["reverted"])
        self.assertEqual(self.file.read_bytes(), self.original)
        with self.assertRaises(CodeContextError):
            undo_last_patch(self.root, patch_id=proposal.patch_id)
        with self.assertRaises(CodeContextError):
            apply_patch_proposal(proposal)

    def test_store_expiry_cancel_scope_and_replay(self):
        now = [0]
        store = PendingPatchStore(clock=lambda: now[0])
        first = self.proposal(new_content="changed")
        store.propose(first, scope="a")
        self.assertEqual(store.confirm(first.patch_id, scope="a"), first)
        with self.assertRaises(CodeContextError):
            store.confirm(first.patch_id, scope="a")
        second = self.proposal(new_content="changed")
        store.propose(second)
        store.cancel(second.patch_id)
        with self.assertRaises(CodeContextError):
            store.confirm(second.patch_id)
        third = self.proposal(new_content="changed")
        store.propose(third)
        now[0] = 180
        with self.assertRaises(CodeContextError):
            store.confirm(third.patch_id)
        fourth = self.proposal(new_content="changed")
        store.propose(fourth, scope="a")
        with self.assertRaises(CodeContextError):
            store.confirm(fourth.patch_id, scope="b")
        fifth = self.proposal(new_content="changed")
        store.propose(fifth)
        store.invalidate()
        with self.assertRaises(CodeContextError):
            store.confirm(fifth.patch_id)

    def test_structured_reply(self):
        data = {"code_patch": {"title": "Edit", "edits": [{"path": "example.py", "new_content": "changed"}]}}
        fence = chr(96) * 3
        reply = fence + "json\n" + json.dumps(data) + "\n" + fence
        self.assertEqual(extract_patch_edits_from_reply(reply), data["code_patch"])
        self.assertIsNone(extract_patch_edits_from_reply(reply + "\n" + reply))
        self.assertIsNone(extract_patch_edits_from_reply(json.dumps(data)))
        self.assertIsNone(extract_patch_edits_from_reply(fence + 'json\n{"code_patch":{},"code_patch":{}}\n' + fence))
