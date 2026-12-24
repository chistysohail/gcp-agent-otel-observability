using System.Collections.Concurrent;
using System.Diagnostics;
using System.Diagnostics.Metrics;
using System.Net;
using System.Net.Http.Json;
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

    public static async Task<StubPythonAgentServer> StartAsync()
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
    private static WebApplicationFactory<Program> CreateFactory(
        string pythonAgentBaseUrl,
        ConcurrentQueue<string> logQueue)
    {
        Environment.SetEnvironmentVariable("OTEL_ENABLE_OTLP_EXPORT", "false");
        Environment.SetEnvironmentVariable("OTEL_ENABLE_CONSOLE_EXPORT", "false");
        Environment.SetEnvironmentVariable("GCP_PROJECT_ID", "project-05778878-b8ca-4804-b1f");
        Environment.SetEnvironmentVariable("PYTHON_AGENT_URL", pythonAgentBaseUrl);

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
        Assert.Equal("read_only", result.OtWritePolicy);
        Assert.Equal("CRITICAL", result.Severity);

        // Verify W3C traceparent was automatically propagated by .NET HttpClient with matching trace_id
        Assert.False(string.IsNullOrWhiteSpace(stubAgent.CapturedTraceParent));
        var parts = stubAgent.CapturedTraceParent!.Split('-');
        Assert.Equal(4, parts.Length);
        Assert.Equal("00", parts[0]);
        Assert.Equal(result.TraceId, parts[1]);
        Assert.Equal(result.TraceId, result.AgentTriage.GetProperty("trace_id").GetString());

        // Verify custom ActivitySource("Scada.Gateway") span and required attributes
        var ingestSpan = Assert.Single(capturedActivities, a => a.DisplayName == "scada.gateway.ingest");
        Assert.Equal("PUMP-04", ingestSpan.GetTagItem("scada.asset_id"));
        Assert.Equal("PLANT-WEST-01", ingestSpan.GetTagItem("scada.plant_id"));
        Assert.Equal("CRITICAL", ingestSpan.GetTagItem("scada.alarm_severity"));
        Assert.Equal("read_only", ingestSpan.GetTagItem("ot.write_policy"));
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
}
