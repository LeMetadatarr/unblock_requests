# Composing with anon_requests (rotation + bypass)

`unblock_requests` and [`anon_requests`](https://github.com/LeMetadatarr/anon_requests)
solve orthogonal problems:

| | Concern | Pattern |
|---|---|---|
| `anon_requests` | who you appear to be: rotate IP through proxy pools or Tor | wraps a `requests.Session` |
| `unblock_requests` | how you knock: TLS impersonation, JS challenge, or archive | **is** a `requests.Session` |

Because `unblock_requests` **is** a `requests.Session` and `anon_requests`
**wraps** one, built by a `session_factory`, they stack with no glue code.
Inject a `CloudflareSession` as the inner transport, and every rotated request
also clears Cloudflare.

## The pattern

```python
from anon_requests import RotatingProxySession        # rotation wrapper
from unblock_requests import CloudflareSession         # anti-bot transport

session = RotatingProxySession(
    proxy_type="socks5",
    session_factory=lambda: CloudflareSession(
        flaresolverr_url="http://localhost:8191",
    ),
)

# Each call rotates the proxy and solves the Cloudflare challenge through it.
html = session.get("https://www.progarchives.com/artist.asp?id=1").text
```

`anon_requests` sets the rotated proxy on `session.proxies` of whatever the
factory returned. `CloudflareSession` honors that:

- `curl_cffi` and `requests` modes use the proxy natively.
- `flaresolverr` mode forwards the proxy URL into FlareSolverr's `proxy`
  field, so the headless browser itself goes out through your rotated IP.

The rotated identity holds end to end, even through the challenge solver.

## Tor and bypass

```python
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

## Rate limits (HTTP 429)

The session does not wait and does not change the proxy after a 429. It gives you the 429
response. In the `flaresolverr` mode, this is true when the solver reports the status of the
page. The `browserless` and `wayback` modes do not report it for a GET.

A 429 that is also a challenge or block page is a block for a GET. The session then uses the
FlareSolverr and Wayback fallbacks that are on. Without a result from them, it raises
`RuntimeError`. See [Challenge detection](advanced.md#challenge-detection-and-the-fallback-contract).

To change the source IP, pass the session to `anon_requests` as above, or set your own proxies
(see [proxies.md](proxies.md)).

---
[← Transports](transports.md) · [Home](../README.md) · [Advanced →](advanced.md)
