#!/usr/bin/env python3
"""
stockdividendcalc.com — Open-Source Dividend, Split-Adjusted Backtest & ROC Tax Verifier

Zero-dependency Python 3.9+ reference implementation matching the core math engines
documented on https://stockdividendcalc.com/methodology:
  1. drip   — Multi-year DRIP compounding & DRIP-ON vs DRIP-OFF counterfactual (1/2/4/12/52 payouts/yr)
  2. roc    — IRS Rule 19a-1 Return of Capital (ROC) cost-basis reduction to $0 & deferred LTCG simulator
  3. splits — Forward/reverse split-only price adjustment (e.g. SCHD 3-for-1) & DRIP double-count audit
  4. yoc    — Yield on Cost (YoC) projection & dividend-growth vs flat-yield after-tax crossover

License: MIT
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import io
import json
import math
import re
import sys
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP, localcontext
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

__version__ = "1.0.1"

# 12 evenly distributed week numbers in a 52-week year for monthly DCA on weekly-paying ETFs
MONTHLY_CONTRIBUTION_WEEKS = frozenset({4, 9, 13, 17, 22, 26, 30, 35, 39, 43, 48, 52})
VALID_PAYOUTS = (1, 2, 4, 12, 52)
VALID_CONTRIB_FREQS = ("weekly", "monthly", "quarterly", "annual")
VALID_DIVIDEND_BASES = ("split-adjusted", "unadjusted")

MAX_PROFILE_BYTES = 1 * 1024 * 1024  # 1 MiB
MAX_CSV_BYTES = 10 * 1024 * 1024  # 10 MiB
MAX_CSV_ROWS = 200_000

_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")

_ROC_PROFILE_SCHEMA: Dict[str, str] = {
    "initial_investment": "float",
    "annual_yield_pct": "float",
    "roc_pct": "float",
    "ordinary_tax_rate_pct": "float",
    "ltcg_tax_rate_pct": "float",
    "years": "int",
    "price_appreciation_pct": "float",
    "non_roc_is_qualified": "bool",
}


def _sanitize_terminal_text(text: str) -> str:
    """Strip ASCII/C1 control characters (including ANSI/OSC escapes) before printing."""
    return _CONTROL_CHAR_RE.sub("?", str(text))


MAX_FINANCIAL_MAGNITUDE = 1e30


def _round(value: float, decimals: int = 2) -> float:
    """Symmetric half-away-from-zero financial rounding with strict finiteness check."""
    if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value):
        raise ValueError(f"Cannot round non-finite value: {value!r}")
    if abs(value) > MAX_FINANCIAL_MAGNITUDE:
        raise ValueError(
            "Simulation overflowed finite financial bounds; reduce years or growth/yield rates."
        )
    quant = Decimal("1").scaleb(-decimals)
    try:
        with localcontext() as ctx:
            ctx.prec = 50
            rounded = float(Decimal(str(value)).quantize(quant, rounding=ROUND_HALF_UP))
    except InvalidOperation as exc:
        raise ValueError(f"Numerical precision overflow rounding value: {value!r}") from exc
    return 0.0 if rounded == 0.0 else rounded


def _require_finite(name: str, value: float) -> float:
    if not math.isfinite(value) or abs(value) > MAX_FINANCIAL_MAGNITUDE:
        raise ValueError(
            f"Simulation overflowed finite numerical bounds at {name}; "
            "reduce years or growth/yield rates."
        )
    return value


def _validate_float(name: str, value: Any, low: float, high: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number (got {value!r}).")
    fval = float(value)
    if not math.isfinite(fval):
        raise ValueError(f"{name} must be finite (got {value!r}).")
    if fval < low or fval > high:
        raise ValueError(f"{name} must be between {low} and {high} (got {fval}).")
    return fval


def _validate_int(name: str, value: Any, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer (got {value!r}).")
    if value < low or value > high:
        raise ValueError(f"{name} must be between {low} and {high} (got {value}).")
    return value


def _validate_bool(name: str, value: Any) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{name} must be a boolean (got {value!r}).")
    return value


def _parse_iso_date(raw: str, label: str = "date") -> Tuple[dt.date, str]:
    if not isinstance(raw, str):
        raise ValueError(f"Invalid {label}: expected YYYY-MM-DD string.")
    cleaned = raw.strip()
    if not _ISO_DATE_RE.match(cleaned):
        raise ValueError(
            f"Invalid {label} {_sanitize_terminal_text(cleaned)!r}: expected zero-padded ISO YYYY-MM-DD."
        )
    try:
        parsed = dt.date.fromisoformat(cleaned)
    except ValueError as exc:
        raise ValueError(
            f"Invalid calendar {label} {_sanitize_terminal_text(cleaned)!r}."
        ) from exc
    return parsed, cleaned


def _parse_csv_float(raw: Any, field: str, line_no: int, *, required: bool = True) -> Optional[float]:
    if raw is None:
        if required:
            raise ValueError(f"Line {line_no}: missing required numeric field '{field}'.")
        return None
    text = str(raw).strip()
    if text == "":
        if required:
            raise ValueError(f"Line {line_no}: empty required numeric field '{field}'.")
        return None
    try:
        val = float(text)
    except ValueError as exc:
        raise ValueError(
            f"Line {line_no}: invalid number for '{field}': {_sanitize_terminal_text(text)!r}."
        ) from exc
    if not math.isfinite(val):
        raise ValueError(f"Line {line_no}: non-finite number for '{field}': {text!r}.")
    return val


def _read_text_bounded(path: Path, max_bytes: int, label: str) -> str:
    if path.is_dir():
        raise ValueError(f"{label} path is a directory, not a file: {_sanitize_terminal_text(str(path))}")
    with path.open("rb") as f:
        raw = f.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise ValueError(
            f"{label} exceeds maximum supported size ({max_bytes // (1024 * 1024)} MiB)."
        )
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError(f"{label} is not valid UTF-8 text.") from exc


# ---------------------------------------------------------------------------
# 1. DRIP Compounding Engine (matches src/lib/drip-engine.ts)
# ---------------------------------------------------------------------------

def _run_drip_trajectory(
    initial_investment: float,
    share_price0: float,
    yield_pct: float,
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
    div_growth = dividend_growth_pct / 100.0
    price_growth = price_appreciation_pct / 100.0
    tax_keep = 1.0 - tax_rate_pct / 100.0
    inflation = inflation_rate_pct / 100.0

    base_annual_div = share_price0 * (yield_pct / 100.0)
    steps_per_year = 52 if (payouts_per_year == 52 or contribution_frequency == "weekly") else 12

    shares = initial_investment / share_price0
    total_contributions = initial_investment
    unreinvested_cash = 0.0
    cumulative_net_dividends = 0.0
    rows: List[Dict[str, Any]] = []

    for y in range(1, years + 1):
        try:
            annual_div_per_share = base_annual_div * ((1.0 + div_growth) ** (y - 1))
        except OverflowError as exc:
            raise ValueError("Dividend growth overflowed finite bounds.") from exc
        _require_finite("annual_dividend_per_share", annual_div_per_share)
        payout_per_share = annual_div_per_share / payouts_per_year

        contributions_this_year = 0.0
        gross_div_this_year = 0.0
        net_div_this_year = 0.0

        for step in range(1, steps_per_year + 1):
            t = (y - 1) + (step / steps_per_year)
            try:
                raw_price = share_price0 * ((1.0 + price_growth) ** t)
            except OverflowError as exc:
                raise ValueError("Share price growth overflowed finite bounds.") from exc
            current_price = max(0.01, _require_finite("current_price", raw_price))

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
                shares = _require_finite("shares", shares + contrib / current_price)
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
                is_payout = (step % (12 // payouts_per_year) == 0)

            if is_payout and payout_per_share > 0.0:
                gross_div = _require_finite("gross_div", shares * payout_per_share)
                net_div = _require_finite("net_div", gross_div * tax_keep)
                gross_div_this_year = _require_finite("gross_div_this_year", gross_div_this_year + gross_div)
                net_div_this_year = _require_finite("net_div_this_year", net_div_this_year + net_div)
                cumulative_net_dividends = _require_finite(
                    "cumulative_net_dividends", cumulative_net_dividends + net_div
                )
                if reinvest:
                    shares = _require_finite("shares", shares + net_div / current_price)
                else:
                    unreinvested_cash = _require_finite("unreinvested_cash", unreinvested_cash + net_div)

        try:
            end_price = max(0.01, _require_finite("end_price", share_price0 * ((1.0 + price_growth) ** y)))
        except OverflowError as exc:
            raise ValueError("End share price overflowed finite bounds.") from exc
        equity_value = _require_finite("equity_value", shares * end_price)
        portfolio_value = _require_finite("portfolio_value", equity_value + unreinvested_cash)
        real_portfolio_value = _require_finite(
            "real_portfolio_value", portfolio_value / ((1.0 + inflation) ** y)
        )
        yoc = (
            _require_finite("yield_on_cost_pct", gross_div_this_year / total_contributions * 100.0)
            if total_contributions > 0
            else 0.0
        )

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
    init_inv = _validate_float("initial_investment", initial_investment, 0.0, 1e9)
    px0 = _validate_float("share_price", share_price, 0.01, 1e6)
    yld = _validate_float("annual_yield_pct", annual_yield_pct, 0.0, 300.0)
    if isinstance(payouts_per_year, bool) or payouts_per_year not in VALID_PAYOUTS:
        raise ValueError(f"payouts_per_year must be one of {VALID_PAYOUTS} (got {payouts_per_year!r}).")
    yrs = _validate_int("years", years, 1, 50)
    contrib = _validate_float("periodic_contribution", periodic_contribution, 0.0, 1e7)
    if contribution_frequency not in VALID_CONTRIB_FREQS:
        raise ValueError(
            f"contribution_frequency must be one of {VALID_CONTRIB_FREQS} (got {contribution_frequency!r})."
        )
    div_g = _validate_float("dividend_growth_pct", dividend_growth_pct, -50.0, 50.0)
    px_g = _validate_float("price_appreciation_pct", price_appreciation_pct, -50.0, 50.0)
    reinvest = _validate_bool("reinvest_dividends", reinvest_dividends)
    tax = _validate_float("tax_rate_pct", tax_rate_pct, 0.0, 60.0)
    infl = _validate_float("inflation_rate_pct", inflation_rate_pct, 0.0, 25.0)

    on_rows = _run_drip_trajectory(
        init_inv, px0, yld, payouts_per_year, yrs, contrib, contribution_frequency, div_g, px_g, True, tax, infl
    )
    off_rows = _run_drip_trajectory(
        init_inv, px0, yld, payouts_per_year, yrs, contrib, contribution_frequency, div_g, px_g, False, tax, infl
    )
    active = on_rows if reinvest else off_rows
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
        "starting_shares": _round(init_inv / px0, 4),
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
    init_inv = _validate_float("initial_investment", initial_investment, 100.0, 1e8)
    yld = _validate_float("annual_yield_pct", annual_yield_pct, 0.0, 200.0)
    roc = _validate_float("roc_pct", roc_pct, 0.0, 100.0)
    ord_tax = _validate_float("ordinary_tax_rate_pct", ordinary_tax_rate_pct, 0.0, 50.0)
    ltcg_tax = _validate_float("ltcg_tax_rate_pct", ltcg_tax_rate_pct, 0.0, 40.0)
    yrs = _validate_int("years", years, 1, 25)
    px_g = _validate_float("price_appreciation_pct", price_appreciation_pct, -30.0, 30.0)
    non_roc_qual = _validate_bool("non_roc_is_qualified", non_roc_is_qualified)
    non_roc_tax_rate_pct = ltcg_tax if non_roc_qual else ord_tax

    portfolio_value = init_inv
    remaining_basis = init_inv
    total_gross = 0.0
    total_current_tax = 0.0
    total_ordinary_tax = 0.0
    year_basis_hits_zero: Optional[int] = None
    rows: List[Dict[str, Any]] = []

    for year in range(1, yrs + 1):
        gross_dist = portfolio_value * (yld / 100.0)
        raw_roc = gross_dist * (roc / 100.0)
        non_roc = gross_dist - raw_roc

        roc_applied = min(remaining_basis, raw_roc)
        excess_roc_ltcg = max(0.0, raw_roc - roc_applied)
        remaining_basis = max(0.0, remaining_basis - roc_applied)

        if remaining_basis <= 0.005 and year_basis_hits_zero is None and raw_roc > 0.0:
            remaining_basis = 0.0
            year_basis_hits_zero = year

        current_tax = (
            non_roc * (non_roc_tax_rate_pct / 100.0)
            + excess_roc_ltcg * (ltcg_tax / 100.0)
        )
        ordinary_tax = gross_dist * (ord_tax / 100.0)
        annual_saved = ordinary_tax - current_tax

        total_gross += gross_dist
        total_current_tax += current_tax
        total_ordinary_tax += ordinary_tax

        end_portfolio = max(0.0, portfolio_value * (1.0 + px_g / 100.0))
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

    roc_sale_gain_loss = _round(ending_portfolio - ending_basis, 2)
    ord_sale_gain_loss = _round(ending_portfolio - init_inv, 2)
    capital_loss_omitted = roc_sale_gain_loss < 0.0 or ord_sale_gain_loss < 0.0

    # No-loss-offset baseline (matches web simulator): capital gains taxed at LTCG; losses floored at $0 tax
    deferred_ltcg_on_sale = _round(max(0.0, roc_sale_gain_loss) * (ltcg_tax / 100.0), 2)
    ordinary_ltcg_on_sale = _round(max(0.0, ord_sale_gain_loss) * (ltcg_tax / 100.0), 2)

    # Full LTCG loss-offset comparison (values capital losses at LTCG rate for complete sale parity)
    roc_sale_tax_with_loss_offset = roc_sale_gain_loss * (ltcg_tax / 100.0)
    ord_sale_tax_with_loss_offset = ord_sale_gain_loss * (ltcg_tax / 100.0)

    cumulative_saved = _round(total_ordinary_tax - total_current_tax, 2)
    net_advantage_if_sold = _round(
        (total_ordinary_tax + ordinary_ltcg_on_sale) - (total_current_tax + deferred_ltcg_on_sale),
        2,
    )
    net_advantage_if_sold_with_loss_offset = _round(
        (total_ordinary_tax + ord_sale_tax_with_loss_offset)
        - (total_current_tax + roc_sale_tax_with_loss_offset),
        2,
    )

    y1 = rows[0]
    y1_after_tax = _round(((y1["gross_distribution"] - y1["current_tax_paid"]) / init_inv) * 100.0, 2)
    ord_y1_after_tax = _round(yld * (1.0 - ord_tax / 100.0), 2)

    return {
        "total_gross_distributions": _round(total_gross, 2),
        "total_current_tax_paid": _round(total_current_tax, 2),
        "total_ordinary_benchmark_tax": _round(total_ordinary_tax, 2),
        "cumulative_current_tax_saved": cumulative_saved,
        "ending_cost_basis": ending_basis,
        "ending_portfolio_value": ending_portfolio,
        "year_basis_hits_zero": year_basis_hits_zero,
        "roc_capital_gain_or_loss_on_sale": roc_sale_gain_loss,
        "ordinary_capital_gain_or_loss_on_sale": ord_sale_gain_loss,
        "capital_loss_tax_benefit_omitted": capital_loss_omitted,
        "deferred_ltcg_tax_on_sale": deferred_ltcg_on_sale,
        "ordinary_ltcg_tax_on_sale": ordinary_ltcg_on_sale,
        "net_tax_advantage_if_held": cumulative_saved,
        "net_tax_advantage_if_sold": net_advantage_if_sold,
        "net_tax_advantage_if_sold_with_loss_offset": net_advantage_if_sold_with_loss_offset,
        "year1_after_tax_yield_pct": y1_after_tax,
        "ordinary_year1_after_tax_yield_pct": ord_y1_after_tax,
        "rows": rows,
    }


def load_roc_profile(profile_path: Path) -> Dict[str, Any]:
    """Load and strictly validate a JSON ROC profile file."""
    text = _read_text_bounded(profile_path, MAX_PROFILE_BYTES, "Profile file")
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Profile JSON parse error at line {exc.lineno}, col {exc.colno}: {exc.msg}") from exc
    if not isinstance(data, dict):
        raise ValueError("Profile JSON must be an object mapping parameter names to values.")

    unknown = sorted(set(data.keys()) - set(_ROC_PROFILE_SCHEMA.keys()))
    if unknown:
        safe_keys = ", ".join(_sanitize_terminal_text(k) for k in unknown)
        raise ValueError(f"Profile JSON contains unknown key(s): {safe_keys}")

    validated: Dict[str, Any] = {}
    for key, val in data.items():
        expected = _ROC_PROFILE_SCHEMA[key]
        if expected == "bool":
            validated[key] = _validate_bool(key, val)
        elif expected == "int":
            if isinstance(val, bool) or not isinstance(val, int):
                raise ValueError(f"Profile field '{key}' must be an integer (got {val!r}).")
            validated[key] = val
        else:
            if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val):
                raise ValueError(f"Profile field '{key}' must be a finite number (got {val!r}).")
            validated[key] = float(val)
    return validated


# ---------------------------------------------------------------------------
# 3. Split-Only Adjustment & Anti-Double-Counting Backtest (src/lib/eodhd-splits.ts)
# ---------------------------------------------------------------------------

def parse_split_ratio(split_str: str) -> Optional[float]:
    if not isinstance(split_str, str) or not split_str.strip():
        return None
    cleaned = split_str.strip()
    has_slash = "/" in cleaned
    has_colon = ":" in cleaned
    if has_slash == has_colon:  # neither or both
        return None
    sep = "/" if has_slash else ":"
    parts = [p.strip() for p in cleaned.split(sep)]
    if len(parts) != 2 or not parts[0] or not parts[1]:
        return None
    try:
        num, den = float(parts[0]), float(parts[1])
    except ValueError:
        return None
    if not (math.isfinite(num) and math.isfinite(den)) or num <= 0.0 or den <= 0.0:
        return None
    ratio = num / den
    return ratio if math.isfinite(ratio) and ratio > 0.0 else None


def _parse_cli_split_spec(spec: str) -> Tuple[str, str]:
    """Parse repeatable CLI `--split YYYY-MM-DD=NUM/DEN`."""
    if "=" not in spec:
        raise ValueError(
            f"Invalid --split {_sanitize_terminal_text(spec)!r}: expected YYYY-MM-DD=NUM/DEN."
        )
    date_part, ratio_part = spec.split("=", 1)
    _, iso_date = _parse_iso_date(date_part, "split date")
    ratio = parse_split_ratio(ratio_part)
    if ratio is None or ratio == 1.0:
        raise ValueError(
            f"Invalid split ratio {_sanitize_terminal_text(ratio_part)!r}: expected positive ratio != 1 (e.g. 3/1 or 1:5)."
        )
    return iso_date, ratio_part.strip()


def apply_splits_to_eod_closes(
    eod_rows: Sequence[Dict[str, Any]],
    splits: Sequence[Dict[str, str]],
    *,
    dividend_basis: str = "split-adjusted",
) -> List[Dict[str, Any]]:
    if dividend_basis not in VALID_DIVIDEND_BASES:
        raise ValueError(
            f"dividend_basis must be one of {VALID_DIVIDEND_BASES} (got {dividend_basis!r})."
        )

    valid_splits: List[Tuple[dt.date, str, float]] = []
    for idx, s in enumerate(splits, start=1):
        if not isinstance(s, dict):
            raise ValueError(f"Split #{idx} must be a dict with 'date' and 'split' keys.")
        sp_date, sp_iso = _parse_iso_date(str(s.get("date", "")), f"split #{idx} date")
        sp_str = str(s.get("split", "")).strip()
        ratio = parse_split_ratio(sp_str)
        if ratio is None or ratio == 1.0:
            raise ValueError(
                f"Invalid split #{idx} ratio {_sanitize_terminal_text(sp_str)!r}: "
                "expected positive ratio != 1 (e.g. 3/1 or 1:5)."
            )
        valid_splits.append((sp_date, sp_iso, ratio))
    valid_splits.sort(key=lambda x: x[0])

    parsed_rows: List[Tuple[dt.date, str, float, Optional[float], float]] = []
    seen_dates = set()
    for idx, r in enumerate(eod_rows, start=2):  # CSV line 1 is header
        d_obj, d_iso = _parse_iso_date(str(r.get("date", "")), f"row {idx} date")
        if d_iso in seen_dates:
            raise ValueError(f"Line {idx}: duplicate date {d_iso!r} in price series.")
        seen_dates.add(d_iso)

        close_val = _parse_csv_float(r.get("close"), "close", idx, required=True)
        assert close_val is not None
        if close_val <= 0.0:
            raise ValueError(f"Line {idx}: 'close' must be positive (got {close_val}).")

        adj_val = _parse_csv_float(r.get("adjusted_close"), "adjusted_close", idx, required=False)
        if adj_val is not None and adj_val <= 0.0:
            raise ValueError(f"Line {idx}: 'adjusted_close' must be positive (got {adj_val}).")

        div_val = _parse_csv_float(r.get("dividend"), "dividend", idx, required=False)
        if div_val is None:
            div_val = 0.0
        if div_val < 0.0:
            raise ValueError(f"Line {idx}: 'dividend' cannot be negative (got {div_val}).")

        parsed_rows.append((d_obj, d_iso, close_val, adj_val, div_val))

    parsed_rows.sort(key=lambda x: x[0])

    out: List[Dict[str, Any]] = []
    for d_obj, d_iso, close_val, adj_val, div_val in parsed_rows:
        divisor = 1.0
        for sp_date, _, ratio in valid_splits:
            if d_obj < sp_date:
                divisor *= ratio
        split_close = close_val / divisor
        if not math.isfinite(split_close) or split_close <= 0.0:
            raise ValueError(f"Split-adjusted close underflowed/overflowed on {d_iso}.")
        effective_div = (div_val / divisor) if dividend_basis == "unadjusted" else div_val
        out.append(
            {
                "date": d_iso,
                "raw_close": close_val,
                "split_only_close": _round(split_close, 4),
                "split_only_close_exact": split_close,
                "adjusted_close": adj_val,
                "dividend": _round(effective_div, 6),
                "dividend_exact": effective_div,
            }
        )
    return out


def audit_backtest_double_counting(
    csv_path: Path,
    split_date: str = "2024-10-10",
    split_ratio: str = "3.000000/1.000000",
    initial_investment: float = 10000.0,
    *,
    splits: Optional[Sequence[Dict[str, str]]] = None,
    dividend_basis: str = "split-adjusted",
) -> Dict[str, Any]:
    """
    Compare a clean split-only DRIP backtest against the common naive bug of
    reinvesting cash dividends on top of dividend-adjusted `adjusted_close` prices.
    """
    init_inv = _validate_float("initial_investment", initial_investment, 1.0, 1e9)
    if dividend_basis not in VALID_DIVIDEND_BASES:
        raise ValueError(
            f"dividend_basis must be one of {VALID_DIVIDEND_BASES} (got {dividend_basis!r})."
        )

    split_list: List[Dict[str, str]] = []
    if splits is not None:
        split_list = list(splits)
    elif split_date and split_date.strip():
        split_list = [{"date": split_date.strip(), "split": split_ratio.strip()}]

    csv_text = _read_text_bounded(csv_path, MAX_CSV_BYTES, "CSV file")
    reader = csv.DictReader(io.StringIO(csv_text, newline=""))
    if not reader.fieldnames:
        raise ValueError("CSV file is empty or missing a header row.")
    normalized_headers = {h.strip() for h in reader.fieldnames if h is not None}
    for req_col in ("date", "close", "adjusted_close"):
        if req_col not in normalized_headers:
            raise ValueError(f"CSV is missing required column '{req_col}'.")

    raw_rows: List[Dict[str, Any]] = []
    for row in reader:
        if len(raw_rows) >= MAX_CSV_ROWS:
            raise ValueError(f"CSV exceeds maximum supported row count ({MAX_CSV_ROWS}).")
        cleaned_row = {k.strip(): v for k, v in row.items() if k is not None}
        if not any(str(v or "").strip() for v in cleaned_row.values()):
            continue  # skip completely blank trailing lines
        raw_rows.append(cleaned_row)

    adjusted = apply_splits_to_eod_closes(raw_rows, split_list, dividend_basis=dividend_basis)
    if len(adjusted) < 2:
        raise ValueError("Need at least 2 valid price rows in CSV.")

    for row in adjusted:
        if row["adjusted_close"] is None:
            raise ValueError(
                f"Row {row['date']}: missing 'adjusted_close' value required for double-count audit."
            )

    # Clean method: buy at split-only close, reinvest cash dividend at split-only close
    clean_shares = init_inv / adjusted[0]["split_only_close_exact"]
    clean_div_cash = 0.0
    for row in adjusted[1:]:
        if row["dividend_exact"] > 0.0:
            payout = clean_shares * row["dividend_exact"]
            clean_div_cash += payout
            clean_shares += payout / row["split_only_close_exact"]
    clean_end_value = _require_finite(
        "clean_drip_ending_value", clean_shares * adjusted[-1]["split_only_close_exact"]
    )

    # Naive buggy method: buy at adjusted_close AND ALSO reinvest cash dividends
    first_adj = adjusted[0]["adjusted_close"]
    last_adj = adjusted[-1]["adjusted_close"]
    assert first_adj is not None and last_adj is not None
    naive_shares = init_inv / first_adj
    for row in adjusted[1:]:
        if row["dividend_exact"] > 0.0:
            payout = naive_shares * row["dividend_exact"]
            naive_shares += payout / row["adjusted_close"]
    naive_end_value = _require_finite("naive_double_counted_ending_value", naive_shares * last_adj)

    # Total-return cross-check using adjusted_close ratio alone (no extra reinvestment)
    adj_ratio_end_value = _require_finite(
        "adjusted_close_total_return_check", init_inv * (last_adj / first_adj)
    )

    # Pure dividend double-counting error: naive_end_value - adj_ratio_end_value (guaranteed 0 when divs == 0)
    overstatement_vs_bench = naive_end_value - adj_ratio_end_value
    overstatement_vs_bench_pct = (
        (overstatement_vs_bench / adj_ratio_end_value * 100.0) if adj_ratio_end_value > 0.0 else 0.0
    )

    # Difference vs clean split-only DRIP (includes any adjusted_close vs split-only series tracking delta)
    overstatement_vs_clean = naive_end_value - clean_end_value
    overstatement_vs_clean_pct = (
        (overstatement_vs_clean / clean_end_value * 100.0) if clean_end_value > 0.0 else 0.0
    )
    benchmark_tracking_diff_pct = (
        abs(clean_end_value - adj_ratio_end_value) / adj_ratio_end_value * 100.0
        if adj_ratio_end_value > 0.0
        else 0.0
    )

    warnings: List[str] = []
    if benchmark_tracking_diff_pct > 2.0:
        warnings.append(
            f"Clean split-only DRIP (${_round(clean_end_value, 2):,.2f}) diverges from "
            f"adjusted_close total-return benchmark (${_round(adj_ratio_end_value, 2):,.2f}) "
            f"by {_round(benchmark_tracking_diff_pct, 2):.2f}%. Check split schedule, "
            f"--dividend-basis ({dividend_basis}), or missing dividend rows."
        )

    split_applied_label = (
        ", ".join(f"{s['date']} ({s['split']})" for s in split_list) if split_list else "none"
    )

    return {
        "rows_processed": len(adjusted),
        "split_applied": split_applied_label,
        "dividend_basis": dividend_basis,
        "initial_investment": _round(init_inv, 2),
        "start_raw_close": adjusted[0]["raw_close"],
        "start_split_only_close": adjusted[0]["split_only_close"],
        "end_split_only_close": adjusted[-1]["split_only_close"],
        "clean_drip_ending_value": _round(clean_end_value, 2),
        "adjusted_close_total_return_check": _round(adj_ratio_end_value, 2),
        "naive_double_counted_ending_value": _round(naive_end_value, 2),
        "overstatement_dollars": _round(overstatement_vs_bench, 2),
        "overstatement_pct": _round(overstatement_vs_bench_pct, 2),
        "overstatement_vs_clean_dollars": _round(overstatement_vs_clean, 2),
        "overstatement_vs_clean_pct": _round(overstatement_vs_clean_pct, 2),
        "benchmark_tracking_diff_pct": _round(benchmark_tracking_diff_pct, 2),
        "total_dividends_reinvested": _round(clean_div_cash, 2),
        "warnings": warnings,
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
    cost_basis = _validate_float("cost_basis_per_share", cost_basis_per_share, 0.01, 1e5)
    curr_price = _validate_float("current_share_price", current_share_price, 0.01, 1e5)
    curr_div = _validate_float("current_annual_dividend", current_annual_dividend, 0.0, 1e4)
    shares0 = _validate_float("shares", shares, 0.01, 1e7)
    dgr = _validate_float("dividend_growth_pct", dividend_growth_pct, -10.0, 25.0)
    price_g = _validate_float("price_appreciation_pct", price_appreciation_pct, -15.0, 25.0)
    tax = _validate_float("tax_rate_pct", tax_rate_pct, 0.0, 50.0)
    reinvest = _validate_bool("reinvest_dividends", reinvest_dividends)
    yrs = _validate_int("years", years, 1, 30)
    cmp_yield = _validate_float("compare_flat_yield_pct", compare_flat_yield_pct, 0.0, 40.0)
    cmp_tax = _validate_float("compare_tax_rate_pct", compare_tax_rate_pct, 0.0, 50.0)

    original_cost = cost_basis * shares0
    market_val = curr_price * shares0
    curr_yoc = _round((curr_div / cost_basis) * 100.0, 2)

    active_shares = shares0
    drip_shares = shares0  # Independent DRIP-ON counterfactual even when reinvest=False
    cmp_cap = market_val
    cum_net = 0.0
    year_to_10: Optional[int] = 0 if curr_yoc >= 10.0 else None
    crossover: Optional[int] = None
    rows: List[Dict[str, Any]] = []

    for y in range(1, yrs + 1):
        dps = _require_finite("dividend_per_share", curr_div * ((1.0 + dgr / 100.0) ** (y - 1)))
        px = _require_finite("share_price", curr_price * ((1.0 + price_g / 100.0) ** y))

        active_gross = _require_finite("active_gross", active_shares * dps)
        active_net = _require_finite("active_net", active_gross * (1.0 - tax / 100.0))
        cum_net = _require_finite("cumulative_net_dividends", cum_net + active_net)

        drip_gross = _require_finite("drip_gross", drip_shares * dps)
        drip_net = _require_finite("drip_net", drip_gross * (1.0 - tax / 100.0))

        yoc_no = _require_finite("yoc_no_drip_pct", (dps / cost_basis) * 100.0)
        yoc_drip = _require_finite("yoc_with_drip_pct", (drip_gross / original_cost) * 100.0)

        cmp_net = _require_finite("compare_annual_net_dividend", cmp_cap * (cmp_yield / 100.0) * (1.0 - cmp_tax / 100.0))
        active_yoc = yoc_drip if reinvest else yoc_no

        if year_to_10 is None and active_yoc >= 10.0:
            year_to_10 = y
        if crossover is None and cmp_yield > 0.0 and active_net >= cmp_net:
            crossover = y

        rows.append(
            {
                "year": y,
                "dividend_per_share": _round(dps, 4),
                "share_price": _round(px, 2),
                "shares": _round(active_shares, 2),
                "yoc_no_drip_pct": _round(yoc_no, 2),
                "yoc_with_drip_pct": _round(yoc_drip, 2),
                "annual_net_dividend": _round(active_net, 2),
                "compare_annual_net_dividend": _round(cmp_net, 2),
                "cumulative_net_dividends": _round(cum_net, 2),
            }
        )
        if px > 0.0:
            drip_shares = _require_finite("drip_shares", drip_shares + drip_net / px)
            if reinvest:
                active_shares = _require_finite("active_shares", active_shares + active_net / px)
                cmp_cap = _require_finite("compare_capital", cmp_cap + cmp_net)

    last = rows[-1]
    return {
        "original_cost_basis": _round(original_cost, 2),
        "current_yoc_pct": curr_yoc,
        "reinvest_dividends": reinvest,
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
        prog="dividend-verify",
        description="Zero-dependency DRIP, Rule 19a-1 ROC Tax, Split-Adjusted Backtest & YoC Verifier (stockdividendcalc.com)",
    )
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)

    # drip
    d = sub.add_parser("drip", help="Simulate multi-year DRIP compounding vs DRIP OFF")
    d.add_argument("--initial", type=float, default=10000.0)
    d.add_argument("--price", type=float, default=28.0)
    d.add_argument("--yield-pct", type=float, default=3.8)
    d.add_argument("--payouts", type=int, default=4, choices=list(VALID_PAYOUTS))
    d.add_argument("--years", type=int, default=20)
    d.add_argument("--contrib", type=float, default=500.0)
    d.add_argument("--contrib-freq", default="monthly", choices=list(VALID_CONTRIB_FREQS))
    d.add_argument("--div-growth", type=float, default=7.0)
    d.add_argument("--price-growth", type=float, default=5.0)
    d.add_argument("--tax", type=float, default=15.0)
    d.add_argument("--inflation", type=float, default=0.0)
    d.add_argument("--no-drip", action="store_true")
    d.add_argument("--json", action="store_true")

    # roc (defaults set to None so explicit CLI flags cleanly override --profile values)
    r = sub.add_parser("roc", help="Simulate IRS Rule 19a-1 ROC cost-basis reduction to $0")
    r.add_argument("--profile", type=Path, help="Optional JSON profile file (overridden by explicit CLI flags)")
    r.add_argument("--initial", type=float, default=None, help="Initial investment in USD (default: 100000.0)")
    r.add_argument("--yield-pct", type=float, default=None, help="Annual distribution yield %% (default: 14.0)")
    r.add_argument("--roc-pct", type=float, default=None, help="Estimated ROC share %% (default: 95.0)")
    r.add_argument("--ordinary-tax", type=float, default=None, help="Ordinary income tax rate %% (default: 24.0)")
    r.add_argument("--ltcg-tax", type=float, default=None, help="Long-term capital gains tax rate %% (default: 15.0)")
    r.add_argument("--years", type=int, default=None, help="Simulation horizon in years (default: 12)")
    r.add_argument("--price-growth", type=float, default=None, help="Annual price appreciation %% (default: 0.0)")
    r.add_argument(
        "--non-roc-qualified",
        dest="non_roc_qualified",
        action="store_true",
        default=None,
        help="Tax non-ROC portion at LTCG/qualified rate",
    )
    r.add_argument(
        "--non-roc-ordinary",
        dest="non_roc_qualified",
        action="store_false",
        help="Tax non-ROC portion at ordinary rate (overrides profile)",
    )
    r.add_argument("--json", action="store_true")

    # splits
    s = sub.add_parser("splits", help="Verify split-only adjustment & DRIP double-counting trap")
    s.add_argument("csv_file", type=Path, help="Path to EOD CSV with date,close,adjusted_close,dividend")
    s.add_argument("--split-date", default="2024-10-10", help="Single split ISO date (pass '' for no split)")
    s.add_argument("--split-ratio", default="3.000000/1.000000", help="Single split ratio (e.g. 3/1 or 1:5)")
    s.add_argument(
        "--split",
        action="append",
        default=None,
        metavar="YYYY-MM-DD=NUM/DEN",
        help="Repeatable split event (overrides --split-date/--split-ratio; supports multi-split histories)",
    )
    s.add_argument(
        "--dividend-basis",
        default="split-adjusted",
        choices=list(VALID_DIVIDEND_BASES),
        help="Whether CSV dividend column is already split-adjusted (EODHD/Yahoo default) or raw unadjusted",
    )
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


def _emit_json(payload: Dict[str, Any]) -> None:
    print(json.dumps(payload, indent=2, allow_nan=False))


def _run_cli(args: argparse.Namespace) -> int:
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
            _emit_json(res)
        else:
            print(f"Ending Portfolio Value : ${res['ending_portfolio_value']:,.2f}")
            print(f"Total Contributions    : ${res['total_contributions']:,.2f}")
            print(f"Total Net Dividends    : ${res['total_net_dividends']:,.2f}")
            print(
                f"Final-Year Net Income  : ${res['final_year_net_dividend']:,.2f}/yr "
                f"(${res['final_year_monthly_net_dividend']:,.2f}/mo)"
            )
            print(f"Final Yield on Cost    : {res['final_yield_on_cost_pct']:.2f}%")
            print(
                f"DRIP ON vs OFF Bonus   : +${res['drip_advantage_value']:,.2f} value | "
                f"+${res['drip_advantage_annual_income']:,.2f}/yr income"
            )
        return 0

    if args.cmd == "roc":
        kwargs: Dict[str, Any] = {
            "initial_investment": 100000.0,
            "annual_yield_pct": 14.0,
            "roc_pct": 95.0,
            "ordinary_tax_rate_pct": 24.0,
            "ltcg_tax_rate_pct": 15.0,
            "years": 12,
            "price_appreciation_pct": 0.0,
            "non_roc_is_qualified": False,
        }
        if args.profile is not None:
            kwargs.update(load_roc_profile(args.profile))

        cli_overrides = {
            "initial_investment": args.initial,
            "annual_yield_pct": args.yield_pct,
            "roc_pct": args.roc_pct,
            "ordinary_tax_rate_pct": args.ordinary_tax,
            "ltcg_tax_rate_pct": args.ltcg_tax,
            "years": args.years,
            "price_appreciation_pct": args.price_growth,
            "non_roc_is_qualified": args.non_roc_qualified,
        }
        for k, v in cli_overrides.items():
            if v is not None:
                kwargs[k] = v

        res = simulate_roc_tax(**kwargs)
        if args.json:
            _emit_json(res)
        else:
            print(
                f"Year Cost Basis Hits $0: Year {res['year_basis_hits_zero']}"
                if res["year_basis_hits_zero"]
                else "Year Cost Basis Hits $0: Not reached"
            )
            print(f"Ending Cost Basis      : ${res['ending_cost_basis']:,.2f}")
            print(
                f"Year-1 After-Tax Yield : {res['year1_after_tax_yield_pct']:.2f}% "
                f"(vs {res['ordinary_year1_after_tax_yield_pct']:.2f}% ordinary)"
            )
            print(f"Current Tax Saved (Hold): ${res['net_tax_advantage_if_held']:,.2f}")
            print(f"Deferred LTCG on Sale  : ${res['deferred_ltcg_tax_on_sale']:,.2f}")
            print(f"Net Advantage If Sold  : ${res['net_tax_advantage_if_sold']:,.2f}")
            if res["capital_loss_tax_benefit_omitted"]:
                print(
                    f"Sale Capital Gain/Loss : ROC ${res['roc_capital_gain_or_loss_on_sale']:+,.2f} "
                    f"vs Ordinary ${res['ordinary_capital_gain_or_loss_on_sale']:+,.2f}"
                )
                print(
                    f"Net Adv. w/ Loss Offset: ${res['net_tax_advantage_if_sold_with_loss_offset']:,.2f} "
                    "(assumes full capital-loss offset at LTCG rate)"
                )
        return 0

    if args.cmd == "splits":
        explicit_splits: Optional[List[Dict[str, str]]] = None
        if args.split is not None:
            explicit_splits = []
            for spec in args.split:
                sp_date, sp_ratio = _parse_cli_split_spec(spec)
                explicit_splits.append({"date": sp_date, "split": sp_ratio})
        res = audit_backtest_double_counting(
            csv_path=args.csv_file,
            split_date=args.split_date,
            split_ratio=args.split_ratio,
            initial_investment=args.initial,
            splits=explicit_splits,
            dividend_basis=args.dividend_basis,
        )
        if args.json:
            _emit_json(res)
        else:
            print(f"Split Applied                 : {_sanitize_terminal_text(res['split_applied'])}")
            print(f"Dividend Basis                : {res['dividend_basis']}")
            print(
                f"Start Close (Raw -> SplitOnly): ${res['start_raw_close']:.2f} -> "
                f"${res['start_split_only_close']:.4f}"
            )
            print(f"Clean Split-Only DRIP Value   : ${res['clean_drip_ending_value']:,.2f}")
            print(f"Adjusted-Close Total Return   : ${res['adjusted_close_total_return_check']:,.2f}")
            print(
                f"Naive Double-Counted Value    : ${res['naive_double_counted_ending_value']:,.2f} "
                f"(+${res['overstatement_dollars']:,.2f} / +{res['overstatement_pct']:.2f}% vs adjusted-close benchmark; "
                f"+${res['overstatement_vs_clean_dollars']:,.2f} / +{res['overstatement_vs_clean_pct']:.2f}% vs clean DRIP)"
            )
            for warn in res["warnings"]:
                print(f"Warning: {_sanitize_terminal_text(warn)}", file=sys.stderr)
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
            _emit_json(res)
        else:
            print(f"Current YoC            : {res['current_yoc_pct']:.2f}%")
            print(f"Ending YoC (No DRIP)   : {res['ending_yoc_no_drip_pct']:.2f}%")
            print(f"Ending YoC (With DRIP) : {res['ending_yoc_with_drip_pct']:.2f}%")
            print(
                f"Year Reaching 10% YoC  : Year {res['year_to_10pct_yoc']}"
                if res["year_to_10pct_yoc"] is not None
                else "Year Reaching 10% YoC  : Not reached"
            )
            print(
                f"After-Tax Crossover Yr : Year {res['crossover_year']}"
                if res["crossover_year"] is not None
                else "After-Tax Crossover Yr : Not reached"
            )
        return 0

    return 2


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return _run_cli(args)
    except BrokenPipeError:
        return 0
    except (ValueError, OSError, csv.Error) as exc:
        print(f"Error: {_sanitize_terminal_text(str(exc))}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
