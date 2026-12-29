#!/usr/bin/env python3
"""
stockdividendcalc.com — Open-Source Dividend, Split-Adjusted Backtest & ROC Tax Verifier

Zero-dependency Python 3 reference implementation matching the core math engines
used on https://stockdividendcalc.com/methodology:
  1. drip   — Multi-year DRIP compounding & DRIP-ON vs DRIP-OFF counterfactual (1/2/4/12/52 payouts/yr)
  2. roc    — IRS Rule 19a-1 Return of Capital (ROC) cost-basis reduction to $0 & deferred LTCG simulator
  3. splits — Forward/reverse split-only price adjustment (e.g. SCHD 3-for-1) & DRIP double-count audit
  4. yoc    — Yield on Cost (YoC) projection & dividend-growth vs flat-yield after-tax crossover

License: MIT
"""

from __future__ import annotations

import argparse
import csv
import json
import math
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

# 12 evenly distributed week numbers in a 52-week year for monthly DCA on weekly-paying ETFs
MONTHLY_CONTRIBUTION_WEEKS = frozenset({4, 9, 13, 17, 22, 26, 30, 35, 39, 43, 48, 52})


def _round(value: float, decimals: int = 2) -> float:
    return round(value + 1e-12, decimals)


def _clamp(value: float, low: float, high: float) -> float:
    if not math.isfinite(value):
        return low
    return min(high, max(low, value))


# ---------------------------------------------------------------------------
# 1. DRIP Compounding Engine (matches src/lib/drip-engine.ts)
# ---------------------------------------------------------------------------

def _run_drip_trajectory(
    initial_investment: float,
    share_price0: float,
    annual_yield_pct: float,
    payouts_per_year: int,
    years: int,
    periodic_contribution: float,
    contribution_frequency: str,
    dividend_growth_pct: float,
    price_appreciation_pct: float,
    reinvest: bool,
    tax_rate_pct: float,
    inflation_rate_pct: float,
) -> List[Dict[str, Any]]:
    initial_investment = _clamp(initial_investment, 0.0, 1e9)
    share_price0 = _clamp(share_price0, 0.01, 1e6)
    yield_pct = _clamp(annual_yield_pct, 0.0, 300.0)
    payouts_per_year = payouts_per_year if payouts_per_year in (1, 2, 4, 12, 52) else 4
    years = int(round(_clamp(years, 1, 50)))
    periodic_contribution = _clamp(periodic_contribution, 0.0, 1e7)
    div_growth = _clamp(dividend_growth_pct, -50.0, 50.0) / 100.0
    price_growth = _clamp(price_appreciation_pct, -50.0, 50.0) / 100.0
    tax_keep = 1.0 - _clamp(tax_rate_pct, 0.0, 60.0) / 100.0
    inflation = _clamp(inflation_rate_pct, 0.0, 25.0) / 100.0

    base_annual_div = share_price0 * (yield_pct / 100.0)
    steps_per_year = 52 if (payouts_per_year == 52 or contribution_frequency == "weekly") else 12

    shares = initial_investment / share_price0
    total_contributions = initial_investment
    unreinvested_cash = 0.0
    cumulative_net_dividends = 0.0
    rows: List[Dict[str, Any]] = []

    for y in range(1, years + 1):
        annual_div_per_share = base_annual_div * ((1.0 + div_growth) ** (y - 1))
        payout_per_share = annual_div_per_share / payouts_per_year

        contributions_this_year = 0.0
        gross_div_this_year = 0.0
        net_div_this_year = 0.0

        for step in range(1, steps_per_year + 1):
            t = (y - 1) + (step / steps_per_year)
            current_price = max(0.01, share_price0 * ((1.0 + price_growth) ** t))

            contrib = 0.0
            if steps_per_year == 52:
                if contribution_frequency == "weekly":
                    contrib = periodic_contribution
                elif contribution_frequency == "monthly" and step in MONTHLY_CONTRIBUTION_WEEKS:
                    contrib = periodic_contribution
                elif contribution_frequency == "quarterly" and step % 13 == 0:
                    contrib = periodic_contribution
                elif contribution_frequency == "annual" and step == 52:
                    contrib = periodic_contribution
            else:
                if contribution_frequency == "monthly":
                    contrib = periodic_contribution
                elif contribution_frequency == "quarterly" and step % 3 == 0:
                    contrib = periodic_contribution
                elif contribution_frequency == "annual" and step == 12:
                    contrib = periodic_contribution

            if contrib > 0.0:
                shares += contrib / current_price
                contributions_this_year += contrib
                total_contributions += contrib

            if steps_per_year == 52:
                if payouts_per_year == 52:
                    is_payout = True
                elif payouts_per_year == 12:
                    is_payout = step in MONTHLY_CONTRIBUTION_WEEKS
                elif payouts_per_year == 4:
                    is_payout = (step % 13 == 0)
                elif payouts_per_year == 2:
                    is_payout = step in (26, 52)
                else:
                    is_payout = (step == 52)
            else:
                is_payout = (step % round(12 / payouts_per_year) == 0)

            if is_payout and payout_per_share > 0.0:
                gross_div = shares * payout_per_share
                net_div = gross_div * tax_keep
                gross_div_this_year += gross_div
                net_div_this_year += net_div
                cumulative_net_dividends += net_div
                if reinvest:
                    shares += net_div / current_price
                else:
                    unreinvested_cash += net_div

        end_price = max(0.01, share_price0 * ((1.0 + price_growth) ** y))
        equity_value = shares * end_price
        portfolio_value = equity_value + unreinvested_cash
        real_portfolio_value = portfolio_value / ((1.0 + inflation) ** y)
        yoc = (gross_div_this_year / total_contributions * 100.0) if total_contributions > 0 else 0.0

        rows.append(
            {
                "year": y,
                "share_price": _round(end_price, 2),
                "annual_dividend_per_share": _round(annual_div_per_share, 4),
                "shares": _round(shares, 4),
                "contributions_this_year": _round(contributions_this_year, 2),
                "total_contributions": _round(total_contributions, 2),
                "gross_dividend_this_year": _round(gross_div_this_year, 2),
                "net_dividend_this_year": _round(net_div_this_year, 2),
                "cumulative_net_dividends": _round(cumulative_net_dividends, 2),
                "equity_value": _round(equity_value, 2),
                "unreinvested_cash": _round(unreinvested_cash, 2),
                "portfolio_value": _round(portfolio_value, 2),
                "real_portfolio_value": _round(real_portfolio_value, 2),
                "monthly_net_dividend": _round(net_div_this_year / 12.0, 2),
                "yield_on_cost_pct": _round(yoc, 2),
            }
        )

    return rows


def simulate_drip(
    initial_investment: float = 10000.0,
    share_price: float = 28.0,
    annual_yield_pct: float = 3.8,
    payouts_per_year: int = 4,
    years: int = 20,
    periodic_contribution: float = 500.0,
    contribution_frequency: str = "monthly",
    dividend_growth_pct: float = 7.0,
    price_appreciation_pct: float = 5.0,
    reinvest_dividends: bool = True,
    tax_rate_pct: float = 15.0,
    inflation_rate_pct: float = 0.0,
) -> Dict[str, Any]:
    on_rows = _run_drip_trajectory(
        initial_investment,
        share_price,
        annual_yield_pct,
        payouts_per_year,
        years,
        periodic_contribution,
        contribution_frequency,
        dividend_growth_pct,
        price_appreciation_pct,
        True,
        tax_rate_pct,
        inflation_rate_pct,
    )
    off_rows = _run_drip_trajectory(
        initial_investment,
        share_price,
        annual_yield_pct,
        payouts_per_year,
        years,
        periodic_contribution,
        contribution_frequency,
        dividend_growth_pct,
        price_appreciation_pct,
        False,
        tax_rate_pct,
        inflation_rate_pct,
    )
    active = on_rows if reinvest_dividends else off_rows
    merged = []
    for idx, row in enumerate(active):
        merged.append(
            {
                **row,
                "drip_on_portfolio_value": on_rows[idx]["portfolio_value"],
                "drip_off_portfolio_value": off_rows[idx]["portfolio_value"],
                "drip_on_annual_net_dividend": on_rows[idx]["net_dividend_this_year"],
                "drip_off_annual_net_dividend": off_rows[idx]["net_dividend_this_year"],
            }
        )
    last = merged[-1]
    on_last = on_rows[-1]
    off_last = off_rows[-1]
    return {
        "starting_shares": _round(initial_investment / max(0.01, share_price), 4),
        "ending_shares": last["shares"],
        "total_contributions": last["total_contributions"],
        "ending_portfolio_value": last["portfolio_value"],
        "ending_real_portfolio_value": last["real_portfolio_value"],
        "total_net_dividends": last["cumulative_net_dividends"],
        "final_year_net_dividend": last["net_dividend_this_year"],
        "final_year_monthly_net_dividend": last["monthly_net_dividend"],
        "final_yield_on_cost_pct": last["yield_on_cost_pct"],
        "drip_advantage_value": _round(on_last["portfolio_value"] - off_last["portfolio_value"], 2),
        "drip_advantage_annual_income": _round(
            on_last["net_dividend_this_year"] - off_last["net_dividend_this_year"], 2
        ),
        "rows": merged,
    }


# ---------------------------------------------------------------------------
# 2. IRS Rule 19a-1 ROC Tax & Cost-Basis Engine (matches src/lib/roc-tax-engine.ts)
# ---------------------------------------------------------------------------

def simulate_roc_tax(
    initial_investment: float = 100000.0,
    annual_yield_pct: float = 14.0,
    roc_pct: float = 95.0,
    ordinary_tax_rate_pct: float = 24.0,
    ltcg_tax_rate_pct: float = 15.0,
    years: int = 12,
    price_appreciation_pct: float = 0.0,
    non_roc_is_qualified: bool = False,
) -> Dict[str, Any]:
    initial_investment = _clamp(initial_investment, 100.0, 1e8)
    annual_yield_pct = _clamp(annual_yield_pct, 0.0, 200.0)
    roc_pct = _clamp(roc_pct, 0.0, 100.0)
    ordinary_tax_rate_pct = _clamp(ordinary_tax_rate_pct, 0.0, 50.0)
    ltcg_tax_rate_pct = _clamp(ltcg_tax_rate_pct, 0.0, 40.0)
    years = int(round(_clamp(years, 1, 25)))
    price_appreciation_pct = _clamp(price_appreciation_pct, -30.0, 30.0)
    non_roc_tax_rate_pct = ltcg_tax_rate_pct if non_roc_is_qualified else ordinary_tax_rate_pct

    portfolio_value = initial_investment
    remaining_basis = initial_investment
    total_gross = 0.0
    total_current_tax = 0.0
    total_ordinary_tax = 0.0
    year_basis_hits_zero: Optional[int] = None
    rows: List[Dict[str, Any]] = []

    for year in range(1, years + 1):
        gross_dist = portfolio_value * (annual_yield_pct / 100.0)
        raw_roc = gross_dist * (roc_pct / 100.0)
        non_roc = gross_dist - raw_roc

        roc_applied = min(remaining_basis, raw_roc)
        excess_roc_ltcg = max(0.0, raw_roc - roc_applied)
        remaining_basis = max(0.0, remaining_basis - roc_applied)

        if remaining_basis <= 0.005 and year_basis_hits_zero is None and raw_roc > 0.0:
            remaining_basis = 0.0
            year_basis_hits_zero = year

        current_tax = (
            non_roc * (non_roc_tax_rate_pct / 100.0)
            + excess_roc_ltcg * (ltcg_tax_rate_pct / 100.0)
        )
        ordinary_tax = gross_dist * (ordinary_tax_rate_pct / 100.0)
        annual_saved = ordinary_tax - current_tax

        total_gross += gross_dist
        total_current_tax += current_tax
        total_ordinary_tax += ordinary_tax

        end_portfolio = max(0.0, portfolio_value * (1.0 + price_appreciation_pct / 100.0))
        eff_rate = (current_tax / gross_dist * 100.0) if gross_dist > 0 else 0.0

        rows.append(
            {
                "year": year,
                "portfolio_value": _round(end_portfolio, 2),
                "gross_distribution": _round(gross_dist, 2),
                "roc_applied_to_basis": _round(roc_applied, 2),
                "excess_roc_ltcg": _round(excess_roc_ltcg, 2),
                "non_roc_distribution": _round(non_roc, 2),
                "current_tax_paid": _round(current_tax, 2),
                "ordinary_benchmark_tax": _round(ordinary_tax, 2),
                "annual_tax_saved": _round(annual_saved, 2),
                "ending_cost_basis": _round(remaining_basis, 2),
                "effective_current_tax_rate_pct": _round(eff_rate, 1),
            }
        )
        portfolio_value = end_portfolio

    ending_portfolio = _round(portfolio_value, 2)
    ending_basis = _round(remaining_basis, 2)
    deferred_ltcg_on_sale = _round(
        max(0.0, ending_portfolio - ending_basis) * (ltcg_tax_rate_pct / 100.0), 2
    )
    ordinary_ltcg_on_sale = _round(
        max(0.0, ending_portfolio - initial_investment) * (ltcg_tax_rate_pct / 100.0), 2
    )
    cumulative_saved = _round(total_ordinary_tax - total_current_tax, 2)
    net_advantage_if_sold = _round(
        (total_ordinary_tax + ordinary_ltcg_on_sale) - (total_current_tax + deferred_ltcg_on_sale),
        2,
    )
    y1 = rows[0]
    y1_after_tax = _round(((y1["gross_distribution"] - y1["current_tax_paid"]) / initial_investment) * 100.0, 2)
    ord_y1_after_tax = _round(annual_yield_pct * (1.0 - ordinary_tax_rate_pct / 100.0), 2)

    return {
        "total_gross_distributions": _round(total_gross, 2),
        "total_current_tax_paid": _round(total_current_tax, 2),
        "total_ordinary_benchmark_tax": _round(total_ordinary_tax, 2),
        "cumulative_current_tax_saved": cumulative_saved,
        "ending_cost_basis": ending_basis,
        "ending_portfolio_value": ending_portfolio,
        "year_basis_hits_zero": year_basis_hits_zero,
        "deferred_ltcg_tax_on_sale": deferred_ltcg_on_sale,
        "ordinary_ltcg_tax_on_sale": ordinary_ltcg_on_sale,
        "net_tax_advantage_if_held": cumulative_saved,
        "net_tax_advantage_if_sold": net_advantage_if_sold,
        "year1_after_tax_yield_pct": y1_after_tax,
        "ordinary_year1_after_tax_yield_pct": ord_y1_after_tax,
        "rows": rows,
    }


# ---------------------------------------------------------------------------
# 3. Split-Only Adjustment & Anti-Double-Counting Backtest (src/lib/eodhd-splits.ts)
# ---------------------------------------------------------------------------

def parse_split_ratio(split_str: str) -> Optional[float]:
    if not split_str:
        return None
    sep = "/" if "/" in split_str else ":" if ":" in split_str else None
    if not sep:
        return None
    parts = [p.strip() for p in split_str.split(sep)]
    if len(parts) != 2:
        return None
    try:
        num, den = float(parts[0]), float(parts[1])
    except ValueError:
        return None
    if not (math.isfinite(num) and math.isfinite(den)) or num <= 0 or den <= 0:
        return None
    return num / den


def apply_splits_to_eod_closes(
    eod_rows: Sequence[Dict[str, Any]],
    splits: Sequence[Dict[str, str]],
) -> List[Dict[str, Any]]:
    valid_splits = []
    for s in splits:
        ratio = parse_split_ratio(s.get("split", ""))
        if s.get("date") and ratio is not None and ratio != 1.0:
            valid_splits.append((s["date"], ratio))
    valid_splits.sort(key=lambda x: x[0])

    sorted_rows = sorted(
        [r for r in eod_rows if r.get("date") and float(r["close"]) > 0],
        key=lambda r: r["date"],
    )

    out: List[Dict[str, Any]] = []
    for row in sorted_rows:
        divisor = 1.0
        for sp_date, ratio in valid_splits:
            if row["date"] < sp_date:
                divisor *= ratio
        out.append(
            {
                "date": row["date"],
                "raw_close": float(row["close"]),
                "split_only_close": _round(float(row["close"]) / divisor, 4),
                "adjusted_close": float(row["adjusted_close"])
                if row.get("adjusted_close") not in (None, "")
                else None,
                "dividend": float(row.get("dividend") or 0.0),
            }
        )
    return out


def audit_backtest_double_counting(
    csv_path: Path,
    split_date: str = "2024-10-10",
    split_ratio: str = "3.000000/1.000000",
    initial_investment: float = 10000.0,
) -> Dict[str, Any]:
    """
    Compare a clean split-only DRIP backtest against the common naive bug of
    reinvesting cash dividends on top of dividend-adjusted `adjusted_close` prices.
    """
    with csv_path.open("r", encoding="utf-8", newline="") as f:
        raw_rows = list(csv.DictReader(f))

    adjusted = apply_splits_to_eod_closes(
        raw_rows, [{"date": split_date, "split": split_ratio}] if split_date else []
    )
    if len(adjusted) < 2:
        raise ValueError("Need at least 2 price rows in CSV.")

    # Clean method: buy at split-only close, reinvest cash dividend at split-only close
    clean_shares = initial_investment / adjusted[0]["split_only_close"]
    clean_div_cash = 0.0
    for row in adjusted[1:]:
        if row["dividend"] > 0:
            payout = clean_shares * row["dividend"]
            clean_div_cash += payout
            clean_shares += payout / row["split_only_close"]
    clean_end_value = clean_shares * adjusted[-1]["split_only_close"]

    # Naive buggy method: buy at adjusted_close AND ALSO reinvest cash dividends
    first_adj = adjusted[0]["adjusted_close"]
    last_adj = adjusted[-1]["adjusted_close"]
    if first_adj is None or last_adj is None:
        raise ValueError("CSV must include adjusted_close column to audit double-counting.")
    naive_shares = initial_investment / first_adj
    for row in adjusted[1:]:
        if row["dividend"] > 0:
            payout = naive_shares * row["dividend"]
            naive_shares += payout / row["adjusted_close"]
    naive_end_value = naive_shares * last_adj

    # Total-return cross-check using adjusted_close ratio alone (no extra reinvestment)
    adj_ratio_end_value = initial_investment * (last_adj / first_adj)

    overstatement = naive_end_value - clean_end_value
    overstatement_pct = (overstatement / clean_end_value * 100.0) if clean_end_value > 0 else 0.0

    return {
        "rows_processed": len(adjusted),
        "split_applied": f"{split_date} ({split_ratio})",
        "initial_investment": _round(initial_investment, 2),
        "start_raw_close": adjusted[0]["raw_close"],
        "start_split_only_close": adjusted[0]["split_only_close"],
        "end_split_only_close": adjusted[-1]["split_only_close"],
        "clean_drip_ending_value": _round(clean_end_value, 2),
        "adjusted_close_total_return_check": _round(adj_ratio_end_value, 2),
        "naive_double_counted_ending_value": _round(naive_end_value, 2),
        "overstatement_dollars": _round(overstatement, 2),
        "overstatement_pct": _round(overstatement_pct, 2),
        "total_dividends_reinvested": _round(clean_div_cash, 2),
    }


# ---------------------------------------------------------------------------
# 4. Yield on Cost & Crossover Engine (matches src/lib/yoc-engine.ts)
# ---------------------------------------------------------------------------

def simulate_yoc(
    cost_basis_per_share: float = 28.0,
    current_share_price: float = 28.0,
    current_annual_dividend: float = 1.06,
    shares: float = 1000.0,
    dividend_growth_pct: float = 10.0,
    price_appreciation_pct: float = 5.0,
    tax_rate_pct: float = 15.0,
    reinvest_dividends: bool = True,
    years: int = 20,
    compare_flat_yield_pct: float = 9.0,
    compare_tax_rate_pct: float = 24.0,
) -> Dict[str, Any]:
    cost_basis = _clamp(cost_basis_per_share, 0.01, 1e5)
    curr_price = _clamp(current_share_price, 0.01, 1e5)
    curr_div = _clamp(current_annual_dividend, 0.0, 1e4)
    shares0 = _clamp(shares, 0.01, 1e7)
    dgr = _clamp(dividend_growth_pct, -10.0, 25.0)
    price_g = _clamp(price_appreciation_pct, -15.0, 25.0)
    tax = _clamp(tax_rate_pct, 0.0, 50.0)
    years = int(round(_clamp(years, 1, 30)))
    cmp_yield = _clamp(compare_flat_yield_pct, 0.0, 40.0)
    cmp_tax = _clamp(compare_tax_rate_pct, 0.0, 50.0)

    original_cost = cost_basis * shares0
    market_val = curr_price * shares0
    curr_yoc = _round((curr_div / cost_basis) * 100.0, 2)

    sh = shares0
    cmp_cap = market_val
    cum_net = 0.0
    year_to_10: Optional[int] = 0 if curr_yoc >= 10.0 else None
    crossover: Optional[int] = None
    rows: List[Dict[str, Any]] = []

    for y in range(1, years + 1):
        dps = curr_div * ((1.0 + dgr / 100.0) ** (y - 1))
        px = curr_price * ((1.0 + price_g / 100.0) ** y)
        gross = sh * dps
        net = gross * (1.0 - tax / 100.0)
        cum_net += net

        yoc_no = (dps / cost_basis) * 100.0
        yoc_drip = (gross / original_cost) * 100.0

        cmp_net = cmp_cap * (cmp_yield / 100.0) * (1.0 - cmp_tax / 100.0)
        active_yoc = yoc_drip if reinvest_dividends else yoc_no

        if year_to_10 is None and active_yoc >= 10.0:
            year_to_10 = y
        if crossover is None and cmp_yield > 0 and net >= cmp_net:
            crossover = y

        rows.append(
            {
                "year": y,
                "dividend_per_share": _round(dps, 4),
                "share_price": _round(px, 2),
                "shares": _round(sh, 2),
                "yoc_no_drip_pct": _round(yoc_no, 2),
                "yoc_with_drip_pct": _round(yoc_drip, 2),
                "annual_net_dividend": _round(net, 2),
                "compare_annual_net_dividend": _round(cmp_net, 2),
                "cumulative_net_dividends": _round(cum_net, 2),
            }
        )
        if reinvest_dividends and px > 0:
            sh += net / px
            cmp_cap += cmp_net

    last = rows[-1]
    return {
        "original_cost_basis": _round(original_cost, 2),
        "current_yoc_pct": curr_yoc,
        "ending_yoc_no_drip_pct": last["yoc_no_drip_pct"],
        "ending_yoc_with_drip_pct": last["yoc_with_drip_pct"],
        "ending_annual_net_dividend": last["annual_net_dividend"],
        "year_to_10pct_yoc": year_to_10,
        "crossover_year": crossover,
        "rows": rows,
    }


# ---------------------------------------------------------------------------
# CLI Entrypoint
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="dividend_verify.py",
        description="Zero-dependency DRIP, Rule 19a-1 ROC Tax, Split-Adjusted Backtest & YoC Verifier (stockdividendcalc.com)",
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    # drip
    d = sub.add_parser("drip", help="Simulate multi-year DRIP compounding vs DRIP OFF")
    d.add_argument("--initial", type=float, default=10000.0)
    d.add_argument("--price", type=float, default=28.0)
    d.add_argument("--yield-pct", type=float, default=3.8)
    d.add_argument("--payouts", type=int, default=4, choices=[1, 2, 4, 12, 52])
    d.add_argument("--years", type=int, default=20)
    d.add_argument("--contrib", type=float, default=500.0)
    d.add_argument("--contrib-freq", default="monthly", choices=["weekly", "monthly", "quarterly", "annual"])
    d.add_argument("--div-growth", type=float, default=7.0)
    d.add_argument("--price-growth", type=float, default=5.0)
    d.add_argument("--tax", type=float, default=15.0)
    d.add_argument("--inflation", type=float, default=0.0)
    d.add_argument("--no-drip", action="store_true")
    d.add_argument("--json", action="store_true")

    # roc
    r = sub.add_parser("roc", help="Simulate IRS Rule 19a-1 ROC cost-basis reduction to $0")
    r.add_argument("--profile", type=Path, help="Optional JSON profile file")
    r.add_argument("--initial", type=float, default=100000.0)
    r.add_argument("--yield-pct", type=float, default=14.0)
    r.add_argument("--roc-pct", type=float, default=95.0)
    r.add_argument("--ordinary-tax", type=float, default=24.0)
    r.add_argument("--ltcg-tax", type=float, default=15.0)
    r.add_argument("--years", type=int, default=12)
    r.add_argument("--price-growth", type=float, default=0.0)
    r.add_argument("--non-roc-qualified", action="store_true")
    r.add_argument("--json", action="store_true")

    # splits
    s = sub.add_parser("splits", help="Verify split-only adjustment & DRIP double-counting trap")
    s.add_argument("csv_file", type=Path, help="Path to EOD CSV with date,close,adjusted_close,dividend")
    s.add_argument("--split-date", default="2024-10-10")
    s.add_argument("--split-ratio", default="3.000000/1.000000")
    s.add_argument("--initial", type=float, default=10000.0)
    s.add_argument("--json", action="store_true")

    # yoc
    y = sub.add_parser("yoc", help="Project Yield on Cost & after-tax crossover year")
    y.add_argument("--cost-basis", type=float, default=28.0)
    y.add_argument("--price", type=float, default=28.0)
    y.add_argument("--annual-div", type=float, default=1.06)
    y.add_argument("--shares", type=float, default=1000.0)
    y.add_argument("--div-growth", type=float, default=10.0)
    y.add_argument("--price-growth", type=float, default=5.0)
    y.add_argument("--tax", type=float, default=15.0)
    y.add_argument("--years", type=int, default=20)
    y.add_argument("--compare-yield", type=float, default=9.0)
    y.add_argument("--compare-tax", type=float, default=24.0)
    y.add_argument("--no-drip", action="store_true")
    y.add_argument("--json", action="store_true")

    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)

    if args.cmd == "drip":
        res = simulate_drip(
            initial_investment=args.initial,
            share_price=args.price,
            annual_yield_pct=args.yield_pct,
            payouts_per_year=args.payouts,
            years=args.years,
            periodic_contribution=args.contrib,
            contribution_frequency=args.contrib_freq,
            dividend_growth_pct=args.div_growth,
            price_appreciation_pct=args.price_growth,
            reinvest_dividends=not args.no_drip,
            tax_rate_pct=args.tax,
            inflation_rate_pct=args.inflation,
        )
        if args.json:
            print(json.dumps(res, indent=2))
        else:
            print(f"Ending Portfolio Value : ${res['ending_portfolio_value']:,.2f}")
            print(f"Total Contributions    : ${res['total_contributions']:,.2f}")
            print(f"Total Net Dividends    : ${res['total_net_dividends']:,.2f}")
            print(f"Final-Year Net Income  : ${res['final_year_net_dividend']:,.2f}/yr (${res['final_year_monthly_net_dividend']:,.2f}/mo)")
            print(f"Final Yield on Cost    : {res['final_yield_on_cost_pct']:.2f}%")
            print(f"DRIP ON vs OFF Bonus   : +${res['drip_advantage_value']:,.2f} value | +${res['drip_advantage_annual_income']:,.2f}/yr income")
        return 0

    if args.cmd == "roc":
        kwargs: Dict[str, Any] = {
            "initial_investment": args.initial,
            "annual_yield_pct": args.yield_pct,
            "roc_pct": args.roc_pct,
            "ordinary_tax_rate_pct": args.ordinary_tax,
            "ltcg_tax_rate_pct": args.ltcg_tax,
            "years": args.years,
            "price_appreciation_pct": args.price_growth,
            "non_roc_is_qualified": args.non_roc_qualified,
        }
        if args.profile:
            data = json.loads(args.profile.read_text(encoding="utf-8"))
            kwargs.update(data)
        res = simulate_roc_tax(**kwargs)
        if args.json:
            print(json.dumps(res, indent=2))
        else:
            print(f"Year Cost Basis Hits $0: Year {res['year_basis_hits_zero']}" if res["year_basis_hits_zero"] else "Year Cost Basis Hits $0: Not reached")
            print(f"Ending Cost Basis      : ${res['ending_cost_basis']:,.2f}")
            print(f"Year-1 After-Tax Yield : {res['year1_after_tax_yield_pct']:.2f}% (vs {res['ordinary_year1_after_tax_yield_pct']:.2f}% ordinary)")
            print(f"Current Tax Saved (Hold): ${res['net_tax_advantage_if_held']:,.2f}")
            print(f"Deferred LTCG on Sale  : ${res['deferred_ltcg_tax_on_sale']:,.2f}")
            print(f"Net Advantage If Sold  : ${res['net_tax_advantage_if_sold']:,.2f}")
        return 0

    if args.cmd == "splits":
        res = audit_backtest_double_counting(
            csv_path=args.csv_file,
            split_date=args.split_date,
            split_ratio=args.split_ratio,
            initial_investment=args.initial,
        )
        if args.json:
            print(json.dumps(res, indent=2))
        else:
            print(f"Split Applied                 : {res['split_applied']}")
            print(f"Start Close (Raw -> SplitOnly): ${res['start_raw_close']:.2f} -> ${res['start_split_only_close']:.4f}")
            print(f"Clean Split-Only DRIP Value   : ${res['clean_drip_ending_value']:,.2f}")
            print(f"Adjusted-Close Total Return   : ${res['adjusted_close_total_return_check']:,.2f}")
            print(f"Naive Double-Counted Value    : ${res['naive_double_counted_ending_value']:,.2f} (+${res['overstatement_dollars']:,.2f} / +{res['overstatement_pct']:.2f}% error)")
        return 0

    if args.cmd == "yoc":
        res = simulate_yoc(
            cost_basis_per_share=args.cost_basis,
            current_share_price=args.price,
            current_annual_dividend=args.annual_div,
            shares=args.shares,
            dividend_growth_pct=args.div_growth,
            price_appreciation_pct=args.price_growth,
            tax_rate_pct=args.tax,
            reinvest_dividends=not args.no_drip,
            years=args.years,
            compare_flat_yield_pct=args.compare_yield,
            compare_tax_rate_pct=args.compare_tax,
        )
        if args.json:
            print(json.dumps(res, indent=2))
        else:
            print(f"Current YoC            : {res['current_yoc_pct']:.2f}%")
            print(f"Ending YoC (No DRIP)   : {res['ending_yoc_no_drip_pct']:.2f}%")
            print(f"Ending YoC (With DRIP) : {res['ending_yoc_with_drip_pct']:.2f}%")
            print(f"Year Reaching 10% YoC  : Year {res['year_to_10pct_yoc']}" if res["year_to_10pct_yoc"] is not None else "Year Reaching 10% YoC  : Not reached")
            print(f"After-Tax Crossover Yr : Year {res['crossover_year']}" if res["crossover_year"] is not None else "After-Tax Crossover Yr : Not reached")
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
