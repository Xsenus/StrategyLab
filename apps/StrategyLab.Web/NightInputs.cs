// This read-only subcommand also fails closed on older releases, which reject
// any --queue invocation other than stop, resume or status with two arguments.
static class NightInputs
{
    internal static async Task<int> Check(string version)
    {
        var root = Environment.GetEnvironmentVariable("STRATEGYLAB_DATA");
        if (!Storage.IsDigest(version) || string.IsNullOrWhiteSpace(root) || !Path.IsPathFullyQualified(root))
            return 2;

        try
        {
            var storage = new Storage(root);
            using var timeout = new CancellationTokenSource(TimeSpan.FromSeconds(30));
            if (storage.Latest("explore") == version &&
                await storage.HasSnapshot("explore", version, timeout.Token) &&
                storage.Latest("explore") == version)
            {
                Console.WriteLine("NIGHT_INPUTS_OK");
                return 0;
            }
        }
        catch (Exception e) when (e is IOException or UnauthorizedAccessException or InvalidDataException
            or System.Text.Json.JsonException or OperationCanceledException or ArgumentException
            or NotSupportedException or OverflowException)
        {
            // Do not include filenames, metadata or the development version in the diagnostic.
        }
        Console.Error.WriteLine("NIGHT_INPUTS_REJECTED");
        return 3;
    }
}
