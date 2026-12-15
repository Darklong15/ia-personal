from __future__ import annotations

import contextlib
from dataclasses import replace
import errno
import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from ai_workspace import (
    FileOrganizerError,
    apply_organization_plan,
    plan_organization,
    review_plan_interactively,
    undo_organization_batch,
)
from ai_workspace.cli import main
from ai_workspace.file_organizer import DEFAULT_ORGANIZE_CONFIG, _write_manifest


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
