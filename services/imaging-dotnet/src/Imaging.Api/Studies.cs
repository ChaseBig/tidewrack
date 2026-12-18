using System.Collections.Concurrent;
using System.Text.Json;
using System.Text.Json.Serialization;

namespace Imaging.Api;

/// <summary>A study as the provider stores it. Dictation exists before a study is final; members must not see it then.</summary>
public sealed record StoredStudy(
    string Id,
    string MemberId,
    string Modality,
    string BodyRegion,
    string Status,
    string PerformedAt,
    string? Dictation,
    int Version);

/// <summary>A study as the member-facing API returns it.</summary>
public sealed record StudyOut(
    string Id,
    string MemberId,
    string Modality,
    string ModalityDisplay,
    string BodyRegion,
    string Status,
    string PerformedAt,
    string? FindingsSummary,
    int Version);

internal sealed record StudyFile(List<StoredStudy> Studies);

/// <summary>In-memory study store, loaded from data/studies.json (written by services/imaging_data.py).</summary>
public sealed class StudyStore
{
    private readonly ConcurrentDictionary<string, StoredStudy> _studies = new();
    private readonly List<StoredStudy> _seed;

    public static readonly JsonSerializerOptions Json = new(JsonSerializerDefaults.Web)
    {
        DefaultIgnoreCondition = JsonIgnoreCondition.Never,
    };

    public StudyStore(IEnumerable<StoredStudy> seed)
    {
        _seed = seed.ToList();
        Reset();
    }

    public static StudyStore FromFile(string path)
    {
        var file = JsonSerializer.Deserialize<StudyFile>(File.ReadAllText(path), Json)
            ?? throw new InvalidDataException($"{path} holds no studies");
        return new StudyStore(file.Studies);
    }

    public void Reset()
    {
        _studies.Clear();
        foreach (var s in _seed)
        {
            _studies[s.Id] = s;
        }
    }

    public StoredStudy? Get(string id) => _studies.TryGetValue(id, out var s) ? s : null;

    public IReadOnlyList<StoredStudy> ForMember(string memberId) =>
        _studies.Values.Where(s => s.MemberId == memberId).OrderByDescending(s => s.PerformedAt, StringComparer.Ordinal).ToList();

    /// <summary>Marks a study final and bumps its version. Returns null when the study is unknown or cancelled.</summary>
    public StoredStudy? Finalize(string id, string dictation)
    {
        while (true)
        {
            var current = Get(id);
            if (current is null || current.Status == "cancelled")
            {
                return null;
            }
            var next = current with { Status = "final", Dictation = current.Dictation ?? dictation, Version = current.Version + 1 };
            if (_studies.TryUpdate(id, next, current))
            {
                return next;
            }
        }
    }
}

/// <summary>The member-facing rules: cancelled studies are not listed, and findings are shown only once final.</summary>
public static class MemberView
{
    public static readonly IReadOnlyDictionary<string, string> ModalityDisplay = new Dictionary<string, string>
    {
        ["MR"] = "MRI",
        ["CT"] = "CT",
        ["US"] = "Ultrasound",
        ["DX"] = "X-ray",
    };

    public static bool Listed(StoredStudy s) => s.Status != "cancelled";

    public static StudyOut Of(StoredStudy s, Faults faults)
    {
        var showFindings = s.Status == "final" || (faults.Has(Faults.FindingsBeforeFinal) && s.Status == "preliminary");
        return new StudyOut(
            s.Id,
            s.MemberId,
            s.Modality,
            ModalityDisplay.TryGetValue(s.Modality, out var display) ? display : s.Modality,
            s.BodyRegion,
            s.Status,
            s.PerformedAt,
            showFindings ? s.Dictation : null,
            s.Version);
    }
}
