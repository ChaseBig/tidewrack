using System.Net;
using System.Text.Json;
using System.Text.Json.Nodes;
using Imaging.Api;

namespace Imaging.Tests;

/// <summary>
/// What a member sees, checked against the answer key that services/imaging_data.py wrote
/// from the same synthetic studies. The service never reads the answer key.
/// </summary>
public sealed class AnswerKeyTests : IAsyncLifetime
{
    private TestHost _host = null!;
    private static readonly JsonNode Key = Fixtures.Load("answer-key.json");

    public async Task InitializeAsync() => _host = await TestHost.StartAsync();

    public async Task DisposeAsync() => await _host.DisposeAsync();

    public static TheoryData<string> Members()
    {
        var data = new TheoryData<string>();
        foreach (var (id, _) in Key["members"]!.AsObject())
        {
            data.Add(id);
        }
        return data;
    }

    public static TheoryData<string> Reports()
    {
        var data = new TheoryData<string>();
        foreach (var (id, _) in Key["reports"]!.AsObject())
        {
            data.Add(id);
        }
        return data;
    }

    [Theory]
    [MemberData(nameof(Members))]
    public async Task Studies_match_the_answer_key(string memberId)
    {
        var expected = Key["members"]![memberId]!["studies"]!.Deserialize<List<StudyOut>>(Fixtures.Json)!;
        var shown = (await _host.StudiesOfAsync(memberId)).Deserialize<List<StudyOut>>(Fixtures.Json)!;
        Assert.Equal(expected, shown);
    }

    [Fact]
    public async Task Cancelled_studies_are_never_listed()
    {
        var listed = new HashSet<string>();
        foreach (var (memberId, _) in Key["members"]!.AsObject())
        {
            foreach (var s in (await _host.StudiesOfAsync(memberId)).AsArray())
            {
                listed.Add(s!["id"]!.GetValue<string>());
            }
        }
        foreach (var id in Key["not_listed"]!.AsArray())
        {
            Assert.DoesNotContain(id!.GetValue<string>(), listed);
            // Asked as every member in turn, so the 404 is for the cancelled study and not for a wrong caller.
            foreach (var (memberId, _) in Key["members"]!.AsObject())
            {
                var report = await _host.GetAsAsync($"/studies/{id}/diagnostic-report", memberId);
                Assert.Equal(HttpStatusCode.NotFound, report.StatusCode);
            }
        }
    }

    [Fact]
    public async Task Findings_appear_only_on_final_studies()
    {
        foreach (var (memberId, _) in Key["members"]!.AsObject())
        {
            foreach (var s in (await _host.StudiesOfAsync(memberId)).AsArray())
            {
                var status = s!["status"]!.GetValue<string>();
                var findings = s["findingsSummary"];
                Assert.True(status == "final" ? findings is not null : findings is null, $"{s["id"]}: status {status}, findings {findings}");
            }
        }
    }

    [Theory]
    [MemberData(nameof(Reports))]
    public async Task Diagnostic_report_matches_the_answer_key(string studyId)
    {
        var response = await _host.GetAsAsync($"/studies/{studyId}/diagnostic-report", Ownership.OwnerOf(studyId));
        Assert.Equal(HttpStatusCode.OK, response.StatusCode);
        Assert.Equal("application/fhir+json", response.Content.Headers.ContentType?.MediaType);
        var shown = JsonNode.Parse(await response.Content.ReadAsStringAsync());
        var expected = Key["reports"]![studyId];
        Assert.True(JsonNode.DeepEquals(expected, shown), $"expected {expected?.ToJsonString()}\nshown    {shown?.ToJsonString()}");
    }

    [Fact]
    public async Task Unknown_study_is_404_and_unknown_member_has_no_studies()
    {
        Assert.Equal(HttpStatusCode.NotFound, (await _host.GetAsAsync("/studies/no-such-study/diagnostic-report", "no-such-member")).StatusCode);
        Assert.Empty((await _host.StudiesOfAsync("no-such-member")).AsArray());
    }
}
