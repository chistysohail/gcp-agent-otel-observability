"""FastAPI service for the Python SCADA AI Triage & Token FinOps Agent."""

from __future__ import annotations

import os
import sys
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Request
from opentelemetry import propagate, trace
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.sdk.trace.export import SpanExporter

from agent import ScadaTriageAgent
from config import AgentSettings
from finops import TokenFinOpsTracker
from schemas import AgentTriageResponse, AlarmTriageRequest
from slo import SpanLatencySloEvaluator
from telemetry import configure_telemetry


def create_app(
    settings: AgentSettings | None = None,
    extra_span_exporters: list[SpanExporter] | None = None,
    configure_otel: bool = True,
) -> FastAPI:
    cfg = settings or AgentSettings.from_env()

    tracer_provider = None
    meter_provider = None
    active_exporters: list[str] = []

    if configure_otel:
        tracer_provider, meter_provider, active_exporters = configure_telemetry(
            cfg, extra_span_exporters=extra_span_exporters
        )

    tracer = (
        tracer_provider.get_tracer("python-scada-ai-agent", cfg.service_version)
        if tracer_provider is not None
        else trace.get_tracer("python-scada-ai-agent", cfg.service_version)
    )
    meter = (
        meter_provider.get_meter("python-scada-ai-agent", cfg.service_version)
        if meter_provider is not None
        else None
    )

    finops = TokenFinOpsTracker(
        meter=meter,
        session_budget_usd=cfg.session_budget_usd,
        max_call_cost_usd=cfg.max_call_cost_usd,
        max_request_tokens=cfg.max_request_tokens,
    )
    slo_evaluator = SpanLatencySloEvaluator(
        meter=meter,
        p95_target_ms=cfg.slo_p95_target_ms,
    )
    triage_agent = ScadaTriageAgent(
        settings=cfg,
        tracer=tracer,
        finops=finops,
        slo_evaluator=slo_evaluator,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        yield
        if tracer_provider is not None:
            tracer_provider.force_flush(timeout_millis=3000)
            tracer_provider.shutdown()
        if meter_provider is not None:
            meter_provider.force_flush(timeout_millis=3000)
            meter_provider.shutdown()

    app = FastAPI(
        title="Python SCADA AI Triage & Token FinOps Agent",
        version=cfg.service_version,
        lifespan=lifespan,
    )

    app.state.settings = cfg
    app.state.finops = finops
    app.state.slo_evaluator = slo_evaluator
    app.state.triage_agent = triage_agent
    app.state.active_exporters = active_exporters
    app.state.tracer_provider = tracer_provider
    app.state.meter_provider = meter_provider

    FastAPIInstrumentor.instrument_app(app, tracer_provider=tracer_provider)

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {
            "status": "healthy",
            "service": cfg.service_name,
            "agent_name": cfg.agent_name,
            "agent_mode": cfg.agent_mode,
            "model": cfg.gemini_model,
            "ot_write_policy": "read_only",
            "exporters": active_exporters,
        }

    @app.post("/agent/triage", response_model=AgentTriageResponse)
    def triage_alarm(payload: AlarmTriageRequest, request: Request) -> AgentTriageResponse:
        # Extract incoming W3C traceparent from .NET 10 gateway (or caller).
        # If FastAPIInstrumentor already created a server span on the same trace_id,
        # keep it as parent so invoke_agent nests directly under POST /agent/triage.
        carrier = {k.lower(): v for k, v in request.headers.items()}
        extracted_ctx = None
        if "traceparent" in carrier:
            candidate = propagate.extract(carrier)
            current_ctx = trace.get_current_span().get_span_context()
            extracted_span_ctx = trace.get_current_span(candidate).get_span_context()
            if not (current_ctx.is_valid and current_ctx.trace_id == extracted_span_ctx.trace_id):
                extracted_ctx = candidate
        return triage_agent.triage(payload, parent_context=extracted_ctx)

    @app.get("/metrics/finops")
    def get_finops_metrics() -> dict[str, Any]:
        return finops.get_summary()

    @app.get("/metrics/slo")
    def get_slo_metrics() -> dict[str, Any]:
        return slo_evaluator.get_slo_report()

    return app


_AUTO_INIT = (
    os.getenv("OTEL_DISABLE_AUTO_INIT", "false").lower() != "true"
    and "pytest" not in sys.modules
)

app = create_app(configure_otel=_AUTO_INIT) if _AUTO_INIT else None


if __name__ == "__main__":
    import uvicorn

    port = int(os.getenv("PYTHON_AGENT_PORT", "8001"))
    uvicorn.run(app or create_app(configure_otel=True), host="127.0.0.1", port=port)
