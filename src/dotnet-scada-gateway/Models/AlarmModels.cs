using System.Text.Json;
using System.Text.Json.Serialization;

namespace ScadaGateway.Models;

public sealed record AlarmTriageRequest
{
    [JsonPropertyName("asset_id")]
    public string AssetId { get; init; } = string.Empty;

    [JsonPropertyName("plant_id")]
    public string PlantId { get; init; } = string.Empty;

    [JsonPropertyName("severity")]
    public string Severity { get; init; } = string.Empty;

    [JsonPropertyName("telemetry_readings")]
    public Dictionary<string, double> TelemetryReadings { get; init; } = new();

    [JsonPropertyName("alarm_message")]
    public string AlarmMessage { get; init; } = string.Empty;

    [JsonPropertyName("conversation_id")]
    public string? ConversationId { get; init; }

    [JsonPropertyName("max_cost_usd")]
    public double? MaxCostUsd { get; init; }

    [JsonPropertyName("max_tokens")]
    public int? MaxTokens { get; init; }
}

public sealed record DeterministicLotoChecklist
{
    [JsonPropertyName("loto_standard")]
    public string LotoStandard { get; init; } = "OSHA 1910.147";

    [JsonPropertyName("loto_sop_id")]
    public string LotoSopId { get; init; } = string.Empty;

    [JsonPropertyName("asset_id")]
    public string AssetId { get; init; } = string.Empty;

    [JsonPropertyName("triage_priority")]
    public string TriagePriority { get; init; } = "P1-IMMEDIATE";

    [JsonPropertyName("requires_human_approval")]
    public bool RequiresHumanApproval { get; init; } = true;

    [JsonPropertyName("fallback_reason")]
    public string FallbackReason { get; init; } = string.Empty;

    [JsonPropertyName("isolation_device_ids")]
    public IReadOnlyList<string> IsolationDeviceIds { get; init; } = [];

    [JsonPropertyName("checklist_steps")]
    public IReadOnlyList<string> ChecklistSteps { get; init; } = [];

    [JsonPropertyName("ppe_required")]
    public IReadOnlyList<string> PpeRequired { get; init; } = [];
}

public sealed record GatewayTriageResponse
{
    [JsonPropertyName("trace_id")]
    public string TraceId { get; init; } = string.Empty;

    [JsonPropertyName("gateway_span_id")]
    public string GatewaySpanId { get; init; } = string.Empty;

    [JsonPropertyName("asset_id")]
    public string AssetId { get; init; } = string.Empty;

    [JsonPropertyName("plant_id")]
    public string PlantId { get; init; } = string.Empty;

    [JsonPropertyName("severity")]
    public string Severity { get; init; } = string.Empty;

    [JsonPropertyName("triage_mode")]
    public string TriageMode { get; init; } = "ai_triage";

    [JsonPropertyName("ai_status")]
    public string AiStatus { get; init; } = "available";

    [JsonPropertyName("ot_write_policy")]
    public string OtWritePolicy { get; init; } = "read_only";

    [JsonPropertyName("telemetry_readings")]
    public Dictionary<string, double> TelemetryReadings { get; init; } = new();

    [JsonPropertyName("circuit_breaker_state")]
    public string CircuitBreakerState { get; init; } = "closed";

    [JsonPropertyName("gateway_duration_ms")]
    public double GatewayDurationMs { get; init; }

    [JsonPropertyName("gateway_slo_target_ms")]
    public double GatewaySloTargetMs { get; init; }

    [JsonPropertyName("gateway_within_slo")]
    public bool GatewayWithinSlo { get; init; }

    [JsonPropertyName("deterministic_loto_fallback")]
    [JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)]
    public DeterministicLotoChecklist? DeterministicLotoFallback { get; init; }

    [JsonPropertyName("agent_triage")]
    [JsonIgnore(Condition = JsonIgnoreCondition.WhenWritingNull)]
    public JsonElement? AgentTriage { get; init; }
}
