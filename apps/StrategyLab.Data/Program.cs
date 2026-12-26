using System.Globalization;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using StrategyLab.Data;

CultureInfo.CurrentCulture = CultureInfo.InvariantCulture;

if (args.Length != 4 || args[0] != "import" ||
    !DateOnly.TryParseExact(args[2], "yyyy-MM-dd", CultureInfo.InvariantCulture,
        DateTimeStyles.None, out var asOf))
{
    Console.Error.WriteLine("Usage: StrategyLab.Data import <input.csv> <exclusive-utc-date> <snapshot-root>");
    return 2;
}

try
{
    var raw = ReadInput(args[1]);
    var batch = DailyReader.Parse(raw, asOf);
    var digest = Hash(raw);
    var id = Hash(Encoding.UTF8.GetBytes($"StrategyLab/daily-v1/{asOf:yyyy-MM-dd}/{digest}"));
    var bars = batch.ToCsv();
    var summary = new
    {
        schema = "daily-v1",
        id,
        source_sha256 = digest,
        bars_sha256 = Hash(bars),
        as_of_utc = asOf.ToString("yyyy-MM-dd"),
        venue = batch.Venue,
        symbol = batch.Symbol,
        timeframe = "1d",
        rows = batch.Bars.Count,
        first = batch.Bars[0].Day.ToString("yyyy-MM-dd"),
        last = batch.Bars[^1].Day.ToString("yyyy-MM-dd"),
        duplicates = batch.Duplicates,
        zero_volume_days = batch.Bars.Count(b => b.Volume == 0),
    };
    var manifest = JsonSerializer.SerializeToUtf8Bytes(summary, new JsonSerializerOptions { WriteIndented = true });
    Snapshot.Publish(args[3], id, raw, bars, manifest);
    Console.WriteLine(JsonSerializer.Serialize(summary));
    return 0;
}
catch (InvalidBatch e)
{
    Console.Error.WriteLine(JsonSerializer.Serialize(new { status = "REJECTED", error = e.Code, line = e.Line }));
    return 3;
}
catch (Exception e) when (e is IOException or UnauthorizedAccessException or ArgumentException
                               or EntryPointNotFoundException or DllNotFoundException)
{
    Console.Error.WriteLine("""{"status":"FAILED","error":"IO_ERROR"}""");
    return 4;
}

static byte[] ReadInput(string file)
{
    using var stream = File.OpenRead(file);
    if (stream.Length > 8 * 1024 * 1024)
        throw new InvalidBatch("FILE_TOO_LARGE", 0);
    var data = new byte[stream.Length];
    stream.ReadExactly(data);
    return data;
}

static string Hash(byte[] data) => Convert.ToHexString(SHA256.HashData(data)).ToLowerInvariant();
