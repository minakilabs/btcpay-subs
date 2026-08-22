# Contributing

## Running the tests

```bash
python3 test_lifecycle.py
```

That is the whole test suite. It uses stdlib `assert` and an in-memory SQLite
database — no pytest, no fixtures, no network, no BTCPay instance required.
Expect `all green` and a zero exit code.

## Rules

- **Standard library only.** No third-party runtime or test dependencies. If a
  change needs a package, it does not belong here.
- **Every test names the behaviour it protects.** If you fix a bug, add a test
  whose name says what breaks without it.
- **Cite issues accurately.** If you reference an upstream issue, quote what it
  actually says and note whether it is open or closed. A citation that
  overstates a report is worse than no citation.
- Keep `service.py` bound to localhost by default.

## Reporting a bug here

Include your Python version, the sequence of API calls, and what the
`/v1/entitlement` response was versus what you expected. A failing test case is
the fastest possible bug report.
