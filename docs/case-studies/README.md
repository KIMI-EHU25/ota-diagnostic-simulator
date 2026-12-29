# Engineering case studies

Three problems that were found while this project was built. Each page tells the first design, the assumption that proved incorrect, how it was noticed, the correction and what remains open. All data are synthetic.

| Case study | Question | Corrected in |
|---|---|---|
| [A number that said too much](event-numbering.md) | If hidden rows are filtered out, is their existence hidden too? | v0.2.0-beta.2 |
| [Refused, and carried out all the same](incomplete-requests.md) | Can a command be stored although the client was told "400"? | v0.2.0-beta.2 |
| ["Nothing found" is not "normal"](nothing-found-is-not-normal.md) | What may a diagnosis say when no rule fires? | v0.2.0-beta.2 |

## What can be repeated, and what cannot

Each page separates two kinds of evidence.

- **Publicly reproducible:** tests in this repository. The hosted checks run them, and anybody can run them.
- **Private, independent review experiments:** measurements with tools that are not published. Their figures are stated with the commits on which they were made, but cannot be reproduced from the repository alone.

The public tests of all three pages, from the root of the repository. The second command needs the programs of PostgreSQL 16 on the `PATH` and starts its own temporary database:

```bash
uv sync --frozen
./scripts/test-db.sh uv run --frozen pytest backend/tests/test_assessment_table.py backend/tests/test_assessment_rules.py backend/tests/integration/test_public_numbering.py backend/tests/integration/test_technician_equivalence.py backend/tests/integration/test_http_limits_and_answers.py::test_a_command_with_an_announced_but_incomplete_body_never_runs
```

[Project README](../../README.md)
