# API reference

Everything below is re-exported from the top-level `unblock_requests`
package.

## `CloudflareSession` (alias `Session`)

```python
CloudflareSession(
    *,
    mode: str | None = None,
    flaresolverr_url: str | None = None,
    flaresolverr_timeout_ms: int | None = None,
    browserless_url: str | None = None,
    browserless_timeout_ms: int | None = None,
    wayback_fallback: bool | None = None,
    flaresolverr_fallback: bool | None = None,
    impersonate: str = "chrome",
    env_prefix: str = "UNBLOCK_REQUESTS",
    curl_options: dict | None = None,
    ip_family: str | None = None,
    timeout: float | None = None,
)
```

A subclass of `requests.Session`. All standard Session machinery is
inherited: `.headers`, `.params`, `.cookies`, `.mount`,
`.get/.post/.head/.put/.patch/.delete`, and context-manager use. Only
`request()` is overridden.

| Kwarg | Default | Meaning |
|---|---|---|
| `mode` | `None` | `"requests"` / `"curl_cffi"` / `"wayback"` / `"flaresolverr"` / `"browserless"`. `None` resolves from env, then auto. |
| `flaresolverr_url` | `None` | FlareSolverr base URL. Setting it auto-selects `flaresolverr` mode. |
| `flaresolverr_timeout_ms` | `None` (60000) | Per-request solve budget, passed as FlareSolverr's `maxTimeout`. |
| `browserless_url` | `None` | Browserless base URL. Setting it auto-selects `browserless` mode. |
| `browserless_timeout_ms` | `None` (60000) | Per-request render timeout. |
| `wayback_fallback` | `None` | On a blocked live GET, fall back to the Wayback Machine. `None` reads the env flag. |
| `flaresolverr_fallback` | `None` | Keep the fast `curl_cffi` path, but escalate a blocked GET (challenge / 403 / 503) to a one-off FlareSolverr solve. Needs `flaresolverr_url`. `None` reads the env flag. |
| `impersonate` | `"chrome"` | curl_cffi browser target. |
| `env_prefix` | `"UNBLOCK_REQUESTS"` | Namespace for env fallbacks. |
| `curl_options` | `None` | `{CurlOpt: value}` passed to the curl_cffi session the object creates. |
| `ip_family` | `None` | `"ipv4"` or `"ipv6"` restricts every connection of the session to that family (curl's IP resolve option in `curl_cffi` mode, a source-address adapter in `requests` mode). A pinned session never leaves the family, so the Wayback, FlareSolverr and proxy fallbacks are off, and the `wayback`, `flaresolverr` and `browserless` modes raise `ValueError`. In `curl_cffi` mode the connection is bound to the family's wildcard address (`CURLOPT_INTERFACE` `host!0.0.0.0` / `host!::`), so the kernel refuses a target of the other family however its literal is written (decimal, hex, short or mapped forms) and also for redirects; only `http` and `https` are accepted, redirects included. Redirects are followed by libcurl as for an unpinned session. One gap: libcurl cannot make an IPv6 socket v6-only, so on an `ipv6` pin a v4-mapped literal (`::ffff:a.b.c.d`) as a redirect target can reach IPv4; a mapped literal in the request URL itself is refused. In `requests` mode the adapter binds the same way and sets `IPV6_V6ONLY` on IPv6 sockets. |
| `timeout` | `None` | Default per-request timeout in seconds. A per-request `timeout` kwarg wins. `None` leaves the requests default unchanged. |

### Mode resolution (explicit, then env, then auto)

1. The `mode` kwarg, if given.
2. Otherwise the `<PREFIX>_TRANSPORT` env var, if set.
3. Otherwise `flaresolverr`, if a FlareSolverr URL is configured (kwarg or
   `<PREFIX>_FLARESOLVERR_URL`).
4. Otherwise `browserless`, if a Browserless URL is configured (kwarg or
   `<PREFIX>_BROWSERLESS_URL`).
5. Otherwise `curl_cffi`.

An invalid `mode` raises `ValueError`.

### Environment variables

| Variable (with `<PREFIX>`) | Maps to |
|---|---|
| `<PREFIX>_TRANSPORT` | `mode` |
| `<PREFIX>_FLARESOLVERR_URL` | `flaresolverr_url` |
| `<PREFIX>_FLARESOLVERR_TIMEOUT` | `flaresolverr_timeout_ms` (ms) |
| `<PREFIX>_FLARESOLVERR_FALLBACK` | `flaresolverr_fallback` (`1/true/yes/on`) |
| `<PREFIX>_BROWSERLESS_URL` | `browserless_url` |
| `<PREFIX>_BROWSERLESS_TIMEOUT` | `browserless_timeout_ms` (ms) |
| `<PREFIX>_WAYBACK_FALLBACK` | `wayback_fallback` (`1/true/yes/on`) |
| `<PREFIX>_PROXY_ON_429` | retry through rotating proxies (`anon_requests`) on HTTP 429 (`1/true/yes/on`) |
| `<PREFIX>_PROXY_RETRIES` | rotated IPs to try on a 429 retry (default 5) |

### What `request()` returns

Always a real `requests.Response`:

- `requests` and `curl_cffi` modes return the genuine live response.
  curl_cffi results are copied into a `requests.Response`: `.content`,
  `.status_code`, `.headers`, `.url`.
- `wayback`, `flaresolverr`, and `browserless` modes return a response
  synthesized from the fetched HTML: `status_code=200` (FlareSolverr does not
  report the status of the page, so a missing page also reads as 200), `.text`/`.content`
  set, and `.json()`/`.raise_for_status()` work. These modes do not support
  `stream=`, adapters, or connection pooling; see
  [advanced.md](advanced.md).

### Proxies

`requests`/`curl_cffi` honor `self.proxies` and per-request `proxies=`. In
`flaresolverr` mode, a single proxy URL, per-request `proxies=` first, then
`self.proxies`, is forwarded to FlareSolverr's `proxy` field, so a rotated
proxy reaches the headless browser. See [composition.md](composition.md).

## Module-level helpers

### `make_session(*, env_prefix="UNBLOCK_REQUESTS", **kwargs) -> CloudflareSession`

Build a `CloudflareSession` for one scraper client. `env_prefix` sets the
environment namespace. The remaining keyword arguments pass to
`CloudflareSession`, including the optional default `timeout`.

### `wayback_html(url, *, timeout=30.0, headers=None) -> str | None`

The latest Internet Archive snapshot of `url` as raw HTML, the unrewritten
`id_` capture, or `None` if nothing is archived. It uses plain `requests`
against archive.org, and tries scheme variants (`https`/`http`/scheme-less)
because the archive index is scheme-sensitive.

### `is_challenge(text) -> bool`

A heuristic check for whether a body is a Cloudflare or Fastly interstitial (looks for
`"just a moment"`, `cf-mitigated`, `challenge-platform`, `cf_chl_opt`, or a page title that is
exactly `Client Challenge`). It is
used to trigger the optional fallback, and is exposed for your own checks.

### `wayback_raw_url(snapshot_url) -> str`

Converts `.../web/<ts>/<orig>` to `.../web/<ts>id_/<orig>`, giving raw bytes
with no toolbar or link rewriting.

### `is_blocked(text) -> bool`

A heuristic check for a *soft* block: an access-denied / "403"-style page
served with a normal HTTP 200 (so neither `raise_for_status()` nor
`is_challenge()` catch it). It looks for phrases such as `"access denied"`,
`"you have been blocked"`, or `"verify you are human"` in the `<title>`, or
in the head of a short body — conservative, to avoid false positives on real
content. Used alongside `is_challenge()` to trigger the optional FlareSolverr
fallback, and exposed for your own checks.

## Exports

```python
from unblock_requests import (
    CloudflareSession, Session,        # Session is an alias
    make_session,
    wayback_html, is_challenge, is_blocked, wayback_raw_url,
    __version__,
)
```

---
[← Advanced](advanced.md) · [Home](../README.md)
