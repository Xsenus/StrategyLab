using System.Numerics;

// Standalone implementation of docs/indicators.md. No stored signals are inputs.
static class Signals
{
    static readonly string[] Families = ["sma", "momentum", "rsi", "macd", "bollinger", "atr", "breakout"];

    public static bool[] Compute(Bar[] bars, Rule rule)
    {
        if (rule == new Rule("hold", 0)) return Enumerable.Repeat(true, bars.Length).ToArray();
        var parts = rule.Family.Split("-and-");
        if (parts.Length != 2 || rule.Period is < 5 or > 120 || Array.IndexOf(Families, parts[0]) < 0 ||
            Array.IndexOf(Families, parts[0]) >= Array.IndexOf(Families, parts[1]))
            throw new InvalidDataException();
        var left = Component(bars, parts[0], rule.Period);
        var right = Component(bars, parts[1], rule.Period);
        return left.Zip(right, (a, b) => a && b).ToArray();
    }

    static decimal[] Smooth(decimal[] series, int n, int start, bool wilder = false)
    {
        var result = new decimal[series.Length];
        int seed = start + n - 1;
        result[seed] = series[start..(seed + 1)].Average();
        for (int i = seed + 1; i < series.Length; i++)
        {
            decimal delta = series[i] - result[i - 1];
            result[i] = result[i - 1] + (wilder ? delta / n : 2 * delta / (n + 1));
        }
        return result;
    }

    static bool[] Component(Bar[] bars, string family, int n)
    {
        var prices = bars.Select(b => b.Close).ToArray();
        var result = new bool[bars.Length];
        if (family == "rsi")
        {
            var changes = prices.Select((p, i) => i == 0 ? 0m : p - prices[i - 1]).ToArray();
            var up = Smooth(changes.Select(x => Math.Max(x, 0)).ToArray(), n, 1, true);
            var down = Smooth(changes.Select(x => Math.Max(-x, 0)).ToArray(), n, 1, true);
            for (int i = n; i < prices.Length; i++)
            {
                decimal total = up[i] + down[i];
                decimal rsi = total == 0 ? 50 : 100 * up[i] / total;
                result[i] = rsi - 55m > rsi * 0.00000000000001m;
            }
            return result;
        }
        if (family == "macd")
        {
            int fast = (int)Math.Round(12m * n / 26m);
            var line = Smooth(prices, fast, 0).Zip(Smooth(prices, n, 0), (a, b) => a - b).ToArray();
            var signal = Smooth(line, 9, n - 1);
            for (int i = n + 7; i < prices.Length; i++) result[i] = line[i] > signal[i];
            return result;
        }
        if (family == "atr")
        {
            var ranges = bars.Select((b, i) => i == 0 ? b.High - b.Low :
                Math.Max(b.High, prices[i - 1]) - Math.Min(b.Low, prices[i - 1])).ToArray();
            var atr = Smooth(ranges, n, 0, true);
            for (int i = n; i < prices.Length; i++)
            {
                decimal change = prices[i] - prices[i - 1];
                result[i] = Math.Abs(change) > atr[i - 1] ? change > 0 : result[i - 1];
            }
            return result;
        }
        if (family == "sma" || family == "bollinger")
        {
            // Integer ticks keep equality at the mean and the upper band exact.
            var ticks = prices.Select(p => new BigInteger(p * 1_000_000_000_000m)).ToArray();
            BigInteger sum = 0, squares = 0;
            for (int i = 0; i < ticks.Length; i++)
            {
                var x = ticks[i];
                if (i >= n)
                {
                    if (family == "bollinger")
                    {
                        var d = n * x - sum;
                        result[i] = d > 0 && (result[i - 1] || d * d > 4 * (n * squares - sum * sum));
                    }
                    var old = ticks[i - n];
                    sum -= old;
                    squares -= old * old;
                }
                sum += x;
                squares += x * x;
                if (family == "sma" && i >= n - 1) result[i] = n * x > sum;
            }
            return result;
        }
        for (int i = n; i < prices.Length; i++)
        {
            if (family == "momentum") result[i] = prices[i] > prices[i - n];
            else if (family == "breakout")
            {
                var window = bars[(i - n)..i];
                decimal high = window.Max(b => b.High), low = window.Min(b => b.Low);
                result[i] = result[i - 1] ? prices[i] * 2 > high + low : prices[i] > high;
            }
            else throw new InvalidDataException();
        }
        return result;
    }
}
