"""References: a task names a page, and the worker reads it when it needs it."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from conftest import ALEX, CONFIG, make_settings, mcp_session, payload
from joshua_developer import references
from joshua_developer.locks import LockManager
from joshua_developer.manager import MAX_REFERENCES, Manager
from joshua_developer.runtime import Report, StubRuntime
from joshua_developer.server import build_app
from joshua_developer.store import TaskStore
from mcp_types import CallToolResult, TextContent

REPO = "github.com/example-home/app"
LIB = "github.com/example-home/lib"
WIKI = "wiki:wiki/projects/panel-layout.md"
DOCUMENT = "document:documents/jake/panel-plan.md"
GATEWAY = "http://gateway.test:8000"
FLEET_TOKEN = "fake-fleet-token"
PAGE = "The panel holds three rows."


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
