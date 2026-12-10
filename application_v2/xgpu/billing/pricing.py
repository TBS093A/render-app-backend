"""Allocation-based pricing and rate-card matching (pure domain logic, B01).

Charges strictly for the devices actually reserved by the attempt (``allocated_gpus`` from
DeviceLease / ``attempt.allocated_gpu_uuids``) rather than every GPU physically present on the
host, while keeping backward compatibility with the global default ``Rates`` price list.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

CENT = Decimal("0.0001")
ZERO = Decimal("0.0000")


@dataclass(frozen=True)
class Rates:
    gpu_hour: Decimal  # per GPU-hour
    cpu_hour: Decimal  # per CPU task-hour
    provider_share: Decimal  # 0..1 of the user price, to the node's owner

    def hourly(self, *, gpu_task: bool, node_gpus: int) -> Decimal:
        return self.gpu_hour * max(1, node_gpus) if gpu_task else self.cpu_hour


@dataclass(frozen=True)
class RateCardCandidate:
    """Plain value object describing an active RateCard for pure matching."""

    id: int
    version: int
    pool_id: int | None
    provider_user_id: int | None
    gpu_sku: str | None
    user_gpu_hour: Decimal
    user_cpu_hour: Decimal
    provider_gpu_hour: Decimal
    provider_cpu_hour: Decimal


@dataclass(frozen=True)
class ResolvedRate:
    """Resolved rate snapshot separating user charge from provider cost (B01)."""

    rate_card_id: int | None
    rate_card_version: int
    gpu_sku: str | None
    pool_id: int | None
    user_gpu_hour: Decimal
    user_cpu_hour: Decimal
    provider_gpu_hour: Decimal
    provider_cpu_hour: Decimal


def charge(hourly: Decimal, seconds: float) -> Decimal:
    return (hourly * Decimal(str(seconds)) / Decimal(3600)).quantize(CENT, rounding=ROUND_HALF_UP)


def earning(price: Decimal, rates: Rates) -> Decimal:
    return (price * rates.provider_share).quantize(CENT, rounding=ROUND_HALF_UP)


def resolve_rate(
    cards: Sequence[RateCardCandidate],
    *,
    pool_id: int | None,
    provider_user_id: int | None,
    gpu_names: Sequence[str],
    fallback: Rates,
) -> ResolvedRate:
    """Pick the most specific active RateCard matching (pool, provider, gpu_sku), or global fallback."""
    lowered_names = [n.lower() for n in gpu_names if n]
    best_card: RateCardCandidate | None = None
    best_rank = (-1, -1, -1)

    for card in cards:
        if card.pool_id is not None and card.pool_id != pool_id:
            continue
        if card.provider_user_id is not None and card.provider_user_id != provider_user_id:
            continue
        if card.gpu_sku is not None:
            sku = card.gpu_sku.lower()
            if not any(sku in name for name in lowered_names):
                continue
        # Specificity score: provider + pool + sku match count, then higher version, then id
        specificity = (
            (4 if card.provider_user_id is not None else 0)
            + (2 if card.pool_id is not None else 0)
            + (1 if card.gpu_sku is not None else 0)
        )
        rank = (specificity, card.version, card.id)
        if rank > best_rank:
            best_rank = rank
            best_card = card

    if best_card is not None:
        return ResolvedRate(
            rate_card_id=best_card.id,
            rate_card_version=best_card.version,
            gpu_sku=best_card.gpu_sku,
            pool_id=best_card.pool_id,
            user_gpu_hour=best_card.user_gpu_hour,
            user_cpu_hour=best_card.user_cpu_hour,
            provider_gpu_hour=best_card.provider_gpu_hour,
            provider_cpu_hour=best_card.provider_cpu_hour,
        )

    return ResolvedRate(
        rate_card_id=None,
        rate_card_version=0,
        gpu_sku=gpu_names[0] if gpu_names else None,
        pool_id=pool_id,
        user_gpu_hour=fallback.gpu_hour,
        user_cpu_hour=fallback.cpu_hour,
        provider_gpu_hour=(fallback.gpu_hour * fallback.provider_share).quantize(CENT, rounding=ROUND_HALF_UP),
        provider_cpu_hour=(fallback.cpu_hour * fallback.provider_share).quantize(CENT, rounding=ROUND_HALF_UP),
    )


def compute_slice_amounts(
    rate: ResolvedRate,
    *,
    gpu_task: bool,
    allocated_gpus: int,
    seconds: float,
) -> tuple[Decimal, Decimal, Decimal]:
    """Return ``(user_charge, provider_cost, platform_margin)`` for one allocated usage slice."""
    if seconds <= 0:
        return ZERO, ZERO, ZERO
    if gpu_task:
        units = Decimal(max(1, allocated_gpus))
        user_hourly = rate.user_gpu_hour * units
        provider_hourly = rate.provider_gpu_hour * units
    else:
        user_hourly = rate.user_cpu_hour
        provider_hourly = rate.provider_cpu_hour
    user_amount = charge(user_hourly, seconds)
    provider_amount = charge(provider_hourly, seconds)
    margin = (user_amount - provider_amount).quantize(CENT, rounding=ROUND_HALF_UP)
    return user_amount, provider_amount, margin
