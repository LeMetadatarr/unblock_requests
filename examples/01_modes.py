"""Example — the four transports, all via the same requests.Session API.

Sends a question to archive.org for example.com, then one GET for the copy.

Run::

    python examples/01_modes.py
"""
import requests

from unblock_requests import CloudflareSession


def main() -> None:
    # It is a real requests.Session.
    s = CloudflareSession(flaresolverr_url="http://localhost:8191")
    assert isinstance(s, requests.Session)
    # r = s.get("https://example.com")  # through the solver
    # print(r.status_code, len(r.text))

    # Force the Internet Archive — no infra needed (stale data).
    archived = CloudflareSession(mode="wayback")
    r = archived.get("https://example.com")
    print("wayback:", r.status_code, "Example Domain" in r.text)

    # Live first, archive on failure.
    resilient = CloudflareSession(flaresolverr_url="http://localhost:8191",
                                  wayback_fallback=True)
    print("live first, then archive:", resilient.wayback_fallback)


if __name__ == "__main__":
    main()
