# API reference
<!-- agent-hint
covers: arguments, environment variables, replies, helpers
source: unblock_requests/session.py, unblock_requests/wayback.py, unblock_requests/detection.py
generated: no
verify: python ../.github/scripts/check_examples.py
see: advanced.md
-->

Everything below is re-exported from the top-level `unblock_requests`
package.

## `CloudflareSession` (alias `Session`)

```py
CloudflareSession(
    *,
    mode: str | None = None,
    flaresolverr_url: str | None = None,
    flaresolverr_timeout_ms: int | None = None,
    browserless_url: str | None = None,
    browserless_timeout_ms: int | None = None,
    wayback_fallback: bool | None = None,
    wayback_timeout: float | None = None,
    flaresolverr_fallback: bool | None = None,
    impersonate: str = "chrome",
    env_prefix: str = "UNBLOCK_REQUESTS",
    curl_options: dict | None = None,
    ip_family: str | None = None,
    timeout: float | None = None,
    secret_names: Iterable[str] = (),
    masked_names: Iterable[str] = (),
    private: bool = False,
    proxy_secrets: bool = False,
    masked_patterns: Iterable[str | re.Pattern] = (),
)
```

A subclass of `requests.Session`. All standard Session machinery is
inherited: `.headers`, `.params`, `.cookies`, `.mount`,
`.get/.post/.head/.put/.patch/.delete`, and context-manager use. `request()`
chooses the mode; `send()` and `close()` are extended.

`session.send(prepared)` uses no mode. It is `requests` itself, with the proxy of
`curl_options` when there is one. A prepared request goes to the site with any
method, also in `wayback` mode.

| Kwarg | Default | Meaning |
|---|---|---|
| `mode` | `None` | `"requests"` / `"curl_cffi"` / `"wayback"` / `"flaresolverr"` / `"browserless"`. `None` resolves from env, then auto. |
| `flaresolverr_url` | `None` | FlareSolverr base URL. Setting it selects `flaresolverr` mode, except with the fallback flag. With no URL here or in the environment, the mode uses `http://localhost:8191`. |
| `flaresolverr_timeout_ms` | `None` (60000) | Per-request solve budget, passed as FlareSolverr's `maxTimeout`. |
| `browserless_url` | `None` | Browserless base URL. Setting it selects `browserless` mode, when no solver URL selects `flaresolverr`. With no URL here or in the environment, the mode uses `http://localhost:3600`. |
| `browserless_timeout_ms` | `None` (60000) | Per-request render timeout. |
| `wayback_fallback` | `None` | On a blocked live GET, fall back to the Wayback Machine. `None` reads the env flag. |
| `wayback_timeout` | `None` (30) | Timeout in seconds of each request to the Wayback Machine. The `timeout` of a request does not change it. See [Timeouts](advanced.md#timeouts). |
| `flaresolverr_fallback` | `None` | Keep the fast `curl_cffi` path, but escalate a blocked GET (challenge / 403 / 503) to a one-off FlareSolverr solve. Needs `flaresolverr_url`. `None` reads the env flag. |
| `impersonate` | `"chrome"` | curl_cffi browser target. |
| `env_prefix` | `"UNBLOCK_REQUESTS"` | Namespace for env fallbacks. |
| `curl_options` | `None` | `{CurlOpt: value}` passed to the curl_cffi session the object creates. |
| `ip_family` | `None` | `"ipv4"` or `"ipv6"` restricts every connection of the session to that family (curl's IP resolve option in `curl_cffi` mode, a source-address adapter in `requests` mode). A pinned session never leaves the family, so the Wayback, FlareSolverr and proxy fallbacks are off, and the `wayback`, `flaresolverr` and `browserless` modes raise `ValueError`. In `curl_cffi` mode the connection is bound to the family's wildcard address (`CURLOPT_INTERFACE` `host!0.0.0.0` / `host!::`), so the kernel refuses a target of the other family however its literal is written (decimal, hex, short or mapped forms) and also for redirects; only `http` and `https` are accepted, redirects included. Redirects are followed by libcurl as for an unpinned session. One gap: libcurl cannot make an IPv6 socket v6-only, so on an `ipv6` pin a v4-mapped literal (`::ffff:a.b.c.d`) as a redirect target can reach IPv4; a mapped literal in the request URL itself is refused. In `requests` mode the adapter binds the same way and sets `IPV6_V6ONLY` on IPv6 sockets. |
| `timeout` | `None` | Default `timeout` in seconds for `request()` and the method shortcuts. A per-request `timeout` wins, and `timeout=None` on a request disables it. `session.send(prepared)` and the Wayback and solver fetches do not use it. In `curl_cffi` mode it caps the whole transfer. See [Timeouts](advanced.md#timeouts). |
| `secret_names` | `()` | More parameter, header and body field names that hold a credential. |
| `masked_names` | `()` | More names that are masked in logs and errors, and change nothing else. See [Masked names](#masked-names). |
| `masked_patterns` | `()` | Regular expressions. Each match is masked in logs and errors. See [Masked patterns](#masked-patterns). |
| `private` | `False` | Every request carries a credential. Also an argument of one request: `get(url, private=True)`. |
| `proxy_secrets` | `False` | Lets a request with a credential or a cookie go through the rotating free proxies of `PROXY_ON_429`. |

### Requests with a credential

A request with a credential is not sent to the Wayback Machine and, without
`proxy_secrets`, not through the free proxies. It has URL userinfo, `auth`, a netrc
login, a client certificate, or a
parameter, header or body field with a secret name. Names are split into words
at punctuation, digits and capitals, and the words `key`, `token`, `secret`,
`password`, `pass`, `passphrase`, `bearer`, `auth`, `credential`, `jwt`, `sig`,
`signature`, `session`, `sid` and the like count.

Cookies, auth headers and the body never go to the archive: it gets the URL,
the user agent and the `Accept` headers. So a cookie does not stop the archive.
It stops the free proxies, unless it is a consent or age cookie: `CONSENT`,
`SOCS`, `CookieConsent`, `cookieconsent_status`, `cookie_consent`,
`cookies_accepted`, `cookiesBannerSeen`, `OptanonConsent`,
`OptanonAlertBoxClosed`, `euconsent-v2`, `gdpr`, `gdpr_consent`, `age_verified`,
`age_gate`, `over18`, `accessAgeDisclaimerPH` or `accessAgeDisclaimerUK`. This
holds for the `Cookie` header and `cookies=`. The session jar, with the cookies
that a site set, never goes to a free proxy. A header that is not a list of
`name=value` pairs, or a value with a comma, a space or a control character,
also stops the proxies. The log names the cookie. `proxy_secrets=True`
allows all of them.

The guess for a key in the path is narrow: a segment of 24 or more letters and
digits, with no separator, with small and capital letters and digits, not only
hex, in a URL that does not end like an image, and not a YouTube channel ID. A UUID, a hex hash, a JWT or a
token with `-` or `_` is not found this way. Set `private` for each such key.

The text of an exception that `request()` raises shows the URL with these values
masked. `exc.request` and `exc.response` keep the real URL, and so does the
message of `response.raise_for_status()`.

### Masked names

A value can be public and still not belong in a log, such as a `client_id` that a
site puts in its own pages. `secret_names` marks a request as carrying a
credential, so such a request gets no archive copy. `masked_names` only masks:

```py
session = CloudflareSession(masked_names=("client_id",), wayback_fallback=True)
```

An error or a log line shows `client_id=***`, and the request can still go to the
Wayback Machine and through the free proxies. A header with such a name is left
out of `exc.request.headers` in `curl_cffi` mode.

`secret_names`, `masked_names` and `masked_patterns` take a list or a tuple. One
string in place of it raises `TypeError`.

### Masked patterns

A value in a path has no name, such as the token of a private link.
`masked_patterns` takes regular expressions, as strings or as compiled patterns:

```py
session = CloudflareSession(masked_patterns=(r"/s-[A-Za-z0-9]+",))
```

In an error and in the log, `https://site.test/artist/track/s-AbC123` shows as
`https://site.test/artist/track***`. The whole match is masked. A match in an
address inside a parameter is masked too, also percent-encoded up to four times:
`?url=https%3A%2F%2Fsite.test%2Ftrack%2Fs-AbC123` shows as
`?url=https%3A%2F%2Fsite.test%2Ftrack***`. A word that is encoded more than four
times shows as `***` as a whole.

- Patterns are case-sensitive. Pass a compiled pattern with `re.IGNORECASE` to
  change that.
- `^` and `$` match the ends of the whole text, not of an address inside a longer
  text, such as the message of an error.
- The time that a pattern takes on a long text is the caller's own: a slow
  pattern makes each error slow.
- A token that stands only in a chained error or in a note of an error, and not
  in the text of the error itself, stays in a traceback.

A pattern changes only what is shown: the request, the archive address and
`exc.request.url` hold the real value. It masks the text of an error that
`request()` raises, the log line of an archived answer and the URLs in the
headers of `exc.request`. In `curl_cffi` mode it masks a match in any header of
`exc.request`. It does not mask the logs of `urllib3` or `curl`, or
the message of `response.raise_for_status()`. A pattern that is not valid raises
`re.error` when the session is made. A bytes pattern raises `TypeError`.

### Errors

In `curl_cffi` mode a failure raises an error that is of two classes: the class that
`requests` raises for it, and the class of `curl_cffi`. So `except requests.RequestException`
and `except curl_cffi.requests.RequestsError` both catch it, and `__cause__` holds the error
of `curl_cffi`.

| Failure | `requests.exceptions` class |
|---|---|
| Connection refused, reset or closed, DNS failure | `ConnectionError` |
| Proxy that cannot be reached or refuses | `ProxyError` |
| TLS failure | `SSLError` |
| Time limit before there is a connection, or after | `ConnectTimeout`, `ReadTimeout` |
| Too many redirects | `TooManyRedirects` |
| Body that stops early | `ChunkedEncodingError` |
| Body that cannot be decoded | `ContentDecodingError` |
| URL or scheme that cannot be used | `InvalidURL`, `InvalidSchema` |
| Other | `RequestException` |

A header value that contains a line break gives `InvalidHeader`.

An error of a streamed body is also a `requests.ConnectionError`. `exc.request` has no body.
`exc.request.headers` holds only headers that were sent. It does not hold `Authorization`,
`Cookie`, `Proxy-Authorization` or a header that `secret_names` or `masked_names` names.
In the other headers, the credentials of URLs are masked.
In `requests` mode, `exc.request.headers` holds each header as it was sent, but the
credentials of a URL in a header, such as `Referer`, are masked. Then
`exc.request` is a copy, so `session.send(exc.request)` sends the masked header.
An error that `request()` raises has no `__cause__` when its request carries a credential,
or when its text holds one.

### Mode resolution (explicit, then env, then auto)

1. The `mode` kwarg, if given.
2. Otherwise the `<PREFIX>_TRANSPORT` env var, if set.
3. Otherwise `flaresolverr`, if a FlareSolverr URL is configured (kwarg or
   `<PREFIX>_FLARESOLVERR_URL`).
4. Otherwise `browserless`, if a Browserless URL is configured (kwarg or
   `<PREFIX>_BROWSERLESS_URL`).
5. Otherwise `curl_cffi`.

An invalid `mode` argument raises `ValueError`. An invalid `<PREFIX>_TRANSPORT` value does not:
the request goes out with plain `requests`, and a warning names the variable, the value and the
valid modes. With `ip_family`, an invalid value raises `ValueError`.

With the FlareSolverr fallback flag, a solver URL does not select `flaresolverr` in step 3. With
`ip_family`, only the direct modes can be used, and without a `mode` or `<PREFIX>_TRANSPORT` the
mode is `curl_cffi`.

### Environment variables

| Variable (with `<PREFIX>`) | Maps to |
|---|---|
| `<PREFIX>_TRANSPORT` | `mode` |
| `<PREFIX>_FLARESOLVERR_URL` | `flaresolverr_url` |
| `<PREFIX>_FLARESOLVERR_TIMEOUT` | `flaresolverr_timeout_ms` (ms) |
| `<PREFIX>_FLARESOLVERR_FALLBACK` | `flaresolverr_fallback` (`1/true/yes/on`) |
| `<PREFIX>_BROWSERLESS_URL` | `browserless_url` |
| `<PREFIX>_BROWSERLESS_TIMEOUT` | `browserless_timeout_ms` (ms) |
| `<PREFIX>_BROWSERLESS_WAIT` | the page event that `browserless` waits for (default `load`) |
| `<PREFIX>_WAYBACK_FALLBACK` | `wayback_fallback` (`1/true/yes/on`) |
| `<PREFIX>_PROXY_ON_429` | retry through rotating proxies (`anon_requests`) on HTTP 429 (`1/true/yes/on`) |
| `<PREFIX>_PROXY_RETRIES` | proxied requests on a 429 (default 5). With `anon_requests` 1.0.2a1 or newer each one tries up to 10 proxies |

### What `request()` returns

Always a real `requests.Response`:

- `requests` and `curl_cffi` modes return the genuine live response.
  curl_cffi results are copied into a `requests.Response`: `.content`,
  `.status_code`, `.headers`, `.url`.
- With `stream=True` (or `session.stream`), a `curl_cffi` response reads the
  body as it arrives: `iter_content`, `iter_lines`, `raw`, `close` and the
  `with` block work as in `requests`. `raw` gives bytes with the
  `Content-Encoding` already removed. A body that stops early raises
  `requests.exceptions.ChunkedEncodingError`, which is also a `requests.ConnectionError` here. To find a block page, the session looks at the
  first 32 KiB of an HTML reply; these bytes stay in the response.
- `wayback`, `flaresolverr`, and `browserless` modes return a response
  synthesized from the fetched HTML: `status_code=200`, or the status that a
  `flaresolverr` solver reports for the page (FlareSolverr itself does not
  report the status of the page, so a missing page also reads as 200), `.text`/`.content`
  set, and `.json()`/`.raise_for_status()` work. The page is whole in memory,
  also with `stream=True`; `raw` then reads that page. These modes do not support
  adapters or connection pooling; see
  [advanced.md](advanced.md).

### Archived replies

Each reply has `archive_url` and `archive_timestamp`. On a copy from the Wayback
Machine they are the address of the snapshot and its date, `YYYYMMDDhhmmss`. On
a live reply both are `None`.

A pickled or copied `Response` loses these attributes and keeps its headers. An
archived reply has the same two values in `X-Unblock-Archive-Url` and
`X-Unblock-Archive-Timestamp`. A live reply never has these headers, also when
the site sends them. So `resp.headers.get("X-Unblock-Archive-Url")` names the
copy in each form of the reply.

When the fallback gives an archived page in place of the live one, the session
logs a warning.

### Proxies

Every mode uses the per-request `proxies=`, the environment and `self.proxies`, in the order of
`requests`. `browserless` mode refuses a GET with a proxy. See [proxies.md](proxies.md).

## Module-level helpers

### `wayback_html(url, *, timeout=30.0, headers=None, get=None) -> str | None`

The latest Internet Archive snapshot of `url` as raw HTML, the unrewritten
`id_` capture, or `None` if nothing is archived. It uses `get`, or plain `requests.get`,
against archive.org, and tries scheme variants (`https`/`http`/scheme-less)
because the archive index is scheme-sensitive.
A URL or a header with a credential gives `None`, and nothing is sent. It asks over https. When a request over https fails, it sends the same request
over plain http, and uses plain http for the rest of that lookup. An error status
is an answer, not a failure.

### `is_challenge(text) -> bool`

A heuristic check for whether a body is a Cloudflare or Fastly interstitial. `cf-mitigated`,
`challenge-platform` or `cf_chl_opt` near the start is enough (the `jsd` script of a normal
Cloudflare page is not). The words `"just a moment"`, or a
page title that is exactly `Client Challenge`, need a second sign. It is used to trigger the
optional fallback, and is exposed for your own checks.

### `wayback_raw_url(snapshot_url) -> str`

Converts `.../web/<ts>/<orig>` to `.../web/<ts>id_/<orig>`, giving raw bytes
with no toolbar or link rewriting.

### `is_blocked(text) -> bool`

A heuristic check for a *soft* block: an access-denied or "403"-style page, or a captcha wall,
served with a normal HTTP 200. A block phrase such as `"access denied"` counts only with a
second sign. Some vendor pages have no phrase and are known by their markup. See
[advanced.md](advanced.md#challenge-detection-and-the-fallback-contract).

## Exports

```python
from unblock_requests import (
    CloudflareSession, Session,        # Session is an alias
    wayback_html, is_challenge, is_blocked, wayback_raw_url,
    __version__,
)
```

---
[← Prev](advanced.md) · [Home](index.md) · [Next →](proxies.md)
