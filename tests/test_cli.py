from __future__ import annotations

import contextlib
import io
import json
import unittest

from ai_workspace.cli import main


class CliTests(unittest.TestCase):
    def test_requested_case_is_machine_readable_and_blocked_pending_approval(self) -> None:
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            exit_code = main(
                [
                    "classify",
                    "--risk",
                    "high",
                    "--scope",
                    "large",
                    "--depth",
                    "advanced",
                    "--critical",
                ]
            )
        result = json.loads(output.getvalue())
        self.assertEqual(2, exit_code)
        self.assertEqual("quality", result["mode"])
        self.assertTrue(result["approval_required"])

    def test_skill_catalog_lists_built_in_skills(self) -> None:
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            exit_code = main(["skills", "list"])
        result = json.loads(output.getvalue())
        self.assertEqual(0, exit_code)
        self.assertEqual(
            ["automatic-mode", "repository-development"],
            [skill["name"] for skill in result],
        )

    def test_skill_validation_is_machine_readable(self) -> None:
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            exit_code = main(["skills", "validate"])
        result = json.loads(output.getvalue())
        self.assertEqual(0, exit_code)
        self.assertTrue(result["valid"])
        self.assertEqual([], result["issues"])


if __name__ == "__main__":
    unittest.main()
