from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
import tempfile
import unittest

from ai_workspace.approval_records import (
    ApprovalAuthority,
    ApprovalRecordError,
    ApprovalScope,
    create_approval_key,
    read_approval_record,
    write_approval_record,
)


NOW = datetime(2026, 11, 22, 12, 0, tzinfo=timezone.utc)


def scope(**changes: object) -> ApprovalScope:
    values: dict[str, object] = {
        "task_id": "approval-task-001",
        "task_sha256": "a" * 64,
        "branch": "feature/approval-records",
        "provider": "chatgpt",
        "mode": "quality",
        "policy_version": "1.0",
        "registry_version": "1.0",
        "capabilities": (),
        "allow_remote": True,
        "risk": "high",
        "scope": "large",
        "depth": "advanced",
        "critical": False,
        "external_write": False,
        "destructive_action": False,
        "secret_access": False,
        "estimated_input_tokens": 1000,
        "estimated_output_tokens": 250,
        "estimated_cost_usd": Decimal("1.25"),
    }
    values.update(changes)
    return ApprovalScope(**values)  # type: ignore[arg-type]


class ApprovalRecordTests(unittest.TestCase):
    def setUp(self) -> None:
        self.authority = ApprovalAuthority(b"k" * 32)

    def test_exact_unexpired_scope_verifies(self) -> None:
        expected = scope()
        record = self.authority.issue(
            expected, "owner-001", expires_in_minutes=30, now=NOW
        )

        verification = self.authority.verify(
            record, expected, now=NOW + timedelta(minutes=5)
        )

        self.assertTrue(verification.valid)
        self.assertEqual((), verification.reasons)
        self.assertEqual("owner-001", verification.approver_reference)

    def test_expired_approval_is_rejected(self) -> None:
        expected = scope()
        record = self.authority.issue(
            expected, "owner-001", expires_in_minutes=10, now=NOW
        )

        verification = self.authority.verify(
            record, expected, now=NOW + timedelta(minutes=10)
        )

        self.assertFalse(verification.valid)
        self.assertIn("approval_expired", verification.reasons)

    def test_changed_contract_is_rejected(self) -> None:
        approved = scope()
        record = self.authority.issue(approved, "owner-001", now=NOW)
        changed_scopes = (
            scope(task_sha256="b" * 64),
            scope(branch="feature/other-change"),
            scope(provider="local"),
            scope(policy_version="2.0"),
            scope(capabilities=("private-context",)),
            scope(allow_remote=False),
            scope(estimated_cost_usd=Decimal("1.26")),
        )

        for changed in changed_scopes:
            with self.subTest(changed=changed):
                verification = self.authority.verify(record, changed, now=NOW)
                self.assertFalse(verification.valid)
                self.assertIn("scope_mismatch", verification.reasons)

    def test_tampered_record_fails_signature_verification(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "approval.json"
            record = self.authority.issue(scope(), "owner-001", now=NOW)
            write_approval_record(path, record)
            payload = json.loads(path.read_text(encoding="utf-8"))
            payload["approver_reference"] = "other-owner"
            path.write_text(json.dumps(payload), encoding="utf-8")

            tampered = read_approval_record(path)
            verification = self.authority.verify(tampered, scope(), now=NOW)

        self.assertFalse(verification.valid)
        self.assertIn("signature_mismatch", verification.reasons)

    def test_record_file_cannot_be_overwritten(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "approval.json"
            record = self.authority.issue(scope(), "owner-001", now=NOW)
            write_approval_record(path, record)
            with self.assertRaisesRegex(ApprovalRecordError, "cannot create"):
                write_approval_record(path, record)

    def test_key_generation_refuses_overwrite_and_does_not_expose_key(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "approval.key"
            created = create_approval_key(path)
            with self.assertRaisesRegex(ApprovalRecordError, "cannot create"):
                create_approval_key(path)

            key = created.read_bytes()

        self.assertEqual(32, len(key))

    def test_short_key_is_rejected(self) -> None:
        with self.assertRaisesRegex(ApprovalRecordError, "32-4096"):
            ApprovalAuthority(b"short")


if __name__ == "__main__":
    unittest.main()
