"""Span Latency SLO evaluator and OpenTelemetry SLO metrics recorder."""

from __future__ import annotations

import math
from threading import Lock
from typing import Any

from opentelemetry import metrics

from schemas import SpanLatencyCheck

DEFAULT_SLO_TARGETS_MS: dict[str, float] = {
    "scada.gateway.ingest": 4000.0,
    "invoke_agent": 4000.0,
    "execute_tool": 250.0,
    "generate_content": 3500.0,
}


def _percentile(sorted_values: list[float], pct: float) -> float:
    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return round(sorted_values[0], 3)
    idx = (pct / 100.0) * (len(sorted_values) - 1)
    lower = math.floor(idx)
    upper = math.ceil(idx)
    if lower == upper:
        return round(sorted_values[lower], 3)
    weight = idx - lower
    return round(sorted_values[lower] * (1.0 - weight) + sorted_values[upper] * weight, 3)


class SpanLatencySloEvaluator:
    """Evaluates per-span latency SLOs (including configurable p95 <= 4000ms) and error budget compliance."""

    def __init__(
        self,
        meter: metrics.Meter | None = None,
        targets_ms: dict[str, float] | None = None,
        objective_pct: float = 99.0,
        p95_target_ms: float = 4000.0,
    ) -> None:
        self._meter = meter or metrics.get_meter("python-scada-ai-agent", "1.0.0")
        self._p95_target_ms = p95_target_ms
        self._targets_ms = dict(DEFAULT_SLO_TARGETS_MS)
        self._targets_ms["invoke_agent"] = p95_target_ms
        self._targets_ms["scada.gateway.ingest"] = p95_target_ms
        if targets_ms:
            self._targets_ms.update(targets_ms)
        self._objective_pct = objective_pct

        self.latency_histogram = self._meter.create_histogram(
            name="slo.span.latency_ms",
            unit="ms",
            description="Observed span duration evaluated against latency SLO",
        )
        self.violations_counter = self._meter.create_counter(
            name="slo.span.violations",
            unit="{violation}",
            description="Count of spans exceeding their latency SLO target",
        )

        self._lock = Lock()
        self._samples: dict[str, list[float]] = {}
        self._violations: dict[str, int] = {}

    def evaluate_span(
        self,
        span_name: str,
        duration_ms: float,
        attributes: dict[str, Any] | None = None,
    ) -> SpanLatencyCheck:
        target_ms = self._targets_ms.get(span_name, 2000.0)
        rounded_duration = round(max(0.0, duration_ms), 3)
        within_slo = rounded_duration <= target_ms

        metric_attrs = {"slo.span_name": span_name, "slo.within_target": str(within_slo).lower()}
        if attributes:
            for k, v in attributes.items():
                metric_attrs[k] = str(v)

        self.latency_histogram.record(rounded_duration, attributes=metric_attrs)
        if not within_slo:
            self.violations_counter.add(1, attributes=metric_attrs)

        with self._lock:
            self._samples.setdefault(span_name, []).append(rounded_duration)
            if not within_slo:
                self._violations[span_name] = self._violations.get(span_name, 0) + 1

        return SpanLatencyCheck(
            span_name=span_name,
            duration_ms=rounded_duration,
            slo_target_ms=target_ms,
            within_slo=within_slo,
        )

    def get_slo_report(self) -> dict[str, Any]:
        with self._lock:
            spans_report: dict[str, Any] = {}
            for span_name, values in self._samples.items():
                sorted_vals = sorted(values)
                total = len(sorted_vals)
                violations = self._violations.get(span_name, 0)
                compliance_pct = round(((total - violations) / total) * 100.0, 3) if total else 100.0
                allowed_error_rate = 100.0 - self._objective_pct
                observed_error_rate = 100.0 - compliance_pct
                budget_remaining_pct = (
                    round(max(0.0, (1.0 - (observed_error_rate / allowed_error_rate)) * 100.0), 2)
                    if allowed_error_rate > 0
                    else (100.0 if violations == 0 else 0.0)
                )
                p95_ms = _percentile(sorted_vals, 95)
                target_ms = self._targets_ms.get(span_name, self._p95_target_ms)
                spans_report[span_name] = {
                    "count": total,
                    "target_ms": target_ms,
                    "p50_ms": _percentile(sorted_vals, 50),
                    "p95_ms": p95_ms,
                    "p99_ms": _percentile(sorted_vals, 99),
                    "p95_slo_met": p95_ms <= target_ms,
                    "violations": violations,
                    "compliance_pct": compliance_pct,
                    "objective_pct": self._objective_pct,
                    "error_budget_remaining_pct": budget_remaining_pct,
                }
            overall_p95_slo_met = all(
                entry["p95_ms"] <= self._p95_target_ms for entry in spans_report.values()
            )
            return {
                "objective_pct": self._objective_pct,
                "p95_slo_target_ms": self._p95_target_ms,
                "overall_p95_slo_met": overall_p95_slo_met,
                "targets_ms": dict(self._targets_ms),
                "spans": spans_report,
            }
