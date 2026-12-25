

<img width="1344" height="756" alt="gcp project 8" src="https://github.com/user-attachments/assets/77aab41a-8623-4804-9ec7-67427bc3966f" />
# GCP Polyglot Agent Observability: .NET 10 SCADA Gateway + Python Gemini AI Agent + OpenTelemetry

[![Polyglot OTel CI Gate](https://github.com/chistysohail/gcp-agent-otel-observability/actions/workflows/ci.yml/badge.svg)](https://github.com/chistysohail/gcp-agent-otel-observability/actions/workflows/ci.yml)

A production-oriented reference architecture demonstrating **polyglot OpenTelemetry distributed tracing**, **AI-outage circuit-breaker resilience with deterministic OSHA 1910.147 Lockout/Tagout fallback**, **per-span latency SLOs (`p95 <= 4000ms`)**, **Token FinOps cost attribution**, and **live Google Cloud Observability** (Cloud Trace, Cloud Logging, Cloud Monitoring) across a `.NET 10` SCADA Telemetry Gateway and a `Python 3.12` FastAPI + Gemini (`gemini-3.5-flash-lite`) AI Triage Agent.

---

## Plain-English Mental Model: FedEx Barcode + Taxi Meter + Airplane Fail-Safe

If you want to explain this architecture in 60 seconds to an engineering leader or recruiter:

1. **The FedEx Tracking Barcode (`W3C traceparent` & Shared `trace_id`)**:
   Every SCADA alarm gets a single 32-character barcode (`trace_id`) stamped at the `.NET 10` plant gateway. When `.NET 10` hands the alarm over HTTP to the `Python` AI agent via the standard W3C `traceparent` header, every downstream step—telemetry lookup, LOTO SOP lookup, and the live Gemini LLM call—scans the *same* barcode. One trace ID opens a unified 11-span waterfall in Google Cloud Trace across both runtimes.
2. **Stopwatches Inside Each Handoff (Per-Span Latency SLOs)**:
   Instead of one vague "total response time", every span runs its own stopwatch (`scada.gateway.ingest`, `invoke_agent`, `execute_tool`, `generate_content`). Operators immediately see whether a `p95` spike came from an OT historian lookup (`0.1ms`) or LLM inference (`1.0s–2.8s`) and track remaining error budget against the `p95 <= 4000ms` SLO.
3. **The Taxi Fare Meter (Token FinOps Metering & Budget Guardrails)**:
   Every Gemini call meters exact prompt and completion tokens (`gen_ai.usage.input_tokens`, `gen_ai.usage.output_tokens`) and converts them into real-time USD spend (`finops.token_cost_usd`) tagged by `scada.plant_id` and `scada.asset_id`. If a runaway prompt or tight per-request cap (`max_cost_usd`) is crossed, `finops.budget_breached=true` fires immediately in spans, metrics, and logs.
4. **The Airplane Fail-Safe (Why `.NET 10` Deterministic Fallback Prevents an "AI Ground Stop")**:
   Industrial plants cannot stop triaging critical pump cavitation or compressor overpressure alarms because an LLM API timed out or returned HTTP 503. Like an aircraft's mechanical backup instruments, the `.NET 10` gateway enforces a configurable `4000ms` upstream timeout and circuit breaker. If Python/Gemini is unreachable, times out, or throws `5xx`, `.NET 10` **never returns HTTP 500**—it instantaneously serves **HTTP 200** with `triage_mode: "deterministic_fallback"`, `ai_status: "degraded_unavailable"`, `ot_write_policy: "read_only"`, the original telemetry readings, and an audited local **OSHA 1910.147** Lockout/Tagout checklist (`MCC-BAY-A-BKR-01`, `MOV-CW-101A`, `MOV-CW-102A` for `PUMP-01`; `MCC-BAY-C-BKR-03`, `MOV-IA-301`, `PSV-301` for `COMPRESSOR-03`), while recording the `ai.fallback.activated` span event and incrementing `scada.gateway.fallback_total`.

---

## Architecture

```mermaid
flowchart LR
    Alarm["SCADA Alarm<br/>(PUMP-01 / COMPRESSOR-03)"] -->|"POST /api/v1/alarms/triage"| GW

    subgraph DotNet["Service A: .NET 10 SCADA Gateway (net10.0)"]
        GW["ASP.NET Core Minimal API<br/>Span: scada.gateway.ingest<br/>ot.write_policy=read_only"]
        CB["4000ms Timeout +<br/>Circuit Breaker"]
        FB["Deterministic OSHA 1910.147<br/>LOTO Fallback (HTTP 200)<br/>Event: ai.fallback.activated<br/>Counter: scada.gateway.fallback_total"]
        GW --> CB
        CB -->|"Timeout / Refused / 5xx"| FB
    end

    CB -->|"W3C traceparent<br/>POST /agent/triage"| API

    subgraph Python["Service B: Python 3.12 AI Triage Agent"]
        API["FastAPI + W3C Extract"]
        IA["Span: invoke_agent<br/>scada-triage-agent"]
        T1["Span: execute_tool<br/>scada.fetch_telemetry"]
        T2["Span: execute_tool<br/>scada.lookup_loto_sop"]
        GC["Span: generate_content<br/>gcp.gemini / gemini-3.5-flash-lite"]
        API --> IA
        IA --> T1
        IA --> T2
        IA --> GC
    end

    GC -->|"AGENT_MODE=live"| Gemini["Google Gemini API<br/>gemini-3.5-flash-lite"]

    subgraph Engine["FinOps & SLO Engine"]
        FIN["finops.py<br/>gen_ai.client.token.usage<br/>finops.token_cost_usd<br/>finops.budget_breached"]
        SLO["slo.py<br/>p95 <= 4000ms<br/>slo.span.latency_ms<br/>slo.span.violations"]
    end

    IA --> Engine
    GC --> Engine

    DotNet -->|"OTLP/HTTP Protobuf +<br/>GCP Structured JSON Logs"| GCP
    Python -->|"OTLP/HTTP Protobuf +<br/>Span-Correlated Logs (spanId)"| GCP
    Engine --> GCP

    GCP["Google Cloud Observability<br/>Cloud Trace • Cloud Logging • Cloud Monitoring<br/>Project: project-05778878-b8ca-4804-b1f"]
```

---
### Live Google Cloud Trace Proof
<img width="1158" height="948" alt="gcp-agent-otel-observability" src="https://github.com/user-attachments/assets/df2cda2e-221f-4483-9aa0-7fe7f1edea0f" />


## Verified Test, Trace, FinOps & AI-Outage Evidence

Every metric below is backed by real command output and OTLP recordings committed under [`docs/evidence/`](docs/evidence/):

| Verification Gate | Result | Exact Verified Metrics & Evidence File |
| :--- | :---: | :--- |
| **.NET 10 xUnit Integration Tests** | **PASS** | `5 passed, 0 failed` (`.NET 10.0.16`, SDK `10.0.116`): health/timeout/CB config, invalid payload `400`, W3C `traceparent` + custom span + GCP JSON log correlation, AI-outage HTTP 200 deterministic OSHA 1910.147 fallback (`PUMP-01` & `COMPRESSOR-03`), and `503`/timeout circuit-breaker trip — [`xunit_tests.log`](docs/evidence/xunit_tests.log) |
| **Python `pytest` Suite** | **PASS** | `14 passed, 0 failed` in `0.75s` (`Python 3.12.3`): W3C extract, 3 GenAI child spans, Token FinOps pricing/histograms/budget alerts, native OTLP-only Cloud Trace export & opt-in legacy v2 fallback, top-level `spanId` + `traceSampled` Cloud Logging unit tests, OTLP protobuf decoding, and span latency SLO math — [`pytest.log`](docs/evidence/pytest.log) |
| **Live Cloud Trace Export (GCP)** | **PASS** | Live `.NET 10 -> Python -> gemini-3.5-flash-lite` **11-span** polyglot traces exported with **HTTP 200** via native OTLP only (`telemetry.googleapis.com/v1/traces`; legacy v2 `batchWrite` skipped by default to avoid `span_id` collisions) + `logging.googleapis.com/v2/entries:write`: verified bidirectional per-span **Trace <-> Logs correlation** ("View Logs" per span) on trace `fcdc085494f4073f50a60cc5f0be140b` (`scada.gateway.ingest` span `3ce3c1e6d2fe72d5` & `generate_content` span `f1d4f199dcefa8f4`, top-level `spanId` + `traceSampled: true`; [Open in Cloud Trace Explorer](https://console.cloud.google.com/traces/list?project=project-05778878-b8ca-4804-b1f&tid=fcdc085494f4073f50a60cc5f0be140b)), and **SLO proof** on trace `983c52553eb73757e6a1a32e571a6644` (`2818.3ms <= 4000ms` SLO; `699` in + `177` out = `876` tokens; `$0.0001407`; [Open in Cloud Trace Explorer](https://console.cloud.google.com/traces/list?project=project-05778878-b8ca-4804-b1f&tid=983c52553eb73757e6a1a32e571a6644)) — [`cloud_trace_export.log`](docs/evidence/cloud_trace_export.log) |
| **Live 3-Alarm Polyglot FinOps & SLO Run** | **PASS** | `3/3` alarms matched `trace_id` across `.NET 10` & `Python` (`11` spans each; primary `dd47797ea779f13e75f39acd8200a483`). Live `gemini-3.5-flash-lite` total: `1,958` input + `458` output = `2,416` tokens = `$0.000379` USD (`$0.0001327` per `PUMP-01`/`COMPRESSOR-03` call; `$0.0001136` on `TURBINE-01` low-budget test triggering `finops.budget_breached=true`). Gateway `p50=1102.49ms`, `p95=3952.322ms <= 4000ms` SLO met — [`trace_finops_report.json`](docs/evidence/trace_finops_report.json), [`spans_sample.jsonl`](docs/evidence/spans_sample.jsonl) |
| **AI-Outage Deterministic Fallback Drill** | **PASS** | Python agent completely stopped (`Connection refused`). `.NET 10` returned **HTTP 200** in `103.34ms` (`trace_id: cbcfa282bb1f30283e4663ebdfd1a9b1`, `triage_mode: deterministic_fallback`, `ai_status: degraded_unavailable`, `ot_write_policy: read_only`) with preserved telemetry and exact `PUMP-01` OSHA 1910.147 IDs (`MCC-BAY-A-BKR-01`, `MOV-CW-101A`, `MOV-CW-102A`). `scada.gateway.ingest` recorded `STATUS_CODE_OK` + event `ai.fallback.activated`; downstream HTTP span recorded `STATUS_CODE_ERROR`; `scada.gateway.fallback_total` incremented — [`ai_outage_fallback.json`](docs/evidence/ai_outage_fallback.json) |
| **Terraform IaC Validation & Teardown** | **PASS** | `terraform init -backend=false && terraform validate` -> `Success! The configuration is valid.` (`hashicorp/google v6.50.0`). Zero billable compute/DB resources provisioned (`$0.00` idle cost) — [`terraform_validate.log`](docs/evidence/terraform_validate.log), [`teardown.log`](docs/evidence/teardown.log) |

---

## Repository Layout

```text
├── .github/workflows/
│   └── ci.yml                  # Polyglot CI gate (.NET 10 + Python 3.12 + Mock E2E + Outage Drill + Terraform)
├── src/
│   ├── dotnet-scada-gateway/   # .NET 10 Minimal API + Circuit Breaker + OSHA 1910.147 Fallback + OTel + GCP JSON logger
│   └── python-ai-agent/        # FastAPI + Gemini + GenAI semantic spans + finops.py + slo.py
├── tests/
│   ├── ScadaGateway.Tests/     # xUnit integration & AI-outage resilience tests (.NET 10)
│   └── python/                 # pytest unit & API tests (Python)
├── scripts/
│   ├── otlp_jsonl_collector.py # Local OTLP/HTTP protobuf+JSON receiver -> JSONL (spans, events, status, metrics)
│   ├── verify_e2e.py           # Full polyglot E2E verifier (mock & live, FinOps, SLO, GCP Cloud Trace export)
│   ├── run_outage_drill.py     # Standalone .NET 10 AI-outage fallback drill verifier
│   └── check_gcp_observability.py # GCP API, ADC, IAM & export readiness probe
├── deploy/
│   ├── otel-collector-config.yaml # OTLP -> Google Cloud Telemetry API (googleclientauth)
│   ├── Dockerfile.dotnet       # Multi-stage .NET 10 SCADA Gateway container (non-root)
│   ├── Dockerfile.python       # Multi-stage Python 3.12 AI Agent container (non-root)
│   └── cloudrun/               # Cloud Run v2 Knative YAML templates (maxScale=2, not deployed)
├── infra/terraform/            # Observability IAM, log-based metrics, SLO alert policy, Cloud Run v2 templates
└── docs/
    ├── INTERVIEW_NOTES.md      # Trade-offs, security/IAM, OT guardrails, circuit-breaker failure handling
    └── evidence/               # Real test logs, Cloud Trace export proof, outage drill JSON, spans JSONL
```

---

## 2-Minute Reviewer Reproduction: Happy-Path Tracing & Negative-Path AI-Outage Drill

Reviewers can reproduce both **happy-path polyglot distributed tracing** (`.NET 10 -> Python -> OTLP`) and **negative-path AI-outage resilience** (`.NET 10` deterministic OSHA 1910.147 fallback while Python/Gemini is down) in under 2 minutes with zero cloud credentials required:

### 1. Prerequisites & Environment Setup

```bash
# Requires .NET 10 SDK (dotnet --version -> 10.0.x) and Python 3.12+
source ~/venv/bin/activate
pip install -r requirements.txt

# Optional (live Gemini + GCP export only): configure GOOGLE_API_KEY in gitignored .env
cp .env.example .env
chmod 600 .env
```

### 2. Run Unit & Integration Tests (`.NET 10` xUnit + `Python` pytest)

```bash
# .NET 10 build & xUnit integration + AI-outage resilience tests (5 tests)
dotnet build src/dotnet-scada-gateway/ScadaGateway.csproj
dotnet test tests/ScadaGateway.Tests/ScadaGateway.Tests.csproj --verbosity normal

# Python pytest suite (14 tests, including spanId + traceSampled Cloud Logging unit tests)
source ~/venv/bin/activate
pytest -v
```

### 3. Happy-Path Polyglot Distributed Tracing (Offline Mock CI & Live Gemini + Cloud Trace)

```bash
source ~/venv/bin/activate

# (A) Zero-secret Happy-Path Polyglot Trace (identical to GitHub Actions CI gate)
# Starts local OTLP collector + Python agent (mock) + .NET 10 gateway, sends 3 SCADA alarms,
# and asserts shared W3C trace_id across 11 spans, Token FinOps, and p95 <= 4000ms SLO:
AGENT_MODE=mock python scripts/verify_e2e.py --mode mock --skip-gcp-export \
  --dotnet-port 5180 --python-port 8001 --slo-p95-ms 4000.0 \
  --spans-jsonl docs/evidence/otel_spans_mock.jsonl \
  --metrics-jsonl docs/evidence/otel_metrics_mock.jsonl

# (B) Optional Live Gemini (gemini-3.5-flash-lite) + Google Cloud Trace / Logging export:
python scripts/verify_e2e.py --mode live \
  --dotnet-port 5180 --python-port 8001 --slo-p95-ms 4000.0 \
  --spans-jsonl docs/evidence/spans_sample.jsonl \
  --metrics-jsonl docs/evidence/otel_metrics_live.jsonl \
  --report-json docs/evidence/trace_finops_report.json
```

### 4. Negative-Path AI-Outage Drill Commands (AI-Down Resilience)

Reproduces an AI service outage by starting **only** the local OTLP collector and `.NET 10` SCADA Gateway while the Python AI Agent is intentionally stopped (`Connection refused`), sending a `CRITICAL` `PUMP-01` alarm, and proving:
- **HTTP 200** deterministic OSHA 1910.147 Lockout/Tagout response (`triage_mode: "deterministic_fallback"`, `ai_status: "degraded_unavailable"`, `ot_write_policy: "read_only"`), never HTTP 500
- Exact isolation device IDs (`MCC-BAY-A-BKR-01`, `MOV-CW-101A`, `MOV-CW-102A`) and preserved telemetry readings
- `scada.gateway.ingest` span status `STATUS_CODE_OK` with `ai.fallback.activated` span event, downstream `POST` span `STATUS_CODE_ERROR`, and `scada.gateway.fallback_total` metric incremented:

```bash
# Option A: Automated 1-command outage drill (recommended — completes in ~5 seconds)
source ~/venv/bin/activate
python scripts/run_outage_drill.py --output docs/evidence/ai_outage_fallback.json

# Option B: Manual curl drill against a standalone .NET 10 gateway pointing at a dead AI port
PYTHON_AGENT_URL=http://127.0.0.1:18999 ASPNETCORE_URLS=http://127.0.0.1:5182 \
  dotnet run --project src/dotnet-scada-gateway/ScadaGateway.csproj &
GW_PID=$!
sleep 3
curl -sS -X POST http://127.0.0.1:5182/api/v1/alarms/triage \
  -H "Content-Type: application/json" \
  -d '{
    "asset_id": "PUMP-01",
    "plant_id": "PLANT-WEST-01",
    "severity": "CRITICAL",
    "telemetry_readings": {"bearing_temp_c": 95.2, "vibration_mm_s": 10.6, "suction_pressure_bar": 0.9},
    "alarm_message": "Bearing temperature HI-HI alarm (AI outage drill)"
  }' | python3 -m json.tool
kill $GW_PID
```

### 5. Check Google Cloud Observability Readiness (`project-05778878-b8ca-4804-b1f`)

```bash
source ~/venv/bin/activate
python scripts/check_gcp_observability.py
```

Required least-privilege writer roles for live GCP export: `roles/telemetry.writer`, `roles/cloudtrace.agent`, and `roles/logging.logWriter`.

---

## Cloud Cost Table & Terraform Cleanup Guardrails (`$0.00` Active Spend)

This repository is engineered for **$0.00 active GCP infrastructure spend** (`deploy_cloud_run = false` by default in [`infra/terraform/variables.tf`](infra/terraform/variables.tf)). Live observability verification exports only a handful of OTLP spans and structured logs within GCP's free tier, and all billable compute/database resources remain unprovisioned (verified in [`docs/evidence/teardown.log`](docs/evidence/teardown.log)).

| Resource / Service | Terraform / Config Setting | Guardrail / Tier | Active Count | Monthly Active GCP Spend |
| :--- | :--- | :--- | :---: | :---: |
| **Cloud Run v2 (`.NET 10` Gateway & `Python` Agent)** | `deploy_cloud_run = false` (default) | If enabled: `min_instance_count = 0`, `max_instance_count = 2` | `0` services | **`$0.00`** |
| **Cloud SQL** | Not provisioned | N/A (stateless telemetry gateway) | `0` instances | **`$0.00`** |
| **GKE / NAT Gateway / Cloud Composer** | Forbidden / Not provisioned | Zero always-on networking or cluster spend | `0` resources | **`$0.00`** |
| **Cloud Trace & Telemetry API (`telemetry.googleapis.com`)** | Live OTLP export verification | GCP free tier (`2.5M` spans/mo free; `< 50` spans exported) | Free tier | **`$0.00`** |
| **Cloud Logging (`logging.googleapis.com`)** | Structured JSON trace-correlated logs | GCP free tier (`50 GiB`/mo free; `< 10 KB` written) | Free tier | **`$0.00`** |
| **Gemini API (`gemini-3.5-flash-lite`)** | Mock mode (`AGENT_MODE=mock`) default in CI | Optional live verification: `2,416` tokens (`$0.000379` one-time) | On-demand only | **`$0.00`** idle |
| **Total Active GCP Spend** | **`deploy_cloud_run = false`** | **Verified via `gcloud run`/`gcloud sql` (`0` items)** | **0 billable** | **`$0.00 / month`** |

### Terraform Validation & Cost-Cleanup Commands

```bash
# Offline IaC validation
cd infra/terraform
terraform init -backend=false
terraform validate

# Destroy any optionally provisioned GCP resources to guarantee $0.00 idle spend
terraform destroy -auto-approve
```
