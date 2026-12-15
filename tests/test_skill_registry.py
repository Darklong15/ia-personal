from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from ai_workspace.skill_registry import (
    SkillRegistry,
    SkillRegistryError,
    parse_skill,
)


ROOT = Path(__file__).resolve().parents[1]
BUILT_IN_SKILLS = ROOT / ".agents" / "skills"


def write_skill(
    root: Path,
    directory: str,
    *,
    name: str | None = None,
    description: str = "Use this test skill for registry validation scenarios.",
    body: str = "# Test skill\n\nPerform the requested test operation.",
) -> Path:
    skill_directory = root / directory
    skill_directory.mkdir(parents=True)
    skill_path = skill_directory / "SKILL.md"
    skill_path.write_text(
        "---\n"
        f"name: {name or directory}\n"
        f"description: '{description}'\n"
        "---\n\n"
        f"{body}\n",
        encoding="utf-8",
    )
    return skill_path


class BuiltInSkillTests(unittest.TestCase):
    def test_built_in_catalog_is_valid(self) -> None:
        registry = SkillRegistry([BUILT_IN_SKILLS])
        self.assertEqual((), registry.validate())

    def test_built_in_catalog_lists_metadata_only(self) -> None:
        catalog = SkillRegistry([BUILT_IN_SKILLS]).catalog()
        self.assertEqual(
            [
                "automatic-mode",
                "diagram-design",
                "infra-cpanel-dns-migration",
                "infra-nas-docker-ops",
                "network-wifi-readonly-audit",
                "repository-development",
                "skill-creator",
            ],
            [skill.name for skill in catalog],
        )
        self.assertTrue(all(skill.description for skill in catalog))

    def test_skill_instructions_load_by_name(self) -> None:
        document = SkillRegistry([BUILT_IN_SKILLS]).load("automatic-mode")
        self.assertIn("## Classify", document.instructions)
        self.assertEqual("automatic-mode", document.metadata.name)

    def test_reusable_skills_load_with_expected_metadata(self) -> None:
        registry = SkillRegistry([BUILT_IN_SKILLS])
        expected_descriptions = {
            "diagram-design": "HTML and SVG technical diagram",
            "infra-cpanel-dns-migration": "cPanel mail and DNS migrations",
            "infra-nas-docker-ops": "NAS and Docker operations",
            "network-wifi-readonly-audit": "Wi-Fi and LAN",
            "skill-creator": "portable Agent Skills",
        }
        for name, description in expected_descriptions.items():
            with self.subTest(name=name):
                document = registry.load(name)
                metadata = document.metadata
                self.assertEqual(name, metadata.name)
                self.assertIn(description, metadata.description)
                self.assertEqual(BUILT_IN_SKILLS / name / "SKILL.md", metadata.path)
                self.assertEqual("MIT", metadata.license)
                self.assertEqual({"version": "1.0.0"}, metadata.metadata)
                self.assertTrue(document.instructions)


class SkillValidationTests(unittest.TestCase):
    def test_name_must_match_directory(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            write_skill(root, "folder-name", name="other-name")
            issues = SkillRegistry([root]).validate()
        self.assertTrue(any("match parent directory" in issue.message for issue in issues))

    def test_duplicate_names_across_roots_are_rejected(self) -> None:
        with TemporaryDirectory() as first, TemporaryDirectory() as second:
            first_root = Path(first)
            second_root = Path(second)
            write_skill(first_root, "duplicate")
            write_skill(second_root, "duplicate")
            registry = SkillRegistry([first_root, second_root])
            with self.assertRaises(SkillRegistryError):
                registry.catalog()

    def test_missing_reference_is_rejected(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            write_skill(
                root,
                "missing-reference",
                body="Read [the reference](references/missing.md).",
            )
            issues = SkillRegistry([root]).validate()
        self.assertTrue(any("does not exist" in issue.message for issue in issues))

    def test_reference_cannot_escape_skill_directory(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            write_skill(
                root,
                "unsafe-reference",
                body="Read [outside](../outside.md).",
            )
            issues = SkillRegistry([root]).validate()
        self.assertTrue(any("escapes" in issue.message for issue in issues))

    def test_unbalanced_quote_is_rejected(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            path = write_skill(root, "quoted")
            path.write_text(
                "---\nname: quoted\ndescription: 'not closed\n---\nBody\n",
                encoding="utf-8",
            )
            issues = SkillRegistry([root]).validate()
        self.assertTrue(any("unbalanced" in issue.message for issue in issues))

    def test_folded_description_is_supported(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            skill_directory = root / "folded"
            skill_directory.mkdir()
            path = skill_directory / "SKILL.md"
            path.write_text(
                "---\n"
                "name: folded\n"
                "description: >\n"
                "  Use this skill when a folded YAML description is useful.\n"
                "---\n\n"
                "Apply the folded-description workflow.\n",
                encoding="utf-8",
            )
            document = parse_skill(path)
        self.assertIn("folded YAML description", document.metadata.description)

    def test_long_instructions_produce_warning_not_error(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            write_skill(root, "long-skill", body="\n".join(["instruction"] * 501))
            registry = SkillRegistry([root])
            issues = registry.validate()
            catalog = registry.catalog()
        self.assertEqual("warning", issues[0].severity)
        self.assertEqual("long-skill", catalog[0].name)


if __name__ == "__main__":
    unittest.main()
