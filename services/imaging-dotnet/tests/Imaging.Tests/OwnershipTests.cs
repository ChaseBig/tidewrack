using System.Net;
using System.Text.Json.Nodes;
using Imaging.Api;

namespace Imaging.Tests;

/// <summary>Which member each study in the answer key belongs to, read from the answer key and not from the service.</summary>
public static class Ownership
{
    private static readonly JsonNode Key = Fixtures.Load("answer-key.json");

    public static IReadOnlyList<string> Members { get; } = Key["members"]!.AsObject().Select(m => m.Key).ToList();

    public static IReadOnlyDictionary<string, string> OwnerByStudy { get; } = Key["members"]!.AsObject()
        .SelectMany(m => m.Value!["studies"]!.AsArray().Select(s => (Study: s!["id"]!.GetValue<string>(), Member: m.Key)))
        .ToDictionary(p => p.Study, p => p.Member);

    public static IReadOnlyList<string> Reports { get; } = Key["reports"]!.AsObject().Select(r => r.Key).ToList();

    public static string OwnerOf(string studyId) =>
        OwnerByStudy.TryGetValue(studyId, out var member) ? member : throw new KeyNotFoundException($"the answer key lists no member for study {studyId}");

    /// <summary>Every member other than the owner, so a pair is (data owner, caller who must be refused).</summary>
    public static IEnumerable<string> OthersThan(string owner) => Members.Where(m => m != owner);
}

/// <summary>
/// One member must not read another member's imaging. The service answers a member-facing
/// route only when X-Member-Id names the member the data belongs to; anyone else gets the
/// 404 an unknown member or study gets, with no study in the body.
/// </summary>
public sealed class OwnershipTests : IAsyncLifetime
{
    private TestHost _host = null!;

    public async Task InitializeAsync() => _host = await TestHost.StartAsync();

    public async Task DisposeAsync() => await _host.DisposeAsync();

    public static TheoryData<string, string> StudyListPairs()
    {
        var data = new TheoryData<string, string>();
        foreach (var owner in Ownership.Members)
        {
            foreach (var caller in Ownership.OthersThan(owner))
            {
                data.Add(owner, caller);
            }
        }
        return data;
    }

    public static TheoryData<string, string> ReportPairs()
    {
        var data = new TheoryData<string, string>();
        foreach (var study in Ownership.Reports)
        {
            foreach (var caller in Ownership.OthersThan(Ownership.OwnerOf(study)))
            {
                data.Add(study, caller);
            }
        }
        return data;
    }

    private static async Task AssertRefused(HttpResponseMessage response, IEnumerable<string> mustNotAppear)
    {
        Assert.Equal(HttpStatusCode.NotFound, response.StatusCode);
        var body = await response.Content.ReadAsStringAsync();
        foreach (var secret in mustNotAppear)
        {
            Assert.DoesNotContain(secret, body);
        }
    }

    private static IEnumerable<string> StudyIdsOf(string member) =>
        Ownership.OwnerByStudy.Where(p => p.Value == member).Select(p => p.Key);

    [Fact]
    public void The_answer_key_has_members_with_studies_and_reports_to_protect()
    {
        Assert.True(Ownership.Members.Count >= 2, "the pairs below need at least two members");
        Assert.NotEmpty(Ownership.OwnerByStudy);
        Assert.NotEmpty(Ownership.Reports);
    }

    [Theory]
    [MemberData(nameof(StudyListPairs))]
    public async Task Another_member_cannot_list_a_members_studies(string owner, string caller)
    {
        await AssertRefused(await _host.GetAsAsync($"/members/{owner}/studies", caller), StudyIdsOf(owner));
    }

    [Theory]
    [MemberData(nameof(ReportPairs))]
    public async Task Another_member_cannot_read_a_members_report(string studyId, string caller)
    {
        await AssertRefused(await _host.GetAsAsync($"/studies/{studyId}/diagnostic-report", caller), [Ownership.OwnerOf(studyId)]);
    }

    [Fact]
    public async Task A_caller_who_names_no_member_reads_nothing()
    {
        foreach (var owner in Ownership.Members)
        {
            await AssertRefused(await _host.GetAsAsync($"/members/{owner}/studies"), StudyIdsOf(owner));
            await AssertRefused(await _host.GetAsAsync($"/members/{owner}/studies", ""), StudyIdsOf(owner));
        }
        foreach (var study in Ownership.Reports)
        {
            await AssertRefused(await _host.GetAsAsync($"/studies/{study}/diagnostic-report"), [Ownership.OwnerOf(study)]);
        }
    }

    /// <summary>HttpClient joins the values into one comma-separated header line; Caller_check_reads_one_exact_header_value covers two separate values.</summary>
    [Fact]
    public async Task Two_member_ids_in_one_header_value_are_refused_even_when_one_is_the_owner()
    {
        foreach (var owner in Ownership.Members)
        {
            var other = Ownership.OthersThan(owner).First();
            await AssertRefused(await _host.GetAsAsync($"/members/{owner}/studies", owner, other), StudyIdsOf(owner));
            await AssertRefused(await _host.GetAsAsync($"/members/{owner}/studies", other, owner), StudyIdsOf(owner));
        }
    }

    [Fact]
    public async Task A_member_id_that_differs_only_in_case_or_by_a_suffix_is_refused()
    {
        var owner = Ownership.OwnerByStudy.Values.First();
        Assert.NotEqual(owner, owner.ToUpperInvariant());
        await AssertRefused(await _host.GetAsAsync($"/members/{owner}/studies", owner.ToUpperInvariant()), StudyIdsOf(owner));
        await AssertRefused(await _host.GetAsAsync($"/members/{owner}/studies", owner + "x"), StudyIdsOf(owner));
    }

    [Fact]
    public void Caller_check_reads_one_exact_header_value()
    {
        var context = new Microsoft.AspNetCore.Http.DefaultHttpContext();
        Assert.False(Caller.Is(context.Request, "m-1"));
        context.Request.Headers[Caller.Header] = "m-1";
        Assert.True(Caller.Is(context.Request, "m-1"));
        Assert.False(Caller.Is(context.Request, "m-2"));
        context.Request.Headers[Caller.Header] = new Microsoft.Extensions.Primitives.StringValues(["m-1", "m-2"]);
        Assert.False(Caller.Is(context.Request, "m-1"));
    }
}
