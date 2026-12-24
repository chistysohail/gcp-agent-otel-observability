"""Lightweight local OTLP/HTTP (protobuf + JSON) collector writing spans and metrics to JSONL."""

from __future__ import annotations

import gzip
import json
import os
import sys
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request, Response
from google.protobuf.json_format import MessageToDict
from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import (
    ExportMetricsServiceRequest,
    ExportMetricsServiceResponse,
)
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
    ExportTraceServiceRequest,
    ExportTraceServiceResponse,
)


def _decode_any_value(val_dict: dict[str, Any]) -> Any:
    if "stringValue" in val_dict:
        return val_dict["stringValue"]
    if "intValue" in val_dict:
        return int(val_dict["intValue"])
    if "doubleValue" in val_dict:
        return float(val_dict["doubleValue"])
    if "boolValue" in val_dict:
        return bool(val_dict["boolValue"])
    if "arrayValue" in val_dict:
        return [_decode_any_value(v) for v in val_dict["arrayValue"].get("values", [])]
    return val_dict


def _attrs_to_dict(attrs: list[dict[str, Any]] | None) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for item in attrs or []:
        key = item.get("key")
        if key:
            out[key] = _decode_any_value(item.get("value", {}))
    return out


def _hex_from_b64_or_bytes(raw: bytes | str) -> str:
    if isinstance(raw, bytes):
        return raw.hex()
    import base64

    try:
        return base64.b64decode(raw).hex()
    except Exception:
        return str(raw)


def parse_otlp_traces_payload(body: bytes, content_type: str = "") -> list[dict[str, Any]]:
    """Decode OTLP/HTTP protobuf or JSON trace export into normalized span dicts."""
    if "json" in content_type.lower():
        data = json.loads(body.decode("utf-8"))
        # JSON OTLP already uses hex strings for traceId/spanId
        is_json = True
    else:
        req = ExportTraceServiceRequest()
        req.ParseFromString(body)
        data = MessageToDict(req, preserving_proto_field_name=False)
        is_json = False

    spans: list[dict[str, Any]] = []
    for res_span in data.get("resourceSpans", []):
        res_attrs = _attrs_to_dict(res_span.get("resource", {}).get("attributes"))
        service_name = res_attrs.get("service.name", "unknown")
        for scope_span in res_span.get("scopeSpans", []):
            scope_name = scope_span.get("scope", {}).get("name", "")
            for span in scope_span.get("spans", []):
                raw_trace_id = span.get("traceId", "")
                raw_span_id = span.get("spanId", "")
                raw_parent_id = span.get("parentSpanId", "")

                trace_id = raw_trace_id if is_json else _hex_from_b64_or_bytes(raw_trace_id)
                span_id = raw_span_id if is_json else _hex_from_b64_or_bytes(raw_span_id)
                parent_span_id = (
                    (raw_parent_id if is_json else _hex_from_b64_or_bytes(raw_parent_id))
                    if raw_parent_id
                    else None
                )

                start_ns = int(span.get("startTimeUnixNano", 0) or 0)
                end_ns = int(span.get("endTimeUnixNano", 0) or 0)
                duration_ms = round((end_ns - start_ns) / 1_000_000.0, 3) if end_ns >= start_ns else 0.0

                raw_status = span.get("status") or {}
                status_obj = {
                    "code": raw_status.get("code", "STATUS_CODE_UNSET"),
                    "message": raw_status.get("message", ""),
                }
                events_list = [
                    {
                        "name": ev.get("name", ""),
                        "time_unix_nano": int(ev.get("timeUnixNano", 0) or 0),
                        "attributes": _attrs_to_dict(ev.get("attributes")),
                    }
                    for ev in (span.get("events") or [])
                ]

                spans.append(
                    {
                        "signal": "trace",
                        "service_name": service_name,
                        "scope_name": scope_name,
                        "name": span.get("name", ""),
                        "trace_id": trace_id,
                        "span_id": span_id,
                        "parent_span_id": parent_span_id,
                        "start_time_unix_nano": start_ns,
                        "end_time_unix_nano": end_ns,
                        "duration_ms": duration_ms,
                        "status": status_obj,
                        "events": events_list,
                        "attributes": _attrs_to_dict(span.get("attributes")),
                        "resource_attributes": res_attrs,
                    }
                )
    return spans


def parse_otlp_metrics_payload(body: bytes, content_type: str = "") -> list[dict[str, Any]]:
    """Decode OTLP/HTTP protobuf or JSON metrics export into normalized metric dicts."""
    if "json" in content_type.lower():
        data = json.loads(body.decode("utf-8"))
    else:
        req = ExportMetricsServiceRequest()
        req.ParseFromString(body)
        data = MessageToDict(req, preserving_proto_field_name=False)

    records: list[dict[str, Any]] = []
    for res_metric in data.get("resourceMetrics", []):
        res_attrs = _attrs_to_dict(res_metric.get("resource", {}).get("attributes"))
        service_name = res_attrs.get("service.name", "unknown")
        for scope_metric in res_metric.get("scopeMetrics", []):
            scope_name = scope_metric.get("scope", {}).get("name", "")
            for metric in scope_metric.get("metrics", []):
                records.append(
                    {
                        "signal": "metric",
                        "service_name": service_name,
                        "scope_name": scope_name,
                        "name": metric.get("name", ""),
                        "unit": metric.get("unit", ""),
                        "description": metric.get("description", ""),
                        "data_type": next(
                            (k for k in ("sum", "histogram", "gauge", "summary") if k in metric),
                            "unknown",
                        ),
                    }
                )
    return records


def create_collector_app(spans_path: str | Path, metrics_path: str | Path | None = None) -> FastAPI:
    spans_file = Path(spans_path)
    metrics_file = Path(metrics_path) if metrics_path else spans_file.with_name("otel_metrics.jsonl")
    spans_file.parent.mkdir(parents=True, exist_ok=True)
    metrics_file.parent.mkdir(parents=True, exist_ok=True)

    app = FastAPI(title="Local OTLP/HTTP JSONL Collector")

    def _maybe_decompress(raw: bytes, encoding: str) -> bytes:
        if "gzip" in encoding.lower():
            return gzip.decompress(raw)
        return raw

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {
            "status": "healthy",
            "spans_path": str(spans_file),
            "metrics_path": str(metrics_file),
        }

    @app.post("/v1/traces")
    async def ingest_traces(request: Request) -> Response:
        raw = _maybe_decompress(await request.body(), request.headers.get("content-encoding", ""))
        content_type = request.headers.get("content-type", "application/x-protobuf")
        spans = parse_otlp_traces_payload(raw, content_type=content_type)
        with spans_file.open("a", encoding="utf-8") as fh:
            for s in spans:
                fh.write(json.dumps(s) + "\n")
        if "json" in content_type.lower():
            return Response(content="{}", media_type="application/json")
        return Response(
            content=ExportTraceServiceResponse().SerializeToString(),
            media_type="application/x-protobuf",
        )

    @app.post("/v1/metrics")
    async def ingest_metrics(request: Request) -> Response:
        raw = _maybe_decompress(await request.body(), request.headers.get("content-encoding", ""))
        content_type = request.headers.get("content-type", "application/x-protobuf")
        metrics_records = parse_otlp_metrics_payload(raw, content_type=content_type)
        with metrics_file.open("a", encoding="utf-8") as fh:
            for m in metrics_records:
                fh.write(json.dumps(m) + "\n")
        if "json" in content_type.lower():
            return Response(content="{}", media_type="application/json")
        return Response(
            content=ExportMetricsServiceResponse().SerializeToString(),
            media_type="application/x-protobuf",
        )

    return app


if __name__ == "__main__":
    import uvicorn

    port = int(os.getenv("OTLP_COLLECTOR_PORT", "4318"))
    spans_out = os.getenv("OTLP_SPANS_JSONL", "docs/evidence/otel_spans.jsonl")
    metrics_out = os.getenv("OTLP_METRICS_JSONL", "docs/evidence/otel_metrics.jsonl")
    collector_app = create_collector_app(spans_out, metrics_out)
    uvicorn.run(collector_app, host="127.0.0.1", port=port, log_level="warning")
