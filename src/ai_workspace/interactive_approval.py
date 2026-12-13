"""Fail-closed terminal approval backed by the existing HMAC authority."""

from __future__ import annotations

from dataclasses import dataclass
import sys
from typing import TextIO

from .approval_records import ApprovalAuthority, ApprovalRecord, ApprovalScope


CONFIRMATION = "APPROVE"
DEFAULT_TTL_MINUTES = 5


@dataclass(slots=True)
class InteractiveApproval:
    """Issue short-lived approvals without persisting prompts or key material."""

    authority: ApprovalAuthority
    input_stream: TextIO | None = None
    output_stream: TextIO | None = None
    expires_in_minutes: int = DEFAULT_TTL_MINUTES

    def request(self, scope: ApprovalScope, reason: str) -> ApprovalRecord | None:
        input_stream = self.input_stream or sys.stdin
        output_stream = self.output_stream or sys.stderr
        explicitly_injected = self.input_stream is not None
        if not explicitly_injected and not input_stream.isatty():
            return None

        self._write_summary(output_stream, scope, reason)
        try:
            output_stream.write(
                f"Type {CONFIRMATION} to approve this exact execution: "
            )
            output_stream.flush()
            response = input_stream.readline()
        except (EOFError, KeyboardInterrupt):
            output_stream.write("\nInteractive approval denied.\n")
            output_stream.flush()
            return None
        if response == "" or response.strip() != CONFIRMATION:
            output_stream.write("Interactive approval denied.\n")
            output_stream.flush()
            return None
        return self.authority.issue(
            scope,
            "interactive-cli",
            expires_in_minutes=self.expires_in_minutes,
        )

    @staticmethod
    def _write_summary(
        output_stream: TextIO, scope: ApprovalScope, reason: str
    ) -> None:
        output_stream.write(
            "Interactive approval required\n"
            f"  task_id: {scope.task_id}\n"
            f"  branch: {scope.branch}\n"
            f"  provider: {scope.provider}\n"
            f"  mode: {scope.mode}\n"
            "  classification: "
            f"risk={scope.risk}, scope={scope.scope}, depth={scope.depth}, "
            f"critical={str(scope.critical).lower()}\n"
            f"  capabilities: {', '.join(scope.capabilities) or '(none)'}\n"
            "  estimate: "
            f"input_tokens={scope.estimated_input_tokens}, "
            f"output_tokens={scope.estimated_output_tokens}, "
            f"cost_usd={scope.estimated_cost_usd}\n"
            f"  reason: {reason}\n"
            f"  prompt_sha256: {scope.task_sha256}\n"
        )
        output_stream.flush()
