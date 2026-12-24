"""End-to-end polyglot distributed tracing, SLO, and Token FinOps verifier (.NET 10 -> Python -> OTLP JSONL)."""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import httpx

REPO_ROOT = Path(__file__).resolve().parent.parent


def wait_for_health(url: str, expected_service: str | None = None, timeout_s: float = 30.0) -> dict[str, Any]:
    deadline = time.time() + timeout_s
    last_err = ""
    while time.time() < deadline:
        try:
            resp = httpx.get(url, timeout=2.0)
            if resp.status_code == 200:
                data = resp.json()
                if expected_service is None or data.get("service") == expected_service:
                    return data
                last_err = f"Unexpected service at {url}: {data.get('service')}"
        except Exception as exc:
            last_err = str(exc)
        time.sleep(0.3)
    raise RuntimeError(f"Service at {url} did not become healthy within {timeout_s}s: {last_err}")


def stop_proc(proc: subprocess.Popen | None) -> None:
    if proc is None or proc.poll() is not None:
        return
    try:
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=5)
    except Exception:
        proc.kill()
        proc.wait(timeout=3)


def run_verification(mode: str, spans_jsonl: Path, metrics_jsonl: Path) -> dict[str, Any]:
    spans_jsonl.parent.mkdir(parents=True, exist_ok=True)
    if spans_jsonl.exists():
        spans_jsonl.unlink()
    if metrics_jsonl.exists():
        metrics_jsonl.unlink()

    collector_port = 4318
    python_port = 8001
    dotnet_port = 5180

    base_env = os.environ.copy()
    # Load .env if present
    env_file = REPO_ROOT / ".env"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            base_env.setdefault(k.strip(), v.strip())

    collector_env = {
        **base_env,
        "OTLP_COLLECTOR_PORT": str(collector_port),
        "OTLP_SPANS_JSONL": str(spans_jsonl),
        "OTLP_METRICS_JSONL": str(metrics_jsonl),
    }
    python_env = {
        **base_env,
        "PYTHONPATH": str(REPO_ROOT / "src" / "python-ai-agent"),
        "AGENT_MODE": mode,
        "GEMINI_MODEL": base_env.get("GEMINI_MODEL", "gemini-3.5-flash-lite"),
        "OTEL_EXPORTER_OTLP_ENDPOINT": f"http://127.0.0.1:{collector_port}",
        "OTEL_ENABLE_OTLP_EXPORT": "true",
        "OTEL_ENABLE_GCP_TRACE": "false",
        "OTEL_ENABLE_CONSOLE_EXPORT": "false",
        "OTEL_LOCAL_JSONL_PATH": "",
        "PYTHON_AGENT_PORT": str(python_port),
    }
    dotnet_env = {
        **base_env,
        "ASPNETCORE_URLS": f"http://127.0.0.1:{dotnet_port}",
        "PYTHON_AGENT_URL": f"http://127.0.0.1:{python_port}",
        "OTEL_EXPORTER_OTLP_ENDPOINT": f"http://127.0.0.1:{collector_port}",
        "OTEL_ENABLE_OTLP_EXPORT": "true",
        "OTEL_ENABLE_CONSOLE_EXPORT": "false",
        "GATEWAY_SLO_TARGET_MS": "5000.0" if mode == "live" else "2500.0",
    }

    collector_proc = None
    python_proc = None
    dotnet_proc = None
    dotnet_log_path = spans_jsonl.with_suffix(".dotnet.log")
    python_log_path = spans_jsonl.with_suffix(".python.log")

    try:
        collector_proc = subprocess.Popen(
            [sys.executable, str(REPO_ROOT / "scripts" / "otlp_jsonl_collector.py")],
            env=collector_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        wait_for_health(f"http://127.0.0.1:{collector_port}/health", timeout_s=15)

        py_log_fh = python_log_path.open("w", encoding="utf-8")
        python_proc = subprocess.Popen(
            [sys.executable, str(REPO_ROOT / "src" / "python-ai-agent" / "app.py")],
            env=python_env,
            stdout=py_log_fh,
            stderr=subprocess.STDOUT,
            text=True,
        )
        py_health = wait_for_health(
            f"http://127.0.0.1:{python_port}/health",
            expected_service="python-scada-ai-agent",
            timeout_s=20,
        )

        dn_log_fh = dotnet_log_path.open("w", encoding="utf-8")
        dotnet_proc = subprocess.Popen(
            [
                "dotnet",
                "run",
                "--no-build",
                "--project",
                str(REPO_ROOT / "src" / "dotnet-scada-gateway" / "ScadaGateway.csproj"),
            ],
            env=dotnet_env,
            stdout=dn_log_fh,
            stderr=subprocess.STDOUT,
            text=True,
        )
        dn_health = wait_for_health(
            f"http://127.0.0.1:{dotnet_port}/health",
            expected_service="dotnet-scada-gateway",
            timeout_s=25,
        )

        payload = {
            "asset_id": "PUMP-04",
            "plant_id": "PLANT-WEST-01",
            "severity": "CRITICAL",
            "telemetry_readings": {
                "bearing_temp_c": 98.4,
                "vibration_mm_s": 11.2,
                "suction_pressure_bar": 0.8,
            },
            "alarm_message": "Bearing temperature HI-HI alarm and cavitation signature on PUMP-04",
            "conversation_id": f"conv-e2e-{mode}-001",
        }

        resp = httpx.post(
            f"http://127.0.0.1:{dotnet_port}/api/v1/alarms/triage",
            json=payload,
            timeout=30.0,
        )
        assert resp.status_code == 200, f"Gateway returned {resp.status_code}: {resp.text}"
        triage_json = resp.json()

        finops_summary = httpx.get(f"http://127.0.0.1:{python_port}/metrics/finops", timeout=5.0).json()
        slo_report = httpx.get(f"http://127.0.0.1:{python_port}/metrics/slo", timeout=5.0).json()

        # Gracefully stop app processes so BatchSpanProcessor & PeriodicExportingMetricReader flush to collector
        stop_proc(dotnet_proc)
        dotnet_proc = None
        stop_proc(python_proc)
        python_proc = None
        time.sleep(1.0)
        py_log_fh.close()
        dn_log_fh.close()

        # Parse captured OTLP JSONL spans and metrics
        all_spans = [
            json.loads(line)
            for line in spans_jsonl.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ] if spans_jsonl.exists() else []

        all_metrics = [
            json.loads(line)
            for line in metrics_jsonl.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ] if metrics_jsonl.exists() else []

        target_trace_id = triage_json["trace_id"]
        agent_trace_id = triage_json["agent_triage"]["trace_id"]
        assert target_trace_id == agent_trace_id, (
            f"Trace ID mismatch: dotnet={target_trace_id} vs python={agent_trace_id}"
        )

        trace_spans = [s for s in all_spans if s["trace_id"] == target_trace_id]
        services_in_trace = sorted({s["service_name"] for s in trace_spans})
        span_names = [s["name"] for s in trace_spans]

        assert "dotnet-scada-gateway" in services_in_trace, f"Missing .NET spans: {services_in_trace}"
        assert "python-scada-ai-agent" in services_in_trace, f"Missing Python spans: {services_in_trace}"
        assert "scada.gateway.ingest" in span_names, f"Missing scada.gateway.ingest: {span_names}"
        assert "invoke_agent" in span_names, f"Missing invoke_agent: {span_names}"
        assert span_names.count("execute_tool") >= 2, f"Expected >=2 execute_tool spans: {span_names}"
        assert "generate_content" in span_names, f"Missing generate_content: {span_names}"

        # Verify key attributes on polyglot spans
        ingest = next(s for s in trace_spans if s["name"] == "scada.gateway.ingest")
        assert ingest["attributes"]["scada.asset_id"] == "PUMP-04"
        assert ingest["attributes"]["scada.plant_id"] == "PLANT-WEST-01"
        assert ingest["attributes"]["scada.alarm_severity"] == "CRITICAL"
        assert ingest["attributes"]["ot.write_policy"] == "read_only"

        invoke = next(s for s in trace_spans if s["name"] == "invoke_agent")
        assert invoke["attributes"]["gen_ai.operation.name"] == "invoke_agent"
        assert invoke["attributes"]["gen_ai.agent.name"] == "scada-triage-agent"
        assert invoke["attributes"]["gen_ai.conversation.id"] == f"conv-e2e-{mode}-001"

        tools = [s for s in trace_spans if s["name"] == "execute_tool"]
        tool_names = {t["attributes"]["gen_ai.tool.name"] for t in tools}
        assert tool_names == {"scada.fetch_telemetry", "scada.lookup_loto_sop"}

        gen = next(s for s in trace_spans if s["name"] == "generate_content")
        assert gen["attributes"]["gen_ai.operation.name"] == "generate_content"
        assert gen["attributes"]["gen_ai.provider.name"] == "gcp.gemini"
        assert gen["attributes"]["gen_ai.request.model"] == "gemini-3.5-flash-lite"
        assert gen["attributes"]["gen_ai.usage.input_tokens"] > 0
        assert gen["attributes"]["gen_ai.usage.output_tokens"] > 0
        assert len(gen["attributes"]["gen_ai.response.finish_reasons"]) >= 1

        # Verify GCP structured logs from .NET 10 contain logging.googleapis.com/trace & spanId
        dotnet_gcp_logs = []
        for line in dotnet_log_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.startswith("{") and "logging.googleapis.com/trace" in line:
                dotnet_gcp_logs.append(json.loads(line))
        assert any(
            target_trace_id in entry.get("logging.googleapis.com/trace", "")
            for entry in dotnet_gcp_logs
        ), "Missing GCP structured trace correlation in .NET logs"

        metric_names = sorted({m["name"] for m in all_metrics})

        return {
            "mode": mode,
            "status": "PASSED",
            "shared_trace_id": target_trace_id,
            "services_in_trace": services_in_trace,
            "span_count_in_trace": len(trace_spans),
            "spans_summary": [
                {
                    "service": s["service_name"],
                    "name": s["name"],
                    "span_id": s["span_id"],
                    "parent_span_id": s["parent_span_id"],
                    "duration_ms": s["duration_ms"],
                    "tool": s["attributes"].get("gen_ai.tool.name"),
                }
                for s in trace_spans
            ],
            "otlp_metrics_captured": metric_names,
            "dotnet_gcp_structured_logs_count": len(dotnet_gcp_logs),
            "sample_dotnet_gcp_log": dotnet_gcp_logs[0] if dotnet_gcp_logs else None,
            "dotnet_health": dn_health,
            "python_health": py_health,
            "triage_response": triage_json,
            "finops_summary": finops_summary,
            "slo_report": slo_report,
        }
    finally:
        stop_proc(dotnet_proc)
        stop_proc(python_proc)
        stop_proc(collector_proc)


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify polyglot .NET 10 -> Python OTel E2E tracing")
    parser.add_argument("--mode", choices=["mock", "live"], default="mock")
    parser.add_argument("--spans-jsonl", default="docs/evidence/otel_spans_mock.jsonl")
    parser.add_argument("--metrics-jsonl", default="docs/evidence/otel_metrics_mock.jsonl")
    args = parser.parse_args()

    result = run_verification(
        mode=args.mode,
        spans_jsonl=REPO_ROOT / args.spans_jsonl,
        metrics_jsonl=REPO_ROOT / args.metrics_jsonl,
    )
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
