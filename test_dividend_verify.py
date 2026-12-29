#!/usr/bin/env python3
"""Automated verification tests for dividend_verify.py."""

import json
import subprocess
import sys
import unittest
from pathlib import Path

from dividend_verify import (
    apply_splits_to_eod_closes,
    audit_backtest_double_counting,
    parse_split_ratio,
    simulate_drip,
    simulate_roc_tax,
    simulate_yoc,
)

REPO_ROOT = Path(__file__).resolve().parent
SAMPLES = REPO_ROOT / "samples"


class TestDripEngine(unittest.TestCase):
    def test_drip_on_beats_drip_off_on_value_and_income(self):
        res = simulate_drip(
            initial_investment=10000,
            share_price=28,
            annual_yield_pct=3.8,
            payouts_per_year=4,
            years=20,
            periodic_contribution=500,
            contribution_frequency="monthly",
            dividend_growth_pct=7.0,
            price_appreciation_pct=5.0,
            tax_rate_pct=15.0,
        )
        self.assertEqual(len(res["rows"]), 20)
        self.assertGreater(res["drip_advantage_value"], 10000.0)
        self.assertGreater(res["drip_advantage_annual_income"], 1000.0)
        self.assertEqual(res["total_contributions"], 130000.0)

    def test_weekly_etf_52_payout_with_monthly_dca(self):
        res = simulate_drip(
            initial_investment=25000,
            share_price=50,
            annual_yield_pct=20.0,
            payouts_per_year=52,
            years=5,
            periodic_contribution=200,
            contribution_frequency="monthly",
            dividend_growth_pct=0.0,
            price_appreciation_pct=0.0,
            tax_rate_pct=22.0,
        )
        # 12 monthly deposits * $200 * 5 years = $12,000 + $25,000 = $37,000
        self.assertEqual(res["total_contributions"], 37000.0)
        self.assertGreater(res["ending_portfolio_value"], 60000.0)

    def test_inflation_reduces_real_ending_value(self):
        res = simulate_drip(
            initial_investment=10000,
            share_price=100,
            annual_yield_pct=4.0,
            payouts_per_year=4,
            years=10,
            periodic_contribution=0,
            dividend_growth_pct=5.0,
            price_appreciation_pct=5.0,
            inflation_rate_pct=3.0,
        )
        self.assertLess(res["ending_real_portfolio_value"], res["ending_portfolio_value"])


class TestRocTaxEngine(unittest.TestCase):
    def test_qqqi_profile_cost_basis_hits_zero_in_year_8(self):
        # 14% yield * 95% ROC = 13.3% of initial $100k per year = $13,300/yr
        # 7 years = $93,100 applied; Year 8 exhausts remaining $6,900 and triggers $6,400 excess LTCG
        profile = json.loads((SAMPLES / "qqqi_vs_jepq_roc_profile.json").read_text(encoding="utf-8"))
        res = simulate_roc_tax(**profile)
        self.assertEqual(res["year_basis_hits_zero"], 8)
        self.assertEqual(res["ending_cost_basis"], 0.0)
        y8 = res["rows"][7]
        self.assertEqual(y8["roc_applied_to_basis"], 6900.0)
        self.assertEqual(y8["excess_roc_ltcg"], 6400.0)
        self.assertEqual(res["deferred_ltcg_tax_on_sale"], 15000.0)
        self.assertGreater(res["net_tax_advantage_if_sold"], 0.0)

    def test_zero_roc_matches_ordinary_benchmark(self):
        res = simulate_roc_tax(
            initial_investment=50000,
            annual_yield_pct=10.0,
            roc_pct=0.0,
            ordinary_tax_rate_pct=24.0,
            ltcg_tax_rate_pct=15.0,
            years=5,
        )
        self.assertIsNone(res["year_basis_hits_zero"])
        self.assertEqual(res["ending_cost_basis"], 50000.0)
        self.assertEqual(res["cumulative_current_tax_saved"], 0.0)
        self.assertEqual(res["net_tax_advantage_if_sold"], 0.0)


class TestSplitAndDoubleCountAudit(unittest.TestCase):
    def test_parse_forward_and_reverse_splits(self):
        self.assertAlmostEqual(parse_split_ratio("3.000000/1.000000"), 3.0)
        self.assertAlmostEqual(parse_split_ratio("1:5"), 0.2)
        self.assertIsNone(parse_split_ratio("invalid"))

    def test_schd_3for1_split_only_adjustment(self):
        rows = [
            {"date": "2024-09-25", "close": 84.0},
            {"date": "2024-10-10", "close": 28.0},
        ]
        out = apply_splits_to_eod_closes(rows, [{"date": "2024-10-10", "split": "3.000000/1.000000"}])
        self.assertEqual(out[0]["split_only_close"], 28.0)
        self.assertEqual(out[1]["split_only_close"], 28.0)

    def test_double_counting_trap_detected_on_sample_csv(self):
        audit = audit_backtest_double_counting(SAMPLES / "schd_3for1_split_sample.csv")
        self.assertEqual(audit["start_split_only_close"], 25.0)
        # Clean split-only DRIP should closely track adjusted_close total-return ratio (within ~1%)
        diff_pct = abs(audit["clean_drip_ending_value"] - audit["adjusted_close_total_return_check"]) / audit["clean_drip_ending_value"] * 100
        self.assertLess(diff_pct, 1.5)
        # Naive method that reinvests dividends ON TOP of adjusted_close significantly overstates returns
        self.assertGreater(audit["overstatement_pct"], 5.0)


class TestYocEngine(unittest.TestCase):
    def test_dividend_grower_crosses_flat_high_yield(self):
        res = simulate_yoc(
            cost_basis_per_share=28.0,
            current_share_price=28.0,
            current_annual_dividend=1.06,
            shares=1000,
            dividend_growth_pct=10.0,
            price_appreciation_pct=5.0,
            tax_rate_pct=15.0,
            reinvest_dividends=True,
            years=25,
            compare_flat_yield_pct=9.0,
            compare_tax_rate_pct=24.0,
        )
        self.assertIsNotNone(res["year_to_10pct_yoc"])
        self.assertIsNotNone(res["crossover_year"])
        self.assertGreater(res["ending_yoc_with_drip_pct"], res["ending_yoc_no_drip_pct"])


class TestCliEndToEnd(unittest.TestCase):
    def test_cli_subcommands_return_valid_json(self):
        cmds = [
            ["drip", "--years", "5", "--json"],
            ["roc", "--profile", str(SAMPLES / "qqqi_vs_jepq_roc_profile.json"), "--json"],
            ["splits", str(SAMPLES / "schd_3for1_split_sample.csv"), "--json"],
            ["yoc", "--years", "15", "--json"],
        ]
        for args in cmds:
            proc = subprocess.run(
                [sys.executable, str(REPO_ROOT / "dividend_verify.py"), *args],
                capture_output=True,
                text=True,
                check=True,
            )
            payload = json.loads(proc.stdout)
            self.assertIsInstance(payload, dict)


if __name__ == "__main__":
    unittest.main()
