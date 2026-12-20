"""The web over HTTP: pages as text and files as bytes, tried again when a site is busy."""

import time

import requests

HEADERS = {"User-Agent": "Tellio/0.1 (local story fetcher)"}
Error = requests.RequestException


def session():
    """One connection pool for many requests to the same site."""
    return requests.Session()


def page(url, session, tries=1):
    """The page as text. A failed request is tried again after 5 s, then 15 s, …;
    a 429 or 503 waits for its Retry-After (at least 60 s without one)."""
    for attempt in range(tries):
        try:
            r = session.get(url, headers=HEADERS, timeout=30)
            r.raise_for_status()
            r.encoding = r.apparent_encoding or "utf-8"
            return r.text
        except Error as error:
            if attempt == tries - 1:
                raise
            delay = 5 * 3 ** attempt
            response = getattr(error, "response", None)
            if response is not None and response.status_code in (429, 503):
                retry_after = response.headers.get("Retry-After", "")
                delay = max(delay, int(retry_after) if retry_after.isdigit() else 60)
                print(f"  service returned {response.status_code}, retrying after {delay}s")
            time.sleep(delay)


def file(url, session=None, referer=None, timeout=30):
    """The file's bytes; referer for hosts that check it."""
    headers = {**HEADERS, **({"Referer": referer} if referer else {})}
    r = (session or requests).get(url, headers=headers, timeout=timeout)
    r.raise_for_status()
    return r.content
