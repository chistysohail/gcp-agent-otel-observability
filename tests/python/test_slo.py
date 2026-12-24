"""Unit tests for Span Latency SLO evaluation and error budget tracking."""

from __future__ import annotations

from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader

from slo import SpanLatencySloEvaluator


def test_slo_evaluator_tracks_within_and_violation_spans():
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    meter = provider.get_meter("test-slo", "1.0.0")

    evaluator = SpanLatencySloEvaluator(
        meter=meter,
        targets_ms={"execute_tool": 100.0, "generate_content": 1000.0},
        objective_pct=90.0,
    )

    c1 = evaluator.evaluate_span("execute_tool", 15.0)
    c2 = evaluator.evaluate_span("execute_tool", 25.0)
    c3 = evaluator.evaluate_span("execute_tool", 150.0)  # violation

    assert c1.within_slo is True
    assert c2.within_slo is True
    assert c3.within_slo is False

    report = evaluator.get_slo_report()
    tool_stats = report["spans"]["execute_tool"]
    assert tool_stats["count"] == 3
    assert tool_stats["violations"] == 1
    assert tool_stats["compliance_pct"] < 100.0
    assert tool_stats["p50_ms"] == 25.0
    assert tool_stats["p95_ms"] >= 100.0
    assert tool_stats["p95_slo_met"] is False
    assert report["p95_slo_target_ms"] == 4000.0
    assert report["overall_p95_slo_met"] is True

    metrics_data = reader.get_metrics_data()
    names = {
        m.name
        for rm in metrics_data.resource_metrics
        for sm in rm.scope_metrics
        for m in sm.metrics
    }
    assert "slo.span.latency_ms" in names
    assert "slo.span.violations" in names
