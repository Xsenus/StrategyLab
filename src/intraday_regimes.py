"""Causal close-to-close regime labels for a regular, gap-marked bar grid."""

from collections import deque

from vision import NUMBER

LABELS = {
    "up": "Восходящий тренд",
    "down": "Нисходящий тренд",
    "range": "Боковик",
    "volatile": "Высокая волатильность",
    "unknown": "Недостаточно данных",
}

FAST = 8
BASE = 40
DIRECTION = 20
WARMUP = FAST + BASE  # Earlier closes needed before the first usable label.
PARTS = 10**9
MIN_RMS = PARTS // 10_000  # One basis point per bar.


def _price(bar):
    if type(bar) is not dict or bar.get("tradable") not in ("true", "false"):
        raise ValueError("REGIME_BAR")
    value = bar.get("close")
    if type(value) is not str or not NUMBER.fullmatch(value):
        raise ValueError("REGIME_PRICE")
    whole, _, fraction = value.partition(".")
    ticks = int(whole + fraction.ljust(12, "0"))
    if not ticks:
        raise ValueError("REGIME_PRICE")
    return ticks


class _Window:
    """Maintain exact integer sums. No state survives a blocked observation."""

    def __init__(self, price):
        self.last = price
        self.count = 0
        self.label = "unknown"
        self.moves = deque([0] * DIRECTION)
        self.fast = deque([0] * FAST)
        self.base = deque([0] * BASE)
        self.net = self.distance = self.active = 0
        self.recent = self.prior = 0

    def advance(self, price):
        change = price - self.last
        # Round absolute simple returns to parts per billion before squaring.
        change_sq = ((abs(change) * PARTS + self.last // 2) // self.last) ** 2
        self.last = price
        before = self.moves.popleft()
        self.moves.append(change)
        self.net += change - before
        self.distance += abs(change) - abs(before)
        self.active += (change != 0) - (before != 0)

        # Move the oldest of the recent returns into the disjoint baseline.
        older = self.fast.popleft()
        self.fast.append(change_sq)
        self.recent += change_sq - older
        self.prior += older - self.base.popleft()
        self.base.append(older)
        self.count += 1
        if self.count >= WARMUP:
            self.label = self.classify()
        return self.label

    def classify(self):
        # Compare RMS values by cross-multiplication. The shock takes priority.
        limit = 3 if self.label == "volatile" else 4  # in half units
        baseline = max(self.prior, BASE * MIN_RMS**2)
        if 4 * self.recent * BASE >= limit**2 * baseline * FAST:
            return "volatile"

        # One price jump followed by a flat tape is not a sustained trend.
        if self.active < 6 or not self.net:
            return "range"
        direction = "up" if self.net > 0 else "down"
        threshold = 25 if self.label == direction else 45
        if 100 * abs(self.net) >= threshold * self.distance:
            return direction
        return "range"


def detect(bars) -> list[str]:
    """Label each close, using only this close and earlier contiguous bars.

    The caller supplies one instrument, interval and ordered UTC grid with
    missing observations represented by tradable="false". The label at index
    i is not known at the start of bar i.
    """
    if not isinstance(bars, (list, tuple)):
        raise ValueError("REGIME_SERIES")
    window = None
    labels = []
    for bar in bars:
        price = _price(bar)
        if bar["tradable"] == "false":
            window = None
        elif window is None:
            window = _Window(price)
        else:
            labels.append(window.advance(price))
            continue
        labels.append("unknown")
    return labels
