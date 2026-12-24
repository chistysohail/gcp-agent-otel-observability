"""Run an AI-outage resilience drill: start ONLY .NET 10 SCADA Gateway (Python stopped)
and capture HTTP 200 deterministic OSHA 1910.147 fallback + OTLP span/metric proof."""

from __future__ import annotations

import argparse
import json
import os
import signal
import socket
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_GCP_PROJECT = "project-05778878-b8ca-4804-b1f"


def _free_port(preferred: int) -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("127.0.0.1", preferred))
            return preferred
        except OSError:
            pass
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _wait_health(url: str, timeout_s: float = 25.0) -> dict[str, Any]:
    deadline = time.time() + timeout_s
    last_err = ""
    while time.time() < deadline:
        try:
            resp = httpx.get(url, timeout=2.0)
            if resp.status_code == 200:
                return resp.json()
        except Exception as exc:
            last_err = str(exc)
        time.sleep(0.25)
    raise RuntimeError(f"Service at {url} failed health check: {last_err}")


def _stop(proc: subprocess.Popen | None) -> None:
    if proc is None or proc.poll() is not None:
        return
    try:
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=5)
    except Exception:
        proc.kill()
        proc.wait(timeout=3)


def run_outage_drill(output_json: Path) -> dict[str, Any]:
    collector_port = _free_port(4318)
    dotnet_port = _free_port(5182)
    dead_python_port = _free_port(18999)  # intentionally stopped / nothing listening

    tmp_spans = output_json.with_name("ai_outage_spans.tmp.jsonl")
    tmp_metrics = output_json.with_name("ai_outage_metrics.tmp.jsonl")
    tmp_dotnet_log = output_json.with_name("ai_outage_dotnet.tmp.log")
    for p in (tmp_spans, tmp_metrics, tmp_dotnet_log):
        if p.exists():
            p.unlink()

    base_env = os.environ.copy()
    collector_env = {
        **base_env,
        "OTLP_COLLECTOR_PORT": str(collector_port),
        "OTLP_SPANS_JSONL": str(tmp_spans),
        "OTLP_METRICS_JSONL": str(tmp_metrics),
    }
    dotnet_env = {
        **base_env,
        "ASPNETCORE_URLS": f"http://127.0.0.1:{dotnet_port}",
        "PYTHON_AGENT_URL": f"http://127.0.0.1:{dead_python_port}",
        "PYTHON_AGENT_TIMEOUT_MS": "4000",
        "GCP_PROJECT_ID": DEFAULT_GCP_PROJECT,
        "OTEL_EXPORTER_OTLP_ENDPOINT": f"http://127.0.0.1:{collector_port}",
        "OTEL_ENABLE_OTLP_EXPORT": "true",
        "OTEL_ENABLE_CONSOLE_EXPORT": "false",
    }

    collector_proc = None
    dotnet_proc = None
    try:
        collector_proc = subprocess.Popen(
            [sys.executable, str(REPO_ROOT / "scripts" / "otlp_jsonl_collector.py")],
            env=collector_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        _wait_health(f"http://127.0.0.1:{collector_port}/health", timeout_s=15)

        dn_fh = tmp_dotnet_log.open("w", encoding="utf-8")
        dotnet_proc = subprocess.Popen(
            [
                "dotnet",
                "run",
                "--no-build",
                "--project",
                str(REPO_ROOT / "src" / "dotnet-scada-gateway" / "ScadaGateway.csproj"),
            ],
            env=dotnet_env,
            stdout=dn_fh,
            stderr=subprocess.STDOUT,
            text=True,
        )
        dotnet_health = _wait_health(f"http://127.0.0.1:{dotnet_port}/health", timeout_s=25)

        alarm_payload = {
            "asset_id": "PUMP-01",
            "plant_id": "PLANT-WEST-01",
            "severity": "CRITICAL",
            "telemetry_readings": {
                "bearing_temp_c": 95.2,
                "vibration_mm_s": 10.6,
                "suction_pressure_bar": 0.9,
            },
            "alarm_message": "Bearing temperature HI-HI alarm and cavitation signature on PUMP-01 (AI outage drill)",
            "conversation_id": "conv-outage-drill-pump01",
        }

        resp = httpx.post(
            f"http://127.0.0.1:{dotnet_port}/api/v1/alarms/triage",
            json=alarm_payload,
            timeout=10.0,
        )
        assert resp.status_code == 200, f"Expected HTTP 200 fallback, got {resp.status_code}: {resp.text}"
        fallback_response = resp.json()

        # Verify response contract
        assert fallback_response["triage_mode"] == "deterministic_fallback"
        assert fallback_response["ai_status"] == "degraded_unavailable"
        assert fallback_response["ot_write_policy"] == "read_only"
        assert fallback_response["telemetry_readings"] == alarm_payload["telemetry_readings"]
        loto_ids = fallback_response["deterministic_loto_fallback"]["isolation_device_ids"]
        for expected_id in ("MCC-BAY-A-BKR-01", "MOV-CW-101A", "MOV-CW-102A"):
            assert expected_id in loto_ids, f"Missing expected LOTO ID {expected_id}"

        trace_id = fallback_response["trace_id"]
        assert len(trace_id) == 32

        # Stop .NET gracefully to flush OTLP BatchSpanProcessor and MetricReader
        _stop(dotnet_proc)
        dotnet_proc = None
        time.sleep(1.0)
        dn_fh.close()

        spans = [
            json.loads(line)
            for line in tmp_spans.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ] if tmp_spans.exists() else []
        metrics = [
            json.loads(line)
            for line in tmp_metrics.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ] if tmp_metrics.exists() else []
        gcp_logs = [
            json.loads(line)
            for line in tmp_dotnet_log.read_text(encoding="utf-8").splitlines()
            if line.strip().startswith("{") and "logging.googleapis.com/trace" in line
        ]

        trace_spans = [s for s in spans if s["trace_id"] == trace_id]
        ingest_span = next(s for s in trace_spans if s["name"] == "scada.gateway.ingest")
        downstream_http_span = next(
            s for s in trace_spans if s["service_name"] == "dotnet-scada-gateway" and s["name"] == "POST"
        )

        # Verify span invariants
        assert ingest_span["status"]["code"] == "STATUS_CODE_OK"
        assert ingest_span["attributes"]["triage.mode"] == "deterministic_fallback"
        assert ingest_span["attributes"]["ot.write_policy"] == "read_only"
        assert any(ev["name"] == "ai.fallback.activated" for ev in ingest_span.get("events", []))
        assert downstream_http_span["status"]["code"] == "STATUS_CODE_ERROR"

        metric_names = sorted({m["name"] for m in metrics})
        assert "scada.gateway.fallback_total" in metric_names

        evidence = {
            "drill_name": "ai_outage_deterministic_fallback_drill",
            "generated_at_utc": datetime.now(timezone.utc).isoformat(),
            "status": "PASSED",
            "python_agent_status": f"STOPPED (unreachable port {dead_python_port})",
            "dotnet_health": dotnet_health,
            "http_status": resp.status_code,
            "shared_trace_id": trace_id,
            "request_payload": alarm_payload,
            "fallback_response": fallback_response,
            "otel_verification": {
                "ingest_span_name": ingest_span["name"],
                "ingest_span_status": ingest_span["status"],
                "ingest_span_triage_mode": ingest_span["attributes"]["triage.mode"],
                "ingest_span_events": ingest_span["events"],
                "downstream_http_span_name": downstream_http_span["name"],
                "downstream_http_span_status": downstream_http_span["status"],
                "downstream_http_span_events": downstream_http_span["events"],
                "fallback_metric_recorded": "scada.gateway.fallback_total" in metric_names,
                "otlp_metrics_captured": metric_names,
                "trace_spans": trace_spans,
            },
            "gcp_structured_logs": gcp_logs,
        }

        output_json.parent.mkdir(parents=True, exist_ok=True)
        output_json.write_text(json.dumps(evidence, indent=2) + "\n", encoding="utf-8")
        return evidence
    finally:
        _stop(dotnet_proc)
        _stop(collector_proc)
        for p in (tmp_spans, tmp_metrics, tmp_dotnet_log):
            if p.exists():
                p.unlink()


def main() -> int:
    parser = argparse.ArgumentParser(description="Run .NET 10 AI-outage deterministic fallback drill")
    parser.add_argument("--output", default="docs/evidence/ai_outage_fallback.json")
    args = parser.parse_args()
    result = run_outage_drill(REPO_ROOT / args.output)
    print(json.dumps({"status": result["status"], "http_status": result["http_status"], "trace_id": result["shared_trace_id"], "loto_ids": result["fallback_response"]["deterministic_loto_fallback"]["isolation_device_ids"], "ingest_status": result["otel_verification"]["ingest_span_status"]["code"], "downstream_http_status": result["otel_verification"]["downstream_http_span_status"]["code"], "fallback_metric_recorded": result["otel_verification"]["fallback_metric_recorded"]}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
