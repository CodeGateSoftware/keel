"""`_build_broker` never hands the engine a coinbase broker that can wait forever (#1024).

The live agent hung for 13 days on 2026-11-21: one `get_candles` read blocked in `SSL_read` on a
connection the peer never answered, because the agent's broker was built with `timeout=None` --
which `requests` reads as "no limit". launchd will not start a job whose previous instance is
still alive, so every hourly trigger after it was skipped and the deployment traded nothing.

These tests drive the REAL `coinbase.rest.RESTClient` the seam constructs and capture the
`timeout` it hands `requests` on an actual call, so they pin the bound where it takes effect --
not a constructor kwarg that a later SDK could store and ignore.
"""

from __future__ import annotations

from typing import Any

import requests

from keel.commands import _common


def _requests_timeout_of_a_real_call(monkeypatch, **build_kwargs: Any) -> Any:
    """Build the coinbase broker through `_build_broker` with the real SDK client, make one
    public market-data call, and return the `timeout` `requests` was asked to honour."""
    from keel_broker_api import registry

    built: list[Any] = []

    def factory(transport: Any, **_kwargs: Any) -> Any:
        built.append(transport)

        class _Adapter:
            def verify_cash_account(self) -> None:
                return None

        return _Adapter()

    factory.__module__ = "keel_broker_coinbase.adapter"
    monkeypatch.setattr(registry, "load_broker", lambda _venue: factory)
    monkeypatch.setattr("keel.config.load_secrets", lambda: {"api_key": None, "api_secret": None})

    seen: list[Any] = []

    def fake_request(self, method, url, **kwargs):  # noqa: ANN001 -- requests' own signature
        seen.append(kwargs.get("timeout"))
        response = requests.Response()
        response.status_code = 200
        response._content = b'{"iso": "2026-12-04T00:00:00Z", "epochSeconds": "0"}'
        return response

    monkeypatch.setattr(requests.Session, "request", fake_request)

    _common._build_broker(_config(), **build_kwargs)

    assert len(built) == 1, "the seam did not construct exactly one coinbase transport"
    built[0].get_unix_time()
    assert len(seen) == 1, "the call never reached requests -- the capture proves nothing"
    return seen[0]


def test_the_default_coinbase_build_bounds_every_request(monkeypatch) -> None:
    """The agent's path (`_build_broker(config, repo=repo)`) passes no timeout; that must still
    mean a finite one, or one silent peer stops live trading indefinitely."""
    timeout = _requests_timeout_of_a_real_call(monkeypatch)

    assert timeout is not None, "requests was given timeout=None: a stalled read blocks forever"
    assert timeout == _common.VENUE_TIMEOUT_SEC


def test_an_explicit_timeout_still_wins(monkeypatch) -> None:
    """`keel withdrawals show` asks for its own bound; the default must not override it."""
    assert _requests_timeout_of_a_real_call(monkeypatch, timeout=15) == 15


def _config() -> Any:
    class _Broker:
        name = "coinbase"
        endpoint = None
        data_feed = None

    class _Config:
        broker = _Broker()

    return _Config()
