# Quickstart: zero to hero
<!-- agent-hint
covers: install, first requests, environment
source: unblock_requests/session.py
generated: no
verify: python ../.github/scripts/check_examples.py
see: transports.md
-->

`unblock_requests` is a `requests.Session` that gets past Cloudflare. If you
have ever written `requests.get(url)`, you already know most of the API.

## 1. Install

```bash
uv venv
source .venv/bin/activate
uv pip install --prerelease=allow "unblock_requests[stealth]"
```

Keep `--prerelease=allow`. Without it you get the last stable release, which can lack features that these pages describe.
To install the package without extras, use `uv pip install --prerelease=allow unblock_requests`.

The `stealth` extra adds `curl_cffi`, which sends the TLS fingerprint of Chrome. Without it, the session sends the request with plain `requests`.

## 2. The one thing to understand

`CloudflareSession` **is** a `requests.Session` (a subclass). It overrides the
one method everything funnels through, `request()`, so `.get()/.post()/.head()`
all keep working and return real `requests.Response` objects:

This example sends one GET to example.com.

```python
import requests
from unblock_requests import CloudflareSession   # alias: Session

session = CloudflareSession()
reply = session.get("https://example.com")
print(reply.status_code, "Example Domain" in reply.text)
print(isinstance(session, requests.Session))
```

```text
200 True
True
```

## 3. Pick how you get through

One kwarg, `mode`, with several values. You usually do not set it directly.
You set `flaresolverr_url` (or nothing) and the right mode gets chosen for
you.

These lines only make sessions. They send no request.

```python
from unblock_requests import CloudflareSession

# Default: curl_cffi Chrome impersonation (needs the stealth extra)
s = CloudflareSession()

# Solve the JS challenge live through a FlareSolverr box (best: fresh data).
# Setting the URL alone selects this mode.
s = CloudflareSession(flaresolverr_url="http://localhost:8191")

# No live request at all: read the Internet Archive (stale, zero infra).
s = CloudflareSession(mode="wayback")

# Try live first, fall back to the archive if blocked.
s = CloudflareSession(flaresolverr_url="http://localhost:8191",
                      wayback_fallback=True)
```

See [transports.md](transports.md) for what each mode does and when to use it.

## 4. Read the archive

This needs no solver. It sends a question to archive.org, then one GET for the copy.

```python
from unblock_requests import CloudflareSession

session = CloudflareSession(mode="wayback")
reply = session.get("https://example.com")
print(reply.status_code, "Example Domain" in reply.text)
print(reply.archive_url is not None)
```

```text
200 True
True
```

A solver at `localhost:8191` gets the live page. This sends one POST to the solver, which loads example.com.

```py
session = CloudflareSession(flaresolverr_url="http://localhost:8191")
reply = session.get("https://example.com")
```

## 5. Configure by environment instead of code

The mode, the solver and browser settings and the two fallbacks can also come from the
environment, under a prefix (default `UNBLOCK_REQUESTS`). [API](api.md#environment-variables)
lists the variables:

```bash
export UNBLOCK_REQUESTS_FLARESOLVERR_URL=http://localhost:8191
export UNBLOCK_REQUESTS_TRANSPORT=wayback        # or curl_cffi / requests / flaresolverr / browserless
export UNBLOCK_REQUESTS_WAYBACK_FALLBACK=1
```

Explicit kwargs always win over the environment. A library that embeds this
package can give each consumer its own namespace through
`env_prefix="MYAPP"`.

## Where next

- [transports.md](transports.md): the modes in depth, plus FlareSolverr setup
- [composition.md](composition.md): stack it with `anon_requests` (rotation + bypass)
- [advanced.md](advanced.md): challenge detection, limits, custom headers, recipes
- [api.md](api.md): every class, kwarg, helper, and the Response contract

---
[← Prev](index.md) · [Home](index.md) · [Next →](transports.md)
