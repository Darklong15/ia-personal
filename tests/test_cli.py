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


if __name__ == "__main__":
    unittest.main()
