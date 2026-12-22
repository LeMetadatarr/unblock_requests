# Proxies

`CloudflareSession` takes a proxy from the same places as `requests.Session`, and applies it in
every mode. A request with a proxy never goes to the site directly.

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
| `flaresolverr`, and the FlareSolverr fallback | The proxy goes in the `proxy` field of the solver request. |
| `browserless` | A GET with a proxy raises `requests.exceptions.ProxyError`. The `/content` call has no proxy field. |
| `wayback`, and the Wayback fallback | The archive calls use the proxy for the archive URL. If there is none, they use the proxy of the requested URL. |
| Methods other than GET in the solver and browser modes | `requests` itself. |

`curl_options` also sets the proxy in the `requests` mode.

### Redirects in curl_cffi mode

With a proxy in the session, the request or the environment, the session follows the redirects
itself, so each hop gets its own proxy, as in `requests`. A redirect to another host does not
get the `Authorization` header or the cookies of the request. The session refuses a redirect to
a scheme other than `http` or `https`. One `timeout` covers all the hops (see
[Timeouts](advanced.md#timeouts)). Without a proxy, libcurl follows the redirects.

### FlareSolverr

The proxy must be reachable from the FlareSolverr host: `127.0.0.1` there is the solver's own
machine. An unreachable proxy makes the solve fail. The session sends the user name and the
password in separate fields, and sends `socks5h` as `socks5`.

The call from your program to the solver is an ordinary `requests.post`. If the environment has
a proxy and the solver is on your own network, add the solver host to `NO_PROXY`.

## Rotation on a rate limit

`<PREFIX>_PROXY_ON_429` asks for a retry through rotating public proxies (see
[composition.md](composition.md)). It applies only to a request that has no proxy. A proxy that
you set is not replaced.

## `wayback_html`

The module function uses `requests.get`, so it reads the environment. The `get=` argument takes
another function with the same signature, for example the `get` of your own session.

---
[← API](api.md) · [Home](../README.md)
