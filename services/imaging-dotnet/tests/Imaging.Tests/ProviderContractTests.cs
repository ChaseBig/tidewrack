using System.Security.Cryptography;
using System.Text.Json;
using Imaging.Api;
using PactNet;
using PactNet.Exceptions;
using PactNet.Infrastructure.Outputters;
using PactNet.Verifier;
using Xunit.Abstractions;

namespace Imaging.Tests;

/// <summary>
/// Provider side of the consumer-driven contract. The member gateway writes
/// services/contracts/member-gateway-imaging-service.json; this replays every interaction in it
/// against the service over HTTP. A renamed, dropped or retyped field fails here before the
/// provider ships. With IMAGING_VERIFICATION_OUT set, the result is written for can-i-deploy.
/// </summary>
public sealed class ProviderContractTests(ITestOutputHelper output)
{
    private const string Consumer = "member-gateway";
    private static readonly string ContractPath = Fixtures.PathOf("member-gateway-imaging-service.json");

    private sealed class XunitOutput(ITestOutputHelper output) : IOutput
    {
        public void WriteLine(string line) => output.WriteLine(line);
    }

    private static async Task Verify(Faults faults, IOutput outputter)
    {
        await using var host = await TestHost.StartAsync(faults);
        var config = new PactVerifierConfig { Outputters = [outputter], LogLevel = PactLogLevel.Warn };
        using var verifier = new PactVerifier("imaging-service", config);
        verifier.WithHttpEndpoint(host.BaseUrl).WithFileSource(new FileInfo(ContractPath)).Verify();
    }

    [Fact]
    public async Task Provider_honours_the_member_gateway_contract()
    {
        var ok = false;
        try
        {
            await Verify(TestHost.PlantedFromEnvironment(), new XunitOutput(output));
            ok = true;
        }
        finally
        {
            WriteRecord(ok);
        }
    }

    [Fact]
    public async Task A_renamed_field_fails_verification()
    {
        var caught = await Record.ExceptionAsync(() => Verify(new Faults([Faults.ProviderFieldRenamed]), new XunitOutput(output)));
        Assert.IsType<PactVerificationFailedException>(caught);
    }

    public static string ContractSha256() => Convert.ToHexStringLower(SHA256.HashData(File.ReadAllBytes(ContractPath)));

    private static void WriteRecord(bool ok)
    {
        var target = Environment.GetEnvironmentVariable("IMAGING_VERIFICATION_OUT");
        if (string.IsNullOrEmpty(target))
        {
            return;
        }
        var record = new
        {
            provider = ImagingApp.ServiceName,
            provider_version = ImagingApp.Version,
            verifications = new[] { new { consumer = Consumer, contract_sha256 = ContractSha256(), ok } },
        };
        File.WriteAllText(target, JsonSerializer.Serialize(record, new JsonSerializerOptions { WriteIndented = true }));
    }
}
