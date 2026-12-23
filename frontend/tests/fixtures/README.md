# Engine outcome fixtures

`engine_cases.json` is generated from real simulation + diagnostic engine runs, not written
by hand. Regenerate it from the repository root with:

```bash
uv run --frozen python frontend/tests/fixtures/generate_engine_cases.py
```

It covers a transfer/display freeze with missing reports, a network outage at 450 s, an
after-download stage, and completion with no finding or with an open finding. The fixture
stays under tests; nothing is copied to `public/`.
