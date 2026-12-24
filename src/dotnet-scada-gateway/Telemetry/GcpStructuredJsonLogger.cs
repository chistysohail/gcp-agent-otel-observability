using System.Diagnostics;
using System.Text.Json;

namespace ScadaGateway.Telemetry;

public interface IGcpStructuredLogger
{
    string Log(
        string severity,
        string message,
        Activity? activity,
        Dictionary<string, object?>? fields = null);
}

public sealed class GcpStructuredJsonLogger : IGcpStructuredLogger
{
    private readonly string _gcpProjectId;
    private readonly Action<string> _sink;

    public GcpStructuredJsonLogger(string gcpProjectId, Action<string>? sink = null)
    {
        _gcpProjectId = string.IsNullOrWhiteSpace(gcpProjectId)
            ? "project-05778878-b8ca-4804-b1f"
            : gcpProjectId;
        _sink = sink ?? Console.WriteLine;
    }

    public string Log(
        string severity,
        string message,
        Activity? activity,
        Dictionary<string, object?>? fields = null)
    {
        var traceId = activity?.TraceId.ToString() ?? string.Empty;
        var spanId = activity?.SpanId.ToString() ?? string.Empty;

        var payload = new Dictionary<string, object?>
        {
            ["timestamp"] = DateTimeOffset.UtcNow.ToString("O"),
            ["severity"] = severity.ToUpperInvariant(),
            ["message"] = message,
            ["service"] = GatewayTelemetry.ServiceName,
            ["logging.googleapis.com/trace"] = string.IsNullOrEmpty(traceId)
                ? string.Empty
                : $"projects/{_gcpProjectId}/traces/{traceId}",
            ["logging.googleapis.com/spanId"] = spanId,
            ["logging.googleapis.com/trace_sampled"] = activity?.Recorded ?? false
        };

        if (fields is not null)
        {
            foreach (var kv in fields)
            {
                payload[kv.Key] = kv.Value;
            }
        }

        var json = JsonSerializer.Serialize(payload);
        _sink(json);
        return json;
    }
}
