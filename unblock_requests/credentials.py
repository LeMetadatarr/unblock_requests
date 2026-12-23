"""Which requests carry a credential, and how the text of an error hides it."""
import copy
import json
import re
from typing import Any, Iterable
from urllib.parse import parse_qsl, unquote, unquote_plus, urlsplit

import requests


_SECRET_WORDS = frozenset("""key keys apikey accesskey secretkey appkey authkey consumerkey
privatekey clientkey userkey token tokens secret secrets password passwd pwd passkey auth
authorization oauth credential credentials jwt sig signature session sid cookie pass passphrase
bearer""".split())
_SECRET_ENDINGS = ("apikey", "token", "secret", "password", "passwd", "signature",
                   "sessionid", "sessid")
_WORD = re.compile(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+")
# the other reading of a run of capitals: APIkey is API + key
_CAPS_WORD = re.compile(r"[A-Z]+(?=[a-z])|[a-z]+|[A-Z]+")
_TOKEN = re.compile(r"[A-Za-z0-9]{24,}={0,2}")
_HEX = re.compile(r"[0-9A-Fa-f]+")
_YOUTUBE_CHANNEL = re.compile(r"UC[A-Za-z0-9_-]{22}")
# The only cookies that may go through the free proxies: consent and age answers.
# A list of secret names can never be complete, so every other cookie is secret.
_PUBLIC_COOKIES = frozenset("""consent socs cookieconsent cookieconsent_status cookie_consent
cookies_accepted cookiesbannerseen optanonconsent optanonalertboxclosed euconsent-v2 gdpr
gdpr_consent age_verified age_gate over18 accessagedisclaimerph
accessagedisclaimeruk""".split())
# image servers put signed, random-looking parts in a path that is public
_IMAGE = (".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg")
# a second cookie can hide behind a comma, a space or a control character
_COOKIE_NAME = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
_COOKIE_VALUE = re.compile(r"[^\x00-\x20\x7f-\x9f,;]*")
_ESCAPES = re.compile(r"(?:%[0-9A-Fa-f]{2})+")


def is_secret_name(name: str | bytes, extra: frozenset = frozenset()) -> bool:
    """Whether a parameter, header or field called *name* holds a credential.
    The name is split into words at punctuation, digits and capitals; *extra*
    adds whole names in lower case."""
    if isinstance(name, bytes):
        name = name.decode("latin-1")
    return name.lower() in extra or any(
        w in _SECRET_WORDS or w.endswith(_SECRET_ENDINGS)
        for w in (word.lower() for word in _WORD.findall(name) + _CAPS_WORD.findall(name)))


def _random_token(text: str) -> bool:
    """Whether *text* looks like a generated token. The guess is narrow, so that
    titles, slugs, file names and hashes are not taken for one: 24 or more
    letters and digits with no separator, with small and capital letters and
    digits, and not only hex."""
    return bool(_TOKEN.fullmatch(text) and not _HEX.fullmatch(text)
                and not _YOUTUBE_CHANNEL.fullmatch(text)
                and re.search("[a-z]", text) and re.search("[A-Z]", text)
                and re.search("[0-9]", text))


def _has_secret(url: str, headers: dict, names: frozenset = frozenset()) -> bool:
    """Whether *url* or *headers* carry a credential: userinfo, a parameter or
    header with a secret name, or a path segment that looks like a token."""
    parts = urlsplit(url)
    if parts.username is not None:
        return True
    for piece in re.split("[&;]", f"{parts.query}&{parts.fragment}"):
        name, equals, _ = piece.partition("=")
        if is_secret_name(unquote_plus(name), names) or (not equals and _random_token(name)):
            return True
    image = parts.path.lower().endswith(_IMAGE)
    for segment in parts.path.split("/"):
        head, *params = unquote(segment).split(";")
        if (not image and _random_token(head)) or any(is_secret_name(p.partition("=")[0], names)
                                      for p in params):
            return True
    # a Cookie header is judged by the names of its cookies, and never goes to the archive
    return any(v is not None and k.lower() not in ("cookie", b"cookie")
               and is_secret_name(k, names) for k, v in headers.items())


def _body_has_secret(data: Any, json_body: Any, files: Any, names: frozenset) -> bool:
    """Whether a request body may carry a credential. A body that cannot be
    read, such as a file or a stream, counts as one."""
    def walk(value: Any) -> bool:
        if isinstance(value, dict):
            return any(is_secret_name(k if isinstance(k, bytes) else str(k), names)
                       or walk(v) for k, v in value.items())
        return isinstance(value, (list, tuple)) and any(walk(v) for v in value)

    if files or walk(json_body):
        return True
    if not data:
        return False
    if isinstance(data, (str, bytes)):
        text = data.decode("latin-1") if isinstance(data, bytes) else data
        try:
            parsed = json.loads(text)
        except ValueError:
            parsed = dict(parse_qsl(text, keep_blank_values=True, strict_parsing=False))
            return "=" not in text or walk(parsed)
        return not isinstance(parsed, (dict, list)) or walk(parsed)
    if isinstance(data, (list, tuple)):
        return any(is_secret_name(k, names) for k, _ in data)
    return not isinstance(data, dict) or walk(data)


def _mask_patterns(text: str, patterns: Iterable[re.Pattern]) -> str:
    """*text* with each match of *patterns* masked, also a match that shows only
    after percent-decoding, once or more."""
    spans: list[tuple[int, int]] = []
    view, at = text, list(range(len(text) + 1))  # at[i]: where view[i] starts in text
    while True:
        for pattern in patterns:
            spans += [(at[m.start()], at[m.end()]) for m in pattern.finditer(view) if m[0]]
        plain, starts, end = [], [], 0
        for run in _ESCAPES.finditer(view):
            plain.append(view[end:run.start()])
            starts += at[end:run.start()]
            i, end = run.start(), run.end()
            raw = bytes.fromhex(run[0].replace("%", ""))
            for char in raw.decode("utf-8", "surrogateescape"):
                plain.append(char)
                starts.append(at[i])
                i += 3 * len(char.encode("utf-8", "surrogateescape"))
        if not end:
            break
        view, at = "".join(plain) + view[end:], starts + at[end:]
    shown, end = [], 0
    for start, stop in sorted(spans):
        if start >= end:
            shown += [text[end:start], "***"]
        end = max(end, stop)
    return "".join(shown) + text[end:]


def redact_url_secrets(text: str, names: frozenset = frozenset(),
                       private: bool = False,
                       patterns: Iterable[re.Pattern] = ()) -> str:
    """*text* with the credentials of the URLs in it masked: userinfo, secret
    parameters and token-like path segments. *private* masks all that follows
    the host. Each match of *patterns* is masked too."""
    def param(m: re.Match) -> str:
        secret = is_secret_name(unquote_plus(m[2]), names) or _random_token(m[3])
        return f"{m[1]}{m[2]}=***" if secret and m[3] else m[0]

    text = re.sub(r"(://)[^/?#\s'\"]+@", r"\1***@", text)
    if private:
        text = re.sub(r"(https?://[^/?#\s'\"]+|url: )[/?#][^\s'\"]*", r"\1/***", text)
        return _mask_patterns(text, patterns)
    text = re.sub(r"([?&;#])([^=&;#?/\s'\"]+)=([^&;#\s'\"]*)", param, text)
    text = re.sub(r"(?<=[^/]/)[^/?#;\s'\"()]+",
                  lambda m: "***" if _random_token(unquote(m[0])) else m[0], text)
    return _mask_patterns(text, patterns)


def _mask_headers(exc: BaseException, names: frozenset,
                  patterns: Iterable[re.Pattern]) -> None:
    """Mask the credentials of the URLs in the headers of ``exc.request``. It
    becomes a copy, so the request of a response stays as it was sent."""
    if not isinstance(exc, requests.RequestException) or exc.request is None:
        return
    masked = {}
    for name, value in (exc.request.headers or {}).items():
        text = value.decode("latin-1") if isinstance(value, bytes) else value
        if "://" in text:
            clean = redact_url_secrets(text, names, patterns=patterns)
            if clean != text:
                masked[name] = clean
    if masked:
        exc.request = copy.copy(exc.request)
        exc.request.headers = exc.request.headers.copy()
        exc.request.headers.update(masked)


def _scrub(exc: BaseException, names: frozenset, private: bool, secret: bool,
           patterns: Iterable[re.Pattern] = ()) -> None:
    """Mask credentials in the text of *exc* and in the headers of its request.
    The URL of ``exc.request`` and ``exc.response`` stay as they are, for the
    caller."""
    _mask_headers(exc, names, patterns)
    text = str(exc)
    clean = redact_url_secrets(text, names, private, patterns)
    if clean != text:
        exc.args = (clean,)
        if isinstance(exc, OSError) and exc.strerror is not None:
            # it prints these instead of args
            del exc.errno, exc.strerror, exc.filename, exc.filename2
    if secret or clean != text:  # the chained errors quote the URL too
        exc.__cause__ = exc.__context__ = None
