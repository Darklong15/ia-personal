from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import json
from pathlib import Path
import tempfile
import unittest

from ai_workspace.execution_audit import (
    GENESIS_HASH,
    AuditEvent,
    AuditLedgerError,
    AuditUsage,
    ExecutionAuditLedger,
)


TASK_HASH = "a" * 64
SUMMARY_HASH = "b" * 64


def event(
    task_id: str,
    *,
    provider: str = "local",
    mode: str = "quality",
    status: str = "succeeded",
    approval_status: str = "approved",
    approval_reference: str | None = "approval-001",
    cost: str = "1.25",
) -> AuditEvent:
    return AuditEvent(
        task_id=task_id,
        task_sha256=TASK_HASH,
        policy_version="1.0",
        provider=provider,
        mode=mode,
        status=status,
        approval_status=approval_status,
        approval_reference=approval_reference,
        usage=AuditUsage(
            input_tokens=100,
            output_tokens=25,
            cache_read_tokens=10,
            cost_usd=Decimal(cost),
            rounds=2,
            agents=1,
        ),
        reason_codes=("human_approval_recorded",),
        summary_sha256=SUMMARY_HASH,
    )


class ExecutionAuditLedgerTests(unittest.TestCase):
    def test_append_builds_a_verifiable_hash_chain(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            ledger = ExecutionAuditLedger(Path(directory) / "audit.jsonl")
            first = ledger.append(event("task-001"))
            second = ledger.append(event("task-002", provider="chatgpt"))

            verification = ledger.verify()

        self.assertTrue(verification.valid)
        self.assertEqual(2, verification.entries)
        self.assertEqual(GENESIS_HASH, first["previous_hash"])
        self.assertEqual(first["record_hash"], second["previous_hash"])
        self.assertEqual(second["record_hash"], verification.head_hash)

    def test_tampering_is_detected_and_blocks_future_appends(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "audit.jsonl"
            ledger = ExecutionAuditLedger(path)
            ledger.append(event("task-001"))
            content = path.read_text(encoding="utf-8")
            path.write_text(content.replace('"cost_usd":"1.25"', '"cost_usd":"9"'))

            verification = ledger.verify()
            with self.assertRaises(AuditLedgerError):
                ledger.append(event("task-002"))

        self.assertFalse(verification.valid)
        self.assertIn("record_hash does not match", verification.errors[0])

    def test_event_rejects_unapproved_success(self) -> None:
        with self.assertRaisesRegex(AuditLedgerError, "unapproved"):
            event(
                "task-001",
                approval_status="required",
                approval_reference=None,
            )

    def test_event_rejects_free_form_reason_text(self) -> None:
        with self.assertRaisesRegex(AuditLedgerError, "unsafe reason code"):
            AuditEvent(
                task_id="task-001",
                task_sha256=TASK_HASH,
                policy_version="1.0",
                provider="local",
                mode="fast",
                status="blocked",
                approval_status="required",
                usage=AuditUsage(),
                reason_codes=("prompt contains private details",),
            )

    def test_serialized_record_contains_hashes_not_raw_content(self) -> None:
        private_text = "contenido privado que nunca debe registrarse"
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "audit.jsonl"
            ledger = ExecutionAuditLedger(path)
            ledger.append(event("task-001"))
            serialized = path.read_text(encoding="utf-8")

        self.assertNotIn(private_text, serialized)
        record = json.loads(serialized)
        self.assertNotIn("prompt", record)
        self.assertNotIn("response", record)
        self.assertEqual(TASK_HASH, record["task_sha256"])
        self.assertEqual(SUMMARY_HASH, record["summary_sha256"])

    def test_monthly_summary_aggregates_usage_and_cost(self) -> None:
        month = datetime.now(timezone.utc).strftime("%Y-%m")
        with tempfile.TemporaryDirectory() as directory:
            ledger = ExecutionAuditLedger(Path(directory) / "audit.jsonl")
            ledger.append(event("task-001", provider="local", cost="1.25"))
            ledger.append(event("task-002", provider="chatgpt", cost="0.75"))

            summary = ledger.summary(month)

        self.assertEqual(2, summary["entries"])
        self.assertEqual(200, summary["input_tokens"])
        self.assertEqual(50, summary["output_tokens"])
        self.assertEqual(20, summary["cache_read_tokens"])
        self.assertEqual("2", summary["cost_usd"])
        self.assertEqual({"chatgpt": 1, "local": 1}, summary["by_provider"])

    def test_empty_ledger_is_valid(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            verification = ExecutionAuditLedger(
                Path(directory) / "missing.jsonl"
            ).verify()
        self.assertTrue(verification.valid)
        self.assertEqual(0, verification.entries)
        self.assertEqual(GENESIS_HASH, verification.head_hash)


if __name__ == "__main__":
    unittest.main()
