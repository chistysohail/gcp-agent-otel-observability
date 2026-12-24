"""Integration tests for FastAPI Python AI Agent: W3C traceparent, GenAI spans, FinOps & SLO."""

from __future__ import annotations

from fastapi.testclient import TestClient
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from app import create_app
from config import AgentSettings


def test_agent_extracts_w3c_traceparent_and_emits_three_genai_child_spans():
    exporter = InMemorySpanExporter()
    settings = AgentSettings(
        agent_mode="mock",
        gemini_model="gemini-3.5-flash-lite",
        enable_otlp_export=False,
        enable_gcp_trace=False,
        enable_console_export=False,
    )
    app = create_app(settings=settings, extra_span_exporters=[exporter], configure_otel=True)

    incoming_trace_id = "4bf92f3577b34da6a3ce929d0e0e4736"
    incoming_parent_span = "00f067aa0ba902b7"
    traceparent = f"00-{incoming_trace_id}-{incoming_parent_span}-01"

    payload = {
        "asset_id": "PUMP-04",
        "plant_id": "PLANT-WEST-01",
        "severity": "CRITICAL",
        "telemetry_readings": {
            "bearing_temp_c": 98.4,
            "vibration_mm_s": 11.2,
            "suction_pressure_bar": 0.8,
        },
        "alarm_message": "Bearing temperature HI-HI alarm on PUMP-04",
        "conversation_id": "conv-scada-999",
    }

    with TestClient(app) as client:
        health = client.get("/health")
        assert health.status_code == 200
        assert health.json()["ot_write_policy"] == "read_only"

        resp = client.post("/agent/triage", json=payload, headers={"traceparent": traceparent})
        assert resp.status_code == 200
        body = resp.json()

        # Verify shared trace_id matches incoming W3C traceparent exactly
        assert body["trace_id"] == incoming_trace_id
        assert body["conversation_id"] == "conv-scada-999"
        assert body["loto_sop_id"] == "LOTO-PUMP-04-REV3"
        assert body["ot_write_policy"] == "read_only"
        assert body["requires_human_approval"] is True
        assert body["finops"]["total_cost_usd"] > 0
        assert len(body["slo_checks"]) == 4

        finops_resp = client.get("/metrics/finops")
        assert finops_resp.status_code == 200
        assert finops_resp.json()["total_calls"] == 1

        slo_resp = client.get("/metrics/slo")
        assert slo_resp.status_code == 200
        assert "invoke_agent" in slo_resp.json()["spans"]
        assert "execute_tool" in slo_resp.json()["spans"]
        assert "generate_content" in slo_resp.json()["spans"]

    spans = exporter.get_finished_spans()
    # Filter spans belonging to the injected trace
    traced = [s for s in spans if f"{s.get_span_context().trace_id:032x}" == incoming_trace_id]
    span_names = [s.name for s in traced]

    assert "invoke_agent" in span_names
    assert span_names.count("execute_tool") == 2
    assert "generate_content" in span_names

    # Verify GenAI Semantic Convention attributes on invoke_agent
    invoke_span = next(s for s in traced if s.name == "invoke_agent")
    assert invoke_span.attributes["gen_ai.operation.name"] == "invoke_agent"
    assert invoke_span.attributes["gen_ai.agent.name"] == "scada-triage-agent"
    assert invoke_span.attributes["gen_ai.conversation.id"] == "conv-scada-999"

    # Verify GenAI Semantic Convention attributes on execute_tool spans
    tool_spans = [s for s in traced if s.name == "execute_tool"]
    tool_names = {s.attributes["gen_ai.tool.name"] for s in tool_spans}
    assert tool_names == {"scada.fetch_telemetry", "scada.lookup_loto_sop"}
    for ts in tool_spans:
        assert ts.attributes["gen_ai.operation.name"] == "execute_tool"
        assert ts.attributes["gen_ai.tool.call.id"].startswith("call_")
        assert ts.attributes["ot.write_policy"] == "read_only"

    # Verify GenAI Semantic Convention attributes on generate_content span
    gen_span = next(s for s in traced if s.name == "generate_content")
    assert gen_span.attributes["gen_ai.operation.name"] == "generate_content"
    assert gen_span.attributes["gen_ai.provider.name"] == "gcp.gemini"
    assert gen_span.attributes["gen_ai.request.model"] == "gemini-3.5-flash-lite"
    assert gen_span.attributes["gen_ai.usage.input_tokens"] > 0
    assert gen_span.attributes["gen_ai.usage.output_tokens"] > 0
    assert list(gen_span.attributes["gen_ai.response.finish_reasons"]) == ["stop"]
    assert invoke_span.attributes["finops.budget_breached"] is False


def test_agent_flags_finops_budget_breached_on_low_budget_cap():
    exporter = InMemorySpanExporter()
    settings = AgentSettings(
        agent_mode="mock",
        gemini_model="gemini-3.5-flash-lite",
        enable_otlp_export=False,
        enable_gcp_trace=False,
        enable_console_export=False,
        slo_p95_target_ms=4000.0,
    )
    app = create_app(settings=settings, extra_span_exporters=[exporter], configure_otel=True)

    incoming_trace_id = "11223344556677889900aabbccddeeff"
    traceparent = f"00-{incoming_trace_id}-aabbccdd11223344-01"

    payload = {
        "asset_id": "COMPRESSOR-03",
        "plant_id": "PLANT-NORTH-02",
        "severity": "HIGH",
        "telemetry_readings": {
            "discharge_temp_c": 128.5,
            "discharge_pressure_bar": 11.1,
            "motor_current_a": 74.2,
        },
        "alarm_message": "Discharge temperature HI-HI alarm on COMPRESSOR-03",
        "max_cost_usd": 0.00001,
    }

    with TestClient(app) as client:
        resp = client.post("/agent/triage", json=payload, headers={"traceparent": traceparent})
        assert resp.status_code == 200
        body = resp.json()

        assert body["trace_id"] == incoming_trace_id
        assert body["loto_sop_id"] == "LOTO-COMP-03-REV1"
        assert body["finops"]["budget_breached"] is True
        assert body["finops"]["budget_alert"] is True
        assert body["finops"]["budget_cap_usd"] == 0.00001
        assert "exceeded cap" in (body["finops"]["budget_breach_reason"] or "")

        slo_resp = client.get("/metrics/slo")
        assert slo_resp.status_code == 200
        assert slo_resp.json()["p95_slo_target_ms"] == 4000.0
        assert slo_resp.json()["overall_p95_slo_met"] is True

    spans = exporter.get_finished_spans()
    traced = [s for s in spans if f"{s.get_span_context().trace_id:032x}" == incoming_trace_id]
    invoke_span = next(s for s in traced if s.name == "invoke_agent")
    gen_span = next(s for s in traced if s.name == "generate_content")
    assert invoke_span.attributes["finops.budget_breached"] is True
    assert gen_span.attributes["finops.budget_breached"] is True
