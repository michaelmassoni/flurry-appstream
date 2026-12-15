"""A small HTTPS client: one keep-alive connection per thread and host, with retries.

The binary cache serves `.ls` listings zstd-compressed (Content-Encoding: zstd) and NARs
as plain files; both go through here.
"""

import http.client
import threading
import time
from compression import zstd
from contextlib import contextmanager
from urllib.parse import urlsplit

USER_AGENT = "flurry-appstream (+https://github.com/michaelmassoni/flurry-appstream)"
RETRIES = 5
TIMEOUT = 60


class HTTPError(Exception):
    pass


_local = threading.local()


def _connection(host: str) -> http.client.HTTPSConnection:
    conns = getattr(_local, "conns", None)
    if conns is None:
        conns = _local.conns = {}
    conn = conns.get(host)
    if conn is None:
        conn = conns[host] = http.client.HTTPSConnection(host, timeout=TIMEOUT)
    return conn


def _drop(host: str) -> None:
    conn = getattr(_local, "conns", {}).pop(host, None)
    if conn is not None:
        conn.close()


def _split(url: str) -> tuple[str, str]:
    parts = urlsplit(url)
    path = parts.path or "/"
    if parts.query:
        path += "?" + parts.query
    return parts.netloc, path


def _send(url: str, headers: dict) -> http.client.HTTPResponse:
    """Sends a GET, following redirects; the caller reads or closes the response."""
    for _ in range(5):
        host, path = _split(url)
        conn = _connection(host)
        try:
            conn.request("GET", path, headers={"User-Agent": USER_AGENT, **headers})
            resp = conn.getresponse()
        except (OSError, http.client.HTTPException):
            _drop(host)
            raise
        if resp.status in (301, 302, 303, 307, 308):
            location = resp.getheader("Location")
            resp.read()
            if not location:
                raise HTTPError(f"{url}: redirect without Location")
            url = location if "://" in location else f"https://{host}{location}"
            continue
        return resp
    raise HTTPError(f"{url}: too many redirects")


def _retrying(fn, url):
    delay = 1.0
    for attempt in range(RETRIES):
        try:
            return fn()
        except (OSError, http.client.HTTPException, HTTPError) as e:
            if attempt == RETRIES - 1:
                raise HTTPError(f"{url}: {e}") from e
            time.sleep(delay)
            delay *= 2
    raise AssertionError


def get(url: str, *, accept_zstd: bool = False) -> bytes | None:
    """The body of url, or None on 404. Retries other failures."""

    def once():
        resp = _send(url, {"Accept-Encoding": "zstd"} if accept_zstd else {})
        try:
            body = resp.read()
        except (OSError, http.client.HTTPException):
            _drop(_split(url)[0])
            raise
        if resp.status == 404:
            return None
        if resp.status >= 500 or resp.status == 429:
            raise HTTPError(f"HTTP {resp.status}")
        if resp.status != 200:
            raise HTTPError(f"HTTP {resp.status}")
        if (resp.getheader("Content-Encoding") or "").lower() == "zstd":
            body = zstd.decompress(body)
        return body

    return _retrying(once, url)


@contextmanager
def stream(url: str):
    """The response for url as a file object. Reading it partly is fine: the connection is
    dropped afterwards unless the body was read to the end."""
    resp = _retrying(lambda: _check(_send(url, {}), url), url)
    host = _split(url)[0]
    try:
        yield resp
    finally:
        if not resp.isclosed():
            _drop(host)


def _check(resp, url):
    if resp.status != 200:
        resp.read()
        raise HTTPError(f"{url}: HTTP {resp.status}")
    return resp
