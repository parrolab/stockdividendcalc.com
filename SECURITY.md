# Security Policy

## Scope

`dividend_verify.py` is an offline, local-only Python 3.9+ CLI using only the Python standard library (zero network client imports, zero telemetry, zero third-party packages).

We treat the following classes of bugs as security or financial-integrity issues:
- Unbounded memory/CPU exhaustion or ReDoS on untrusted CSV or JSON profile inputs
- Terminal control-sequence injection (ANSI / OSC escape sequences) in CLI stdout/stderr
- Non-finite (`NaN` / `Infinity`) or invalid JSON output exiting with status `0`
- Silent acceptance of malformed split schedules, invalid calendar dates, or corrupted price/dividend rows that distort financial verification results
- Unintended local file access or path-handling bugs

## Reporting a Vulnerability

Please report suspected security or financial-integrity issues privately by emailing **contact@stockdividendcalc.com** with:
- A minimal anonymized reproducer (never send personal brokerage statements or PII)
- The exact command and Python version used
- Expected vs. actual output

We aim to acknowledge reports within 48 hours and publish a fix with a regression test once verified.
