using System.Diagnostics;
using System.Text.Json;
using System.Text.Json.Nodes;
using Imaging.Api;
using OpenTelemetry.Resources;
using OpenTelemetry.Trace;
using StackExchange.Redis;

var app = ImagingApp.Build(args, ImagingOptions.FromEnvironment());
app.Run();

namespace Imaging.Api
{
    /// <summary>Settings for one instance. Tests build these directly; the container reads the environment.</summary>
    public sealed record ImagingOptions
    {
        public string Env { get; init; } = "local";
        public Faults Faults { get; init; } = Faults.None;
        public string DataPath { get; init; } = Path.Combine(AppContext.BaseDirectory, "data", "studies.json");
        public string? RedisUrl { get; init; }
        public string Stream { get; init; } = "imaging.events";
        public IEventPublisher? Publisher { get; init; }

        /// <summary>Debug endpoints (chaos toggle, spans, reset, raw events) exist only in local and preview.</summary>
        public bool DebugEndpoints => Env is "local" or "preview";

        public static ImagingOptions FromEnvironment()
        {
            var env = Environment.GetEnvironmentVariable("IMAGING_ENV") ?? "production";
            return new ImagingOptions
            {
                Env = env,
                Faults = Faults.FromEnvironment(env, Environment.GetEnvironmentVariable("IMAGING_FAULTS"), w => Console.Error.WriteLine(w)),
                DataPath = Environment.GetEnvironmentVariable("IMAGING_DATA") ?? Path.Combine(AppContext.BaseDirectory, "data", "studies.json"),
                RedisUrl = Environment.GetEnvironmentVariable("REDIS_URL"),
            };
        }
    }

    public static class ImagingApp
    {
        public const string ServiceName = "imaging-service";

        public static WebApplication Build(string[] args, ImagingOptions options)
        {
            var builder = WebApplication.CreateBuilder(args);
            builder.Logging.SetMinimumLevel(LogLevel.Warning);
            var spans = new List<Activity>();
            builder.Services.AddOpenTelemetry()
                .ConfigureResource(r => r.AddService(ServiceName))
                .WithTracing(t => t.AddAspNetCoreInstrumentation().AddInMemoryExporter(spans));

            var store = StudyStore.FromFile(options.DataPath);
            var publisher = options.Publisher ?? (options.RedisUrl is { Length: > 0 } url
                ? new RedisPublisher(ConnectionMultiplexer.Connect(url), options.Stream)
                : new InMemoryPublisher());
            var chaos = new Chaos();
            var faults = options.Faults;

            var app = builder.Build();

            // Chaos runs before every member-facing route, so "down" and "slow" look like a sick service.
            app.Use(async (ctx, next) =>
            {
                if (!ctx.Request.Path.StartsWithSegments("/debug") && !ctx.Request.Path.StartsWithSegments("/health"))
                {
                    if (chaos.Mode == "down")
                    {
                        ctx.Response.StatusCode = 503;
                        return;
                    }
                    if (chaos.Mode == "slow")
                    {
                        await Task.Delay(chaos.DelayMs, ctx.RequestAborted);
                    }
                }
                await next();
            });

            app.MapGet("/health", () => Results.Json(new { status = "ok", service = ServiceName, version = Version }));

            app.MapGet("/members/{memberId}/studies", (string memberId, HttpRequest request) =>
            {
                if (!Caller.Is(request, memberId))
                {
                    return Results.Json(new { detail = "member not found" }, statusCode: 404);
                }
                var listed = store.ForMember(memberId).Where(MemberView.Listed).Select(s => Serialize(MemberView.Of(s, faults), faults));
                return Results.Json(new JsonArray(listed.ToArray()), StudyStore.Json);
            });

            app.MapGet("/studies/{studyId}/diagnostic-report", (string studyId, HttpRequest request) =>
            {
                var s = store.Get(studyId);
                // Another member's study answers like a study that does not exist, so the id tells a caller nothing.
                if (s is null || !MemberView.Listed(s) || !Caller.Is(request, s.MemberId))
                {
                    return Results.Json(new { detail = "study not found" }, statusCode: 404);
                }
                return Results.Json(Fhir.DiagnosticReport(s, faults), StudyStore.Json, contentType: "application/fhir+json");
            });

            if (options.DebugEndpoints)
            {
                MapDebug(app, store, publisher, chaos, spans);
            }
            return app;
        }

        /// <summary>The build's version for the broker: the commit when the build sets IMAGING_PROVIDER_VERSION, else the assembly version.</summary>
        public static string Version =>
            Environment.GetEnvironmentVariable("IMAGING_PROVIDER_VERSION") is { Length: > 0 } sha
                ? sha
                : typeof(ImagingApp).Assembly.GetName().Version is { } v ? $"{v.Major}.{v.Minor}.{v.Build}" : "0.0.0";

        private static JsonNode Serialize(StudyOut study, Faults faults)
        {
            var node = JsonSerializer.SerializeToNode(study, StudyStore.Json)!.AsObject();
            if (faults.Has(Faults.ProviderFieldRenamed))
            {
                var value = node["findingsSummary"]?.DeepClone();
                node.Remove("findingsSummary");
                node["findings"] = value;  // variant selected by IMAGING_FAULTS: the field consumers read is gone
            }
            return node;
        }

        private static void MapDebug(WebApplication app, StudyStore store, IEventPublisher publisher, Chaos chaos, List<Activity> spans)
        {
            app.MapPost("/debug/chaos", (ChaosRequest req) =>
            {
                chaos.Set(req.Mode, req.DelayMs);
                return Results.Json(new { mode = chaos.Mode, delayMs = chaos.DelayMs });
            });

            app.MapPost("/debug/reset", () =>
            {
                store.Reset();
                chaos.Set("none", null);
                lock (spans)
                {
                    spans.Clear();
                }
                return Results.Json(new { reset = true });
            });

            app.MapGet("/debug/spans", () =>
            {
                lock (spans)
                {
                    return Results.Json(spans.Select(a => new
                    {
                        traceId = a.TraceId.ToHexString(),
                        spanId = a.SpanId.ToHexString(),
                        parentSpanId = a.ParentSpanId == default ? null : a.ParentSpanId.ToHexString(),
                        name = a.DisplayName,
                        kind = a.Kind.ToString().ToLowerInvariant(),
                        path = a.GetTagItem("url.path") as string,
                    }).ToList());
                }
            });

            // Test-only: a radiologist signs a study. Publishes imaging.study.finalized.
            app.MapPost("/debug/studies/{studyId}/finalize", async (string studyId) =>
            {
                var done = store.Finalize(studyId, "Synthetic final report text.");
                if (done is null)
                {
                    return Results.Json(new { detail = "study not found or cancelled" }, statusCode: 404);
                }
                var evt = StudyFinalized.For(done, DateTimeOffset.UtcNow);
                var payload = evt.ToJson();
                await publisher.PublishAsync(payload, Activity.Current?.Id);
                return Results.Json(new { @event = JsonNode.Parse(payload) });
            });

            // Test-only: put any text on the stream, for redelivery and poison-message tests.
            app.MapPost("/debug/events/raw", async (HttpRequest req) =>
            {
                using var reader = new StreamReader(req.Body);
                var body = await reader.ReadToEndAsync();
                await publisher.PublishAsync(body, Activity.Current?.Id);
                return Results.Json(new { published = body.Length });
            });
        }
    }

    public sealed record ChaosRequest(string Mode, int? DelayMs);

    /// <summary>
    /// Who is asking. Callers identify the member with X-Member-Id, as in app/main.py and the
    /// gateway: a stand-in for a verified token. A member-facing route answers only when the
    /// header names the member the data belongs to.
    /// </summary>
    public static class Caller
    {
        public const string Header = "X-Member-Id";

        public static bool Is(HttpRequest request, string memberId) =>
            request.Headers.TryGetValue(Header, out var values)
            && values.Count == 1
            && string.Equals(values[0], memberId, StringComparison.Ordinal);
    }
}
