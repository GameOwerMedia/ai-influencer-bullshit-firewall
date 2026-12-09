# Contributing

Thanks for helping. Keep changes small and focused.

1. Open an issue first for anything larger than a fix, so we can agree on the approach.
2. Run the tests: `python -m pip install -r requirements-dev.txt && python -m pytest`.
   If you change the engine's output, regenerate the demo with `python examples/demo.py`.
3. Tests must stay offline: no network, no model, no optional media tools. Mock them.
4. Test fixtures that exercise the audit must be **inert**: strings that only match a pattern,
   never working payloads, real webhooks or real credentials. Assemble secret-shaped strings at
   run time so scanners do not flag the source.
5. Examples use fictional accounts (`acme`), `example.com` and reserved domains. Do not name
   real accounts or repositories as BULLSHIT anywhere in this repository.
6. The engine stays a single file with no required third-party dependencies, and runs on
   Windows, macOS and Linux.
7. Never add code that writes to a social platform or logs in to one.

By contributing you agree that your contribution is licensed under the Apache License 2.0 (inbound = outbound,
section 5 of the license), and that you follow the [Code of Conduct](CODE_OF_CONDUCT.md). The name and logo are
trademarks of the author and are not part of the license: see [TRADEMARKS.md](TRADEMARKS.md).

## Pull requests

- Run the tests first: `python -m pytest`
- Fill in the pull request template; keep the change small and say why it is needed.
- Open an issue first for anything larger than a fix, so the approach can be agreed.
- Be kind: see the [Code of Conduct](CODE_OF_CONDUCT.md).
