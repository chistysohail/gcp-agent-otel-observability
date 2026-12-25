"""Unit tests for native OTLP-only GCP Cloud Trace export and opt-in legacy v2 fallback."""

from __future__ import annotations

import copy
import re
from types import SimpleNamespace
from typing import Any

from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

import verify_e2e


SAMPLE_TRACE_ID = "0123456789abcdef0123456789abcdef"
SAMPLE_SPANS: list[dict[str, Any]] = [
    {
        "service_name": "dotnet-scada-gateway",
        "scope_name": "Scada.Gateway",
        "name": "scada.gateway.ingest",
        "trace_id": SAMPLE_TRACE_ID,
        "span_id": "1111111111111111",
        "parent_span_id": None,
        "start_time_unix_nano": 1_700_000_000_000_000_000,
        "end_time_unix_nano": 1_700_000_001_000_000_000,
        "status": {"code": "STATUS_CODE_OK", "message": ""},
        "events": [],
        "attributes": {
            "scada.asset_id": "PUMP-01",
            "ot.write_policy": "read_only",
        },
        "resource_attributes": {
            "service.name": "dotnet-scada-gateway",
            "telemetry.sdk.language": "dotnet",
        },
    },
    {
        "service_name": "python-scada-ai-agent",
        "scope_name": "python-scada-ai-agent",
        "name": "generate_content",
        "trace_id": SAMPLE_TRACE_ID,
        "span_id": "2222222222222222",
        "parent_span_id": "1111111111111111",
        "start_time_unix_nano": 1_700_000_000_100_000_000,
        "end_time_unix_nano": 1_700_000_000_900_000_000,
        "status": {"code": "STATUS_CODE_OK", "message": ""},
        "events": [],
        "attributes": {
            "gen_ai.operation.name": "generate_content",
            "gen_ai.request.model": "gemini-3.5-flash-lite",
            "gen_ai.usage.input_tokens": 500,
            "gen_ai.response.finish_reasons": ["stop"],
        },
        "resource_attributes": {
            "service.name": "python-scada-ai-agent",
            "telemetry.sdk.language": "python",
        },
    },
]


def _mock_adc_token(monkeypatch):
    monkeypatch.setattr(
        verify_e2e.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=0, stdout="fake-access-token\n", stderr=""),
    )


def test_default_export_uses_native_otlp_only_and_skips_legacy_v2(monkeypatch):
    _mock_adc_token(monkeypatch)
    calls: list[tuple[str, dict[str, Any]]] = []

    def fake_post(url: str, **kwargs: Any):
        calls.append((url, kwargs))
        return SimpleNamespace(status_code=200, text="{}")

    monkeypatch.setattr(verify_e2e.httpx, "post", fake_post)

    result = verify_e2e.attempt_live_gcp_export(
        project_id="project-05778878-b8ca-4804-b1f",
        trace_id=SAMPLE_TRACE_ID,
        trace_spans=SAMPLE_SPANS,
    )

    urls = [u for u, _ in calls]
    assert "https://telemetry.googleapis.com/v1/traces" in urls
    assert not any("cloudtrace.googleapis.com" in u for u in urls)
    assert "https://logging.googleapis.com/v2/entries:write" in urls

    assert result["export_mode"] == "otlp_only"
    assert result["telemetry_otlp_api"]["status"] == "SUCCESS"
    assert result["telemetry_otlp_api"]["spans_sent"] == 2
    assert result["cloud_trace_v2_api"]["status"] == "SKIPPED_DEFAULT_OTLP_ONLY"
    assert result["cloud_trace_v2_api"]["spans_sent"] == 0
    assert result["live_trace_export_succeeded"] is True

    # Verify OTLP protobuf payload preserves span attributes cleanly without dropping them
    otlp_kwargs = next(kw for u, kw in calls if u == "https://telemetry.googleapis.com/v1/traces")
    req = ExportTraceServiceRequest()
    req.ParseFromString(otlp_kwargs["content"])
    assert len(req.resource_spans) == 2
    all_attr_keys = {
        kv.key
        for rs in req.resource_spans
        for ss in rs.scope_spans
        for sp in ss.spans
        for kv in sp.attributes
    }
    assert "scada.asset_id" in all_attr_keys
    assert "gen_ai.request.model" in all_attr_keys
    assert "gen_ai.response.finish_reasons" in all_attr_keys


def test_opt_in_legacy_v2_still_skipped_when_otlp_succeeds(monkeypatch):
    _mock_adc_token(monkeypatch)
    urls: list[str] = []

    def fake_post(url: str, **kwargs: Any):
        urls.append(url)
        return SimpleNamespace(status_code=200, text="{}")

    monkeypatch.setattr(verify_e2e.httpx, "post", fake_post)

    result = verify_e2e.attempt_live_gcp_export(
        project_id="project-05778878-b8ca-4804-b1f",
        trace_id=SAMPLE_TRACE_ID,
        trace_spans=SAMPLE_SPANS,
        enable_legacy_cloud_trace_v2=True,
    )

    assert not any("cloudtrace.googleapis.com" in u for u in urls)
    assert result["export_mode"] == "otlp_only"
    assert result["cloud_trace_v2_api"]["status"] == "SKIPPED_OTLP_SUCCEEDED"
    assert result["cloud_trace_v2_api"]["spans_sent"] == 0


def test_opt_in_legacy_v2_runs_as_fallback_only_when_otlp_fails(monkeypatch):
    _mock_adc_token(monkeypatch)
    urls: list[str] = []

    def fake_post(url: str, **kwargs: Any):
        urls.append(url)
        if "telemetry.googleapis.com" in url:
            return SimpleNamespace(status_code=403, text="PERMISSION_DENIED")
        return SimpleNamespace(status_code=200, text="{}")

    monkeypatch.setattr(verify_e2e.httpx, "post", fake_post)

    result = verify_e2e.attempt_live_gcp_export(
        project_id="project-05778878-b8ca-4804-b1f",
        trace_id=SAMPLE_TRACE_ID,
        trace_spans=SAMPLE_SPANS,
        enable_legacy_cloud_trace_v2=True,
    )

    assert "https://telemetry.googleapis.com/v1/traces" in urls
    assert any("cloudtrace.googleapis.com/v2/" in u for u in urls)
    assert result["export_mode"] == "legacy_v2_fallback"
    assert result["telemetry_otlp_api"]["status"] == "BLOCKED_BY_IAM"
    assert result["cloud_trace_v2_api"]["status"] == "SUCCESS"
    assert result["cloud_trace_v2_api"]["spans_sent"] == 2
    assert result["live_trace_export_succeeded"] is True


def test_cloud_logging_entries_include_top_level_span_id_and_trace_sampled(monkeypatch):
    _mock_adc_token(monkeypatch)
    calls: list[tuple[str, dict[str, Any]]] = []

    def fake_post(url: str, **kwargs: Any):
        calls.append((url, kwargs))
        return SimpleNamespace(status_code=200, text="{}")

    monkeypatch.setattr(verify_e2e.httpx, "post", fake_post)

    project_id = "project-05778878-b8ca-4804-b1f"
    result = verify_e2e.attempt_live_gcp_export(
        project_id=project_id,
        trace_id=SAMPLE_TRACE_ID,
        trace_spans=SAMPLE_SPANS,
    )

    log_kwargs = next(
        kw for u, kw in calls if u == "https://logging.googleapis.com/v2/entries:write"
    )
    entries = log_kwargs["json"]["entries"]
    assert len(entries) == 2

    by_span_name = {entry["jsonPayload"]["span_name"]: entry for entry in entries}
    assert set(by_span_name.keys()) == {"scada.gateway.ingest", "generate_content"}

    expected_trace = f"projects/{project_id}/traces/{SAMPLE_TRACE_ID}"
    expected_span_ids = {
        "scada.gateway.ingest": "1111111111111111",
        "generate_content": "2222222222222222",
    }
    for span_name, expected_sid in expected_span_ids.items():
        entry = by_span_name[span_name]
        assert entry["trace"] == expected_trace
        assert entry["spanId"] == expected_sid
        assert re.fullmatch(r"[0-9a-f]{16}", entry["spanId"])
        assert entry["traceSampled"] is True

    assert result["live_logging_export_succeeded"] is True
    assert result["cloud_logging_api"]["entries_sent"] == 2
    assert result["cloud_logging_api"]["correlated_spans"] == expected_span_ids


def test_cloud_logging_normalizes_uppercase_span_ids_to_lowercase_hex(monkeypatch):
    _mock_adc_token(monkeypatch)
    calls: list[tuple[str, dict[str, Any]]] = []

    def fake_post(url: str, **kwargs: Any):
        calls.append((url, kwargs))
        return SimpleNamespace(status_code=200, text="{}")

    monkeypatch.setattr(verify_e2e.httpx, "post", fake_post)

    spans = copy.deepcopy(SAMPLE_SPANS)
    spans[0]["span_id"] = "AABBCCDDEEFF0011"
    spans[1]["span_id"] = "112233445566AABB"
    spans[1]["parent_span_id"] = "AABBCCDDEEFF0011"

    result = verify_e2e.attempt_live_gcp_export(
        project_id="project-05778878-b8ca-4804-b1f",
        trace_id=SAMPLE_TRACE_ID.upper(),
        trace_spans=spans,
    )

    # Native OTLP-only export must remain unchanged
    assert result["export_mode"] == "otlp_only"
    assert not any("cloudtrace.googleapis.com" in u for u, _ in calls)

    log_kwargs = next(
        kw for u, kw in calls if u == "https://logging.googleapis.com/v2/entries:write"
    )
    entries = log_kwargs["json"]["entries"]
    by_span_name = {entry["jsonPayload"]["span_name"]: entry for entry in entries}

    assert by_span_name["scada.gateway.ingest"]["spanId"] == "aabbccddeeff0011"
    assert by_span_name["scada.gateway.ingest"]["traceSampled"] is True
    assert by_span_name["generate_content"]["spanId"] == "112233445566aabb"
    assert by_span_name["generate_content"]["traceSampled"] is True
    assert by_span_name["scada.gateway.ingest"]["trace"].endswith(SAMPLE_TRACE_ID)
    assert by_span_name["generate_content"]["trace"].endswith(SAMPLE_TRACE_ID)
