# Contributing

Bug reports, documentation fixes and small pull requests are welcome. Please open an issue before starting a large change or a new provider (see [docs/PROVIDERS.md](docs/PROVIDERS.md#contributing-a-provider)).

## Set up

You need Python 3.12 or 3.13. No phone line or cloud account is required for the tests or the demo.

```bash
python3.12 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
make check lint typecheck
python scripts/demo_ui.py   # http://127.0.0.1:8790, password: demo
```

On Ubuntu 24.04 with Asterisk 20 installed, `bash scripts/e2e_asterisk.sh` runs the dialplan scenarios on private loopback ports.

The PostgreSQL record test is skipped unless `TEST_DATABASE_URL` points to a server. It works in a temporary schema and removes it afterwards.

## What CI checks

Every pull request runs lint, type checks, the tests on Python 3.12 and 3.13 with PostgreSQL, the Asterisk scenarios, and security scans of the code, workflows and new dependencies. `ci-ok` passes only when every job in the CI workflow passes.

## Rules for changes

- Do not weaken the safety defaults: AI disclosure, emergency and N11 blocking, recording gated on a played disclosure, and the daily outbound cap.
- Use fictional names and `555-01xx` numbers in code, tests, screenshots and issues. Never paste a real transcript, phone number or key.
- Add a test for new behavior.

Contributions are accepted under the project license, [AGPL-3.0](LICENSE).
