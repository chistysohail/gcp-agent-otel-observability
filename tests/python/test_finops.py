"""Unit tests for Token FinOps cost calculation, OTel metrics, and budget guardrails."""

from __future__ import annotations

import pytest
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader

from finops import TokenFinOpsTracker, calculate_token_cost_usd


def test_calculate_token_cost_gemini_3_5_flash_lite():
    input_cost, output_cost, total_cost = calculate_token_cost_usd(
        model="gemini-3.5-flash-lite",
        input_tokens=1_000_000,
        output_tokens=1_000_000,
    )
    assert input_cost == pytest.approx(0.10)
    assert output_cost == pytest.approx(0.40)
    assert total_cost == pytest.approx(0.50)


def test_calculate_token_cost_rejects_negative_tokens():
    with pytest.raises(ValueError):
        calculate_token_cost_usd("gemini-3.5-flash-lite", -1, 10)


def test_finops_records_otel_histogram_and_counter():
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    meter = provider.get_meter("test-finops", "1.0.0")

    tracker = TokenFinOpsTracker(
        meter=meter,
        session_budget_usd=0.01,
        max_call_cost_usd=0.005,
    )
    summary = tracker.record_usage(
        model="gemini-3.5-flash-lite",
        input_tokens=500,
        output_tokens=200,
        agent_name="scada-triage-agent",
        plant_id="PLANT-WEST-01",
        asset_id="PUMP-04",
    )

    assert summary.total_tokens == 700
    assert summary.input_cost_usd == pytest.approx(0.00005)
    assert summary.output_cost_usd == pytest.approx(0.00008)
    assert summary.total_cost_usd == pytest.approx(0.00013)
    assert summary.budget_alert is False

    metrics_data = reader.get_metrics_data()
    metric_names = set()
    for rm in metrics_data.resource_metrics:
        for sm in rm.scope_metrics:
            for m in sm.metrics:
                metric_names.add(m.name)

    assert "gen_ai.client.token.usage" in metric_names
    assert "finops.token_cost_usd" in metric_names

    ledger = tracker.get_summary()
    assert ledger["total_calls"] == 1
    assert ledger["total_tokens"] == 700
    assert ledger["total_cost_usd"] == pytest.approx(0.00013)
    assert ledger["budget_alerts"] == 0


def test_finops_triggers_budget_alert_on_threshold_exceeded():
    tracker = TokenFinOpsTracker(session_budget_usd=0.001, max_call_cost_usd=0.0001)
    summary = tracker.record_usage(
        model="gemini-3.5-flash-lite",
        input_tokens=2000,
        output_tokens=1000,
    )
    assert summary.total_cost_usd > 0.0001
    assert summary.budget_alert is True
    assert summary.budget_breached is True
    assert summary.budget_breach_reason is not None
    assert tracker.get_summary()["budget_alerts"] == 1
    assert tracker.get_summary()["budget_breaches"] == 1


def test_finops_per_request_cost_and_token_cap_breach_override():
    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    meter = provider.get_meter("test-finops-breach", "1.0.0")

    tracker = TokenFinOpsTracker(
        meter=meter,
        session_budget_usd=1.00,
        max_call_cost_usd=0.05,
        max_request_tokens=10000,
    )
    summary = tracker.record_usage(
        model="gemini-3.5-flash-lite",
        input_tokens=500,
        output_tokens=150,
        max_cost_usd=0.00001,
        max_tokens=400,
    )
    assert summary.budget_breached is True
    assert "exceeded cap" in (summary.budget_breach_reason or "")
    assert "request tokens" in (summary.budget_breach_reason or "")

    metrics_data = reader.get_metrics_data()
    metric_names = {
        m.name
        for rm in metrics_data.resource_metrics
        for sm in rm.scope_metrics
        for m in sm.metrics
    }
    assert "finops.budget_breaches" in metric_names
