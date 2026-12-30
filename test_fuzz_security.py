#!/usr/bin/env python3
"""Deterministic seeded fuzzing and DoS/ReDoS safety tests for dividend_verify.py."""

import json
import math
import random
import tempfile
import time
import unittest
from pathlib import Path

from dividend_verify import (
    MAX_PROFILE_BYTES,
    audit_backtest_double_counting,
    load_roc_profile,
    parse_split_ratio,
    simulate_drip,
    simulate_roc_tax,
    simulate_yoc,
)


class TestSeededFinancialFuzzer(unittest.TestCase):
    def test_500_seeded_drip_roc_yoc_invariants(self):
        rng = random.Random(20261231)

        # 200 DRIP scenarios
        for _ in range(200):
            initial = round(rng.uniform(0.0, 500_000.0), 2)
            price = round(rng.uniform(1.0, 1000.0), 2)
            yld = round(rng.uniform(0.0, 80.0), 2)
            payouts = rng.choice([1, 2, 4, 12, 52])
            years = rng.randint(1, 35)
            contrib = round(rng.uniform(0.0, 5000.0), 2)
            freq = rng.choice(["weekly", "monthly", "quarterly", "annual"])
            div_g = round(rng.uniform(-15.0, 15.0), 2)
            px_g = round(rng.uniform(-15.0, 15.0), 2)
            tax = round(rng.uniform(0.0, 50.0), 2)
            infl = round(rng.uniform(0.0, 12.0), 2)

            try:
                res = simulate_drip(
                    initial_investment=initial,
                    share_price=price,
                    annual_yield_pct=yld,
                    payouts_per_year=payouts,
                    years=years,
                    periodic_contribution=contrib,
                    contribution_frequency=freq,
                    dividend_growth_pct=div_g,
                    price_appreciation_pct=px_g,
                    reinvest_dividends=True,
                    tax_rate_pct=tax,
                    inflation_rate_pct=infl,
                )
            except ValueError as exc:
                self.assertIn("overflow", str(exc).lower())
                continue
            # Strict RFC 8259 JSON serializable (zero NaN/Inf)
            json.dumps(res, allow_nan=False)
            self.assertEqual(len(res["rows"]), years)
            self.assertGreaterEqual(res["ending_portfolio_value"], 0.0)
            self.assertLessEqual(res["ending_real_portfolio_value"], res["ending_portfolio_value"] + 0.01)
            # Ending shares should be non-negative and starting_shares consistent with initial/price
            self.assertAlmostEqual(res["starting_shares"], initial / price, delta=0.0002)

        # 150 ROC scenarios
        for _ in range(150):
            init = round(rng.uniform(1000.0, 1_000_000.0), 2)
            yld = round(rng.uniform(0.0, 100.0), 2)
            roc = round(rng.uniform(0.0, 100.0), 2)
            ord_tax = round(rng.uniform(0.0, 45.0), 2)
            ltcg = round(rng.uniform(0.0, min(35.0, ord_tax)), 2)
            years = rng.randint(1, 25)
            px_g = round(rng.uniform(-25.0, 20.0), 2)
            qual = rng.choice([True, False])

            res = simulate_roc_tax(
                initial_investment=init,
                annual_yield_pct=yld,
                roc_pct=roc,
                ordinary_tax_rate_pct=ord_tax,
                ltcg_tax_rate_pct=ltcg,
                years=years,
                price_appreciation_pct=px_g,
                non_roc_is_qualified=qual,
            )
            json.dumps(res, allow_nan=False)
            prev_basis = init
            for row in res["rows"]:
                self.assertGreaterEqual(row["ending_cost_basis"], 0.0)
                self.assertLessEqual(row["ending_cost_basis"], prev_basis + 0.01)
                prev_basis = row["ending_cost_basis"]
            # When ord_tax >= ltcg, current ROC tax paid can never exceed ordinary benchmark
            self.assertGreaterEqual(res["cumulative_current_tax_saved"], -0.02)

        # 150 YoC scenarios
        for _ in range(150):
            try:
                res = simulate_yoc(
                    cost_basis_per_share=round(rng.uniform(1.0, 500.0), 2),
                    current_share_price=round(rng.uniform(1.0, 500.0), 2),
                    current_annual_dividend=round(rng.uniform(0.0, 50.0), 2),
                    shares=round(rng.uniform(1.0, 100_000.0), 2),
                    dividend_growth_pct=round(rng.uniform(-10.0, 20.0), 2),
                    price_appreciation_pct=round(rng.uniform(-15.0, 20.0), 2),
                    tax_rate_pct=round(rng.uniform(0.0, 45.0), 2),
                    reinvest_dividends=rng.choice([True, False]),
                    years=rng.randint(1, 30),
                    compare_flat_yield_pct=round(rng.uniform(0.0, 30.0), 2),
                    compare_tax_rate_pct=round(rng.uniform(0.0, 45.0), 2),
                )
            except ValueError as exc:
                self.assertIn("overflow", str(exc).lower())
                continue
            json.dumps(res, allow_nan=False)
            self.assertGreaterEqual(res["ending_yoc_with_drip_pct"], res["ending_yoc_no_drip_pct"] - 0.01)


class TestSecurityAndDosGuards(unittest.TestCase):
    def test_no_redos_on_20k_malformed_split_strings(self):
        payloads = [
            "3" * 20_000 + "/" + "1" * 20_000,
            "/" * 20_000,
            ":" * 20_000,
            " " * 20_000 + "3/1" + " " * 20_000,
            "a/" * 10_000,
        ]
        t0 = time.monotonic()
        for p in payloads:
            res = parse_split_ratio(p)
            if res is not None:
                self.assertTrue(math.isfinite(res))
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 0.25, f"Split parsing too slow: {elapsed:.3f}s")

    def test_oversized_profile_rejected_without_unbounded_read(self):
        with tempfile.TemporaryDirectory() as td:
            big = Path(td) / "big.json"
            big.write_bytes(b" " * (MAX_PROFILE_BYTES + 128))
            with self.assertRaises(ValueError):
                load_roc_profile(big)

    def test_directory_path_rejected_cleanly(self):
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(ValueError):
                audit_backtest_double_counting(Path(td))


if __name__ == "__main__":
    unittest.main()
