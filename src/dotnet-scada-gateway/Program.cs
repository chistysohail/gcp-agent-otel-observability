using System.Diagnostics;
using System.Net.Http.Json;
using System.Text.Json;
using OpenTelemetry.Exporter;
using OpenTelemetry.Metrics;
using OpenTelemetry.Resources;
using OpenTelemetry.Trace;
using ScadaGateway.Models;
using ScadaGateway.Resilience;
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

var upstreamTimeoutMs = int.TryParse(
    Environment.GetEnvironmentVariable("PYTHON_AGENT_TIMEOUT_MS")
        ?? Environment.GetEnvironmentVariable("GATEWAY_UPSTREAM_TIMEOUT_MS")
        ?? builder.Configuration["Gateway:UpstreamTimeoutMs"],
    out var parsedTimeout) && parsedTimeout > 0
    ? parsedTimeout
    : 4000;

var cbFailureThreshold = int.TryParse(
    Environment.GetEnvironmentVariable("GATEWAY_CB_FAILURE_THRESHOLD")
        ?? builder.Configuration["Gateway:CircuitBreakerFailureThreshold"],
    out var parsedCbThreshold) && parsedCbThreshold > 0
    ? parsedCbThreshold
    : 3;

var cbOpenSeconds = int.TryParse(
    Environment.GetEnvironmentVariable("GATEWAY_CB_OPEN_SECONDS")
        ?? builder.Configuration["Gateway:CircuitBreakerOpenSeconds"],
    out var parsedCbOpen) && parsedCbOpen > 0
    ? parsedCbOpen
    : 30;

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
builder.Services.AddSingleton(_ => new AgentCircuitBreaker(
    failureThreshold: cbFailureThreshold,
    openDuration: TimeSpan.FromSeconds(cbOpenSeconds)));

builder.Services.AddHttpClient("PythonAgentClient", client =>
{
    var normalized = pythonAgentUrl.EndsWith("/agent/triage", StringComparison.OrdinalIgnoreCase)
        ? pythonAgentUrl[..^"/agent/triage".Length]
        : pythonAgentUrl.TrimEnd('/');
    client.BaseAddress = new Uri(normalized);
    client.Timeout = TimeSpan.FromMilliseconds(upstreamTimeoutMs);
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

app.MapGet("/health", (AgentCircuitBreaker circuitBreaker) => Results.Ok(new
{
    status = "healthy",
    service = GatewayTelemetry.ServiceName,
    runtime = System.Runtime.InteropServices.RuntimeInformation.FrameworkDescription,
    ot_write_policy = GatewayTelemetry.OtWritePolicy,
    gcp_project_id = gcpProjectId,
    upstream_timeout_ms = upstreamTimeoutMs,
    circuit_breaker_state = circuitBreaker.CurrentStateName
}));

app.MapPost("/api/v1/alarms/triage", async (
    AlarmTriageRequest request,
    IHttpClientFactory httpClientFactory,
    AgentCircuitBreaker circuitBreaker,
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
    activity?.SetTag("gateway.upstream_timeout_ms", upstreamTimeoutMs);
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

    IResult ReturnDeterministicFallback(string fallbackReason, string breakerState)
    {
        if (sw.IsRunning) sw.Stop();
        var fallbackDurationMs = Math.Round(sw.Elapsed.TotalMilliseconds, 2);
        var fallbackWithinSlo = fallbackDurationMs <= sloTargetMs;

        var checklist = DeterministicFallbackEngine.BuildChecklist(
            request,
            normalizedSeverity,
            fallbackReason);

        GatewayTelemetry.GatewayDurationMs.Record(fallbackDurationMs, metricTags);
        if (!fallbackWithinSlo)
        {
            GatewayTelemetry.GatewaySloViolations.Add(1, metricTags);
        }

        var fallbackTags = new TagList
        {
            { "scada.plant_id", request.PlantId },
            { "scada.asset_id", request.AssetId.Trim().ToUpperInvariant() },
            { "scada.alarm_severity", normalizedSeverity },
            { "ot.write_policy", GatewayTelemetry.OtWritePolicy },
            { "triage.mode", "deterministic_fallback" }
        };
        GatewayTelemetry.FallbackActivations.Add(1, fallbackTags);

        activity?.SetTag("triage.mode", "deterministic_fallback");
        activity?.SetTag("ai.status", "degraded_unavailable");
        activity?.SetTag("circuit_breaker.state", breakerState);
        activity?.SetTag("scada.loto.sop_id", checklist.LotoSopId);
        activity?.SetTag("scada.gateway.duration_ms", fallbackDurationMs);
        activity?.SetTag("slo.target_ms", sloTargetMs);
        activity?.SetTag("slo.within_target", fallbackWithinSlo);

        activity?.AddEvent(new ActivityEvent(
            "ai.fallback.activated",
            tags: new ActivityTagsCollection
            {
                { "triage.mode", "deterministic_fallback" },
                { "ai.status", "degraded_unavailable" },
                { "fallback.reason", fallbackReason },
                { "circuit_breaker.state", breakerState },
                { "loto.standard", DeterministicFallbackEngine.LotoStandard },
                { "loto.sop_id", checklist.LotoSopId }
            }));

        // Gateway served a safe deterministic OSHA 1910.147 response; downstream HTTP span records the outage error.
        activity?.SetStatus(ActivityStatusCode.Ok, "Deterministic OSHA 1910.147 fallback served");

        gcpLogger.Log(
            severity: "WARNING",
            message: $"AI triage unavailable ({fallbackReason}); activated deterministic OSHA 1910.147 fallback for {request.AssetId} in {fallbackDurationMs}ms",
            activity: activity ?? Activity.Current,
            fields: new Dictionary<string, object?>
            {
                ["scada.asset_id"] = request.AssetId,
                ["scada.plant_id"] = request.PlantId,
                ["triage.mode"] = "deterministic_fallback",
                ["ai.status"] = "degraded_unavailable",
                ["circuit_breaker.state"] = breakerState,
                ["loto.sop_id"] = checklist.LotoSopId,
                ["gateway_duration_ms"] = fallbackDurationMs
            });

        var fallbackResponse = new GatewayTriageResponse
        {
            TraceId = traceId,
            GatewaySpanId = spanId,
            AssetId = request.AssetId,
            PlantId = request.PlantId,
            Severity = normalizedSeverity,
            TriageMode = "deterministic_fallback",
            AiStatus = "degraded_unavailable",
            OtWritePolicy = GatewayTelemetry.OtWritePolicy,
            TelemetryReadings = new Dictionary<string, double>(request.TelemetryReadings),
            CircuitBreakerState = breakerState,
            GatewayDurationMs = fallbackDurationMs,
            GatewaySloTargetMs = sloTargetMs,
            GatewayWithinSlo = fallbackWithinSlo,
            DeterministicLotoFallback = checklist,
            AgentTriage = null
        };

        return Results.Ok(fallbackResponse);
    }

    if (!circuitBreaker.TryAllowRequest(out var preCallBreakerState))
    {
        return ReturnDeterministicFallback(
            fallbackReason: "circuit_breaker_open",
            breakerState: preCallBreakerState);
    }

    var client = httpClientFactory.CreateClient("PythonAgentClient");

    HttpResponseMessage agentResponse;
    try
    {
        using var timeoutCts = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
        timeoutCts.CancelAfter(TimeSpan.FromMilliseconds(upstreamTimeoutMs));

        agentResponse = await client.PostAsJsonAsync(
            "/agent/triage",
            request with { Severity = normalizedSeverity },
            timeoutCts.Token);
    }
    catch (OperationCanceledException) when (!cancellationToken.IsCancellationRequested)
    {
        var breakerState = circuitBreaker.RecordFailure();
        return ReturnDeterministicFallback(
            fallbackReason: $"upstream_timeout_after_{upstreamTimeoutMs}ms",
            breakerState: breakerState);
    }
    catch (HttpRequestException ex)
    {
        var breakerState = circuitBreaker.RecordFailure();
        return ReturnDeterministicFallback(
            fallbackReason: $"upstream_unreachable: {ex.Message}",
            breakerState: breakerState);
    }
    catch (Exception ex) when (ex is not OperationCanceledException)
    {
        var breakerState = circuitBreaker.RecordFailure();
        return ReturnDeterministicFallback(
            fallbackReason: $"upstream_error: {ex.Message}",
            breakerState: breakerState);
    }

    var rawAgentBody = await agentResponse.Content.ReadAsStringAsync(cancellationToken);

    if ((int)agentResponse.StatusCode >= 500)
    {
        var breakerState = circuitBreaker.RecordFailure();
        return ReturnDeterministicFallback(
            fallbackReason: $"upstream_http_{(int)agentResponse.StatusCode}",
            breakerState: breakerState);
    }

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
                error = "Python AI agent rejected request",
                status_code = (int)agentResponse.StatusCode,
                trace_id = traceId,
                agent_body = rawAgentBody
            },
            statusCode: (int)agentResponse.StatusCode);
    }

    var postSuccessBreakerState = circuitBreaker.RecordSuccess();

    using var doc = JsonDocument.Parse(rawAgentBody);
    var agentTriage = doc.RootElement.Clone();

    var budgetBreached = false;
    if (agentTriage.TryGetProperty("finops", out var finopsElem) &&
        finopsElem.TryGetProperty("budget_breached", out var breachedElem) &&
        breachedElem.ValueKind == JsonValueKind.True)
    {
        budgetBreached = true;
    }

    activity?.SetTag("triage.mode", "ai_triage");
    activity?.SetTag("ai.status", "available");
    activity?.SetTag("circuit_breaker.state", postSuccessBreakerState);
    activity?.SetTag("finops.budget_breached", budgetBreached);
    activity?.SetStatus(ActivityStatusCode.Ok);

    gcpLogger.Log(
        severity: (withinSlo && !budgetBreached) ? "INFO" : "WARNING",
        message: $"Completed SCADA alarm triage for asset {request.AssetId} in {durationMs}ms (within_slo={withinSlo}, budget_breached={budgetBreached})",
        activity: activity ?? Activity.Current,
        fields: new Dictionary<string, object?>
        {
            ["scada.asset_id"] = request.AssetId,
            ["scada.plant_id"] = request.PlantId,
            ["triage.mode"] = "ai_triage",
            ["ai.status"] = "available",
            ["circuit_breaker.state"] = postSuccessBreakerState,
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
        TriageMode = "ai_triage",
        AiStatus = "available",
        OtWritePolicy = GatewayTelemetry.OtWritePolicy,
        TelemetryReadings = new Dictionary<string, double>(request.TelemetryReadings),
        CircuitBreakerState = postSuccessBreakerState,
        GatewayDurationMs = durationMs,
        GatewaySloTargetMs = sloTargetMs,
        GatewayWithinSlo = withinSlo,
        DeterministicLotoFallback = null,
        AgentTriage = agentTriage
    };

    return Results.Ok(combined);
});

app.Run();

public partial class Program;
