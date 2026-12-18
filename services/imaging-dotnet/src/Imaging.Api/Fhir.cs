using System.Text.Json.Nodes;

namespace Imaging.Api;

/// <summary>A FHIR R4 DiagnosticReport for one study. Only the fields this stand-in fills are written.</summary>
public static class Fhir
{
    public const string CodeSystem = "urn:tidewrack:imaging-procedure";

    public static JsonObject DiagnosticReport(StoredStudy s, Faults faults)
    {
        var view = MemberView.Of(s, faults);
        var report = new JsonObject
        {
            ["resourceType"] = "DiagnosticReport",
            ["id"] = s.Id,
            ["status"] = s.Status,
            ["category"] = new JsonArray(new JsonObject
            {
                ["coding"] = new JsonArray(new JsonObject
                {
                    ["system"] = "http://terminology.hl7.org/CodeSystem/v2-0074",
                    ["code"] = "RAD",
                }),
            }),
            ["code"] = new JsonObject
            {
                ["coding"] = new JsonArray(new JsonObject
                {
                    ["system"] = CodeSystem,
                    ["code"] = $"{s.Modality}-{s.BodyRegion.ToUpperInvariant()}",
                }),
                ["text"] = $"{view.ModalityDisplay} {s.BodyRegion}",
            },
            ["subject"] = new JsonObject { ["reference"] = $"Patient/{s.MemberId}" },
            ["effectiveDateTime"] = s.PerformedAt,
        };
        if (view.FindingsSummary is not null)
        {
            report["conclusion"] = view.FindingsSummary;
        }
        return report;
    }
}
