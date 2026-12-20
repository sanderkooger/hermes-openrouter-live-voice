"""Hermes api_server client — the "brain" behind the ``ask_hermes`` tool.

One :class:`HermesDelegate` per voice connection. It remembers the Hermes session
id (``X-Hermes-Session-Id``) so repeated calls continue the same Hermes session.

:meth:`HermesDelegate.ask` never raises for network/HTTP problems — it returns a
short apology for the voice model to speak. It *does* propagate
:class:`asyncio.CancelledError`, which aborts the in-flight HTTP request (barge-in).
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any

import httpx

log = logging.getLogger(__name__)

SESSION_HEADER = "X-Hermes-Session-Id"
MAX_OUTPUT_CHARS = 8000

MSG_UNREACHABLE = "I couldn't reach the agent just now."
MSG_TIMEOUT = "Sorry, the agent took too long to answer."
MSG_AUTH = "Sorry, I couldn't reach the agent just now: it rejected my credentials."
MSG_FAILED = "Sorry, the agent ran into a problem and couldn't finish that."
MSG_EMPTY = "Sorry, the agent finished but didn't give me an answer."
MSG_NO_TASK = "I didn't catch what to ask the agent. Ask the user to repeat the request."

_SESSION_ID_RE = re.compile(r"^[\x21-\x7e]{1,256}$")  # visible ASCII, no spaces/control chars


@dataclass(frozen=True)
class DelegateResult:
    text: str
    ok: bool


def _extract_content(body: Any) -> str:
    try:
        content = body["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        return ""
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):  # content parts
        parts = [p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") == "text"]
        return "\n".join(p for p in parts if isinstance(p, str)).strip()
    return ""


def _extract_error(body: Any) -> str:
    if isinstance(body, dict):
        err = body.get("error")
        if isinstance(err, dict) and isinstance(err.get("message"), str):
            return err["message"][:300]
        if isinstance(err, str):
            return err[:300]
    return ""


def _truncate(text: str) -> str:
    if len(text) <= MAX_OUTPUT_CHARS:
        return text
    return text[:MAX_OUTPUT_CHARS].rstrip() + "\n[answer truncated for voice; summarise what you have]"


class HermesDelegate:
    def __init__(
        self,
        *,
        client: httpx.AsyncClient,
        api_base: str,
        profile: str,
        api_key: str,
        timeout_s: float = 300.0,
    ) -> None:
        self._client = client
        self._url = f"{api_base.rstrip('/')}/p/{profile}/v1/chat/completions"
        self._profile = profile
        self._api_key = api_key
        self._timeout = httpx.Timeout(timeout_s, connect=min(10.0, timeout_s))
        self.session_id: str | None = None

    def __repr__(self) -> str:  # never expose the key
        return f"HermesDelegate(profile={self._profile!r}, session_id={self.session_id!r})"

    async def ask(self, task: str) -> DelegateResult:
        task = (task or "").strip()
        if not task:
            return DelegateResult(MSG_NO_TASK, False)
        try:
            response = await self._post(task)
            if response.status_code in (404, 409) and self.session_id:
                # The remembered session is gone or not ours any more: start a fresh one.
                log.warning("hermes[%s]: session rejected (HTTP %d); starting a new session",
                            self._profile, response.status_code)
                self.session_id = None
                response = await self._post(task)
        except httpx.TimeoutException:
            log.warning("hermes[%s]: delegate call timed out", self._profile)
            return DelegateResult(MSG_TIMEOUT, False)
        except httpx.HTTPError as exc:
            log.warning("hermes[%s]: delegate call failed: %s", self._profile, type(exc).__name__)
            return DelegateResult(MSG_UNREACHABLE, False)
        return self._interpret(response)

    async def _post(self, task: str) -> httpx.Response:
        headers = {"Authorization": f"Bearer {self._api_key}"}
        if self.session_id:
            headers[SESSION_HEADER] = self.session_id
        payload = {
            "model": self._profile,
            "messages": [{"role": "user", "content": task}],
            "stream": False,
        }
        return await self._client.post(self._url, json=payload, headers=headers, timeout=self._timeout)

    def _interpret(self, response: httpx.Response) -> DelegateResult:
        status = response.status_code
        try:
            body: Any = response.json()
        except ValueError:
            body = None

        # Hermes returns the session id on failures too (e.g. 502 agent_incomplete).
        session_id = response.headers.get(SESSION_HEADER, "").strip()
        if session_id and _SESSION_ID_RE.match(session_id) and not 400 <= status < 500:
            self.session_id = session_id

        if status in (401, 403):
            log.error("hermes[%s]: HTTP %d — check HERMES_API_KEY_<PERSONA> matches the "
                      "profile's API_SERVER_KEY", self._profile, status)
            return DelegateResult(MSG_AUTH, False)
        if status >= 400:
            log.warning("hermes[%s]: HTTP %d: %s", self._profile, status,
                        _extract_error(body) or "(no error message)")
            return DelegateResult(MSG_FAILED if status >= 500 else MSG_UNREACHABLE, False)

        content = _extract_content(body)
        if not content:
            log.warning("hermes[%s]: empty answer: %s", self._profile,
                        _extract_error(body) or "(no error message)")
            return DelegateResult(MSG_FAILED if _extract_error(body) else MSG_EMPTY, False)
        return DelegateResult(_truncate(content), True)
