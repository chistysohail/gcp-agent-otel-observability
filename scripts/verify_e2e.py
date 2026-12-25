"""End-to-end polyglot distributed tracing, SLO (p95 <= 4000ms), Token FinOps, and GCP Observability verifier."""

from __future__ import annotations

import argparse
import json
import math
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
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
from opentelemetry.proto.common.v1.common_pb2 import AnyValue, ArrayValue, InstrumentationScope, KeyValue
from opentelemetry.proto.resource.v1.resource_pb2 import Resource as ProtoResource
from opentelemetry.proto.trace.v1.trace_pb2 import ResourceSpans, ScopeSpans, Span as ProtoSpan, Status as ProtoStatus

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_GCP_PROJECT = "project-05778878-b8ca-4804-b1f"


def _is_port_free(port: int, host: str = "127.0.0.1") -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((host, port))
            return True
        except OSError:
            return False


def _percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return round(ordered[0], 3)
    idx = (pct / 100.0) * (len(ordered) - 1)
    lo, hi = math.floor(idx), math.ceil(idx)
    if lo == hi:
        return round(ordered[lo], 3)
    w = idx - lo
    return round(ordered[lo] * (1.0 - w) + ordered[hi] * w, 3)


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


def _to_proto_any_value(val: Any) -> AnyValue:
    if isinstance(val, bool):
        return AnyValue(bool_value=val)
    if isinstance(val, int):
        return AnyValue(int_value=val)
    if isinstance(val, float):
        return AnyValue(double_value=val)
    if isinstance(val, (list, tuple)):
        return AnyValue(array_value=ArrayValue(values=[_to_proto_any_value(v) for v in val]))
    return AnyValue(string_value=str(val))


def _to_proto_kv(key: str, val: Any) -> KeyValue:
    return KeyValue(key=key, value=_to_proto_any_value(val))


def _to_proto_status(status_obj: dict[str, Any] | None) -> ProtoStatus | None:
    if not status_obj:
        return None
    code_str = str(status_obj.get("code", "STATUS_CODE_UNSET")).upper()
    code_map = {
        "STATUS_CODE_UNSET": ProtoStatus.STATUS_CODE_UNSET,
        "STATUS_CODE_OK": ProtoStatus.STATUS_CODE_OK,
        "STATUS_CODE_ERROR": ProtoStatus.STATUS_CODE_ERROR,
    }
    code = code_map.get(code_str, ProtoStatus.STATUS_CODE_UNSET)
    msg = str(status_obj.get("message") or "")
    if code == ProtoStatus.STATUS_CODE_UNSET and not msg:
        return None
    return ProtoStatus(code=code, message=msg)


def _normalize_span_id(span_id: str | None) -> str | None:
    """Return a 16-char lowercase hex span ID suitable for Cloud Logging `spanId`, or None."""
    if not span_id:
        return None
    raw = str(span_id).strip().lower()
    try:
        value = int(raw, 16)
    except ValueError:
        return None
    if value < 0 or value > 0xFFFFFFFFFFFFFFFF:
        return None
    return f"{value:016x}"


def _span_timestamp_rfc3339(span: dict[str, Any]) -> str | None:
    """Return an RFC3339 UTC timestamp within [start, end] of the span, if available."""
    start_ns = int(span.get("start_time_unix_nano") or 0)
    end_ns = int(span.get("end_time_unix_nano") or 0)
    if start_ns > 0 and end_ns >= start_ns:
        ts_ns = (start_ns + end_ns) // 2
    else:
        ts_ns = end_ns if end_ns > 0 else start_ns
    if ts_ns <= 0:
        return None
    return datetime.fromtimestamp(ts_ns / 1e9, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def attempt_live_gcp_export(
    *,
    project_id: str,
    trace_id: str,
    trace_spans: list[dict[str, Any]],
    enable_legacy_cloud_trace_v2: bool = False,
) -> dict[str, Any]:
    """Export captured polyglot trace spans to GCP Telemetry API (native OTLP) and Cloud Logging.

    By default, traces are exported ONLY via native OTLP (https://telemetry.googleapis.com/v1/traces)
    to avoid duplicate span_id collisions and attribute masking caused by double-writing to legacy
    cloudtrace.googleapis.com/v2/...:batchWrite. Legacy v2 is kept strictly as an opt-in fallback
    when enable_legacy_cloud_trace_v2=True and native OTLP export fails.
    """
    result: dict[str, Any] = {
        "project_id": project_id,
        "trace_id": trace_id,
        "cloud_console_trace_url": (
            f"https://console.cloud.google.com/traces/list?project={project_id}&tid={trace_id}"
        ),
        "export_mode": "otlp_only",
        "telemetry_otlp_api": {},
        "cloud_trace_v2_api": {},
        "cloud_logging_api": {},
    }

    proc_tok = subprocess.run(
        ["gcloud", "auth", "application-default", "print-access-token"],
        capture_output=True,
        text=True,
    )
    if proc_tok.returncode != 0 or not proc_tok.stdout.strip():
        err = proc_tok.stderr.strip() or "ADC token unavailable"
        result["telemetry_otlp_api"] = {"status": "NO_ADC_TOKEN", "error": err}
        result["cloud_trace_v2_api"] = (
            {"status": "NO_ADC_TOKEN", "error": err}
            if enable_legacy_cloud_trace_v2
            else {"status": "SKIPPED_DEFAULT_OTLP_ONLY", "spans_sent": 0}
        )
        result["cloud_logging_api"] = {"status": "NO_ADC_TOKEN", "error": err}
        result["live_trace_export_succeeded"] = False
        result["live_logging_export_succeeded"] = False
        return result

    access_token = proc_tok.stdout.strip()

    # 1) Google Cloud Telemetry OTLP/HTTP API (https://telemetry.googleapis.com/v1/traces)
    try:
        by_service: dict[str, list[dict[str, Any]]] = {}
        for s in trace_spans:
            by_service.setdefault(s.get("service_name", "unknown"), []).append(s)

        resource_spans = []
        for svc_name, svc_spans in by_service.items():
            # Preserve captured resource attributes and ensure service.name & gcp.project_id are set
            merged_res_attrs: dict[str, Any] = {}
            for s in svc_spans:
                for rk, rv in (s.get("resource_attributes") or {}).items():
                    merged_res_attrs.setdefault(rk, rv)
            merged_res_attrs["service.name"] = svc_name
            merged_res_attrs["gcp.project_id"] = project_id

            by_scope: dict[str, list[ProtoSpan]] = {}
            for s in svc_spans:
                attrs = [_to_proto_kv(k, v) for k, v in (s.get("attributes") or {}).items()]
                events = [
                    ProtoSpan.Event(
                        name=ev.get("name", ""),
                        time_unix_nano=int(ev.get("time_unix_nano") or 0),
                        attributes=[
                            _to_proto_kv(ek, ev_val)
                            for ek, ev_val in (ev.get("attributes") or {}).items()
                        ],
                    )
                    for ev in (s.get("events") or [])
                ]
                proto_status = _to_proto_status(s.get("status"))
                span_kwargs: dict[str, Any] = {
                    "trace_id": bytes.fromhex(s["trace_id"]),
                    "span_id": bytes.fromhex(s["span_id"]),
                    "parent_span_id": bytes.fromhex(s["parent_span_id"])
                    if s.get("parent_span_id")
                    else b"",
                    "name": s["name"],
                    "start_time_unix_nano": int(s.get("start_time_unix_nano") or 0),
                    "end_time_unix_nano": int(s.get("end_time_unix_nano") or 0),
                    "attributes": attrs,
                    "events": events,
                }
                if proto_status is not None:
                    span_kwargs["status"] = proto_status
                ps = ProtoSpan(**span_kwargs)
                by_scope.setdefault(s.get("scope_name") or svc_name, []).append(ps)

            scope_spans = [
                ScopeSpans(
                    scope=InstrumentationScope(name=scope_name),
                    spans=scope_proto_spans,
                )
                for scope_name, scope_proto_spans in by_scope.items()
            ]
            resource_spans.append(
                ResourceSpans(
                    resource=ProtoResource(
                        attributes=[_to_proto_kv(k, v) for k, v in merged_res_attrs.items()]
                    ),
                    scope_spans=scope_spans,
                )
            )

        otlp_req = ExportTraceServiceRequest(resource_spans=resource_spans)
        resp = httpx.post(
            "https://telemetry.googleapis.com/v1/traces",
            content=otlp_req.SerializeToString(),
            headers={
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/x-protobuf",
                "x-goog-user-project": project_id,
            },
            timeout=15.0,
        )
        result["telemetry_otlp_api"] = {
            "endpoint": "https://telemetry.googleapis.com/v1/traces",
            "status": "SUCCESS" if resp.status_code == 200 else "BLOCKED_BY_IAM",
            "http_status": resp.status_code,
            "spans_sent": len(trace_spans),
            "detail": "Exported OTLP traces to Google Cloud Telemetry API"
            if resp.status_code == 200
            else resp.text[:300],
        }
    except Exception as exc:
        result["telemetry_otlp_api"] = {"status": "ERROR", "error": str(exc)}

    # 2) Legacy Cloud Trace v2 REST batchWrite (opt-in fallback ONLY when native OTLP fails)
    v2_endpoint = f"https://cloudtrace.googleapis.com/v2/projects/{project_id}/traces:batchWrite"
    otlp_succeeded = result["telemetry_otlp_api"].get("status") == "SUCCESS"
    if not enable_legacy_cloud_trace_v2:
        result["cloud_trace_v2_api"] = {
            "endpoint": v2_endpoint,
            "status": "SKIPPED_DEFAULT_OTLP_ONLY",
            "spans_sent": 0,
            "detail": (
                "Skipped by default to prevent duplicate span_id collisions with native OTLP "
                "(pass --enable-legacy-cloud-trace-v2 to opt in as fallback)."
            ),
        }
    elif otlp_succeeded:
        result["cloud_trace_v2_api"] = {
            "endpoint": v2_endpoint,
            "status": "SKIPPED_OTLP_SUCCEEDED",
            "spans_sent": 0,
            "detail": (
                "Legacy v2 fallback was opted in, but skipped because native OTLP export succeeded "
                "(never sends the same span_ids twice)."
            ),
        }
    else:
        result["export_mode"] = "legacy_v2_fallback"
        try:
            v2_spans = []
            for s in trace_spans:
                start_ns = int(s.get("start_time_unix_nano") or time.time_ns())
                end_ns = int(s.get("end_time_unix_nano") or (start_ns + 1_000_000))
                start_iso = (
                    datetime.fromtimestamp(start_ns / 1e9, tz=timezone.utc)
                    .isoformat()
                    .replace("+00:00", "Z")
                )
                end_iso = (
                    datetime.fromtimestamp(end_ns / 1e9, tz=timezone.utc)
                    .isoformat()
                    .replace("+00:00", "Z")
                )
                span_obj: dict[str, Any] = {
                    "name": f"projects/{project_id}/traces/{s['trace_id']}/spans/{s['span_id']}",
                    "spanId": s["span_id"],
                    "displayName": {"value": f"{s.get('service_name')}:{s['name']}"},
                    "startTime": start_iso,
                    "endTime": end_iso,
                }
                if s.get("parent_span_id"):
                    span_obj["parentSpanId"] = s["parent_span_id"]
                v2_spans.append(span_obj)

            resp_v2 = httpx.post(
                v2_endpoint,
                json={"spans": v2_spans},
                headers={
                    "Authorization": f"Bearer {access_token}",
                    "x-goog-user-project": project_id,
                },
                timeout=15.0,
            )
            result["cloud_trace_v2_api"] = {
                "endpoint": v2_endpoint,
                "status": "SUCCESS" if resp_v2.status_code == 200 else "BLOCKED_BY_IAM",
                "http_status": resp_v2.status_code,
                "spans_sent": len(v2_spans),
                "detail": "Exported spans via opt-in legacy Cloud Trace v2 fallback"
                if resp_v2.status_code == 200
                else resp_v2.text[:300],
            }
        except Exception as exc:
            result["cloud_trace_v2_api"] = {"status": "ERROR", "error": str(exc)}

    # 3) Google Cloud Logging API (https://logging.googleapis.com/v2/entries:write)
    try:
        normalized_trace_id = trace_id.strip().lower()
        trace_resource = f"projects/{project_id}/traces/{normalized_trace_id}"

        target_specs = [
            (
                "scada.gateway.ingest",
                "dotnet-scada-gateway",
                "Polyglot .NET 10 SCADA Gateway alarm ingest log (scada.gateway.ingest)",
            ),
            (
                "generate_content",
                "python-scada-ai-agent",
                "Polyglot Python AI Agent Gemini inference log (generate_content)",
            ),
        ]

        log_entries: list[dict[str, Any]] = []
        correlated_spans: dict[str, str] = {}

        for span_name, default_service, message in target_specs:
            matched_span = next(
                (s for s in trace_spans if s.get("name") == span_name),
                None,
            )
            if matched_span is None:
                continue
            span_id_hex = _normalize_span_id(matched_span.get("span_id"))
            if not span_id_hex:
                continue

            span_attrs = matched_span.get("attributes") or {}
            payload: dict[str, Any] = {
                "message": message,
                "service": matched_span.get("service_name") or default_service,
                "span_name": span_name,
                "ot.write_policy": span_attrs.get("ot.write_policy", "read_only"),
                "shared_trace_id": normalized_trace_id,
                "span_id": span_id_hex,
            }
            if span_name == "scada.gateway.ingest":
                if span_attrs.get("scada.asset_id") is not None:
                    payload["scada.asset_id"] = span_attrs["scada.asset_id"]
            elif span_name == "generate_content":
                for attr_key in (
                    "gen_ai.operation.name",
                    "gen_ai.request.model",
                    "gen_ai.usage.input_tokens",
                    "gen_ai.usage.output_tokens",
                ):
                    if span_attrs.get(attr_key) is not None:
                        payload[attr_key] = span_attrs[attr_key]

            entry: dict[str, Any] = {
                "severity": "INFO",
                "trace": trace_resource,
                "spanId": span_id_hex,
                "traceSampled": True,
                "jsonPayload": payload,
            }
            ts = _span_timestamp_rfc3339(matched_span)
            if ts is not None:
                entry["timestamp"] = ts

            log_entries.append(entry)
            correlated_spans[span_name] = span_id_hex

        if not log_entries:
            fallback_span = trace_spans[0] if trace_spans else None
            fallback_span_id = (
                _normalize_span_id(fallback_span.get("span_id")) if fallback_span else None
            )
            fallback_entry: dict[str, Any] = {
                "severity": "INFO",
                "trace": trace_resource,
                "traceSampled": True,
                "jsonPayload": {
                    "message": "Polyglot .NET 10 -> Python -> Gemini E2E verification log",
                    "ot.write_policy": "read_only",
                    "shared_trace_id": normalized_trace_id,
                },
            }
            if fallback_span_id:
                fallback_entry["spanId"] = fallback_span_id
                fallback_entry["jsonPayload"]["span_id"] = fallback_span_id
                correlated_spans[fallback_span.get("name", "unknown")] = fallback_span_id
            log_entries.append(fallback_entry)

        log_payload = {
            "logName": f"projects/{project_id}/logs/scada-polyglot-otel-e2e",
            "resource": {"type": "global", "labels": {"project_id": project_id}},
            "entries": log_entries,
        }
        resp_log = httpx.post(
            "https://logging.googleapis.com/v2/entries:write",
            json=log_payload,
            headers={
                "Authorization": f"Bearer {access_token}",
                "x-goog-user-project": project_id,
            },
            timeout=15.0,
        )
        result["cloud_logging_api"] = {
            "endpoint": "https://logging.googleapis.com/v2/entries:write",
            "status": "SUCCESS" if resp_log.status_code == 200 else "BLOCKED_BY_IAM",
            "http_status": resp_log.status_code,
            "entries_sent": len(log_entries),
            "correlated_spans": correlated_spans,
            "detail": "Wrote span-correlated structured logs to Cloud Logging"
            if resp_log.status_code == 200
            else resp_log.text[:300],
        }
    except Exception as exc:
        result["cloud_logging_api"] = {"status": "ERROR", "error": str(exc)}

    any_trace_ok = (
        result["telemetry_otlp_api"].get("status") == "SUCCESS"
        or result["cloud_trace_v2_api"].get("status") == "SUCCESS"
    )
    result["live_trace_export_succeeded"] = any_trace_ok
    result["live_logging_export_succeeded"] = result["cloud_logging_api"].get("status") == "SUCCESS"
    return result


def build_alarm_scenarios(mode: str) -> list[dict[str, Any]]:
    return [
        {
            "scenario_name": "pump_01_cavitation_and_bearing_overheat",
            "expected_budget_breached": False,
            "payload": {
                "asset_id": "PUMP-01",
                "plant_id": "PLANT-WEST-01",
                "severity": "CRITICAL",
                "telemetry_readings": {
                    "bearing_temp_c": 95.2,
                    "vibration_mm_s": 10.6,
                    "suction_pressure_bar": 0.9,
                },
                "alarm_message": "Bearing temperature HI-HI alarm and cavitation signature on PUMP-01",
                "conversation_id": f"conv-e2e-{mode}-pump01",
            },
        },
        {
            "scenario_name": "compressor_03_discharge_overpressure",
            "expected_budget_breached": False,
            "payload": {
                "asset_id": "COMPRESSOR-03",
                "plant_id": "PLANT-NORTH-02",
                "severity": "HIGH",
                "telemetry_readings": {
                    "discharge_temp_c": 126.4,
                    "discharge_pressure_bar": 11.2,
                    "motor_current_a": 74.5,
                },
                "alarm_message": "High-stage discharge temperature and pressure HI-HI alarm on COMPRESSOR-03",
                "conversation_id": f"conv-e2e-{mode}-comp03",
            },
        },
        {
            "scenario_name": "low_budget_finops_alert_test",
            "expected_budget_breached": True,
            "payload": {
                "asset_id": "TURBINE-01",
                "plant_id": "PLANT-EAST-03",
                "severity": "CRITICAL",
                "telemetry_readings": {
                    "exhaust_temp_c": 542.0,
                    "lube_oil_pressure_bar": 1.4,
                },
                "alarm_message": "Exhaust temperature HI-HI and low lube oil pressure alarm on TURBINE-01 (FinOps low-budget guardrail test)",
                "conversation_id": f"conv-e2e-{mode}-lowbudget",
                "max_cost_usd": 0.00001,
            },
        },
    ]


def run_verification(
    *,
    mode: str,
    spans_jsonl: Path,
    metrics_jsonl: Path,
    report_json: Path | None = None,
    cloud_trace_log: Path | None = None,
    requested_dotnet_port: int = 5080,
    python_port: int = 8001,
    slo_p95_target_ms: float = 4000.0,
    attempt_gcp_export: bool = True,
    enable_legacy_cloud_trace_v2: bool = False,
    single_alarm: bool = False,
) -> dict[str, Any]:
    spans_jsonl.parent.mkdir(parents=True, exist_ok=True)
    if spans_jsonl.exists():
        spans_jsonl.unlink()
    if metrics_jsonl.exists():
        metrics_jsonl.unlink()

    collector_port = 4318
    if not _is_port_free(collector_port):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            collector_port = int(s.getsockname()[1])
    dotnet_port = requested_dotnet_port
    port_fallback_note: str | None = None
    if not _is_port_free(dotnet_port):
        fallback_port = 5180
        if not _is_port_free(fallback_port):
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.bind(("127.0.0.1", 0))
                fallback_port = int(s.getsockname()[1])
        port_fallback_note = (
            f"Requested port {requested_dotnet_port} is already bound by an existing local process "
            f"(e.g., scada-mcp-server container); started .NET 10 SCADA Gateway on port {fallback_port} "
            f"without disrupting existing services."
        )
        dotnet_port = fallback_port

    base_env = os.environ.copy()
    env_file = REPO_ROOT / ".env"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            base_env.setdefault(k.strip(), v.strip())

    gcp_project_id = base_env.get("GCP_PROJECT_ID", DEFAULT_GCP_PROJECT)
    gemini_model = base_env.get("GEMINI_MODEL", "gemini-3.5-flash-lite")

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
        "GEMINI_MODEL": gemini_model,
        "GCP_PROJECT_ID": gcp_project_id,
        "SLO_P95_TARGET_MS": str(slo_p95_target_ms),
        "FINOPS_SESSION_BUDGET_USD": "1.00",
        "FINOPS_MAX_CALL_COST_USD": "0.05",
        "FINOPS_MAX_REQUEST_TOKENS": "10000",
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
        "PYTHON_AGENT_TIMEOUT_MS": "15000" if mode == "live" else "4000",
        "GCP_PROJECT_ID": gcp_project_id,
        "OTEL_EXPORTER_OTLP_ENDPOINT": f"http://127.0.0.1:{collector_port}",
        "OTEL_ENABLE_OTLP_EXPORT": "true",
        "OTEL_ENABLE_CONSOLE_EXPORT": "false",
        "GATEWAY_SLO_TARGET_MS": str(slo_p95_target_ms),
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

        scenarios = build_alarm_scenarios(mode)
        if single_alarm:
            scenarios = scenarios[:1]
        alarm_results: list[dict[str, Any]] = []
        gateway_durations_ms: list[float] = []

        for sc in scenarios:
            resp = httpx.post(
                f"http://127.0.0.1:{dotnet_port}/api/v1/alarms/triage",
                json=sc["payload"],
                timeout=30.0,
            )
            assert resp.status_code == 200, (
                f"Gateway returned {resp.status_code} for {sc['scenario_name']}: {resp.text}"
            )
            triage_json = resp.json()

            dn_trace = triage_json["trace_id"]
            py_trace = triage_json["agent_triage"]["trace_id"]
            assert dn_trace == py_trace, (
                f"Trace ID mismatch on {sc['scenario_name']}: dotnet={dn_trace} vs python={py_trace}"
            )

            actual_breached = bool(triage_json["agent_triage"]["finops"]["budget_breached"])
            assert actual_breached is sc["expected_budget_breached"], (
                f"Scenario {sc['scenario_name']}: expected budget_breached={sc['expected_budget_breached']}, "
                f"got {actual_breached}"
            )

            gateway_durations_ms.append(float(triage_json["gateway_duration_ms"]))
            alarm_results.append(
                {
                    "scenario_name": sc["scenario_name"],
                    "asset_id": triage_json["asset_id"],
                    "plant_id": triage_json["plant_id"],
                    "severity": triage_json["severity"],
                    "shared_trace_id": dn_trace,
                    "dotnet_trace_id": dn_trace,
                    "python_trace_id": py_trace,
                    "trace_ids_match": dn_trace == py_trace,
                    "ot_write_policy": triage_json["ot_write_policy"],
                    "gateway_duration_ms": triage_json["gateway_duration_ms"],
                    "gateway_within_slo": triage_json["gateway_within_slo"],
                    "loto_sop_id": triage_json["agent_triage"]["loto_sop_id"],
                    "triage_priority": triage_json["agent_triage"]["triage_priority"],
                    "root_cause_hypothesis": triage_json["agent_triage"]["root_cause_hypothesis"],
                    "recommended_actions": triage_json["agent_triage"]["recommended_actions"],
                    "finops": triage_json["agent_triage"]["finops"],
                    "slo_checks": triage_json["agent_triage"]["slo_checks"],
                }
            )

        finops_summary = httpx.get(f"http://127.0.0.1:{python_port}/metrics/finops", timeout=5.0).json()
        slo_report = httpx.get(f"http://127.0.0.1:{python_port}/metrics/slo", timeout=5.0).json()

        # Gracefully stop servers so BatchSpanProcessor & PeriodicExportingMetricReader flush to collector
        stop_proc(dotnet_proc)
        dotnet_proc = None
        stop_proc(python_proc)
        python_proc = None
        time.sleep(1.2)
        py_log_fh.close()
        dn_log_fh.close()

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

        # Verify polyglot spans for EVERY scenario trace_id
        traces_verified: list[dict[str, Any]] = []
        for ar in alarm_results:
            tid = ar["shared_trace_id"]
            t_spans = [s for s in all_spans if s["trace_id"] == tid]
            services = sorted({s["service_name"] for s in t_spans})
            names = [s["name"] for s in t_spans]

            assert "dotnet-scada-gateway" in services, f"Missing .NET spans for {tid}"
            assert "python-scada-ai-agent" in services, f"Missing Python spans for {tid}"
            assert "scada.gateway.ingest" in names
            assert "invoke_agent" in names
            assert names.count("execute_tool") >= 2
            assert "generate_content" in names

            ingest = next(s for s in t_spans if s["name"] == "scada.gateway.ingest")
            assert ingest["attributes"]["ot.write_policy"] == "read_only"
            assert ingest["attributes"]["scada.asset_id"] == ar["asset_id"]

            invoke = next(s for s in t_spans if s["name"] == "invoke_agent")
            assert invoke["attributes"]["gen_ai.operation.name"] == "invoke_agent"
            assert invoke["attributes"]["gen_ai.agent.name"] == "scada-triage-agent"
            assert invoke["attributes"]["finops.budget_breached"] is ar["finops"]["budget_breached"]

            gen = next(s for s in t_spans if s["name"] == "generate_content")
            assert gen["attributes"]["gen_ai.operation.name"] == "generate_content"
            assert gen["attributes"]["gen_ai.provider.name"] == "gcp.gemini"
            assert gen["attributes"]["gen_ai.request.model"] == gemini_model
            assert gen["attributes"]["gen_ai.usage.input_tokens"] > 0
            assert gen["attributes"]["gen_ai.usage.output_tokens"] > 0
            assert gen["attributes"]["finops.budget_breached"] is ar["finops"]["budget_breached"]

            traces_verified.append(
                {
                    "scenario_name": ar["scenario_name"],
                    "asset_id": ar["asset_id"],
                    "trace_id": tid,
                    "services_in_trace": services,
                    "span_count": len(t_spans),
                    "finops_budget_breached": invoke["attributes"]["finops.budget_breached"],
                    "spans": [
                        {
                            "service": s["service_name"],
                            "name": s["name"],
                            "span_id": s["span_id"],
                            "parent_span_id": s["parent_span_id"],
                            "duration_ms": s["duration_ms"],
                            "tool": s["attributes"].get("gen_ai.tool.name"),
                        }
                        for s in t_spans
                    ],
                }
            )

        # Verify GCP structured JSON logs from .NET 10
        dotnet_gcp_logs = []
        for line in dotnet_log_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.startswith("{") and "logging.googleapis.com/trace" in line:
                dotnet_gcp_logs.append(json.loads(line))
        assert len(dotnet_gcp_logs) >= len(alarm_results)

        gateway_p95_ms = _percentile(gateway_durations_ms, 95)
        gateway_p95_slo_met = gateway_p95_ms <= slo_p95_target_ms

        primary_trace_id = alarm_results[0]["shared_trace_id"]
        primary_trace_spans = [s for s in all_spans if s["trace_id"] == primary_trace_id]

        gcp_live_export = (
            attempt_live_gcp_export(
                project_id=gcp_project_id,
                trace_id=primary_trace_id,
                trace_spans=primary_trace_spans,
                enable_legacy_cloud_trace_v2=enable_legacy_cloud_trace_v2,
            )
            if attempt_gcp_export
            else {"status": "SKIPPED"}
        )

        report: dict[str, Any] = {
            "generated_at_utc": datetime.now(timezone.utc).isoformat(),
            "mode": mode,
            "status": "PASSED",
            "gcp_project_id": gcp_project_id,
            "runtime": {
                "dotnet_port": dotnet_port,
                "requested_dotnet_port": requested_dotnet_port,
                "port_fallback_note": port_fallback_note,
                "python_port": python_port,
                "otlp_collector_port": collector_port,
                "dotnet_health": dn_health,
                "python_health": py_health,
            },
            "latency_slo": {
                "p95_target_ms": slo_p95_target_ms,
                "gateway_p50_ms": _percentile(gateway_durations_ms, 50),
                "gateway_p95_ms": gateway_p95_ms,
                "gateway_p99_ms": _percentile(gateway_durations_ms, 99),
                "gateway_p95_slo_met": gateway_p95_slo_met,
                "python_slo_report": slo_report,
            },
            "finops_summary": finops_summary,
            "alarms_sent": len(alarm_results),
            "all_trace_ids_matched_across_dotnet_and_python": all(
                ar["trace_ids_match"] for ar in alarm_results
            ),
            "primary_shared_trace_id": primary_trace_id,
            "alarm_results": alarm_results,
            "traces_verified": traces_verified,
            "otlp_spans_captured_total": len(all_spans),
            "otlp_spans_file": (
                str(spans_jsonl.resolve().relative_to(REPO_ROOT))
                if spans_jsonl.resolve().is_relative_to(REPO_ROOT)
                else str(spans_jsonl)
            ),
            "otlp_metrics_captured": sorted({m["name"] for m in all_metrics}),
            "dotnet_gcp_structured_logs_count": len(dotnet_gcp_logs),
            "sample_dotnet_gcp_log": dotnet_gcp_logs[0] if dotnet_gcp_logs else None,
            "gcp_live_export": gcp_live_export,
        }

        if report_json is not None:
            report_json.parent.mkdir(parents=True, exist_ok=True)
            report_json.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")

        if cloud_trace_log is not None:
            primary_alarm = alarm_results[0]
            cloud_trace_summary = {
                "generated_at_utc": report["generated_at_utc"],
                "project_id": gcp_project_id,
                "mode": mode,
                "asset_id": primary_alarm["asset_id"],
                "model": gemini_model,
                "shared_trace_id": primary_trace_id,
                "cloud_trace_explorer_url": (
                    f"https://console.cloud.google.com/traces/list?project={gcp_project_id}&tid={primary_trace_id}"
                ),
                "span_count_exported": len(primary_trace_spans),
                "services_in_trace": sorted({s["service_name"] for s in primary_trace_spans}),
                "gateway_duration_ms": primary_alarm["gateway_duration_ms"],
                "finops": primary_alarm["finops"],
                "gcp_live_export": gcp_live_export,
            }
            cloud_trace_log.parent.mkdir(parents=True, exist_ok=True)
            cloud_trace_log.write_text(json.dumps(cloud_trace_summary, indent=2) + "\n", encoding="utf-8")

        return report
    finally:
        stop_proc(dotnet_proc)
        stop_proc(python_proc)
        stop_proc(collector_proc)


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify polyglot .NET 10 -> Python OTel E2E tracing")
    parser.add_argument("--mode", choices=["mock", "live"], default="live")
    parser.add_argument("--spans-jsonl", default="docs/evidence/spans_sample.jsonl")
    parser.add_argument("--metrics-jsonl", default="docs/evidence/otel_metrics_live.jsonl")
    parser.add_argument("--report-json", default="docs/evidence/trace_finops_report.json")
    parser.add_argument(
        "--cloud-trace-log",
        default="",
        help="Optional path to write focused Cloud Trace export summary JSON (e.g. docs/evidence/cloud_trace_export.log)",
    )
    parser.add_argument("--dotnet-port", type=int, default=5080)
    parser.add_argument("--python-port", type=int, default=8001)
    parser.add_argument("--slo-p95-ms", type=float, default=4000.0)
    parser.add_argument("--skip-gcp-export", action="store_true")
    parser.add_argument(
        "--enable-legacy-cloud-trace-v2",
        action="store_true",
        help="Opt-in fallback to legacy cloudtrace.googleapis.com/v2/...:batchWrite only if native OTLP export fails",
    )
    parser.add_argument("--single-alarm", action="store_true")
    args = parser.parse_args()

    result = run_verification(
        mode=args.mode,
        spans_jsonl=REPO_ROOT / args.spans_jsonl,
        metrics_jsonl=REPO_ROOT / args.metrics_jsonl,
        report_json=REPO_ROOT / args.report_json if args.report_json else None,
        cloud_trace_log=REPO_ROOT / args.cloud_trace_log if args.cloud_trace_log else None,
        requested_dotnet_port=args.dotnet_port,
        python_port=args.python_port,
        slo_p95_target_ms=args.slo_p95_ms,
        attempt_gcp_export=not args.skip_gcp_export,
        enable_legacy_cloud_trace_v2=args.enable_legacy_cloud_trace_v2,
        single_alarm=args.single_alarm,
    )
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
