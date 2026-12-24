"""Configuration for the Python AI Triage & Token FinOps Agent."""

from __future__ import annotations

import os
from dataclasses import dataclass
from dotenv import load_dotenv

load_dotenv()


@dataclass(frozen=True)
class AgentSettings:
    service_name: str = "python-scada-ai-agent"
    service_version: str = "1.0.0"
    agent_name: str = "scada-triage-agent"
    agent_mode: str = "mock"  # "mock" | "live"
    gemini_model: str = "gemini-3.5-flash-lite"
    google_api_key: str = ""
    gcp_project_id: str = "project-05778878-b8ca-4804-b1f"
    otlp_endpoint: str = "http://127.0.0.1:4318"
    enable_otlp_export: bool = True
    enable_gcp_trace: bool = False
    enable_console_export: bool = False
    local_jsonl_path: str = ""
    session_budget_usd: float = 1.00
    max_call_cost_usd: float = 0.05
    max_request_tokens: int = 10000
    slo_p95_target_ms: float = 4000.0

    @classmethod
    def from_env(cls) -> "AgentSettings":
        return cls(
            service_name=os.getenv("OTEL_SERVICE_NAME", "python-scada-ai-agent"),
            service_version=os.getenv("OTEL_SERVICE_VERSION", "1.0.0"),
            agent_name=os.getenv("GEN_AI_AGENT_NAME", "scada-triage-agent"),
            agent_mode=os.getenv("AGENT_MODE", "mock").strip().lower(),
            gemini_model=os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite").strip(),
            google_api_key=os.getenv("GOOGLE_API_KEY", "").strip(),
            gcp_project_id=os.getenv("GCP_PROJECT_ID", "project-05778878-b8ca-4804-b1f").strip(),
            otlp_endpoint=os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://127.0.0.1:4318").strip(),
            enable_otlp_export=os.getenv("OTEL_ENABLE_OTLP_EXPORT", "true").lower() in ("1", "true", "yes"),
            enable_gcp_trace=os.getenv("OTEL_ENABLE_GCP_TRACE", "false").lower() in ("1", "true", "yes"),
            enable_console_export=os.getenv("OTEL_ENABLE_CONSOLE_EXPORT", "false").lower() in ("1", "true", "yes"),
            local_jsonl_path=os.getenv("OTEL_LOCAL_JSONL_PATH", "").strip(),
            session_budget_usd=float(os.getenv("FINOPS_SESSION_BUDGET_USD", "1.00")),
            max_call_cost_usd=float(os.getenv("FINOPS_MAX_CALL_COST_USD", "0.05")),
            max_request_tokens=int(os.getenv("FINOPS_MAX_REQUEST_TOKENS", "10000")),
            slo_p95_target_ms=float(os.getenv("SLO_P95_TARGET_MS", "4000.0")),
        )
