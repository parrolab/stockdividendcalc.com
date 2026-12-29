# StockDividendCalc — Open-Source DRIP, Split-Adjusted Backtest & ROC Tax Verifier

Zero-dependency Python 3 reference implementation and automated test suite for verifying US dividend & high-yield ETF math behind **[StockDividendCalc.com](https://stockdividendcalc.com/)**.

Every calculation runs offline with the Python standard library — no API keys, no pip installs, no accounts.

## Why This Verifier Exists (3 Common Dividend Calculator Bugs)

Most free online dividend calculators silently miscalculate real US ETF outcomes in three ways:

1. **Double-Counting DRIP on `adjusted_close`**: Many backtesters download dividend-adjusted `adjusted_close` prices *and then* reinvest cash dividends on top — double-counting every payout and inflating total returns by 5%–30%+. Our `splits` command isolates **split-only closes** (such as SCHD's October 10, 2024 3-for-1 split) and quantifies the exact double-counting error.
2. **Ignoring Rule 19a-1 Return of Capital (ROC) Cost-Basis Reset**: Options-income ETFs such as `QQQI`, `SPYI`, and `XDTE` distribute a high share of estimated Return of Capital (ROC), which reduces cost basis dollar-for-dollar until basis hits **$0** (after which further ROC is taxed as long-term capital gains). Our `roc` command pinpoints the exact year cost basis reaches `$0` and compares hold-vs-sell tax impact against 100% ordinary-income ELN funds (`JEPQ` / `JEPI`).
3. **Flattening Weekly / Monthly Payout Grids**: Weekly-paying ETFs (`52` payouts/yr) with monthly DCA contributions do not compound identically to quarterly payers (`4` payouts/yr). Our `drip` command runs an exact 52-step weekly or 12-step monthly grid with DRIP-ON vs. DRIP-OFF counterfactuals.

---

## Quick Start (Python 3.9+, Zero Dependencies)

```bash
git clone https://github.com/parrolab/stockdividendcalc.com.git
cd stockdividendcalc.com

# Run the full automated verification suite
python3 -m unittest discover -v
```

### 1. Simulate IRS Rule 19a-1 ROC Cost Basis to `$0` (`QQQI` vs `JEPQ` profile)

```bash
python3 dividend_verify.py roc --profile samples/qqqi_vs_jepq_roc_profile.json
```

Example output (`$100,000`, `14%` yield, `95%` ROC, `24%` ordinary vs `15%` LTCG):

- **Year Cost Basis Hits `$0`**: `Year 8` (`$93,100` applied in Years 1–7; `$6,900` finishes basis in Year 8 and `$6,400` excess ROC is taxed at 15% LTCG)
- **Year-1 After-Tax Yield**: `13.83%` (vs `10.64%` for a 100% ordinary-income fund)
- **Deferred LTCG on Sale (if sold at original value)**: `$15,000.00`

### 2. Audit SCHD 3-for-1 Split Adjustment & the DRIP Double-Counting Trap

```bash
python3 dividend_verify.py splits samples/schd_3for1_split_sample.csv
```

Demonstrates on a synthetic 3-for-1 split series (`2024-10-10`, `3.000000/1.000000`) how:
- Converting raw closes (`$75.00` → `$25.00`) into **split-only** prices and reinvesting cash dividends closely matches the `adjusted_close` total-return benchmark;
- Reinvesting cash dividends on top of `adjusted_close` inflates the ending balance by **>7%** over just 2 years.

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

Add `--json` to any subcommand for machine-readable yearly schedules.

---

## Interactive Web Calculators & Methodology

If you prefer visual charts, broker CSV import (Fidelity / Schwab / Vanguard / Robinhood, 100% local in your browser), and 30 pre-loaded US ETFs/stocks (`SCHD`, `QQQI`, `JEPQ`, `JEPI`, `SPYI`, `XDTE`, `MSTY`, `O`, `VYM`, `VIG`, and more):

- **Main Calculator (Free, No Account)**: [StockDividendCalc.com — DRIP & Dividend Calculator](https://stockdividendcalc.com/)
- **Interactive Comparison vs. DripCalc / TrackYourDividends / MarketBeat**: [DripCalc Alternative (2026)](https://stockdividendcalc.com/dripcalc-alternative)
- **Rule 19a-1 ROC Tax Simulator**: [ROC Dividend Tax Calculator](https://stockdividendcalc.com/roc-dividend-tax-calculator)
- **Weekly High-Yield ETF Planner**: [Weekly Dividend ETF Calculator](https://stockdividendcalc.com/weekly-dividend-etf-calculator)
- **Formulas, Data Sources & Limitations**: [Methodology & Disclosure](https://stockdividendcalc.com/methodology)

## Honest Scope & Disclaimer

- All sample CSV/JSON fixtures in `samples/` are synthetic verification profiles for math reproducibility, not investment or tax advice.
- Rule 19a-1 ROC percentages are mid-year fund estimates; actual tax classification is finalized annually on **Form 1099-DIV**. Consult a CPA for personal tax filing.

## License

MIT — see [LICENSE](./LICENSE).
