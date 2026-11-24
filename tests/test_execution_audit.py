from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path
import tempfile
import unittest

from ai_workspace.execution_audit import (
    GENESIS_HASH,
    AuditEvent,
    AuditExecution,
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

    def test_process_metrics_are_sanitized_and_verifiable(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "audit.jsonl"
            ledger = ExecutionAuditLedger(path)
            record = ledger.append(
                AuditEvent(
                    task_id="local-001",
                    task_sha256=TASK_HASH,
                    policy_version="1.0",
                    provider="local",
                    mode="fast",
                    status="succeeded",
                    approval_status="not-required",
                    usage=AuditUsage(),
                    reason_codes=("local_execution_succeeded",),
                    execution=AuditExecution(
                        duration_ms=25,
                        exit_code=0,
                        input_bytes=10,
                        stdout_bytes=64,
                        stdout_sha256=SUMMARY_HASH,
                        stderr_sha256=TASK_HASH,
                    ),
                )
            )

            verification = ledger.verify()

        self.assertEqual(2, record["schema_version"])
        self.assertEqual(25, record["execution"]["duration_ms"])
        self.assertEqual(0, record["execution"]["exit_code"])
        self.assertNotIn("stdout", record)
        self.assertTrue(verification.valid)

    def test_version_one_records_remain_verifiable(self) -> None:
        legacy = {
            "schema_version": 1,
            "sequence": 1,
            "event_id": "legacy-event-001",
            "recorded_at": "2026-11-22T12:00:00Z",
            "task_id": "legacy-task-001",
            "task_sha256": TASK_HASH,
            "policy_version": "1.0",
            "provider": "local",
            "mode": "fast",
            "status": "blocked",
            "approval": {"status": "required", "reference": None},
            "usage": {
                "input_tokens": 0,
                "output_tokens": 0,
                "cache_read_tokens": 0,
                "cost_usd": "0",
                "rounds": 0,
                "agents": 1,
            },
            "reason_codes": ["waiting_for_human_approval"],
            "summary_sha256": None,
            "previous_hash": GENESIS_HASH,
        }
        canonical = json.dumps(
            legacy, ensure_ascii=False, separators=(",", ":"), sort_keys=True
        )
        legacy["record_hash"] = sha256(canonical.encode("utf-8")).hexdigest()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "audit.jsonl"
            path.write_text(
                json.dumps(
                    legacy,
                    ensure_ascii=False,
                    separators=(",", ":"),
                    sort_keys=True,
                )
                + "\n",
                encoding="utf-8",
            )
            verification = ExecutionAuditLedger(path).verify()

        self.assertTrue(verification.valid)
        self.assertEqual(1, verification.entries)


if __name__ == "__main__":
    unittest.main()
