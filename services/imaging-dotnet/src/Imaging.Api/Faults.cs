namespace Imaging.Api;

/// <summary>
/// Planted faults, the same pattern as app/logic.py: off unless named in IMAGING_FAULTS and
/// IMAGING_ENV is "local". Any other environment ignores IMAGING_FAULTS, so a deployed
/// service cannot start with a planted bug.
/// </summary>
public sealed class Faults
{
    /// <summary>The provider renames findingsSummary to findings, which breaks the consumer contract.</summary>
    public const string ProviderFieldRenamed = "provider_field_renamed";

    /// <summary>Preliminary dictation reaches the member before a radiologist signs the study.</summary>
    public const string FindingsBeforeFinal = "findings_before_final";

    public static readonly IReadOnlySet<string> Known = new HashSet<string> { ProviderFieldRenamed, FindingsBeforeFinal };

    private readonly HashSet<string> _active;

    public Faults(IEnumerable<string> names)
    {
        _active = names.Select(n => n.Trim()).Where(n => n.Length > 0).ToHashSet();
        var unknown = _active.Except(Known).OrderBy(n => n, StringComparer.Ordinal).ToList();
        if (unknown.Count > 0)
        {
            throw new ArgumentException($"unknown fault(s): {string.Join(", ", unknown)}; known: {string.Join(", ", Known.OrderBy(n => n, StringComparer.Ordinal))}");
        }
    }

    public static Faults None { get; } = new(Array.Empty<string>());

    public static Faults FromEnvironment(string? env, string? raw, Action<string>? warn = null)
    {
        if (string.IsNullOrWhiteSpace(raw))
        {
            return None;
        }
        if (env != "local")
        {
            warn?.Invoke("IMAGING_FAULTS ignored: set IMAGING_ENV=local to plant faults");
            return None;
        }
        return new Faults(raw.Split(','));
    }

    public bool Has(string name) => _active.Contains(name);

    public IReadOnlyCollection<string> Active => _active;
}

/// <summary>Runtime failure modes for the preview stack: the service answers slowly or not at all.</summary>
public sealed class Chaos
{
    private volatile string _mode = "none";

    public int DelayMs { get; private set; } = 3000;

    public string Mode => _mode;

    public void Set(string mode, int? delayMs)
    {
        if (mode is not ("none" or "slow" or "down"))
        {
            throw new ArgumentException($"unknown chaos mode {mode}; use none, slow or down");
        }
        DelayMs = delayMs ?? DelayMs;
        _mode = mode;
    }
}
