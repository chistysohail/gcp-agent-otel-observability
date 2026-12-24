using System.Diagnostics;
using System.Net.Http.Json;
using System.Text.Json;
using OpenTelemetry.Exporter;
using OpenTelemetry.Metrics;
using OpenTelemetry.Resources;
using OpenTelemetry.Trace;
using ScadaGateway.Models;
using ScadaGateway.Telemetry;

var builder = WebApplication.CreateBuilder(args);

var gcpProjectId = Environment.GetEnvironmentVariable("GCP_PROJECT_ID")
    ?? builder.Configuration["Gateway:GcpProjectId"]
    ?? "project-05778878-b8ca-4804-b1f";

var pythonAgentUrl = Environment.GetEnvironmentVariable("PYTHON_AGENT_URL")
    ?? builder.Configuration["Gateway:PythonAgentUrl"]
    ?? "http://127.0.0.1:8001";

var sloTargetMs = double.TryParse(
    Environment.GetEnvironmentVariable("GATEWAY_SLO_TARGET_MS")
        ?? Environment.GetEnvironmentVariable("SLO_P95_TARGET_MS")
        ?? builder.Configuration["Gateway:SloTargetMs"],
    out var parsedSlo)
    ? parsedSlo
    : 4000.0;

var otlpBaseEndpoint = Environment.GetEnvironmentVariable("OTEL_EXPORTER_OTLP_ENDPOINT")
    ?? "http://127.0.0.1:4318";

var enableOtlpExport = !string.Equals(
    Environment.GetEnvironmentVariable("OTEL_ENABLE_OTLP_EXPORT"),
    "false",
    StringComparison.OrdinalIgnoreCase);

var enableConsoleExport = string.Equals(
    Environment.GetEnvironmentVariable("OTEL_ENABLE_CONSOLE_EXPORT"),
    "true",
    StringComparison.OrdinalIgnoreCase);

builder.Services.AddSingleton<IGcpStructuredLogger>(_ => new GcpStructuredJsonLogger(gcpProjectId));

builder.Services.AddHttpClient("PythonAgentClient", client =>
{
    var normalized = pythonAgentUrl.EndsWith("/agent/triage", StringComparison.OrdinalIgnoreCase)
        ? pythonAgentUrl[..^"/agent/triage".Length]
        : pythonAgentUrl.TrimEnd('/');
    client.BaseAddress = new Uri(normalized);
    client.Timeout = TimeSpan.FromSeconds(30);
});

builder.Services.AddOpenTelemetry()
    .ConfigureResource(resource => resource
        .AddService(
            serviceName: GatewayTelemetry.ServiceName,
            serviceVersion: GatewayTelemetry.ServiceVersion)
        .AddAttributes(new KeyValuePair<string, object>[]
        {
            new("cloud.provider", "gcp"),
            new("cloud.account.id", gcpProjectId),
            new("ot.write_policy", GatewayTelemetry.OtWritePolicy)
        }))
    .WithTracing(tracing =>
    {
        tracing
            .AddSource(GatewayTelemetry.ActivitySourceName)
            .AddAspNetCoreInstrumentation(opts =>
            {
                opts.RecordException = true;
            })
            .AddHttpClientInstrumentation(opts =>
            {
                opts.RecordException = true;
            });

        if (enableOtlpExport)
        {
            tracing.AddOtlpExporter(otlp =>
            {
                otlp.Protocol = OtlpExportProtocol.HttpProtobuf;
                otlp.Endpoint = new Uri($"{otlpBaseEndpoint.TrimEnd('/')}/v1/traces");
            });
        }

        if (enableConsoleExport)
        {
            tracing.AddConsoleExporter();
        }
    })
    .WithMetrics(metrics =>
    {
        metrics
            .AddMeter(GatewayTelemetry.MeterName)
            .AddAspNetCoreInstrumentation()
            .AddHttpClientInstrumentation();

        if (enableOtlpExport)
        {
            metrics.AddOtlpExporter(otlp =>
            {
                otlp.Protocol = OtlpExportProtocol.HttpProtobuf;
                otlp.Endpoint = new Uri($"{otlpBaseEndpoint.TrimEnd('/')}/v1/metrics");
            });
        }

        if (enableConsoleExport)
        {
            metrics.AddConsoleExporter();
        }
    });

var app = builder.Build();

app.MapGet("/health", () => Results.Ok(new
{
    status = "healthy",
    service = GatewayTelemetry.ServiceName,
    runtime = System.Runtime.InteropServices.RuntimeInformation.FrameworkDescription,
    ot_write_policy = GatewayTelemetry.OtWritePolicy,
    gcp_project_id = gcpProjectId
}));

app.MapPost("/api/v1/alarms/triage", async (
    AlarmTriageRequest request,
    IHttpClientFactory httpClientFactory,
    IGcpStructuredLogger gcpLogger,
    CancellationToken cancellationToken) =>
{
    var validationErrors = new List<string>();
    if (string.IsNullOrWhiteSpace(request.AssetId)) validationErrors.Add("asset_id is required");
    if (string.IsNullOrWhiteSpace(request.PlantId)) validationErrors.Add("plant_id is required");
    if (string.IsNullOrWhiteSpace(request.Severity)) validationErrors.Add("severity is required");
    if (string.IsNullOrWhiteSpace(request.AlarmMessage)) validationErrors.Add("alarm_message is required");

    if (validationErrors.Count > 0)
    {
        return Results.BadRequest(new
        {
            error = "Invalid SCADA alarm payload",
            details = validationErrors
        });
    }

    var normalizedSeverity = request.Severity.Trim().ToUpperInvariant();
    var sw = Stopwatch.StartNew();

    using var activity = GatewayTelemetry.ActivitySource.StartActivity(
        "scada.gateway.ingest",
        ActivityKind.Internal);

    activity?.SetTag("scada.asset_id", request.AssetId);
    activity?.SetTag("scada.plant_id", request.PlantId);
    activity?.SetTag("scada.alarm_severity", normalizedSeverity);
    activity?.SetTag("ot.write_policy", GatewayTelemetry.OtWritePolicy);
    activity?.SetTag("scada.telemetry.reading_count", request.TelemetryReadings.Count);
    if (request.MaxCostUsd.HasValue)
    {
        activity?.SetTag("finops.budget_cap_usd", request.MaxCostUsd.Value);
    }

    var traceId = activity?.TraceId.ToString() ?? Activity.Current?.TraceId.ToString() ?? string.Empty;
    var spanId = activity?.SpanId.ToString() ?? Activity.Current?.SpanId.ToString() ?? string.Empty;

    var metricTags = new TagList
    {
        { "scada.plant_id", request.PlantId },
        { "scada.alarm_severity", normalizedSeverity },
        { "ot.write_policy", GatewayTelemetry.OtWritePolicy }
    };
    GatewayTelemetry.AlarmsReceived.Add(1, metricTags);

    gcpLogger.Log(
        severity: "INFO",
        message: $"Ingested SCADA alarm for asset {request.AssetId} at {request.PlantId}; forwarding to Python AI agent",
        activity: activity ?? Activity.Current,
        fields: new Dictionary<string, object?>
        {
            ["scada.asset_id"] = request.AssetId,
            ["scada.plant_id"] = request.PlantId,
            ["scada.alarm_severity"] = normalizedSeverity,
            ["ot.write_policy"] = GatewayTelemetry.OtWritePolicy
        });

    var client = httpClientFactory.CreateClient("PythonAgentClient");

    HttpResponseMessage agentResponse;
    try
    {
        agentResponse = await client.PostAsJsonAsync(
            "/agent/triage",
            request with { Severity = normalizedSeverity },
            cancellationToken);
    }
    catch (Exception ex)
    {
        sw.Stop();
        activity?.SetStatus(ActivityStatusCode.Error, ex.Message);
        GatewayTelemetry.GatewayDurationMs.Record(sw.Elapsed.TotalMilliseconds, metricTags);
        gcpLogger.Log(
            severity: "ERROR",
            message: $"Failed to reach Python AI agent: {ex.Message}",
            activity: activity ?? Activity.Current,
            fields: new Dictionary<string, object?>
            {
                ["scada.asset_id"] = request.AssetId,
                ["gateway_duration_ms"] = Math.Round(sw.Elapsed.TotalMilliseconds, 2)
            });

        return Results.Json(
            new
            {
                error = "Downstream Python AI agent unavailable",
                trace_id = traceId,
                detail = ex.Message
            },
            statusCode: StatusCodes.Status502BadGateway);
    }

    var rawAgentBody = await agentResponse.Content.ReadAsStringAsync(cancellationToken);
    sw.Stop();

    var durationMs = Math.Round(sw.Elapsed.TotalMilliseconds, 2);
    var withinSlo = durationMs <= sloTargetMs;

    GatewayTelemetry.GatewayDurationMs.Record(durationMs, metricTags);
    if (!withinSlo)
    {
        GatewayTelemetry.GatewaySloViolations.Add(1, metricTags);
    }

    activity?.SetTag("scada.gateway.duration_ms", durationMs);
    activity?.SetTag("slo.target_ms", sloTargetMs);
    activity?.SetTag("slo.within_target", withinSlo);

    if (!agentResponse.IsSuccessStatusCode)
    {
        activity?.SetStatus(ActivityStatusCode.Error, $"Python agent returned {(int)agentResponse.StatusCode}");
        return Results.Json(
            new
            {
                error = "Python AI agent returned error",
                status_code = (int)agentResponse.StatusCode,
                trace_id = traceId,
                agent_body = rawAgentBody
            },
            statusCode: StatusCodes.Status502BadGateway);
    }

    using var doc = JsonDocument.Parse(rawAgentBody);
    var agentTriage = doc.RootElement.Clone();

    var budgetBreached = false;
    if (agentTriage.TryGetProperty("finops", out var finopsElem) &&
        finopsElem.TryGetProperty("budget_breached", out var breachedElem) &&
        breachedElem.ValueKind == JsonValueKind.True)
    {
        budgetBreached = true;
    }
    activity?.SetTag("finops.budget_breached", budgetBreached);

    gcpLogger.Log(
        severity: (withinSlo && !budgetBreached) ? "INFO" : "WARNING",
        message: $"Completed SCADA alarm triage for asset {request.AssetId} in {durationMs}ms (within_slo={withinSlo}, budget_breached={budgetBreached})",
        activity: activity ?? Activity.Current,
        fields: new Dictionary<string, object?>
        {
            ["scada.asset_id"] = request.AssetId,
            ["scada.plant_id"] = request.PlantId,
            ["gateway_duration_ms"] = durationMs,
            ["slo.within_target"] = withinSlo,
            ["finops.budget_breached"] = budgetBreached
        });

    var combined = new GatewayTriageResponse
    {
        TraceId = traceId,
        GatewaySpanId = spanId,
        AssetId = request.AssetId,
        PlantId = request.PlantId,
        Severity = normalizedSeverity,
        OtWritePolicy = GatewayTelemetry.OtWritePolicy,
        GatewayDurationMs = durationMs,
        GatewaySloTargetMs = sloTargetMs,
        GatewayWithinSlo = withinSlo,
        AgentTriage = agentTriage
    };

    return Results.Ok(combined);
});

app.Run();

public partial class Program;
