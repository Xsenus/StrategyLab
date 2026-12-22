using System.Globalization;
using System.Text;
using System.Text.RegularExpressions;

namespace StrategyLab.Data;

internal sealed class InvalidBatch(string code, int line) : Exception(code)
{
    public string Code { get; } = code;
    public int Line { get; } = line;
}

internal sealed record Candle(DateOnly Day, decimal Open, decimal High, decimal Low, decimal Close, decimal Volume);

internal sealed record DailyBatch(string Venue, string Symbol, List<Candle> Bars, int Duplicates)
{
    public byte[] ToCsv()
    {
        var output = new StringBuilder(DailyReader.Header + ",tradable\n");
        foreach (var b in Bars)
        {
            // Never infer a fill from a day on which no trading was reported.
            var tradable = b.Volume > 0 ? "true" : "false";
            output.Append(FormattableString.Invariant(
                $"{Venue},{Symbol},{b.Day:yyyy-MM-dd},{b.Open},{b.High},{b.Low},{b.Close},{b.Volume},{tradable}\n"));
        }
        return Encoding.UTF8.GetBytes(output.ToString());
    }
}

internal static class DailyReader
{
    public const string Header = "venue,symbol,day_utc,open,high,low,close,volume";
    private static readonly Regex Identifier = new("^[A-Z0-9][A-Z0-9_-]{0,23}$", RegexOptions.NonBacktracking);
    private static readonly Regex Number = new("^[0-9]{1,16}([.][0-9]{1,12})?$", RegexOptions.NonBacktracking);

    public static DailyBatch Parse(byte[] source, DateOnly asOf)
    {
        string content;
        try { content = new UTF8Encoding(false, true).GetString(source); }
        catch (DecoderFallbackException) { throw new InvalidBatch("INVALID_UTF8", 0); }

        using var reader = new StringReader(content.TrimStart('\uFEFF'));
        if (reader.ReadLine() != Header)
            throw new InvalidBatch("HEADER", 1);

        var bars = new List<Candle>();
        var seen = new Dictionary<DateOnly, Candle>();
        string venue = "", symbol = "";
        int line = 1, duplicates = 0;
        while (reader.ReadLine() is { } row)
        {
            line++;
            var cells = row.Split(',');
            if (cells.Length != 8) throw new InvalidBatch("COLUMNS", line);
            var parts = cells[1].Split('/');
            if (!Identifier.IsMatch(cells[0]) || parts.Length != 2 || !parts.All(Identifier.IsMatch))
                throw new InvalidBatch("INSTRUMENT", line);
            if (line == 2) (venue, symbol) = (cells[0], cells[1]);
            if (cells[0] != venue || cells[1] != symbol)
                throw new InvalidBatch("MIXED_SERIES", line);
            if (!DateOnly.TryParseExact(cells[2], "yyyy-MM-dd", CultureInfo.InvariantCulture,
                    DateTimeStyles.None, out var day))
                throw new InvalidBatch("DATE", line);
            if (day >= asOf) throw new InvalidBatch("NOT_CLOSED", line);
            var bar = new Candle(day, Read(cells[3], line), Read(cells[4], line),
                Read(cells[5], line), Read(cells[6], line), Read(cells[7], line, volume: true));
            if (bar.High < Math.Max(bar.Open, bar.Close) || bar.Low > Math.Min(bar.Open, bar.Close))
                throw new InvalidBatch("OHLC_RANGE", line);

            if (seen.TryGetValue(day, out var earlier))
            {
                if (earlier != bar) throw new InvalidBatch("CONFLICT", line);
                duplicates++;
                continue;
            }
            if (bars.Count > 0)
            {
                var delta = day.DayNumber - bars[^1].Day.DayNumber;
                if (delta < 0) throw new InvalidBatch("ORDER", line);
                if (delta > 1) throw new InvalidBatch("GAP", line);
            }
            seen.Add(day, bar);
            bars.Add(bar);
        }
        if (bars.Count == 0) throw new InvalidBatch("EMPTY", line);
        return new DailyBatch(venue, symbol, bars, duplicates);
    }

    private static decimal Read(string value, int line, bool volume = false)
    {
        if (!Number.IsMatch(value) ||
            !decimal.TryParse(value, NumberStyles.AllowDecimalPoint, CultureInfo.InvariantCulture, out var result)
            || (!volume && result == 0))
            throw new InvalidBatch(volume ? "VOLUME" : "PRICE", line);
        return result;
    }
}
