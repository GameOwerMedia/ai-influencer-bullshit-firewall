"""Shared test helpers: a fake fetcher, a fake clock, fixture loading. No network is ever opened."""
from __future__ import annotations

import datetime as dt
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2] / "skills" / "ai-influencer-bullshit-firewall" / "scripts"
FIXTURES = Path(__file__).resolve().parent / "fixtures"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

FIXED_NOW = dt.datetime(2026, 12, 10, 12, 0, 0, tzinfo=dt.timezone.utc)


def now():
    return FIXED_NOW


def fx_bytes(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def fx_json(name: str):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


class Unexpected(BaseException):
    """Raised by the fake fetcher for a request no test expected. A BaseException so no 'except Exception' hides it."""


class Resp:
    def __init__(self, status=200, body=b"", headers=None, url=None, truncated=False):
        self.status, self.headers, self.url, self.truncated = status, headers if headers is not None else {}, url, truncated
        self.body = body.encode("utf-8") if isinstance(body, str) else body


class GuardRefused(Exception):
    """Stands in for a repo fetcher's address-guard refusal (name contains 'Refus')."""

    code = "REFUSED_BY_GUARD"


GuardRefused.__name__ = "Refused"


class FetchTimeout(Exception):
    code = "TIMEOUT"


class FakeNet:
    """Routes: exact URL, else longest registered prefix. A route is a Resp, an Exception instance, or a callable."""

    def __init__(self):
        self.routes: dict[str, object] = {}
        self.calls: list[tuple[str, str, dict]] = []

    def add(self, url, status=200, body=b"", headers=None, final_url=None, truncated=False, exc=None):
        self.routes[url] = exc if exc is not None else Resp(status, body, headers, final_url or url, truncated)
        return self

    def add_resp(self, url, resp):
        self.routes[url] = resp
        return self

    def __call__(self, url, method="GET", headers=None):
        self.calls.append((url, method, dict(headers or {})))
        route = self.routes.get(url)
        if route is None:
            keys = [k for k in self.routes if url.startswith(k)]
            route = self.routes[max(keys, key=len)] if keys else None
        if route is None:
            raise Unexpected(f"unexpected request {method} {url}")
        if callable(route):
            route = route(url, method, headers)
        if isinstance(route, BaseException):
            raise route
        if isinstance(route, Resp) and route.url is None:
            route.url = url
        return route

    def urls(self):
        return [c[0] for c in self.calls]


class Clock:
    def __init__(self, start=1000.0):
        self.t = start
        self.sleeps: list[float] = []

    def __call__(self):
        return self.t

    def sleep(self, d):
        self.sleeps.append(d)
        self.t += d

    def advance(self, d):
        self.t += d
