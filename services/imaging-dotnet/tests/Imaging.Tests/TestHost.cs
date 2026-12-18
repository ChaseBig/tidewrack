using System.Text.Json;
using System.Text.Json.Nodes;
using Imaging.Api;
using Microsoft.AspNetCore.Builder;
using Microsoft.AspNetCore.Hosting.Server;
using Microsoft.AspNetCore.Hosting.Server.Features;
using Microsoft.Extensions.DependencyInjection;

namespace Imaging.Tests;

/// <summary>The imaging service on a free local port, so tests (and the Pact verifier) call it over HTTP.</summary>
public sealed class TestHost : IAsyncDisposable
{
    private readonly WebApplication _app;

    public HttpClient Http { get; }
    public Uri BaseUrl { get; }
    public InMemoryPublisher Publisher { get; }

    private TestHost(WebApplication app, Uri baseUrl, InMemoryPublisher publisher)
    {
        _app = app;
        BaseUrl = baseUrl;
        Publisher = publisher;
        Http = new HttpClient { BaseAddress = baseUrl, Timeout = TimeSpan.FromSeconds(10) };
    }

    /// <summary>Faults named in IMAGING_FAULTS are planted here too, so scripts can run this suite against a planted bug.</summary>
    public static Faults PlantedFromEnvironment() =>
        Faults.FromEnvironment("local", Environment.GetEnvironmentVariable("IMAGING_FAULTS"));

    public static async Task<TestHost> StartAsync(Faults? faults = null)
    {
        var publisher = new InMemoryPublisher();
        var options = new ImagingOptions
        {
            Env = "local",
            Faults = faults ?? PlantedFromEnvironment(),
            DataPath = Path.Combine(AppContext.BaseDirectory, "data", "studies.json"),
            Publisher = publisher,
        };
        var app = ImagingApp.Build(Array.Empty<string>(), options);
        app.Urls.Add("http://127.0.0.1:0");
        await app.StartAsync();
        var address = app.Services.GetRequiredService<IServer>().Features.Get<IServerAddressesFeature>()!.Addresses.First();
        return new TestHost(app, new Uri(address), publisher);
    }

    public async Task<JsonNode> GetJsonAsync(string path)
    {
        var response = await Http.GetAsync(path);
        response.EnsureSuccessStatusCode();
        return JsonNode.Parse(await response.Content.ReadAsStringAsync())!;
    }

    /// <summary>GET with the caller's member id in X-Member-Id; every extra value is sent as one more header value.</summary>
    public async Task<HttpResponseMessage> GetAsAsync(string path, params string[] callers)
    {
        using var request = new HttpRequestMessage(HttpMethod.Get, path);
        if (callers.Length > 0)
        {
            request.Headers.Add(Caller.Header, callers);
        }
        return await Http.SendAsync(request);
    }

    public async Task<JsonNode> GetJsonAsAsync(string path, string caller)
    {
        var response = await GetAsAsync(path, caller);
        response.EnsureSuccessStatusCode();
        return JsonNode.Parse(await response.Content.ReadAsStringAsync())!;
    }

    public Task<JsonNode> StudiesOfAsync(string memberId) => GetJsonAsAsync($"/members/{memberId}/studies", memberId);

    public async ValueTask DisposeAsync()
    {
        Http.Dispose();
        await _app.StopAsync();
        await _app.DisposeAsync();
    }
}

public static class Fixtures
{
    public static string PathOf(string name) => Path.Combine(AppContext.BaseDirectory, "fixtures", name);

    public static JsonNode Load(string name) => JsonNode.Parse(File.ReadAllText(PathOf(name)))!;

    public static readonly JsonSerializerOptions Json = StudyStore.Json;
}
