"""Tests for read-only source context and local repository associations."""

from contextlib import redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from ai_workspace import cli
from ai_workspace.code_context import (
    CodeContextError,
    build_code_context_block,
    get_git_context,
    list_repo_files,
    read_repo_files,
)


class CodeContextTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.repo = self.root / "repo"
        self.repo.mkdir()

    def write(self, relative, text="source fixture"):
        path = self.repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
        return path

    def git(self, *arguments):
        env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
        env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
        result = subprocess.run(
            ["git", *arguments], cwd=self.repo, env=env, capture_output=True,
            shell=False, timeout=5,
        )
        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8", "replace"))

    def init_git(self):
        if not shutil.which("git"):
            self.skipTest("Git unavailable")
        self.git("init", "-q", "--template=", "-b", "feature/context-fixture")
        self.git("config", "user.name", "Fixture")
        self.git("config", "user.email", "fixture@example.invalid")

    def test_non_git_listing_filters_blocked_components_and_limits_results(self):
        for relative in (
            "src/main.py", "README.md", ".env", ".env.local", "src/.ENV.dev", "src/signed.PEM",
            "private.key", "id_rsa.pub", "approval.key", "api.token", ".ai-workspace/private.txt",
            "node_modules/file.js", ".venv/file.py", "dist/file.js", "build/file.js",
            "src/__pycache__/hidden.txt",
        ):
            self.write(relative)
        self.assertEqual(list_repo_files(self.repo), ["README.md", "src/main.py"])
        self.assertEqual(list_repo_files(self.repo, limit=1), ["README.md"])
        self.assertEqual(get_git_context(self.repo), {"branch": None, "status": "", "diff": ""})

    def test_sensitive_traversal_and_windows_aliases_fail_closed(self):
        self.write("src/main.py")
        (self.root / "outside.txt").write_text("outside fixture", encoding="utf-8")
        for relative in (
            ".env", "src/.env.test", "src/key.pem", "private.key", "id_rsa", "approval.key",
            "API.TOKEN", ".ai-workspace/notes.md", ".git/config", "node_modules/file.js",
            "../outside.txt", "src/../../outside.txt", "src/../src/main.py", r"..\outside.txt",
            str(self.root / "outside.txt"), "/etc/passwd", "C:outside.txt", "src/main.py:stream",
            "src/MAIN~1.PY", "src/main.py.", "src//main.py",
        ):
            with self.subTest(relative=relative), self.assertRaisesRegex(CodeContextError, "unsafe_repo_file"):
                read_repo_files(self.repo, ["src/main.py", relative])

    def test_symlinks_and_hard_links_are_blocked(self):
        target = self.root / "outside.txt"
        target.write_text("outside fixture", encoding="utf-8")
        names = []
        try:
            os.link(target, self.repo / "hard.txt")
            names.append("hard.txt")
        except OSError:
            pass
        try:
            (self.repo / "linked.txt").symlink_to(target)
            (self.repo / "linked-dir").symlink_to(self.root, target_is_directory=True)
            names.extend(("linked.txt", "linked-dir/outside.txt"))
        except OSError:
            pass
        if not names:
            self.skipTest("Link creation unavailable in this environment")
        self.assertEqual(list_repo_files(self.repo), [])
        for name in names:
            with self.subTest(name=name), self.assertRaises(CodeContextError):
                read_repo_files(self.repo, [name])

    def test_utf8_prefix_and_context_budget(self):
        self.write("main.py", "ok☃ followed by more text")
        self.assertEqual(read_repo_files(self.repo, ["main.py"], 4), {"main.py": "ok\n[…]"})
        self.assertEqual(read_repo_files(self.repo, ["main.py"], 5), {"main.py": "ok☃\n[…]"})
        self.write("binary.dat").write_bytes(b"abc\0\xff")
        self.write("fixture.py", "password" + " = " + repr("fake-only-value"))
        for name in ("binary.dat", "fixture.py"):
            with self.assertRaises(CodeContextError):
                read_repo_files(self.repo, [name])
        block = build_code_context_block(self.repo, ["main.py"], max_context_bytes=170)
        self.assertIn("Solo lectura", block)
        self.assertLessEqual(len(block.encode("utf-8")), 170)
        with self.assertRaisesRegex(CodeContextError, "too_many_repo_files"):
            build_code_context_block(self.repo, ["main.py"] * 6)

    def test_git_filters_status_and_diff_without_modifying_index(self):
        self.init_git()
        self.write(".gitignore", "ignored/\n*.tmp\n")
        self.write("ignored/internal.txt", "ignored fixture")
        self.write("ignored.tmp")
        self.write(".env", "tracked sensitive fixture")
        self.write("src/main.py", "before = 1\n")
        self.write("src/deleted.py", "value = 3\n")
        self.git("add", ".")
        self.git("commit", "-qm", "fixture")
        self.write(".env", "changed sensitive fixture")
        self.write("src/main.py", "after = 2\n")
        (self.repo / "src" / "deleted.py").unlink()
        self.write("src/added.py", "untracked fixture")
        before = (self.repo / ".git" / "index").read_bytes()

        self.assertEqual(list_repo_files(self.repo), [".gitignore", "src/added.py", "src/main.py"])
        with self.assertRaises(CodeContextError):
            read_repo_files(self.repo, ["ignored/internal.txt"])
        context = get_git_context(self.repo)
        self.assertEqual(context["branch"], "feature/context-fixture")
        self.assertIn(" M src/main.py", context["status"])
        self.assertIn("?? src/added.py", context["status"])
        self.assertIn("+after = 2", context["diff"])
        self.assertIn("-value = 3", context["diff"])
        combined = build_code_context_block(self.repo, ["src/main.py"], include_git=True)
        for marker in (".env", "sensitive fixture", "ignored fixture", str(self.repo)):
            self.assertNotIn(marker, combined)
        self.assertIn("git status --short", combined)
        self.assertIn("+after = 2", combined)
        self.assertLessEqual(len(get_git_context(self.repo, 20)["diff"]), 20)
        self.assertEqual((self.repo / ".git" / "index").read_bytes(), before)

    def test_git_suppresses_credential_patches_and_unsupported_filters(self):
        self.init_git()
        self.write("main.py", "value = 1")
        self.git("add", ".")
        self.git("commit", "-qm", "fixture")
        self.write("main.py", "password" + " = " + repr("fake-only-value"))
        self.assertIn("main.py", get_git_context(self.repo)["status"])
        self.assertEqual(get_git_context(self.repo)["diff"], "")
        self.git("config", "filter.fixture.clean", "fixture-disabled")
        self.assertIsNone(get_git_context(self.repo)["branch"])

    def test_git_metadata_pointer_cannot_escape_associated_directory(self):
        self.write(".git", "gitdir: ../foreign/.git\n")
        self.write("main.py")
        self.assertEqual(get_git_context(self.repo), {"branch": None, "status": "", "diff": ""})
        with self.assertRaisesRegex(CodeContextError, "git_context_unavailable"):
            read_repo_files(self.repo, ["main.py"])

    def test_git_timeout_degrades_and_uses_no_shell(self):
        self.init_git()
        with patch("ai_workspace.code_context.subprocess.run", side_effect=subprocess.TimeoutExpired("git", 3)) as run:
            self.assertEqual(get_git_context(self.repo), {"branch": None, "status": "", "diff": ""})
        self.assertIs(run.call_args.kwargs["shell"], False)
        self.assertLessEqual(run.call_args.kwargs["timeout"], 3)

    def test_cli_keeps_repo_path_only_in_local_metadata(self):
        memory = self.root / ".ai-workspace"
        with patch.object(cli, "DEFAULT_MEMORY_ROOT", memory):
            for args in (
                ["create", "demo", "--repo-path", str(self.repo)],
                ["set-repo", "demo", "--repo-path", str(self.root)],
                ["set-repo", "demo", "--clear"],
            ):
                with redirect_stdout(StringIO()) as output:
                    self.assertEqual(cli.main(["workspaces", *args]), 0)
                self.assertNotIn("repo_path", output.getvalue())
                self.assertNotIn(str(self.root), output.getvalue())
                configured = args[-1] != "--clear"
                project = memory / "workspaces" / "demo"
                metadata = project / "code-repo.json"
                self.assertEqual(metadata.is_file(), configured)
                if configured:
                    saved = json.loads(metadata.read_text(encoding="utf-8"))
                    self.assertEqual(saved["repo_path"], str(Path(args[-1]).resolve()))
                manifest = (project / "workspace.json").read_text(encoding="utf-8")
                self.assertNotIn("repo_path", manifest)
