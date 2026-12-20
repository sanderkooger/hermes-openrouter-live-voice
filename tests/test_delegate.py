from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from sidecar import delegate as d
from sidecar.delegate import HermesDelegate

KEY = "profile-secret-key-123"


def make(handler, **kwargs) -> tuple[HermesDelegate, httpx.AsyncClient]:
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return HermesDelegate(client=client, api_base="http://hermes.test:8642/", profile="coder",
                          api_key=KEY, **kwargs), client


def ok(text: str, session: str | None = "sess-1") -> httpx.Response:
    headers = {"X-Hermes-Session-Id": session} if session else {}
    return httpx.Response(200, headers=headers, json={
        "choices": [{"message": {"role": "assistant", "content": text}, "finish_reason": "stop"}]})


async def test_request_shape_matches_hermes_contract() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return ok("Done.")

    delegate, client = make(handler)
    result = await delegate.ask("  turn off the lights ")
    await client.aclose()

    assert result.ok and result.text == "Done."
    req = seen[0]
    assert req.method == "POST"
    assert str(req.url) == "http://hermes.test:8642/p/coder/v1/chat/completions"
    assert req.headers["authorization"] == f"Bearer {KEY}"
    assert "x-hermes-session-id" not in req.headers
    assert json.loads(req.content) == {
        "model": "coder", "messages": [{"role": "user", "content": "turn off the lights"}], "stream": False}


async def test_session_id_is_continued_on_later_calls() -> None:
    seen: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("x-hermes-session-id"))
        return ok("ok", session="sess-42")

    delegate, client = make(handler)
    await delegate.ask("one")
    await delegate.ask("two")
    await delegate.ask("three")
    await client.aclose()
    assert seen == [None, "sess-42", "sess-42"]
    assert delegate.session_id == "sess-42"


async def test_no_session_header_means_no_continuity() -> None:
    seen: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("x-hermes-session-id"))
        return ok("ok", session=None)

    delegate, client = make(handler)
    await delegate.ask("one")
    await delegate.ask("two")
    await client.aclose()
    assert seen == [None, None]


async def test_two_delegates_do_not_share_sessions() -> None:
    counter = iter(range(100))

    def handler(request: httpx.Request) -> httpx.Response:
        return ok("ok", session=request.headers.get("x-hermes-session-id") or f"s{next(counter)}")

    a, client = make(handler)
    b = HermesDelegate(client=client, api_base="http://hermes.test:8642", profile="coder", api_key=KEY)
    await a.ask("x")
    await b.ask("y")
    await client.aclose()
    assert a.session_id == "s0" and b.session_id == "s1"


async def test_rejected_session_is_dropped_and_retried_once() -> None:
    seen: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sid = request.headers.get("x-hermes-session-id")
        seen.append(sid)
        if sid == "stale":
            return httpx.Response(409, json={"error": {"message": "permission_denied"}})
        return ok("fresh answer", session="new")

    delegate, client = make(handler)
    delegate.session_id = "stale"
    result = await delegate.ask("hi")
    await client.aclose()
    assert seen == ["stale", None]
    assert result.ok and result.text == "fresh answer" and delegate.session_id == "new"


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        (httpx.Response(401, json={"error": {"message": "Invalid gateway API key"}}), d.MSG_AUTH),
        (httpx.Response(403, json={}), d.MSG_AUTH),
        (httpx.Response(404, json={"error": "Unknown or unconfigured profile"}), d.MSG_UNREACHABLE),
        (httpx.Response(429, json={"error": {"message": "Too many concurrent runs"}}), d.MSG_UNREACHABLE),
        (httpx.Response(502, json={"error": {"message": "Agent run did not produce a response."}}), d.MSG_FAILED),
        (httpx.Response(500, text="<html>boom</html>"), d.MSG_FAILED),
        (httpx.Response(200, json={"choices": [{"message": {"content": ""}}],
                                   "error": {"message": "model exploded"}}), d.MSG_FAILED),
        (httpx.Response(200, json={"choices": [{"message": {"content": "   "}}]}), d.MSG_EMPTY),
        (httpx.Response(200, json={"choices": []}), d.MSG_EMPTY),
        (httpx.Response(200, text="not json"), d.MSG_EMPTY),
    ],
)
async def test_failures_become_short_apologies(response: httpx.Response, expected: str) -> None:
    delegate, client = make(lambda request: response)
    result = await delegate.ask("do it")
    await client.aclose()
    assert not result.ok and result.text == expected
    assert len(result.text) < 100


async def test_network_error_and_timeout_never_raise() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    def slow(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    delegate, client = make(refuse)
    assert (await delegate.ask("x")).text == d.MSG_UNREACHABLE
    await client.aclose()
    delegate, client = make(slow)
    assert (await delegate.ask("x")).text == d.MSG_TIMEOUT
    await client.aclose()


async def test_usable_again_after_failure() -> None:
    calls = iter([httpx.Response(500, json={}), ok("back")])
    delegate, client = make(lambda request: next(calls))
    assert not (await delegate.ask("x")).ok
    assert (await delegate.ask("x")).text == "back"
    await client.aclose()


async def test_empty_task_does_not_call_hermes() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("must not be called")

    delegate, client = make(handler)
    assert (await delegate.ask("  ")).text == d.MSG_NO_TASK
    await client.aclose()


async def test_cancellation_aborts_the_http_request() -> None:
    started = asyncio.Event()
    aborted = asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        started.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            aborted.set()
            raise
        return ok("too late")

    delegate, client = make(handler)
    task = asyncio.create_task(delegate.ask("long job"))
    await asyncio.wait_for(started.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert aborted.is_set()
    await client.aclose()


async def test_timeout_setting_is_applied() -> None:
    captured: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured.update(request.extensions["timeout"])
        return ok("ok")

    delegate, client = make(handler, timeout_s=300)
    await delegate.ask("x")
    await client.aclose()
    assert captured["read"] == 300 and captured["connect"] == 10


async def test_long_answers_are_truncated_and_content_parts_joined() -> None:
    delegate, client = make(lambda r: ok("x" * (d.MAX_OUTPUT_CHARS + 500)))
    result = await delegate.ask("x")
    assert result.ok and len(result.text) < d.MAX_OUTPUT_CHARS + 100 and "truncated" in result.text
    await client.aclose()

    parts = {"choices": [{"message": {"content": [{"type": "text", "text": "a"}, {"type": "text", "text": "b"}]}}]}
    delegate, client = make(lambda r: httpx.Response(200, json=parts))
    assert (await delegate.ask("x")).text == "a\nb"
    await client.aclose()


async def test_key_never_appears_in_logs_or_repr(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level("DEBUG")
    delegate, client = make(lambda r: httpx.Response(401, json={"error": {"message": "bad key"}}))
    await delegate.ask("x")
    await client.aclose()
    assert KEY not in caplog.text and KEY not in repr(delegate)
