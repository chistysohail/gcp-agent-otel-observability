"""SCADA Triage AI Agent instrumented with OpenTelemetry GenAI Semantic Conventions."""

from __future__ import annotations

import json
import time
import uuid
from typing import Any

from opentelemetry import context as otel_context
from opentelemetry import trace

from config import AgentSettings
from finops import TokenFinOpsTracker
from schemas import AgentTriageResponse, AlarmTriageRequest, SpanLatencyCheck
from slo import SpanLatencySloEvaluator
from telemetry import emit_gcp_structured_log
from tools import execute_fetch_telemetry, execute_lookup_loto_sop


class ScadaTriageAgent:
    """Polyglot-traced AI triage agent with invoke_agent, execute_tool, and generate_content spans."""

    def __init__(
        self,
        settings: AgentSettings,
        tracer: trace.Tracer,
        finops: TokenFinOpsTracker,
        slo_evaluator: SpanLatencySloEvaluator,
    ) -> None:
        self.settings = settings
        self.tracer = tracer
        self.finops = finops
        self.slo_evaluator = slo_evaluator
        self._genai_client: Any | None = None

    def _get_genai_client(self) -> Any:
        if self._genai_client is None:
            if not self.settings.google_api_key:
                raise RuntimeError("GOOGLE_API_KEY is required when AGENT_MODE=live")
            from google import genai

            self._genai_client = genai.Client(api_key=self.settings.google_api_key)
        return self._genai_client

    def triage(
        self,
        request: AlarmTriageRequest,
        parent_context: otel_context.Context | None = None,
    ) -> AgentTriageResponse:
        conversation_id = request.conversation_id or f"conv-{uuid.uuid4().hex[:12]}"
        slo_checks: list[SpanLatencyCheck] = []
        invoke_t0 = time.perf_counter()

        token = otel_context.attach(parent_context) if parent_context is not None else None
        try:
            with self.tracer.start_as_current_span("invoke_agent") as agent_span:
                agent_span.set_attribute("gen_ai.operation.name", "invoke_agent")
                agent_span.set_attribute("gen_ai.agent.name", self.settings.agent_name)
                agent_span.set_attribute("gen_ai.conversation.id", conversation_id)
                agent_span.set_attribute("scada.asset_id", request.asset_id)
                agent_span.set_attribute("scada.plant_id", request.plant_id)
                agent_span.set_attribute("scada.alarm_severity", request.severity.upper())
                agent_span.set_attribute("ot.write_policy", "read_only")

                span_ctx = agent_span.get_span_context()
                trace_id = f"{span_ctx.trace_id:032x}"
                span_id = f"{span_ctx.span_id:016x}"

                # Child span (b1): execute_tool scada.fetch_telemetry
                telemetry_tool_out, tel_slo = execute_fetch_telemetry(
                    self.tracer,
                    self.slo_evaluator,
                    asset_id=request.asset_id,
                    plant_id=request.plant_id,
                    telemetry_readings=request.telemetry_readings,
                )
                slo_checks.append(tel_slo)

                # Child span (b2): execute_tool scada.lookup_loto_sop
                loto_tool_out, loto_slo = execute_lookup_loto_sop(
                    self.tracer,
                    self.slo_evaluator,
                    asset_id=request.asset_id,
                    plant_id=request.plant_id,
                    severity=request.severity.upper(),
                )
                slo_checks.append(loto_slo)

                # Child span (c): generate_content (Gemini live or deterministic mock)
                llm_result, input_tokens, output_tokens, finish_reasons, gen_slo = self._generate_triage(
                    request=request,
                    telemetry_tool_out=telemetry_tool_out,
                    loto_tool_out=loto_tool_out,
                )
                slo_checks.append(gen_slo)

                finops_summary = self.finops.record_usage(
                    model=self.settings.gemini_model,
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    agent_name=self.settings.agent_name,
                    plant_id=request.plant_id,
                    asset_id=request.asset_id,
                    max_cost_usd=request.max_cost_usd,
                    max_tokens=request.max_tokens,
                )
                agent_span.set_attribute("finops.token_cost_usd", finops_summary.total_cost_usd)
                agent_span.set_attribute("finops.total_tokens", finops_summary.total_tokens)
                agent_span.set_attribute("finops.budget_cap_usd", finops_summary.budget_cap_usd)
                agent_span.set_attribute("finops.budget_breached", finops_summary.budget_breached)
                agent_span.set_attribute("gen_ai.response.finish_reasons", tuple(finish_reasons))

                emit_gcp_structured_log(
                    severity="WARNING" if finops_summary.budget_breached else "INFO",
                    message=(
                        f"Completed AI triage for {request.asset_id} ({self.settings.agent_mode}) "
                        f"tokens={finops_summary.total_tokens} cost_usd={finops_summary.total_cost_usd:.8f} "
                        f"budget_breached={finops_summary.budget_breached}"
                    ),
                    gcp_project_id=self.settings.gcp_project_id,
                    trace_id=trace_id,
                    span_id=span_id,
                    extra={
                        "scada.asset_id": request.asset_id,
                        "scada.plant_id": request.plant_id,
                        "gen_ai.agent.name": self.settings.agent_name,
                        "gen_ai.request.model": self.settings.gemini_model,
                        "finops.token_cost_usd": finops_summary.total_cost_usd,
                        "finops.budget_breached": finops_summary.budget_breached,
                        "finops.budget_cap_usd": finops_summary.budget_cap_usd,
                    },
                )

            invoke_duration_ms = (time.perf_counter() - invoke_t0) * 1000.0
            slo_checks.append(
                self.slo_evaluator.evaluate_span(
                    "invoke_agent",
                    invoke_duration_ms,
                    attributes={"gen_ai.agent.name": self.settings.agent_name},
                )
            )

            return AgentTriageResponse(
                trace_id=trace_id,
                span_id=span_id,
                conversation_id=conversation_id,
                asset_id=request.asset_id,
                plant_id=request.plant_id,
                severity=request.severity.upper(),
                ot_write_policy="read_only",
                agent_mode=self.settings.agent_mode,
                model=self.settings.gemini_model,
                triage_priority=llm_result["triage_priority"],
                root_cause_hypothesis=llm_result["root_cause_hypothesis"],
                recommended_actions=llm_result["recommended_actions"],
                loto_sop_id=loto_tool_out["loto_sop_id"],
                requires_human_approval=True,
                tool_outputs={
                    "scada.fetch_telemetry": telemetry_tool_out,
                    "scada.lookup_loto_sop": loto_tool_out,
                },
                finops=finops_summary,
                slo_checks=slo_checks,
            )
        finally:
            if token is not None:
                otel_context.detach(token)

    def _generate_triage(
        self,
        *,
        request: AlarmTriageRequest,
        telemetry_tool_out: dict[str, Any],
        loto_tool_out: dict[str, Any],
    ) -> tuple[dict[str, Any], int, int, list[str], SpanLatencyCheck]:
        gen_t0 = time.perf_counter()

        with self.tracer.start_as_current_span("generate_content") as span:
            span.set_attribute("gen_ai.operation.name", "generate_content")
            span.set_attribute("gen_ai.provider.name", "gcp.gemini")
            span.set_attribute("gen_ai.request.model", self.settings.gemini_model)

            if self.settings.agent_mode == "live":
                llm_result, input_tokens, output_tokens, finish_reasons = self._call_gemini_live(
                    request=request,
                    telemetry_tool_out=telemetry_tool_out,
                    loto_tool_out=loto_tool_out,
                )
            else:
                llm_result, input_tokens, output_tokens, finish_reasons = self._call_gemini_mock(
                    request=request,
                    telemetry_tool_out=telemetry_tool_out,
                    loto_tool_out=loto_tool_out,
                )

            span.set_attribute("gen_ai.usage.input_tokens", input_tokens)
            span.set_attribute("gen_ai.usage.output_tokens", output_tokens)
            span.set_attribute("gen_ai.response.finish_reasons", tuple(finish_reasons))
            _, _, est_cost_usd = self.finops.calculate_preview_cost(
                self.settings.gemini_model, input_tokens, output_tokens
            )
            eff_cost_cap = (
                request.max_cost_usd
                if request.max_cost_usd is not None
                else self.settings.max_call_cost_usd
            )
            eff_token_cap = (
                request.max_tokens
                if request.max_tokens is not None
                else self.settings.max_request_tokens
            )
            span.set_attribute("finops.token_cost_usd", est_cost_usd)
            span.set_attribute(
                "finops.budget_breached",
                (est_cost_usd > eff_cost_cap) or ((input_tokens + output_tokens) > eff_token_cap),
            )

        duration_ms = (time.perf_counter() - gen_t0) * 1000.0
        slo_check = self.slo_evaluator.evaluate_span(
            "generate_content",
            duration_ms,
            attributes={"gen_ai.request.model": self.settings.gemini_model},
        )
        return llm_result, input_tokens, output_tokens, finish_reasons, slo_check

    def _call_gemini_live(
        self,
        *,
        request: AlarmTriageRequest,
        telemetry_tool_out: dict[str, Any],
        loto_tool_out: dict[str, Any],
    ) -> tuple[dict[str, Any], int, int, list[str]]:
        from google.genai import types

        client = self._get_genai_client()
        prompt = (
            "You are a read-only industrial SCADA alarm triage assistant. "
            "Never recommend automated PLC writes; all physical actions require human approval and LOTO.\n"
            f"Asset: {request.asset_id} (Plant: {request.plant_id}, Severity: {request.severity})\n"
            f"Alarm Message: {request.alarm_message}\n"
            f"Telemetry Analysis: {json.dumps(telemetry_tool_out)}\n"
            f"LOTO SOP: {json.dumps(loto_tool_out)}\n"
            "Return ONLY valid JSON with keys: "
            "triage_priority (string, e.g. P1-IMMEDIATE/P2-URGENT/P3-MONITOR), "
            "root_cause_hypothesis (concise string), "
            "recommended_actions (array of 3 concise read-only/operator steps referencing the LOTO SOP ID)."
        )

        response = client.models.generate_content(
            model=self.settings.gemini_model,
            contents=prompt,
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                temperature=0.1,
                max_output_tokens=400,
            ),
        )

        usage = getattr(response, "usage_metadata", None)
        input_tokens = int(getattr(usage, "prompt_token_count", 0) or 0)
        output_tokens = int(getattr(usage, "candidates_token_count", 0) or 0)

        finish_reasons: list[str] = []
        candidates = getattr(response, "candidates", None) or []
        for cand in candidates:
            fr = getattr(cand, "finish_reason", None)
            if fr is not None:
                finish_reasons.append(str(fr).split(".")[-1].lower())
        if not finish_reasons:
            finish_reasons = ["stop"]

        raw_text = (getattr(response, "text", None) or "{}").strip()
        try:
            parsed = json.loads(raw_text)
        except json.JSONDecodeError:
            parsed = {}

        triage_priority = str(parsed.get("triage_priority") or "P1-IMMEDIATE")
        root_cause = str(
            parsed.get("root_cause_hypothesis")
            or f"Elevated sensor readings on {request.asset_id} consistent with mechanical/process fault."
        )
        actions = parsed.get("recommended_actions")
        if not isinstance(actions, list) or not actions:
            actions = [
                f"Dispatch field operator to visually inspect {request.asset_id}",
                f"Review LOTO SOP {loto_tool_out['loto_sop_id']} prior to any maintenance",
                "Maintain read-only SCADA monitoring until human operator approval",
            ]
        else:
            actions = [str(a) for a in actions]

        return (
            {
                "triage_priority": triage_priority,
                "root_cause_hypothesis": root_cause,
                "recommended_actions": actions,
            },
            input_tokens,
            output_tokens,
            finish_reasons,
        )

    def _call_gemini_mock(
        self,
        *,
        request: AlarmTriageRequest,
        telemetry_tool_out: dict[str, Any],
        loto_tool_out: dict[str, Any],
    ) -> tuple[dict[str, Any], int, int, list[str]]:
        severity = request.severity.upper()
        priority_map = {
            "CRITICAL": "P1-IMMEDIATE",
            "HIGH": "P2-URGENT",
            "MEDIUM": "P3-SCHEDULED",
            "LOW": "P4-MONITOR",
        }
        anomaly_names = [a["metric"] for a in telemetry_tool_out.get("anomalies", [])]
        if anomaly_names:
            hypothesis = (
                f"Deterministic triage for {request.asset_id}: threshold breach on "
                f"{', '.join(anomaly_names)} indicating bearing overheating or cavitation risk."
            )
        else:
            hypothesis = (
                f"Deterministic triage for {request.asset_id}: alarm triggered "
                f"('{request.alarm_message}') without nominal baseline breach."
            )

        actions = [
            f"Keep OT control plane read-only and notify {request.plant_id} shift supervisor.",
            f"Verify live gauges on {request.asset_id} against SCADA historian trend.",
            f"Require human approval and execute {loto_tool_out['loto_sop_id']} before mechanical inspection.",
        ]

        # Deterministic token counts based on payload size for reproducible FinOps CI tests
        input_tokens = 240 + len(request.alarm_message) + (len(request.telemetry_readings) * 12)
        output_tokens = 115
        return (
            {
                "triage_priority": priority_map.get(severity, "P2-URGENT"),
                "root_cause_hypothesis": hypothesis,
                "recommended_actions": actions,
            },
            input_tokens,
            output_tokens,
            ["stop"],
        )
