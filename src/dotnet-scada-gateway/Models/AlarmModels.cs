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

    [JsonPropertyName("ot_write_policy")]
    public string OtWritePolicy { get; init; } = "read_only";

    [JsonPropertyName("gateway_duration_ms")]
    public double GatewayDurationMs { get; init; }

    [JsonPropertyName("gateway_slo_target_ms")]
    public double GatewaySloTargetMs { get; init; }

    [JsonPropertyName("gateway_within_slo")]
    public bool GatewayWithinSlo { get; init; }

    [JsonPropertyName("agent_triage")]
    public JsonElement AgentTriage { get; init; }
}
