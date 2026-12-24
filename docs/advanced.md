# Advanced
<!-- agent-hint
covers: recipes, block detection, limits, timeouts
source: unblock_requests/detection.py, unblock_requests/session.py, unblock_requests/wayback.py
generated: no
verify: python ../.github/scripts/check_examples.py
see: api.md
-->

This page has recipes, the rules of block detection, the limits of the modes and the timeouts.

## Drop-in into code you do not own

Anything typed for `requests.Session` accepts a `CloudflareSession` unchanged.
That is the point of subclassing rather than wrapping:

```py
def scrape(session: requests.Session, url: str) -> str:
    return session.get(url).text          # third-party / your old code

from unblock_requests import CloudflareSession
scrape(CloudflareSession(flaresolverr_url="http://host:8191"), url)
```

You can also patch a module that does `import requests; requests.Session()`:

```py
import requests, unblock_requests
requests.Session = unblock_requests.CloudflareSession   # nuclear option
```

Prefer to pass the session. The patch is global:

- For its archive requests and its retries on a 429, the library makes a session with
  `requests.Session`, so a class that you put there, such as a proxy or a mock, applies to them.
- When that class is `CloudflareSession`, or a subclass with no `request()` or `get()` of its own,
  the library uses the original `requests.Session`. So a subclass that overrides only `send()` does
  not see these requests.
- A patched subclass that overrides `request()` or `get()` and calls the base class does not work
  when `UNBLOCK_REQUESTS_TRANSPORT` is `wayback`: a request does not return (issue
  [#83](https://github.com/LeMetadatarr/unblock_requests/issues/83)).
- With `PROXY_ON_429`, `anon_requests` checks its proxies through the patched class.

## Per-request and session-wide config

Standard Session features work because `CloudflareSession` inherits them:

```py
s = CloudflareSession()
s.headers.update({"Referer": "https://example.com"})     # session-wide
s.get(url, params={"q": "x"}, timeout=20, cookies={"k": "v"})
```

`params` are baked into the URL before the wayback/flaresolverr lookups, so
query strings survive those modes too.

## Challenge detection and the fallback contract

`is_challenge(text)` flags a body as a Cloudflare or Fastly interstitial. `is_blocked(text)`
flags a *soft* block: an access-denied or "403"-style page served with a normal HTTP 200.

A song, a book or an article can have the title of a block page. So a phrase such as
"Access Denied" or "Just a moment" counts only with a second sign:

- markup of a vendor's challenge or error page (Cloudflare, Fastly, Akamai, Sucuri, Wordfence,
  Imperva),
- the captcha page of DataDome or PerimeterX, or a full Akamai `Reference #` line,
- reCAPTCHA, Turnstile or hCaptcha under a block title (the same widget on a form is no sign),
- a page with fewer than 500 characters of visible text,
- or, for a reply that the session receives, status 403, 429 or 503.

Only vendor error markup, the Akamai line and the status count on a page that has `og:` or JSON-LD metadata: such
a page is about something. The phrases are read in the title and the visible text, not in
scripts. An Akamai reference line, on a page without metadata and without an `<article>` element,
and a DataDome, PerimeterX or Imperva page without visible text, need no phrase. A page that
quotes a full Akamai line under a block phrase, or outside an `<article>` element, counts as
a block.

Where the content cannot decide, the result is "block". A short page without metadata that has a
block title counts as a block. So does a long page without metadata that has a block title and a
captcha widget. A branded block page with metadata and no vendor markup is not found.

A `cf-mitigated: challenge` header, or Cloudflare challenge script near the start of the page,
is enough alone. The `jsd` script that Cloudflare adds to normal pages does not count.
FlareSolverr itself reports status 200 for every page, so its answer is judged by the
content.

On a **GET**:

- A detected challenge or soft block is a failure. It triggers the FlareSolverr escalation
  and/or the Wayback fallback if enabled, and raises `RuntimeError` otherwise.
- In `flaresolverr` mode the solved page is checked too. The free proxies (on a 429) and the
  Wayback fallback run first, if enabled. Then `RuntimeError("bot challenge served")` is
  raised. `error.response` holds the solved page, for a page that the check takes for a block
  by mistake. A reply that is not HTML, such as JSON, CSV or `robots.txt`, is not judged:
  the browser shows it as text in one `<pre>`.
- An ordinary 4xx/5xx that is neither is returned. The library never masks a genuine 404.

```py
try:
    r = s.get(url)
except RuntimeError as error:
    r = getattr(error, "response", None)  # the solved page, in flaresolverr mode
    if r is None:
        raise
```

The reply to another method is not checked. The check exists to start the fallbacks, and
they are for a GET only: the solver and the archive cannot send another method. Such a
reply comes back as it is, also when it is a block page. In `wayback` mode, a method
other than GET or HEAD raises `RuntimeError`, and no request goes out.
`session.send(prepared)` does not use the mode. It is `requests` itself, so a prepared
request goes to the site, also a POST.

Pre-check the body yourself if you need finer control:

```py
from unblock_requests import is_blocked, is_challenge
r = s.get(url)
if is_challenge(r.text) or is_blocked(r.text):
    ...   # decide what to do
```

## Limitations of the synthesized modes

`wayback` and `flaresolverr` return a constructed `requests.Response`. It is a
real object with real `.text`, `.content`, `.json()`, and
`.raise_for_status()`, but the bytes did not come through urllib3, so:

- With `stream=True` the page is still whole in memory. Custom
  `HTTPAdapter`/`mount()` do not apply.
- Redirects and history are not populated. FlareSolverr followed them in
  browser, and the archive is a single capture.
- Cookies are not kept from these fetches, except the Fastly pass `_fs_ch_*` that
  a solve gets, in `flaresolverr` mode or with `flaresolverr_fallback` (see
  [Transports](transports.md#fastly-challenges)).

The `requests` mode is native and has none of these caveats.

`curl_cffi`, the default mode, does not use `requests` adapters. An adapter that
you mount, for example one with `Retry`, has no effect there, and the session
logs one warning. `mode="requests"` uses the adapter, without the browser
fingerprint.

## Timeouts

`CloudflareSession(timeout=30)` sets a default for `request()` and the method
shortcuts, such as `get()` and `post()`. It also applies to redirects.

- A per-request `timeout=` wins. `timeout=None` on a request disables the
  timeout.
- Without a session default and a per-request value, `requests` mode has no
  timeout, and `curl_cffi` mode uses the curl_cffi default of 30 seconds.
- `session.send(prepared)` does not use the session default. Pass `timeout=`
  to `send()`.
- In `curl_cffi` mode the value caps the whole transfer, redirects included.
  In `requests` mode it limits the connect step and each read, not the whole
  transfer.

The `timeout=` of a request is for the direct request. A solve has its own limit:
`flaresolverr_timeout_ms` or `<PREFIX>_FLARESOLVERR_TIMEOUT` for FlareSolverr,
`browserless_timeout_ms` or `<PREFIX>_BROWSERLESS_TIMEOUT` for Browserless, both in milliseconds.

The Wayback and solver fetches use their own timeouts, not the session
default:

- `flaresolverr` and `browserless`: the budget is `flaresolverr_timeout_ms` or
  `browserless_timeout_ms` (default 60000). The HTTP POST to the service waits
  for the budget plus 30 seconds. A Fastly challenge page takes two solves, in
  `flaresolverr` mode and with `flaresolverr_fallback`, so it can take up to twice the
  budget. A non-GET request goes to the site directly and uses the session default.
- `wayback`: archive.org calls use a 30-second timeout, or `wayback_timeout`. A
  lookup makes up to four calls, three forms of the address and the snapshot,
  and one more after a failed https call. With the default it can therefore take
  about 150 seconds after the live attempt, and more when the archive answers
  slowly. The calls use https. When a call over
  https fails for any reason but an error status, the same call goes over plain
  http, the last try. A network that blocks https to the archive therefore sends
  the page address in clear text. The rest of that lookup uses plain http only,
  so a dead archive costs at most one wait more. The next lookup tries https
  again.

## Driving the transports directly

The fetch helpers work without a Session:

This example asks archive.org for the latest copy of example.com.

```python
from unblock_requests import wayback_html

html = wayback_html("https://example.com")  # str | None
print("Example Domain" in html)
```

```text
True
```

## Per-consumer env namespaces

When several libraries embed `unblock_requests`, give each its own env prefix
so their configuration does not collide:

```py
class _Transport(CloudflareSession):
    def __init__(self, **kw):
        super().__init__(env_prefix="PYPROGARCHIVES", **kw)
# now PYPROGARCHIVES_FLARESOLVERR_URL etc. configure just this client
```

---
[← Prev](composition.md) · [Home](index.md) · [Next →](api.md)
