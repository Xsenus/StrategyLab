"""Synchronous circular block scenarios and one-sided single-step maxT diagnostics."""

import numpy as np


def _numbers(data, dims):
    """Accept rectangular arrays of real net simple returns, including total loss."""
    values = np.asarray(data, dtype=object)
    if values.ndim != dims or not values.size:
        raise ValueError("PM_STATS_SHAPE")
    if any(
        isinstance(x, bool) or not isinstance(x, (float, int, np.floating, np.integer))
        for x in values.flat
    ):
        raise ValueError("PM_STATS_RETURNS")
    result = values.astype(np.float64, order="C")
    if not np.isfinite(result).all() or (result < -1).any():
        raise ValueError("PM_STATS_RETURNS")
    return result


def _indices(rng, count, days, block):
    # One calendar per scenario for every strategy AND its benchmark.
    chunks = (days + block - 1) // block
    starts = rng.integers(days, size=(count, chunks, 1), dtype=np.int64)
    indices = (starts + np.arange(block)) % days
    return indices.reshape(count, -1)[:, :days]


def _paths(series, seed, samples, block):
    trials, days = series.shape[0] - 1, series.shape[1]
    rng = np.random.Generator(np.random.PCG64(seed))
    means = np.empty((trials + 1, samples))
    terminal = np.empty((trials, samples))
    drawdowns = np.zeros(trials, dtype=np.int64)
    # Limit the large three-dimensional arrays to ~8 MB each in ordinary runs.
    batch = max(1, 1_000_000 // series.size)
    for start in range(0, samples, batch):
        batch_slice = slice(start, min(samples, start + batch))
        indices = _indices(rng, batch_slice.stop - start, days, block)
        paths = np.take(series, indices, axis=1)
        means[:, batch_slice] = paths.mean(axis=2)
        # Reuse the net returns array for wealth; day zero has equity 1.
        equity = paths[:-1]
        equity += 1.0
        np.cumprod(equity, axis=2, out=equity)
        terminal[:, batch_slice] = (equity[:, :, -1] - 1.0) * 100.0
        high = np.maximum.accumulate(equity, axis=2)
        np.maximum(high, 1.0, out=high)
        high *= 0.8
        drawdowns += (equity <= high).any(axis=2).sum(axis=1)
    return means, terminal, drawdowns / samples


def _inference(actual, resampled):
    """One-sided tests of positive mean against the centered bootstrap null."""
    draws = resampled.shape[1]
    # Use one fixed scale per strategy for the observed and simulated statistics.
    scale = resampled.std(axis=1, ddof=1)
    valid = scale > 1e-14 * np.maximum(1.0, np.abs(actual))
    raw = np.ones(len(actual))
    adjusted = np.ones(len(actual))
    if valid.any():
        null = (resampled[valid] - actual[valid, None]) / scale[valid, None]
        observed = actual[valid, None] / scale[valid, None]
        # Include ties, including numerical noise near discrete block sums.
        threshold = observed - 1e-10
        raw[valid] = (1 + (null >= threshold).sum(axis=1)) / (1 + draws)
        maximum = null.max(axis=0)
        adjusted[valid] = (1 + (maximum >= threshold).sum(axis=1)) / (1 + draws)
    return raw, adjusted, valid


def assess(returns, benchmark, seed: int, samples=2000, block=7) -> dict:
    """Compare all validation paths [trial, day] with cash and the same daily basket.

    Inputs are decimal net simple returns. Output rows follow the trial order.
    Probabilities are fractions. Only cumulative return quantiles are percentages.
    """
    if (
        any(type(x) is not int for x in (seed, samples, block))
        or seed < 0
        or not 2 <= samples <= 100_000
        or block < 1
    ):
        raise ValueError("PM_STATS_CONFIG")
    try:
        with np.errstate(over="raise", invalid="raise"):
            net = _numbers(returns, 2)
            equal = _numbers(benchmark, 1)
            trials, days = net.shape
            if len(equal) != days or days < 2 * block:
                raise ValueError("PM_STATS_CALENDAR")
            if (
                (trials + 1) * days > 1_000_000
                or (trials + 1) * samples > 2_000_000
                or (trials + 1) * days * samples > 500_000_000
            ):
                raise ValueError("PM_STATS_BUDGET")
            series = np.vstack((net, equal))
            means, terminal, drawdowns = _paths(series, seed, samples, block)
            actual = series.mean(axis=1)
            cash = _inference(actual[:-1], means[:-1])
            excess = _inference(actual[:-1] - actual[-1], means[:-1] - means[-1])
            quantiles = np.quantile(terminal, [0.05, 0.5, 0.95], axis=1)
            losses = (terminal < 0).mean(axis=1)
    except (OverflowError, FloatingPointError) as exc:
        raise ValueError("PM_STATS_RANGE") from exc
    return dict(
        method="circular-block-maxT-v1",
        seed=seed,
        days=days,
        trials=trials,
        samples=samples,
        block=block,
        rows=[
            dict(
                p05Pct=float(quantiles[0, i]),
                medianPct=float(quantiles[1, i]),
                p95Pct=float(quantiles[2, i]),
                lossProb=float(losses[i]),
                drawdownProb=float(drawdowns[i]),
                pCash=float(cash[0][i]),
                pCashAdj=float(cash[1][i]),
                cashValid=bool(cash[2][i]),
                pExcess=float(excess[0][i]),
                pExcessAdj=float(excess[1][i]),
                excessValid=bool(excess[2][i]),
            )
            for i in range(trials)
        ],
    )
