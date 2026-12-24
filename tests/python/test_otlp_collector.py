"""Unit tests for the local OTLP/HTTP Protobuf & JSON collector."""

from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
from opentelemetry.proto.common.v1.common_pb2 import AnyValue, KeyValue
from opentelemetry.proto.resource.v1.resource_pb2 import Resource
from opentelemetry.proto.trace.v1.trace_pb2 import ResourceSpans, ScopeSpans, Span

from otlp_jsonl_collector import create_collector_app


def test_collector_decodes_protobuf_traces_to_jsonl(tmp_path: Path):
    spans_jsonl = tmp_path / "spans.jsonl"
    metrics_jsonl = tmp_path / "metrics.jsonl"
    app = create_collector_app(spans_jsonl, metrics_jsonl)

    trace_id_hex = "0123456789abcdef0123456789abcdef"
    span_id_hex = "1111222233334444"

    req = ExportTraceServiceRequest(
        resource_spans=[
            ResourceSpans(
                resource=Resource(
                    attributes=[
                        KeyValue(key="service.name", value=AnyValue(string_value="dotnet-scada-gateway"))
                    ]
                ),
                scope_spans=[
                    ScopeSpans(
                        spans=[
                            Span(
                                trace_id=bytes.fromhex(trace_id_hex),
                                span_id=bytes.fromhex(span_id_hex),
                                name="scada.gateway.ingest",
                                start_time_unix_nano=1_000_000_000,
                                end_time_unix_nano=1_025_000_000,
                                attributes=[
                                    KeyValue(key="scada.asset_id", value=AnyValue(string_value="PUMP-04")),
                                    KeyValue(key="ot.write_policy", value=AnyValue(string_value="read_only")),
                                ],
                            )
                        ]
                    )
                ],
            )
        ]
    )

    with TestClient(app) as client:
        resp = client.post(
            "/v1/traces",
            content=req.SerializeToString(),
            headers={"content-type": "application/x-protobuf"},
        )
        assert resp.status_code == 200

    lines = [json.loads(line) for line in spans_jsonl.read_text(encoding="utf-8").splitlines() if line]
    assert len(lines) == 1
    assert lines[0]["service_name"] == "dotnet-scada-gateway"
    assert lines[0]["name"] == "scada.gateway.ingest"
    assert lines[0]["trace_id"] == trace_id_hex
    assert lines[0]["span_id"] == span_id_hex
    assert lines[0]["duration_ms"] == 25.0
    assert lines[0]["attributes"]["scada.asset_id"] == "PUMP-04"
    assert lines[0]["attributes"]["ot.write_policy"] == "read_only"
