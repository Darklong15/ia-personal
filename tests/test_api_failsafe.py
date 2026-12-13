from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from ai_workspace.api_server import ApiCore
from ai_workspace.execution_audit import ExecutionAuditLedger
from ai_workspace.network_guard import (
    BindDecision,
    TunnelVerification,
    resolve_bind_host,
)


DEVICE_CREDENTIAL = "device-token-for-offline-tests"


class FakeTunnelVerifier:
    def __init__(self, result: TunnelVerification) -> None:
        self.result = result

    def verify(
        self, host: str, *, wireguard_interface: str | None
    ) -> TunnelVerification:
        return self.result


class ApiFailsafeTests(unittest.TestCase):
    def test_default_loopback_and_forbidden_bindings_degrade(self) -> None:
        default = resolve_bind_host(
            "127.0.0.1", allow_private_tunnel=False
        )
        self.assertEqual("127.0.0.1", default.effective_host)
        self.assertFalse(default.degraded)

        for host, reason in (
            ("0.0.0.0", "forbidden_wildcard"),
            ("::", "forbidden_wildcard"),
            ("8.8.8.8", "forbidden_public"),
            ("192.168.1.50", "forbidden_lan"),
        ):
            with self.subTest(host=host):
                decision = resolve_bind_host(
                    host, allow_private_tunnel=True
                )
                self.assertEqual("127.0.0.1", decision.effective_host)
                self.assertTrue(decision.degraded)
                self.assertEqual(reason, decision.reason)

    def test_private_tunnel_is_fail_closed_until_fully_verified(self) -> None:
        unavailable = FakeTunnelVerifier(
            TunnelVerification(
                active=True,
                authenticated=False,
                address_matches=True,
                interface="tailscale0",
                reason="tunnel_unavailable",
            )
        )
        degraded = resolve_bind_host(
            "100.64.12.34",
            allow_private_tunnel=True,
            verifier=unavailable,
        )
        self.assertEqual("127.0.0.1", degraded.effective_host)
        self.assertTrue(degraded.degraded)

        verified = FakeTunnelVerifier(
            TunnelVerification(
                active=True,
                authenticated=True,
                address_matches=True,
                interface="tailscale0",
                reason="verified",
            )
        )
        allowed = resolve_bind_host(
            "100.64.12.34",
            allow_private_tunnel=True,
            verifier=verified,
        )
        self.assertEqual("100.64.12.34", allowed.effective_host)
        self.assertEqual("private_tunnel", allowed.mode)

    def test_explicit_wireguard_interface_must_match_verification(self) -> None:
        verified = FakeTunnelVerifier(
            TunnelVerification(True, True, True, "wg-private", "verified")
        )
        allowed = resolve_bind_host(
            "10.40.0.2",
            allow_private_tunnel=True,
            wireguard_interface="wg-private",
            verifier=verified,
        )
        self.assertEqual("10.40.0.2", allowed.effective_host)

        mismatch = resolve_bind_host(
            "10.40.0.2",
            allow_private_tunnel=True,
            wireguard_interface="wg-other",
            verifier=verified,
        )
        self.assertEqual("127.0.0.1", mismatch.effective_host)

    def test_authentication_rate_limit_and_kill_switch(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            core = self._core(Path(directory), rate_limit=10)
            missing = core.handle("GET", "/health", client_id="missing")
            invalid = core.handle(
                "GET",
                "/health",
                headers={"Authorization": "Bearer wrong-token-value"},
                client_id="invalid",
            )
            self.assertEqual(401, missing.status)
            self.assertEqual(403, invalid.status)

            core.control.set_kill_switch(True)
            disabled = core.handle(
                "GET", "/health", headers=self._headers(), client_id="kill"
            )
            self.assertEqual(503, disabled.status)

            limited = self._core(Path(directory), rate_limit=1)
            self.assertEqual(
                200,
                limited.handle(
                    "GET", "/health", headers=self._headers(), client_id="same"
                ).status,
            )
            self.assertEqual(
                429,
                limited.handle(
                    "GET", "/health", headers=self._headers(), client_id="same"
                ).status,
            )

    def test_read_only_endpoints_are_sanitized_and_validate_workspace(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            core = self._core(root)
            health = core.handle("GET", "/health", headers=self._headers())
            doctor = core.handle(
                "GET", "/v1/doctor", headers=self._headers(), client_id="doctor"
            )
            resume = core.handle(
                "GET",
                "/v1/workspaces/personal/resume",
                headers=self._headers(),
                client_id="resume",
            )
            invalid = core.handle(
                "GET",
                "/v1/workspaces/bad!/resume",
                headers=self._headers(),
                client_id="invalid-workspace",
            )
            write = core.handle(
                "POST", "/health", headers=self._headers(), client_id="write"
            )

            self.assertEqual(
                {"status": "ok", "mode": "loopback", "kill_switch": False},
                dict(health.body),
            )
            self.assertEqual("ok", doctor.body["overall_status"])
            self.assertEqual("personal", resume.body["workspace"])
            self.assertIsNone(resume.body["latest_summary"])
            self.assertEqual(400, invalid.status)
            self.assertEqual(405, write.status)
            responses = json.dumps(
                [health.body, doctor.body, resume.body, invalid.body, write.body]
            )
            self.assertNotIn(DEVICE_CREDENTIAL, responses)

    def test_audit_v2_contains_only_sanitized_event_codes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            ledger_path = root / "audit.jsonl"
            decision = BindDecision(
                "8.8.8.8",
                "127.0.0.1",
                "loopback",
                True,
                "forbidden_public",
            )
            core = self._core(
                root,
                ledger_path=ledger_path,
                rate_limit=1,
                decision=decision,
            )
            core.handle("GET", "/health", client_id="missing")
            core.handle("GET", "/health", client_id="missing")
            core.control.set_kill_switch(True)

            payload = ledger_path.read_text(encoding="utf-8")
            self.assertNotIn(DEVICE_CREDENTIAL, payload)
            self.assertNotIn("Bearer", payload)
            verification = ExecutionAuditLedger(ledger_path).verify()
            self.assertTrue(verification.valid)
            records = [json.loads(line) for line in payload.splitlines()]
            self.assertTrue(all(record["schema_version"] == 2 for record in records))
            reasons = {
                reason
                for record in records
                for reason in record["reason_codes"]
            }
            self.assertTrue(
                {
                    "server_start",
                    "forbidden_public",
                    "auth_missing",
                    "rate_limit",
                    "kill_switch_active",
                }
                <= reasons
            )

    def _core(
        self,
        root: Path,
        *,
        rate_limit: int = 100,
        ledger_path: Path | None = None,
        decision: BindDecision | None = None,
    ) -> ApiCore:
        ledger = ExecutionAuditLedger(ledger_path) if ledger_path else None
        return ApiCore(
            token=DEVICE_CREDENTIAL,
            bind_decision=decision
            or BindDecision(
                "127.0.0.1", "127.0.0.1", "loopback", False, "loopback"
            ),
            memory_root=root,
            doctor_handler=lambda: {"overall_status": "ok", "checks": []},
            rate_limit_requests=rate_limit,
            rate_limit_window_seconds=60,
            audit_ledger=ledger,
            clock=lambda: 10.0,
        )

    @staticmethod
    def _headers() -> dict[str, str]:
        return {"Authorization": f"Bearer {DEVICE_CREDENTIAL}"}


if __name__ == "__main__":
    unittest.main()
