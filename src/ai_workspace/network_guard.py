"""Fail-closed network binding policy for the optional local API."""

from __future__ import annotations

from dataclasses import dataclass
import ipaddress
import json
import platform
import re
import subprocess
import time
from typing import Protocol


LOOPBACK_HOST = "127.0.0.1"
TAILSCALE_NETWORK = ipaddress.ip_network("100.64.0.0/10")
SAFE_INTERFACE_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_. -]{0,63}$")


@dataclass(frozen=True, slots=True)
class TunnelVerification:
    """Sanitized tunnel state returned by a verifier."""

    active: bool
    authenticated: bool
    address_matches: bool
    interface: str | None = None
    reason: str = "unavailable"


@dataclass(frozen=True, slots=True)
class BindDecision:
    """Effective binding after applying the fail-safe policy."""

    requested_host: str
    effective_host: str
    mode: str
    degraded: bool
    reason: str

    def to_dict(self) -> dict[str, object]:
        return {
            "requested_host": self.requested_host,
            "effective_host": self.effective_host,
            "mode": self.mode,
            "degraded": self.degraded,
            "reason": self.reason,
        }


class TunnelVerifier(Protocol):
    def verify(
        self, host: str, *, wireguard_interface: str | None
    ) -> TunnelVerification: ...


class SystemTunnelVerifier:
    """Verify Tailscale or WireGuard using bounded local commands only."""

    def __init__(self, *, timeout_seconds: float = 3.0) -> None:
        self.timeout_seconds = timeout_seconds

    def verify(
        self, host: str, *, wireguard_interface: str | None
    ) -> TunnelVerification:
        address = ipaddress.ip_address(host)
        if address in TAILSCALE_NETWORK:
            return self._verify_tailscale(host)
        if wireguard_interface:
            return self._verify_wireguard(host, wireguard_interface)
        return TunnelVerification(False, False, False, reason="unsupported_tunnel")

    def _verify_tailscale(self, host: str) -> TunnelVerification:
        try:
            result = subprocess.run(
                ["tailscale", "status", "--json"],
                check=False,
                capture_output=True,
                text=True,
                timeout=self.timeout_seconds,
            )
            payload = json.loads(result.stdout) if result.returncode == 0 else {}
            self_state = payload.get("Self", {})
            addresses = self_state.get("TailscaleIPs", [])
            active = payload.get("BackendState") == "Running"
            authenticated = bool(self_state.get("Online"))
            matches = host in addresses
        except (OSError, subprocess.SubprocessError, json.JSONDecodeError, TypeError):
            return TunnelVerification(False, False, False, reason="verification_failed")
        reason = "verified" if active and authenticated and matches else "tunnel_unavailable"
        return TunnelVerification(active, authenticated, matches, "tailscale0", reason)

    def _verify_wireguard(
        self, host: str, interface: str
    ) -> TunnelVerification:
        if not SAFE_INTERFACE_PATTERN.fullmatch(interface):
            return TunnelVerification(False, False, False, reason="invalid_interface")
        try:
            result = subprocess.run(
                ["wg", "show", interface, "latest-handshakes"],
                check=False,
                capture_output=True,
                text=True,
                timeout=self.timeout_seconds,
            )
            handshakes = [
                int(line.rsplit("\t", 1)[-1])
                for line in result.stdout.splitlines()
                if line.strip() and line.rsplit("\t", 1)[-1].isdigit()
            ]
            active = result.returncode == 0
            authenticated = any(
                timestamp > 0 and time.time() - timestamp <= 180
                for timestamp in handshakes
            )
            matches = active and _interface_has_address(interface, host, self.timeout_seconds)
        except (OSError, subprocess.SubprocessError, ValueError):
            return TunnelVerification(False, False, False, reason="verification_failed")
        reason = "verified" if active and authenticated and matches else "tunnel_unavailable"
        return TunnelVerification(active, authenticated, matches, interface, reason)


def resolve_bind_host(
    requested_host: str,
    *,
    allow_private_tunnel: bool,
    wireguard_interface: str | None = None,
    verifier: TunnelVerifier | None = None,
) -> BindDecision:
    """Return a safe effective host; every uncertain case falls back to loopback."""

    try:
        address = ipaddress.ip_address(requested_host)
    except ValueError:
        return _loopback_decision(requested_host, "invalid_host")
    if requested_host == LOOPBACK_HOST:
        return BindDecision(requested_host, LOOPBACK_HOST, "loopback", False, "loopback")
    if address.is_unspecified:
        return _loopback_decision(requested_host, "forbidden_wildcard")
    if address.is_loopback:
        return _loopback_decision(requested_host, "noncanonical_loopback")
    if address.is_multicast or address.is_link_local or address.is_reserved:
        return _loopback_decision(requested_host, "forbidden_address")
    if address.version != 4:
        return _loopback_decision(requested_host, "forbidden_address")

    is_tailscale = address in TAILSCALE_NETWORK
    explicit_wireguard = bool(wireguard_interface)
    if wireguard_interface and not SAFE_INTERFACE_PATTERN.fullmatch(
        wireguard_interface
    ):
        return _loopback_decision(requested_host, "invalid_interface")
    if not is_tailscale and not explicit_wireguard:
        reason = "forbidden_lan" if address.is_private else "forbidden_public"
        return _loopback_decision(requested_host, reason)
    if not is_tailscale and not address.is_private:
        return _loopback_decision(requested_host, "forbidden_public")
    if not allow_private_tunnel:
        return _loopback_decision(requested_host, "private_tunnel_disabled")

    checker = verifier or SystemTunnelVerifier()
    try:
        status = checker.verify(
            requested_host, wireguard_interface=wireguard_interface or None
        )
    except Exception:
        return _loopback_decision(requested_host, "verification_failed")
    interface_matches = is_tailscale or status.interface == wireguard_interface
    if not (
        status.active
        and status.authenticated
        and status.address_matches
        and interface_matches
    ):
        return _loopback_decision(requested_host, _safe_reason(status.reason))
    return BindDecision(
        requested_host,
        requested_host,
        "private_tunnel",
        False,
        "verified_private_tunnel",
    )


def _loopback_decision(requested_host: str, reason: str) -> BindDecision:
    return BindDecision(
        requested_host,
        LOOPBACK_HOST,
        "loopback",
        requested_host != LOOPBACK_HOST,
        _safe_reason(reason),
    )


def _safe_reason(reason: str) -> str:
    allowed = {
        "forbidden_address",
        "forbidden_lan",
        "forbidden_public",
        "forbidden_wildcard",
        "invalid_host",
        "invalid_interface",
        "noncanonical_loopback",
        "private_tunnel_disabled",
        "tunnel_unavailable",
        "unsupported_tunnel",
        "verification_failed",
    }
    return reason if reason in allowed else "tunnel_unavailable"


def _interface_has_address(interface: str, host: str, timeout: float) -> bool:
    system = platform.system()
    try:
        if system == "Windows":
            command = [
                "netsh",
                "interface",
                "ip",
                "show",
                "addresses",
                f"name={interface}",
            ]
            result = subprocess.run(
                command,
                check=False,
                capture_output=True,
                text=True,
                timeout=timeout,
            )
            return result.returncode == 0 and host in result.stdout
        result = subprocess.run(
            ["ip", "-j", "address", "show", "dev", interface],
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        payload = json.loads(result.stdout) if result.returncode == 0 else []
        return any(
            item.get("local") == host
            for adapter in payload
            for item in adapter.get("addr_info", [])
        )
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError, TypeError):
        return False
