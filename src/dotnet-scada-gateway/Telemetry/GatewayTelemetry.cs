using System.Diagnostics;
using System.Diagnostics.Metrics;

namespace ScadaGateway.Telemetry;

public static class GatewayTelemetry
{
    public const string ServiceName = "dotnet-scada-gateway";
    public const string ServiceVersion = "1.0.0";
    public const string ActivitySourceName = "Scada.Gateway";
    public const string MeterName = "Scada.Gateway";
    public const string OtWritePolicy = "read_only";

    public static readonly ActivitySource ActivitySource = new(ActivitySourceName, ServiceVersion);
    public static readonly Meter Meter = new(MeterName, ServiceVersion);

    public static readonly Counter<long> AlarmsReceived = Meter.CreateCounter<long>(
        name: "scada.alarms.received",
        unit: "{alarm}",
        description: "Total number of SCADA alarms received by the .NET 10 gateway");

    public static readonly Histogram<double> GatewayDurationMs = Meter.CreateHistogram<double>(
        name: "scada.gateway.duration_ms",
        unit: "ms",
        description: "End-to-end processing duration of SCADA alarm triage requests in milliseconds");

    public static readonly Counter<long> GatewaySloViolations = Meter.CreateCounter<long>(
        name: "scada.gateway.slo_violations",
        unit: "{violation}",
        description: "Number of SCADA gateway requests exceeding the latency SLO");

    public static readonly Counter<long> FallbackActivations = Meter.CreateCounter<long>(
        name: "scada.gateway.fallback_total",
        unit: "{fallback}",
        description: "Total number of SCADA alarm triage requests served via deterministic OSHA 1910.147 fallback during AI outages");
}
