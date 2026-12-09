# Security policy

## Reporting a vulnerability

Report security problems privately through the repository's Security tab, using "Report a vulnerability". Do not open a public issue. Expect an answer within a few days.

## Automated checks

- Dependabot opens weekly pull requests for outdated and vulnerable Python packages, GitHub Actions and the Docker base image.
- `pip-audit` runs in CI and fails the build on a known vulnerability in a dependency.
- A dependency review fails a pull request that adds a package with a high severity advisory.
- CodeQL scans the Python and JavaScript code on every push and every week.
- GitHub secret scanning and push protection block committed API keys and signing secrets.
- Ruff, mypy and the prose check run in CI.

## Secrets

The app reads every secret from environment variables. Never commit `.env`. If a key is exposed, rotate it in the Sent dashboard, then update the environment.
