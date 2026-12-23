"""Example 03 — read the Internet Archive (no infrastructure).

Sends requests to archive.org only: for the copies of example.com and example.org.

Run::

    python examples/03_wayback.py
"""
from unblock_requests import CloudflareSession, wayback_html


def main() -> None:
    s = CloudflareSession(mode="wayback")
    r = s.get("https://example.com")
    print("status:", r.status_code, "| Example Domain in text:", "Example Domain" in r.text)

    # The fetch helper is also usable standalone (returns str | None):
    html = wayback_html("https://example.org")
    print("standalone wayback_html got", len(html or ""), "bytes")


if __name__ == "__main__":
    main()
