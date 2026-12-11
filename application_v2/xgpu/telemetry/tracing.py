"""W3C Trace Context (traceparent) propagation and automatic span recording across API -> Scheduler -> Agent."""

from __future__ import annotations

import re
import secrets
from contextvars import ContextVar, Token
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from xgpu.telemetry.ports import TraceSpan

_TRACEPARENT_RE = re.compile(r"^([0-9a-f]{2})-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})$")


@dataclass(frozen=True)
class TraceContext:
    trace_id: str
    span_id: str
    parent_span_id: str | None = None
    flags: str = "01"

    @property
    def traceparent(self) -> str:
        return format_traceparent(self.trace_id, self.span_id, self.flags)


_current_trace: ContextVar[TraceContext | None] = ContextVar("xgpu_trace_context", default=None)


def new_trace_id() -> str:
    return secrets.token_hex(16)


def new_span_id() -> str:
    return secrets.token_hex(8)


def format_traceparent(trace_id: str, span_id: str, flags: str = "01") -> str:
    return f"00-{trace_id.lower()}-{span_id.lower()}-{flags.lower()}"


def parse_traceparent(header: str | None) -> tuple[str, str, str] | None:
    """Parse a W3C ``traceparent`` header into ``(trace_id, parent_span_id, flags)`` or None."""
    if not header:
        return None
    m = _TRACEPARENT_RE.match(header.strip().lower())
    if not m:
        return None
    version, trace_id, span_id, flags = m.groups()
    if version == "ff" or trace_id == "0" * 32 or span_id == "0" * 16:
        return None
    return trace_id, span_id, flags


def start_trace_from_header(header: str | None) -> TraceContext:
    parsed = parse_traceparent(header)
    if parsed is not None:
        trace_id, parent_span_id, flags = parsed
        return TraceContext(
            trace_id=trace_id,
            span_id=new_span_id(),
            parent_span_id=parent_span_id,
            flags=flags,
        )
    return TraceContext(trace_id=new_trace_id(), span_id=new_span_id(), parent_span_id=None, flags="01")


def child_context(parent_traceparent: str | None) -> TraceContext | None:
    """Derive a child span context preserving ``trace_id`` from a stored W3C ``traceparent``."""
    parsed = parse_traceparent(parent_traceparent)
    if parsed is None:
        return None
    trace_id, parent_span_id, flags = parsed
    return TraceContext(
        trace_id=trace_id,
        span_id=new_span_id(),
        parent_span_id=parent_span_id,
        flags=flags,
    )


def get_trace_context() -> TraceContext | None:
    return _current_trace.get()


def set_trace_context(ctx: TraceContext | None) -> Token:
    return _current_trace.set(ctx)


def reset_trace_context(token: Token) -> None:
    _current_trace.reset(token)


def record_span(
    store: Any | None,
    *,
    trace_id: str,
    span_id: str,
    parent_span_id: str | None,
    service: str,
    name: str,
    project_id: int | None,
    status: str = "OK",
    attributes: dict[str, Any] | None = None,
    started_at: datetime | None = None,
    duration_ms: float = 0.0,
) -> TraceSpan | None:
    """Best-effort durable span recording (never breaks the control-plane hot path)."""
    if store is None:
        return None
    span = TraceSpan(
        trace_id=trace_id,
        span_id=span_id,
        parent_span_id=parent_span_id,
        service=service,
        name=name,
        project_id=project_id,
        status=status,
        attributes=dict(attributes or {}),
        started_at=started_at or datetime.now(timezone.utc),
        duration_ms=max(0.0, float(duration_ms)),
    )
    try:
        store.append_span(span)
    except Exception:
        return None
    return span
