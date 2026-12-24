"""Read-only OT SCADA tools instrumented with OpenTelemetry GenAI execute_tool spans."""

from __future__ import annotations

import time
import uuid
from typing import Any

from opentelemetry import trace

from schemas import SpanLatencyCheck
from slo import SpanLatencySloEvaluator

# Baseline nominal telemetry thresholds for industrial assets
_ASSET_BASELINES: dict[str, dict[str, dict[str, float]]] = {
    "PUMP-01": {
        "bearing_temp_c": {"nominal": 58.0, "hi_hi": 88.0},
        "vibration_mm_s": {"nominal": 2.4, "hi_hi": 7.5},
        "suction_pressure_bar": {"nominal": 2.6, "lo_lo": 1.3},
    },
    "PUMP-04": {
        "bearing_temp_c": {"nominal": 62.0, "hi_hi": 90.0},
        "vibration_mm_s": {"nominal": 2.8, "hi_hi": 8.0},
        "suction_pressure_bar": {"nominal": 2.4, "lo_lo": 1.2},
    },
    "COMPRESSOR-02": {
        "discharge_temp_c": {"nominal": 85.0, "hi_hi": 120.0},
        "discharge_pressure_bar": {"nominal": 7.5, "hi_hi": 10.5},
        "motor_current_a": {"nominal": 48.0, "hi_hi": 68.0},
    },
    "COMPRESSOR-03": {
        "discharge_temp_c": {"nominal": 82.0, "hi_hi": 115.0},
        "discharge_pressure_bar": {"nominal": 7.8, "hi_hi": 10.2},
        "motor_current_a": {"nominal": 50.0, "hi_hi": 70.0},
    },
    "TURBINE-01": {
        "exhaust_temp_c": {"nominal": 410.0, "hi_hi": 520.0},
        "lube_oil_pressure_bar": {"nominal": 3.2, "lo_lo": 1.8},
    },
}

_LOTO_SOP_CATALOG: dict[str, dict[str, Any]] = {
    "PUMP-01": {
        "loto_sop_id": "LOTO-PUMP-01-REV4",
        "title": "Primary Cooling Centrifugal Pump Electrical & Hydraulic LOTO",
        "isolation_points": [
            "MCC-Bucket-1A (480V Breaker - Lock & Verify Zero Energy)",
            "Suction Isolation Valve HV-101 (Closed & Chained)",
            "Discharge Check/Block Valve HV-102 (Closed & Chained)",
            "Vent/Drain Valve DV-103 (Open to Depressurize Casing)",
        ],
        "ppe_required": ["Arc-flash Class 2", "Safety glasses", "Heat-resistant gloves"],
        "requires_human_approval": True,
    },
    "PUMP-04": {
        "loto_sop_id": "LOTO-PUMP-04-REV3",
        "title": "Centrifugal Pump Mechanical & Electrical Isolation",
        "isolation_points": [
            "MCC-Bucket-4B (480V Breaker - Lock & Verify Zero Energy)",
            "Suction Valve HV-401 (Closed & Chained)",
            "Discharge Valve HV-402 (Closed & Chained)",
            "Casing Drain Valve DV-403 (Open to Vent/Depressurize)",
        ],
        "ppe_required": ["Arc-flash Class 2", "Safety glasses", "Heat-resistant gloves"],
        "requires_human_approval": True,
    },
    "COMPRESSOR-02": {
        "loto_sop_id": "LOTO-COMP-02-REV2",
        "title": "Rotary Screw Compressor Depressurization & Electrical LOTO",
        "isolation_points": [
            "MCC-Bucket-2A (480V Main Disconnect)",
            "Air Receiver Isolation Valve HV-210",
            "Blowdown Vent Valve BV-211 (Confirm 0 bar gauge)",
        ],
        "ppe_required": ["Hearing protection", "Safety glasses", "Arc-flash gloves"],
        "requires_human_approval": True,
    },
    "COMPRESSOR-03": {
        "loto_sop_id": "LOTO-COMP-03-REV1",
        "title": "High-Stage Process Compressor Thermal & Pressure Isolation LOTO",
        "isolation_points": [
            "MCC-Bucket-3C (480V Main Disconnect - Lock & Test Zero Energy)",
            "Discharge Header Block Valve HV-310 (Closed & Locked)",
            "Interstage Blowdown Valve BV-312 (Open, Verify 0 bar gauge)",
        ],
        "ppe_required": ["Hearing protection", "Arc-flash Class 2", "Safety glasses"],
        "requires_human_approval": True,
    },
}


def execute_fetch_telemetry(
    tracer: trace.Tracer,
    slo_evaluator: SpanLatencySloEvaluator,
    *,
    asset_id: str,
    plant_id: str,
    telemetry_readings: dict[str, float],
) -> tuple[dict[str, Any], SpanLatencyCheck]:
    """Run read-only scada.fetch_telemetry inside a GenAI execute_tool span."""
    tool_call_id = f"call_{uuid.uuid4().hex[:12]}"
    t0 = time.perf_counter()

    with tracer.start_as_current_span("execute_tool") as span:
        span.set_attribute("gen_ai.operation.name", "execute_tool")
        span.set_attribute("gen_ai.tool.name", "scada.fetch_telemetry")
        span.set_attribute("gen_ai.tool.call.id", tool_call_id)
        span.set_attribute("ot.write_policy", "read_only")
        span.set_attribute("scada.asset_id", asset_id)
        span.set_attribute("scada.plant_id", plant_id)

        baseline = _ASSET_BASELINES.get(asset_id.upper(), {})
        anomalies: list[dict[str, Any]] = []
        for metric_name, observed_val in telemetry_readings.items():
            limits = baseline.get(metric_name)
            if not limits:
                continue
            if "hi_hi" in limits and observed_val >= limits["hi_hi"]:
                anomalies.append(
                    {
                        "metric": metric_name,
                        "observed": observed_val,
                        "limit": limits["hi_hi"],
                        "condition": "HI_HI_EXCEEDED",
                        "delta_from_nominal": round(observed_val - limits["nominal"], 2),
                    }
                )
            if "lo_lo" in limits and observed_val <= limits["lo_lo"]:
                anomalies.append(
                    {
                        "metric": metric_name,
                        "observed": observed_val,
                        "limit": limits["lo_lo"],
                        "condition": "LO_LO_BREACHED",
                        "delta_from_nominal": round(observed_val - limits["nominal"], 2),
                    }
                )

        result = {
            "tool_call_id": tool_call_id,
            "asset_id": asset_id,
            "plant_id": plant_id,
            "ot_write_policy": "read_only",
            "live_readings": telemetry_readings,
            "baseline": baseline,
            "anomalies": anomalies,
            "anomaly_count": len(anomalies),
        }
        span.set_attribute("scada.telemetry.anomaly_count", len(anomalies))

    duration_ms = (time.perf_counter() - t0) * 1000.0
    slo_check = slo_evaluator.evaluate_span(
        "execute_tool",
        duration_ms,
        attributes={"gen_ai.tool.name": "scada.fetch_telemetry"},
    )
    return result, slo_check


def execute_lookup_loto_sop(
    tracer: trace.Tracer,
    slo_evaluator: SpanLatencySloEvaluator,
    *,
    asset_id: str,
    plant_id: str,
    severity: str,
) -> tuple[dict[str, Any], SpanLatencyCheck]:
    """Run read-only scada.lookup_loto_sop inside a GenAI execute_tool span."""
    tool_call_id = f"call_{uuid.uuid4().hex[:12]}"
    t0 = time.perf_counter()

    with tracer.start_as_current_span("execute_tool") as span:
        span.set_attribute("gen_ai.operation.name", "execute_tool")
        span.set_attribute("gen_ai.tool.name", "scada.lookup_loto_sop")
        span.set_attribute("gen_ai.tool.call.id", tool_call_id)
        span.set_attribute("ot.write_policy", "read_only")
        span.set_attribute("scada.asset_id", asset_id)
        span.set_attribute("scada.plant_id", plant_id)

        sop = _LOTO_SOP_CATALOG.get(
            asset_id.upper(),
            {
                "loto_sop_id": f"LOTO-GENERIC-{asset_id.upper()}",
                "title": f"Standard Plant Energy Isolation SOP for {asset_id}",
                "isolation_points": [
                    "Local Disconnect Switch (Lock & Tag)",
                    "Upstream Isolation Valve (Verify Zero Energy)",
                ],
                "ppe_required": ["Safety glasses", "Hard hat", "Insulated gloves"],
                "requires_human_approval": True,
            },
        )
        result = {
            "tool_call_id": tool_call_id,
            "severity": severity,
            "ot_write_policy": "read_only",
            **sop,
        }
        span.set_attribute("scada.loto.sop_id", result["loto_sop_id"])

    duration_ms = (time.perf_counter() - t0) * 1000.0
    slo_check = slo_evaluator.evaluate_span(
        "execute_tool",
        duration_ms,
        attributes={"gen_ai.tool.name": "scada.lookup_loto_sop"},
    )
    return result, slo_check
