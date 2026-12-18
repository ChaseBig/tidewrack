using System.Net;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using Imaging.Api;
using Json.Schema;

namespace Imaging.Tests;

public sealed class EventTimeTests
{
    [Theory]
    [InlineData(-6, "2026-11-26T12:00:00Z")]
    [InlineData(14, "2026-11-26T12:00:00Z")]
    [InlineData(0, "2026-11-26T12:00:00Z")]
    public void Occurred_at_is_written_in_utc_whatever_the_offset_given(int offsetHours, string expected)
    {
        var study = new StoredStudy("s-1", "m-1", "MR", "Knee", "final", "2026-11-20T15:00:00Z", null, 2);
        var utc = new DateTimeOffset(2026, 11, 26, 12, 0, 0, TimeSpan.Zero);
        var evt = StudyFinalized.For(study, utc.ToOffset(TimeSpan.FromHours(offsetHours)));
        Assert.Equal(expected, evt.OccurredAt);
    }

    [Theory]
    [InlineData(0, 5, 9, "2026-11-26T00:05:09Z")]
    [InlineData(15, 30, 0, "2026-11-26T15:30:00Z")]
    [InlineData(23, 59, 59, "2026-11-26T23:59:59Z")]
    public void Occurred_at_uses_a_24_hour_clock(int hour, int minute, int second, string expected)
    {
        // 12:00 is the one hour a 12-hour format prints the same, so these hours tell them apart.
        var study = new StoredStudy("s-1", "m-1", "MR", "Knee", "final", "2026-11-20T15:00:00Z", null, 2);
        var evt = StudyFinalized.For(study, new DateTimeOffset(2026, 11, 26, hour, minute, second, TimeSpan.Zero));
        Assert.Equal(expected, evt.OccurredAt);
    }
}

public sealed class FaultSwitchTests
{
    [Fact]
    public void Faults_are_ignored_outside_local()
    {
        var warnings = new List<string>();
        foreach (var env in new[] { "preview", "staging", "production", "LOCAL", "" })
        {
            Assert.Empty(Faults.FromEnvironment(env, Faults.ProviderFieldRenamed, warnings.Add).Active);
        }
        Assert.Equal(5, warnings.Count);
        Assert.True(Faults.FromEnvironment("local", Faults.ProviderFieldRenamed).Has(Faults.ProviderFieldRenamed));
    }

    [Fact]
    public void Unknown_fault_names_are_rejected()
    {
        Assert.Throws<ArgumentException>(() => Faults.FromEnvironment("local", "no_such_fault"));
    }

    [Fact]
    public void Chaos_rejects_unknown_modes()
    {
        Assert.Throws<ArgumentException>(() => new Chaos().Set("sideways", null));
    }
}

public sealed class TraceTests : IAsyncLifetime
{
    private TestHost _host = null!;

    public async Task InitializeAsync() => _host = await TestHost.StartAsync();

    public async Task DisposeAsync() => await _host.DisposeAsync();

    [Fact]
    public async Task Incoming_traceparent_continues_the_callers_trace()
    {
        const string traceId = "4bf92f3577b34da6a3ce929d0e0e4736";
        const string callerSpan = "00f067aa0ba902b7";
        using var request = new HttpRequestMessage(HttpMethod.Get, "/members/someone/studies");
        request.Headers.Add("traceparent", $"00-{traceId}-{callerSpan}-01");
        request.Headers.Add(Caller.Header, "someone");
        (await _host.Http.SendAsync(request)).EnsureSuccessStatusCode();

        JsonArray spans = new();
        for (var i = 0; i < 20 && spans.Count == 0; i++)
        {
            spans = (await _host.GetJsonAsync("/debug/spans")).AsArray();
            spans = new JsonArray(spans.Where(s => s!["path"]?.GetValue<string>() == "/members/someone/studies").Select(s => s!.DeepClone()).ToArray());
            await Task.Delay(50);
        }
        var server = Assert.Single(spans);
        Assert.Equal(traceId, server!["traceId"]!.GetValue<string>());
        Assert.Equal(callerSpan, server["parentSpanId"]!.GetValue<string>());
        Assert.Equal("server", server["kind"]!.GetValue<string>());
    }
}

public sealed class ChaosTests : IAsyncLifetime
{
    private TestHost _host = null!;

    public async Task InitializeAsync() => _host = await TestHost.StartAsync();

    public async Task DisposeAsync() => await _host.DisposeAsync();

    [Fact]
    public async Task Down_returns_503_until_reset_and_health_stays_up()
    {
        var on = await _host.Http.PostAsync("/debug/chaos", new StringContent("{\"mode\":\"down\"}", Encoding.UTF8, "application/json"));
        on.EnsureSuccessStatusCode();
        Assert.Equal(HttpStatusCode.ServiceUnavailable, (await _host.GetAsAsync("/members/x/studies", "x")).StatusCode);
        Assert.Equal(HttpStatusCode.OK, (await _host.Http.GetAsync("/health")).StatusCode);
        (await _host.Http.PostAsync("/debug/reset", null)).EnsureSuccessStatusCode();
        Assert.Equal(HttpStatusCode.OK, (await _host.GetAsAsync("/members/x/studies", "x")).StatusCode);
    }

    [Fact]
    public void Debug_endpoints_exist_only_in_local_and_preview()
    {
        Assert.True(new ImagingOptions { Env = "preview" }.DebugEndpoints);
        Assert.False(new ImagingOptions { Env = "staging" }.DebugEndpoints);
        Assert.False(new ImagingOptions { Env = "production" }.DebugEndpoints);
    }
}

/// <summary>The producer half of the event schema check. The Python consumer checks the same file.</summary>
public sealed class EventProducerTests : IAsyncLifetime
{
    private TestHost _host = null!;
    private static readonly JsonSchema Schema = JsonSchema.FromFile(Fixtures.PathOf("imaging.study.finalized.v1.schema.json"));

    public async Task InitializeAsync() => _host = await TestHost.StartAsync();

    public async Task DisposeAsync() => await _host.DisposeAsync();

    private static string FirstStudy(string status)
    {
        var key = Fixtures.Load("answer-key.json");
        return key["members"]!.AsObject()
            .SelectMany(m => m.Value!["studies"]!.AsArray())
            .First(s => s!["status"]!.GetValue<string>() == status)!["id"]!.GetValue<string>();
    }

    [Fact]
    public async Task Finalizing_a_study_publishes_one_event_that_matches_schema_v1()
    {
        var study = FirstStudy("preliminary");
        using var request = new HttpRequestMessage(HttpMethod.Post, $"/debug/studies/{study}/finalize");
        request.Headers.Add("traceparent", "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01");
        (await _host.Http.SendAsync(request)).EnsureSuccessStatusCode();

        var (payload, traceparent) = Assert.Single(_host.Publisher.Published);
        using var doc = JsonDocument.Parse(payload);
        var result = Schema.Evaluate(doc.RootElement, new EvaluationOptions { OutputFormat = OutputFormat.List });
        Assert.True(result.IsValid, JsonSerializer.Serialize(result));
        var evt = JsonNode.Parse(payload)!;
        Assert.Equal(study, evt["studyId"]!.GetValue<string>());
        Assert.Equal(2, evt["studyVersion"]!.GetValue<int>());
        Assert.StartsWith("00-0af7651916cd43dd8448eb211c80319c-", traceparent);
        // make services-dotnet-test runs under TZ=Pacific/Kiritimati (UTC+14), so local wall time labelled Z is 14 hours off.
        var occurred = DateTimeOffset.Parse(evt["occurredAt"]!.GetValue<string>(), System.Globalization.CultureInfo.InvariantCulture);
        Assert.Equal(TimeSpan.Zero, occurred.Offset);
        Assert.InRange((DateTimeOffset.UtcNow - occurred).Duration(), TimeSpan.Zero, TimeSpan.FromMinutes(2));

        var listed = await _host.StudiesOfAsync(evt["memberId"]!.GetValue<string>());
        var now = listed.AsArray().First(s => s!["id"]!.GetValue<string>() == study)!;
        Assert.Equal("final", now["status"]!.GetValue<string>());
        Assert.NotNull(now["findingsSummary"]);
    }

    [Fact]
    public void Schema_rejects_an_event_without_a_study_version()
    {
        var bad = new JsonObject
        {
            ["schemaVersion"] = 1,
            ["type"] = StudyFinalized.EventType,
            ["eventId"] = Guid.NewGuid().ToString(),
            ["occurredAt"] = "2026-11-26T12:00:00Z",
            ["studyId"] = "s",
            ["memberId"] = "m",
            ["modality"] = "MR",
        };
        using var doc = JsonDocument.Parse(bad.ToJsonString());
        Assert.False(Schema.Evaluate(doc.RootElement).IsValid);
    }

    [Fact]
    public async Task Cancelled_studies_cannot_be_finalized()
    {
        var key = Fixtures.Load("answer-key.json");
        var cancelled = key["not_listed"]!.AsArray().First()!.GetValue<string>();
        Assert.Equal(HttpStatusCode.NotFound, (await _host.Http.PostAsync($"/debug/studies/{cancelled}/finalize", null)).StatusCode);
        Assert.Empty(_host.Publisher.Published);
    }
}
