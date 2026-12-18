using System.Collections.Concurrent;
using System.Text.Json;
using StackExchange.Redis;

namespace Imaging.Api;

/// <summary>
/// imaging.study.finalized, schema version 1. The schema lives in
/// services/events/imaging.study.finalized.v1.schema.json and both sides check against it:
/// the .NET tests for what this service writes, the Python consumer for what it reads.
/// </summary>
public sealed record StudyFinalized(
    int SchemaVersion,
    string Type,
    string EventId,
    string OccurredAt,
    string StudyId,
    string MemberId,
    int StudyVersion,
    string Modality)
{
    public const string EventType = "imaging.study.finalized";

    public static StudyFinalized For(StoredStudy s, DateTimeOffset now) =>
        new(1, EventType, Guid.NewGuid().ToString(), now.ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ssZ"), s.Id, s.MemberId, s.Version, s.Modality);

    public string ToJson() => JsonSerializer.Serialize(this, StudyStore.Json);
}

/// <summary>Where events go. The stream entry carries the event JSON and the W3C traceparent of the request that caused it.</summary>
public interface IEventPublisher
{
    Task PublishAsync(string payload, string? traceparent);
}

public sealed class InMemoryPublisher : IEventPublisher
{
    public ConcurrentQueue<(string Payload, string? Traceparent)> Published { get; } = new();

    public Task PublishAsync(string payload, string? traceparent)
    {
        Published.Enqueue((payload, traceparent));
        return Task.CompletedTask;
    }
}

/// <summary>Redis Streams: XADD imaging.events * event &lt;json&gt; traceparent &lt;value&gt;.</summary>
public sealed class RedisPublisher(IConnectionMultiplexer redis, string stream) : IEventPublisher
{
    public async Task PublishAsync(string payload, string? traceparent)
    {
        var fields = new List<NameValueEntry> { new("event", payload) };
        if (traceparent is not null)
        {
            fields.Add(new NameValueEntry("traceparent", traceparent));
        }
        await redis.GetDatabase().StreamAddAsync(stream, fields.ToArray());
    }
}
