"""Project-scoped SecretBroker with canary leak prevention across logs, telemetry, and external sinks (SEC03 / CI06)."""

from __future__ import annotations

from dataclasses import dataclass

from xgpu.secrets.masking import mask_text
from xgpu.security.egress import EgressChannel, EgressDeniedError, EgressGuard


class SecretAccessDeniedError(PermissionError):
    """Raised when a secret grant is used outside its authorized project, operation, or sink."""


@dataclass(frozen=True)
class ScopedSecretGrant:
    secret_ref: str
    project_id: int
    operation_id: str
    allowed_channels: tuple[EgressChannel, ...] = (EgressChannel.MODEL_BROKER, EgressChannel.PLATFORM_SERVICE)


class SecretBroker:
    """Issues project/operation-scoped secrets and redacts them from all logs, UI outputs, traces, and foreign sinks."""

    def __init__(self, egress_guard: EgressGuard) -> None:
        self._egress = egress_guard
        self._grants: dict[str, tuple[ScopedSecretGrant, str]] = {}
        self._registered_values: list[str] = []

    def register_grant(self, grant: ScopedSecretGrant, plaintext_value: str) -> None:
        if grant.project_id != self._egress.policy.project_id:
            raise SecretAccessDeniedError(
                f"Cannot bind secret {grant.secret_ref!r} from project {grant.project_id} "
                f"into broker for project {self._egress.policy.project_id}"
            )
        self._grants[grant.secret_ref] = (grant, plaintext_value)
        if plaintext_value and plaintext_value not in self._registered_values:
            self._registered_values.append(plaintext_value)

    def resolve_for_operation(self, secret_ref: str, *, project_id: int, operation_id: str) -> str:
        """Resolve secret value strictly inside its bound project & operation context."""
        entry = self._grants.get(secret_ref)
        if entry is None:
            raise SecretAccessDeniedError(f"Unknown secret reference {secret_ref!r}")
        grant, value = entry
        if grant.project_id != project_id or grant.operation_id != operation_id:
            raise SecretAccessDeniedError(
                f"Secret {secret_ref!r} is scoped to project={grant.project_id}, operation={grant.operation_id}"
            )
        return value

    def redact_output(self, text: str | None) -> str:
        """Mask all brokered secrets (including synthetic canary values) before logging, tracing, or UI emission."""
        if not text:
            return ""
        return mask_text(text, tuple(self._registered_values)) or ""

    def validate_outbound_request(
        self,
        *,
        sink_url: str,
        payload: str,
        channel: EgressChannel,
        project_id: int,
    ) -> None:
        """Block any outbound call to an unauthorized sink or leaking a secret into an unapproved channel (CI06)."""
        self._egress.validate_url(sink_url, channel=channel, project_id=project_id)
        for grant, value in self._grants.values():
            if value and value in payload and channel not in grant.allowed_channels:
                raise EgressDeniedError(
                    f"Secret {grant.secret_ref!r} cannot be transmitted over channel {channel.value!r}",
                    code="secret_exfiltration_blocked",
                )
