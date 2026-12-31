# StockDividendCalc — Open-Source DRIP, Split-Adjusted Backtest & ROC Tax Verifier

[![CI](https://github.com/parrolab/stockdividendcalc.com/actions/workflows/ci.yml/badge.svg)](https://github.com/parrolab/stockdividendcalc.com/actions/workflows/ci.yml)
[![Python 3.9+](https://img.shields.io/badge/python-3.9%2B-blue.svg)](https://www.python.org/)
[![Zero Dependencies](https://img.shields.io/badge/dependencies-0%20(stdlib%20only)-brightgreen.svg)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/license-MIT-lightgrey.svg)](LICENSE)

Zero-dependency Python 3.9+ CLI and automated test suite for verifying US dividend & high-yield ETF math — companion reference implementation to the formulas documented at **[StockDividendCalc.com/methodology](https://stockdividendcalc.com/methodology)**.

Every calculation runs offline with the Python standard library — no API keys, no `pip` dependencies, no accounts, and strict exit codes (`0 = success`, `2 = invalid input / overflow / I/O error`).

---

## 3 Common Dividend-Calculation Pitfalls Audited by This CLI

1. **Double-Counting DRIP on `adjusted_close`**: A common backtesting bug downloads dividend-adjusted `adjusted_close` prices *and then* reinvests cash dividends on top — double-counting every payout. Our `splits` command isolates **split-only closes** (supporting forward splits like SCHD's October 10, 2024 3-for-1 split, reverse splits like `1:5`, multi-split histories via repeatable `--split`, and both `--dividend-basis split-adjusted` and `unadjusted` CSVs) and isolates the exact dividend double-counting error against the `adjusted_close` total-return benchmark.
2. **Ignoring Rule 19a-1 Return of Capital (ROC) Cost-Basis Reset**: Options-income ETFs such as `QQQI`, `SPYI`, and `XDTE` report substantial estimated Return of Capital (ROC) on Section 19a-1 notices, which reduces cost basis dollar-for-dollar until basis hits **$0** (after which further ROC is taxed as long-term capital gains). Our `roc` command pinpoints the exact year cost basis reaches `$0`, compares hold-vs-sell tax impact against 100% ordinary-income ELN funds (`JEPQ` / `JEPI`), and explicitly reports capital gain/loss on sale (both without loss-harvesting offset and with full LTCG loss offset).
3. **Flattening Weekly / Monthly Payout Grids**: Weekly-paying ETFs (`52` payouts/yr, e.g. `MSTY` / `XDTE`) with monthly DCA contributions do not compound identically to quarterly payers (`4` payouts/yr). Our `drip` command runs an exact 52-step weekly or 12-step monthly grid with DRIP-ON vs. DRIP-OFF counterfactuals, symmetric half-away-from-zero financial rounding (`Decimal` `ROUND_HALF_UP`), and strict IEEE-754 overflow guards.

---

## 10-Second Quickstart

Run directly as a standalone script (no install needed):

```bash
git clone https://github.com/parrolab/stockdividendcalc.com.git
cd stockdividendcalc.com

# Run the full 32-test unit, extreme ETF hell-scenario, and 2,000-case seeded fuzzer suite
python3 -m unittest discover -v
```

Or install cleanly with `pipx`, `uvx`, or `pip` (0 third-party dependencies):

```bash
pipx install git+https://github.com/parrolab/stockdividendcalc.com.git
# or: pip install --no-deps .

dividend-verify --version
dividend-verify roc --profile samples/qqqi_vs_jepq_roc_profile.json
```

### 1. Simulate IRS Rule 19a-1 ROC Cost Basis to `$0` (`QQQI` vs `JEPQ` profile)

```bash
python3 dividend_verify.py roc --profile samples/qqqi_vs_jepq_roc_profile.json
```

Exact output on the bundled synthetic profile (`$100,000`, `14%` yield, `95%` ROC, `24%` ordinary vs `15%` LTCG, `12` years, `0%` price growth):

- **Year Cost Basis Hits `$0`**: `Year 8` (`$93,100.00` applied in Years 1–7; `$6,900.00` finishes basis in Year 8 and `$6,400.00` excess ROC is taxed at 15% LTCG)
- **Year-1 After-Tax Yield**: `13.83%` (vs `10.64%` for a 100% ordinary-income fund)
- **Current Tax Saved (Hold)**: `$29,364.00`
- **Deferred LTCG on Sale (if sold at original `$100,000` value)**: `$15,000.00`
- **Net Advantage If Sold**: `$14,364.00`

Explicit CLI flags override `--profile` values:

```bash
python3 dividend_verify.py roc --profile samples/qqqi_vs_jepq_roc_profile.json --years 5 --ordinary-tax 32
```

### 2. Audit SCHD 3-for-1 Split Adjustment & the DRIP Double-Counting Trap

```bash
python3 dividend_verify.py splits samples/schd_3for1_split_sample.csv
```

Exact output on the bundled synthetic 3-for-1 split series (`2024-10-10`, `3.000000/1.000000`, `--dividend-basis split-adjusted`):

- **Start Close (`Raw -> SplitOnly`)**: `$75.00 -> $25.0000`
- **Clean Split-Only DRIP Value**: `$12,646.78`
- **Adjusted-Close Total Return Check**: `$12,723.40` (within `0.60%` of clean split-only DRIP)
- **Naive Double-Counted Value**: `$13,699.69` (**`+$976.29` / `+7.67%`** pure double-counting error vs the `adjusted_close` total-return benchmark; **`+$1,052.92` / `+8.33%`** vs clean split-only DRIP)

Multi-split or raw unadjusted dividend CSVs are also supported:

```bash
python3 dividend_verify.py splits my_eod.csv \
  --split 2020-08-31=4/1 \
  --split 2024-10-10=3/1 \
  --dividend-basis unadjusted \
  --json
```

### 3. Simulate Multi-Year DRIP Compounding (Quarterly, Monthly, or 52-Week ETFs)

```bash
# 20-year quarterly dividend grower with $500/mo DCA and 15% qualified tax
python3 dividend_verify.py drip --initial 10000 --price 28 --yield-pct 3.8 --payouts 4 --years 20 --contrib 500 --div-growth 7 --price-growth 5 --tax 15

# 5-year weekly-paying ETF (52 payouts/yr) with monthly DCA
python3 dividend_verify.py drip --initial 25000 --price 50 --yield-pct 20 --payouts 52 --years 5 --contrib 200 --div-growth 0 --price-growth 0 --tax 22
```

### 4. Yield on Cost (YoC) & After-Tax Crossover Year

```bash
python3 dividend_verify.py yoc --cost-basis 28 --price 28 --annual-div 1.06 --shares 1000 --div-growth 10 --tax 15 --compare-yield 9 --compare-tax 24 --years 25
```

Add `--json` to any subcommand for strict RFC 8259 JSON (`allow_nan=False`) with full year-by-year schedules.

---

## CLI Reference

| Subcommand | Purpose | Key Flags |
| :--- | :--- | :--- |
| `drip` | Multi-year DRIP ON vs OFF compounding | `--initial`, `--price`, `--yield-pct`, `--payouts {1,2,4,12,52}`, `--years`, `--contrib`, `--contrib-freq {weekly,monthly,quarterly,annual}`, `--div-growth`, `--price-growth`, `--tax`, `--inflation`, `--no-drip`, `--json` |
| `roc` | IRS Rule 19a-1 ROC cost-basis reduction to `$0` | `--profile <json>`, `--initial`, `--yield-pct`, `--roc-pct`, `--ordinary-tax`, `--ltcg-tax`, `--years`, `--price-growth`, `--non-roc-qualified` / `--non-roc-ordinary`, `--json` |
| `splits <csv>` | Split-only price adjustment & DRIP double-count audit | `--split-date`, `--split-ratio`, `--split YYYY-MM-DD=NUM/DEN` (repeatable), `--dividend-basis {split-adjusted,unadjusted}`, `--initial`, `--json` |
| `yoc` | Yield on Cost & after-tax crossover year | `--cost-basis`, `--price`, `--annual-div`, `--shares`, `--div-growth`, `--price-growth`, `--tax`, `--years`, `--compare-yield`, `--compare-tax`, `--no-drip`, `--json` |

---

## Scope & Honest Limitations

- **Synthetic verification fixtures**: Sample CSV/JSON files in `samples/` are deterministic verification profiles for math reproducibility, not investment or tax advice.
- **Rule 19a-1 vs. Form 1099-DIV**: Rule 19a-1 ROC percentages are mid-year book-basis estimates; actual tax character is finalized annually on **Form 1099-DIV**. State taxes, NIIT (3.8%), and multi-lot wash-sale / capital-loss carryforward limits ($3,000/yr ordinary offset cap) are outside scope — consult a CPA for personal tax filing.
- **Dividend column units in `splits`**: By default (`--dividend-basis split-adjusted`), the CSV `dividend` column is expected to be split-adjusted per post-split share (matching EODHD `value` and Yahoo Finance downloads). Pass `--dividend-basis unadjusted` if your CSV contains raw pre-split nominal dividends.
- **Strict input validation**: Invalid dates (non-ISO `YYYY-MM-DD` or non-existent calendar dates), malformed split ratios, negative/zero prices, unknown JSON profile keys, oversized inputs (>1 MiB JSON / >10 MiB CSV), and IEEE-754 numerical overflows fail loudly with exit code `2` instead of silently clamping or emitting `NaN`/`Infinity`.

---

## License & Companion Project

MIT License — see [LICENSE](LICENSE). Security vulnerability reporting instructions are in [SECURITY.md](SECURITY.md).

This repository is a standalone, offline MIT-licensed Python CLI implementing the DRIP, Rule 19a-1 ROC tax, split-only backtest, and Yield on Cost formulas. It is maintained alongside a separate closed-source web companion, **[StockDividendCalc.com](https://stockdividendcalc.com/)**, which provides interactive browser charts, local broker CSV portfolio imports (Fidelity / Schwab / Vanguard / Robinhood), and daily split-adjusted EOD snapshots across 30 US ETFs and dividend stocks (`SCHD`, `QQQI`, `JEPQ`, `JEPI`, `SPYI`, `XDTE`, `MSTY`, `O`, `VYM`, `VIG`, and more):

- [StockDividendCalc.com — DRIP & Dividend Calculator](https://stockdividendcalc.com/)
- [DripCalc Alternative (2026)](https://stockdividendcalc.com/dripcalc-alternative)
- [ROC Dividend Tax Calculator](https://stockdividendcalc.com/roc-dividend-tax-calculator)
- [Weekly Dividend ETF Calculator](https://stockdividendcalc.com/weekly-dividend-etf-calculator)
- [Calculation Methodology & Data Sources](https://stockdividendcalc.com/methodology)
