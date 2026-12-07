"""What an hour on a node costs, in credits. Pure, so the price list is testable on its own.

A GPU task gets every GPU of its node (the agent passes ``--gpus all``), so it pays per GPU of
the node; a CPU task pays the CPU rate. The node's owner earns ``provider_share`` of what other
users pay; the rest is the platform's. Work on one's own nodes is free.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

CENT = Decimal("0.0001")


@dataclass(frozen=True)
class Rates:
    gpu_hour: Decimal  # per GPU of the node
    cpu_hour: Decimal  # per task without a GPU
    provider_share: Decimal  # 0..1 of the price, to the node's owner

    def hourly(self, *, gpu_task: bool, node_gpus: int) -> Decimal:
        return self.gpu_hour * max(1, node_gpus) if gpu_task else self.cpu_hour


def charge(hourly: Decimal, seconds: float) -> Decimal:
    return (hourly * Decimal(str(seconds)) / Decimal(3600)).quantize(CENT, rounding=ROUND_HALF_UP)


def earning(price: Decimal, rates: Rates) -> Decimal:
    return (price * rates.provider_share).quantize(CENT, rounding=ROUND_HALF_UP)
