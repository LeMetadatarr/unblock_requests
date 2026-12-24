# Composing with anon_requests (rotation + bypass)
<!-- agent-hint
covers: anon_requests, Tor, rotation on 429
source: unblock_requests/rotation.py, unblock_requests/session.py
generated: no
verify: python ../.github/scripts/check_examples.py
see: proxies.md
-->

`unblock_requests` and [`anon_requests`](https://github.com/LeMetadatarr/anon_requests)
solve orthogonal problems:

| | Concern | Pattern |
|---|---|---|
| `anon_requests` | who you appear to be: rotate IP through proxy pools or Tor | wraps a `requests.Session` |
| `unblock_requests` | how you knock: TLS impersonation, JS challenge, or archive | **is** a `requests.Session` |

Because `unblock_requests` **is** a `requests.Session` and `anon_requests`
**wraps** one, built by a `session_factory`, they stack with no glue code.
Give a `CloudflareSession` as the inner transport, and each rotated request
uses its modes.

## The pattern

Each new rotating session loads public proxy lists, and each of its requests goes through one
of these proxies.

```py
from anon_requests import RotatingProxySession        # rotation wrapper
from unblock_requests import CloudflareSession         # anti-bot transport

session = RotatingProxySession(
    proxy_type="socks5",
    session_factory=lambda: CloudflareSession(
        flaresolverr_url="http://localhost:8191",
    ),
)

# Each call rotates the proxy, and the solver uses it.
html = session.get("https://example.com").text
```

`anon_requests` sets the rotated proxy on `session.proxies` of whatever the
factory returned. `CloudflareSession` honors that:

- `curl_cffi` and `requests` modes use the proxy natively.
- `flaresolverr` mode forwards the proxy URL into FlareSolverr's `proxy`
  field, so the headless browser goes out through the rotated proxy.
- `browserless` mode refuses a GET with a proxy.

[Proxies](proxies.md) has the cases in which a browser connects directly.

## Tor and bypass

`anon_requests` 2.0 does not install `stem`. For Tor, install `anon_requests[tor]`.

```py
from anon_requests import RotatingTorSession
from unblock_requests import CloudflareSession

session = RotatingTorSession(
    session_factory=lambda: CloudflareSession(),   # curl_cffi over Tor
)
```

For FlareSolverr over Tor, FlareSolverr needs the Tor SOCKS proxy reachable
from its container. The curl_cffi transport is the simpler combination.

## Why a factory, not inheritance

Two classes that both override `request()` cannot be combined by subclassing,
because the overrides collide. The wrapper-around-a-subclass model avoids
this: the rotation logic lives in `anon_requests` (wrapping), and the
transport logic lives in `unblock_requests` (the inner Session). One class
owns *when* to swap identity, the other owns *how* to fetch.

## Using either alone

Neither library depends on the other. Use `unblock_requests` by itself for
plain Cloudflare bypass, or `anon_requests` by itself for rotation with stock
`requests`. The `session_factory` default is `requests.Session`.

## Built-in: auto-rotate on rate limit (HTTP 429)

You do not have to wire this composition yourself for the common case of rate
limiting. `CloudflareSession` does it on demand. The behavior is **opt-in**
through an environment variable (off by default; it needs the `[anon]`
extra):

```bash
uv pip install --prerelease=allow "unblock_requests[anon]"
export UNBLOCK_REQUESTS_PROXY_ON_429=1     # or <PREFIX>_PROXY_ON_429 per client
export UNBLOCK_REQUESTS_PROXY_RETRIES=5    # proxied requests to make (default 5)
```

When a request comes back `429`, the session retries it through an
`anon_requests` `RotatingProxySession` of free public SOCKS5 proxies, and returns the first non-429
response.
If no attempt succeeds, the session returns the original `429` unchanged. Other
replies do not use the proxy pool. A request that already has a proxy
is not retried this way (see [proxies.md](proxies.md)). A
[request with a credential](api.md#requests-with-a-credential) or with a private cookie is not
retried through these proxies, unless `proxy_secrets=True`. The session reads
`<PREFIX>_PROXY_ON_429` and `<PREFIX>_PROXY_RETRIES` from its own
`env_prefix`, so each client library can set its own.

`PROXY_RETRIES` counts requests to `anon_requests`, not proxies. With
`anon_requests` 1.0.2a1 or newer, one request tries up to 10 proxies, and stops at the first
proxy that gives an answer. A 429 is an answer. So the default of 5 makes from 5
to 50 proxied attempts.

If the retry cannot start, the `unblock_requests` logger gives a warning with
the cause: `anon_requests` is missing or older than 1.0.2a1, or no proxy was found.
The warning shows no proxy address or password.

---
[← Prev](transports.md) · [Home](index.md) · [Next →](advanced.md)
