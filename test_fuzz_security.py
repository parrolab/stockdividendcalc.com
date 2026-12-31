#!/usr/bin/env python3
"""Deterministic 2,000-case seeded fuzzer, extreme ETF hell scenarios & DoS/ReDoS guards."""

import json
import math
import random
import tempfile
import time
import unittest
from pathlib import Path

from dividend_verify import (
    MAX_PROFILE_BYTES,
    apply_splits_to_eod_closes,
    audit_backtest_double_counting,
    load_roc_profile,
    parse_split_ratio,
    simulate_drip,
    simulate_roc_tax,
    simulate_yoc,
)


class TestSeededFinancialFuzzer(unittest.TestCase):
    def test_2000_seeded_drip_roc_yoc_invariants(self):
        rng = random.Random(20261231)

        # 800 DRIP scenarios (quarterly, monthly, 52-week, negative growth, 1..50 years)
        for _ in range(800):
            initial = round(rng.uniform(0.0, 500_000.0), 2)
            price = round(rng.uniform(1.0, 1000.0), 2)
            yld = round(rng.uniform(0.0, 120.0), 2)
            payouts = rng.choice([1, 2, 4, 12, 52])
            years = rng.randint(1, 50)
            contrib = round(rng.uniform(0.0, 5000.0), 2)
            freq = rng.choice(["weekly", "monthly", "quarterly", "annual"])
            div_g = round(rng.uniform(-25.0, 20.0), 2)
            px_g = round(rng.uniform(-25.0, 20.0), 2)
            reinvest = rng.choice([True, False])
            tax = round(rng.uniform(0.0, 60.0), 2)
            infl = round(rng.uniform(0.0, 15.0), 2)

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
                    reinvest_dividends=reinvest,
                    tax_rate_pct=tax,
                    inflation_rate_pct=infl,
                )
            except ValueError as exc:
                self.assertIn("overflow", str(exc).lower())
                continue
            json.dumps(res, allow_nan=False)
            self.assertEqual(len(res["rows"]), years)
            self.assertGreaterEqual(res["ending_portfolio_value"], 0.0)
            self.assertLessEqual(
                res["ending_real_portfolio_value"], res["ending_portfolio_value"] + 0.02
            )
            self.assertAlmostEqual(res["starting_shares"], initial / price, delta=0.0002)

        # 600 ROC scenarios (high-ROC covered calls, capital losses, basis exhaustion)
        for _ in range(600):
            init = round(rng.uniform(1000.0, 1_000_000.0), 2)
            yld = round(rng.uniform(0.0, 150.0), 2)
            roc = round(rng.uniform(0.0, 100.0), 2)
            ord_tax = round(rng.uniform(0.0, 50.0), 2)
            ltcg = round(rng.uniform(0.0, min(40.0, ord_tax)), 2)
            years = rng.randint(1, 25)
            px_g = round(rng.uniform(-30.0, 30.0), 2)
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
            self.assertGreaterEqual(res["cumulative_current_tax_saved"], -0.02)

        # 600 YoC scenarios (DRIP ON & OFF independent counterfactuals)
        for _ in range(600):
            try:
                res = simulate_yoc(
                    cost_basis_per_share=round(rng.uniform(1.0, 500.0), 2),
                    current_share_price=round(rng.uniform(1.0, 500.0), 2),
                    current_annual_dividend=round(rng.uniform(0.0, 50.0), 2),
                    shares=round(rng.uniform(1.0, 100_000.0), 2),
                    dividend_growth_pct=round(rng.uniform(-10.0, 25.0), 2),
                    price_appreciation_pct=round(rng.uniform(-15.0, 25.0), 2),
                    tax_rate_pct=round(rng.uniform(0.0, 50.0), 2),
                    reinvest_dividends=rng.choice([True, False]),
                    years=rng.randint(1, 30),
                    compare_flat_yield_pct=round(rng.uniform(0.0, 40.0), 2),
                    compare_tax_rate_pct=round(rng.uniform(0.0, 50.0), 2),
                )
            except ValueError as exc:
                self.assertIn("overflow", str(exc).lower())
                continue
            json.dumps(res, allow_nan=False)
            self.assertGreaterEqual(
                res["ending_yoc_with_drip_pct"], res["ending_yoc_no_drip_pct"] - 0.02
            )


class TestExtremeEtfHellScenarios(unittest.TestCase):
    def test_msty_nav_erosion_drip_off_beats_drip_on(self):
        res = simulate_drip(
            initial_investment=10000.0,
            share_price=30.0,
            annual_yield_pct=30.0,
            payouts_per_year=52,
            years=2,
            periodic_contribution=0.0,
            contribution_frequency="monthly",
            dividend_growth_pct=-50.0,
            price_appreciation_pct=-50.0,
            reinvest_dividends=True,
            tax_rate_pct=24.0,
            inflation_rate_pct=0.0,
        )
        self.assertLess(res["drip_advantage_value"], 0.0)

    def test_reverse_splits_1for5_and_1for10_scale_pre_split_prices_up(self):
        rows = [
            {"date": "2023-01-03", "close": 1.0, "dividend": 0.1},
            {"date": "2024-06-01", "close": 5.0, "dividend": 0.5},
            {"date": "2025-06-01", "close": 50.0, "dividend": 5.0},
        ]
        out = apply_splits_to_eod_closes(
            rows,
            [
                {"date": "2024-06-01", "split": "1:5"},
                {"date": "2025-06-01", "split": "1/10"},
            ],
            dividend_basis="unadjusted",
        )
        # 1.0 / (0.2 * 0.1) = 50.0; 5.0 / 0.1 = 50.0
        self.assertEqual(out[0]["split_only_close"], 50.0)
        self.assertEqual(out[1]["split_only_close"], 50.0)
        self.assertEqual(out[2]["split_only_close"], 50.0)
        self.assertEqual(out[0]["dividend"], 5.0)
        self.assertEqual(out[1]["dividend"], 5.0)

    def test_dividend_suspension_zero_yield_50_years(self):
        res = simulate_drip(
            initial_investment=10000.0,
            share_price=50.0,
            annual_yield_pct=0.0,
            payouts_per_year=4,
            years=50,
            periodic_contribution=250.0,
            contribution_frequency="monthly",
            dividend_growth_pct=-50.0,
            price_appreciation_pct=5.0,
            reinvest_dividends=True,
            tax_rate_pct=15.0,
            inflation_rate_pct=3.0,
        )
        self.assertEqual(res["total_net_dividends"], 0.0)
        self.assertEqual(res["drip_advantage_value"], 0.0)
        self.assertGreater(res["ending_portfolio_value"], res["total_contributions"])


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
