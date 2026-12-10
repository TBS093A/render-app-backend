"""Pure domain GPU hardware health evaluation, XID/ECC fault detection, and Attempt correlation (O01).

Never fabricates zero values for unsupported sensors: unavailable fields stay ``None`` and are
listed explicitly in ``unsupported_metrics``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

# NVIDIA DCGM critical XID error codes warranting immediate node quarantine (O01 + S05).
CRITICAL_XID_CODES: frozenset[int] = frozenset({31, 43, 45, 48, 63, 64, 74, 79, 94, 95})
THERMAL_CRITICAL_C: float = 95.0


@dataclass(frozen=True)
class DeviceHealthSample:
    device_uuid: str
    device_index: int = 0
    device_name: str = "GPU"
    gpu_util_pct: float | None = None
    memory_used_mb: int | None = None
    memory_total_mb: int | None = None
    temperature_c: float | None = None
    power_watts: float | None = None
    xid_errors: tuple[int, ...] = ()
    ecc_uncorrected: int = 0
    throttled: bool = False
    unsupported_metrics: tuple[str, ...] = ()
    sampled_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    def to_dict(self) -> dict[str, Any]:
        return {
            "device_uuid": self.device_uuid,
            "device_index": self.device_index,
            "device_name": self.device_name,
            "gpu_util_pct": self.gpu_util_pct,
            "memory_used_mb": self.memory_used_mb,
            "memory_total_mb": self.memory_total_mb,
            "temperature_c": self.temperature_c,
            "power_watts": self.power_watts,
            "xid_errors": list(self.xid_errors),
            "ecc_uncorrected": self.ecc_uncorrected,
            "throttled": self.throttled,
            "unsupported_metrics": list(self.unsupported_metrics),
            "sampled_at": self.sampled_at.isoformat(),
        }


@dataclass(frozen=True)
class HardwareAlert:
    alert_id: str
    server_id: int
    project_id: int | None
    device_uuid: str | None
    attempt_id: int | None
    severity: str  # "WARNING" | "CRITICAL"
    category: str  # "gpu_hardware_fault" | "capacity_shortage" | "scheduler_failure" | "buffer_overflow"
    code: str
    detail: str
    occurred_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    def to_dict(self) -> dict[str, Any]:
        return {
            "alert_id": self.alert_id,
            "server_id": self.server_id,
            "project_id": self.project_id,
            "device_uuid": self.device_uuid,
            "attempt_id": self.attempt_id,
            "severity": self.severity,
            "category": self.category,
            "code": self.code,
            "detail": self.detail,
            "occurred_at": self.occurred_at.isoformat(),
        }


def evaluate_gpu_health(
    *,
    server_id: int,
    project_id: int | None,
    samples: list[DeviceHealthSample],
    active_leases_by_uuid: dict[str, int],
    thermal_critical_c: float = THERMAL_CRITICAL_C,
) -> list[HardwareAlert]:
    """Inspect per-device GPU telemetry and emit structured alerts correlated with active Attempt leases (O01)."""
    import uuid

    alerts: list[HardwareAlert] = []
    for sample in samples:
        attempt_id = active_leases_by_uuid.get(sample.device_uuid)
        critical_xids = [code for code in sample.xid_errors if code in CRITICAL_XID_CODES]
        if critical_xids:
            alerts.append(
                HardwareAlert(
                    alert_id=str(uuid.uuid4()),
                    server_id=server_id,
                    project_id=project_id,
                    device_uuid=sample.device_uuid,
                    attempt_id=attempt_id,
                    severity="CRITICAL",
                    category="gpu_hardware_fault",
                    code=f"XID_{critical_xids[0]}",
                    detail=(
                        f"Critical GPU XID error(s) {critical_xids} on device {sample.device_uuid} "
                        f"(index {sample.device_index})"
                    ),
                    occurred_at=sample.sampled_at,
                )
            )
        if sample.ecc_uncorrected > 0:
            alerts.append(
                HardwareAlert(
                    alert_id=str(uuid.uuid4()),
                    server_id=server_id,
                    project_id=project_id,
                    device_uuid=sample.device_uuid,
                    attempt_id=attempt_id,
                    severity="CRITICAL",
                    category="gpu_hardware_fault",
                    code="ECC_UNCORRECTED",
                    detail=(
                        f"{sample.ecc_uncorrected} uncorrected ECC memory error(s) on device {sample.device_uuid}"
                    ),
                    occurred_at=sample.sampled_at,
                )
            )
        if sample.temperature_c is not None and sample.temperature_c >= thermal_critical_c:
            alerts.append(
                HardwareAlert(
                    alert_id=str(uuid.uuid4()),
                    server_id=server_id,
                    project_id=project_id,
                    device_uuid=sample.device_uuid,
                    attempt_id=attempt_id,
                    severity="CRITICAL",
                    category="gpu_hardware_fault",
                    code="THERMAL_CRITICAL",
                    detail=f"GPU temperature {sample.temperature_c}C exceeded threshold {thermal_critical_c}C on {sample.device_uuid}",
                    occurred_at=sample.sampled_at,
                )
            )
        elif sample.throttled:
            alerts.append(
                HardwareAlert(
                    alert_id=str(uuid.uuid4()),
                    server_id=server_id,
                    project_id=project_id,
                    device_uuid=sample.device_uuid,
                    attempt_id=attempt_id,
                    severity="WARNING",
                    category="gpu_hardware_fault",
                    code="PERFORMANCE_THROTTLED",
                    detail=f"GPU clock/power throttling detected on device {sample.device_uuid}",
                    occurred_at=sample.sampled_at,
                )
            )
    return alerts
