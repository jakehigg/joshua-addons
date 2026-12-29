"""``stop_task``: one call stops the worker of one task, so it spends no more tokens.

Every test is offline: the worker is the stub runtime, and the Claude API is an
httpx MockTransport."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from conftest import ADDON, ALEX, MIA, make_settings, mcp_session, mcp_sessions, payload
from joshua_developer import server
from joshua_developer.git_proxy import task_target
from joshua_developer.locks import LockManager
from joshua_developer.manager import DEFAULT_STOP_REASON, Manager
from joshua_developer.runtime import Report, StubRuntime
from joshua_developer.store import TaskStore
from joshua_developer.usage import Sample
from joshua_developer.worker_api import build_brief, build_worker_app

REPO = "github.com/example-home/app"
CLAUDE = "claude-real-token-value"
MODEL = "claude-opus-4-20250514"

# One answer of ``v1/messages``, with the counts the forwarder reads.
ANSWER = json.dumps(
    {
        "id": "msg_01",
        "type": "message",
        "role": "assistant",
        "model": MODEL,
        "content": [{"type": "text", "text": "Hello"}],
        "stop_reason": "end_turn",
        "usage": {
            "input_tokens": 7,
            "cache_creation_input_tokens": 3,
            "cache_read_input_tokens": 11,
            "output_tokens": 5,
        },
    }
).encode()


@pytest.fixture
def work_dir(tmp_path: Path) -> Path:
    path = tmp_path / "work"
    path.mkdir()
    return path


@pytest.fixture
def manager(data_dir: Path, work_dir: Path):
    """A manager with work directories and a stub runtime that records no report."""
    settings = make_settings(data_dir, work_dir=work_dir, claude_token=CLAUDE)
    store = TaskStore(settings.db_path)
    manager = Manager(settings, store, LockManager())
    manager.runtime = StubRuntime(manager, delay_s=None)
    yield manager
    store.close()


@pytest.fixture
def stop_app(data_dir: Path, work_dir: Path):
    """The app with work directories, and a stub runtime that records no report."""
    from joshua_developer.server import build_app

    return build_app(make_settings(data_dir, work_dir=work_dir), stub_delay_s=None)


async def running_task(mgr: Manager, branch: str = "feature", checkout: bool = True) -> str:
    """A task of alex whose worker runs, with a checkout in its work directory."""
    started = await mgr.develop("alex", REPO, "Add a health check.", branch=branch)
    task_id = started["task_id"]
    if checkout:
        repo_dir = mgr.workspaces.path(task_id) / "repo"
        (repo_dir / ".git").mkdir(parents=True)
        (repo_dir / "hello.txt").write_text("the work of the worker\n", encoding="utf-8")
    full = mgr.store.get_task_full(task_id)
    assert full is not None and full["status"] == "running"
    return task_id


async def stop(mgr: Manager, task_id: str, reason: str | None = None) -> dict[str, Any]:
    task = mgr.store.get_task(task_id)
    assert task is not None
    return await mgr.stop_task("alex", task, reason=reason)


async def call_claude(mgr: Manager, token: str, claude: httpx.AsyncClient) -> httpx.Response:
    app = build_worker_app(mgr, claude_client=claude)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://developer:8001",
        headers={"Authorization": f"Bearer {token}"},
    ) as client:
        return await client.post("/worker/claude/v1/messages", json={"model": MODEL})


# --- the stop ---------------------------------------------------------------


async def test_a_running_task_is_cancelled_with_the_reason(manager) -> None:
    task_id = await running_task(manager)
    result = await stop(manager, task_id, reason="  A better brief came.  ")
    assert result["task_id"] == task_id
    assert result["status"] == "cancelled"
    assert result["stopped"] is True
    assert result["worker_stopped"] is True
    assert result["reason"] == "A better brief came."
    assert "Nothing was pushed" in result["message"]

    full = manager.store.get_task_full(task_id)
    assert full is not None
    assert full["status"] == "cancelled"
    assert full["cancel_reason"] == "A better brief came."
    assert full["completed_at"]
    # A cancelled task is not a failure: it holds no error and no report.
    assert full["error"] is None and full["report"] is None
    # The lock of the branch is free, so the next task takes it.
    assert manager.locks.get(REPO, full["scope"]) is None
    assert task_id not in manager.runtime._active


async def test_a_stop_with_no_reason_says_that_the_person_stopped_the_task(manager) -> None:
    task_id = await running_task(manager)
    result = await stop(manager, task_id, reason="   ")
    assert result["reason"] == DEFAULT_STOP_REASON
    status = manager.store.get_task(task_id)
    assert status is not None and status["cancel_reason"] == DEFAULT_STOP_REASON


async def test_a_reason_that_is_too_long_is_refused(manager) -> None:
    task_id = await running_task(manager)
    result = await stop(manager, task_id, reason="x" * 100_001)
    assert result["status"] == "rejected" and result["reason"] == "invalid_arguments"
    assert "reason is longer" in result["message"]
    full = manager.store.get_task_full(task_id)
    assert full is not None and full["status"] == "running"


async def test_a_task_that_ended_already_answers_plainly_and_changes_nothing(manager) -> None:
    task_id = await running_task(manager)
    await manager.record_report(task_id, Report(status="success", summary="Done.", pushed=True))
    before = manager.store.get_task_full(task_id)
    assert before is not None and before["status"] == "success"

    result = await stop(manager, task_id, reason="too late")
    assert result["status"] == "success"
    assert result["stopped"] is False
    assert result["reason"] is None
    assert result["message"] == f"task {task_id} ended already as success; nothing changed"
    assert manager.store.get_task_full(task_id) == before


async def test_a_second_stop_changes_nothing(manager) -> None:
    task_id = await running_task(manager)
    await stop(manager, task_id, reason="the first reason")
    before = manager.store.get_task_full(task_id)
    result = await stop(manager, task_id, reason="the second reason")
    assert result["status"] == "cancelled"
    assert result["stopped"] is False
    assert result["reason"] == "the first reason"
    assert "ended already as cancelled" in result["message"]
    assert manager.store.get_task_full(task_id) == before


async def test_a_task_that_is_ending_now_is_not_stopped(manager) -> None:
    task_id = await running_task(manager)
    # The manager records the report of the task while the stop comes in.
    manager._finishing.add(task_id)
    result = await stop(manager, task_id, reason="too late")
    assert result["stopped"] is False
    assert result["status"] == "running"
    assert result["message"] == f"task {task_id} is ending now; nothing changed"


async def test_a_task_that_waits_for_an_answer_stops_waiting(manager) -> None:
    task_id = await running_task(manager)
    manager.store.update_task(task_id, open_question="Which database?")
    event = manager.answer_event(task_id)
    result = await stop(manager, task_id, reason="the question has no answer")
    assert result["status"] == "cancelled"
    # The worker that waits for an answer is woken, and it reads the 409.
    assert event.is_set() is True
    full = manager.store.get_task_full(task_id)
    assert full is not None and full["asked_at"] is None


async def test_a_runtime_that_does_not_stop_the_worker_still_cancels_the_task(
    manager, monkeypatch, caplog
) -> None:
    async def fails(task: dict[str, Any]) -> bool:
        raise RuntimeError("the container host is down")

    task_id = await running_task(manager)
    monkeypatch.setattr(manager.runtime, "stop", fails)
    with caplog.at_level("WARNING", logger="joshua_developer.manager"):
        result = await stop(manager, task_id, reason="stop it")
    assert result["status"] == "cancelled" and result["worker_stopped"] is False
    assert "the worker was not stopped" in caplog.text
    full = manager.store.get_task_full(task_id)
    assert full is not None and full["status"] == "cancelled"


async def test_a_cancelled_task_holds_no_reference_content(manager) -> None:
    task_id = await running_task(manager)
    other = await running_task(manager, branch="other")
    # The workers read one page each, so the reader holds one entry for each task.
    manager.references._content[(task_id, "wiki:/a-page")] = "the text of a page"
    manager.references._content[(other, "wiki:/a-page")] = "the text of a page"

    await stop(manager, task_id, reason="a better brief came")
    # The task that a stop ended holds no content; the task that runs keeps its own.
    assert (task_id, "wiki:/a-page") not in manager.references._content
    assert manager.references._content[(other, "wiki:/a-page")] == "the text of a page"


# --- the spend --------------------------------------------------------------


async def test_a_cancelled_task_makes_no_further_model_call(manager) -> None:
    requests: list[httpx.Request] = []

    async def body():
        yield ANSWER

    def upstream(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, headers={"content-type": "application/json"}, content=body())

    claude = httpx.AsyncClient(transport=httpx.MockTransport(upstream))
    task_id = await running_task(manager)
    full = manager.store.get_task_full(task_id)
    assert full is not None
    token = full["worker_token"]

    first = await call_claude(manager, token, claude)
    assert first.status_code == 200
    await stop(manager, task_id, reason="a better brief came")
    after = await call_claude(manager, token, claude)
    await claude.aclose()
    # The forwarder refuses the call of the worker, so the API sees one call only.
    assert after.status_code == 409
    assert after.json() == {"error": "task_ended"}
    assert len(requests) == 1


async def test_the_tokens_of_a_cancelled_task_are_in_its_status(manager) -> None:
    task_id = await running_task(manager)
    manager.usage.add(task_id, Sample(model=MODEL, input=1200, output=340))
    result = await stop(manager, task_id, reason="it works on the wrong branch")
    assert result["input_tokens"] == 1200
    assert result["output_tokens"] == 340
    status = manager.store.get_task(task_id)
    assert status is not None
    assert status["input_tokens"] == 1200 and status["output_tokens"] == 340


async def test_nothing_is_pushed_on_a_stop(manager, git_host) -> None:
    task_id = await running_task(manager)
    full = manager.store.get_task_full(task_id)
    assert full is not None
    token = full["worker_token"]
    assert task_target(manager, token) == {("github.com", 443)}

    await stop(manager, task_id, reason="stop it")
    # The git tunnel refuses the worker, so its commits reach no remote.
    assert task_target(manager, token) is None
    assert git_host.calls("POST") == []
    row = manager.store.get_task_full(task_id)
    assert row is not None and row["pr_url"] is None and row["commit_hash"] is None


# --- the work that stays ----------------------------------------------------


async def test_a_cancelled_task_keeps_its_work_directory_and_resumes(manager, work_dir) -> None:
    task_id = await running_task(manager)
    result = await stop(manager, task_id, reason="Use the other library.")
    assert result["resumable"] is True
    checkout = work_dir / task_id / "repo"
    assert (checkout / ".git").is_dir()
    assert (checkout / "hello.txt").read_text(encoding="utf-8") == "the work of the worker\n"

    resumed = await manager.resume("alex", manager.store.get_task(task_id))
    assert resumed["status"] == "dispatched" and resumed["resumed"] is True
    full = manager.store.get_task_full(task_id)
    assert full is not None and full["resumes"] == 1
    assert full["cancel_reason"] is None
    # The new worker keeps the directory of the worker before it.
    assert (checkout / "hello.txt").is_file()
    answer = build_brief(manager, full)["answer"]
    assert "The person stopped this task" in answer
    assert "Use the other library." in answer


async def test_a_cancelled_task_without_a_checkout_is_not_resumable(manager) -> None:
    task_id = await running_task(manager, checkout=False)
    result = await stop(manager, task_id, reason="stop it")
    assert result["resumable"] is False
    refused = await manager.resume("alex", manager.store.get_task(task_id))
    assert refused["status"] == "rejected" and refused["reason"] == "not_resumable"


# --- the tools --------------------------------------------------------------


async def test_the_tool_cancels_the_task_and_task_status_says_why(stop_app) -> None:
    async with mcp_session(stop_app, ALEX) as session:
        started = payload(
            await session.call_tool("develop", {"repo": REPO, "brief": "Add a health check."})
        )
        task_id = started["task_id"]
        server._get_manager().usage.add(task_id, Sample(model=MODEL, input=900, output=120))
        stopped = payload(
            await session.call_tool(
                "stop_task", {"task_id": task_id, "reason": "A better brief came."}
            )
        )
        status = payload(await session.call_tool("task_status", {"task_id": task_id}))
        output = payload(await session.call_tool("task_output", {"task_id": task_id}))
    assert stopped["status"] == "cancelled" and stopped["stopped"] is True
    assert stopped["input_tokens"] == 900 and stopped["output_tokens"] == 120
    assert status["status"] == "cancelled"
    assert status["cancel_reason"] == "A better brief came."
    assert status["error"] is None
    assert status["resumable"] is False  # the stub runtime keeps no checkout
    assert status["input_tokens"] == 900 and status["output_tokens"] == 120
    assert output["status"] == "cancelled" and output["report"] is None


async def test_the_job_list_says_why_a_task_was_cancelled(stop_app) -> None:
    async with mcp_session(stop_app, ALEX) as session:
        started = payload(
            await session.call_tool("develop", {"repo": REPO, "brief": "Add a health check."})
        )
        payload(
            await session.call_tool(
                "stop_task", {"task_id": started["task_id"], "reason": "A better brief came."}
            )
        )
    transport = httpx.ASGITransport(app=stop_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get(
            "/v1/jobs?status=cancelled", headers={"Authorization": f"Bearer {ADDON}"}
        )
    [job] = response.json()["jobs"]
    assert job["id"] == started["task_id"]
    assert job["status"] == "cancelled"
    assert job["reason"] == "A better brief came."


async def test_another_persons_task_is_not_found(stop_app) -> None:
    async with mcp_sessions(stop_app, ALEX, MIA) as (session, other):
        started = payload(
            await session.call_tool("develop", {"repo": REPO, "brief": "Add a health check."})
        )
        result = await other.call_tool("stop_task", {"task_id": started["task_id"]})
    assert result.is_error is True
    assert f"404 not found: no task {started['task_id']}" in result.content[0].text
    full = server._get_manager().store.get_task_full(started["task_id"])
    assert full is not None and full["status"] == "running"
