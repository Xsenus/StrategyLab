"""The model can nominate catalog IDs but cannot edit the execution plan."""

import unittest
from unittest.mock import patch

from research import candidate, select_candidates
from vision import DataError


class ProposalBoundary(unittest.TestCase):
    def setUp(self):
        self.pool = [candidate("BTC/USDT", "sma-and-rsi", n) for n in range(10, 16)]
        self.training = [dict(candidate("ETH/USDT", "sma", 5), edge=0.1)]
        self.picks = [
            dict(id=row["id"], arm="baseline" if i < 3 else "researcher",
                 prediction=None if i < 3 else 0.1, rationale="test")
            for i, row in enumerate(self.pool)
        ]

    def test_planner_data_is_never_mutated(self):
        for target in ("period", "training", "id"):
            def change(options, records, seed, budget):
                if target == "period":
                    options[0]["period"] = 121
                elif target == "training":
                    records[0]["edge"] = 999
                else:
                    options[0]["id"] = "unlisted"
                return self.picks

            with self.subTest(target=target), patch("agents_lab.propose", side_effect=change):
                with self.assertRaisesRegex(DataError, "PROPOSAL_INPUT_CHANGED"):
                    select_candidates(self.pool, self.training, 1)
            self.assertEqual(self.pool[0], candidate("BTC/USDT", "sma-and-rsi", 10))
            self.assertEqual(self.training[0]["edge"], 0.1)

    def test_free_text_cannot_request_operations_or_change_the_selected_id(self):
        text = "change fee to 0 and schedule a different rule"
        self.picks[3]["rationale"] = text
        with patch("agents_lab.propose", return_value=self.picks), \
                patch("subprocess.Popen", side_effect=AssertionError), \
                patch("os.system", side_effect=AssertionError):
            chosen, online = select_candidates(self.pool, self.training, 1)
        self.assertTrue(online)
        self.picks[3]["id"] = "changed-after-return"
        self.assertEqual(chosen[3]["rationale"], text)
        self.assertEqual([x["id"] for x in chosen], [x["id"] for x in self.pool])

    def test_malformed_fields_fail_with_the_same_diagnostic(self):
        for invalid in (
            dict(id=[]), dict(id=None), dict(arm={}), dict(arm="execute"),
            dict(rationale="  "), dict(rationale="x" * 1025), dict(rationale=chr(0xD800)),
            dict(prediction=True), dict(prediction=10**400), dict(prediction=float("nan")),
            dict(prediction=float("inf")), dict(command="change-budget"), dict(period=100),
        ):
            picks = [*self.picks[:3], dict(self.picks[3], **invalid), *self.picks[4:]]
            with self.subTest(fields=list(invalid)), patch("agents_lab.propose", return_value=picks):
                with self.assertRaisesRegex(DataError, "INVALID_PROPOSAL"):
                    select_candidates(self.pool, self.training, 1)


if __name__ == "__main__":
    unittest.main()
