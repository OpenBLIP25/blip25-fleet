"""HTTP client for the cloud backend command path.

The backend is the single authz + audit + MQTT-publish point. This module is the
ONLY place the Slack app talks to it. Contract (assumed, per the task brief):

    POST {backend}/command
      body: {actor, site, verb, args, confirm, token?}
      auth: Authorization: Bearer <service_token>
      -> {status, detail, token?, expires_at?, result?, latency_ms?}

``status`` values mirror SPEC §3.5 plus authz outcomes from the backend:
    ok | denied | error | timeout | busy | rejected | confirm_required

* ``confirm_required`` (single confirm) — backend wants a confirm=true resubmit.
* ``confirm_required`` + ``token`` (double-confirm) — backend issued a one-shot
  token bound to (actor, site, verb, args); resubmit with that exact token.

Nothing here connects at import time; an ``httpx.AsyncClient`` is created per call
(or injected for tests).
"""

from __future__ import annotations

from typing import Any

import httpx
from pydantic import BaseModel, Field


class CommandResponse(BaseModel):
    """Normalized backend response for a command submission.

    The backend (cloud/backend/app/models.py CommandResponse) signals a needed
    double-confirm with ``status="pending_confirm"`` and the fields
    ``confirm_token`` + ``confirm_expires_in_s``. We accept those via aliases so
    the token is actually surfaced (FIX 6); the legacy ``token`` / ``expires_at``
    names still populate by field name for older/mocked responses.
    """

    status: str
    detail: str = ""
    # Present when the backend issued a one-shot double-confirm token. The
    # backend names it ``confirm_token``; accept that alias.
    token: str | None = Field(default=None, alias="confirm_token")
    expires_at: float | str | None = Field(default=None, alias="confirm_expires_in_s")
    # Final station result payload (mirrors SPEC §3.5 ``result``), when status==ok.
    result: dict[str, Any] | None = None
    latency_ms: int | None = None
    # Echoed correlation id (SPEC: cmd.id) when the backend published a cmd.
    cmd_id: str | None = Field(default=None, alias="cmd_id")

    model_config = {"populate_by_name": True, "extra": "ignore"}


class BackendError(RuntimeError):
    """Raised on transport/protocol failures talking to the backend."""


class BackendClient:
    """Thin async client around ``POST {backend}/command``."""

    def __init__(
        self,
        base_url: str,
        service_token: str,
        *,
        timeout_s: float = 15.0,
        command_timeout_s: float = 60.0,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._service_token = service_token
        self._timeout_s = timeout_s
        self._command_timeout_s = command_timeout_s
        self._client = http_client  # injectable for tests; otherwise per-call

    @property
    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._service_token}",
            "Content-Type": "application/json",
            "User-Agent": "quantar-slack/0.1",
        }

    async def submit_command(
        self,
        *,
        actor: str,
        site: str,
        verb: str,
        args: dict[str, Any],
        confirm: bool = False,
        token: str | None = None,
        timeout_s: float | None = None,
    ) -> CommandResponse:
        """POST a command to the backend and return the normalized response.

        ``actor`` is the Slack user id (``slack:U…`` convention is applied by the
        caller). The backend maps actor→role and authorizes; the app NEVER sends
        a role.
        """
        payload: dict[str, Any] = {
            "actor": actor,
            "site": site,
            "verb": verb,
            "args": args,
            "confirm": confirm,
        }
        if token is not None:
            payload["token"] = token

        url = f"{self._base_url}/command"
        effective_timeout = timeout_s if timeout_s is not None else self._command_timeout_s

        try:
            if self._client is not None:
                resp = await self._client.post(
                    url, json=payload, headers=self._headers, timeout=effective_timeout
                )
            else:
                async with httpx.AsyncClient(timeout=effective_timeout) as client:
                    resp = await client.post(url, json=payload, headers=self._headers)
        except httpx.TimeoutException as exc:
            raise BackendError(f"backend timed out after {effective_timeout}s") from exc
        except httpx.HTTPError as exc:
            raise BackendError(f"backend request failed: {exc}") from exc

        if resp.status_code >= 500:
            raise BackendError(f"backend returned {resp.status_code}")

        try:
            data = resp.json()
        except ValueError as exc:
            raise BackendError("backend returned non-JSON response") from exc

        # A 4xx still carries a structured deny/error body in our contract.
        return CommandResponse.model_validate(data)
