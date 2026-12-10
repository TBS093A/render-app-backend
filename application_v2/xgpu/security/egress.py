"""Deny-by-default executor egress guard, target scope enforcement, and DNS/redirect validation (SEC03 / CI05).

Security invariants:
- Executors have deny-by-default egress with separate explicit channels for:
  1. Engagement / workload targets (``TARGET``)
  2. Model / LLM brokers (``MODEL_BROKER``)
  3. Platform services such as object storage / telemetry (``PLATFORM_SERVICE``)
- Cloud metadata endpoints (AWS/GCP/Azure/OpenStack IMDSv1/v2), link-local addresses, and
  control-plane management hosts are unconditionally blocked regardless of user allowlists.
- DNS resolution is verified both at initial resolution AND on every HTTP redirect / connection
  attempt (mitigating DNS rebinding and open-redirect SSRF).
"""

from __future__ import annotations

import enum
import ipaddress
import socket
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import urljoin, urlparse

IpAddr = ipaddress.IPv4Address | ipaddress.IPv6Address
IpNet = ipaddress.IPv4Network | ipaddress.IPv6Network
DnsResolver = Callable[[str], list[str]]

# Non-overridable cloud metadata hostnames and networks (AWS, GCP, Azure, ECS, IMDSv2).
BLOCKED_METADATA_HOSTS: frozenset[str] = frozenset(
    {
        "metadata.google.internal",
        "metadata.goog",
        "metadata",
        "instance-data",
        "169.254.169.254",
        "169.254.170.2",
        "fd00:ec2::254",
    }
)

BLOCKED_METADATA_NETWORKS: tuple[IpNet, ...] = (
    ipaddress.ip_network("169.254.0.0/16"),  # IPv4 link-local & cloud IMDS
    ipaddress.ip_network("fe80::/10"),  # IPv6 link-local
    ipaddress.ip_network("fd00:ec2::254/128"),  # AWS IPv6 IMDS
)

ALLOWED_SCHEMES: frozenset[str] = frozenset({"http", "https"})


class EgressChannel(str, enum.Enum):
    TARGET = "target"
    MODEL_BROKER = "model_broker"
    PLATFORM_SERVICE = "platform_service"


class EgressDeniedError(PermissionError):
    """Raised when an executor attempts an unauthorized egress connection or redirect."""

    def __init__(self, reason: str, *, code: str = "egress_denied") -> None:
        super().__init__(reason)
        self.code = code
        self.reason = reason


@dataclass(frozen=True)
class ResolvedDestination:
    url: str
    scheme: str
    host: str
    port: int
    resolved_ips: tuple[str, ...]
    channel: EgressChannel


@dataclass(frozen=True)
class EgressPolicy:
    """Deny-by-default egress policy bound to a single project and execution context (SEC03)."""

    project_id: int
    allowed_targets: tuple[str, ...] = ()  # exact hostnames or CIDRs
    allowed_model_brokers: tuple[str, ...] = ()
    allowed_platform_services: tuple[str, ...] = ()
    control_plane_hosts: tuple[str, ...] = ("localhost", "127.0.0.1", "::1", "xgpu-api", "xgpu-core")
    control_plane_cidrs: tuple[str, ...] = ()
    block_private_by_default: bool = True

    def channel_allowlist(self, channel: EgressChannel) -> tuple[str, ...]:
        if channel == EgressChannel.TARGET:
            return self.allowed_targets
        if channel == EgressChannel.MODEL_BROKER:
            return self.allowed_model_brokers
        if channel == EgressChannel.PLATFORM_SERVICE:
            return self.allowed_platform_services
        return ()


def _default_dns_resolver(host: str) -> list[str]:
    try:
        ipaddress.ip_address(host)
        return [host]
    except ValueError:
        pass
    infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    ips: list[str] = []
    for _family, _type, _proto, _canon, sockaddr in infos:
        ip = sockaddr[0]
        if ip not in ips:
            ips.append(ip)
    return ips


def _parse_ip(raw: str) -> IpAddr:
    return ipaddress.ip_address(raw.strip("[]"))


def _matches_allowlist_entry(host: str, resolved_ips: list[IpAddr], entry: str) -> bool:
    entry_norm = entry.strip().lower()
    if not entry_norm:
        return False
    # CIDR match against resolved IPs
    if "/" in entry_norm:
        try:
            net = ipaddress.ip_network(entry_norm, strict=False)
            return bool(resolved_ips) and all(ip in net for ip in resolved_ips)
        except ValueError:
            return False
    # Exact IP literal
    try:
        allowed_ip = ipaddress.ip_address(entry_norm)
        return bool(resolved_ips) and all(ip == allowed_ip for ip in resolved_ips)
    except ValueError:
        pass
    # Exact hostname match (never blind wildcard "*")
    return host.lower() == entry_norm


class EgressGuard:
    """Enforces deny-by-default egress policy at DNS resolution, connect, and HTTP redirect time (SEC03)."""

    def __init__(self, policy: EgressPolicy, *, dns_resolver: DnsResolver | None = None) -> None:
        self.policy = policy
        self._resolve = dns_resolver or _default_dns_resolver
        self._cp_hosts = frozenset(h.strip().lower() for h in policy.control_plane_hosts if h.strip())
        self._cp_nets = tuple(
            ipaddress.ip_network(cidr.strip(), strict=False)
            for cidr in policy.control_plane_cidrs
            if cidr.strip()
        )

    def _assert_not_forbidden(self, host: str, resolved_ips: list[IpAddr]) -> None:
        host_l = host.lower()
        if host_l in BLOCKED_METADATA_HOSTS:
            raise EgressDeniedError(f"Cloud metadata host {host!r} is unconditionally blocked", code="metadata_blocked")
        if host_l in self._cp_hosts:
            raise EgressDeniedError(
                f"Control plane host {host!r} is unconditionally blocked from executors",
                code="control_plane_blocked",
            )
        for ip in resolved_ips:
            for meta_net in BLOCKED_METADATA_NETWORKS:
                if ip in meta_net:
                    raise EgressDeniedError(
                        f"Resolved IP {ip} falls inside blocked cloud metadata/link-local range {meta_net}",
                        code="metadata_blocked",
                    )
            if ip.is_loopback or ip.is_unspecified or ip.is_multicast:
                raise EgressDeniedError(
                    f"Resolved IP {ip} is loopback/unspecified/multicast and blocked",
                    code="control_plane_blocked",
                )
            for cp_net in self._cp_nets:
                if ip in cp_net:
                    raise EgressDeniedError(
                        f"Resolved IP {ip} falls inside control-plane network {cp_net}",
                        code="control_plane_blocked",
                    )

    def validate_url(
        self,
        url: str,
        *,
        channel: EgressChannel = EgressChannel.TARGET,
        project_id: int | None = None,
    ) -> ResolvedDestination:
        """Validate ``url`` against ``channel`` policy and current DNS resolution."""
        if project_id is not None and project_id != self.policy.project_id:
            raise EgressDeniedError(
                f"Cross-project egress denied: policy project {self.policy.project_id} != {project_id}",
                code="cross_project_egress",
            )
        parsed = urlparse(url)
        scheme = (parsed.scheme or "").lower()
        if scheme not in ALLOWED_SCHEMES:
            raise EgressDeniedError(f"Disallowed URL scheme {scheme!r}", code="disallowed_scheme")
        host = (parsed.hostname or "").strip().lower()
        if not host:
            raise EgressDeniedError("URL is missing hostname", code="invalid_url")
        port = parsed.port or (443 if scheme == "https" else 80)

        # Check hostname before DNS
        self._assert_not_forbidden(host, [])

        try:
            raw_ips = self._resolve(host)
        except OSError as exc:
            raise EgressDeniedError(f"DNS resolution failed for {host!r}: {exc}", code="dns_failed") from exc
        if not raw_ips:
            raise EgressDeniedError(f"DNS returned no addresses for {host!r}", code="dns_empty")

        resolved_ips = [_parse_ip(raw) for raw in raw_ips]
        # Re-check EVERY resolved IP against metadata & control plane
        self._assert_not_forbidden(host, resolved_ips)

        allowlist = self.policy.channel_allowlist(channel)
        if not any(_matches_allowlist_entry(host, resolved_ips, entry) for entry in allowlist):
            raise EgressDeniedError(
                f"Host {host!r} ({[str(i) for i in resolved_ips]}) is not in allowed {channel.value} scope",
                code="target_out_of_scope",
            )

        if self.policy.block_private_by_default:
            # Private IPs are allowed ONLY if explicitly listed via CIDR or IP literal in allowlist.
            explicit_cidr_or_ip = any(
                ("/" in e or _is_ip_literal(e)) and _matches_allowlist_entry(host, resolved_ips, e) for e in allowlist
            )
            if not explicit_cidr_or_ip:
                for ip in resolved_ips:
                    if ip.is_private or ip.is_reserved:
                        raise EgressDeniedError(
                            f"Host {host!r} resolved to non-public IP {ip} without explicit CIDR allowlist (DNS rebinding blocked)",
                            code="dns_rebinding_blocked",
                        )

        return ResolvedDestination(
            url=url,
            scheme=scheme,
            host=host,
            port=port,
            resolved_ips=tuple(str(ip) for ip in resolved_ips),
            channel=channel,
        )

    def validate_redirect(
        self,
        source_url: str,
        location: str,
        *,
        channel: EgressChannel = EgressChannel.TARGET,
        project_id: int | None = None,
    ) -> ResolvedDestination:
        """Re-validate an HTTP redirect target against egress & DNS rules (blocks SSRF redirects, CI05)."""
        target_url = urljoin(source_url, location)
        return self.validate_url(target_url, channel=channel, project_id=project_id)

    def validate_connect_ip(
        self,
        expected: ResolvedDestination,
        actual_ip: str,
    ) -> None:
        """Verify connect-time IP matches resolution-time pinned IPs (prevents TOCTOU DNS rebinding, SEC03)."""
        ip_obj = _parse_ip(actual_ip)
        self._assert_not_forbidden(expected.host, [ip_obj])
        if str(ip_obj) not in expected.resolved_ips:
            raise EgressDeniedError(
                f"Connect-time IP {actual_ip} for {expected.host!r} diverged from pinned DNS {expected.resolved_ips}",
                code="dns_rebinding_blocked",
            )


def _is_ip_literal(entry: str) -> bool:
    try:
        ipaddress.ip_address(entry.strip())
        return True
    except ValueError:
        return False
