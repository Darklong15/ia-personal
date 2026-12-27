from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path
import tempfile
import unittest

from ai_workspace.api_server import ApiCore
from ai_workspace.approval_records import ApprovalAuthority, ApprovalScope
from ai_workspace.context_summaries import summary_from_mapping
from ai_workspace.execution_audit import ExecutionAuditLedger
from ai_workspace.local_memory import LocalMemory
from ai_workspace.network_guard import BindDecision
from ai_workspace.remote_approvals import NonceRegistry, NonceRegistryError


DEVICE_VALUE = "-".join(("offline", "device", "value", "for", "tests"))
FIXED_NOW = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)


class ApiApprovalsBriefTests(unittest.TestCase):
    def test_failed_nonce_registry_setup_releases_database(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "nonces.sqlite3"
            database.write_bytes(b"invalid SQLite database")
            with self.assertRaisesRegex(NonceRegistryError, "nonce registry is unavailable"):
                try:
                    NonceRegistry(database).ensure_ready()
                except NonceRegistryError:
                    # Windows cannot remove a database while SQLite still holds it.
                    database.unlink()
                    raise

    def test_brief_and_search_are_sanitized_and_workspace_isolated(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self._index_summary(root, "alpha", "task-alpha", "Unique nebula plan")
            self._index_summary(root, "beta", "task-beta", "Separate ocean plan")
            project = root / "project"
            project.mkdir()
            (project / "TASKS.md").write_text(
                "# Tasks\nUnique nebula checklist", encoding="utf-8"
            )
            LocalMemory(root, "alpha").index_markdown(project)
            core = self._core(root)

            brief = core.handle(
                "GET",
                "/v1/workspaces/alpha/brief",
                headers=self._headers(),
                client_id="brief",
            )
            search = core.handle(
                "GET",
                "/v1/workspaces/alpha/search",
                headers=self._headers(),
                query_params={"q": "nebula", "limit": "20"},
                client_id="search-alpha",
            )
            isolated = core.handle(
                "GET",
                "/v1/workspaces/beta/search",
                headers=self._headers(),
                query_params={"q": "nebula"},
                client_id="search-beta",
            )

            self.assertEqual(200, brief.status)
            self.assertEqual("task-alpha", brief.body["task_id"])
            self.assertEqual(1, brief.body["indexed_file_count"])
            self.assertEqual(200, search.status)
            self.assertEqual(2, search.body["count"])
            self.assertEqual(0, isolated.body["count"])
            payload = json.dumps([brief.body, search.body, isolated.body])
            self.assertNotIn(DEVICE_VALUE, payload)

    def test_brief_and_search_validate_inputs_and_reject_sensitive_queries(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            core = self._core(Path(directory))
            cases = (
                ("/v1/workspaces/bad!/brief", None, "invalid_workspace"),
                ("/v1/workspaces/bad!/search", {"q": "safe"}, "invalid_workspace"),
                ("/v1/workspaces/alpha/search", {}, "invalid_query"),
                ("/v1/workspaces/alpha/search", {"q": "x" * 201}, "invalid_query"),
                (
                    "/v1/workspaces/alpha/search",
                    {"q": "safe", "limit": "21"},
                    "invalid_limit",
                ),
                (
                    "/v1/workspaces/alpha/search",
                    {"q": "safe", "limit": "0"},
                    "invalid_limit",
                ),
                (
                    "/v1/workspaces/alpha/search",
                    {"q": "secret" + "=" + "private-value"},
                    "sensitive_query",
                ),
            )
            for index, (path, params, error) in enumerate(cases):
                with self.subTest(error=error, index=index):
                    response = core.handle(
                        "GET",
                        path,
                        headers=self._headers(),
                        query_params=params,
                        client_id=f"validation-{index}",
                    )
                    self.assertEqual(400, response.status)
                    self.assertEqual(error, response.body["error"])

    def test_remote_approval_verifies_once_and_blocks_replay(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            authority = ApprovalAuthority(bytes(range(32)))
            scope = self._scope("approved-task")
            record = authority.issue(
                scope, "reviewer", expires_in_minutes=5, now=FIXED_NOW
            )
            core = self._core(root, authority=authority)
            request = self._approval_request(
                "nonce-value-0001", record.to_dict(), scope
            )

            accepted = core.handle(
                "POST",
                "/v1/approvals/verify",
                headers=self._headers(),
                body=request,
                client_id="approval-first",
            )
            replay = core.handle(
                "POST",
                "/v1/approvals/verify",
                headers=self._headers(),
                body=request,
                client_id="approval-replay",
            )

            self.assertEqual(200, accepted.status)
            self.assertTrue(accepted.body["valid"])
            self.assertEqual(409, replay.status)
            self.assertEqual("nonce_replayed", replay.body["error"])
            registry = (root / "nonces.sqlite3").read_bytes()
            self.assertNotIn(b"nonce-value-0001", registry)

    def test_remote_approval_rejects_ttl_signature_scope_and_expiry(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            authority = ApprovalAuthority(bytes(reversed(range(32))))
            scope = self._scope("base-task")
            valid = authority.issue(
                scope, "reviewer", expires_in_minutes=5, now=FIXED_NOW
            )
            too_long = authority.issue(
                scope, "reviewer", expires_in_minutes=6, now=FIXED_NOW
            )
            invalid_signature = {**valid.to_dict(), "signature": "0" * 64}
            different_scope = self._scope("different-task")
            expired = authority.issue(
                scope,
                "reviewer",
                expires_in_minutes=5,
                now=FIXED_NOW - timedelta(minutes=6),
            )
            cases = (
                (too_long.to_dict(), scope, "remote_ttl_exceeded"),
                (invalid_signature, scope, "signature_mismatch"),
                (valid.to_dict(), different_scope, "scope_mismatch"),
                (expired.to_dict(), scope, "approval_expired"),
            )
            core = self._core(root, authority=authority)
            for index, (record, expected, reason) in enumerate(cases):
                with self.subTest(reason=reason):
                    response = core.handle(
                        "POST",
                        "/v1/approvals/verify",
                        headers=self._headers(),
                        body=self._approval_request(
                            f"nonce-rejection-{index:02d}", record, expected
                        ),
                        client_id=f"rejection-{index}",
                    )
                    self.assertEqual(403, response.status)
                    self.assertEqual(reason, response.body["reason"])

    def test_remote_approval_blocks_main_and_destructive_scopes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            authority = ApprovalAuthority(bytes(range(32, 64)))
            main_scope = self._scope("main-task")
            main_record = authority.issue(
                main_scope, "reviewer", expires_in_minutes=5, now=FIXED_NOW
            ).to_dict()
            main_record["scope"] = {**main_record["scope"], "branch": "main"}
            signed_payload = {
                name: value
                for name, value in main_record.items()
                if name != "signature"
            }
            main_record["signature"] = authority._sign(signed_payload)
            main_expected = {**main_scope.to_dict(), "branch": "main"}
            destructive_scope = replace(
                self._scope("destructive-task"), destructive_action=True
            )
            core = self._core(root, authority=authority)
            destructive_record = authority.issue(
                destructive_scope,
                "reviewer",
                expires_in_minutes=5,
                now=FIXED_NOW,
            )
            requests = (
                {
                    "nonce": "nonce-forbidden-00",
                    "record": main_record,
                    "expected_scope": main_expected,
                },
                self._approval_request(
                    "nonce-forbidden-01",
                    destructive_record.to_dict(),
                    destructive_scope,
                ),
            )
            for index, request in enumerate(requests):
                with self.subTest(index=index):
                    response = core.handle(
                        "POST",
                        "/v1/approvals/verify",
                        headers=self._headers(),
                        body=request,
                        client_id=f"forbidden-{index}",
                    )
                    self.assertEqual(403, response.status)
                    self.assertEqual(
                        "remote_scope_forbidden", response.body["reason"]
                    )

    def test_sensitive_values_never_reach_responses_or_audit_v2(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            ledger_path = root / "audit.jsonl"
            key_material = bytes(range(64, 96))
            authority = ApprovalAuthority(key_material)
            scope = self._scope("audit-task")
            record = authority.issue(
                scope, "reviewer", expires_in_minutes=5, now=FIXED_NOW
            )
            core = self._core(
                root,
                authority=authority,
                ledger=ExecutionAuditLedger(ledger_path),
            )
            self._index_summary(root, "alpha", "audit-summary", "Audit nebula")
            request = self._approval_request(
                "nonce-audit-value1", record.to_dict(), scope
            )
            invalid_record = {**record.to_dict(), "signature": "0" * 64}
            responses = [
                core.handle(
                    "GET",
                    "/v1/workspaces/alpha/brief",
                    headers=self._headers(),
                    client_id="audit-brief",
                ),
                core.handle(
                    "GET",
                    "/v1/workspaces/alpha/search",
                    headers=self._headers(),
                    query_params={"q": "nebula"},
                    client_id="audit-search",
                ),
                core.handle(
                    "GET",
                    "/v1/workspaces/alpha/search",
                    headers=self._headers(),
                    query_params={"q": "password" + "=" + "hidden-value"},
                    client_id="sensitive-search",
                ),
                core.handle(
                    "POST",
                    "/v1/approvals/verify",
                    headers=self._headers(),
                    body=request,
                    client_id="audit-approval",
                ),
                core.handle(
                    "POST",
                    "/v1/approvals/verify",
                    headers=self._headers(),
                    body=request,
                    client_id="audit-replay",
                ),
                core.handle(
                    "POST",
                    "/v1/approvals/verify",
                    headers=self._headers(),
                    body=self._approval_request(
                        "nonce-audit-value2", invalid_record, scope
                    ),
                    client_id="audit-rejection",
                ),
            ]
            combined = json.dumps([response.body for response in responses])
            audit = ledger_path.read_text(encoding="utf-8")
            for value in (DEVICE_VALUE, "hidden-value", key_material.hex()):
                self.assertNotIn(value, combined)
                self.assertNotIn(value, audit)
            verification = ExecutionAuditLedger(ledger_path).verify()
            self.assertTrue(verification.valid)
            reasons = {
                reason
                for line in audit.splitlines()
                for reason in json.loads(line)["reason_codes"]
            }
            self.assertTrue(
                {
                    "api_brief_read",
                    "api_memory_search",
                    "api_approval_verified",
                    "api_approval_rejected",
                    "api_approval_replay_blocked",
                }
                <= reasons
            )

    def _core(
        self,
        root: Path,
        *,
        authority: ApprovalAuthority | None = None,
        ledger: ExecutionAuditLedger | None = None,
    ) -> ApiCore:
        return ApiCore(
            token=DEVICE_VALUE,
            bind_decision=BindDecision(
                "127.0.0.1", "127.0.0.1", "loopback", False, "loopback"
            ),
            memory_root=root,
            doctor_handler=lambda: {"overall_status": "ok", "checks": []},
            rate_limit_requests=100,
            rate_limit_window_seconds=60,
            audit_ledger=ledger,
            approval_authority=authority,
            nonce_registry_path=root / "nonces.sqlite3",
            approval_clock=lambda: FIXED_NOW,
        )

    @staticmethod
    def _headers() -> dict[str, str]:
        return {"Authorization": f"Bearer {DEVICE_VALUE}"}

    @staticmethod
    def _scope(task_id: str) -> ApprovalScope:
        return ApprovalScope(
            task_id=task_id,
            task_sha256=sha256(task_id.encode("utf-8")).hexdigest(),
            branch="feature/api-approvals-brief",
            provider="local",
            mode="quality",
            policy_version="policy-1",
            registry_version="registry-1",
            capabilities=("api",),
            allow_remote=True,
            risk="high",
            scope="medium",
            depth="advanced",
            critical=False,
            external_write=False,
            destructive_action=False,
            secret_access=False,
            estimated_input_tokens=100,
            estimated_output_tokens=100,
            estimated_cost_usd=Decimal("0"),
        )

    @staticmethod
    def _approval_request(
        nonce: str, record: dict[str, object], scope: ApprovalScope
    ) -> dict[str, object]:
        return {
            "nonce": nonce,
            "record": record,
            "expected_scope": scope.to_dict(),
        }

    @staticmethod
    def _index_summary(
        root: Path, workspace: str, task_id: str, objective: str
    ) -> None:
        summary = summary_from_mapping(
            {
                "workspace": workspace,
                "task_id": task_id,
                "created_at": "2026-01-02T03:04:05Z",
                "objective": objective,
                "decisions": ["Keep the result compact"],
                "constraints": [],
                "approvals": [],
                "modified_files": [],
                "tests_run": [],
                "results": [],
                "pending_items": ["Review result"],
                "open_risks": ["No open risk"],
            }
        )
        LocalMemory(root, workspace).index_summary(
            summary, root / f"{workspace}-summary.json"
        )


if __name__ == "__main__":
    unittest.main()
