"""Tests for the worker API client, against the fake manager."""

from __future__ import annotations

import httpx
import pytest
from conftest import MANAGER_URL, TASK_ID, TASK_TOKEN, FakeManager
from joshua_developer_worker.manager_client import (
    ManagerClient,
    ManagerError,
    NotSent,
    Report,
    TaskEnded,
)


async def test_brief_sends_the_task_token_and_the_task_id(manager: FakeManager) -> None:
    manager.brief = {"task_id": TASK_ID, "branch": "b"}
    client = manager.client()
    assert (await client.brief())["branch"] == "b"
    await client.aclose()


async def test_a_wrong_token_gets_a_manager_error(manager: FakeManager) -> None:
    client = manager.client(token="wrong")
    with pytest.raises(ManagerError) as info:
        await client.brief()
    assert info.value.status == 401
    assert info.value.reason == "unauthorized"
    assert "wrong" not in str(info.value)
    await client.aclose()


async def test_a_brief_503_names_the_reason(manager: FakeManager) -> None:
    manager.brief_status = 503
    client = manager.client()
    with pytest.raises(ManagerError) as info:
        await client.brief()
    assert (info.value.status, info.value.reason) == (503, "token_missing")
    await client.aclose()


async def test_a_brief_that_is_not_an_object_is_refused(manager: FakeManager) -> None:
    manager.brief = []  # type: ignore[assignment]
    client = manager.client()
    with pytest.raises(ManagerError):
        await client.brief()
    await client.aclose()


async def test_running_log_and_report(manager: FakeManager) -> None:
    client = manager.client()
    await client.running()
    assert manager.running
    assert await client.log("line one\n") is True
    assert manager.logs == ["line one\n"]
    await client.report(Report(status="success", summary="done"))
    assert manager.reports[0]["status"] == "success"
    await client.aclose()


async def test_limits_sends_the_window_and_says_when_the_run_paused(
    manager: FakeManager,
) -> None:
    client = manager.client()
    assert await client.limits("five_hour", 85.0, "2099-01-02T03:04:00+00:00") is False
    manager.limits_paused = True
    assert await client.limits("seven_day", 91.0, None) is True
    assert manager.windows == [
        {"name": "five_hour", "used_pct": 85.0, "resets_at": "2099-01-02T03:04:00+00:00"},
        {"name": "seven_day", "used_pct": 91.0, "resets_at": None},
    ]
    await client.aclose()


async def test_ask_waits_for_the_answer(manager: FakeManager) -> None:
    manager.answer_after_polls = 3
    client = manager.client()
    answer = await client.ask("Which port?", 10)
    assert answer == "Use port 8080."
    assert manager.questions == ["Which port?"]
    assert manager.polls == 3
    await client.aclose()


async def test_ask_returns_none_when_the_deadline_passes(manager: FakeManager) -> None:
    manager.answer_after_polls = 10_000
    client = manager.client()
    assert await client.ask("Which port?", 0.05, poll_pause_s=0.01) is None
    await client.aclose()


async def test_ask_raises_task_ended_on_409(manager: FakeManager) -> None:
    manager.answer_after_polls = 10_000
    client = manager.client()
    await client.ask("Which port?", -1)
    manager.ended = True
    with pytest.raises(TaskEnded):
        await client.ask("Again?", 10)
    await client.aclose()


async def test_read_reference_returns_the_content_of_one_page(manager: FakeManager) -> None:
    manager.references = {"wiki:wiki/projects/panel-layout.md": "# Panel layout"}
    client = manager.client()
    assert await client.read_reference("wiki:wiki/projects/panel-layout.md") == "# Panel layout"
    assert manager.reads == ["wiki:wiki/projects/panel-layout.md"]
    await client.aclose()


async def test_read_reference_of_a_uri_the_task_does_not_name_is_not_found(
    manager: FakeManager,
) -> None:
    client = manager.client()
    with pytest.raises(ManagerError) as info:
        await client.read_reference("wiki:wiki/other.md")
    assert (info.value.status, info.value.reason) == (404, "not_found")
    await client.aclose()


async def test_read_reference_refuses_a_reply_without_content() -> None:
    client = ManagerClient(
        MANAGER_URL,
        TASK_ID,
        TASK_TOKEN,
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"truncated": False})),
        backoff_s=0,
    )
    with pytest.raises(ManagerError) as info:
        await client.read_reference("wiki:wiki/a.md")
    assert info.value.reason == "bad_reference"
    await client.aclose()


async def test_stop_ask_returns_the_paused_seconds(manager: FakeManager) -> None:
    client = manager.client()
    assert await client.stop_ask() == 0
    assert manager.stops == 1
    await client.aclose()


@pytest.mark.parametrize("reason", ["no_destination", "send_failed"])
async def test_ask_raises_not_sent_at_once_when_nobody_gets_it(
    manager: FakeManager, reason: str
) -> None:
    manager.ask_reply = {"asked": True, "sent": False, "reason": reason}
    client = manager.client()
    with pytest.raises(NotSent) as exc:
        await client.ask("Which port?", 10)
    assert exc.value.reason == reason
    assert manager.questions == ["Which port?"]
    assert manager.polls == 0
    await client.aclose()


async def test_409_is_never_retried() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(409, json={"error": "task_ended"})

    client = ManagerClient(
        MANAGER_URL, TASK_ID, TASK_TOKEN, transport=httpx.MockTransport(handler), backoff_s=0
    )
    with pytest.raises(TaskEnded):
        await client.running()
    assert calls == ["/worker/running"]
    await client.aclose()


async def test_a_manager_that_restarts_is_tried_again_until_it_answers() -> None:
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        if len(calls) < 4:
            raise httpx.ConnectError("refused", request=request)
        if len(calls) < 7:
            raise httpx.ReadTimeout("no answer", request=request)
        return httpx.Response(200, json={"status": "running"})

    client = ManagerClient(
        MANAGER_URL, TASK_ID, TASK_TOKEN, transport=httpx.MockTransport(handler), backoff_s=0
    )
    await client.running()
    assert len(calls) == 7
    await client.aclose()


async def test_the_tries_stop_when_the_grace_time_ends() -> None:
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        raise httpx.ConnectError("refused", request=request)

    client = ManagerClient(
        MANAGER_URL,
        TASK_ID,
        TASK_TOKEN,
        transport=httpx.MockTransport(handler),
        backoff_s=0.01,
        grace_s=0.1,
    )
    with pytest.raises(httpx.ConnectError):
        await client.running()
    assert 2 <= len(calls) <= 20
    await client.aclose()


@pytest.mark.parametrize("status", [500, 503])
async def test_an_error_status_is_not_tried_again(status: int) -> None:
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(status, json={"error": "token_missing"})

    client = ManagerClient(
        MANAGER_URL, TASK_ID, TASK_TOKEN, transport=httpx.MockTransport(handler), backoff_s=0
    )
    with pytest.raises(ManagerError):
        await client.running()
    assert len(calls) == 1
    await client.aclose()


async def test_a_reply_that_is_not_json_has_an_unknown_reason() -> None:
    client = ManagerClient(
        MANAGER_URL,
        TASK_ID,
        TASK_TOKEN,
        transport=httpx.MockTransport(lambda r: httpx.Response(500, text="no")),
        backoff_s=0,
    )
    with pytest.raises(ManagerError) as info:
        await client.running()
    assert info.value.reason == "unknown"
    await client.aclose()


def test_the_report_refuses_an_unknown_field() -> None:
    with pytest.raises(ValueError):
        Report(status="success", note="x")  # type: ignore[call-arg]


@pytest.mark.parametrize("field", ["branch", "pr_url", "pr_number"])
def test_the_report_has_no_field_the_manager_owns(field: str) -> None:
    with pytest.raises(ValueError):
        Report.model_validate({"status": "success", field: "x"})
