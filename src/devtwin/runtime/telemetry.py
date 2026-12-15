"""Telemetry providers: lightweight in-process counters/histograms + Prometheus export,
and an optional OpenTelemetry bridge with graceful fallback.
"""

from __future__ import annotations

import contextlib
import logging
import re
import time
from abc import ABC, abstractmethod
from collections.abc import Iterator
from typing import Any

log = logging.getLogger(__name__)

_METRIC_RE = re.compile(r"[^a-zA-Z0-9_:]")


def _sanitize_metric(name: str) -> str:
    clean = _METRIC_RE.sub("_", name)
    if not clean or clean[0].isdigit():
        clean = f"devtwin_{clean}"
    return clean


def _escape_label(value: Any) -> str:
    return str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _label_key(labels: dict[str, Any]) -> tuple[tuple[str, str], ...]:
    return tuple(sorted((_sanitize_metric(k), str(v)) for k, v in labels.items() if v is not None))


def _format_labels(pairs: tuple[tuple[str, str], ...]) -> str:
    if not pairs:
        return ""
    inner = ",".join(f'{k}="{_escape_label(v)}"' for k, v in pairs)
    return f"{{{inner}}}"


class TelemetryProvider(ABC):
    name: str = ""

    @abstractmethod
    def span(self, name: str, **attrs: Any) -> contextlib.AbstractContextManager[Any]:
        """Context manager measuring a logical operation."""

    @abstractmethod
    def inc(self, metric: str, value: float = 1.0, **labels: Any) -> None:
        """Increment a monotonic counter metric."""

    @abstractmethod
    def observe(self, metric: str, value: float, **labels: Any) -> None:
        """Record a numeric observation (duration, cost, size, etc.)."""

    @abstractmethod
    def render_prometheus(self) -> str:
        """Render current metrics in Prometheus text exposition format."""


class AuditTelemetryProvider(TelemetryProvider):
    """Default zero-dependency in-process telemetry provider with Prometheus text export."""

    name = "audit"

    def __init__(self, settings: dict[str, Any] | None = None, **_kwargs: Any) -> None:
        self.settings = settings or {}
        self._counters: dict[tuple[str, tuple[tuple[str, str], ...]], float] = {}
        self._obs_sum: dict[tuple[str, tuple[tuple[str, str], ...]], float] = {}
        self._obs_count: dict[tuple[str, tuple[tuple[str, str], ...]], int] = {}

    @contextlib.contextmanager
    def span(self, name: str, **attrs: Any) -> Iterator[dict[str, Any]]:
        metric_base = _sanitize_metric(name)
        start = time.monotonic()
        span_ctx: dict[str, Any] = {"name": name, "attrs": dict(attrs)}
        status = "ok"
        try:
            yield span_ctx
        except BaseException:
            status = "error"
            raise
        finally:
            elapsed = time.monotonic() - start
            self.inc(f"{metric_base}_total", status=status, **attrs)
            self.observe(f"{metric_base}_duration_seconds", elapsed, **attrs)

    def inc(self, metric: str, value: float = 1.0, **labels: Any) -> None:
        key = (_sanitize_metric(metric), _label_key(labels))
        self._counters[key] = self._counters.get(key, 0.0) + float(value)

    def observe(self, metric: str, value: float, **labels: Any) -> None:
        key = (_sanitize_metric(metric), _label_key(labels))
        self._obs_sum[key] = self._obs_sum.get(key, 0.0) + float(value)
        self._obs_count[key] = self._obs_count.get(key, 0) + 1

    def render_prometheus(self) -> str:
        lines: list[str] = []
        seen_types: set[str] = set()

        for (name, labels), val in sorted(self._counters.items()):
            if name not in seen_types:
                lines.append(f"# TYPE {name} counter")
                seen_types.add(name)
            lines.append(f"{name}{_format_labels(labels)} {val:g}")

        for (name, labels), total in sorted(self._obs_sum.items()):
            if name not in seen_types:
                lines.append(f"# TYPE {name} summary")
                seen_types.add(name)
            lbl = _format_labels(labels)
            lines.append(f"{name}_sum{lbl} {total:g}")
            lines.append(f"{name}_count{lbl} {self._obs_count[(name, labels)]}")

        return ("\n".join(lines) + "\n") if lines else ""


class OtelTelemetryProvider(AuditTelemetryProvider):
    """OpenTelemetry bridge that falls back gracefully to ``AuditTelemetryProvider`` if OTel is absent."""

    name = "otel"

    def __init__(self, settings: dict[str, Any] | None = None, **_kwargs: Any) -> None:
        super().__init__(settings)
        self._tracer: Any = None
        self._meter: Any = None
        self._otel_counters: dict[str, Any] = {}
        self._otel_histograms: dict[str, Any] = {}
        try:
            from opentelemetry import metrics as otel_metrics
            from opentelemetry import trace as otel_trace

            service = self.settings.get("service_name", "devtwin")
            self._tracer = otel_trace.get_tracer(service)
            self._meter = otel_metrics.get_meter(service)
        except ImportError:
            log.info("opentelemetry not installed; OtelTelemetryProvider falling back to in-process metrics")

    @contextlib.contextmanager
    def span(self, name: str, **attrs: Any) -> Iterator[Any]:
        if self._tracer is None:
            with super().span(name, **attrs) as ctx:
                yield ctx
            return
        with super().span(name, **attrs), self._tracer.start_as_current_span(name) as otel_span:
            for k, v in attrs.items():
                if v is not None:
                    otel_span.set_attribute(k, str(v))
            yield otel_span

    def inc(self, metric: str, value: float = 1.0, **labels: Any) -> None:
        super().inc(metric, value, **labels)
        if self._meter is not None:
            clean = _sanitize_metric(metric)
            counter = self._otel_counters.get(clean)
            if counter is None:
                counter = self._meter.create_counter(clean)
                self._otel_counters[clean] = counter
            counter.add(value, attributes={k: str(v) for k, v in labels.items() if v is not None})

    def observe(self, metric: str, value: float, **labels: Any) -> None:
        super().observe(metric, value, **labels)
        if self._meter is not None:
            clean = _sanitize_metric(metric)
            hist = self._otel_histograms.get(clean)
            if hist is None:
                hist = self._meter.create_histogram(clean)
                self._otel_histograms[clean] = hist
            hist.record(value, attributes={k: str(v) for k, v in labels.items() if v is not None})
