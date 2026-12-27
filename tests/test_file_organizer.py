from __future__ import annotations

import contextlib
from dataclasses import replace
import errno
import hashlib
import io
import json
import os
import subprocess
from datetime import datetime
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from ai_workspace import (
    FileOrganizerError,
    LocalLlmConfig, LocalLlmLimits, LocalLlmHttpResponse,
    LocalLlmExecutionError, LocalLlmTransportError,
    advise_project,
    audit_directory,
    detect_directory_profile,
    format_audit_report,
    apply_organization_plan,
    plan_organization,
    review_plan_interactively,
    undo_organization_batch,
)
from ai_workspace.cli import main
from ai_workspace.file_organizer import DEFAULT_ORGANIZE_CONFIG, _write_manifest


class FakeLocalLlmTransport:
    def __init__(self, content=None, error=None):
        self.content = content
        self.error = error
        self.requests = []

    def send(self, request, **kwargs):
        self.requests.append(request)
        if self.error:
            raise self.error
        return LocalLlmHttpResponse(200, {}, json.dumps({
            "choices": [{"message": {"content": self.content}}],
        }).encode("utf-8"))

    @classmethod
    def assignments(cls, *assignments, fenced=False):
        content = json.dumps({"assignments": [
            {"source": source, "folder": folder, "reason": "test"} for source, folder in assignments
        ]})
        return cls("```json\n" + content + "\n```" if fenced else content)


class FileOrganizerTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.source = self.root / "inbox"
        self.target = self.root / "output"
        self.manifests = self.root / ".ai-workspace" / "organize" / "manifests"
        self.source.mkdir()
        self.target.mkdir()

    def write_file(self, path, contents=b"example"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(contents)
        return path

    def plan(self, config=DEFAULT_ORGANIZE_CONFIG):
        return plan_organization(self.source, self.target, config)

    def cli(self, *arguments, include_paths=True):
        command = ["organize", "--json", "--manifests-dir", str(self.manifests)]
        if include_paths:
            command.extend(["--source", str(self.source), "--target", str(self.target)])
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = main([*command, *arguments])
        return code, json.loads(output.getvalue())

    def test_preview_only_reads_direct_visible_regular_files(self):
        original = self.write_file(self.source / "Report.PDF", b"document")
        for name in (".hidden", "a.CRDOWNLOAD", "b.part", "c.tmp", "desktop.ini", ".DS_Store"):
            self.write_file(self.source / name)
        self.write_file(self.source / "nested" / "other.pdf")
        plan = self.plan()
        self.assertEqual(plan, self.plan())
        self.assertEqual(1, len(plan.operations))
        self.assertEqual(str(original), plan.operations[0].source)
        self.assertEqual(hashlib.sha256(b"document").hexdigest(), plan.operations[0].sha256)
        self.assertEqual(len(b"document"), plan.operations[0].size_bytes)
        self.assertEqual(plan.to_dict(), json.loads(plan.to_json()))
        self.assertIn("report.pdf", plan.to_table())
        self.assertEqual([], list(self.target.iterdir()))
        self.assertFalse(self.manifests.exists())
        self.assertEqual(b"document", original.read_bytes())

    def test_categories_and_safe_name_normalization(self):
        inputs = {
            "Resumen  Café!!.PDF": ("documents", "resumen_cafe.pdf"),
            "Datos.CSV": ("spreadsheets", "datos.csv"),
            "Slides.pptx": ("presentations", "slides.pptx"),
            "Picture.PNG": ("images", "picture.png"),
            "Bundle.zip": ("archives", "bundle.zip"),
            "Music.mp3": ("media", "music.mp3"),
            "Source.py": ("code", "source.py"),
            "Unknown.raw": ("other", "unknown.raw"),
        }
        for name in inputs:
            self.write_file(self.source / name)
        for operation in self.plan().operations:
            group, name = inputs[Path(operation.source).name]
            self.assertEqual(group, operation.category)
            self.assertEqual(self.target / group / name, Path(operation.destination))

    def test_config_keywords_take_priority_and_limit_batch(self):
        config = self.root / "custom.toml"
        config.write_text(
            'version = "1.0"\nmax_files_per_batch = 1\n'
            'quarantine_folder = "duplicates"\nnormalize_filenames = false\n'
            '[categories.documents]\nextensions = [".txt"]\n'
            '[categories.code]\nkeywords = ["script"]\n',
            encoding="utf-8",
        )
        self.write_file(self.source / "A Script.TXT")
        self.write_file(self.source / "B.TXT")
        operation, = self.plan(config).operations
        self.assertEqual(self.target / "code" / "A Script.TXT", Path(operation.destination))

    def test_existing_and_planned_collisions_and_duplicates(self):
        existing = self.write_file(self.target / "documents" / "report.pdf", b"original")
        self.write_file(self.target / "quarantine" / "report.pdf", b"already quarantined")
        self.write_file(self.source / "Report!.pdf", b"original")
        self.write_file(self.source / "Report+.pdf", b"different")
        self.write_file(self.source / "Report=.pdf", b"different")

        plan = self.plan()
        self.assertEqual(
            [
                ("quarantine", "quarantine/report_2.pdf"),
                ("move", "documents/report_2.pdf"),
                ("quarantine", "quarantine/report_3.pdf"),
            ],
            [
                (op.action, Path(op.destination).relative_to(self.target).as_posix())
                for op in plan.operations
            ],
        )
        result = apply_organization_plan(plan, self.manifests)
        self.assertEqual("applied", result["status"])
        self.assertEqual(b"original", existing.read_bytes())
        self.assertEqual(b"original", (self.target / "quarantine" / "report_2.pdf").read_bytes())
        self.assertEqual(b"different", (self.target / "quarantine" / "report_3.pdf").read_bytes())

    def test_paths_fail_closed(self):
        for folder in (".git", ".venv", ".ai-workspace"):
            protected = self.root / folder
            protected.mkdir(exist_ok=True)
            for source, target in ((protected, self.target), (self.source, protected)):
                with self.subTest(source=source, target=target), self.assertRaises(FileOrganizerError):
                    plan_organization(source, target)
        for bad in (self.root / "missing", self.source / ".." / "inbox", Path(self.root.anchor)):
            with self.subTest(path=bad), self.assertRaises(FileOrganizerError):
                plan_organization(bad, self.target)

    def test_symlinks_in_source_target_and_category_are_rejected(self):
        item = self.write_file(self.source / "file.txt")
        linked = self.root / "linked"
        try:
            linked.symlink_to(self.source, target_is_directory=True)
        except (NotImplementedError, OSError):
            self.skipTest("symlink creation is unavailable in this environment")
        with self.assertRaises(FileOrganizerError):
            plan_organization(linked, self.target)
        with self.assertRaises(FileOrganizerError):
            plan_organization(self.source, linked)
        through_link = self.source / "through-link.txt"
        through_link.symlink_to(item)
        with self.assertRaises(FileOrganizerError):
            self.plan()
        through_link.unlink()
        (self.target / "documents").symlink_to(self.root, target_is_directory=True)
        with self.assertRaises(FileOrganizerError):
            self.plan()

    def test_apply_rechecks_digest_and_never_overwrites_late_collision(self):
        original = self.write_file(self.source / "file.txt")
        plan = self.plan()
        proposed = Path(plan.operations[0].destination)
        original.write_bytes(b"changed")
        with self.assertRaises(FileOrganizerError):
            apply_organization_plan(plan, self.manifests)
        original.write_bytes(b"example")
        self.write_file(proposed, b"occupied")
        with self.assertRaises(FileOrganizerError):
            apply_organization_plan(plan, self.manifests)
        self.assertEqual(b"example", original.read_bytes())
        self.assertEqual(b"occupied", proposed.read_bytes())

    def test_apply_rejects_plan_with_destination_outside_target(self):
        original = self.write_file(self.source / "file.txt")
        plan = self.plan()
        operation = replace(plan.operations[0], destination=str(self.root / "outside.txt"))
        with self.assertRaises(FileOrganizerError):
            apply_organization_plan(replace(plan, operations=(operation,)), self.manifests)
        self.assertEqual(b"example", original.read_bytes())
        self.assertFalse((self.root / "outside.txt").exists())

    def test_apply_and_undo_restore_exact_bytes_and_record_state(self):
        originals = {
            self.write_file(self.source / "A.pdf", b"document"): b"document",
            self.write_file(self.source / "B.JPG", b"image"): b"image",
        }
        plan = self.plan()
        applied = apply_organization_plan(plan, self.manifests)
        path = self.manifests / f"{applied['batch_id']}.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual("1.0", data["schema_version"])
        self.assertEqual(plan.to_dict()["operations"], data["operations"])
        for original in originals:
            self.assertFalse(original.exists())
        result = undo_organization_batch(self.manifests)
        self.assertEqual("undone", result["status"])
        for operation in plan.operations:
            original = Path(operation.source)
            self.assertEqual(originals[original], original.read_bytes())
            self.assertEqual(operation.sha256, hashlib.sha256(original.read_bytes()).hexdigest())
            self.assertFalse(Path(operation.destination).exists())
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(result["undone_at"], data["undone_at"])
        repeated = undo_organization_batch(self.manifests, applied["batch_id"])
        self.assertEqual("already_undone", repeated["status"])
        self.assertEqual([], repeated["restored"])

    def test_partial_undo_skips_modified_missing_and_occupied_then_can_retry(self):
        names = ("changed.txt", "occupied.txt", "missing.txt", "safe.txt")
        for name in names:
            self.write_file(self.source / name, name.encode())
        plan = self.plan()
        applied = apply_organization_plan(plan, self.manifests)
        operations = {Path(op.source).name: op for op in plan.operations}
        modified = Path(operations["changed.txt"].destination)
        missing = Path(operations["missing.txt"].destination)
        modified.write_bytes(b"modified")
        missing.rename(self.root / "relocated.txt")
        occupied = self.write_file(self.source / "occupied.txt", b"new")
        code, partial = self.cli("--undo", include_paths=False)
        self.assertEqual(1, code)
        self.assertEqual("undo_partial", partial["status"])
        self.assertEqual({"changed.txt", "occupied.txt", "missing.txt"}, {
            Path(op["source"]).name for op in partial["skipped"]
        })
        self.assertEqual(b"modified", modified.read_bytes())
        self.assertEqual(b"new", occupied.read_bytes())
        self.assertEqual(b"safe.txt", (self.source / "safe.txt").read_bytes())
        modified.write_bytes(b"changed.txt")
        (self.root / "relocated.txt").rename(missing)
        occupied.rename(self.root / "new.txt")
        result = undo_organization_batch(self.manifests, applied["batch_id"])
        self.assertEqual("undone", result["status"])
        self.assertEqual(3, len(result["restored"]))
        self.assertEqual(b"new", (self.root / "new.txt").read_bytes())

    def test_undo_recovers_move_completed_before_manifest_update(self):
        original = self.write_file(self.source / "file.txt")
        plan = self.plan()

        def interrupt_after_move(path, data):
            if data["operations"]:
                raise OSError("simulated interrupted manifest update")
            _write_manifest(path, data)

        with patch("ai_workspace.file_organizer._write_manifest", side_effect=interrupt_after_move):
            with self.assertRaises(FileOrganizerError):
                apply_organization_plan(plan, self.manifests)
        self.assertFalse(original.exists())
        self.assertEqual("undone", undo_organization_batch(self.manifests)["status"])
        self.assertEqual(b"example", original.read_bytes())

    def test_copy_fallback_verifies_the_bytes_before_removing_source(self):
        original = self.write_file(self.source / "file.txt")
        plan = self.plan()
        with patch("shutil.os.rename", side_effect=OSError(errno.EXDEV, "cross-device move")):
            applied = apply_organization_plan(plan, self.manifests)
        self.assertEqual("applied", applied["status"])
        self.assertFalse(original.exists())
        self.assertEqual(b"example", Path(plan.operations[0].destination).read_bytes())

    def test_failed_copy_preserves_source_and_batch_can_be_closed(self):
        original = self.write_file(self.source / "file.txt")
        plan = self.plan()

        def incomplete_copy(original_stream, destination_stream):
            destination_stream.write(original_stream.read(1))

        with (
            patch("shutil.os.rename", side_effect=OSError(errno.EXDEV, "cross-device move")),
            patch("shutil.copyfileobj", side_effect=incomplete_copy),
        ):
            applied = apply_organization_plan(plan, self.manifests)
        self.assertEqual("apply_partial", applied["status"])
        self.assertEqual(b"example", original.read_bytes())
        self.assertFalse(Path(plan.operations[0].destination).exists())
        self.assertEqual("undone", undo_organization_batch(self.manifests)["status"])

    def test_undo_selects_latest_active_manifest(self):
        first = self.write_file(self.source / "first.txt")
        first_batch = apply_organization_plan(self.plan(), self.manifests)
        last = self.write_file(self.source / "last.txt")
        last_batch = apply_organization_plan(self.plan(), self.manifests)
        result = undo_organization_batch(self.manifests)
        self.assertEqual(last_batch["batch_id"], result["batch_id"])
        self.assertTrue(last.exists())
        self.assertFalse(first.exists())
        result = undo_organization_batch(self.manifests)
        self.assertEqual(first_batch["batch_id"], result["batch_id"])
        self.assertTrue(first.exists())

    def test_interactive_approval_and_fail_closed_cancellation(self):
        self.write_file(self.source / "first.txt")
        self.write_file(self.source / "second.txt")
        plan = self.plan()
        for answers, count in (
            (["A"], 2), (["R", "S", "O"], 1), (["R", "O", "O"], 0),
            (["C"], None), ([""], None), (["invalid"], None),
            (["R", "S", "C"], None), (["R", "S", ""], None),
        ):
            with self.subTest(answers=answers):
                output = io.StringIO()
                responses = iter(answers)
                selected = review_plan_interactively(plan, lambda _: next(responses), output)
                self.assertIn("[A]probar todo", output.getvalue())
                if count is None:
                    self.assertIsNone(selected)
                else:
                    self.assertEqual(count, len(selected.operations))
        for error in (EOFError, KeyboardInterrupt):
            with patch("builtins.input", side_effect=["R", "S", error]):
                with contextlib.redirect_stderr(io.StringIO()):
                    code, cancelled = self.cli("--interactive")
            self.assertEqual(1, code)
            self.assertEqual("cancelled", cancelled["status"])
        self.assertEqual(2, len(list(self.source.iterdir())))
        self.assertEqual([], list(self.target.iterdir()))
        self.assertFalse(self.manifests.exists())

    def test_cli_preview_apply_and_undo(self):
        original = self.write_file(self.source / "File.pdf", b"report")
        for flags in ((), ("--dry-run",)):
            code, preview = self.cli(*flags)
            self.assertEqual(0, code)
            self.assertEqual("preview", preview["status"])
            self.assertEqual(1, len(preview["operations"]))
            self.assertTrue(original.exists())
            self.assertEqual([], list(self.target.iterdir()))
            self.assertFalse(self.manifests.exists())
        code, applied = self.cli("--apply")
        self.assertEqual(0, code)
        self.assertFalse(original.exists())
        code, undone = self.cli("--undo", "--batch-id", applied["batch_id"], include_paths=False)
        self.assertEqual(0, code)
        self.assertEqual("undone", undone["status"])
        self.assertEqual(b"report", original.read_bytes())

    def test_cli_applies_only_individually_approved_operations(self):
        first = self.write_file(self.source / "first.txt")
        second = self.write_file(self.source / "second.txt")
        output = io.StringIO()
        with patch("builtins.input", side_effect=["R", "S", "O"]):
            with contextlib.redirect_stderr(output):
                code, applied = self.cli("--interactive")
        self.assertEqual(0, code)
        self.assertEqual(1, len(applied["operations"]))
        self.assertIn("[S]í / [O]mitir / [C]ancelar", output.getvalue())
        self.assertFalse(first.exists())
        self.assertTrue(second.exists())

    def test_new_categories_and_sensitive_files_never_hashed_or_moved(self):
        categories = {"setup.MSI": "installers", "backup.sqlite3": "databases", "voice.OGG": "media"}
        for name in categories:
            self.write_file(self.source / name, name.encode())
        names = ("identity.PEM", "recovery_codes.txt", "id_ed25519.pub", "wallet.json")
        for name in names:
            self.write_file(self.source / name)
        from ai_workspace.file_organizer import _fingerprint
        with patch("ai_workspace.file_organizer._fingerprint", wraps=_fingerprint) as fingerprint:
            plan = self.plan()
            self.assertEqual(set(names), set(plan.skipped_sensitive))
            self.assertEqual(categories, {Path(op.source).name: op.category for op in plan.operations})
            self.assertEqual(set(categories), {call.args[0].name for call in fingerprint.call_args_list})
        self.assertIn("Sensible omitido", plan.to_table())
        code, applied = self.cli("--apply")
        self.assertEqual(0, code)
        self.assertEqual(set(names), set(applied["skipped_sensitive"]))
        self.assertTrue(all((self.source / name).exists() for name in names))

    def test_detect_profiles_and_project_override(self):
        self.write_file(self.source / "readme.txt")
        self.assertEqual("inbox", detect_directory_profile(self.source).profile)
        for name in ("one.jpg", "two.mp4", "three.png"):
            self.write_file(self.source / name)
        self.assertEqual("media", detect_directory_profile(self.source).profile)
        (self.source / "nested" / ".git").mkdir(parents=True)
        detected = detect_directory_profile(self.source)
        self.assertEqual(("workspace", 1), (detected.profile, detected.git_repos_count))
        self.write_file(self.source / "package.json", b"{}")
        self.write_file(self.source / "main.js")
        detected = detect_directory_profile(self.source)
        self.assertEqual(("project", "node-web"), (detected.profile, detected.detected_stack))
        plan = self.plan()
        self.assertEqual((), plan.operations)
        self.assertIn("--audit", plan.to_table())
        code, applied = self.cli("--apply")
        self.assertEqual((0, "empty"), (code, applied["status"]))
        self.assertFalse(self.manifests.exists())
        self.assertTrue((self.source / "main.js").exists())
        self.assertTrue(plan_organization(self.source, self.target, profile="inbox").operations)
        self.assertTrue((self.source / "nested" / ".git").is_dir())

    def test_media_dates_screenshots_quarantine_and_undo_cli(self):
        date = datetime(2024, 3, 15, 12).timestamp()
        originals = {}
        for name in ("Photo!.JPG", "Photo+.JPG", "Captura 01.PNG", "Video.MP4"):
            path = self.write_file(self.source / name, b"same image" if name.startswith("Photo") else name.encode())
            os.utime(path, (date, date))
            originals[name] = hashlib.sha256(path.read_bytes()).hexdigest()
        code, preview = self.cli("--profile", "media")
        self.assertEqual((0, "media"), (code, preview["profile"]))
        destinations = {Path(op["destination"]).relative_to(self.target).as_posix()
                        for op in preview["operations"]}
        self.assertEqual({"2024/2024-03/photo.jpg", "quarantine/photo.jpg",
                          "screenshots/2024/2024-03/captura_01.png", "2024/2024-03/video.mp4"}, destinations)
        code, applied = self.cli("--profile", "media", "--apply")
        self.assertEqual((0, "applied"), (code, applied["status"]))
        code, undone = self.cli("--undo", "--batch-id", applied["batch_id"], include_paths=False)
        self.assertEqual((0, "undone"), (code, undone["status"]))
        for name, digest in originals.items():
            self.assertEqual(digest, hashlib.sha256((self.source / name).read_bytes()).hexdigest())
        for path in destinations:
            self.assertFalse((self.target / path).exists())

    def test_audit_inventory_git_cloud_duplicates_and_sensitive(self):
        cloud = self.root / "OneDrive"
        cloud.mkdir()
        self.write_file(cloud / "one.txt", b"same")
        self.write_file(cloud / "two.txt", b"same")
        self.write_file(cloud / "different.txt", b"diff")
        self.write_file(cloud / "wallet.json", b"same")
        self.write_file(cloud / "zero.txt", b"")
        self.write_file(cloud / "setup.exe", b"installer")
        self.write_file(cloud / "heavy" / "big.bin", b"x" * 40)
        self.write_file(cloud / "light" / "small.bin", b"x")
        (cloud / "empty").mkdir()
        (cloud / "repo" / ".git").mkdir(parents=True)
        self.write_file(cloud / "repo" / ".git" / "excluded.bin", b"x" * 99)
        from ai_workspace.file_organizer import _fingerprint
        with (
            patch("ai_workspace.file_organizer._fingerprint", wraps=_fingerprint) as fingerprint,
            patch("ai_workspace.file_organizer.subprocess.run", side_effect=[
                subprocess.CompletedProcess([], 0, "develob\n", ""),
                subprocess.CompletedProcess([], 0, "core.repositoryformatversion\n", ""),
                subprocess.CompletedProcess([], 0, " M a.txt\n?? b.txt\n", ""),
            ]) as git,
        ):
            report = audit_directory(cloud)
            self.assertNotIn("wallet.json", {call.args[0].name for call in fingerprint.call_args_list})
            self.assertTrue(all(call.kwargs["shell"] is False for call in git.call_args_list))
        self.assertEqual(8, report.total_files)
        self.assertEqual(4, report.total_directories)
        self.assertEqual(66, report.total_size_bytes)
        self.assertEqual("heavy", report.top_directories[0]["path"])
        self.assertEqual("heavy/big.bin", report.top_files[0]["path"])
        self.assertIn("empty", report.empty_directories)
        self.assertEqual(["zero.txt"], report.zero_byte_files)
        self.assertEqual(["wallet.json"], report.sensitive_files)
        self.assertEqual(["one.txt", "two.txt"], report.duplicate_groups[0]["paths"])
        self.assertEqual(hashlib.sha256(b"same").hexdigest(), report.duplicate_groups[0]["sha256"])
        self.assertEqual("develob", report.git_repositories[0]["branch"])
        self.assertEqual(2, report.git_repositories[0]["changes_count"])
        self.assertTrue(report.detected_profile.synced_cloud_hint)
        self.assertTrue(any("cloud" in message for message in report.recommendations))
        self.assertEqual("setup.exe", report.installers_or_large_files[0]["path"])
        self.assertIn("read-only", format_audit_report(report))
        self.assertFalse(self.manifests.exists())
        with patch("ai_workspace.file_organizer.subprocess.run", side_effect=FileNotFoundError):
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                code = main(["organize", "--audit", "--source", str(cloud), "--json"])
            result = json.loads(output.getvalue())
        self.assertEqual((0, "audit"), (code, result["status"]))
        self.assertIsNone(result["git_repositories"][0]["branch"])
        self.assertEqual(report.total_size_bytes, result["total_size_bytes"])

    def test_audit_depth_and_invalid_paths_flags(self):
        self.write_file(self.source / "nested" / "deep" / "file.txt")
        self.assertEqual(0, audit_directory(self.source, max_depth=1).total_files)
        self.assertEqual(1, audit_directory(self.source, max_depth=3).total_files)
        for bad in (self.root / "missing", self.source / ".." / "inbox", Path(self.root.anchor)):
            with self.subTest(bad=bad), self.assertRaises(FileOrganizerError):
                audit_directory(bad)
        for name in (".git", ".venv", ".ai-workspace"):
            directory = self.root / name
            directory.mkdir()
            with self.assertRaises(FileOrganizerError):
                audit_directory(directory)
        with self.assertRaises(FileOrganizerError):
            audit_directory(self.source, max_depth=0)
        for flag in ("--apply", "--interactive", "--undo"):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                main(["organize", "--audit", flag, "--source", str(self.source)])
        with self.subTest("filesystem symlink"):
            link = self.root / "link"
            try:
                link.symlink_to(self.source, target_is_directory=True)
            except (OSError, NotImplementedError):
                self.skipTest("directory symlinks unavailable")
            with self.assertRaises(FileOrganizerError):
                audit_directory(link)

    def test_workspace_only_moves_direct_files_and_stack_markers(self):
        for marker, stack in (("pyproject.toml", "python"), ("composer.json", "php"),
                              ("Cargo.toml", "rust"), ("go.mod", "go"), ("index.html", "static-web"),
                              ("pom.xml", "generic-project")):
            with self.subTest(marker=marker):
                path = self.write_file(self.source / marker)
                self.assertEqual(stack, detect_directory_profile(self.source).detected_stack)
                path.unlink()
        deep = self.write_file(self.source / "app" / "main.py")
        (self.source / "app" / ".git").mkdir()
        loose = self.write_file(self.source / "report.pdf")
        plan = self.plan()
        self.assertEqual("workspace", plan.profile)
        self.assertEqual([str(loose)], [op.source for op in plan.operations])
        apply_organization_plan(plan, self.manifests)
        self.assertTrue(deep.exists())
        self.assertTrue((self.source / "app" / ".git").exists())

    def test_project_advisor_fine_stacks(self):
        cases = (
            ("astro", {"package.json": b'{"devDependencies":{"astro":"1"}}'}),
            ("astro", {"astro.config.mjs": b"export default {}"}),
            ("react-vite", {"package.json": b'{"dependencies":{"react":"1","vite":"1"}}'}),
            ("react-vite", {"vite.config.ts": b""}),
            ("node-monorepo", {"package.json": b'{"workspaces":["apps/*"]}'}),
            ("node-monorepo", {"pnpm-workspace.yaml": b"", "apps/example/file.txt": b""}),
            ("static-web", {"index.html": b""}),
            ("python", {"requirements.txt": b""}),
            ("python", {"setup.py": b""}),
            ("php-laravel", {"composer.json": b"{}", "artisan": b""}),
            ("php-laravel", {"composer.json": b'{"require":{"laravel/framework":"1"}}'}),
            ("node-web", {"package.json": b"invalid"}),
            ("vite", {"package.json": b'{"dependencies":{"vite":"1"}}'}),
            ("react", {"package.json": b'{"dependencies":{"react":"1"}}'}),
        )
        for index, (stack, files) in enumerate(cases):
            root = self.root / str(index)
            for name, content in files.items():
                self.write_file(root / name, content)
            with self.subTest(stack=stack, files=files):
                self.assertEqual(("project", stack), (
                    detect_directory_profile(root).profile, detect_directory_profile(root).detected_stack))
                self.assertEqual(stack, advise_project(root).stack)

    def test_project_advice_root_only_protection_and_audit(self):
        noise = {"report.pdf": "documents", "spec.docx": "documents", "backup.zip": "archives",
                 "captura.png": "media", "setup.exe": "installers"}
        protected = ("main.ts", "app.astro", "main.py", "index.php", "index.html", "style.css",
                     "package.json", "tsconfig.json", "pyproject.toml", "README.md", "favicon.ico",
                     "logo.png", "OG-IMAGE.JPG", ".env.local")
        sensitive = ("github-recovery-codes.txt", "signing.key")
        for name in (*noise, *protected, *sensitive):
            self.write_file(self.source / name, b"{}" if name == "package.json" else name.encode())
        self.write_file(self.source / "src" / "nested.pdf")
        (self.source / ".bun-tmp").mkdir()
        with patch("ai_workspace.file_organizer._scan", side_effect=AssertionError("recursive scan")):
            advice = advise_project(self.source)
        self.assertEqual(noise, {candidate.path: candidate.noise_kind for candidate in advice.root_noise_candidates})
        self.assertEqual(len(protected), advice.protected_files_count)
        self.assertEqual(set(sensitive), set(advice.sensitive_files))
        self.assertTrue(any(".bun-tmp" in check for check in advice.structural_checks))
        code, result = self.cli("--audit")
        self.assertEqual(0, code)
        self.assertEqual(advice.to_dict(), result["project_advice"])
        self.assertIn("Project advisor:", format_audit_report(audit_directory(self.source)))
        self.assertIsNone(audit_directory(self.target).project_advice)

    def test_project_noise_cli_preview_apply_undo_and_quarantine(self):
        originals = {name: name.encode() for name in ("report.pdf", "backup.zip", "capture.png",
                                                     "setup.exe", "main.ts", "README.md", "favicon.ico",
                                                     "github-recovery-codes.txt")}
        originals["package.json"] = b"{}"
        for name, content in originals.items():
            self.write_file(self.source / name, content)
        self.write_file(self.source / "src" / "nested.pdf")
        existing = self.write_file(self.target / "docs/references/report.pdf", originals["report.pdf"])
        self.assertEqual([], self.cli("--profile", "project")[1]["operations"])
        code, preview = self.cli("--clean-project-noise")
        self.assertEqual(0, code)
        moves = {Path(op["source"]).name: Path(op["destination"]).relative_to(self.target).as_posix()
                 for op in preview["operations"]}
        self.assertEqual({"report.pdf": "quarantine/report.pdf", "backup.zip": "references/archives/backup.zip",
                          "capture.png": "docs/references/media/capture.png",
                          "setup.exe": "references/installers/setup.exe"}, moves)
        self.assertTrue(all((self.source / name).exists() for name in originals))
        code, applied = self.cli("--clean-project-noise", "--apply")
        self.assertEqual((0, "applied"), (code, applied["status"]))
        for name, content in originals.items():
            self.assertEqual(content, ((self.target / moves[name]) if name in moves else
                                      (self.source / name)).read_bytes())
        self.assertTrue((self.source / "src/nested.pdf").exists())
        code, undone = self.cli("--undo", "--batch-id", applied["batch_id"], include_paths=False)
        self.assertEqual((0, "undone"), (code, undone["status"]))
        for name, content in originals.items():
            self.assertEqual(content, (self.source / name).read_bytes())
        self.assertEqual(originals["report.pdf"], existing.read_bytes())
        for operation in undone["restored"]:
            self.assertEqual(operation["sha256"], hashlib.sha256(Path(operation["source"]).read_bytes()).hexdigest())

    def test_project_noise_interactive_and_invalid_flags(self):
        self.write_file(self.source / "package.json", b"{}")
        original = self.write_file(self.source / "report.pdf")
        for flag in ("--audit", "--undo"):
            code, result = self.cli("--clean-project-noise", flag)
            self.assertNotEqual(0, code)
            self.assertEqual("error", result["status"])
        with patch("builtins.input", side_effect=["A"]), contextlib.redirect_stderr(io.StringIO()):
            code, result = self.cli("--clean-project-noise", "--interactive")
        self.assertEqual((0, "applied"), (code, result["status"]))
        self.assertFalse(original.exists())
        self.assertEqual(b"example", (self.target / "docs/references/report.pdf").read_bytes())

    def test_project_noise_policy_rejects_code_and_unsafe_destinations(self):
        config = self.root / "custom.toml"
        default = DEFAULT_ORGANIZE_CONFIG.read_text(encoding="utf-8")
        self.write_file(self.source / "package.json", b"{}")
        self.write_file(self.source / "main.ts")
        self.write_file(self.source / "report.pdf")
        for replacement in (("../outside", "docs/references"), ("src/code", "docs/references"),
                            (".ts", ".pdf")):
            config.write_text(default.replace(replacement[1], replacement[0]), encoding="utf-8")
            with self.assertRaises(FileOrganizerError):
                plan_organization(self.source, self.target, config, clean_project_noise=True)
        config.write_text(default.replace('documents = "docs/references"', 'documents = "refs/papers"'),
                          encoding="utf-8")
        plan = plan_organization(self.source, self.target, config, clean_project_noise=True)
        self.assertEqual(self.target / "refs/papers/report.pdf", Path(plan.operations[0].destination))
        unsafe = replace(plan.operations[0], source=str(self.source / "main.ts"))
        with self.assertRaises(FileOrganizerError):
            apply_organization_plan(replace(plan, operations=(unsafe,)), self.manifests)
        applied = apply_organization_plan(plan, self.manifests)
        self.assertEqual("applied", applied["status"])
        self.assertEqual("undone", undo_organization_batch(self.manifests)["status"])

    def test_audit_large_threshold_and_top_n_from_configuration(self):
        config = self.root / "audit.toml"
        config.write_text(DEFAULT_ORGANIZE_CONFIG.read_text(encoding="utf-8")
                          .replace("large_file_mb = 100", "large_file_mb = 1")
                          .replace("audit_top_n = 10", "audit_top_n = 1"), encoding="utf-8")
        self.write_file(self.source / "big.bin", b"x" * (1024**2 + 1))
        self.write_file(self.source / "small.bin", b"x")
        report = audit_directory(self.source, config)
        self.assertEqual(1, len(report.top_files))
        self.assertEqual("big.bin", report.installers_or_large_files[0]["path"])

    def test_audit_git_filters_are_not_executed(self):
        (self.source / "repo" / ".git").mkdir(parents=True)
        with patch("ai_workspace.file_organizer.subprocess.run", side_effect=[
            subprocess.CompletedProcess([], 0, "develob\n", ""),
            subprocess.CompletedProcess([], 0, "filter.custom.clean\n", ""),
        ]) as git:
            report = audit_directory(self.source)
        self.assertEqual(2, git.call_count)
        self.assertIsNone(report.git_repositories[0]["changes_count"])


    def test_smart_cli_grouping_collision_quarantine_and_verified_undo(self):
        originals = {
            "Report!.pdf": b"new report", "Report+.pdf": b"new report",
            "Other.pdf": b"existing report", "Notes.txt": b"notes",
        }
        for name, content in originals.items():
            self.write_file(self.source / name, content)
        self.write_file(self.target / "documents/work/other.pdf", b"existing report")
        self.write_file(self.target / "documents/work/report.pdf", b"different")
        fake = FakeLocalLlmTransport.assignments(
            *((name, "work") for name in originals), fenced=True)
        with patch("ai_workspace.file_organizer.LoopbackHttpTransport", return_value=fake):
            code, preview = self.cli("--smart", "--model", "qwen2.5:7b")
            self.assertEqual(0, code)
            self.assertTrue(preview["smart_used"])
            self.assertEqual("qwen2.5:7b", preview["smart_model"])
            self.assertEqual("qwen2.5:7b", json.loads(fake.requests[0].body)["model"])
            code, applied = self.cli("--smart", "--apply")
        self.assertEqual((0, "applied"), (code, applied["status"]))
        destinations = {Path(op["source"]).name: Path(op["destination"]).relative_to(self.target).as_posix()
                        for op in applied["operations"]}
        self.assertEqual("documents/work/report_2.pdf", destinations["Report!.pdf"])
        self.assertTrue(destinations["Report+.pdf"].startswith("quarantine/"))
        self.assertEqual("quarantine/other.pdf", destinations["Other.pdf"])
        self.assertEqual("documents/work/notes.txt", destinations["Notes.txt"])
        code, undone = self.cli("--undo", "--batch-id", applied["batch_id"], include_paths=False)
        self.assertEqual((0, "undone"), (code, undone["status"]))
        for op in undone["restored"]:
            original = Path(op["source"])
            self.assertEqual(originals[original.name], original.read_bytes())
            self.assertEqual(op["sha256"], hashlib.sha256(original.read_bytes()).hexdigest())

    def test_smart_rejects_adversarial_folders_and_unknown_sources(self):
        folders = ("../outside", r"C:\Windows", "/outside", ".git", ".ai-workspace",
                   ".venv", "quarantine", "one/two/three", "x" * 41, "CON", "src")
        assignments = []
        for index, folder in enumerate(folders):
            name = f"file{index}.pdf"
            self.write_file(self.source / name)
            assignments.append((name, folder))
        self.write_file(self.source / "github-recovery-codes.txt")
        deterministic = self.plan()
        fake = FakeLocalLlmTransport.assignments(*assignments,
            ("github-recovery-codes.txt", "stolen"), ("invented.txt", "stolen"))
        smart = plan_organization(self.source, self.target, smart=True, transport=fake)
        self.assertEqual(deterministic.operations, smart.operations)
        self.assertTrue(smart.smart_fallback)
        self.assertFalse(smart.smart_used)

    def test_smart_payload_is_metadata_only_for_grouping_and_audit(self):
        self.write_file(self.source / "Report.pdf", b"PRIVATE_CONTENT_DO_NOT_SEND")
        self.write_file(self.source / "github-recovery-codes.txt", b"PRIVATE_CONTENT_DO_NOT_SEND")
        self.write_file(self.source / "credential.key", b"PRIVATE_CONTENT_DO_NOT_SEND")
        self.write_file(self.source / "hidden" / "secret.key", b"PRIVATE_CONTENT_DO_NOT_SEND")
        (self.target / "documents" / "wallet").mkdir(parents=True)
        (self.target / "documents" / "work").mkdir()
        fake = FakeLocalLlmTransport.assignments(("Report.pdf", "work"))
        plan = plan_organization(self.source, self.target, smart=True, transport=fake)
        self.assertTrue(plan.smart_used)
        advice = FakeLocalLlmTransport(json.dumps({
            "summary": "Review documents", "suggested_structure": ["documents/work"],
            "priority_actions": ["Preserve sensitive files"],
        }))
        report = audit_directory(self.source, smart=True, transport=advice)
        self.assertFalse(report.smart_advice.fallback_applied)
        for request in fake.requests + advice.requests:
            self.assertEqual("http://127.0.0.1:11434/v1/chat/completions", request.url)
            self.assertEqual({"Content-Type": "application/json"}, request.headers)
            payload = json.loads(request.body)
            data = payload["messages"][1]["content"]
            for private in (str(self.root), self.root.as_posix(), "PRIVATE_CONTENT_DO_NOT_SEND",
                            "github-recovery-codes.txt", "credential.key", "secret.key", "wallet"):
                self.assertNotIn(private, data)
            self.assertIn("Report.pdf", data)
        self.assertEqual(["documents/work"], json.loads(json.loads(fake.requests[0].body)["messages"][1]["content"])["existing_subfolders"])

    def test_smart_transport_and_invalid_json_fallback(self):
        self.write_file(self.source / "report.pdf")
        original = self.plan()
        for fake in (FakeLocalLlmTransport(error=LocalLlmTransportError("timeout", retryable=True)),
                     FakeLocalLlmTransport("not-json")):
            with self.subTest(fake=fake):
                smart = plan_organization(self.source, self.target, smart=True, transport=fake)
                self.assertEqual(original.operations, smart.operations)
                self.assertTrue(smart.smart_fallback)
                self.assertTrue(smart.smart_reason)
                audit = audit_directory(self.source, smart=True, transport=fake)
                self.assertTrue(audit.smart_advice.fallback_applied)
                self.assertTrue(audit.smart_advice.fallback_reason)
                self.assertIn("Smart audit advice", format_audit_report(audit))

    def test_smart_cli_audit_json_valid_and_fallback(self):
        self.write_file(self.source / "report.pdf")
        content = json.dumps({"summary": "Organize reports", "suggested_structure": ["documents"],
                              "priority_actions": ["Review duplicates"]})
        for fake, fallback in ((FakeLocalLlmTransport(content), False),
                               (FakeLocalLlmTransport("bad"), True)):
            with patch("ai_workspace.file_organizer.LoopbackHttpTransport", return_value=fake):
                code, result = self.cli("--audit", "--smart")
            self.assertEqual((0, "audit"), (code, result["status"]))
            self.assertEqual(fallback, result["smart_advice"]["fallback_applied"])
            self.assertFalse(self.manifests.exists())

    def test_smart_project_no_call_without_opt_in_and_safe_noise(self):
        self.write_file(self.source / "package.json", b"{}")
        self.write_file(self.source / "main.ts", b"source code")
        original = self.write_file(self.source / "report.pdf")
        fake = FakeLocalLlmTransport.assignments(("report.pdf", "manuals"), ("main.ts", "stolen"))
        plan = plan_organization(self.source, self.target, smart=True, transport=fake)
        self.assertFalse(plan.operations)
        self.assertFalse(fake.requests)
        plan = plan_organization(self.source, self.target, smart=True,
                                 clean_project_noise=True, transport=fake)
        self.assertEqual(1, len(plan.operations))
        self.assertEqual(self.target / "docs/references/manuals/report.pdf",
                         Path(plan.operations[0].destination))
        applied = apply_organization_plan(plan, self.manifests)
        self.assertEqual("applied", applied["status"])
        self.assertEqual("undone", undo_organization_batch(self.manifests)["status"])
        self.assertTrue(original.exists())
        self.assertTrue((self.source / "main.ts").exists())

    def test_smart_rejects_undo_and_non_loopback(self):
        code, result = self.cli("--smart", "--undo", include_paths=False)
        self.assertEqual((1, "error"), (code, result["status"]))
        for host in ("example.com", "192.168.1.1", "127.0.0.2"):
            with self.assertRaises(LocalLlmExecutionError):
                LocalLlmConfig("1.0", host, 11434, "llama3.2", self.root, LocalLlmLimits())
        config = self.root / "bad.toml"
        config.write_text((DEFAULT_ORGANIZE_CONFIG.parent / "local_llm.toml").read_text(encoding="utf-8")
                          .replace("127.0.0.1", "example.com"), encoding="utf-8")
        self.write_file(self.source / "paper.pdf")
        fake = FakeLocalLlmTransport.assignments(("paper.pdf", "work"))
        plan = plan_organization(self.source, self.target, smart=True, local_llm_config=config, transport=fake)
        self.assertTrue(plan.smart_fallback)
        self.assertFalse(fake.requests)

    def test_smart_interactive_and_request_limit(self):
        for index in range(61):
            self.write_file(self.source / f"record{index:02}.pdf", str(index).encode())
        fake = FakeLocalLlmTransport.assignments(("record00.pdf", "work"), ("record60.pdf", "work"))
        with patch("ai_workspace.file_organizer.LoopbackHttpTransport", return_value=fake):
            with patch("builtins.input", side_effect=["A"]), contextlib.redirect_stderr(io.StringIO()):
                code, result = self.cli("--smart", "--interactive")
        self.assertEqual((0, "applied"), (code, result["status"]))
        payload = json.loads(json.loads(fake.requests[0].body)["messages"][1]["content"])
        self.assertEqual(60, len(payload["files"]))
        self.assertTrue((self.target / "documents/work/record00.pdf").exists())
        self.assertTrue((self.target / "documents/record60.pdf").exists())
