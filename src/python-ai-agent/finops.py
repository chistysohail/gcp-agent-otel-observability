"""Token FinOps calculator and OpenTelemetry metrics recorder."""

from __future__ import annotations

from dataclasses import dataclass, field
from threading import Lock
from typing import Any

from opentelemetry import metrics

from schemas import TokenFinOpsSummary

# USD per 1,000,000 tokens (input, output)
DEFAULT_MODEL_PRICING_PER_1M: dict[str, tuple[float, float]] = {
    "gemini-3.5-flash-lite": (0.10, 0.40),
    "gemini-2.5-flash-lite": (0.10, 0.40),
    "gemini-3.5-flash": (0.30, 2.50),
    "gemini-2.5-flash": (0.30, 2.50),
    "gemini-2.5-pro": (1.25, 10.00),
}
FALLBACK_PRICING_PER_1M: tuple[float, float] = (0.15, 0.60)


def calculate_token_cost_usd(
    model: str,
    input_tokens: int,
    output_tokens: int,
    pricing_table: dict[str, tuple[float, float]] | None = None,
) -> tuple[float, float, float]:
    """Return (input_cost_usd, output_cost_usd, total_cost_usd) rounded to 8 decimals."""
    if input_tokens < 0 or output_tokens < 0:
        raise ValueError("Token counts must be non-negative")

    table = pricing_table or DEFAULT_MODEL_PRICING_PER_1M
    normalized_model = model.replace("models/", "").strip().lower()
    input_rate, output_rate = table.get(normalized_model, FALLBACK_PRICING_PER_1M)

    input_cost = round((input_tokens / 1_000_000.0) * input_rate, 8)
    output_cost = round((output_tokens / 1_000_000.0) * output_rate, 8)
    total_cost = round(input_cost + output_cost, 8)
    return input_cost, output_cost, total_cost


@dataclass
class _ModelAccumulator:
    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    total_cost_usd: float = 0.0


class TokenFinOpsTracker:
    """Calculates per-call LLM USD cost, emits OTel FinOps metrics, and tracks budgets."""

    def __init__(
        self,
        meter: metrics.Meter | None = None,
        session_budget_usd: float = 1.00,
        max_call_cost_usd: float = 0.05,
        max_request_tokens: int = 10000,
        pricing_table: dict[str, tuple[float, float]] | None = None,
    ) -> None:
        self._meter = meter or metrics.get_meter("python-scada-ai-agent", "1.0.0")
        self._session_budget_usd = session_budget_usd
        self._max_call_cost_usd = max_call_cost_usd
        self._max_request_tokens = max_request_tokens
        self._pricing_table = pricing_table or DEFAULT_MODEL_PRICING_PER_1M

        self.token_usage_histogram = self._meter.create_histogram(
            name="gen_ai.client.token.usage",
            unit="{token}",
            description="Number of input and output tokens used per GenAI operation",
        )
        self.token_cost_counter = self._meter.create_counter(
            name="finops.token_cost_usd",
            unit="USD",
            description="Cumulative USD cost of GenAI token usage",
        )
        self.budget_breach_counter = self._meter.create_counter(
            name="finops.budget_breaches",
            unit="{breach}",
            description="Number of requests breaching configured token or USD FinOps budget caps",
        )

        self._lock = Lock()
        self._total_calls: int = 0
        self._total_input_tokens: int = 0
        self._total_output_tokens: int = 0
        self._total_cost_usd: float = 0.0
        self._budget_alerts: int = 0
        self._by_model: dict[str, _ModelAccumulator] = {}

    def calculate_preview_cost(
        self, model: str, input_tokens: int, output_tokens: int
    ) -> tuple[float, float, float]:
        return calculate_token_cost_usd(
            model=model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            pricing_table=self._pricing_table,
        )

    def record_usage(
        self,
        model: str,
        input_tokens: int,
        output_tokens: int,
        *,
        agent_name: str = "scada-triage-agent",
        plant_id: str = "unknown",
        asset_id: str = "unknown",
        operation_name: str = "generate_content",
        provider_name: str = "gcp.gemini",
        max_cost_usd: float | None = None,
        max_tokens: int | None = None,
    ) -> TokenFinOpsSummary:
        input_cost, output_cost, total_cost = calculate_token_cost_usd(
            model=model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            pricing_table=self._pricing_table,
        )
        total_tokens = input_tokens + output_tokens
        effective_cost_cap = self._max_call_cost_usd if max_cost_usd is None else max_cost_usd
        effective_token_cap = self._max_request_tokens if max_tokens is None else max_tokens

        base_attrs = {
            "gen_ai.operation.name": operation_name,
            "gen_ai.provider.name": provider_name,
            "gen_ai.request.model": model,
            "gen_ai.agent.name": agent_name,
        }

        self.token_usage_histogram.record(
            input_tokens,
            attributes={**base_attrs, "gen_ai.token.type": "input"},
        )
        self.token_usage_histogram.record(
            output_tokens,
            attributes={**base_attrs, "gen_ai.token.type": "output"},
        )
        self.token_cost_counter.add(
            total_cost,
            attributes={
                "gen_ai.request.model": model,
                "gen_ai.agent.name": agent_name,
                "scada.plant_id": plant_id,
                "scada.asset_id": asset_id,
            },
        )

        breach_reasons: list[str] = []
        with self._lock:
            self._total_calls += 1
            self._total_input_tokens += input_tokens
            self._total_output_tokens += output_tokens
            self._total_cost_usd = round(self._total_cost_usd + total_cost, 8)

            acc = self._by_model.setdefault(model, _ModelAccumulator())
            acc.calls += 1
            acc.input_tokens += input_tokens
            acc.output_tokens += output_tokens
            acc.total_cost_usd = round(acc.total_cost_usd + total_cost, 8)

            if total_cost > effective_cost_cap:
                breach_reasons.append(
                    f"request cost ${total_cost:.8f} exceeded cap ${effective_cost_cap:.8f}"
                )
            if total_tokens > effective_token_cap:
                breach_reasons.append(
                    f"request tokens {total_tokens} exceeded cap {effective_token_cap}"
                )
            if self._total_cost_usd > self._session_budget_usd:
                breach_reasons.append(
                    f"session cost ${self._total_cost_usd:.8f} exceeded budget ${self._session_budget_usd:.8f}"
                )

            budget_breached = len(breach_reasons) > 0
            if budget_breached:
                self._budget_alerts += 1

        if budget_breached:
            self.budget_breach_counter.add(
                1,
                attributes={
                    "gen_ai.request.model": model,
                    "gen_ai.agent.name": agent_name,
                    "scada.plant_id": plant_id,
                    "scada.asset_id": asset_id,
                    "finops.budget_breached": "true",
                },
            )

        return TokenFinOpsSummary(
            model=model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            total_tokens=total_tokens,
            input_cost_usd=input_cost,
            output_cost_usd=output_cost,
            total_cost_usd=total_cost,
            budget_cap_usd=effective_cost_cap,
            budget_cap_tokens=effective_token_cap,
            budget_breached=budget_breached,
            budget_alert=budget_breached,
            budget_breach_reason="; ".join(breach_reasons) if breach_reasons else None,
        )

    def get_summary(self) -> dict[str, Any]:
        with self._lock:
            avg_cost = (
                round(self._total_cost_usd / self._total_calls, 8)
                if self._total_calls > 0
                else 0.0
            )
            utilization_pct = (
                round((self._total_cost_usd / self._session_budget_usd) * 100.0, 4)
                if self._session_budget_usd > 0
                else 0.0
            )
            return {
                "total_calls": self._total_calls,
                "total_input_tokens": self._total_input_tokens,
                "total_output_tokens": self._total_output_tokens,
                "total_tokens": self._total_input_tokens + self._total_output_tokens,
                "total_cost_usd": self._total_cost_usd,
                "avg_cost_per_call_usd": avg_cost,
                "session_budget_usd": self._session_budget_usd,
                "max_call_cost_usd": self._max_call_cost_usd,
                "max_request_tokens": self._max_request_tokens,
                "budget_utilization_pct": utilization_pct,
                "budget_alerts": self._budget_alerts,
                "budget_breaches": self._budget_alerts,
                "by_model": {
                    model: {
                        "calls": acc.calls,
                        "input_tokens": acc.input_tokens,
                        "output_tokens": acc.output_tokens,
                        "total_cost_usd": acc.total_cost_usd,
                    }
                    for model, acc in self._by_model.items()
                },
            }
