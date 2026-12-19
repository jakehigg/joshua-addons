"""References: a task names a page, and the worker reads it when it needs it."""

from __future__ import annotations

import contextlib
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from conftest import ALEX, CONFIG, make_settings, mcp_session, payload
from joshua_developer import references, server
from joshua_developer.locks import LockManager
from joshua_developer.manager import MAX_REFERENCES, Manager
from joshua_developer.runtime import Report, StubRuntime
from joshua_developer.server import build_app
from joshua_developer.store import TaskStore
from joshua_developer.worker_api import build_brief, build_worker_app
from mcp_types import CallToolResult, TextContent

REPO = "github.com/example-home/app"
LIB = "github.com/example-home/lib"
WIKI = "wiki:wiki/projects/panel-layout.md"
DOCUMENT = "document:documents/jake/panel-plan.md"
CORRECTED = "wiki:wiki/projects/panel-layout-v2.md"
GATEWAY = "http://gateway.test:8000"
FLEET_TOKEN = "fake-fleet-token"
PAGE = "The panel holds three rows."
# The error of a worker that used every turn of its persona.
TURNS = "the session ended error_max_turns: the worker used all 80 turns"


@pytest.fixture
def manager(data_dir):
    settings = make_settings(
        data_dir,
        config={"repos": [*CONFIG["repos"], "gitlab.example.net/joshua/*"]},
        gateway_url=GATEWAY,
        channels_token=FLEET_TOKEN,
    )
    store = TaskStore(settings.db_path)
    manager = Manager(settings, store, LockManager())
    manager.runtime = StubRuntime(manager, delay_s=None)
    yield manager
    store.close()


async def test_develop_stores_the_references(manager: Manager) -> None:
    result = await manager.develop(
        "alex",
        REPO,
        "Build the panel.",
        refs=[LIB],
        references=[WIKI, DOCUMENT, f"repo:{LIB}:src/panel.py", f"repo:{REPO}:README.md"],
    )
    assert result["status"] == "dispatched", result
    row = manager.store.get_task(result["task_id"])
    assert row is not None
    assert row["references"] == [
        WIKI,
        DOCUMENT,
        f"repo:{LIB}:src/panel.py",
        f"repo:{REPO}:README.md",
    ]


async def test_a_task_without_references_has_none(manager: Manager) -> None:
    result = await manager.develop("alex", REPO, "A plain task.")
    assert manager.store.get_task(result["task_id"])["references"] is None  # type: ignore[index]


async def test_rework_stores_the_references(manager: Manager) -> None:
    result = await manager.rework("alex", REPO, 7, "Use the layout.", references=[WIKI])
    assert result["status"] == "dispatched", result
    assert manager.store.get_task(result["task_id"])["references"] == [WIKI]  # type: ignore[index]


async def test_a_repo_reference_keeps_the_normalized_repository(manager: Manager) -> None:
    result = await manager.develop(
        "alex", REPO, "Read the file.", references=[f"repo:https://{REPO}.git:docs/api.md"]
    )
    assert result["status"] == "dispatched", result
    assert manager.store.get_task(result["task_id"])["references"] == [  # type: ignore[index]
        f"repo:{REPO}:docs/api.md"
    ]


@pytest.mark.parametrize(
    ("references", "reason", "words"),
    [
        ([f"repo:{LIB}:src/panel.py"], "invalid_arguments", "not in refs"),
        (["repo:github.com/someone-else/secret:a.md"], "repo_not_allowed", "references:"),
        (["https://wiki.example.net/panel"], "invalid_arguments", "wiki:, document:, and repo:"),
        (["wiki/projects/panel-layout.md"], "invalid_arguments", "wiki:, document:, and repo:"),
        ([""], "invalid_arguments", "wiki:, document:, and repo:"),
        (["wiki:"], "invalid_arguments", "names no path"),
        ([f"repo:{REPO}"], "invalid_arguments", "names no path"),
        ([f"repo:{REPO}:"], "invalid_arguments", "names no path"),
        ([WIKI] * (MAX_REFERENCES + 1), "invalid_arguments", f"at most {MAX_REFERENCES}"),
    ],
)
async def test_a_bad_reference_is_rejected(
    manager: Manager, references: list[str], reason: str, words: str
) -> None:
    result = await manager.develop("alex", REPO, "Build.", references=references)
    assert result["status"] == "rejected"
    assert result["reason"] == reason
    assert words in result["message"]
    assert manager.store.count_active_tasks() == 0


async def test_rework_rejects_a_bad_reference(manager: Manager) -> None:
    result = await manager.rework("alex", REPO, 7, "More.", references=["web:example.com/panel"])
    assert result["status"] == "rejected"
    assert result["reason"] == "invalid_arguments"
    assert "wiki:, document:, and repo:" in result["message"]


async def test_the_tools_take_references(app) -> None:
    async with mcp_session(app) as session:
        tools = {tool.name: tool for tool in (await session.list_tools()).tools}
    text = {}
    for name in ("develop", "rework"):
        tool = tools[name]
        assert "references" in tool.input_schema["properties"], name
        text[name] = " ".join((tool.description or "").split())
        assert "references" in text[name], name
    assert "The worker reads a reference when it needs it" in text["develop"]
    assert "keep its content out of brief" in text["develop"]
    assert "the content of a reference is not in the brief" in text["rework"]


async def test_the_develop_tool_takes_references_and_task_status_shows_them(settings) -> None:
    app = build_app(settings, stub_delay_s=None)
    async with mcp_session(app, ALEX) as session:
        started = payload(
            await session.call_tool(
                "develop",
                {"repo": REPO, "brief": "Build the panel.", "references": [WIKI]},
            )
        )
        status = payload(await session.call_tool("task_status", {"task_id": started["task_id"]}))
    assert status["references"] == [WIKI]


# --- the read of one reference --------------------------------------------


class GatewayStatus(Exception):
    """A status reply of the gateway, in the shape the HTTP client raises it."""

    def __init__(self, status_code: int) -> None:
        super().__init__(f"HTTP {status_code}")
        self.response = SimpleNamespace(status_code=status_code)


class FakeGateway:
    """The gateway of these tests: it records each call and gives one answer.

    ``text`` is the content of the page. ``error`` makes the read tool answer
    an error result with that text, and ``raises`` makes the call raise.
    """

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.text = PAGE
        self.error: str | None = None
        self.raises: Exception | None = None

    async def call(
        self, url: str, headers: dict[str, str], tool: str, arguments: dict[str, Any]
    ) -> CallToolResult:
        self.calls.append({"url": url, "headers": headers, "tool": tool, "arguments": arguments})
        if self.raises is not None:
            raise self.raises
        if self.error is not None:
            return CallToolResult(
                content=[TextContent(type="text", text=self.error)], is_error=True
            )
        return CallToolResult(content=[TextContent(type="text", text=self.text)])


@pytest.fixture
def gateway(monkeypatch) -> FakeGateway:
    """Every gateway call of a test goes to this fake, and never to a network."""
    fake = FakeGateway()
    monkeypatch.setattr(references, "call_gateway", fake.call)
    return fake


@pytest.fixture
def reader(data_dir) -> references.References:
    return references.References(
        make_settings(data_dir, gateway_url=GATEWAY, channels_token=FLEET_TOKEN)
    )


async def test_a_wiki_page_comes_back(reader: references.References, gateway: FakeGateway) -> None:
    assert await reader.read("task-1", "alex", WIKI) == PAGE
    [call] = gateway.calls
    assert call["url"] == f"{GATEWAY}/files"
    assert call["tool"] == "read_file"
    assert call["arguments"] == {"path": "wiki/projects/panel-layout.md"}
    assert call["headers"] == {
        "Authorization": f"Bearer {FLEET_TOKEN}",
        "X-Joshua-Person": "alex",
        "X-Joshua-Conversation": "task-1",
        "X-Joshua-Role": "guest",
    }


async def test_a_document_comes_back(reader: references.References, gateway: FakeGateway) -> None:
    gateway.text = "The plan has two panels."
    assert await reader.read("task-1", "alex", DOCUMENT) == "The plan has two panels."
    [call] = gateway.calls
    assert call["url"] == f"{GATEWAY}/documents"
    assert call["tool"] == "read_document"
    assert call["arguments"] == {"path": "documents/jake/panel-plan.md", "plain": True}
    assert call["headers"]["X-Joshua-Person"] == "alex"


async def test_a_second_read_of_one_task_makes_no_second_call(
    reader: references.References, gateway: FakeGateway
) -> None:
    assert await reader.read("task-1", "alex", WIKI) == PAGE
    gateway.text = "A page that changed."
    assert await reader.read("task-1", "alex", WIKI) == PAGE
    assert len(gateway.calls) == 1


async def test_another_task_reads_the_page_again(
    reader: references.References, gateway: FakeGateway
) -> None:
    await reader.read("task-1", "alex", WIKI)
    gateway.text = "A page that changed."
    assert await reader.read("task-2", "alex", WIKI) == "A page that changed."
    assert len(gateway.calls) == 2


async def test_a_task_that_is_cleared_reads_the_page_again(
    reader: references.References, gateway: FakeGateway
) -> None:
    await reader.read("task-1", "alex", WIKI)
    await reader.read("task-2", "alex", WIKI)
    reader.clear("task-1")
    await reader.read("task-1", "alex", WIKI)
    await reader.read("task-2", "alex", WIKI)
    assert len(gateway.calls) == 3


async def test_a_new_list_drops_the_entry_of_a_uri_it_no_longer_holds(
    reader: references.References, gateway: FakeGateway
) -> None:
    await reader.read("task-1", "alex", WIKI)
    await reader.read("task-1", "alex", DOCUMENT)
    await reader.read("task-2", "alex", WIKI)
    reader.keep("task-1", [DOCUMENT])
    gateway.text = "A page that changed."
    # The entry of the document, and the entry of the other task, are there.
    assert await reader.read("task-1", "alex", DOCUMENT) == PAGE
    assert await reader.read("task-2", "alex", WIKI) == PAGE
    assert await reader.read("task-1", "alex", WIKI) == "A page that changed."
    assert len(gateway.calls) == 4


async def test_a_task_that_ends_drops_its_entries(manager: Manager, gateway: FakeGateway) -> None:
    task_id = (await manager.develop("alex", REPO, "Build.", references=[WIKI]))["task_id"]
    await manager.references.read(task_id, "alex", WIKI)
    await manager.record_report(task_id, Report(status="success", summary="done"))
    await manager.references.read(task_id, "alex", WIKI)
    assert len(gateway.calls) == 2


async def test_a_missing_page_is_not_found(
    reader: references.References, gateway: FakeGateway
) -> None:
    gateway.error = "no such file: wiki/projects/panel-layout.md"
    assert await reader.read("task-1", "alex", WIKI) == f"uri not found: {WIKI}"


async def test_a_page_the_person_may_not_read_is_refused(
    reader: references.References, gateway: FakeGateway
) -> None:
    gateway.error = "the path is not allowed for this role"
    assert await reader.read("task-1", "alex", WIKI) == f"uri refused: {WIKI}"


async def test_the_gateway_policy_refuses_the_call(
    reader: references.References, gateway: FakeGateway
) -> None:
    gateway.raises = GatewayStatus(403)
    assert await reader.read("task-1", "alex", DOCUMENT) == f"uri refused: {DOCUMENT}"


async def test_a_gateway_that_answers_404_is_not_found(
    reader: references.References, gateway: FakeGateway
) -> None:
    gateway.raises = GatewayStatus(404)
    assert await reader.read("task-1", "alex", WIKI) == f"uri not found: {WIKI}"


async def test_a_gateway_that_does_not_answer_is_read_again(
    reader: references.References, gateway: FakeGateway
) -> None:
    gateway.raises = TimeoutError()
    assert await reader.read("task-1", "alex", WIKI) == (
        f"uri not read: {WIKI}; the gateway did not answer"
    )
    gateway.raises = None
    assert await reader.read("task-1", "alex", WIKI) == PAGE
    assert len(gateway.calls) == 2


async def test_a_page_over_the_cap_is_cut(
    reader: references.References, gateway: FakeGateway
) -> None:
    gateway.text = "x" * (references.MAX_REFERENCE_CHARS + 500)
    text = await reader.read("task-1", "alex", WIKI)
    assert text.startswith("x" * references.MAX_REFERENCE_CHARS)
    assert "cut" in text
    assert str(references.MAX_REFERENCE_CHARS + 500) in text
    assert str(references.MAX_REFERENCE_CHARS) in text


async def test_a_repo_reference_points_at_the_clone(
    reader: references.References, gateway: FakeGateway
) -> None:
    uri = f"repo:{REPO}:docs/api.md"
    text = await reader.read("task-1", "alex", uri)
    assert text.startswith(f"uri in the clone: {uri}")
    assert "read the file" in text
    assert gateway.calls == []


@pytest.mark.parametrize("uri", ["web:example.com/panel", "wiki:"])
async def test_a_uri_that_no_reader_takes_is_not_found(
    reader: references.References, gateway: FakeGateway, uri: str
) -> None:
    assert await reader.read("task-1", "alex", uri) == f"uri not found: {uri}"
    assert gateway.calls == []


async def test_without_a_gateway_address_nothing_is_read(data_dir, gateway: FakeGateway) -> None:
    reader = references.References(make_settings(data_dir, channels_token=FLEET_TOKEN))
    assert await reader.read("task-1", "alex", WIKI) == (
        f"uri not read: {WIKI}; this addon has no gateway address"
    )
    assert gateway.calls == []


# --- the brief and the worker route ---------------------------------------


@contextlib.asynccontextmanager
async def worker_client(manager: Manager, token: str | None):
    """A client on the worker API, with the task token of one worker."""
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=build_worker_app(manager)),
        base_url="http://developer:8001",
        headers=headers,
    ) as client:
        yield client


async def dispatched(manager: Manager, **extra) -> tuple[str, str]:
    """Start a task. Returns its id and its task token."""
    result = await manager.develop("alex", REPO, "Build the panel.", **extra)
    assert result["status"] == "dispatched", result
    full = manager.store.get_task_full(result["task_id"])
    assert full is not None and full["worker_token"]
    return result["task_id"], full["worker_token"]


async def read_reference(manager: Manager, token: str | None, **params: str) -> httpx.Response:
    async with worker_client(manager, token) as client:
        return await client.get("/worker/reference", params=params)


def brief_of(manager: Manager, task_id: str) -> dict[str, Any]:
    full = manager.store.get_task_full(task_id)
    assert full is not None
    return build_brief(manager, full)


async def test_the_brief_names_each_reference_and_holds_no_content(
    manager: Manager, gateway: FakeGateway
) -> None:
    task_id, _ = await dispatched(
        manager, refs=[LIB], references=[WIKI, DOCUMENT, f"repo:{LIB}:src/panel.py"]
    )
    brief = brief_of(manager, task_id)
    assert brief["references"] == [
        {"uri": WIKI, "label": "wiki page panel-layout.md"},
        {"uri": DOCUMENT, "label": "document panel-plan.md"},
        {"uri": f"repo:{LIB}:src/panel.py", "label": f"file src/panel.py of {LIB}"},
    ]
    assert PAGE not in json.dumps(brief)
    assert gateway.calls == []


async def test_a_task_with_no_references_has_an_empty_list_in_its_brief(manager: Manager) -> None:
    task_id, _ = await dispatched(manager)
    assert brief_of(manager, task_id)["references"] == []


async def test_a_listed_wiki_page_comes_back_from_the_read_tool(
    manager: Manager, gateway: FakeGateway
) -> None:
    task_id, token = await dispatched(manager, references=[WIKI])
    response = await read_reference(manager, token, uri=WIKI)
    assert response.status_code == 200
    assert response.json() == {"content": PAGE, "truncated": False}
    assert [(call["tool"], call["arguments"]["path"]) for call in gateway.calls] == [
        ("read_file", "wiki/projects/panel-layout.md")
    ]
    assert gateway.calls[0]["headers"]["X-Joshua-Conversation"] == task_id


async def test_a_listed_document_comes_back_from_the_read_tool(
    manager: Manager, gateway: FakeGateway
) -> None:
    _, token = await dispatched(manager, references=[DOCUMENT])
    gateway.text = "The plan has two panels."
    response = await read_reference(manager, token, uri=DOCUMENT)
    assert response.json() == {"content": "The plan has two panels.", "truncated": False}
    assert [call["tool"] for call in gateway.calls] == ["read_document"]


async def test_a_page_over_the_cap_comes_back_truncated(
    manager: Manager, gateway: FakeGateway
) -> None:
    _, token = await dispatched(manager, references=[WIKI])
    gateway.text = "x" * (references.MAX_REFERENCE_CHARS + 500)
    body = (await read_reference(manager, token, uri=WIKI)).json()
    assert body["truncated"] is True
    assert body["content"].startswith("x" * references.MAX_REFERENCE_CHARS)
    assert "cut" in body["content"]


async def test_a_repo_reference_points_the_worker_at_the_clone(
    manager: Manager, gateway: FakeGateway
) -> None:
    uri = f"repo:{REPO}:README.md"
    _, token = await dispatched(manager, references=[uri])
    body = (await read_reference(manager, token, uri=uri)).json()
    assert body["content"].startswith(f"uri in the clone: {uri}")
    assert body["truncated"] is False
    assert gateway.calls == []


@pytest.mark.parametrize(
    "params",
    [
        {"uri": DOCUMENT},
        {"uri": f"repo:{REPO}:README.md"},
        {"uri": "wiki:wiki/projects/panel-layout.md.bak"},
        {"uri": "wiki:wiki/projects/../../../etc/passwd"},
        {"uri": ""},
        {},
    ],
)
async def test_a_uri_that_the_task_does_not_name_is_not_found(
    manager: Manager, gateway: FakeGateway, params: dict[str, str]
) -> None:
    _, token = await dispatched(manager, references=[WIKI])
    response = await read_reference(manager, token, **params)
    assert response.status_code == 404
    assert response.json() == {"error": "not_found"}
    assert gateway.calls == []


async def test_the_route_refuses_a_missing_token(manager: Manager, gateway: FakeGateway) -> None:
    await dispatched(manager, references=[WIKI])
    for token in (None, "wrong-token"):
        response = await read_reference(manager, token, uri=WIKI)
        assert response.status_code == 401
        assert response.json() == {"error": "unauthorized"}
    assert gateway.calls == []


async def test_the_token_of_another_task_reads_no_reference(
    manager: Manager, gateway: FakeGateway
) -> None:
    await dispatched(manager, branch="one", references=[WIKI])
    _, other = await dispatched(manager, branch="two")
    response = await read_reference(manager, other, uri=WIKI)
    assert response.status_code == 404
    assert gateway.calls == []


# --- a resume with a corrected reference ----------------------------------


@pytest.fixture
def resume_manager(data_dir: Path, tmp_path: Path):
    """A manager with work directories, so a stopped task is resumable."""
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    settings = make_settings(
        data_dir, work_dir=work_dir, gateway_url=GATEWAY, channels_token=FLEET_TOKEN
    )
    store = TaskStore(settings.db_path)
    manager = Manager(settings, store, LockManager())
    manager.runtime = StubRuntime(manager, delay_s=None)
    yield manager
    store.close()


async def stopped_task(manager: Manager, uris: list[str]) -> str:
    """A task that ran out of turns, with a checkout in its work directory."""
    task_id, _ = await dispatched(manager, references=uris)
    (manager.workspaces.path(task_id) / "repo" / ".git").mkdir(parents=True, exist_ok=True)
    await manager.record_report(
        manager.store.get_task_full(task_id)["task_id"],  # type: ignore[index]
        Report(status="failed", summary="The reference is not there.", error=TURNS),
    )
    manager.runtime._active.discard(task_id)  # type: ignore[union-attr]
    return task_id


async def test_a_resume_takes_a_corrected_reference_list(
    resume_manager: Manager, gateway: FakeGateway
) -> None:
    manager = resume_manager
    task_id = await stopped_task(manager, [WIKI])
    result = await manager.resume("alex", {"task_id": task_id}, references=[CORRECTED])
    assert result["status"] == "dispatched", result
    full = manager.store.get_task_full(task_id)
    assert full is not None and full["references"] == [CORRECTED]
    assert build_brief(manager, full)["references"] == [
        {"uri": CORRECTED, "label": "wiki page panel-layout-v2.md"}
    ]
    token = full["worker_token"]
    assert (await read_reference(manager, token, uri=CORRECTED)).json() == {
        "content": PAGE,
        "truncated": False,
    }
    # The URI that the new list no longer holds is not served.
    assert (await read_reference(manager, token, uri=WIKI)).status_code == 404
    assert [call["arguments"]["path"] for call in gateway.calls] == [
        "wiki/projects/panel-layout-v2.md"
    ]


async def test_a_resume_without_references_keeps_the_list(
    resume_manager: Manager, gateway: FakeGateway
) -> None:
    manager = resume_manager
    task_id = await stopped_task(manager, [WIKI])
    assert (await manager.resume("alex", {"task_id": task_id}))["status"] == "dispatched"
    full = manager.store.get_task_full(task_id)
    assert full is not None and full["references"] == [WIKI]


async def test_a_resume_with_an_empty_list_leaves_the_task_no_references(
    resume_manager: Manager, gateway: FakeGateway
) -> None:
    manager = resume_manager
    task_id = await stopped_task(manager, [WIKI])
    assert (await manager.resume("alex", {"task_id": task_id}, references=[]))[
        "status"
    ] == "dispatched"
    full = manager.store.get_task_full(task_id)
    assert full is not None and full["references"] is None
    assert build_brief(manager, full)["references"] == []


async def test_a_resume_with_a_bad_reference_is_refused(
    resume_manager: Manager, gateway: FakeGateway
) -> None:
    manager = resume_manager
    task_id = await stopped_task(manager, [WIKI])
    result = await manager.resume(
        "alex", {"task_id": task_id}, references=["web:example.com/panel"]
    )
    assert result["status"] == "rejected"
    assert result["reason"] == "invalid_arguments"
    full = manager.store.get_task_full(task_id)
    assert full is not None
    assert full["status"] == "failed" and full["references"] == [WIKI]


async def test_the_resume_tool_takes_a_reference_list(
    data_dir: Path, tmp_path: Path, gateway: FakeGateway
) -> None:
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    app = build_app(make_settings(data_dir, work_dir=work_dir), stub_delay_s=None)
    manager = server._get_manager()
    task_id = await stopped_task(manager, [WIKI])
    async with mcp_session(app, ALEX) as session:
        tool = {t.name: t for t in (await session.list_tools()).tools}["resume"]
        resumed = payload(
            await session.call_tool("resume", {"task_id": task_id, "references": [CORRECTED]})
        )
        status = payload(await session.call_tool("task_status", {"task_id": task_id}))
    assert "references" in tool.input_schema["properties"]
    assert "it replaces the list of the task" in " ".join((tool.description or "").split())
    assert resumed["status"] == "dispatched"
    assert status["references"] == [CORRECTED]


# --- the whole way, from the stored list to the content of a page ---------


async def test_a_reference_list_works_from_the_task_row_to_the_worker(
    manager: Manager, gateway: FakeGateway
) -> None:
    """One task with two references: the row, the brief, the route, and the entry."""
    plan = "The plan has two panels."
    task_id, token = await dispatched(manager, references=[WIKI, DOCUMENT])
    assert manager.store.get_task(task_id)["references"] == [WIKI, DOCUMENT]  # type: ignore[index]

    # The brief names each URI, and holds the content of neither page.
    brief = brief_of(manager, task_id)
    assert [entry["uri"] for entry in brief["references"]] == [WIKI, DOCUMENT]
    assert PAGE not in json.dumps(brief)
    assert plan not in json.dumps(brief)
    assert gateway.calls == []

    # The worker reads each page of the list through the route.
    wiki_page = await read_reference(manager, token, uri=WIKI)
    assert wiki_page.status_code == 200
    assert wiki_page.json() == {"content": PAGE, "truncated": False}
    gateway.text = plan
    document = await read_reference(manager, token, uri=DOCUMENT)
    assert document.json() == {"content": plan, "truncated": False}
    assert [(call["tool"], call["arguments"]["path"]) for call in gateway.calls] == [
        ("read_file", "wiki/projects/panel-layout.md"),
        ("read_document", "documents/jake/panel-plan.md"),
    ]

    # A URI that the task does not name is not found: the code is 404 not_found.
    unlisted = await read_reference(manager, token, uri=CORRECTED)
    assert unlisted.status_code == 404
    assert unlisted.json() == {"error": "not_found"}

    # A second call of one URI comes from the entry of the task, with no
    # second call of the gateway.
    gateway.text = "A page that changed."
    again = await read_reference(manager, token, uri=WIKI)
    assert again.json() == {"content": PAGE, "truncated": False}
    assert len(gateway.calls) == 2
