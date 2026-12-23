# unblock_requests

A **drop-in `requests.Session` subclass** that gets your request through
Cloudflare. It is the anti-bot counterpart to
[`anon_requests`](https://github.com/LeMetadatarr/anon_requests), which handles
IP anonymity through proxy or Tor rotation. `unblock_requests` handles *bot
detection*, meaning TLS fingerprinting and JS challenges, and falls back to the
archive when a live fetch fails.

Because it subclasses `requests.Session` and only overrides `request()`, every
`.get()/.post()/...` call still works, and anything typed against
`requests.Session` accepts it unchanged.

```python
from unblock_requests import CloudflareSession        # alias: Session

s = CloudflareSession(flaresolverr_url="http://localhost:8191")
html = s.get("https://www.progarchives.com/artist.asp?id=1").text   # solved live
import requests; assert isinstance(s, requests.Session)              # True
```

## Transports

Pick a transport with the `mode=` kwarg, or the `<PREFIX>_TRANSPORT` env var
(default prefix `UNBLOCK_REQUESTS`). Explicit kwargs always win over the
environment.

| Mode | What it does |
|---|---|
| `curl_cffi` *(default)* | Chrome TLS impersonation (install the `stealth` extra). Clears the bot check on most networks. |
| `requests` | Plain `requests`, with no impersonation. |
| `flaresolverr` | Proxies through a [FlareSolverr](https://github.com/FlareSolverr/FlareSolverr) headless browser that solves the JS challenge, so the data is **live**. Selected automatically when `flaresolverr_url` is set. |
| `browserless` | Renders JS/SPA pages in headless Chrome through [Browserless](https://www.browserless.io/) and returns the fully rendered HTML. Selected when `browserless_url` is set. |
| `wayback` | Reads the latest Internet Archive snapshot. The data is stale, but this mode needs no infrastructure. |

```python
CloudflareSession(flaresolverr_url="http://host:8191")   # solve live
CloudflareSession(browserless_url="http://localhost:3600")  # render via Browserless
CloudflareSession(mode="wayback")                        # force the archive
CloudflareSession(flaresolverr_url="http://host:8191", wayback_fallback=True)  # live, archive on failure
```

### Escalate to the solver only when blocked (HTTP 403/503/challenge)

Setting `flaresolverr_url` selects FlareSolverr mode, which routes **every**
request through the headless-browser solve. That is correct for permanently
walled sites, but slow where the fast `curl_cffi` path already clears the
check. The **`flaresolverr_fallback`** option keeps the happy path on
`curl_cffi` and escalates *only* the requests that come back blocked, meaning a
Cloudflare or Fastly challenge or an HTTP 403/503, to a one-off solve. If that also
fails, it falls back to Wayback:

```bash
export UNBLOCK_REQUESTS_FLARESOLVERR_URL=http://host:8191    # solver to escalate to
export UNBLOCK_REQUESTS_FLARESOLVERR_FALLBACK=1               # opt-in; default mode stays curl_cffi
```

```python
CloudflareSession(flaresolverr_fallback=True, flaresolverr_url="http://host:8191")
```

Use this setting for scrapers that normally pass on TLS impersonation, but
should survive a site tightening its anti-bot defenses without silently
returning blocked pages. The fast path stays unaffected. The solver runs per
blocked request, not per request.

## Composing with anon_requests

`unblock_requests` (anti-bot) and `anon_requests` (IP rotation) solve
orthogonal problems and stack. A modernized `anon_requests` wraps an inner
`requests.Session` built by a `session_factory`, so you can inject a
`CloudflareSession` there and get rotation and challenge-solving together. A
rotated proxy flows through every mode, including into FlareSolverr through
its `proxy` field:

```python
from anon_requests import RotatingProxySession           # once modernized
from unblock_requests import CloudflareSession

session = RotatingProxySession(
    session_factory=lambda: CloudflareSession(flaresolverr_url="http://host:8191"),
)
session.get(url)   # rotates IP + solves Cloudflare
```

## Rate limits (HTTP 429)

The session does not retry a 429 and does not wait. In the `requests` and `curl_cffi` modes you
get the 429 response. A 429 that is also a challenge or block page is a block for a GET (see
[docs/advanced.md](docs/advanced.md#challenge-detection-and-the-fallback-contract)). To change
the source IP, pass the session to `anon_requests` or set your own proxies.

## Install

```bash
pip install unblock_requests
pip install unblock_requests[stealth]   # adds curl_cffi (recommended)
```

## Proxies

`session.proxies`, `proxies=` and the proxy environment variables apply in every mode, in the
order of `requests`. `browserless` mode refuses a proxy. See [docs/proxies.md](docs/proxies.md).

## Related projects

- [`anon_requests`](https://github.com/LeMetadatarr/anon_requests): IP
  rotation through proxy pools and Tor, meant to compose with this library.

## Notes / limits

- In the `wayback`/`flaresolverr` modes the response is **synthesized** from
  the fetched HTML. It is a real `requests.Response`, but the page is whole in
  memory, also with `stream=True`, and adapters and connection pooling do not
  apply. The `requests` and `curl_cffi` modes stream.
- Challenge detection is heuristic (`is_challenge()` for the interstitial,
  `is_blocked()` for a soft-block page served with HTTP 200), used to
  trigger the optional Wayback/FlareSolverr fallbacks on blocked GETs.
- `wayback_html(url)`, `is_challenge(text)`, and `is_blocked(text)` are
  exposed for direct use.
