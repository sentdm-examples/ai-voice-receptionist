# Contributing

## Setup

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env
python -m receptionist
```

Python 3.12 or newer is required. Fill in `.env` first.

## Checks

CI runs these on every pull request.

```bash
ruff check .
ruff format --check .
mypy receptionist tests
python scripts/lint_prose.py
pytest
pip-audit
```

`pytest` runs on SQLite and skips two tests that need a Postgres server. They start eight app instances at once and check that the tables are created without a race. To run them, set `TEST_DATABASE_URL`, for example `TEST_DATABASE_URL=postgresql://postgres:postgres@localhost:5432/receptionist_test pytest`. The tests drop and recreate the app tables in that database. CI runs both ways. The suite needs no Sent key and no model key.

The prose check fails on dashes, stock marketing words, "not just X but Y" phrasing, placeholder names and bold-label bullets. It is a pattern check, not an AI detector. Add `lint-prose: ignore` to a line that has to stay as it is.

## Pull requests

- One change per pull request, with the reason in the description.
- Typed Python that passes `mypy --strict`, comments only where the code cannot say why, and plain wording in docs and UI text.
- Change `receptionist/prompt.txt` only together with a test, and try it with `python -m receptionist.cli chat`.

## Security issues

Open a private security advisory on GitHub. Do not file a public issue that contains credentials or phone numbers.
