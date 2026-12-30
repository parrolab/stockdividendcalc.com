#!/usr/bin/env python3
"""Comprehensive unit and adversarial regression tests for dividend_verify.py."""

import json
import math
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from dividend_verify import (
    __version__,
    _round,
    apply_splits_to_eod_closes,
    audit_backtest_double_counting,
    parse_split_ratio,
    simulate_drip,
    simulate_roc_tax,
    simulate_yoc,
)

REPO_ROOT = Path(__file__).resolve().parent
SAMPLES = REPO_ROOT / "samples"
CLI_SCRIPT = REPO_ROOT / "dividend_verify.py"


class TestFinancialRounding(unittest.TestCase):
    def test_symmetric_half_away_from_zero(self):
        self.assertEqual(_round(1.005, 2), 1.01)
        self.assertEqual(_round(-1.005, 2), -1.01)
        self.assertEqual(_round(-0.0001, 2), 0.0)

    def test_round_rejects_non_finite_and_bool(self):
        for bad in (float("nan"), float("inf"), float("-inf"), True, False):
            with self.assertRaises(ValueError):
                _round(bad)  # type: ignore[arg-type]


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

    def test_closed_form_zero_growth_compound_parity(self):
        # Analytical formula: 10000 * (1 + 0.08/4)^(4*10)
        res = simulate_drip(
            initial_investment=10000,
            share_price=100,
            annual_yield_pct=8.0,
            payouts_per_year=4,
            years=10,
            periodic_contribution=0,
            dividend_growth_pct=0.0,
            price_appreciation_pct=0.0,
            tax_rate_pct=0.0,
        )
        expected = 10000.0 * ((1.0 + 0.08 / 4.0) ** (4 * 10))
        self.assertAlmostEqual(res["ending_portfolio_value"], expected, delta=0.05)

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

    def test_out_of_bounds_and_non_finite_inputs_rejected(self):
        # Prevents starting_shares vs ending_shares silent clamping mismatch
        with self.assertRaises(ValueError):
            simulate_drip(initial_investment=1e12, years=1, periodic_contribution=0)
        with self.assertRaises(ValueError):
            simulate_drip(initial_investment=-100)
        with self.assertRaises(ValueError):
            simulate_drip(share_price=0)
        with self.assertRaises(ValueError):
            simulate_drip(annual_yield_pct=float("nan"))
        with self.assertRaises(ValueError):
            simulate_drip(contribution_frequency="biweekly")
        with self.assertRaises(ValueError):
            simulate_drip(payouts_per_year=3)

    def test_extreme_compounding_overflow_rejected_cleanly(self):
        with self.assertRaises(ValueError):
            simulate_drip(
                initial_investment=1e9,
                share_price=0.01,
                annual_yield_pct=300.0,
                payouts_per_year=52,
                years=50,
                periodic_contribution=1e7,
                contribution_frequency="weekly",
                dividend_growth_pct=50.0,
                price_appreciation_pct=-50.0,
                tax_rate_pct=0.0,
            )


class TestRocTaxEngine(unittest.TestCase):
    def test_qqqi_profile_cost_basis_hits_zero_in_year_8(self):
        profile = json.loads((SAMPLES / "qqqi_vs_jepq_roc_profile.json").read_text(encoding="utf-8"))
        res = simulate_roc_tax(**profile)
        self.assertEqual(res["year_basis_hits_zero"], 8)
        self.assertEqual(res["ending_cost_basis"], 0.0)
        y8 = res["rows"][7]
        self.assertEqual(y8["roc_applied_to_basis"], 6900.0)
        self.assertEqual(y8["excess_roc_ltcg"], 6400.0)
        self.assertEqual(res["deferred_ltcg_tax_on_sale"], 15000.0)
        self.assertEqual(res["net_tax_advantage_if_held"], 29364.0)
        self.assertEqual(res["net_tax_advantage_if_sold"], 14364.0)
        self.assertEqual(res["year1_after_tax_yield_pct"], 13.83)
        self.assertFalse(res["capital_loss_tax_benefit_omitted"])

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
        self.assertEqual(res["net_tax_advantage_if_sold_with_loss_offset"], 0.0)

    def test_negative_appreciation_surfaces_capital_loss_difference(self):
        res = simulate_roc_tax(
            initial_investment=100000,
            annual_yield_pct=20.0,
            roc_pct=100.0,
            ordinary_tax_rate_pct=24.0,
            ltcg_tax_rate_pct=15.0,
            years=1,
            price_appreciation_pct=-30.0,
        )
        self.assertTrue(res["capital_loss_tax_benefit_omitted"])
        self.assertEqual(res["roc_capital_gain_or_loss_on_sale"], -10000.0)
        self.assertEqual(res["ordinary_capital_gain_or_loss_on_sale"], -30000.0)
        # Baseline (no loss offset): $4,800; with full 15% loss offset: $4,800 - ($20,000 * 15%) = $1,800
        self.assertEqual(res["net_tax_advantage_if_sold"], 4800.0)
        self.assertEqual(res["net_tax_advantage_if_sold_with_loss_offset"], 1800.0)

    def test_invalid_roc_inputs_rejected(self):
        with self.assertRaises(ValueError):
            simulate_roc_tax(initial_investment=0)
        with self.assertRaises(ValueError):
            simulate_roc_tax(roc_pct=150.0)
        with self.assertRaises(ValueError):
            simulate_roc_tax(non_roc_is_qualified="false")  # type: ignore[arg-type]


class TestSplitAndDoubleCountAudit(unittest.TestCase):
    def test_parse_forward_and_reverse_splits(self):
        self.assertAlmostEqual(parse_split_ratio("3.000000/1.000000"), 3.0)
        self.assertAlmostEqual(parse_split_ratio("1:5"), 0.2)
        self.assertIsNone(parse_split_ratio("invalid"))
        self.assertIsNone(parse_split_ratio("3/0"))
        self.assertIsNone(parse_split_ratio("-3/1"))
        self.assertIsNone(parse_split_ratio("3/1:2"))

    def test_schd_3for1_split_only_adjustment(self):
        rows = [
            {"date": "2024-09-25", "close": 84.0},
            {"date": "2024-10-10", "close": 28.0},
        ]
        out = apply_splits_to_eod_closes(rows, [{"date": "2024-10-10", "split": "3.000000/1.000000"}])
        self.assertEqual(out[0]["split_only_close"], 28.0)
        self.assertEqual(out[1]["split_only_close"], 28.0)

    def test_unadjusted_dividend_basis_scales_pre_split_payouts(self):
        rows = [
            {"date": "2024-01-01", "close": 100.0, "adjusted_close": 45.0, "dividend": 0.0},
            {"date": "2024-06-01", "close": 100.0, "adjusted_close": 49.5, "dividend": 10.0},
            {"date": "2024-10-01", "close": 50.0, "adjusted_close": 49.5, "dividend": 0.0},
        ]
        with tempfile.TemporaryDirectory() as td:
            csv_file = Path(td) / "unadj.csv"
            lines = ["date,close,adjusted_close,dividend"]
            for r in rows:
                lines.append(f"{r['date']},{r['close']},{r['adjusted_close']},{r['dividend']}")
            csv_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

            res_unadj = audit_backtest_double_counting(
                csv_file,
                split_date="2024-10-01",
                split_ratio="2/1",
                initial_investment=10000.0,
                dividend_basis="unadjusted",
            )
            res_adj = audit_backtest_double_counting(
                csv_file,
                split_date="2024-10-01",
                split_ratio="2/1",
                initial_investment=10000.0,
                dividend_basis="split-adjusted",
            )
            # Pre-split $10 raw dividend / 2 = $5 per post-split share -> $11,000 clean value
            self.assertEqual(res_unadj["clean_drip_ending_value"], 11000.0)
            self.assertEqual(res_adj["clean_drip_ending_value"], 12000.0)

    def test_double_counting_trap_detected_on_sample_csv(self):
        audit = audit_backtest_double_counting(SAMPLES / "schd_3for1_split_sample.csv")
        self.assertEqual(audit["start_split_only_close"], 25.0)
        self.assertEqual(audit["clean_drip_ending_value"], 12646.78)
        self.assertEqual(audit["adjusted_close_total_return_check"], 12723.40)
        self.assertEqual(audit["naive_double_counted_ending_value"], 13699.69)
        # Pure double-counting error vs adjusted_close benchmark = +$976.29 (+7.67%)
        self.assertEqual(audit["overstatement_dollars"], 976.29)
        self.assertEqual(audit["overstatement_pct"], 7.67)
        self.assertEqual(audit["overstatement_vs_clean_dollars"], 1052.92)
        self.assertEqual(audit["overstatement_vs_clean_pct"], 8.33)
        self.assertLess(audit["benchmark_tracking_diff_pct"], 1.0)
        self.assertEqual(audit["warnings"], [])

    def test_zero_dividends_never_reports_false_double_counting(self):
        with tempfile.TemporaryDirectory() as td:
            csv_file = Path(td) / "zero_div.csv"
            csv_file.write_text(
                "date,close,adjusted_close,dividend\n2024-01-01,10,10,0\n2024-02-01,10,12,0\n",
                encoding="utf-8",
            )
            audit = audit_backtest_double_counting(csv_file, split_date="", split_ratio="")
            self.assertEqual(audit["split_applied"], "none")
            self.assertEqual(audit["total_dividends_reinvested"], 0.0)
            self.assertEqual(audit["overstatement_dollars"], 0.0)
            self.assertEqual(audit["overstatement_pct"], 0.0)
            self.assertGreater(len(audit["warnings"]), 0)

    def test_utf8_bom_csv_and_multiple_splits_supported(self):
        with tempfile.TemporaryDirectory() as td:
            csv_file = Path(td) / "bom_multi.csv"
            content = (
                "\ufeffdate,close,adjusted_close,dividend\n"
                "2020-01-02,120.00,10.00,0\n"
                "2020-08-31,30.00,10.00,0\n"
                "2024-10-10,10.00,10.00,0\n"
            )
            csv_file.write_text(content, encoding="utf-8")
            audit = audit_backtest_double_counting(
                csv_file,
                splits=[
                    {"date": "2020-08-31", "split": "4/1"},
                    {"date": "2024-10-10", "split": "3/1"},
                ],
            )
            # 120 / (4 * 3) = 10.0
            self.assertEqual(audit["start_split_only_close"], 10.0)
            self.assertEqual(audit["clean_drip_ending_value"], 10000.0)

    def test_invalid_split_dates_ratios_and_corrupted_csv_rejected(self):
        with self.assertRaises(ValueError):
            audit_backtest_double_counting(
                SAMPLES / "schd_3for1_split_sample.csv",
                split_date="2024-10-10",
                split_ratio="invalid",
            )
        with tempfile.TemporaryDirectory() as td:
            bad_cases = [
                # Non-zero-padded date
                "date,close,adjusted_close,dividend\n2024-2-01,10,10,0\n2024-10-10,10,10,0\n",
                # Non-existent leap date
                "date,close,adjusted_close,dividend\n2025-02-29,10,10,0\n2025-03-01,10,10,0\n",
                # Infinite close
                "date,close,adjusted_close,dividend\n2024-01-01,10,10,0\n2024-02-01,inf,10,0\n",
                # Negative close
                "date,close,adjusted_close,dividend\n2024-01-01,-10,10,0\n2024-02-01,10,10,0\n",
                # Negative dividend
                "date,close,adjusted_close,dividend\n2024-01-01,10,10,0\n2024-02-01,10,10,-0.5\n",
                # Duplicate date
                "date,close,adjusted_close,dividend\n2024-01-01,10,10,0\n2024-01-01,11,11,0\n",
            ]
            for idx, body in enumerate(bad_cases):
                p = Path(td) / f"bad_{idx}.csv"
                p.write_text(body, encoding="utf-8")
                with self.assertRaises(ValueError, msg=f"bad case {idx} should fail"):
                    audit_backtest_double_counting(p, split_date="")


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

    def test_no_drip_preserves_independent_with_drip_counterfactual(self):
        res_off = simulate_yoc(
            cost_basis_per_share=100.0,
            current_share_price=100.0,
            current_annual_dividend=10.0,
            shares=100.0,
            dividend_growth_pct=0.0,
            price_appreciation_pct=0.0,
            tax_rate_pct=0.0,
            reinvest_dividends=False,
            years=3,
        )
        self.assertEqual(res_off["ending_yoc_no_drip_pct"], 10.0)
        self.assertEqual(res_off["ending_yoc_with_drip_pct"], 12.1)
        self.assertEqual(res_off["rows"][-1]["shares"], 100.0)

    def test_zero_cost_basis_or_shares_rejected(self):
        with self.assertRaises(ValueError):
            simulate_yoc(cost_basis_per_share=0)
        with self.assertRaises(ValueError):
            simulate_yoc(shares=0)


class TestCliEndToEnd(unittest.TestCase):
    def _run_cli(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(CLI_SCRIPT), *args],
            capture_output=True,
            text=True,
        )

    def test_version_and_all_subcommands_return_strict_json(self):
        ver = self._run_cli("--version")
        self.assertEqual(ver.returncode, 0)
        self.assertIn(__version__, ver.stdout)

        cmds = [
            ("drip", "--years", "5", "--json"),
            ("roc", "--profile", str(SAMPLES / "qqqi_vs_jepq_roc_profile.json"), "--json"),
            ("splits", str(SAMPLES / "schd_3for1_split_sample.csv"), "--json"),
            ("yoc", "--years", "15", "--no-drip", "--json"),
        ]
        for args in cmds:
            proc = self._run_cli(*args)
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            payload = json.loads(proc.stdout)
            self.assertIsInstance(payload, dict)

    def test_cli_flags_override_roc_profile_values(self):
        proc = self._run_cli(
            "roc",
            "--profile",
            str(SAMPLES / "qqqi_vs_jepq_roc_profile.json"),
            "--years",
            "3",
            "--roc-pct",
            "0",
            "--json",
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(len(payload["rows"]), 3)
        self.assertIsNone(payload["year_basis_hits_zero"])
        self.assertEqual(payload["cumulative_current_tax_saved"], 0.0)

    def test_cli_rejects_malformed_profiles_and_sanitizes_ansi(self):
        with tempfile.TemporaryDirectory() as td:
            bad_profiles = [
                ("array.json", "[1, 2, 3]"),
                ("unknown_key.json", '{"years": 5, "unexpected": 1}'),
                ("string_bool.json", '{"non_roc_is_qualified": "false"}'),
                ("bool_as_num.json", '{"years": true}'),
                ("broken.json", "{not json"),
            ]
            for fname, body in bad_profiles:
                p = Path(td) / fname
                p.write_text(body, encoding="utf-8")
                proc = self._run_cli("roc", "--profile", str(p))
                self.assertEqual(proc.returncode, 2, msg=f"{fname} should exit 2")
                self.assertNotIn("Traceback", proc.stderr)
                self.assertIn("Error:", proc.stderr)

        # ANSI escape sequence in --split-ratio must never echo raw ESC (\x1b)
        proc = self._run_cli(
            "splits",
            str(SAMPLES / "schd_3for1_split_sample.csv"),
            "--split-ratio",
            "\x1b[2J\x1b[Hfake",
        )
        self.assertEqual(proc.returncode, 2)
        self.assertNotIn("\x1b", proc.stdout + proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)


if __name__ == "__main__":
    unittest.main()
