"""References: a task names a page, and the worker reads it when it needs it."""

from __future__ import annotations

import pytest
from conftest import ALEX, CONFIG, make_settings, mcp_session, payload
from joshua_developer.locks import LockManager
from joshua_developer.manager import MAX_REFERENCES, Manager
from joshua_developer.runtime import StubRuntime
from joshua_developer.server import build_app
from joshua_developer.store import TaskStore

REPO = "github.com/example-home/app"
LIB = "github.com/example-home/lib"
WIKI = "wiki:wiki/projects/panel-layout.md"
DOCUMENT = "document:documents/jake/panel-plan.md"


@pytest.fixture
def manager(data_dir):
    settings = make_settings(
        data_dir, config={"repos": [*CONFIG["repos"], "gitlab.example.net/joshua/*"]}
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
