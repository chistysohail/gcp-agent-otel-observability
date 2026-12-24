# GCP Polyglot Agent Observability: .NET 10 SCADA Gateway + Python Gemini AI Agent + OpenTelemetry

A production-oriented reference architecture demonstrating **polyglot OpenTelemetry distributed tracing**, **per-span latency SLOs**, **Token FinOps cost attribution**, and **Google Cloud Observability** across a `.NET 10` SCADA Telemetry Gateway and a `Python` FastAPI + Gemini (`gemini-3.5-flash-lite`) AI Triage Agent.

## Architecture

```mermaid
flowchart LR
    Client["SCADA HMI / Alarm Producer"] -->|"POST /api/v1/alarms/triage"| GW

    subgraph DotNet["Service A: .NET 10 SCADA Gateway (net10.0)"]
        GW["ASP.NET Core Minimal API\nSpan: scada.gateway.ingest\nPolicy: ot.write_policy=read_only"]
        GW_M["Meter: Scada.Gateway\n- scada.alarms.received\n- scada.gateway.duration_ms\n- scada.gateway.slo_violations"]
        GW_L["GCP Structured JSON Logger\nlogging.googleapis.com/trace\nlogging.googleapis.com/spanId"]
    end

    GW -->|"HTTP POST /agent/triage\nW3C traceparent header"| API

    subgraph Python["Service B: Python AI Triage & FinOps Agent"]
        API["FastAPI + W3C Extract\nShared trace_id"]
        IA["Span (a): invoke_agent\ngen_ai.agent.name=scada-triage-agent"]
        T1["Span (b1): execute_tool\nscada.fetch_telemetry"]
        T2["Span (b2): execute_tool\nscada.lookup_loto_sop"]
        GC["Span (c): generate_content\ngcp.gemini / gemini-3.5-flash-lite"]
        FIN["finops.py + slo.py\n- gen_ai.client.token.usage\n- finops.token_cost_usd\n- slo.span.latency_ms"]
        API --> IA
        IA --> T1
        IA --> T2
        IA --> GC
        GC --> FIN
    end

    GC -->|"AGENT_MODE=live"| Gemini["Google Gemini API\ngemini-3.5-flash-lite"]

    DotNet -->|"OTLP/HTTP Protobuf\n/v1/traces & /v1/metrics"| OTLP["Local OTLP JSONL Collector (:4318)\nor Google Cloud Telemetry API"]
    Python -->|"OTLP/HTTP Protobuf\n+ CloudTraceSpanExporter fallback"| OTLP

    OTLP -->|"roles/telemetry.writer\nroles/cloudtrace.agent"| GCP["Google Cloud Observability\nCloud Trace • Cloud Logging • Cloud Monitoring"]
```

## Key Capabilities

- **Polyglot W3C Trace Continuity**: Automatic W3C `traceparent` header injection from `.NET 10` (`OpenTelemetry.Instrumentation.Http`) into `Python` (`FastAPIInstrumentor` + `opentelemetry.propagate.extract`), producing a single end-to-end `trace_id` across both runtimes.
- **OpenTelemetry GenAI Semantic Conventions**:
  - `scada.gateway.ingest` (`.NET 10`): `scada.asset_id`, `scada.plant_id`, `scada.alarm_severity`, `ot.write_policy=read_only`.
  - `invoke_agent` (`Python`): `gen_ai.operation.name=invoke_agent`, `gen_ai.agent.name=scada-triage-agent`, `gen_ai.conversation.id`.
  - `execute_tool` (`Python`): `scada.fetch_telemetry` & `scada.lookup_loto_sop` with `gen_ai.tool.name`, `gen_ai.tool.call.id`, `ot.write_policy=read_only`.
  - `generate_content` (`Python`): `gen_ai.operation.name=generate_content`, `gen_ai.provider.name=gcp.gemini`, `gen_ai.request.model=gemini-3.5-flash-lite`, `gen_ai.usage.input_tokens`, `gen_ai.usage.output_tokens`, `gen_ai.response.finish_reasons`.
- **Token FinOps (`src/python-ai-agent/finops.py`)**: Real-time USD spend calculation from Gemini token counts, OTel histogram `gen_ai.client.token.usage`, OTel counters `finops.token_cost_usd` & `finops.budget_breaches`, and per-request/session budget cap flagging (`finops.budget_breached`).
- **Span Latency SLOs (`src/python-ai-agent/slo.py`)**: Configurable latency SLO (`p95 <= 4000ms` via `SLO_P95_TARGET_MS`), per-span `p50`/`p95`/`p99` & 99% error budget tracking, plus OTel metrics `slo.span.latency_ms` & `slo.span.violations`.
- **GCP Log-Trace Correlation**: Structured JSON logs in both `.NET 10` and `Python` carrying `logging.googleapis.com/trace` and `logging.googleapis.com/spanId`.
- **Deterministic CI (`AGENT_MODE=mock`) & Live Verification (`AGENT_MODE=live`)**: Offline mock mode for repeatable CI plus live `gemini-3.5-flash-lite` integration via local `.env`.

## Repository Layout

```text
├── src/
│   ├── dotnet-scada-gateway/   # .NET 10 ASP.NET Core Minimal API + OTel + GCP JSON logger
│   └── python-ai-agent/        # FastAPI + Gemini + GenAI spans + finops.py + slo.py
├── tests/
│   ├── ScadaGateway.Tests/     # xUnit integration tests (.NET 10)
│   └── python/                 # pytest unit & API tests (Python)
├── scripts/
│   ├── otlp_jsonl_collector.py # Local OTLP/HTTP protobuf+JSON receiver -> JSONL
│   ├── verify_e2e.py           # Full polyglot E2E verifier (mock & live, 3 alarms, GCP export check)
│   └── check_gcp_observability.py # GCP API, ADC, IAM & export probe
├── deploy/
│   ├── otel-collector-config.yaml # OTLP -> Google Cloud Telemetry API (googleclientauth)
│   ├── Dockerfile.dotnet       # Multi-stage .NET 10 SCADA Gateway container (non-root)
│   ├── Dockerfile.python       # Multi-stage Python 3.12 AI Agent container (non-root)
│   └── cloudrun/               # Cloud Run v2 Knative YAML templates (maxScale=2, not deployed)
├── infra/terraform/            # Observability IAM, log-based metrics, SLO alert policy, Cloud Run v2 templates
└── docs/
    ├── INTERVIEW_NOTES.md      # Trade-offs, security/IAM, OT guardrails, failure handling
    └── evidence/               # Real test logs, trace_finops_report.json, spans_sample.jsonl
```

## Setup & Local Execution

### 1. Prerequisites
- `.NET 10 SDK` (`dotnet --version` -> `10.0.x`)
- `Python 3.12+` with virtual environment (`source ~/venv/bin/activate`)
- Copy `.env.example` to `.env` (gitignored, `chmod 600 .env`) and set `GOOGLE_API_KEY` for live mode.

```bash
cp .env.example .env
chmod 600 .env
```

### 2. Run Unit & Integration Tests

```bash
# .NET 10 xUnit tests
dotnet test tests/ScadaGateway.Tests/ScadaGateway.Tests.csproj --verbosity normal

# Python pytest suite
source ~/venv/bin/activate
pytest
```

### 3. Run Polyglot End-to-End Verification (OTLP JSONL Collector + .NET 10 + Python)

```bash
source ~/venv/bin/activate

# Deterministic offline CI mode
python scripts/verify_e2e.py --mode mock \
  --spans-jsonl docs/evidence/otel_spans_mock.jsonl \
  --metrics-jsonl docs/evidence/otel_metrics_mock.jsonl

# Live Gemini (gemini-3.5-flash-lite) mode (3 SCADA alarms + GCP export probe)
python scripts/verify_e2e.py --mode live \
  --dotnet-port 5080 --python-port 8001 --slo-p95-ms 4000.0 \
  --spans-jsonl docs/evidence/spans_sample.jsonl \
  --metrics-jsonl docs/evidence/otel_metrics_live.jsonl \
  --report-json docs/evidence/trace_finops_report.json
```

### 4. Check Google Cloud Observability Readiness (`project-05778878-b8ca-4804-b1f`)

```bash
source ~/venv/bin/activate
python scripts/check_gcp_observability.py
```

If live GCP trace export reports `403 PERMISSION_DENIED` (`telemetry.traces.write` / `cloudtrace.traces.patch`), grant the required writer roles to the active service account:

```bash
gcloud projects add-iam-policy-binding project-05778878-b8ca-4804-b1f \
  --member='serviceAccount:ai-agent-deployer@project-05778878-b8ca-4804-b1f.iam.gserviceaccount.com' \
  --role='roles/telemetry.writer'

gcloud projects add-iam-policy-binding project-05778878-b8ca-4804-b1f \
  --member='serviceAccount:ai-agent-deployer@project-05778878-b8ca-4804-b1f.iam.gserviceaccount.com' \
  --role='roles/cloudtrace.agent'
```

## Terraform Validation & Cost Cleanup

By default, `deploy_cloud_run = false` so no billable compute is provisioned. When Cloud Run services are optionally enabled, scaling is strictly capped at `max_instance_count = 2` with `min_instance_count = 0`.

```bash
# Validate IaC offline
cd infra/terraform
terraform init -backend=false
terraform validate

# Tear down any provisioned GCP infrastructure to maintain $0 idle cost
terraform destroy -auto-approve
```

## Verification Evidence

All captured real command outputs and OTLP JSONL span/metric recordings are stored in [`docs/evidence/`](docs/evidence/):
- `docs/evidence/dotnet_sdk.log` — `.NET 10.0.116` SDK verification
- `docs/evidence/xunit_tests.log` — `.NET 10` xUnit test run (`3 passed, 0 failed`)
- `docs/evidence/pytest.log` — Python `pytest` run (`9 passed, 0 failed`)
- `docs/evidence/trace_finops_report.json` — Clean polyglot trace + Latency SLO (`p95 <= 4000ms`) + Token FinOps (`finops.budget_breached`) + live GCP export evidence JSON
- `docs/evidence/spans_sample.jsonl` — Captured local OTLP span JSONL across `.NET 10` and `Python`
- `docs/evidence/gcp_observability_check.log` — GCP APIs, ADC, IAM roles & exact remediation commands
- `docs/evidence/e2e_polyglot_mock.log` & `otel_spans_mock.jsonl` — Polyglot mock E2E trace verification
- `docs/evidence/e2e_polyglot_live.log` — Polyglot live `gemini-3.5-flash-lite` E2E trace verification
- `docs/evidence/terraform_validate.log` — Terraform IaC validation
- `docs/evidence/teardown.log` — Confirmation that zero billable GCP compute/DB resources exist
