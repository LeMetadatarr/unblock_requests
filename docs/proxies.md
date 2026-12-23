# Proxies
<!-- agent-hint
covers: proxy precedence, modes, browsers
source: unblock_requests/session.py, unblock_requests/curl.py, unblock_requests/flaresolverr.py
generated: no
verify: python ../.github/scripts/check_examples.py
see: composition.md
-->

`CloudflareSession` takes a proxy from the same places as `requests.Session`, and applies it in
every mode. A request never goes directly to a site that a proxy applies to. These cases
are the limits:

- In the browser modes, `NO_PROXY`, or a proxy keyed to another host, can leave the requested host without a proxy.
  The browser then connects directly, also to the hosts that a redirect leads to. See
  [Browsers](#browsers).
- In the `requests` and `curl_cffi` modes, an `http://` page with only an `"https"` proxy goes
  direct, as in `requests`. This includes the `https` to `http` hop of a redirect. A session of
  `anon_requests` does not go direct: it raises `ProxyError` for a hop that has no proxy.
- The `requests` mode does not honour `curl_options={CurlOpt.PRE_PROXY: ...}`.

## Precedence

The order is the order of `requests.Session`. The first entry that applies wins.

1. `curl_options={CurlOpt.PROXY: ...}`, a libcurl setting that replaces all the others.
2. The per-request `proxies=`. A `None` value, such as `{"http": None}`, removes the session
   entry for that scheme.
3. The environment: `HTTP_PROXY`, `HTTPS_PROXY`, `ALL_PROXY` and `NO_PROXY`, in upper or lower
   case. The session reads it only when `trust_env` is `True`, the default.
4. `session.proxies`.

The environment comes before `session.proxies`. To use `session.proxies` when the environment
also has a proxy, set `session.trust_env = False`, or pass `proxies=` with each request.
`NO_PROXY` removes only the environment proxy: a proxy in `session.proxies` stays.

Keys can be a scheme (`http`, `https`), `all`, or a scheme and a host
(`http://example.com`). The scheme of the URL picks the entry.

## Modes

| Mode or path | How it uses the proxy |
|---|---|
| `requests` | `requests` itself. |
| `curl_cffi` | The session picks the proxy and gives it to libcurl. libcurl does not read the environment. |
| `flaresolverr`, and the FlareSolverr fallback | The proxy goes in the `proxy` field of the solver request. See [Browsers](#browsers). |
| `browserless` | A GET with a proxy for `http` or `https` raises `requests.exceptions.ProxyError`. The `/content` call has no proxy field. |
| `wayback`, and the Wayback fallback | The archive calls use the proxy for the archive URL. If there is none, they use the proxy of the requested URL, for either scheme. |
| `session.send(prepared)` | `requests` itself, with the proxy of `curl_options` when there is one. |
| Methods other than GET in the solver and browser modes | `requests` itself. |

`curl_options` also sets the proxy in the `requests` mode and in `send()`.

### Redirects in curl_cffi mode

With a proxy in the session, the request or the environment, the session follows the redirects
itself, so each hop gets its own proxy, as in `requests`. As in `requests`, a redirect does not carry a `Cookie` or `Proxy-Authorization`
header that you set, and a redirect to another host does not carry `Authorization`. A redirect
to another host also drops the `cookies=` of the request, and gives a `Host` header that you
set the host of the target. The session refuses a redirect to
a scheme other than `http` or `https`. One `timeout` covers all the hops (see
[Timeouts](advanced.md#timeouts)). Without a proxy, libcurl follows the redirects.

### Cookies in curl_cffi mode

The mode sends the cookies of `session.cookies` by their domain, path, secure flag and expiry,
and `session.cookies` keeps the cookies of each reply. A cookie without a domain goes to the
first host of a request and not to another host after a redirect. A reply that sets or deletes
its name for such a host and the same path removes it. When the jar holds a name more than
once, `session.cookies[name]` and `.get(name)` give the one that the program set, with or without
a domain. They raise `CookieConflictError` when two hosts set the name and the program set none,
and when the program set it two times, as in `requests` mode. It does not reach a host name without a dot, such as
`localhost`, and libcurl counts loopback as a secure context.

## Browsers

A browser loads `http` and `https` addresses for one page, for example after a redirect, and it
takes only one proxy. The session chooses it for the host that you request:

1. The proxy for the scheme of the requested URL.
2. If there is none, the proxy for the other scheme. So `session.proxies={"https": P}` also
   sends an `http://` page through `P`.
3. When the two schemes have different proxies, the whole page uses the proxy of the requested
   scheme. The other proxy is not used.

`NO_PROXY` applies to the host that you request. When it removes the proxy, and no other
setting gives one, the browser gets no proxy and loads all of that page directly, redirects to
other hosts included. A proxy that is keyed to another host, such as `http://other.example`,
has the same limit: the browser does not use it. Use a `requests` or `curl_cffi` mode when each
host needs its own choice.

`browserless` refuses a GET whenever this rule gives a proxy.

### FlareSolverr

The proxy must be reachable from the FlareSolverr host: `127.0.0.1` there is the solver's own
machine. An unreachable proxy makes the solve fail. The session sends the user name and the
password in separate fields, and sends `socks5h` as `socks5`.

The call from your program to the solver is an ordinary `requests.post`. If the environment has
a proxy and the solver is on your own network, add the solver host to `NO_PROXY`.

## Rotation on a rate limit

`<PREFIX>_PROXY_ON_429` asks for a retry through rotating public proxies (see
[composition.md](composition.md)). It applies only to a request that has no proxy for either scheme.
A proxy that you set is not replaced.

## `wayback_html`

The module function uses `requests.get`, so it reads the environment. The `get=` argument takes
another function with the same signature, for example the `get` of your own session.

---
[← Prev](api.md) · [Home](index.md)
