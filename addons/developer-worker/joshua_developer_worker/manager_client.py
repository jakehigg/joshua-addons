"""The client of the worker API on the manager.

Every call sends ``Authorization: Bearer <TASK_TOKEN>`` and ``X-Task-Id``.
A connection error is tried again, with a longer wait
each time (at most ``MAX_BACKOFF_S``), until ``grace_s`` seconds pass from the
first failure. The manager can restart while a worker runs: a deploy, or a
changed Secret. The worker keeps its session and its commits through the gap,
and its next call reaches the new manager. A 409
means the task ended; it is never retried and raises ``TaskEnded``. Any other
reply that is not 2xx raises ``ManagerError`` with the status and the reason
the manager gave.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field

from joshua_developer_worker.log import get_logger

logger = get_logger("joshua_developer_worker.manager_client")

# How long a worker tries to reach a manager that does not answer (MANAGER_GRACE_S).
DEFAULT_GRACE_S = 600.0
BACKOFF_S = 1.0
MAX_BACKOFF_S = 15.0
# The manager holds GET /worker/answer open for up to 25 s.
ANSWER_READ_S = 40.0
TIMEOUT = httpx.Timeout(connect=10.0, read=30.0, write=30.0, pool=10.0)
# A bundle can be large; its upload and download get more time.
BUNDLE_TIMEOUT = httpx.Timeout(connect=10.0, read=300.0, write=300.0, pool=10.0)


class Report(BaseModel):
    """The report of a task. The same fields as ``runtime.Report`` on the manager."""

    model_config = ConfigDict(extra="forbid")

    status: Literal["success", "failed", "blocked", "timed_out"]
    summary: str = ""
    files_changed: list[str] = Field(default_factory=list)
    tests_run: list[str] = Field(default_factory=list)
    open_question: str | None = None
    pushed: bool = False
    head: str | None = None
    # The commit of the branch after the checkout, before the session.
    clone_head: str | None = None
    # True when this worker made the branch: the remote did not have it.
    created_branch: bool = False
    commit_hash: str | None = None
    # The status the session reached when the push then failed, or None.
    unpushed_status: Literal["success", "failed", "blocked", "timed_out"] | None = None
    # True when the manager stored a bundle of the commits that were not pushed.
    bundle_saved: bool = False
    error: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    estimated_cost: float | None = None
    log: str = ""


class TaskEnded(Exception):
    """The manager answered 409: the task has ended."""


class NotSent(Exception):
    """The manager stored the question, but nobody gets it (``no_destination``, ``send_failed``)."""

    def __init__(self, reason: str) -> None:
        super().__init__(f"the question was not sent: {reason}")
        self.reason = reason


class ManagerError(Exception):
    """The manager answered with a status that is not 2xx and not 409."""

    def __init__(self, status: int, reason: str) -> None:
        super().__init__(f"the manager answered {status}: {reason}")
        self.status = status
        self.reason = reason


def _reason(response: httpx.Response) -> str:
    try:
        data = response.json()
    except ValueError:
        return "unknown"
    if isinstance(data, dict) and isinstance(data.get("error"), str):
        return data["error"]
    return "unknown"


class ManagerClient:
    """Calls the worker API of one task."""

    def __init__(
        self,
        base_url: str,
        task_id: str,
        token: str,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        grace_s: float = DEFAULT_GRACE_S,
        backoff_s: float = BACKOFF_S,
    ) -> None:
        self.task_id = task_id
        self.grace_s = grace_s
        self.backoff_s = backoff_s
        self._http = httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            headers={"Authorization": f"Bearer {token}", "X-Task-Id": task_id},
            timeout=TIMEOUT,
            transport=transport,
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def _call(
        self,
        method: str,
        path: str,
        *,
        json: dict[str, Any] | None = None,
        params: dict[str, str] | None = None,
        content: bytes | None = None,
        http_timeout: httpx.Timeout | None = None,
    ) -> httpx.Response:
        attempt = 0
        give_up: float | None = None
        while True:
            try:
                response = await self._http.request(
                    method,
                    path,
                    json=json,
                    params=params,
                    content=content,
                    timeout=http_timeout or TIMEOUT,
                )
            except httpx.TransportError as exc:
                # A 503 is not tried again: the manager uses it for a reason,
                # such as token_missing. A manager that is away refuses the
                # connection or does not answer.
                now = time.monotonic()
                give_up = now + self.grace_s if give_up is None else give_up
                if now >= give_up:
                    raise
                attempt += 1
                logger.warning(
                    {
                        "message": "the manager did not answer; trying again",
                        "task_id": self.task_id,
                        "path": path,
                        "attempt": attempt,
                        "error_type": type(exc).__name__,
                    }
                )
                delay = min(self.backoff_s * 2 ** min(attempt - 1, 10), MAX_BACKOFF_S)
                await asyncio.sleep(min(delay, max(give_up - now, 0.0)))
                continue
            if response.status_code == 409:
                raise TaskEnded(path)
            if response.status_code >= 300:
                raise ManagerError(response.status_code, _reason(response))
            return response

    async def brief(self) -> dict[str, Any]:
        """The brief of the task, with the git token."""
        response = await self._call("GET", "/worker/brief")
        data = response.json()
        if not isinstance(data, dict):
            raise ManagerError(response.status_code, "bad_brief")
        return data

    async def running(self) -> None:
        """Tell the manager the session starts."""
        await self._call("POST", "/worker/running")

    async def log(self, text: str) -> bool:
        """Add text to the session log. Returns False when the manager dropped it."""
        response = await self._call("POST", "/worker/log", json={"text": text})
        return bool(response.json().get("appended", False))

    async def limits(self, name: str, used_pct: float, resets_at: str | None) -> bool:
        """Tell the manager one usage limits window that the session saw.

        Returns True when the window paused the run of the task. The task
        that runs goes on to its end in both cases.
        """
        response = await self._call(
            "POST",
            "/worker/limits",
            json={"name": name, "used_pct": used_pct, "resets_at": resets_at},
        )
        return bool(response.json().get("paused", False))

    async def ask(self, question: str, wait_s: float, poll_pause_s: float = 0.0) -> str | None:
        """Ask the person's assistant a question and wait for the answer.

        Returns the answer, or None when ``wait_s`` seconds pass first. Raises
        TaskEnded when the task ends while the worker waits, and NotSent at
        once when the manager says nobody gets the question.
        """
        asked = await self._call("POST", "/worker/ask", json={"question": question})
        data = asked.json() if asked.content else {}
        if isinstance(data, dict) and data.get("sent") is False:
            raise NotSent(str(data.get("reason") or "unknown"))
        read = httpx.Timeout(connect=10.0, read=ANSWER_READ_S, write=30.0, pool=10.0)
        deadline = time.monotonic() + wait_s
        while time.monotonic() < deadline:
            response = await self._call("GET", "/worker/answer", http_timeout=read)
            if response.status_code == 200:
                answer = response.json().get("answer")
                if isinstance(answer, str):
                    return answer
            if poll_pause_s:
                await asyncio.sleep(poll_pause_s)
        return None

    async def read_reference(self, uri: str) -> str:
        """The content of one reference of the task.

        ``uri`` must be in the reference list of the task. The manager
        answers 404 for every other URI, which raises ManagerError.
        """
        response = await self._call("GET", "/worker/reference", params={"uri": uri})
        data = response.json()
        if not isinstance(data, dict) or not isinstance(data.get("content"), str):
            raise ManagerError(response.status_code, "bad_reference")
        return data["content"]

    async def stop_ask(self) -> int:
        """Tell the manager the worker stopped waiting. Returns the task's paused seconds."""
        response = await self._call("POST", "/worker/ask/stop")
        return int(response.json().get("paused_s") or 0)

    async def save_bundle(self, data: bytes) -> None:
        """Store a bundle of the commits that were not pushed on the manager."""
        await self._call(
            "PUT",
            "/worker/bundle",
            content=data,
            http_timeout=BUNDLE_TIMEOUT,
        )

    async def bundle(self) -> bytes:
        """The bundle that an earlier worker of the task stored."""
        response = await self._call("GET", "/worker/bundle", http_timeout=BUNDLE_TIMEOUT)
        return response.content

    async def report(self, report: Report) -> None:
        """Send the report. The task ends."""
        await self._call("POST", "/worker/report", json=report.model_dump())
