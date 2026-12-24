using System.Collections.Concurrent;
using System.Diagnostics;
using System.Diagnostics.Metrics;
using System.Net;
using System.Net.Http.Json;
using System.Net.Sockets;
using System.Text.Json;
using Microsoft.AspNetCore.Builder;
using Microsoft.AspNetCore.Hosting;
using Microsoft.AspNetCore.Hosting.Server;
using Microsoft.AspNetCore.Hosting.Server.Features;
using Microsoft.AspNetCore.Http;
using Microsoft.AspNetCore.Mvc.Testing;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.Extensions.DependencyInjection.Extensions;
using Microsoft.Extensions.Logging;
using ScadaGateway.Models;
using ScadaGateway.Telemetry;
using Xunit;

namespace ScadaGateway.Tests;

internal sealed class StubPythonAgentServer : IAsyncDisposable
{
    private readonly WebApplication _app;
    public string BaseUrl { get; }
    public string? CapturedTraceParent { get; private set; }
    public string? CapturedBody { get; private set; }

    private StubPythonAgentServer(WebApplication app, string baseUrl)
    {
        _app = app;
        BaseUrl = baseUrl;
    }

    public static async Task<StubPythonAgentServer> StartAsync(
        Func<HttpContext, Task<IResult>>? customHandler = null)
    {
        var builder = WebApplication.CreateSlimBuilder();
        builder.Logging.ClearProviders();
        builder.WebHost.UseUrls("http://127.0.0.1:0");
        var app = builder.Build();

        StubPythonAgentServer? holder = null;

        app.MapPost("/agent/triage", async (HttpContext ctx) =>
        {
            var traceparent = ctx.Request.Headers["traceparent"].FirstOrDefault();
            using var reader = new StreamReader(ctx.Request.Body);
            var body = await reader.ReadToEndAsync();

            if (holder is not null)
            {
                holder.CapturedTraceParent = traceparent;
                holder.CapturedBody = body;
            }

            if (customHandler is not null)
            {
                return await customHandler(ctx);
            }

            var incomingTraceId = traceparent is not null && traceparent.Split('-').Length >= 2
                ? traceparent.Split('-')[1]
                : string.Empty;

            return Results.Ok(new
            {
                trace_id = incomingTraceId,
                span_id = "1122334455667788",
                conversation_id = "conv-test-001",
                asset_id = "PUMP-04",
                plant_id = "PLANT-WEST-01",
                severity = "CRITICAL",
                ot_write_policy = "read_only",
                agent_mode = "mock",
                model = "gemini-3.5-flash-lite",
                triage_priority = "P1-IMMEDIATE",
                root_cause_hypothesis = "Cavitation / bearing overheating detected",
                recommended_actions = new[] { "Verify suction pressure", "Follow LOTO-PUMP-04-REV3 before inspection" },
                loto_sop_id = "LOTO-PUMP-04-REV3",
                requires_human_approval = true,
                finops = new
                {
                    budget_breached = false
                }
            });
        });

        await app.StartAsync();
        var addresses = app.Services.GetRequiredService<IServer>().Features.Get<IServerAddressesFeature>();
        var url = addresses!.Addresses.First();
        holder = new StubPythonAgentServer(app, url);
        return holder;
    }

    public async ValueTask DisposeAsync()
    {
        await _app.StopAsync();
        await _app.DisposeAsync();
    }
}

public sealed class GatewayIntegrationTests
{
    private static int GetUnusedPort()
    {
        using var listener = new TcpListener(IPAddress.Loopback, 0);
        listener.Start();
        var port = ((IPEndPoint)listener.LocalEndpoint).Port;
        listener.Stop();
        return port;
    }

    private static WebApplicationFactory<Program> CreateFactory(
        string pythonAgentBaseUrl,
        ConcurrentQueue<string> logQueue,
        int upstreamTimeoutMs = 4000,
        int cbFailureThreshold = 3,
        int cbOpenSeconds = 30)
    {
        Environment.SetEnvironmentVariable("OTEL_ENABLE_OTLP_EXPORT", "false");
        Environment.SetEnvironmentVariable("OTEL_ENABLE_CONSOLE_EXPORT", "false");
        Environment.SetEnvironmentVariable("GCP_PROJECT_ID", "project-05778878-b8ca-4804-b1f");
        Environment.SetEnvironmentVariable("PYTHON_AGENT_URL", pythonAgentBaseUrl);
        Environment.SetEnvironmentVariable("PYTHON_AGENT_TIMEOUT_MS", upstreamTimeoutMs.ToString());
        Environment.SetEnvironmentVariable("GATEWAY_CB_FAILURE_THRESHOLD", cbFailureThreshold.ToString());
        Environment.SetEnvironmentVariable("GATEWAY_CB_OPEN_SECONDS", cbOpenSeconds.ToString());

        return new WebApplicationFactory<Program>().WithWebHostBuilder(builder =>
        {
            builder.UseEnvironment("Testing");
            builder.ConfigureServices(services =>
            {
                services.RemoveAll<IGcpStructuredLogger>();
                services.AddSingleton<IGcpStructuredLogger>(
                    _ => new GcpStructuredJsonLogger("project-05778878-b8ca-4804-b1f", msg => logQueue.Enqueue(msg)));
            });
        });
    }

    [Fact]
    public async Task HealthEndpoint_ReturnsHealthyAndReadOnlyPolicy()
    {
        await using var stubAgent = await StubPythonAgentServer.StartAsync();
        var logs = new ConcurrentQueue<string>();
        await using var factory = CreateFactory(stubAgent.BaseUrl, logs);
        using var client = factory.CreateClient();

        var response = await client.GetAsync("/health");
        Assert.Equal(HttpStatusCode.OK, response.StatusCode);

        var body = await response.Content.ReadFromJsonAsync<JsonElement>();
        Assert.Equal("healthy", body.GetProperty("status").GetString());
        Assert.Equal("dotnet-scada-gateway", body.GetProperty("service").GetString());
        Assert.Equal("read_only", body.GetProperty("ot_write_policy").GetString());
        Assert.Equal(4000, body.GetProperty("upstream_timeout_ms").GetInt32());
        Assert.Equal("closed", body.GetProperty("circuit_breaker_state").GetString());
    }

    [Fact]
    public async Task TriageEndpoint_InvalidPayload_ReturnsBadRequest()
    {
        await using var stubAgent = await StubPythonAgentServer.StartAsync();
        var logs = new ConcurrentQueue<string>();
        await using var factory = CreateFactory(stubAgent.BaseUrl, logs);
        using var client = factory.CreateClient();

        var invalidPayload = new AlarmTriageRequest
        {
            AssetId = "",
            PlantId = "PLANT-WEST-01",
            Severity = "HIGH",
            AlarmMessage = ""
        };

        var response = await client.PostAsJsonAsync("/api/v1/alarms/triage", invalidPayload);
        Assert.Equal(HttpStatusCode.BadRequest, response.StatusCode);
    }

    [Fact]
    public async Task TriageEndpoint_PropagatesW3CTraceparent_CreatesCustomSpan_RecordsMetricsAndGcpLogs()
    {
        await using var stubAgent = await StubPythonAgentServer.StartAsync();
        var logs = new ConcurrentQueue<string>();

        var capturedActivities = new ConcurrentBag<Activity>();
        using var activityListener = new ActivityListener
        {
            ShouldListenTo = source => source.Name == GatewayTelemetry.ActivitySourceName,
            Sample = (ref ActivityCreationOptions<ActivityContext> _) => ActivitySamplingResult.AllDataAndRecorded,
            ActivityStopped = activity => capturedActivities.Add(activity)
        };
        ActivitySource.AddActivityListener(activityListener);

        long alarmsCount = 0;
        var durationsRecorded = new ConcurrentBag<double>();
        using var meterListener = new MeterListener();
        meterListener.InstrumentPublished = (instrument, listener) =>
        {
            if (instrument.Meter.Name == GatewayTelemetry.MeterName)
            {
                listener.EnableMeasurementEvents(instrument);
            }
        };
        meterListener.SetMeasurementEventCallback<long>((instrument, measurement, _, _) =>
        {
            if (instrument.Name == "scada.alarms.received")
            {
                Interlocked.Add(ref alarmsCount, measurement);
            }
        });
        meterListener.SetMeasurementEventCallback<double>((instrument, measurement, _, _) =>
        {
            if (instrument.Name == "scada.gateway.duration_ms")
            {
                durationsRecorded.Add(measurement);
            }
        });
        meterListener.Start();

        await using var factory = CreateFactory(stubAgent.BaseUrl, logs);
        using var client = factory.CreateClient();

        var payload = new AlarmTriageRequest
        {
            AssetId = "PUMP-04",
            PlantId = "PLANT-WEST-01",
            Severity = "critical",
            TelemetryReadings = new Dictionary<string, double>
            {
                ["bearing_temp_c"] = 98.4,
                ["vibration_mm_s"] = 11.2,
                ["suction_pressure_bar"] = 0.8
            },
            AlarmMessage = "Bearing temperature HI-HI alarm on PUMP-04"
        };

        var response = await client.PostAsJsonAsync("/api/v1/alarms/triage", payload);
        Assert.Equal(HttpStatusCode.OK, response.StatusCode);

        var result = await response.Content.ReadFromJsonAsync<GatewayTriageResponse>();
        Assert.NotNull(result);
        Assert.Equal(32, result!.TraceId.Length);
        Assert.Equal(16, result.GatewaySpanId.Length);
        Assert.Equal("ai_triage", result.TriageMode);
        Assert.Equal("available", result.AiStatus);
        Assert.Equal("read_only", result.OtWritePolicy);
        Assert.Equal("CRITICAL", result.Severity);
        Assert.NotNull(result.AgentTriage);

        // Verify W3C traceparent was automatically propagated by .NET HttpClient with matching trace_id
        Assert.False(string.IsNullOrWhiteSpace(stubAgent.CapturedTraceParent));
        var parts = stubAgent.CapturedTraceParent!.Split('-');
        Assert.Equal(4, parts.Length);
        Assert.Equal("00", parts[0]);
        Assert.Equal(result.TraceId, parts[1]);
        Assert.Equal(result.TraceId, result.AgentTriage!.Value.GetProperty("trace_id").GetString());

        // Verify custom ActivitySource("Scada.Gateway") span and required attributes
        var ingestSpan = Assert.Single(capturedActivities, a => a.DisplayName == "scada.gateway.ingest" && a.TraceId.ToString() == result.TraceId);
        Assert.Equal("PUMP-04", ingestSpan.GetTagItem("scada.asset_id"));
        Assert.Equal("PLANT-WEST-01", ingestSpan.GetTagItem("scada.plant_id"));
        Assert.Equal("CRITICAL", ingestSpan.GetTagItem("scada.alarm_severity"));
        Assert.Equal("read_only", ingestSpan.GetTagItem("ot.write_policy"));
        Assert.Equal("ai_triage", ingestSpan.GetTagItem("triage.mode"));
        Assert.Equal(false, ingestSpan.GetTagItem("finops.budget_breached"));

        // Verify Meter metrics were recorded
        Assert.True(alarmsCount >= 1);
        Assert.NotEmpty(durationsRecorded);

        // Verify GCP-compatible structured JSON logs contain logging.googleapis.com/trace & spanId
        Assert.NotEmpty(logs);
        Assert.True(logs.TryDequeue(out var firstLogLine));
        using var logDoc = JsonDocument.Parse(firstLogLine!);
        var root = logDoc.RootElement;
        Assert.Equal(
            $"projects/project-05778878-b8ca-4804-b1f/traces/{result.TraceId}",
            root.GetProperty("logging.googleapis.com/trace").GetString());
        Assert.Equal(result.GatewaySpanId, root.GetProperty("logging.googleapis.com/spanId").GetString());
    }

    [Fact]
    public async Task TriageEndpoint_WhenPythonUpstreamDown_ReturnsHttp200DeterministicFallbackWithLotoIdsAndPreservesTraceId()
    {
        var closedPort = GetUnusedPort();
        var logs = new ConcurrentQueue<string>();

        var capturedActivities = new ConcurrentBag<Activity>();
        using var activityListener = new ActivityListener
        {
            ShouldListenTo = source => source.Name == GatewayTelemetry.ActivitySourceName,
            Sample = (ref ActivityCreationOptions<ActivityContext> _) => ActivitySamplingResult.AllDataAndRecorded,
            ActivityStopped = activity => capturedActivities.Add(activity)
        };
        ActivitySource.AddActivityListener(activityListener);

        long fallbackCount = 0;
        using var meterListener = new MeterListener();
        meterListener.InstrumentPublished = (instrument, listener) =>
        {
            if (instrument.Meter.Name == GatewayTelemetry.MeterName)
            {
                listener.EnableMeasurementEvents(instrument);
            }
        };
        meterListener.SetMeasurementEventCallback<long>((instrument, measurement, _, _) =>
        {
            if (instrument.Name == "scada.gateway.fallback_total")
            {
                Interlocked.Add(ref fallbackCount, measurement);
            }
        });
        meterListener.Start();

        await using var factory = CreateFactory(
            pythonAgentBaseUrl: $"http://127.0.0.1:{closedPort}",
            logQueue: logs,
            upstreamTimeoutMs: 4000,
            cbFailureThreshold: 5);
        using var client = factory.CreateClient();

        // 1) PUMP-01 outage fallback with exact OSHA 1910.147 LOTO IDs and shared W3C traceparent
        const string expectedTraceId = "0123456789abcdef0123456789abcdef";
        var pumpPayload = new AlarmTriageRequest
        {
            AssetId = "PUMP-01",
            PlantId = "PLANT-WEST-01",
            Severity = "CRITICAL",
            TelemetryReadings = new Dictionary<string, double>
            {
                ["bearing_temp_c"] = 95.2,
                ["vibration_mm_s"] = 10.6,
                ["suction_pressure_bar"] = 0.9
            },
            AlarmMessage = "Bearing temperature HI-HI alarm on PUMP-01 during AI outage"
        };

        using var pumpReq = new HttpRequestMessage(HttpMethod.Post, "/api/v1/alarms/triage")
        {
            Content = JsonContent.Create(pumpPayload)
        };
        pumpReq.Headers.Add("traceparent", $"00-{expectedTraceId}-1111222233334444-01");

        var pumpResp = await client.SendAsync(pumpReq);
        Assert.Equal(HttpStatusCode.OK, pumpResp.StatusCode);

        var pumpResult = await pumpResp.Content.ReadFromJsonAsync<GatewayTriageResponse>();
        Assert.NotNull(pumpResult);
        Assert.Equal(expectedTraceId, pumpResult!.TraceId);
        Assert.Equal("deterministic_fallback", pumpResult.TriageMode);
        Assert.Equal("degraded_unavailable", pumpResult.AiStatus);
        Assert.Equal("read_only", pumpResult.OtWritePolicy);
        Assert.Null(pumpResult.AgentTriage);
        Assert.Equal(95.2, pumpResult.TelemetryReadings["bearing_temp_c"]);
        Assert.Equal(10.6, pumpResult.TelemetryReadings["vibration_mm_s"]);
        Assert.Equal(0.9, pumpResult.TelemetryReadings["suction_pressure_bar"]);

        Assert.NotNull(pumpResult.DeterministicLotoFallback);
        Assert.Equal("OSHA 1910.147", pumpResult.DeterministicLotoFallback!.LotoStandard);
        Assert.True(pumpResult.DeterministicLotoFallback.RequiresHumanApproval);
        Assert.Contains("MCC-BAY-A-BKR-01", pumpResult.DeterministicLotoFallback.IsolationDeviceIds);
        Assert.Contains("MOV-CW-101A", pumpResult.DeterministicLotoFallback.IsolationDeviceIds);
        Assert.Contains("MOV-CW-102A", pumpResult.DeterministicLotoFallback.IsolationDeviceIds);

        // Verify scada.gateway.ingest span kept OK status, set triage.mode=deterministic_fallback, and recorded ai.fallback.activated event
        var pumpSpan = Assert.Single(capturedActivities, a => a.DisplayName == "scada.gateway.ingest" && a.TraceId.ToString() == expectedTraceId);
        Assert.Equal(ActivityStatusCode.Ok, pumpSpan.Status);
        Assert.Equal("deterministic_fallback", pumpSpan.GetTagItem("triage.mode"));
        Assert.Equal("degraded_unavailable", pumpSpan.GetTagItem("ai.status"));
        Assert.Contains(pumpSpan.Events, e => e.Name == "ai.fallback.activated");

        // 2) COMPRESSOR-03 outage fallback with exact OSHA 1910.147 LOTO IDs
        var compPayload = new AlarmTriageRequest
        {
            AssetId = "COMPRESSOR-03",
            PlantId = "PLANT-NORTH-02",
            Severity = "HIGH",
            TelemetryReadings = new Dictionary<string, double>
            {
                ["discharge_temp_c"] = 126.4,
                ["discharge_pressure_bar"] = 11.2
            },
            AlarmMessage = "Discharge overpressure alarm on COMPRESSOR-03 during AI outage"
        };
        var compResp = await client.PostAsJsonAsync("/api/v1/alarms/triage", compPayload);
        Assert.Equal(HttpStatusCode.OK, compResp.StatusCode);

        var compResult = await compResp.Content.ReadFromJsonAsync<GatewayTriageResponse>();
        Assert.NotNull(compResult);
        Assert.Equal(32, compResult!.TraceId.Length);
        Assert.Equal("deterministic_fallback", compResult.TriageMode);
        Assert.Equal("degraded_unavailable", compResult.AiStatus);
        Assert.Equal("read_only", compResult.OtWritePolicy);
        Assert.NotNull(compResult.DeterministicLotoFallback);
        Assert.Contains("MCC-BAY-C-BKR-03", compResult.DeterministicLotoFallback!.IsolationDeviceIds);
        Assert.Contains("MOV-IA-301", compResult.DeterministicLotoFallback.IsolationDeviceIds);
        Assert.Contains("PSV-301", compResult.DeterministicLotoFallback.IsolationDeviceIds);

        // Verify scada.gateway.fallback_total counter incremented for both outage requests
        Assert.True(fallbackCount >= 2);
    }

    [Fact]
    public async Task TriageEndpoint_WhenPythonReturns5xxOrTimesOut_TriggersFallbackAndOpensCircuitBreaker()
    {
        var callCount = 0;
        await using var failingStub = await StubPythonAgentServer.StartAsync(async ctx =>
        {
            var attempt = Interlocked.Increment(ref callCount);
            if (attempt == 1)
            {
                return Results.StatusCode(StatusCodes.Status503ServiceUnavailable);
            }

            // Second call exceeds configured 200ms timeout
            await Task.Delay(TimeSpan.FromSeconds(2), ctx.RequestAborted);
            return Results.Ok();
        });

        var logs = new ConcurrentQueue<string>();
        await using var factory = CreateFactory(
            pythonAgentBaseUrl: failingStub.BaseUrl,
            logQueue: logs,
            upstreamTimeoutMs: 200,
            cbFailureThreshold: 2,
            cbOpenSeconds: 30);
        using var client = factory.CreateClient();

        var payload = new AlarmTriageRequest
        {
            AssetId = "PUMP-01",
            PlantId = "PLANT-WEST-01",
            Severity = "CRITICAL",
            TelemetryReadings = new Dictionary<string, double> { ["bearing_temp_c"] = 96.0 },
            AlarmMessage = "HI-HI bearing temp on PUMP-01"
        };

        // Call 1: upstream HTTP 503 -> HTTP 200 deterministic fallback
        var resp1 = await client.PostAsJsonAsync("/api/v1/alarms/triage", payload);
        Assert.Equal(HttpStatusCode.OK, resp1.StatusCode);
        var body1 = await resp1.Content.ReadFromJsonAsync<GatewayTriageResponse>();
        Assert.Equal("deterministic_fallback", body1!.TriageMode);
        Assert.Equal("closed", body1.CircuitBreakerState);

        // Call 2: upstream timeout (200ms) -> HTTP 200 deterministic fallback, threshold=2 opens breaker
        var resp2 = await client.PostAsJsonAsync("/api/v1/alarms/triage", payload);
        Assert.Equal(HttpStatusCode.OK, resp2.StatusCode);
        var body2 = await resp2.Content.ReadFromJsonAsync<GatewayTriageResponse>();
        Assert.Equal("deterministic_fallback", body2!.TriageMode);
        Assert.Equal("open", body2.CircuitBreakerState);

        // Call 3: circuit breaker is open -> fast-fail to deterministic fallback without calling upstream
        var callsBeforeThird = callCount;
        var resp3 = await client.PostAsJsonAsync("/api/v1/alarms/triage", payload);
        Assert.Equal(HttpStatusCode.OK, resp3.StatusCode);
        var body3 = await resp3.Content.ReadFromJsonAsync<GatewayTriageResponse>();
        Assert.Equal("deterministic_fallback", body3!.TriageMode);
        Assert.Equal("open", body3.CircuitBreakerState);
        Assert.Equal("circuit_breaker_open", body3.DeterministicLotoFallback!.FallbackReason);
        Assert.Equal(callsBeforeThird, callCount);
    }
}
