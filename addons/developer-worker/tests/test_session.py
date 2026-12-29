"""Tests for the session, with a fake SDK client. No CLI starts."""

from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from claude_agent_sdk import (
    AssistantMessage,
    RateLimitEvent,
    RateLimitInfo,
    ResultMessage,
    TextBlock,
    ToolUseBlock,
)
from conftest import (
    GIT_TOKEN,
    MANAGER_URL,
    TASK_TOKEN,
    FakeManager,
    FakeSDKClient,
    fake_factory,
    sleep_forever,
)
from joshua_developer_worker import git, session
from joshua_developer_worker.clock import Clock
from joshua_developer_worker.manager_client import TaskEnded

STRUCTURED = {
    "summary": "Added hello.txt.",
    "files_changed": ["hello.txt"],
    "tests_run": "pytest: 3 passed",
    "blocked": None,
}


def result_message(**overrides: Any) -> ResultMessage:
    fields: dict[str, Any] = {
        "subtype": "success",
        "duration_ms": 10,
        "duration_api_ms": 8,
        "is_error": False,
        "num_turns": 3,
        "session_id": "s1",
        "total_cost_usd": 0.25,
        "usage": {"input_tokens": 100, "output_tokens": 40},
        "result": "done",
        "structured_output": STRUCTURED,
    }
    fields.update(overrides)
    return ResultMessage(**fields)


def tool_use(name: str, data: dict[str, Any]) -> AssistantMessage:
    return AssistantMessage(content=[ToolUseBlock(id="t1", name=name, input=data)], model="m")


def options_for(tmp_path: Path, manager: FakeManager, clock: Clock) -> Any:
    client = manager.client()
    asker = session.Asker(client, clock)
    return session.build_options(
        "system",
        tmp_path,
        "claude-opus-5",
        80,
        session.ask_server(asker, session.ReferenceReader(client)),
        effort="high",
        env=session.cli_env(MANAGER_URL, TASK_TOKEN, tmp_path / "home", tmp_path / "cfg"),
        stderr=lambda line: None,
    )


def test_build_options_holds_the_tools_and_no_settings(
    tmp_path: Path, manager: FakeManager
) -> None:
    options = options_for(tmp_path, manager, Clock(60))
    assert options.tools == ["Read", "Edit", "Write", "Bash", "Glob", "Grep"]
    assert options.allowed_tools == [
        *session.BASE_TOOLS,
        "mcp__manager__ask",
        "mcp__manager__read_reference",
    ]
    assert set(options.disallowed_tools) == {"WebSearch", "WebFetch"}
    assert options.setting_sources == []
    assert options.permission_mode == "bypassPermissions"
    assert options.strict_mcp_config is True
    assert list(options.mcp_servers) == ["manager"]
    assert options.mcp_servers["manager"]["type"] == "sdk"
    assert options.output_format["schema"] == session.RESULT_SCHEMA
    assert options.model == "claude-opus-5"
    assert options.effort == "high"
    assert options.max_turns == 80


def test_the_tool_surface_of_the_worker_is_exact(tmp_path: Path, manager: FakeManager) -> None:
    """The tools and the servers of the session, name by name.

    This test holds the names, so a tool or a server that the worker gains
    fails it. The isolation of the worker cannot widen by accident.
    """
    options = options_for(tmp_path, manager, Clock(60))
    assert set(options.tools) == {"Read", "Edit", "Write", "Bash", "Glob", "Grep"}
    assert set(options.allowed_tools) == {
        "Read",
        "Edit",
        "Write",
        "Bash",
        "Glob",
        "Grep",
        "mcp__manager__ask",
        "mcp__manager__read_reference",
    }
    assert set(options.disallowed_tools) == {"WebSearch", "WebFetch"}
    assert not {"WebSearch", "WebFetch"} & set(options.tools + options.allowed_tools)
    assert set(options.mcp_servers) == {"manager"}
    assert options.strict_mcp_config is True
    assert options.setting_sources == []
    session.check_options(options)


def test_the_session_holds_the_two_tools_of_the_manager_server(
    tmp_path: Path, manager: FakeManager
) -> None:
    """The MCP surface of the session is two tools on the one server."""
    options = options_for(tmp_path, manager, Clock(60))
    manager_tools = set(options.allowed_tools) - set(session.BASE_TOOLS)
    assert manager_tools == {"mcp__manager__ask", "mcp__manager__read_reference"}
    assert set(session.MANAGER_TOOLS) == manager_tools
    assert all(name.startswith("mcp__manager__") for name in manager_tools)
    session.check_options(options)


def test_check_options_refuses_a_seventh_tool_or_a_second_server(
    tmp_path: Path, manager: FakeManager
) -> None:
    server = options_for(tmp_path, manager, Clock(60)).mcp_servers["manager"]
    for change, message in (
        ({"tools": [*session.BASE_TOOLS, "Task"]}, "only the file tools"),
        ({"allowed_tools": [*session.BASE_TOOLS, *session.MANAGER_TOOLS, "Task"]}, "allows only"),
        ({"allowed_tools": [*session.BASE_TOOLS, session.ASK_TOOL]}, "two tools"),
        ({"allowed_tools": [*session.BASE_TOOLS, session.READ_REFERENCE_TOOL]}, "two tools"),
        ({"mcp_servers": {"manager": server, "other": server}}, "one MCP server"),
        ({"mcp_servers": {}}, "one MCP server"),
        ({"mcp_servers": "/work/mcp.json"}, "one MCP server"),
        ({"strict_mcp_config": False}, "strict_mcp_config"),
    ):
        options = options_for(tmp_path, manager, Clock(60))
        for key, value in change.items():
            setattr(options, key, value)
        with pytest.raises(AssertionError, match=message):
            session.check_options(options)


def test_the_cli_environment_points_at_the_forwarder(tmp_path: Path) -> None:
    env = session.cli_env(MANAGER_URL + "/", TASK_TOKEN, tmp_path / "h", tmp_path / "c")
    assert env["ANTHROPIC_BASE_URL"] == f"{MANAGER_URL}/worker/claude"
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == TASK_TOKEN
    assert env["HOME"] == str(tmp_path / "h")
    assert env["CLAUDE_CONFIG_DIR"] == str(tmp_path / "c")
    for name in (
        "DISABLE_TELEMETRY",
        "DISABLE_ERROR_REPORTING",
        "DISABLE_AUTOUPDATER",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC",
    ):
        assert env[name] == "1"
    assert not any("PROXY" in key.upper() for key in env)


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"tools": ["Read", "WebSearch"]}, "may not hold"),
        ({"allowed_tools": ["WebFetch"]}, "may not hold"),
        ({"tools": ["Read", "Task"]}, "only the file tools"),
        ({"setting_sources": ["project"]}, "setting_sources"),
        ({"setting_sources": None}, "setting_sources"),
    ],
)
def test_check_options_refuses_the_web_and_settings(
    tmp_path: Path, manager: FakeManager, change: dict[str, Any], message: str
) -> None:
    options = options_for(tmp_path, manager, Clock(60))
    for key, value in change.items():
        setattr(options, key, value)
    with pytest.raises(AssertionError, match=message):
        session.check_options(options)


async def test_a_session_records_tools_and_the_structured_result(
    tmp_path: Path, manager: FakeManager
) -> None:
    options = options_for(tmp_path, manager, Clock(60))
    made: list[FakeSDKClient] = []
    script = [
        tool_use("Bash", {"command": "pytest -q " + "x" * 400}),
        AssistantMessage(content=[TextBlock(text="All good.")], model="m"),
        result_message(),
    ]
    log = session.SessionLog(manager.client())
    result = await session.run(
        options, "go", Clock(30), log=log, client_factory=fake_factory(script, made)
    )
    assert result.structured == STRUCTURED
    assert result.is_error is False and result.timed_out is False
    assert result.cost_usd == 0.25
    assert result.usage == {"input_tokens": 100, "output_tokens": 40}
    assert result.text == "done"
    assert result.tool_calls[0]["name"] == "Bash"
    assert len(result.tool_calls[0]["input"]) == session.MAX_TOOL_INPUT
    assert made[0].prompt == "go" and made[0].connected and made[0].disconnected
    assert "tool Bash" in "".join(manager.logs)


async def test_the_ask_tool_round_trip(tmp_path: Path, manager: FakeManager) -> None:
    manager.answer_after_polls = 2
    asker = session.Asker(manager.client(), Clock(30))
    reply = await asker({"question": "Which port?"})
    assert reply == {"content": [{"type": "text", "text": "Use port 8080."}]}
    assert asker.open_question is None
    assert manager.questions == ["Which port?"]


async def test_the_ask_tool_without_an_answer(manager: FakeManager) -> None:
    manager.answer_after_polls = 10_000
    asker = session.Asker(manager.client(), Clock(60), ask_wait_s=0.05)
    reply = await asker({"question": "Which port?"})
    assert reply["content"][0]["text"] == session.no_answer(0)
    assert reply["content"][0]["text"].startswith("No answer arrived in 0 seconds.")
    assert asker.open_question == "Which port?"
    assert manager.stops == 1
    assert asker.clock.paused is False


async def test_the_ask_tool_returns_at_once_when_nobody_can_be_reached(
    manager: FakeManager,
) -> None:
    manager.ask_reply = {"asked": True, "sent": False, "reason": "no_destination"}
    asker = session.Asker(manager.client(), Clock(3600))
    started = time.monotonic()
    reply = await asker({"question": "Which port?"})
    assert time.monotonic() - started < 5
    assert reply == {"content": [{"type": "text", "text": session.NOBODY}]}
    assert "Nobody can be reached" in session.NOBODY and "`blocked`" in session.NOBODY
    assert manager.polls == 0
    # The question stays open, so a stop reports it.
    assert asker.open_question == "Which port?"


async def test_the_read_reference_tool_returns_the_page(manager: FakeManager) -> None:
    manager.references = {"wiki:wiki/projects/panel-layout.md": "# Panel layout\n\nOne row."}
    reader = session.ReferenceReader(manager.client())
    reply = await reader({"uri": "wiki:wiki/projects/panel-layout.md"})
    assert reply == {"content": [{"type": "text", "text": "# Panel layout\n\nOne row."}]}
    assert manager.reads == ["wiki:wiki/projects/panel-layout.md"]
    assert reader.reads == 1


async def test_the_read_reference_tool_refuses_a_uri_the_task_does_not_name(
    manager: FakeManager,
) -> None:
    reader = session.ReferenceReader(manager.client())
    reply = await reader({"uri": "wiki:wiki/other.md"})
    assert reply["is_error"] is True
    assert reply["content"][0]["text"] == session.NOT_LISTED
    assert manager.reads == ["wiki:wiki/other.md"]


async def test_the_read_reference_tool_refuses_an_empty_uri(manager: FakeManager) -> None:
    reply = await session.ReferenceReader(manager.client())({"uri": "  "})
    assert reply["is_error"] is True
    assert reply["content"][0]["text"] == session.NO_URI
    assert manager.reads == []


async def test_the_read_reference_tool_after_the_task_ended(manager: FakeManager) -> None:
    manager.ended = True
    reply = await session.ReferenceReader(manager.client())({"uri": "wiki:wiki/a.md"})
    assert reply["is_error"] is True
    assert "ended" in reply["content"][0]["text"]


async def test_the_read_reference_tool_when_the_manager_fails(manager: FakeManager) -> None:
    reply = await session.ReferenceReader(manager.client(token="wrong"))({"uri": "wiki:wiki/a.md"})
    assert reply["is_error"] is True
    assert reply["content"][0]["text"] == session.REFERENCE_NOT_READ


async def test_the_read_reference_tool_when_the_manager_is_away(manager: FakeManager) -> None:
    client = manager.client()

    async def broken(uri: str) -> str:
        raise httpx.ConnectError("the manager is gone")

    client.read_reference = broken  # type: ignore[method-assign]
    reply = await session.ReferenceReader(client)({"uri": "wiki:wiki/a.md"})
    assert reply["is_error"] is True
    assert reply["content"][0]["text"] == session.REFERENCE_NOT_READ


async def test_the_ask_tool_refuses_an_empty_question(manager: FakeManager) -> None:
    reply = await session.Asker(manager.client(), Clock(0))({"question": "  "})
    assert reply["is_error"] is True
    assert manager.questions == []


async def test_the_ask_tool_after_the_task_ended(manager: FakeManager) -> None:
    manager.ended = True
    reply = await session.Asker(manager.client(), Clock(5))({"question": "Q?"})
    assert "ended" in reply["content"][0]["text"]


async def test_the_ask_tool_when_the_manager_fails(manager: FakeManager) -> None:
    reply = await session.Asker(manager.client(token="wrong"), Clock(5))({"question": "Q?"})
    assert "could not be sent" in reply["content"][0]["text"]


async def test_the_deadline_stops_the_session(tmp_path: Path, manager: FakeManager) -> None:
    options = options_for(tmp_path, manager, Clock(60))
    made: list[FakeSDKClient] = []
    script = [tool_use("Read", {"file_path": "a.py"}), sleep_forever]
    log = session.SessionLog(manager.client())
    result = await session.run(
        options, "go", Clock(0.2), log=log, client_factory=fake_factory(script, made)
    )
    assert result.timed_out is True
    assert made[0].interrupted and made[0].disconnected
    assert "deadline passed" in log.text()


async def test_a_deadline_in_the_past_starts_nothing(tmp_path: Path, manager: FakeManager) -> None:
    options = options_for(tmp_path, manager, Clock(60))
    made: list[FakeSDKClient] = []
    log = session.SessionLog(None)
    result = await session.run(
        options, "go", Clock(-1), log=log, client_factory=fake_factory([], made)
    )
    assert result.timed_out is True
    assert made[0].connected is False


async def test_an_sdk_error_is_a_failed_session(tmp_path: Path, manager: FakeManager) -> None:
    git.register_secret(GIT_TOKEN)
    options = options_for(tmp_path, manager, Clock(60))
    script = [RuntimeError(f"the CLI died with {GIT_TOKEN}")]
    log = session.SessionLog(manager.client())
    result = await session.run(
        options, "go", Clock(30), log=log, client_factory=fake_factory(script)
    )
    assert result.is_error is True
    assert result.error and "RuntimeError" in result.error
    assert GIT_TOKEN not in result.error
    assert GIT_TOKEN not in log.text()


async def test_an_error_result_is_a_failed_session(tmp_path: Path, manager: FakeManager) -> None:
    options = options_for(tmp_path, manager, Clock(60))
    script = [
        AssistantMessage(content=[TextBlock(text="partial")], model="m"),
        result_message(
            subtype="error_max_turns", is_error=True, result=None, structured_output=None
        ),
    ]
    result = await session.run(
        options,
        "go",
        Clock(30),
        log=session.SessionLog(None),
        client_factory=fake_factory(script),
    )
    assert result.is_error is True
    assert result.error == "the session ended with an error (error_max_turns)"
    assert result.structured is None
    assert result.text == "partial"


async def test_the_log_is_sent_every_interval(tmp_path: Path, manager: FakeManager) -> None:
    options = options_for(tmp_path, manager, Clock(60))

    async def pause(_: FakeSDKClient) -> None:
        await asyncio.sleep(0.15)

    script = [tool_use("Read", {"file_path": "a"}), pause, tool_use("Grep", {"pattern": "b"})]
    log = session.SessionLog(manager.client())
    await session.run(
        options,
        "go",
        Clock(30),
        log=log,
        client_factory=fake_factory(script),
        flush_s=0.05,
    )
    assert len(manager.logs) >= 2
    joined = "".join(manager.logs)
    assert joined.count("tool Read") == 1 and joined.count("tool Grep") == 1


async def test_the_log_stops_after_the_task_ended(manager: FakeManager) -> None:
    log = session.SessionLog(manager.client())
    manager.ended = True
    log.add("one")
    await log.flush()
    manager.ended = False
    log.add("two")
    await log.flush()
    assert manager.logs == []


async def test_a_log_that_fails_is_sent_later(manager: FakeManager) -> None:
    log = session.SessionLog(manager.client(token="wrong"))
    log.add("one")
    await log.flush()
    log.client = manager.client()
    await log.flush()
    assert manager.logs == ["one\n"]


def rate_limit(**fields: Any) -> RateLimitEvent:
    info = RateLimitInfo(status="allowed_warning", **fields)
    return RateLimitEvent(rate_limit_info=info, uuid="u1", session_id="s1")


def test_window_of_takes_the_two_windows_the_manager_guards() -> None:
    window = session.window_of(
        RateLimitInfo(
            status="allowed_warning",
            rate_limit_type="five_hour",
            utilization=0.853,
            resets_at=4071006240,
        )
    )
    assert window == {
        "name": "five_hour",
        "used_pct": 85.3,
        "resets_at": "2099-01-02T03:04:00+00:00",
    }
    # Another window type, and an event with no utilization, go nowhere.
    other = RateLimitInfo(status="allowed", rate_limit_type="seven_day_opus", utilization=0.9)
    assert session.window_of(other) is None
    empty = RateLimitInfo(status="allowed", rate_limit_type="seven_day")
    assert session.window_of(empty) is None
    no_time = RateLimitInfo(status="allowed", rate_limit_type="seven_day", utilization=0.5)
    assert session.window_of(no_time) == {
        "name": "seven_day",
        "used_pct": 50.0,
        "resets_at": None,
    }


async def test_a_rate_limit_event_goes_to_the_manager_and_the_session_goes_on(
    tmp_path: Path, manager: FakeManager
) -> None:
    manager.limits_paused = True
    options = options_for(tmp_path, manager, Clock(60))
    script = [
        rate_limit(rate_limit_type="five_hour", utilization=0.85, resets_at=4071006240),
        rate_limit(rate_limit_type="overage", utilization=0.1),
        AssistantMessage(content=[TextBlock(text="All good.")], model="m"),
        result_message(),
    ]
    log = session.SessionLog(manager.client())
    client = manager.client()
    result = await session.run(
        options, "go", Clock(30), log=log, client_factory=fake_factory(script), manager=client
    )
    await client.aclose()
    assert result.is_error is False and result.text == "done"
    assert manager.windows == [
        {"name": "five_hour", "used_pct": 85.0, "resets_at": "2099-01-02T03:04:00+00:00"}
    ]
    joined = "".join(manager.logs)
    assert "limits five_hour at 85 percent" in joined
    assert "the run of this task paused for the limits" in joined


async def test_a_rate_limit_event_that_the_manager_refuses_is_only_logged(
    tmp_path: Path, manager: FakeManager, caplog
) -> None:
    options = options_for(tmp_path, manager, Clock(60))
    script = [rate_limit(rate_limit_type="five_hour", utilization=0.85), result_message()]
    log = session.SessionLog(manager.client())
    client = manager.client(token="wrong")
    with caplog.at_level(logging.WARNING):
        result = await session.run(
            options, "go", Clock(30), log=log, client_factory=fake_factory(script), manager=client
        )
    await client.aclose()
    assert result.is_error is False
    assert "the limits window was not sent" in caplog.text
    assert "limits five_hour" not in "".join(manager.logs)


async def test_a_session_without_a_manager_sends_no_window(
    tmp_path: Path, manager: FakeManager
) -> None:
    options = options_for(tmp_path, manager, Clock(60))
    script = [rate_limit(rate_limit_type="five_hour", utilization=0.85), result_message()]
    log = session.SessionLog(manager.client())
    await session.run(options, "go", Clock(30), log=log, client_factory=fake_factory(script))
    assert manager.windows == []


def test_parse_structured() -> None:
    assert session.parse_structured('{"summary": "s", "files_changed": "x", "blocked": " "}') == {
        "summary": "s",
        "files_changed": [],
        "tests_run": "",
        "blocked": None,
    }
    assert session.parse_structured({"summary": "s", "blocked": "Which port?"})["blocked"] == (
        "Which port?"
    )
    assert session.parse_structured("plain text") is None
    assert session.parse_structured("{not json") is None
    assert session.parse_structured({"files_changed": []}) is None
    assert session.parse_structured(None) is None


async def test_the_ask_tool_pauses_the_clock_while_it_waits(manager: FakeManager) -> None:
    now = [0.0]
    clock = Clock(10, now=lambda: now[0])
    manager.answer_after_polls = 3
    manager.poll_delay_s = 0.05
    asker = session.Asker(manager.client(), clock)
    waiting = asyncio.create_task(asker({"question": "Which port?"}))
    await asyncio.sleep(0.02)
    assert clock.paused
    # An hour passes while the question waits. It does not count as work.
    now[0] += 3600
    reply = await waiting
    assert reply["content"][0]["text"] == "Use port 8080."
    assert not clock.paused
    assert clock.remaining() == 10
    assert asker.waited_s > 0
    assert manager.stops == 0


async def test_the_ask_tool_stops_at_the_wait_limit(manager: FakeManager) -> None:
    manager.answer_after_polls = 10_000
    manager.poll_delay_s = 0.02
    clock = Clock(60)
    asker = session.Asker(manager.client(), clock, ask_wait_s=0.1)
    started = time.monotonic()
    reply = await asker({"question": "Which port?"})
    assert time.monotonic() - started < 2
    assert reply["content"][0]["text"].startswith("No answer arrived in 0 seconds.")
    assert manager.stops == 1
    assert not clock.paused
    assert asker.open_question == "Which port?"


async def test_the_wait_limit_is_a_total_for_the_task(manager: FakeManager) -> None:
    manager.answer_after_polls = 10_000
    manager.poll_delay_s = 0.02
    asker = session.Asker(manager.client(), Clock(60), ask_wait_s=1.0)
    # The first question waits about 0.3 s of the 1 s, then gets its answer.
    first = asyncio.create_task(asker({"question": "Which port?"}))
    await asyncio.sleep(0.3)
    manager.answer_after_polls = 0
    reply = await first
    assert reply["content"][0]["text"] == "Use port 8080."
    used = asker.waited_s
    assert 0.25 < used < 0.9
    # The second question gets only what is left, not a full second.
    manager.answer_after_polls = 10_000
    started = time.monotonic()
    reply = await asker({"question": "Which host?"})
    second = time.monotonic() - started
    assert reply["content"][0]["text"].startswith("No answer arrived")
    assert second < 1.0 - used + 0.2
    assert manager.stops == 1
    assert asker.waited_s < 1.0 + 0.2
    # Nothing is left: a third question returns at once, unsent, and stops the wait.
    started = time.monotonic()
    reply = await asker({"question": "Which user?"})
    assert time.monotonic() - started < 0.05
    assert reply["content"][0]["text"] == session.no_wait_left(1.0)
    assert manager.questions == ["Which port?", "Which host?"]
    assert manager.stops == 2
    assert asker.open_question == "Which user?"
    assert not asker.clock.paused


async def test_a_failed_stop_still_returns_the_no_answer_text(manager: FakeManager) -> None:
    manager.answer_after_polls = 10_000

    async def broken() -> int:
        raise httpx.ConnectError("the manager is gone")

    client = manager.client()
    client.stop_ask = broken  # type: ignore[method-assign]
    asker = session.Asker(client, Clock(60), ask_wait_s=0.05)
    reply = await asker({"question": "Which port?"})
    assert reply["content"][0]["text"].startswith("No answer arrived")


def test_duration() -> None:
    assert session.duration(1) == "1 second"
    assert session.duration(45) == "45 seconds"
    assert session.duration(60) == "1 minute"
    assert session.duration(7200) == "120 minutes"


async def test_the_watchdog_stops_the_session_at_the_budget(
    tmp_path: Path, manager: FakeManager
) -> None:
    options = options_for(tmp_path, manager, Clock(60))
    made: list[FakeSDKClient] = []
    started = time.monotonic()
    result = await session.run(
        options,
        "go",
        Clock(0.1),
        log=session.SessionLog(None),
        client_factory=fake_factory([sleep_forever], made),
        watch_s=0.01,
    )
    assert result.timed_out is True
    assert made[0].interrupted
    assert time.monotonic() - started < 2


async def test_the_watchdog_stops_the_session_when_the_task_ended(
    tmp_path: Path, manager: FakeManager
) -> None:
    """A ``stop_task`` ends the task, so the session stops and nothing is reported."""
    options = options_for(tmp_path, manager, Clock(60))
    made: list[FakeSDKClient] = []

    async def stopped(_: FakeSDKClient) -> None:
        # The person stops the task while the session runs.
        manager.ended = True
        await asyncio.sleep(3600)

    log = session.SessionLog(manager.client())
    started = time.monotonic()
    with pytest.raises(TaskEnded):
        await session.run(
            options,
            "go",
            Clock(30),
            log=log,
            client_factory=fake_factory([tool_use("Read", {"file_path": "a.py"}), stopped], made),
            flush_s=0.01,
            watch_s=0.01,
        )
    assert time.monotonic() - started < 2
    assert made[0].interrupted and made[0].disconnected
    assert log.closed is True
    assert manager.reports == []


async def test_the_watchdog_waits_while_the_clock_is_paused(
    tmp_path: Path, manager: FakeManager
) -> None:
    clock = Clock(0.1)
    options = options_for(tmp_path, manager, clock)
    made: list[FakeSDKClient] = []

    async def wait_for_an_answer(_: FakeSDKClient) -> None:
        clock.pause()
        # The wall time passes the budget three times over.
        await asyncio.sleep(0.3)
        clock.resume()

    script = [wait_for_an_answer, result_message()]
    result = await session.run(
        options,
        "go",
        clock,
        log=session.SessionLog(None),
        client_factory=fake_factory(script, made),
        watch_s=0.01,
    )
    assert result.timed_out is False
    assert result.structured == STRUCTURED
    assert not made[0].interrupted


# --- the scripted session (the JOSHUA_WORKER_FAKE_SESSION test aid) ---------


def test_fake_mode_reads_only_1_and_ask() -> None:
    assert session.fake_mode({}) is None
    assert session.fake_mode({"JOSHUA_WORKER_FAKE_SESSION": ""}) is None
    assert session.fake_mode({"JOSHUA_WORKER_FAKE_SESSION": "1"}) == "1"
    assert session.fake_mode({"JOSHUA_WORKER_FAKE_SESSION": " ask "}) == "ask"
    # Any other value runs the real session.
    assert session.fake_mode({"JOSHUA_WORKER_FAKE_SESSION": "yes"}) is None


async def test_by_default_run_takes_the_sdk_path(tmp_path: Path, manager: FakeManager) -> None:
    made: list[FakeSDKClient] = []
    options = options_for(tmp_path, manager, Clock(60))
    got = await session.run(
        options,
        "go",
        Clock(30),
        log=session.SessionLog(None),
        client_factory=fake_factory([result_message()], made),
    )
    assert len(made) == 1 and made[0].connected
    assert got.structured == STRUCTURED


async def test_the_fake_switch_skips_the_sdk(tmp_path: Path, manager: FakeManager) -> None:
    def refuse(**_: Any) -> Any:
        raise AssertionError("the SDK client was built")

    repo = tmp_path / "repo"
    git._run(["init", "--quiet", "-b", "main", str(repo)])
    git._run(["config", "user.name", "Alex Example"], cwd=repo)
    git._run(["config", "user.email", "alex@example.test"], cwd=repo)
    options = options_for(repo, manager, Clock(60))
    got = await session.run(
        options, "go", Clock(30), log=session.SessionLog(None), client_factory=refuse, fake="1"
    )
    assert not got.is_error
    assert got.structured is not None and got.structured["blocked"] is None
    assert got.structured["files_changed"] == [session.FAKE_FILE]
    assert (repo / session.FAKE_FILE).read_text() == "task unknown\n"


async def test_the_scripted_ask_mode_needs_the_asker(tmp_path: Path) -> None:
    got = await session.run_scripted("ask", tmp_path, None, session.SessionLog(None))
    assert got.is_error
    assert "ask tool" in (got.error or "")


async def test_a_scripted_commit_that_fails_is_a_failed_session(tmp_path: Path) -> None:
    # tmp_path is not a repository, so git add fails.
    log = session.SessionLog(None)
    got = await session.run_scripted("1", tmp_path, None, log)
    assert got.is_error
    assert "git add failed" in (got.error or "")
    assert "session failed" in log.text()


def test_the_cli_tries_long_enough_to_outlast_the_manager_grace(tmp_path: Path) -> None:
    env = session.cli_env(MANAGER_URL, TASK_TOKEN, tmp_path / "h", tmp_path / "c", 600)
    tries = int(env["CLAUDE_CODE_MAX_RETRIES"])
    waits = [min(0.5 * 2**n, 32.0) for n in range(tries)]
    assert sum(waits) >= 600
    assert sum(waits[:-1]) < 600
    # A short grace never goes below the CLI default of 10 tries.
    assert session.cli_retries(1) == 10
