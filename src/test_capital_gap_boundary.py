"""Gap policy for the full-exposure reference, including the first and last close."""

import unittest

import capital as lab
from test_intraday import series


class CapitalGapBoundary(unittest.TestCase):
    def assert_path(self, blocked, actions):
        # Offset zero is the final training close. A rising price keeps the
        # raw momentum signal on, so any reset here comes from the gap policy.
        cut = 243
        bars = series()[:cut + len(actions)]
        for i, bar in enumerate(bars):
            price = 800 + i
            gap = i - (cut - 1) in blocked
            bar.update(
                open=str(price),
                close=str(price),
                high=str(price + 1),
                low=str(price - 1),
                tradable="false" if gap else "true",
                inactive_minutes=5 if gap else 0,
            )
        training = lab.Signals(bars[:cut])
        allocation = lab.fit([], lambda *_: self.fail("unexpected member"))
        for size in (2500, 10000):
            gene = ["momentum", 5, "all", size, 0, 0]
            choice = dict(winner=gene, randomWinner=gene)
            prices, tradable, _, arms = lab.decisions(training, bars[cut:], choice, allocation)
            for name, weight in (("fixed", 10000), ("genetic", size)):
                expected = [0 if i in blocked else weight for i in range(len(prices))]
                with self.subTest(size=size, arm=name):
                    self.assertEqual(arms[name], expected)
                    for fee, slip in ((10, 0), (10, 5), (20, 10)):
                        metrics, rows = lab.simulate(
                            prices, tradable, arms[name], 1, fee, slip, audit=True
                        )
                        self.assertEqual([row["action"] for row in rows], actions)
                        self.assertEqual([row["targetBps"] for row in rows], expected[:-1])
                        self.assertEqual(metrics["fills"], actions.count("BUY") + actions.count("SELL"))
                        self.assertEqual(metrics["blocked"], actions.count("BLOCKED"))
                        self.assertEqual(metrics["cycles"], actions.count("SELL"))

    def test_gap_straddles_training_and_test(self):
        # The first available close sees zero. The following one may buy.
        self.assert_path({0, 1, 2}, ["NONE", "NONE", "NONE", "BUY", "NONE", "MARK"])

    def test_initial_order_blocked_then_cleared(self):
        self.assert_path({1, 2}, ["BLOCKED", "NONE", "NONE", "BUY", "NONE", "MARK"])

    def test_open_position_clears_after_two_blocked_closes(self):
        self.assert_path({3, 4}, ["BUY", "NONE", "NONE", "BLOCKED", "SELL", "BUY", "MARK"])

    def test_final_mark_cannot_fill_pending_reset(self):
        self.assert_path({3, 4}, ["BUY", "NONE", "NONE", "BLOCKED", "MARK"])


if __name__ == "__main__":
    unittest.main()
