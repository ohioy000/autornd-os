"""A 504 from the gateway on the answer call is retried, bounded, counted and accounted.

**The measurement this exists for.** The first hold-out asked again of the harness (2026-11-24,
docs/reviews/2026-11-24-first-holdout-same-set.md) lost 13 of its 126 units to ``504: The operation was
aborted`` on the answer call, 11 of them in its third draw. The call had no retry for a 504 (a 429 had one),
so each of those units ended blocked with no answer. Whether a retry within 6 seconds is served is not
measured; these tests pin that the retry is made, bounded, counted by class, and accounted like the
transport retries (a dispatched attempt that fails keeps its own worst case, by identity, and the retry is
refused when it does not fit).

These tests simulate the condition end to end rather than asserting the shape of the fix (convention 22).
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import httpx
import pytest

from autornd.routing import openrouter as orm
from autornd.routing.openrouter import OpenRouterClient


class _Resp:
    """Enough of an httpx response for the client's error path."""

    def __init__(self, status_code, payload, text=""):
        self.status_code = status_code
        self._payload = payload
        self.text = text or str(payload)
        self.request = httpx.Request("POST", "https://example.invalid/x")

    def json(self):
        return self._payload

    def raise_for_status(self):
        pass


def _ok():
    return _Resp(200, {"choices": [{"message": {"content": "{}"},
                                    "finish_reason": "stop"}],
                       "usage": {"prompt_tokens": 1, "completion_tokens": 1,
                                 "cost": 0.001}})


def _status(code):
    """The measured failure: the gateway's body said the operation was aborted."""
    return _Resp(code, {"error": {"message": "The operation was aborted"}},
                 text="The operation was aborted")


class _Http:
    def __init__(self, posts):
        self._posts = list(posts)
        self.calls = 0

    async def post(self, path, json):
        self.calls += 1
        outcome = self._posts.pop(0) if self._posts else _ok()
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


@pytest.fixture
def no_sleep(monkeypatch):
    slept = []

    async def fake_sleep(d):
        slept.append(d)

    monkeypatch.setattr(orm.asyncio, "sleep", fake_sleep)
    return slept


@pytest.fixture
def rates(monkeypatch):
    table: dict[str, tuple[float, float]] = {}
    monkeypatch.setattr(orm, "_model_pricing", table)
    return table


def _client_with(http, monkeypatch):
    client = OpenRouterClient(api_key="test")
    monkeypatch.setattr(client, "_get_client", AsyncMock(return_value=http))
    return client


async def _chat(client, **kw):
    return await client.chat(function="engineering", system_prompt="s",
                             user_message="u", **kw)


@pytest.mark.asyncio
class TestAGatewayTimeoutIsRetried:
    async def test_a_504_that_clears_completes_the_call(self, monkeypatch, no_sleep):
        http = _Http([_status(504), _ok()])
        client = _client_with(http, monkeypatch)
        out = await _chat(client)
        assert out.content == "{}"
        assert http.calls == 2, "the retry did not happen"
        assert no_sleep == [orm._GATEWAY_TIMEOUT_BACKOFF_S]
        assert client.retries_by_kind.get("gateway_timeout") == 1, (
            "the retry was not counted by its class")
        assert "gateway_timeout" in client.retry_reconciliation()[
            "excluded_from_rejection_counters"]

    async def test_a_retried_504_books_the_failed_attempt_s_liability(
            self, monkeypatch, no_sleep, rates):
        """The aborted attempt was dispatched and may have been billed: it keeps its own worst case."""
        http = _Http([_status(504), _ok()])
        client = _client_with(http, monkeypatch)
        model = client.get_model("engineering")
        rates[model] = (0.0, 1e-5)      # 5,000 tokens -> $0.05
        client.spend_ceiling = 0.20
        out = await _chat(client, model=model, max_tokens=5_000)
        assert out.content == "{}"
        assert client.unreconciled_liability == pytest.approx(0.05, abs=1e-6)
        assert [f["kind"] for f in client.failed_after_dispatch] == ["error_status"]
        assert client.spend == pytest.approx(0.001, abs=1e-6)

    async def test_a_retry_that_does_not_fit_is_refused(
            self, monkeypatch, no_sleep, rates):
        http = _Http([_status(504), _ok()])
        client = _client_with(http, monkeypatch)
        model = client.get_model("engineering")
        rates[model] = (0.0, 1e-5)
        client.spend_ceiling = 0.08     # 0.05 booked, 0.03 left
        with pytest.raises(orm.SpendGuardRefused):
            await _chat(client, model=model, max_tokens=5_000)
        assert http.calls == 1, "the retry was made despite the ceiling"
        assert not no_sleep

    async def test_the_attempts_are_bounded_and_the_backoff_doubles(
            self, monkeypatch, no_sleep, rates):
        http = _Http([_status(504)] * 10)
        client = _client_with(http, monkeypatch)
        model = client.get_model("engineering")
        rates[model] = (0.0, 1e-5)
        client.spend_ceiling = 1.0
        with pytest.raises(httpx.HTTPStatusError):
            await _chat(client, model=model, max_tokens=5_000)
        assert http.calls == orm._GATEWAY_TIMEOUT_ATTEMPTS, (
            "a pinned tier cannot fall back, so this must not retry forever")
        assert no_sleep == [orm._GATEWAY_TIMEOUT_BACKOFF_S * 2 ** i
                            for i in range(orm._GATEWAY_TIMEOUT_ATTEMPTS - 1)]
        # every dispatched attempt keeps its own worst case: each booked before its retry, the last by the call site
        assert client.unreconciled_liability == pytest.approx(
            0.05 * orm._GATEWAY_TIMEOUT_ATTEMPTS, abs=1e-6)
        assert len(client.failed_after_dispatch) == orm._GATEWAY_TIMEOUT_ATTEMPTS

    async def test_other_server_errors_are_not_retried(self, monkeypatch, no_sleep):
        """Typed on the status: only the 504 measured is retried; a 500 is a verdict about the serving."""
        for code in (500, 502, 503):
            http = _Http([_status(code), _ok()])
            client = _client_with(http, monkeypatch)
            with pytest.raises(httpx.HTTPStatusError):
                await _chat(client)
            assert http.calls == 1, f"a {code} was retried"
        assert not no_sleep

    async def test_an_interrupted_backoff_releases_the_retry_s_reservation(
            self, monkeypatch, rates):
        """A cancellation in the backoff must not leave the retry's worst case reserved."""
        async def cancelled_sleep(d):
            raise asyncio.CancelledError()

        monkeypatch.setattr(orm.asyncio, "sleep", cancelled_sleep)
        http = _Http([_status(504), _ok()])
        client = _client_with(http, monkeypatch)
        model = client.get_model("engineering")
        rates[model] = (0.0, 1e-5)
        client.spend_ceiling = 0.20
        with pytest.raises(asyncio.CancelledError):
            await _chat(client, model=model, max_tokens=5_000)
        assert http.calls == 1, "the retry left before the backoff ended"
        assert client.reserved == pytest.approx(0.0, abs=1e-9), (
            "the retry's reservation was left held")
        assert client._in_flight == 0


class _LocalGateway:
    """A real HTTP server on loopback that answers the chat endpoint with the 504 the provider gave, then
    a good reply: the client's own transport carries the retry, nothing is mocked."""

    def __init__(self, statuses):
        import http.server
        import json
        import threading

        outer = self
        self.statuses = list(statuses)
        self.requests = 0

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802 (the method name http.server dispatches on)
                self.rfile.read(int(self.headers.get("Content-Length", 0)))
                outer.requests += 1
                status = outer.statuses.pop(0) if outer.statuses else 200
                if status == 200:
                    body = json.dumps({"choices": [{"message": {"content": "{}"},
                                                    "finish_reason": "stop"}],
                                       "usage": {"prompt_tokens": 1, "completion_tokens": 1,
                                                 "cost": 0.001}}).encode()
                else:
                    body = json.dumps({"error": {"message": "The operation was aborted"}}).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.mark.asyncio
class TestAgainstARealServer:
    async def test_two_real_504s_then_a_reply_deliver_the_answer(self, monkeypatch):
        gateway = _LocalGateway([504, 504, 200])
        monkeypatch.setattr(orm, "_GATEWAY_TIMEOUT_BACKOFF_S", 0.01)
        client = OpenRouterClient(api_key="test", base_url=gateway.url)
        try:
            out = await _chat(client)
        finally:
            await client._client.aclose()
            gateway.close()
        assert out.content == "{}"
        assert gateway.requests == 3, "the real server was not asked three times"
        assert client.retries_by_kind.get("gateway_timeout") == 2

    async def test_real_504s_past_the_bound_end_the_unit(self, monkeypatch):
        gateway = _LocalGateway([504] * (orm._GATEWAY_TIMEOUT_ATTEMPTS + 2))
        monkeypatch.setattr(orm, "_GATEWAY_TIMEOUT_BACKOFF_S", 0.01)
        client = OpenRouterClient(api_key="test", base_url=gateway.url)
        try:
            with pytest.raises(httpx.HTTPStatusError) as raised:
                await _chat(client)
        finally:
            await client._client.aclose()
            gateway.close()
        assert gateway.requests == orm._GATEWAY_TIMEOUT_ATTEMPTS, (
            "a pinned tier cannot fall back: the bound's requests and no more")
        assert "The operation was aborted" in str(raised.value)


@pytest.mark.asyncio
class TestABadWindowIsRiddenOut:
    """Sized from the 2026-11-24 run: 504s on one pin came and went over minutes, each 16 to 88 s after the call
    left, while other calls to the same pin were served. A retry seconds later lands in the same bad minute."""

    async def test_four_504s_in_a_row_then_a_served_call_delivers(self, monkeypatch, no_sleep, rates):
        http = _Http([_status(504)] * 4 + [_ok()])
        client = _client_with(http, monkeypatch)
        model = client.get_model("engineering")
        rates[model] = (0.0, 1e-5)
        client.spend_ceiling = 1.0
        out = await _chat(client, model=model, max_tokens=5_000)
        assert out.content == "{}"
        assert http.calls == 5

    async def test_the_waits_reach_minutes_not_seconds(self, monkeypatch, no_sleep):
        http = _Http([_status(504)] * 10)
        client = _client_with(http, monkeypatch)
        with pytest.raises(httpx.HTTPStatusError):
            await _chat(client)
        assert sum(no_sleep) >= 200, (
            f"{sum(no_sleep)} s of waiting does not reach past a bad minute")
        assert sum(no_sleep) <= 600, "the wait must stay well inside the 1,800 s run budget"
