# Contributing

## Setup

1. Install Python 3.12 or newer.
2. Run `python3 -m venv .venv` and `source .venv/bin/activate`.
3. Run `pip install -e ".[dev]"`.
4. Run `cp .env.example .env` and fill in your values.
5. Run `python -m receptionist`.

## Checks

Run these before you open a pull request. CI runs the same steps.

```bash
ruff check .
ruff format --check .
mypy receptionist tests
python scripts/lint_prose.py
pytest
pip-audit
```

`pytest` runs on SQLite, and two tests are skipped there because they need a real Postgres server: they start eight app instances at once and check that the tables are created without a race. To run every test, start a database and set `TEST_DATABASE_URL`, for example `TEST_DATABASE_URL=postgresql://postgres:postgres@localhost:5432/receptionist_test pytest`. Nothing is skipped then. CI runs the suite both ways. The tests drop and recreate the app tables in that database. The suite needs no Sent key and no language model key.

The prose check fails on dashes, stock marketing words, "not just X but Y" phrasing, placeholder names and bold-label bullets. It is a local pattern check and not a statistical AI detector. Add `lint-prose: ignore` to a line that has to stay as it is.

## Pull requests

- Make one change per pull request.
- Explain why the change is needed, not only what it does.
- Keep the existing style: typed Python that passes `mypy --strict`, no comments unless they are needed, and plain wording in docs and UI text.
- Change the system prompt in `receptionist/prompt.txt` only together with a test, and try it with `python -m receptionist.cli chat`.

## Reporting security issues

Open a private security advisory on GitHub. Do not file a public issue that contains credentials or phone numbers.
