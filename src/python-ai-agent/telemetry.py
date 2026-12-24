"""OpenTelemetry SDK setup, W3C propagation, local JSONL exporter, and GCP fallback."""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

from opentelemetry import metrics, propagate, trace
from opentelemetry.baggage.propagation import W3CBaggagePropagator
from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.propagators.composite import CompositePropagator
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import ConsoleMetricExporter, PeriodicExportingMetricReader
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import (
    BatchSpanProcessor,
    ConsoleSpanExporter,
    SimpleSpanProcessor,
    SpanExporter,
    SpanExportResult,
)
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

from config import AgentSettings


class JsonlFileSpanExporter(SpanExporter):
    """Appends finished OpenTelemetry spans as JSON lines for offline verification."""

    def __init__(self, file_path: str | Path) -> None:
        self._path = Path(file_path)
        self._path.parent.mkdir(parents=True, exist_ok=True)

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        try:
            with self._path.open("a", encoding="utf-8") as fh:
                for span in spans:
                    ctx = span.get_span_context()
                    parent_span_id = (
                        f"{span.parent.span_id:016x}" if span.parent is not None else None
                    )
                    duration_ms = (
                        round((span.end_time - span.start_time) / 1_000_000.0, 3)
                        if span.start_time and span.end_time
                        else 0.0
                    )
                    record = {
                        "service_name": span.resource.attributes.get("service.name", "unknown"),
                        "name": span.name,
                        "trace_id": f"{ctx.trace_id:032x}",
                        "span_id": f"{ctx.span_id:016x}",
                        "parent_span_id": parent_span_id,
                        "kind": str(span.kind),
                        "start_time_unix_nano": span.start_time,
                        "end_time_unix_nano": span.end_time,
                        "duration_ms": duration_ms,
                        "status": str(span.status.status_code),
                        "attributes": {k: _json_safe(v) for k, v in (span.attributes or {}).items()},
                    }
                    fh.write(json.dumps(record) + "\n")
            return SpanExportResult.SUCCESS
        except Exception:
            return SpanExportResult.FAILURE

    def shutdown(self) -> None:
        return None


def _json_safe(value: Any) -> Any:
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    return str(value)


def emit_gcp_structured_log(
    severity: str,
    message: str,
    gcp_project_id: str,
    trace_id: str,
    span_id: str,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Emit a GCP Cloud Logging compatible structured JSON log entry."""
    entry: dict[str, Any] = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "severity": severity.upper(),
        "message": message,
        "service": "python-scada-ai-agent",
        "logging.googleapis.com/trace": f"projects/{gcp_project_id}/traces/{trace_id}" if trace_id else "",
        "logging.googleapis.com/spanId": span_id,
        "logging.googleapis.com/trace_sampled": True,
    }
    if extra:
        entry.update(extra)
    print(json.dumps(entry), file=sys.stdout, flush=True)
    return entry


def configure_telemetry(
    settings: AgentSettings,
    extra_span_exporters: Sequence[SpanExporter] | None = None,
) -> tuple[TracerProvider, MeterProvider, list[str]]:
    """Configure OTel tracing, metrics, and W3C propagation for the Python agent."""
    propagate.set_global_textmap(
        CompositePropagator([TraceContextTextMapPropagator(), W3CBaggagePropagator()])
    )

    resource = Resource.create(
        {
            "service.name": settings.service_name,
            "service.version": settings.service_version,
            "cloud.provider": "gcp",
            "cloud.account.id": settings.gcp_project_id,
            "ot.write_policy": "read_only",
        }
    )

    tracer_provider = TracerProvider(resource=resource)
    active_exporters: list[str] = []

    if settings.enable_otlp_export and settings.otlp_endpoint:
        otlp_trace_url = f"{settings.otlp_endpoint.rstrip('/')}/v1/traces"
        tracer_provider.add_span_processor(
            BatchSpanProcessor(OTLPSpanExporter(endpoint=otlp_trace_url))
        )
        active_exporters.append(f"otlp-http:{otlp_trace_url}")

    if settings.enable_gcp_trace:
        try:
            from opentelemetry.exporter.cloud_trace import CloudTraceSpanExporter

            gcp_exporter = CloudTraceSpanExporter(project_id=settings.gcp_project_id)
            tracer_provider.add_span_processor(BatchSpanProcessor(gcp_exporter))
            active_exporters.append(f"gcp-cloud-trace:{settings.gcp_project_id}")
        except Exception as exc:
            active_exporters.append(f"gcp-cloud-trace-unavailable:{exc}")

    if settings.local_jsonl_path:
        tracer_provider.add_span_processor(
            SimpleSpanProcessor(JsonlFileSpanExporter(settings.local_jsonl_path))
        )
        active_exporters.append(f"jsonl:{settings.local_jsonl_path}")

    if settings.enable_console_export:
        tracer_provider.add_span_processor(SimpleSpanProcessor(ConsoleSpanExporter()))
        active_exporters.append("console")

    for exporter in extra_span_exporters or ():
        tracer_provider.add_span_processor(SimpleSpanProcessor(exporter))
        active_exporters.append(exporter.__class__.__name__)

    trace.set_tracer_provider(tracer_provider)

    metric_readers = []
    if settings.enable_otlp_export and settings.otlp_endpoint:
        otlp_metric_url = f"{settings.otlp_endpoint.rstrip('/')}/v1/metrics"
        metric_readers.append(
            PeriodicExportingMetricReader(
                OTLPMetricExporter(endpoint=otlp_metric_url),
                export_interval_millis=5000,
            )
        )
    if settings.enable_console_export:
        metric_readers.append(
            PeriodicExportingMetricReader(ConsoleMetricExporter(), export_interval_millis=10000)
        )

    meter_provider = MeterProvider(resource=resource, metric_readers=metric_readers)
    metrics.set_meter_provider(meter_provider)

    return tracer_provider, meter_provider, active_exporters
