using System.Globalization;
using System.Text.Json;
using System.Text.Json.Serialization;

CultureInfo.CurrentCulture = CultureInfo.InvariantCulture;
var options = new JsonSerializerOptions(JsonSerializerDefaults.Web)
{
    RespectRequiredConstructorParameters = true,
    RespectNullableAnnotations = true,
    UnmappedMemberHandling = JsonUnmappedMemberHandling.Disallow,
    AllowDuplicateProperties = false
};
try
{
    var input = JsonSerializer.Deserialize<Request>(Console.OpenStandardInput(), options)
        ?? throw new InvalidDataException();
    int first = input.Validate();
    var runs = new List<object>();
    foreach (var rule in input.Rules)
    {
        bool[] targets = Signals.Compute(input.Bars, rule);
        foreach (var (bps, lag) in new[] { (10, 1), (20, 1), (10, 2) })
        {
            if (rule.Family == "hold" && lag == 2) continue;
            runs.Add(new { rule, bps, lag, rows = Replay(input.Bars, targets, first, bps, lag) });
        }
    }
    JsonSerializer.Serialize(Console.OpenStandardOutput(), new { input.Symbol, runs }, options);
    return 0;
}
catch (Exception ex) when (ex is InvalidDataException or JsonException or ArithmeticException)
{
    Console.Error.WriteLine("METHODS_AUDIT_INPUT");
    return 2;
}

static IEnumerable<object> Replay(Bar[] bars, bool[] targets, int first, int bps, int lag)
{
    decimal rate = bps / 10_000m;
    decimal cash = 10_000m, quantity = 0m;
    for (int i = first; i < bars.Length; i++)
    {
        var bar = bars[i];
        bool longTarget = targets[i - lag];
        bool invested = quantity > 0;
        decimal notional = 0;
        string action = "NONE";
        if (i == bars.Length - 1) action = "MARK";
        else if (longTarget != invested)
        {
            if (bar.Volume == 0) action = "BLOCKED";
            else if (longTarget)
            {
                action = "BUY";
                notional = cash / (1 + rate);
                quantity = notional / bar.Close;
                if (quantity <= 0) throw new InvalidDataException();
                cash = 0;
            }
            else
            {
                action = "SELL";
                notional = quantity * bar.Close;
                cash = notional * (1 - rate);
                quantity = 0;
            }
        }
        decimal equity = cash + quantity * bar.Close;
        if (equity <= 0) throw new InvalidDataException();
        yield return new
        {
            bar.Day, signalDay = bars[i - lag].Day, signal = longTarget ? 1 : 0,
            held = invested ? 1 : 0, action, notional, cost = notional * rate,
            quantity, cash, equity
        };
    }
}

record Rule(string Family, int Period);
record Bar(DateOnly Day, decimal High, decimal Low, decimal Close, decimal Volume);
record Request(string Symbol, Bar[] Bars, Rule[] Rules)
{
    public int Validate()
    {
        DateOnly start = new(2018, 8, 24), score = new(2020, 1, 1), end = new(2021, 1, 1);
        if (Symbol is not ("BTC/USDT" or "ETH/USDT") ||
            Bars.Length != end.DayNumber - start.DayNumber || Rules.Length is < 1 or > 25 ||
            Rules.Any(r => r is null) || Rules[0] != new Rule("hold", 0) ||
            Rules.Skip(1).Any(r => r.Family == "hold"))
            throw new InvalidDataException();
        for (int i = 0; i < Bars.Length; i++)
        {
            var b = Bars[i];
            if (b is null || b.Day != start.AddDays(i) || b.Low <= 0 || b.Volume < 0 ||
                b.Low > b.Close || b.High < b.Close || b.High >= 10_000_000_000_000_000m ||
                decimal.Round(b.Close, 12) != b.Close)
                throw new InvalidDataException();
        }
        return score.DayNumber - start.DayNumber;
    }
}
