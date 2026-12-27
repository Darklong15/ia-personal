import ctypes
import json
import os
from pathlib import Path
import stat
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from ai_workspace.face_style import (
    AvatarStudioState, AvatarStudioStore, CharacterPackRegistry, FaceStyleConfig, FaceStyleError,
)
from ai_workspace.file_organizer import FileOrganizerError, audit_directory, plan_organization


@unittest.skipUnless(os.name == "nt", "Windows filesystem aliases")
class WindowsPathTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(TemporaryDirectory(prefix="Windows Long Test Profile "))
        self.root = Path(folder).resolve(strict=True)
        self.short_root = self.short_path(self.root)

    def short_path(self, path):
        get_short_path = ctypes.windll.kernel32.GetShortPathNameW
        get_short_path.argtypes = (ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_uint)
        get_short_path.restype = ctypes.c_uint
        buffer = ctypes.create_unicode_buffer(32768)
        size = get_short_path(str(path), buffer, len(buffer))
        self.assertTrue(0 < size < len(buffer))
        short = Path(buffer.value)
        if short.name.casefold() == path.name.casefold():
            self.skipTest("8.3 names are unavailable on the temporary volume")
        self.assertEqual(short.resolve(strict=True), path)
        return short

    def test_character_packs_and_avatar_state_accept_short_root(self):
        pack = self.root / "packs" / "robot"
        pack.mkdir(parents=True)
        (pack / "face.png").write_bytes(b"\x89PNG\r\n\x1a\n")
        (pack / "pack.json").write_text(json.dumps({
            "schema_version": "1.0", "name": "Robot", "sprites": {"neutral": "face.png"},
        }), encoding="utf-8")
        registry = CharacterPackRegistry(self.short_root / "packs")
        self.assertEqual(["robot"], [item.pack_id for item in registry.list_packs()])
        self.assertTrue(registry.validate()["valid"])
        self.assertEqual(registry.read_sprite("robot", "face.png"), ("image/png", b"\x89PNG\r\n\x1a\n"))

        style = FaceStyleConfig(render_mode="pack", pack_id="robot", show_fps=True)
        store = AvatarStudioStore(registry, self.short_root / "new" / "state")
        store.save(AvatarStudioState(style))
        self.assertEqual(store.load(FaceStyleConfig()).style, style)
        canonical = AvatarStudioStore(registry, self.root / "new" / "state")
        self.assertEqual(canonical.load(FaceStyleConfig()).style, style)
        unsafe = AvatarStudioStore(registry, self.short_root / "new" / ".." / "state")
        with self.assertRaises(FaceStyleError):
            unsafe.save(AvatarStudioState(style))
        self.assertFalse((self.root / "state").exists())

    def test_organizer_uses_canonical_containment_and_protected_names(self):
        source, target = self.root / "source", self.root / "target"
        source.mkdir()
        target.mkdir()
        (source / "report.pdf").write_bytes(b"sample")
        short_source = self.short_root / source.name
        short_target = Path(self.short_root.drive.lower() + str(self.short_root)[len(self.short_root.drive):]) / target.name
        self.assertEqual(audit_directory(short_source).total_files, 1)
        plan = plan_organization(short_source, short_target, profile="inbox")
        operation, = plan.operations
        self.assertEqual(Path(operation.source), source / "report.pdf")
        self.assertEqual(Path(operation.destination), target / "documents" / "report.pdf")
        self.assertFalse((target / "documents").exists())
        with self.assertRaises(FileOrganizerError):
            audit_directory(short_source / ".." / target.name)

        protected = self.root / ".ai-workspace"
        protected.mkdir()
        with self.assertRaises(FileOrganizerError):
            audit_directory(self.short_path(protected))

    def test_reparse_component_under_short_root_is_rejected(self):
        directory = self.short_root / "redirected"
        directory.mkdir()
        lstat = Path.lstat

        def mark_as_reparse(path):
            info = lstat(path)
            if path == directory:
                return SimpleNamespace(
                    st_mode=info.st_mode, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT,
                )
            return info

        with patch.object(Path, "lstat", mark_as_reparse):
            with self.assertRaises(FileOrganizerError):
                audit_directory(directory)
            registry = CharacterPackRegistry(directory)
            self.assertFalse(registry.validate()["valid"])
            with self.assertRaises(FaceStyleError):
                AvatarStudioStore(registry, directory).save(AvatarStudioState(FaceStyleConfig()))

    def test_changed_resolution_must_keep_the_filesystem_identity(self):
        source = self.short_root / "source"
        other = self.root / "other"
        source.mkdir()
        other.mkdir()
        resolve = Path.resolve

        def resolve_other(path, *, strict=False):
            return other if path == source else resolve(path, strict=strict)

        with patch.object(Path, "resolve", resolve_other):
            with self.assertRaises(FileOrganizerError):
                audit_directory(source)

    def test_junction_below_short_root_is_rejected(self):
        import _winapi

        outside = self.root / "outside"
        outside.mkdir()
        linked = self.root / "junction"
        try:
            _winapi.CreateJunction(str(outside), str(linked))
        except PermissionError:
            self.skipTest("junction creation is unavailable")
        self.addCleanup(linked.rmdir)
        short_link = self.short_root / linked.name
        with self.assertRaises(FileOrganizerError):
            audit_directory(short_link)
        registry = CharacterPackRegistry(short_link)
        self.assertEqual(registry.list_packs(), ())
        self.assertFalse(registry.validate()["valid"])
        with self.assertRaises(FaceStyleError):
            AvatarStudioStore(registry, short_link).save(AvatarStudioState(FaceStyleConfig()))
        self.assertEqual(list(outside.iterdir()), [])
