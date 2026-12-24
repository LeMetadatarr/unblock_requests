# Transports: the four live modes, plus the archive
<!-- agent-hint
covers: modes, solver fallback, archive fallback, Fastly
source: unblock_requests/session.py, unblock_requests/curl.py, unblock_requests/flaresolverr.py
generated: no
verify: python ../.github/scripts/check_examples.py
see: advanced.md
-->

All modes return real `requests.Response` objects through the same `.get()`
API. They differ in how the bytes are obtained, and in the trade-offs you
accept.

| Mode | Live? | Needs | Beats | Cost |
|---|---|---|---|---|
| `curl_cffi` *(default)* | yes | `stealth` extra | TLS-fingerprint gating | none |
| `flaresolverr` | yes | a FlareSolverr instance | full JS challenge | a running container, seconds per request |
| `browserless` | yes | a Browserless instance | JS/SPA rendering | a running container |
| `requests` | yes | nothing | nothing (plain) | none |
| `wayback` | no (archived) | nothing | everything (reads archive) | staleness, coverage gaps |

Rule of thumb: use **curl_cffi** for lightly defended sites, **flaresolverr**
when you hit "Just a moment...", **wayback** when you have no infrastructure
or the site is permanently unreachable, and `wayback_fallback=True` to combine
live and archive.

## `curl_cffi`: TLS impersonation (default)

```py
s = CloudflareSession(mode="curl_cffi", impersonate="chrome")
```

This mode routes through a `curl_cffi` session that mimics a real Chrome TLS
handshake, which can pass a passive, non-JS bot check. It requires the
`stealth` extra (see [Quickstart](quickstart.md)). If `curl_cffi` is not importable, the
session falls back to plain `requests`. It does the same for a release before
0.9.0. When an installed `curl_cffi` cannot be used, the session logs one warning that names
its version.
With `ip_family`, a release before 0.11.0 cannot be used. `impersonate` accepts any curl_cffi
target (`chrome`, `chrome124`, `safari`, and others). A release before 0.11.0 that does not know
the target also cannot be used; a later release raises an error for it.

With a release up to and including 0.11.0, a stalled stream can take longer than the time limit.

### Request options

The options of a request and the attributes of the session (`headers`, `params`, `auth`,
netrc, `hooks`, `verify`, `cert`, `proxies`, `max_redirects`, `stream`, `trust_env`) have the
meaning that they have in `requests`. A request with an `Authorization` header follows its
redirects in the library, so the header does not go to another host.

As `curl_cffi` does, the mode also takes an address without a scheme, a number or leading
spaces in a header value, and NaN in `json=`. Without a proxy, the `Authorization` and `Cookie`
headers come back when a redirect returns to the first host. As in `requests`, a `None` value
in `data` or `params` is left out and JSON has spaces. A body keeps the `Content-Type` that
`curl_cffi` gives it: text or bytes go out as `application/octet-stream`, so a form that you
give as text needs its own `Content-Type`, or use `data={...}`. Without a proxy, a redirect
keeps the method, except that `POST` becomes `GET`.
An unknown option gives a warning.

A request goes through plain `requests`, with one warning and without the browser
fingerprint and `curl_options`, for an auth that answers the reply (digest auth) and for a `verify` that is a
directory.

A response hook runs on the last reply only. A redirect to a host of the netrc file gets no
credentials from it. A file or a generator body is read into memory.

## `flaresolverr`: solve the JS challenge (live, best)

[FlareSolverr](https://github.com/FlareSolverr/FlareSolverr) runs a headless
browser that executes Cloudflare's challenge JS and returns the solved HTML.

```bash
docker run -d --name flaresolverr -p 8191:8191 \
  ghcr.io/flaresolverr/flaresolverr:latest
```

```py
s = CloudflareSession(flaresolverr_url="http://localhost:8191")
# auto-selected because the URL is set; or be explicit:
s = CloudflareSession(mode="flaresolverr", flaresolverr_url="http://localhost:8191",
                      flaresolverr_timeout_ms=90000)
r = s.get(url)        # r.text is the fully rendered page
```

Notes:

- This mode supports GET only. The request hits FlareSolverr's `request.get`.
  Other methods go to the site with plain `requests`, without the browser fingerprint.
- A solved page that is still a challenge or block page raises
  `RuntimeError("bot challenge served")`, after the fallbacks that are on. See
  [advanced.md](advanced.md).
- The `maxTimeout` is `flaresolverr_timeout_ms`. The HTTP call waits a bit
  longer than that.
- Proxies are forwarded to the browser. See [proxies.md](proxies.md).

## `browserless`: render JS/SPA pages (live)

[Browserless](https://www.browserless.io/) runs headless Chrome and returns
the fully rendered HTML after the page's JavaScript executes.

```py
s = CloudflareSession(browserless_url="http://localhost:3600")
r = s.get(url)        # r.text is the fully rendered page
```

Selected automatically when `browserless_url` is set, or explicitly with
`mode="browserless"`. A solver URL wins over `browserless_url`, except with the fallback flag.
A GET with a proxy raises `ProxyError` (see [proxies.md](proxies.md)). Other methods go to the
site with plain `requests`, without the browser fingerprint.

## `wayback`: the Internet Archive (no infrastructure)

```py
s = CloudflareSession(mode="wayback")
r = s.get("https://example.com")   # asks archive.org
```

This mode fetches the latest snapshot's raw bytes from archive.org, which is
not Cloudflare-gated. You get the page as the site served it at capture time.
The mode takes GET and HEAD only, and a HEAD gets the same reply as a GET. Another
method raises `RuntimeError`, and no request goes to the archive or to the site.
`session.send(prepared)` does not use the mode. It is `requests` itself, so a
prepared request goes to the site, also a POST.
Trade-offs: a snapshot can be weeks or months old, and obscure pages may not
be archived at all. A GET with no capture raises `RuntimeError`. Use this mode
for read-only or catalogue data, demos, CI, or sites you cannot otherwise
reach.

## `flaresolverr_fallback`: the solver only for a blocked GET

A solver URL selects `flaresolverr` mode, and then each GET goes to the solver. With
`flaresolverr_fallback=True`, or `<PREFIX>_FLARESOLVERR_FALLBACK=1`, the mode stays as it is,
and only a blocked GET goes to the solver. A GET is blocked here when the reply is a challenge
or block page, or an HTML reply with status 403 or 503.

```py
CloudflareSession(flaresolverr_fallback=True, flaresolverr_url="http://localhost:8191")
```

When the solver returns a page that is no challenge or block page, that page is the reply. When
it does not, or when the solve fails:

- for a challenge or block page, the request raises `RuntimeError("bot challenge served")`.
  With `wayback_fallback`, the archive is asked first.
- for a 403 or 503 that is no block page, the session returns the reply of the site.

A session with `ip_family` does not use the solver.

## `wayback_fallback`: live first, archive on failure

```py
s = CloudflareSession(flaresolverr_url="http://localhost:8191",
                      wayback_fallback=True)
```

This setting composes with any live mode. If a live **GET** raises a network
error, or comes back as a detected Cloudflare or Fastly challenge, the session
transparently retries through the Wayback Machine and returns the archived
response if one exists. An ordinary 4xx/5xx that is not a challenge is
returned as-is, so the library never masks a real 404. A request with a credential, and a
session with `ip_family`, do not go to the archive.

## Choosing at runtime

The mode is resolved per call, so you can change behavior with environment
variables without touching code. This is useful in CI versus production:

```bash
UNBLOCK_REQUESTS_TRANSPORT=wayback python my_scraper.py
```

## Fastly challenges

FlareSolverr does not know the Fastly page "Client Challenge" and returns it at once. The
session then asks again and gives the browser 3 seconds to pass the check.

The session keeps the pass that Fastly gives to the browser (the cookies `_fs_ch_*`), and no
other cookie of the solver. With `flaresolverr_fallback`, the `curl_cffi` and `requests` modes
send the pass with the next requests, which then need no solver. When the pass ends, the next
request gets a new one. On bandcamp.com, a pass is valid for one hour and for all artist sites.

The `flaresolverr` and `browserless` modes do not use the pass: each GET goes to the solver or
the browser.

---
[← Prev](quickstart.md) · [Home](index.md) · [Next →](composition.md)
