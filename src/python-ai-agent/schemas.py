"""Pydantic request and response schemas for SCADA Alarm Triage."""

from __future__ import annotations

from typing import Any
from pydantic import BaseModel, Field


class AlarmTriageRequest(BaseModel):
    asset_id: str = Field(..., min_length=1, description="SCADA asset identifier, e.g. PUMP-04")
    plant_id: str = Field(..., min_length=1, description="Plant or site identifier, e.g. PLANT-WEST-01")
    severity: str = Field(..., description="Alarm severity: LOW, MEDIUM, HIGH, CRITICAL")
    telemetry_readings: dict[str, float] = Field(
        default_factory=dict,
        description="Key-value numeric SCADA sensor readings",
    )
    alarm_message: str = Field(..., min_length=1, description="Raw SCADA alarm message")
    conversation_id: str | None = Field(
        default=None,
        description="Optional conversation/incident ID for gen_ai.conversation.id",
    )


class TokenFinOpsSummary(BaseModel):
    model: str
    input_tokens: int
    output_tokens: int
    total_tokens: int
    input_cost_usd: float
    output_cost_usd: float
    total_cost_usd: float
    budget_alert: bool = False


class SpanLatencyCheck(BaseModel):
    span_name: str
    duration_ms: float
    slo_target_ms: float
    within_slo: bool


class AgentTriageResponse(BaseModel):
    trace_id: str
    span_id: str
    conversation_id: str
    asset_id: str
    plant_id: str
    severity: str
    ot_write_policy: str = "read_only"
    agent_mode: str
    model: str
    triage_priority: str
    root_cause_hypothesis: str
    recommended_actions: list[str]
    loto_sop_id: str
    requires_human_approval: bool = True
    tool_outputs: dict[str, Any]
    finops: TokenFinOpsSummary
    slo_checks: list[SpanLatencyCheck]
