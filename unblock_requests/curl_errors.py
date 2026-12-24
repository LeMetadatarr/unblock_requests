"""The errors of curl_cffi as errors of requests too, so that ``except
requests.RequestException`` sees them."""
import requests
from requests import exceptions as E

# libcurl's numbers: older curl_cffi releases do not name them all
_KINDS = {
    1: E.InvalidSchema, 3: E.InvalidURL,
    5: E.ProxyError, 97: E.ProxyError,
    **dict.fromkeys((6, 7, 8, 9, 45, 52, 55, 56, 95, 96), E.ConnectionError),
    **dict.fromkeys((16, 18, 92), E.ChunkedEncodingError),
    28: E.ReadTimeout,
    **dict.fromkeys((35, 53, 54, 58, 59, 60, 66, 77, 82, 83, 90, 91, 98, 101), E.SSLError),
    47: E.TooManyRedirects,
    61: E.ContentDecodingError,
}
# what libcurl says when the time runs out before there is a connection
_CONNECT_PHASE = ("Connection timed out", "Resolving timed out", "Failed to connect",
                  "SSL connection timeout")
_classes: dict = {}


class _Translated:
    def __init__(self, msg="", code=0, response=None, *, request=None) -> None:
        # not super(): the two families disagree on the arguments
        OSError.__init__(self, msg)
        if request is None:
            request = getattr(response, "request", None)
        self.code, self.response, self.request = code, response, request

    def __reduce__(self):
        cls = type(self)  # a class made here is made again; a subclass is named
        key = cls._parts if _classes.get(cls._parts) is cls else cls
        return _rebuild, (key, self.args), self.__dict__


def _class(kinds: tuple, original: type) -> type:
    cls = _classes.get((kinds, original))
    if cls is None:
        cls = _classes[kinds, original] = type(
            kinds[0].__name__, (_Translated, *kinds, original), {"_parts": (kinds, original)})
    return cls


def _rebuild(key: tuple | type, args: tuple) -> BaseException:
    cls = _class(*key) if isinstance(key, tuple) else key
    error = cls.__new__(cls)
    OSError.__init__(error, *args)
    return error


def as_requests(error: Exception, *, message: str, proxy: str = "", body: bool = False,
                response=None, request=None) -> requests.RequestException:
    """A new error that is both what requests raises for this failure and the
    class of *error*. *body* says that it broke the read of a streamed body."""
    code = getattr(error, "code", 0)
    kind = _KINDS.get(code, E.RequestException)
    if code == 56 and "CONNECT" in message or code == 7 and proxy:
        kind = E.ProxyError
    elif code == 27 and "URL rejected" in message:
        kind = E.InvalidURL
    elif code == 28 and any(phase in message for phase in _CONNECT_PHASE):
        kind = E.ConnectTimeout
    kinds = (kind,)
    # a broken body has always been a ConnectionError here, and stays one
    if body and not issubclass(kind, E.ConnectionError):
        kinds = (E.ConnectionError,) if kind is E.RequestException else (kind, E.ConnectionError)
    return _class(kinds, type(error))(message, code, response, request=request)
