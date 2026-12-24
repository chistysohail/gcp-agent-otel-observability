"""Verify Google Cloud Observability APIs, ADC, IAM roles, and live trace export readiness."""

from __future__ import annotations

import argparse
import json
import subprocess
import time
import warnings
from typing import Any

from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
from opentelemetry.proto.common.v1.common_pb2 import AnyValue, KeyValue
from opentelemetry.proto.resource.v1.resource_pb2 import Resource as ProtoResource
from opentelemetry.proto.trace.v1.trace_pb2 import ResourceSpans, ScopeSpans, Span as ProtoSpan
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

PROJECT_ID = "project-05778878-b8ca-4804-b1f"
REQUIRED_APIS = [
    "telemetry.googleapis.com",
    "cloudtrace.googleapis.com",
    "logging.googleapis.com",
    "monitoring.googleapis.com",
]


def _run(cmd: list[str]) -> tuple[int, str, str]:
    proc = subprocess.run(cmd, capture_output=True, text=True)
    return proc.returncode, proc.stdout.strip(), proc.stderr.strip()


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Verify Google Cloud Observability APIs, ADC, IAM roles, and native OTLP trace export readiness."
    )
    parser.add_argument(
        "--enable-legacy-cloud-trace-v2",
        action="store_true",
        help="Opt-in fallback probe for legacy CloudTraceSpanExporter (cloudtrace.googleapis.com/v2) only if native OTLP fails.",
    )
    args = parser.parse_args()

    warnings.filterwarnings("ignore", category=DeprecationWarning)
    report: dict[str, Any] = {
        "project_id": PROJECT_ID,
        "required_apis": {},
        "active_account": None,
        "adc_status": "unknown",
        "iam_roles": [],
        "gcp_cloud_trace_export": {},
        "gcp_telemetry_otlp_export": {},
        "remediation_commands": [],
    }

    _, account, _ = _run(["gcloud", "config", "get-value", "account"])
    report["active_account"] = account

    rc_adc, access_token, err_adc = _run(["gcloud", "auth", "application-default", "print-access-token"])
    report["adc_status"] = "OK" if rc_adc == 0 else f"ERROR: {err_adc}"

    rc_api, out_api, _ = _run(
        [
            "gcloud",
            "services",
            "list",
            "--enabled",
            f"--project={PROJECT_ID}",
            "--format=value(config.name)",
        ]
    )
    enabled_set = set(out_api.splitlines()) if rc_api == 0 else set()
    for api in REQUIRED_APIS:
        report["required_apis"][api] = "ENABLED" if api in enabled_set else "DISABLED"

    rc_iam, out_iam, _ = _run(
        [
            "gcloud",
            "projects",
            "get-iam-policy",
            PROJECT_ID,
            "--flatten=bindings[].members",
            f"--filter=bindings.members:{account}",
            "--format=value(bindings.role)",
        ]
    )
    roles = sorted(set(out_iam.splitlines())) if rc_iam == 0 and out_iam else []
    report["iam_roles"] = roles

    has_trace_agent = "roles/cloudtrace.agent" in roles
    has_telemetry_writer = "roles/telemetry.writer" in roles

    # Generate one real probe span in memory
    in_mem = InMemorySpanExporter()
    provider = TracerProvider(
        resource=Resource.create(
            {
                "service.name": "gcp-observability-readiness-probe",
                "cloud.account.id": PROJECT_ID,
                "ot.write_policy": "read_only",
            }
        )
    )
    provider.add_span_processor(SimpleSpanProcessor(in_mem))
    tracer = provider.get_tracer("probe", "1.0.0")
    with tracer.start_as_current_span("scada.observability.probe") as span:
        span.set_attribute("ot.write_policy", "read_only")
        span.set_attribute("probe.timestamp", int(time.time()))
        ctx = span.get_span_context()
        probe_trace_id = f"{ctx.trace_id:032x}"
        probe_span_id = f"{ctx.span_id:016x}"
    finished_spans = in_mem.get_finished_spans()

    # 1) Test Telemetry API OTLP/HTTP endpoint (telemetry.googleapis.com) with a real span (primary)
    try:
        import httpx

        now_ns = time.time_ns()
        otlp_req = ExportTraceServiceRequest(
            resource_spans=[
                ResourceSpans(
                    resource=ProtoResource(
                        attributes=[
                            KeyValue(
                                key="service.name",
                                value=AnyValue(string_value="gcp-observability-readiness-probe"),
                            ),
                            KeyValue(
                                key="gcp.project_id",
                                value=AnyValue(string_value=PROJECT_ID),
                            ),
                        ]
                    ),
                    scope_spans=[
                        ScopeSpans(
                            spans=[
                                ProtoSpan(
                                    trace_id=bytes.fromhex(probe_trace_id),
                                    span_id=bytes.fromhex(probe_span_id),
                                    name="scada.observability.probe",
                                    start_time_unix_nano=now_ns - 5_000_000,
                                    end_time_unix_nano=now_ns,
                                    attributes=[
                                        KeyValue(
                                            key="ot.write_policy",
                                            value=AnyValue(string_value="read_only"),
                                        )
                                    ],
                                )
                            ]
                        )
                    ],
                )
            ]
        )
        if rc_adc == 0 and access_token:
            resp = httpx.post(
                "https://telemetry.googleapis.com/v1/traces",
                content=otlp_req.SerializeToString(),
                headers={
                    "Authorization": f"Bearer {access_token}",
                    "Content-Type": "application/x-protobuf",
                    "x-goog-user-project": PROJECT_ID,
                },
                timeout=10.0,
            )
            status_label = "SUCCESS" if resp.status_code == 200 else "BLOCKED_BY_IAM"
            report["gcp_telemetry_otlp_export"] = {
                "status": status_label,
                "http_status": resp.status_code,
                "trace_id": probe_trace_id,
                "missing_role": None if resp.status_code == 200 else "roles/telemetry.writer",
                "body_preview": resp.text[:400],
                "has_roles_telemetry_writer": has_telemetry_writer,
            }
        else:
            report["gcp_telemetry_otlp_export"] = {"status": "NO_ADC_TOKEN"}
    except Exception as exc:
        report["gcp_telemetry_otlp_export"] = {"status": "ERROR", "error": str(exc)}

    # 2) Legacy direct CloudTraceSpanExporter (opt-in fallback ONLY when native OTLP fails)
    if not args.enable_legacy_cloud_trace_v2:
        report["gcp_cloud_trace_export"] = {
            "status": "SKIPPED_DEFAULT_OTLP_ONLY",
            "detail": (
                "Skipped by default to prevent duplicate span_id collisions with native OTLP "
                "(pass --enable-legacy-cloud-trace-v2 to opt in as fallback)."
            ),
            "has_roles_cloudtrace_agent": has_trace_agent,
        }
    elif report["gcp_telemetry_otlp_export"].get("status") == "SUCCESS":
        report["gcp_cloud_trace_export"] = {
            "status": "SKIPPED_OTLP_SUCCEEDED",
            "detail": "Skipped legacy Cloud Trace v2 fallback because native OTLP export succeeded.",
            "has_roles_cloudtrace_agent": has_trace_agent,
        }
    else:
        try:
            from opentelemetry.exporter.cloud_trace import CloudTraceSpanExporter

            exporter = CloudTraceSpanExporter(project_id=PROJECT_ID)
            export_result = exporter.export(finished_spans)
            report["gcp_cloud_trace_export"] = {
                "status": str(export_result),
                "trace_id": probe_trace_id,
                "has_roles_cloudtrace_agent": has_trace_agent,
            }
        except Exception as exc:
            report["gcp_cloud_trace_export"] = {
                "status": "BLOCKED_BY_IAM",
                "missing_role": "roles/cloudtrace.agent",
                "trace_id": probe_trace_id,
                "error": str(exc),
                "has_roles_cloudtrace_agent": has_trace_agent,
            }

    if not has_telemetry_writer and account:
        report["remediation_commands"].append(
            f"gcloud projects add-iam-policy-binding {PROJECT_ID} "
            f"--member='serviceAccount:{account}' --role='roles/telemetry.writer'"
        )
    if not has_trace_agent and account:
        report["remediation_commands"].append(
            f"gcloud projects add-iam-policy-binding {PROJECT_ID} "
            f"--member='serviceAccount:{account}' --role='roles/cloudtrace.agent'"
        )

    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
