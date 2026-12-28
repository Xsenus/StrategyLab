"""Typed, causal entry and exit trees for signed virtual exposure."""

from intraday_regimes import WARMUP, _price, detect

LABELS = {
    "short": "Пробой вниз · шорт",
    "rebound": "Отскок на снижении · лонг",
    "trend": "Восходящий тренд · лонг",
}
FAMILIES = tuple(LABELS)
_DIRECTIONAL = ("break", "mean", "momentum")
_REBOUND = ("bounce", "discount", "turn")
_PERIODS = (3, 5, 8, 12, 20, 32, 40)
_RATIO = (2500, 5000, 7500, 10000)
_STOPS = (0, 100, 250, 500)
_LIFETIMES = (4, 8, 16, 32, 48)


def _grammar(family):
    if type(family) is not str or family not in FAMILIES:
        raise ValueError("FLEET_FAMILY")
    rebound = family == "rebound"
    return (
        (family,),
        _REBOUND if rebound else _DIRECTIONAL,
        _PERIODS,
        _DIRECTIONAL + ("recover",) if rebound else _DIRECTIONAL,
        _PERIODS,
        ("strict", "through_range"),
        _RATIO[:2] if rebound else _RATIO,
        _STOPS,
        _LIFETIMES,
        ("none", "accelerate", "impulse"),
        ("none", "step", "double"),
    )


def validate(gene):
    if type(gene) not in (list, tuple) or len(gene) != 11:
        raise ValueError("FLEET_GENE")
    for value, options in zip(gene, _grammar(gene[0]), strict=True):
        if type(value) is not type(options[0]) or value not in options:
            raise ValueError("FLEET_GENE")


def spawn(rng, family):
    return tuple(rng.choice(options) for options in _grammar(family))


def child(rng, left, right):
    """Cross whole entry/exit subtrees, then mutate atoms, structure or risk."""
    validate(left)
    validate(right)
    if left[0] != right[0]:
        raise ValueError("FLEET_CROSS_FAMILY")
    if rng.randrange(2):
        left, right = right, left
    # Entry is (predicate, period, optional AND) and exit is
    # (predicate, period, optional OR). Each branch has its own horizon.
    mixed = (
        *left[:3],
        *right[3:5],
        *(rng.choice((a, b)) for a, b in zip(left[5:9], right[5:9], strict=True)),
        left[9],
        right[10],
    )
    if mixed in (tuple(left), tuple(right)) or rng.random() < 0.45:
        slot = rng.randrange(1, len(mixed))
        choices = _grammar(mixed[0])[slot]
        altered = rng.choice([x for x in choices if x != mixed[slot]])
        mixed = (*mixed[:slot], altered, *mixed[slot + 1 :])
    return mixed


def describe(gene):
    validate(gene)
    family, entry, n, exit_rule, m, gate, size, stop, limit, extra, escape = gene

    def predicate(name, window, up):
        op = ">" if up else "<"
        edge = "максимума" if up else "минимума"
        if name == "break":
            return f"Пробой {edge} за {window} св."
        if name == "mean":
            return f"Цена {op} средней за {window} св."
        if name == "momentum":
            return f"Цена {op} цены {window} св. назад"
        if name == "recover":
            return f"Возврат выше средней за {window} св."
        if name == "discount":
            return f"Рост ниже средней за {window} св."
        if name == "turn":
            return f"Рост после снижения за {window} св."
        return f"Рост от минимума за {window} св."

    regime = "Рост" if family == "trend" else "Снижение"
    condition = predicate(entry, n, family != "short")
    condition += {
        "none": "",
        "accelerate": " и ускорение",
        "impulse": " и сильный импульс",
    }[extra]
    closing = predicate(exit_rule, m, family == "short")
    closing += {
        "none": "",
        "step": " или встречный шаг",
        "double": " или два встречных шага",
    }[escape]
    through = "выход при смене режима" if gate == "strict" else "допустим боковик"
    trail = f"{stop / 100:g}%".replace(".", ",") if stop else "выкл."
    return dict(
        family=LABELS[family],
        entry=f"{regime} · {condition}",
        exit=closing,
        risk=f"Доля {size // 100}% · стоп {trail} · до {limit} св. · {through}",
    )


class Features:
    """Cache backward-looking predicates only. Positions are local to each call."""

    def __init__(self, bars):
        self.states = detect(bars)
        self.close = [_price(bar) for bar in bars]
        # Features are consumed only after 48 uninterrupted changes, so no
        # bounded predicate (at most 41 past closes) can span a missing bar.
        self.sums = [0]
        self.path = [0]
        previous = 0
        for value in self.close:
            self.sums.append(self.sums[-1] + value)
            self.path.append(self.path[-1] + abs(value - previous))
            previous = value
        self.cache = {}

    def _predicate(self, kind, n, direction):
        key = (kind, n, direction)
        if key in self.cache:
            return self.cache[key]
        close = self.close
        mask = bytearray(len(close))
        extreme = max if direction > 0 else min
        for i in range(n + 1, len(close)):
            p, prev = close[i], close[i - 1]
            change = (p - prev) * direction
            if kind == "break":
                flag = direction * (p - extreme(close[i - n : i])) > 0
            elif kind == "mean":
                flag = direction * (p * n - (self.sums[i] - self.sums[i - n])) > 0
            elif kind == "momentum":
                flag = direction * (p - close[i - n]) > 0
            elif kind == "recover":
                flag = p * n > self.sums[i] - self.sums[i - n]
            elif kind == "bounce":
                flag = p > prev and prev == min(close[i - n : i])
            elif kind == "discount":
                flag = p > prev and p * n < self.sums[i] - self.sums[i - n]
            elif kind == "turn":
                flag = p > prev and prev < close[i - 1 - n]
            elif kind == "accelerate":
                flag = change > abs(prev - close[i - 2])
            elif kind == "impulse":
                flag = change * n > self.path[i] - self.path[i - n]
            elif kind == "step":
                flag = change > 0
            elif kind == "double":
                flag = change > 0 and direction * (prev - close[i - 2]) > 0
            else:
                raise ValueError("FLEET_ATOM")
            mask[i] = flag
        self.cache[key] = mask
        return mask

    def targets(self, gene, *, start=0):
        """At close i decide the desired bps for the executor's next close."""
        validate(gene)
        if type(start) is not int or not 0 <= start <= len(self.close):
            raise ValueError("FLEET_START")
        family, entry, n, exit_rule, m, gate, size, stop, limit, extra, escape = gene
        direction = -1 if family == "short" else 1
        regime = "up" if family == "trend" else "down"
        allowed = (regime, "range") if gate == "through_range" else (regime,)
        enters = self._predicate(entry, n, direction)
        exits = self._predicate(exit_rule, m, -direction)
        confirm = None if extra == "none" else self._predicate(extra, n, direction)
        early = None if escape == "none" else self._predicate(escape, 1, -direction)
        result = [0] * len(self.close)
        held = False
        opened = best = 0
        for i in range(max(WARMUP, start), len(result)):
            state = self.states[i]
            price = self.close[i]
            if held:
                if direction * (price - best) > 0:
                    best = price
                hit = stop and direction * (best - price) * 10000 >= best * stop
                if (
                    state not in allowed
                    or exits[i]
                    or (early is not None and early[i])
                    or i - opened >= limit
                    or hit
                ):
                    held = False
            elif state == regime and enters[i] and (confirm is None or confirm[i]):
                held = True
                opened = i
                best = price
            if held:
                result[i] = direction * size
        return result
