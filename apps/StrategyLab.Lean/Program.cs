using System.Globalization;
using System.Text.Json;
using System.Text.Json.Serialization;
using System.Text.RegularExpressions;
using NodaTime;
using QuantConnect;
using QuantConnect.Indicators;
using QuantConnect.Logging;
using QuantConnect.Orders;
using QuantConnect.Orders.Fees;
using QuantConnect.Securities;
using QuantConnect.Securities.Crypto;

CultureInfo.CurrentCulture = CultureInfo.InvariantCulture;
var json = new JsonSerializerOptions(JsonSerializerDefaults.Web)
{
    UnmappedMemberHandling = JsonUnmappedMemberHandling.Disallow,
    RespectRequiredConstructorParameters = true,
    RespectNullableAnnotations = true
};
try
{
    var log = new ReplayLog();
    Log.LogHandler = log;
    var request = JsonSerializer.Deserialize<Request>(Console.OpenStandardInput(), json)
        ?? throw new InvalidDataException();
    int first = request.Validate();
    var scenarios = new List<object>();
    foreach (var rule in request.Rules)
    {
        scenarios.Add(new { rule, rows = Replay(request, rule, first) });
    }
    // LEAN can report accounting failures through the logging interface.
    if (log.Failed) throw new InvalidOperationException();
    Console.WriteLine(JsonSerializer.Serialize(new
    {
        engine = "QuantConnect", request.Dataset, request.Symbol, request.Mode, scenarios
    }, json));
    return 0;
}
catch (Exception ex) when (ex is InvalidDataException or JsonException or FormatException or OverflowException)
{
    Console.Error.WriteLine("LEAN_INPUT");
    return 3;
}
catch (Exception)
{
    Console.Error.WriteLine("LEAN_REPLAY");
    return 4;
}

static object[] Replay(Request request, Rule rule, int first)
{
    var clock = new TimeKeeper(request.Bars[0].End, DateTimeZone.Utc);
    var securities = new SecurityManager(clock);
    // No algorithm, order processor or brokerage. Process only simulated fills.
    var transactions = new SecurityTransactionManager(null, securities);
    var portfolio = new SecurityPortfolioManager(securities, transactions, new AlgorithmSettings());
    portfolio.SetAccountCurrency("USDT", 10000m);
    var currency = request.Symbol[..3];
    portfolio.SetCash(currency, 0m, request.Bars[0].Close);
    var quote = portfolio.CashBook["USDT"];
    var asset = portfolio.CashBook[currency];
    var symbol = Symbol.Create(currency + "USDT", SecurityType.Crypto, Market.Binance);
    var properties = new SymbolProperties(currency, "USDT", 1m, 1e-12m, 1e-12m, symbol.Value);
    var instrument = new Crypto(symbol, SecurityExchangeHours.AlwaysOpen(DateTimeZone.Utc),
        quote, asset, properties, portfolio.CashBook, new RegisteredSecurityDataTypesProvider(),
        new SecurityCache());
    securities.Add(symbol, instrument);
    var sma = rule.Family == "sma" ? new SimpleMovingAverage(rule.Period) : null;
    var momentum = rule.Family == "momentum" ? new Momentum(rule.Period) : null;
    var rows = new List<object>();
    bool previous = false;
    bool smaPrecisionLoss = false;
    Int128 tickSum = 0;
    for (var i = 0; i < request.Bars.Length; i++)
    {
        var bar = request.Bars[i];
        clock.SetUtcDateTime(bar.End);
        if (i >= first)
        {
            string action = "NONE";
            decimal cost = 0m;
            if (i == request.Bars.Length - 1) action = "MARK";
            else if (previous != (asset.Amount > 0))
            {
                if (bar.Volume == 0) action = "BLOCKED";
                else
                {
                    decimal rate = rule.Bps / 10000m;
                    decimal qty = previous ? quote.Amount / (1 + rate) / bar.Close : -asset.Amount;
                    cost = Math.Abs(qty) * bar.Close * rate;
                    var direction = previous ? OrderDirection.Buy : OrderDirection.Sell;
                    action = previous ? "BUY" : "SELL";
                    var fill = new OrderEvent(i, symbol, bar.End, OrderStatus.Filled, direction,
                        bar.Close, qty, new OrderFee(new CashAmount(cost, "USDT")));
                    portfolio.ProcessFills([fill]);
                    if (instrument.Holdings.Quantity != asset.Amount || asset.Amount < 0 ||
                        quote.Amount < -0.00000001m || previous != (asset.Amount > 0))
                        throw new InvalidOperationException();
                }
            }
            rows.Add(new
            {
                bar.Day, signalDay = request.Bars[i - 1].Day, signal = previous ? 1 : 0,
                action, cost, cash = quote.Amount, quantity = asset.Amount, smaPrecisionLoss,
                equity = quote.Amount + asset.Amount * bar.Close
            });
        }
        // Never allow the current close to change a fill on the same bar.
        sma?.Update(bar.End, bar.Close);
        momentum?.Update(bar.End, bar.Close);
        previous = rule.Family switch
        {
            "hold" => true,
            "sma" => sma!.IsReady && bar.Close > sma.Current.Value,
            "momentum" => momentum!.IsReady && momentum.Current.Value > 0,
            "fixture" => i is 0 or 2,
            _ => false
        };
        if (sma is not null)
        {
            // daily-v1 has at most 28 digits per tick count. A 150-day sum fits
            // in Int128, even where System.Decimal has to round its mean.
            Int128 ticks = bar.Ticks;
            tickSum += ticks;
            if (i >= rule.Period) tickSum -= request.Bars[i - rule.Period].Ticks;
            bool exact = i + 1 >= rule.Period && ticks * rule.Period > tickSum;
            // Preserve the actual LEAN signal and flag a divergent observation.
            smaPrecisionLoss = previous != exact;
        }
    }
    return rows.ToArray();
}

record Bar(DateOnly Day, decimal Close, decimal Volume)
{
    public DateTime End => Day.AddDays(1).ToDateTime(TimeOnly.MinValue, DateTimeKind.Utc);
    [JsonIgnore]
    public Int128 Ticks => (Int128)(Close * 1_000_000_000_000m);
}

record Rule(string Family, int Period, int Bps);
record Request(string Dataset, string Symbol, string Mode, Bar[] Bars, Rule[] Rules)
{
    public int Validate()
    {
        if (!Regex.IsMatch(Dataset, @"\A[0-9a-f]{64}\z") || Symbol is not ("BTC/USDT" or "ETH/USDT") ||
            Rules.Length is < 1 or > 40 || Rules.Distinct().Count() != Rules.Length)
            throw new InvalidDataException();
        foreach (var r in Rules)
        {
            if (r is null || r.Bps is not (10 or 20) || !(r.Family switch
            {
                "cash" or "hold" => r.Period == 0,
                "sma" or "momentum" => r.Period is >= 2 and <= 150,
                "fixture" => r.Period == 0 && Mode == "fixture",
                _ => false
            })) throw new InvalidDataException();
        }
        DateOnly start = new(2018, 8, 24);
        var (score, end) = Mode switch
        {
            "development" => (new DateOnly(2019, 1, 1), new DateOnly(2021, 1, 1)),
            "validation" => (new DateOnly(2021, 1, 1), new DateOnly(2024, 1, 1)),
            "fixture" => (start.AddDays(1), start.AddDays(4)),
            _ => throw new InvalidDataException()
        };
        if (Bars.Length != end.DayNumber - start.DayNumber) throw new InvalidDataException();
        for (int i = 0; i < Bars.Length; i++)
        {
            var bar = Bars[i];
            if (bar is null || bar.Day != start.AddDays(i) || bar.Close <= 0 || bar.Volume < 0 ||
                bar.Close >= 10_000_000_000_000_000m || decimal.Round(bar.Close, 12) != bar.Close)
                throw new InvalidDataException();
        }
        return score.DayNumber - start.DayNumber;
    }
}

sealed class ReplayLog : ILogHandler
{
    public bool Failed { get; private set; }
    public void Error(string text) => Failed = true;
    public void Trace(string text) { }
    public void Debug(string text) { }
    public void Report(string text) { }
    public void Dispose() { }
}
