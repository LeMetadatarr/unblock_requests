# unblock_requests
<!-- agent-hint
covers: install, first request
source: pyproject.toml, unblock_requests/session.py
generated: no
verify: python ../.github/scripts/check_examples.py
see: docs/index.md
-->

A subclass of `requests.Session` for sites that block scripts. It can send a request with the TLS fingerprint of Chrome, solve a JavaScript challenge through [FlareSolverr](https://github.com/FlareSolverr/FlareSolverr), render a page through [Browserless](https://www.browserless.io/), or read a copy from the Wayback Machine. The solver, the renderer and the archive are off until you set them.

## Install

```bash
uv venv
source .venv/bin/activate
uv pip install --prerelease=allow "unblock_requests[stealth]"
```

Keep `--prerelease=allow`. Without it you get the last stable release, which can lack features that these pages describe.
To install the package without extras, use `uv pip install --prerelease=allow unblock_requests`.

## Use

This example sends one GET to example.com.

```python
from unblock_requests import CloudflareSession

session = CloudflareSession()
reply = session.get("https://example.com")
print(reply.status_code, "Example Domain" in reply.text)
```

```text
200 True
```

## Documentation

Start at [docs](docs/index.md). The [quickstart](docs/quickstart.md) has the first steps.

You are responsible for the terms of the sites that you request.

## License

Apache-2.0
