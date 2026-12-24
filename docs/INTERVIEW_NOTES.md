# Interview Notes: Polyglot OpenTelemetry, Span Latency SLOs & Token FinOps

## 1. Architecture Trade-Offs

### Why Polyglot (.NET 10 SCADA Gateway + Python AI Agent)?
- **Industrial Reality**: Plant-floor OT/SCADA telemetry gateways, OPC-UA adapters, and historian bridges are overwhelmingly written in .NET/C# due to high-throughput async I/O, deterministic memory profiles, and Windows/Linux industrial ecosystem support. Meanwhile, LLM orchestration, `google-genai`, and GenAI semantic-convention instrumentation evolve fastest in Python.
- **Boundary Choice (HTTP/JSON + W3C `traceparent`)**: Using ASP.NET Core Minimal API (`net10.0`) forwarding validated SCADA payloads over HTTP to FastAPI allows zero-code W3C Trace Context propagation (`traceparent: 00-<trace_id>-<span_id>-01`). Both runtimes produce spans that stitch into a single waterfall trace in Google Cloud Trace / OTLP collectors.
- **Alternative Considered**: gRPC with Protobuf or Pub/Sub async decoupling. Synchronous HTTP was chosen for sub-second alarm triage UX with immediate `trace_id` correlation; for high-volume telemetry ingestion, Pub/Sub with W3C context injected into message attributes would be preferred.

### OTLP/HTTP vs. Direct Cloud Trace Exporter
- **OTLP/HTTP (`telemetry.googleapis.com/v1/traces` or local OTLP Collector)**: Vendor-neutral, supports both traces and metrics from `.NET` and `Python` using identical wire contracts (`application/x-protobuf`), and enables deterministic local JSONL verification in CI without GCP IAM dependencies.
- **Direct `CloudTraceSpanExporter` Fallback**: Included in the Python agent for legacy Cloud Trace v2 compatibility where `telemetry.googleapis.com` (`roles/telemetry.writer`) is not yet granted, though `roles/cloudtrace.agent` is still required to write spans.

### OpenTelemetry GenAI Semantic Conventions
- Instrumenting `invoke_agent`, `execute_tool` (`scada.fetch_telemetry`, `scada.lookup_loto_sop`), and `generate_content` (`gen_ai.provider.name=gcp.gemini`, `gen_ai.request.model=gemini-3.5-flash-lite`, `gen_ai.usage.input_tokens`, `gen_ai.usage.output_tokens`, `gen_ai.response.finish_reasons`) standardizes LLM telemetry across observability backends (Cloud Trace, Grafana Tempo, Datadog, Phoenix) without vendor lock-in.

## 2. Token FinOps & Span Latency SLO Design
- **Token FinOps (`finops.py`)**:
  - Converts exact Gemini `usage_metadata` token counts into per-call USD spend using a versioned model pricing table.
  - Emits both the standard OTel histogram `gen_ai.client.token.usage` (split by `gen_ai.token.type=input|output`) and custom counter `finops.token_cost_usd` tagged by `scada.plant_id`, `scada.asset_id`, and `gen_ai.request.model` for cost attribution/chargeback.
  - Enforces per-call (`FINOPS_MAX_CALL_COST_USD`) and session (`FINOPS_SESSION_BUDGET_USD`) budget alert flags to catch runaway prompt loops before billing spikes.
- **Span Latency SLOs (`slo.py` + .NET `scada.gateway.duration_ms`)**:
  - Evaluates each span independently (`scada.gateway.ingest`, `invoke_agent`, `execute_tool`, `generate_content`) so operators immediately distinguish slow OT historian lookups from LLM TTFT/generation latency.
  - Computes p50/p95/p99 compliance and error budget remaining against a 99% SLO objective, backed by Terraform Cloud Monitoring alert policies.

## 3. Security, OT Safety & IAM
- **Strict OT Read-Only Guardrail (`ot.write_policy=read_only`)**: Every span, metric, structured log, and tool response explicitly tags `ot.write_policy=read_only`, and `requires_human_approval=true` is enforced alongside Lockout/Tagout SOP IDs (`LOTO-PUMP-04-REV3`). The AI agent never holds PLC write credentials.
- **Secret Management**: `GOOGLE_API_KEY` is loaded from a gitignored local `.env` (`chmod 600`) during local development and referenced from **Google Secret Manager** (`secret_key_ref`) in the Terraform Cloud Run v2 template.
- **Least-Privilege GCP IAM**:
  - Trace/telemetry export requires `roles/telemetry.writer` (for `telemetry.googleapis.com`) and/or `roles/cloudtrace.agent` (for `cloudtrace.googleapis.com`).
  - Notice `roles/cloudtrace.user` and `roles/logging.viewer` are read-only viewer roles and intentionally cannot write traces; attempting live write without writer roles produces `403 PERMISSION_DENIED` rather than silently succeeding.
- **Cost Guardrails**: Cloud Run templates cap `max_instance_count = 2` with `min_instance_count = 0`, and `deploy_cloud_run` defaults to `false` so zero billable compute is provisioned during local observability validation.

## 4. Failure Handling & AI-Outage Resilience
- **Circuit Breaker + Deterministic OSHA 1910.147 Fallback**: To prevent an "AI ground stop" on the plant floor, the `.NET 10` gateway enforces a configurable upstream timeout (`PYTHON_AGENT_TIMEOUT_MS`, default `4000ms`) and a thread-safe circuit breaker (`AgentCircuitBreaker`, default `3` consecutive failures / `30s` open cooldown). If the Python/Gemini service is unreachable, times out, or returns `5xx`, `.NET 10` **never returns HTTP 500/502**—it immediately serves **HTTP 200** with `triage_mode="deterministic_fallback"`, `ai_status="degraded_unavailable"`, `ot_write_policy="read_only"`, the original telemetry readings, and deterministic local **OSHA 1910.147** LOTO isolation IDs (`PUMP-01`: `MCC-BAY-A-BKR-01`, `MOV-CW-101A`, `MOV-CW-102A`; `COMPRESSOR-03`: `MCC-BAY-C-BKR-03`, `MOV-IA-301`, `PSV-301`).
- **Observability During Degraded Mode**: When fallback activates, `.NET 10` keeps `scada.gateway.ingest` status `OK` (the gateway fulfilled its plant-safety contract), attaches span event `ai.fallback.activated` and attribute `triage.mode=deterministic_fallback`, increments counter `scada.gateway.fallback_total`, and emits a trace-correlated `WARNING` GCP structured log—while the failed downstream HTTP client span (`System.Net.Http`) preserves `STATUS_CODE_ERROR` and the exception stack trace for SRE triage.
- **Exporter Degradation**: OTLP/GCP span export runs asynchronously (`BatchSpanProcessor`) so observability backend outages or missing IAM permissions never crash or block SCADA alarm triage responses.
- **Log-Trace Correlation**: Both `.NET 10` and `Python` emit structured JSON logs containing `logging.googleapis.com/trace` (`projects/<project_id>/traces/<trace_id>`) and `logging.googleapis.com/spanId`, allowing Cloud Logging to automatically link log entries to their exact trace waterfall span.
- **Deterministic CI (`AGENT_MODE=mock`) vs. Production (`AGENT_MODE=live`)**: Mock mode exercises the full W3C trace propagation, GenAI span tree, FinOps math, SLO evaluator, and AI-outage drill in GitHub Actions with zero secrets, while live mode verifies real `gemini-3.5-flash-lite` integration and live Google Cloud Trace export.
