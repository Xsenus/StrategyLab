"""Python adaptation of Sum and SimpleMovingAverage, QuantConnect/Lean.
Lean Algorithmic Trading Engine v2.0. Copyright 2014 QuantConnect Corporation.
Apache License 2.0, see ../licenses/LEAN.txt and ../sources.json.
Changes: Python deque and float, no price data objects, IsReady returned with value.
"""

from collections import deque


class SMA:
    def __init__(self, period):
        if type(period) is not int or period < 1:
            raise ValueError("period")
        self.period = period
        self.reset()

    def reset(self):
        self.window = deque()
        self.total = 0.0

    def update(self, x):
        self.total += x
        self.window.append(x)
        if len(self.window) > self.period:
            self.total -= self.window.popleft()
        return self.total / len(self.window), len(self.window) == self.period
