"""The developer addon manager: coding tasks over MCP.

The addon serves MCP at ``/mcp`` over streamable HTTP. ``GET /healthz`` stays
open and names no person. When a bearer is configured (``DEVELOPER_TOKENS``
or ``ADDON_TOKEN``), every other route needs ``Authorization: Bearer
<token>``; a missing or wrong token gets 401. A ``DEVELOPER_TOKENS`` bearer
names a person. The ``ADDON_TOKEN`` bearer names no person: it may read every
task and list the personas, and every other tool gives it "403 forbidden".
A person sees only their own tasks.

``GET /v1/jobs`` reads the jobs for a viewer: the active ones by default, with
the open question of each. The same bearer guards it.

``start`` also builds the worker side: the worker API for port 8001
(``worker_api``), the git host tunnel for port 8002 (``git_proxy``), and,
with ``packages.enabled`` in ``developer.yaml``, the package proxy for port
8003 (``package_proxy``). ``python -m joshua_developer`` serves them in one
process.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
from collections.abc import AsyncIterator
from typing import Any

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import CallToolResult
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send

from joshua_developer.config import Caller, Settings, settings_from_env
from joshua_developer.git_proxy import GitProxy, task_target
from joshua_developer.locks import LockManager
from joshua_developer.log import get_logger
from joshua_developer.manager import Manager, rejected
from joshua_developer.origin import origin_of, task_links, with_links
from joshua_developer.package_proxy import PackageProxy
from joshua_developer.runtime import Runtime, StubRuntime
from joshua_developer.store import ACTIVE_STATUSES, STATUSES, TaskStore
from joshua_developer.worker_api import build_worker_app

logger = get_logger("joshua_developer")

OPEN_PATHS = frozenset({"/healthz"})
_BEARER = "Bearer "
MAX_LIST = 100
# The most jobs GET /v1/jobs answers, and the count with no limit query.
MAX_JOBS = 200

mcp = MCPServer(name="developer")

_manager: Manager | None = None
# The worker API app and the git host tunnel that start() built.
worker_app: Starlette | None = None
git_proxy: GitProxy | None = None
# The package proxy, or None when packages.enabled is false.
package_proxy: PackageProxy | None = None


def _get_manager() -> Manager:
    if _manager is None:
        raise RuntimeError("build_app has not run")
    return _manager


# --- callers -------------------------------------------------------------


def find_caller(settings: Settings, authorization: str | None) -> Caller | None:
    """The caller that ``authorization`` names, or None for a missing or wrong token.

    Every configured token is compared with ``hmac.compare_digest``, so the
    time taken does not tell which token a bearer is close to. With no token
    configured, the caller has no person.
    """
    if settings.open:
        return Caller(person=None)
    raw = authorization or ""
    provided = raw[len(_BEARER) :] if raw.startswith(_BEARER) else ""
    found = None
    for token, caller in settings.tokens.items():
        if hmac.compare_digest(provided.encode(), token.encode()) and provided:
            found = caller
    return found


def _caller(ctx: Context) -> Caller:
    # The auth middleware checked this same header on the HTTP request that
    # carries this message, so here it only selects the caller.
    headers = ctx.headers or {}
    caller = find_caller(_get_manager().settings, headers.get("authorization"))
    if caller is None:
        raise ToolError("401 unauthorized")
    return caller


def _person(ctx: Context) -> str:
    caller = _caller(ctx)
    if caller.person is None:
        logger.warning({"message": "refused a person tool to a caller with no person"})
        raise ToolError("403 forbidden: this tool needs a person")
    return caller.person


def _own_task(caller: Caller, task_id: str) -> dict[str, Any]:
    """The task, when the caller may see it. Another person's task is "not found"."""
    task = _get_manager().store.get_task(task_id)
    if task is None or (caller.person is not None and task["person"] != caller.person):
        raise ToolError(f"404 not found: no task {task_id}")
    return task


def _linked(result: dict[str, Any], workspace: str | None) -> dict | CallToolResult:
    """``result`` of a start tool, with the link of the pull request it reworks."""
    task_id = result.get("task_id")
    if not workspace or not task_id:
        return result
    return with_links(result, task_links(_get_manager().store.get_task(str(task_id))))


# --- tools ---------------------------------------------------------------


@mcp.tool()
async def develop(
    repo: str,
    brief: str,
    ctx: Context,
    base_branch: str | None = None,
    branch: str | None = None,
    persona: str | None = None,
    notify: str | None = None,
    refs: list[str] | None = None,
    references: list[str] | None = None,
) -> dict:
    """Start a coding task on a repository. Returns task_id, persona, and status at once.

    repo is a URL or host/owner/name, such as github.com/owner/name. brief is
    all the context the worker gets: the goal, the acceptance criteria, the
    links, and what you read in the issue. branch is the branch to work on;
    without it the task gets a new branch,
    joshua/<first line in kebab case>-<id>. base_branch is the branch to
    start from; without it, main. persona is a name from
    list_personas. notify is the chat that gets the report; without it, the
    person's setting. refs is a list of up to 5 other repositories, in the
    same form as repo, that the worker can read: each one is cloned read-only
    next to the checkout, on its default branch, so the worker can port or
    copy code from it. The worker pushes only to repo. references is a list of
    up to 20 pages that the task can read, each one as a URI: wiki:<path> is a
    page of the wiki, document:<path> is a document (an HTML artifact too, so
    a user interface mockup goes here), and repo:<host>/<owner>/<name>:<path>
    is one file of repo or of a repository in refs. The worker reads a
    reference when it needs it, so name the page in references and keep its
    content out of brief. The task ends at the pushed branch: it opens no
    pull request, so you write the pull request text from the report and open
    it yourself. A call is rejected when
    the repository, or one in refs, is not in the person's list, when its git
    host has no platform or no token, when a reference has an unknown scheme or
    no path, when too many tasks run, or when another task works on the same
    branch.
    """
    person = _person(ctx)
    workspace = origin_of(ctx)
    result = await _get_manager().develop(
        person,
        repo,
        brief,
        base_branch=base_branch,
        branch=branch,
        persona=persona,
        notify_to=notify,
        refs=refs,
        references=references,
        workspace=workspace,
    )
    return _linked(result, workspace)


@mcp.tool()
async def rework(
    repo: str,
    feedback: str,
    ctx: Context,
    pr: int | str | None = None,
    branch: str | None = None,
    persona: str | None = None,
    notify: str | None = None,
    refs: list[str] | None = None,
    references: list[str] | None = None,
) -> dict:
    """Start a task that applies review feedback to a pull request, on its source branch.

    pr is the pull request number or its URL. The git host names the source
    branch. feedback is the change the review asks for. A plain git host has
    no pull requests: give branch there, and not pr. references names the
    pages of the task, as for develop: the worker reads one when it needs it,
    so the content of a reference is not in the brief. The other arguments are
    the same as for develop. One task at a time works on one pull request.
    """
    person = _person(ctx)
    workspace = origin_of(ctx)
    result = await _get_manager().rework(
        person,
        repo,
        pr,
        feedback,
        persona=persona,
        notify_to=notify,
        branch=branch,
        refs=refs,
        references=references,
        workspace=workspace,
    )
    return _linked(result, workspace)


def _own_run(ctx: Context, run_id: str | None, project: str | None) -> dict[str, Any]:
    """The run for a ``run_id`` or a ``project`` of the caller, or a rejection dict."""
    return _get_manager().runs.find(_person(ctx), run_id, project)


@mcp.tool()
async def run_project(
    repo: str,
    project: str,
    ctx: Context,
    branch: str | None = None,
    persona: str | None = None,
    notify: str | None = None,
) -> dict:
    """Work through the open tasks of a tasks project on one branch.

    project is a project id, slug, or name from the tasks addon. The run starts
    the first open task in roadmap order, as develop on branch (default
    feat-<project slug>). Each finished task is marked done in tasks, and the
    next one starts on the same branch, with no model turn. The person gets a
    verbatim line for each finished task, and a message at the end of a phase
    (a task group), at the limits ceiling, on a question, on a failure that one
    retry did not fix, and at the end of the project. A run opens no pull
    request, and it never merges: it ends at the branch, and you write the pull
    request text and open it yourself. repo, persona, and notify are as for
    develop. A call is rejected when the tasks addon is not set (TASKS_URL),
    when the project is unknown or has no ready task, or when the project
    already has an active or paused run on the repository. Use run_status,
    pause_run, resume_run, and stop_run to follow and steer it.
    """
    person = _person(ctx)
    result = await _get_manager().runs.start(
        person,
        repo,
        project,
        branch=branch,
        persona=persona,
        notify_to=notify,
        workspace=origin_of(ctx),
    )
    return result


@mcp.tool()
async def run_status(ctx: Context, run_id: str | None = None, project: str | None = None) -> dict:
    """The state of a run: its status, branch, and current task.

    Give run_id or project. With neither, the result lists your recent runs.
    status is active, paused, stopped, or done.
    """
    caller = _caller(ctx)
    manager = _get_manager()
    if not run_id and not project:
        return {"runs": manager.store.list_runs(caller.person, limit=20)}
    run = manager.runs.find(caller.person, run_id, project)
    if run.get("status") == "rejected":
        return run
    return manager.runs.describe(run)


@mcp.tool()
async def pause_run(ctx: Context, run_id: str | None = None, project: str | None = None) -> dict:
    """Pause a run. The task that runs now goes on to its end; no next task starts."""
    run = _own_run(ctx, run_id, project)
    if run.get("status") == "rejected":
        return run
    return await _get_manager().runs.pause(run)


@mcp.tool()
async def resume_run(ctx: Context, run_id: str | None = None, project: str | None = None) -> dict:
    """Resume a paused run: it starts the next open task, and goes on from there.

    A run pauses at the end of a phase, at the limits ceiling, after a second
    failure, and when you call pause_run. Resume skips the ceiling check once.
    """
    run = _own_run(ctx, run_id, project)
    if run.get("status") == "rejected":
        return run
    return await _get_manager().runs.resume(run)


@mcp.tool()
async def stop_run(ctx: Context, run_id: str | None = None, project: str | None = None) -> dict:
    """Stop a run for good. The task that runs now goes on to its end; no next task starts."""
    run = _own_run(ctx, run_id, project)
    if run.get("status") == "rejected":
        return run
    return await _get_manager().runs.stop(run)


@mcp.tool()
async def answer(task_id: str, text: str, ctx: Context) -> dict:
    """Give a task the answer to its question.

    A task waits when task_status shows an open_question. The text is the
    answer, from what you know or from what the person said. When the task
    is blocked or timed_out and its worker pushed the branch, the answer
    resumes it: a new worker continues on the branch. A task that failed
    because its push failed, and whose commits the manager saved, also
    resumes: the new worker restores the commits. When the session of the
    earlier worker was complete, the new worker only pushes them.
    """
    person = _person(ctx)
    task = _own_task(Caller(person=person), task_id)
    return await _get_manager().answer(person, task, text)


@mcp.tool()
async def resume(
    task_id: str,
    ctx: Context,
    note: str | None = None,
    persona: str | None = None,
    references: list[str] | None = None,
) -> dict:
    """Start one new worker for a task that ran out of turns or out of time.

    The new worker takes the work of the worker before it: the same
    repository, the same branch, the same work directory, and the same
    persona. It reads the checkout, commits what is not committed, and goes
    on with the brief. It never starts the task over. note is extra
    direction for this worker, such as what to leave out; without it, the
    worker gets the brief and the report of the worker before it only.
    persona is a name from list_personas, for a worker with another model;
    without it, the persona of the task. references is a new reference list,
    in the form that develop takes: it replaces the list of the task, and the
    brief of the new worker names it. Give it when a worker reports a
    reference that it cannot read, with the URI corrected. Without it, the
    task keeps its list. task_status shows resumable true
    when a task takes this call. A call is rejected when the task did not
    fail or time out, when it ended for another cause than the turn limit,
    the session timeout, or a worker that is gone, when its work directory
    no longer holds a checkout, and when the task reached work.max_resumes:
    read the log with task_output first in that case. A task of another
    person is not found.
    """
    person = _person(ctx)
    task = _own_task(Caller(person=person), task_id)
    return await _get_manager().resume(
        person, task, note=note, persona=persona, references=references
    )


@mcp.tool()
async def stop_task(task_id: str, ctx: Context, reason: str | None = None) -> dict:
    """Stop the worker of one task that still runs, so it spends no more tokens.

    reason says why, and task_status and the job list show it. The task ends
    cancelled: it is not a failure. The worker makes no more model call, it
    pushes nothing, and no next task of a run starts. The work directory of
    the task and the commits in it stay, so the resume tool takes the task up
    again; the answer says in resumable whether it can. The answer also holds
    the input and the output tokens that the task spent before the stop. A
    task that ended already is not changed, and the answer names its status.
    A task of another person is not found.
    """
    person = _person(ctx)
    task = _own_task(Caller(person=person), task_id)
    return await _get_manager().stop_task(person, task, reason=reason)


@mcp.tool()
async def task_status(task_id: str, ctx: Context) -> dict:
    """The state of one task.

    status is dispatched, running, success, failed, blocked, timed_out, or
    cancelled. The result also has the branch, the base branch, the diff
    summary, the cost, the summary, the error, the reason of a stop
    (cancel_reason), the open question, the scan result (clean,
    partial, hit, unavailable, or disabled), the resumes of the task, and
    resumable: true when the resume tool takes the task up again. pr_url and
    pr_number name the pull request that a rework works on; a develop task
    has none, because the developer opens no pull request.
    """
    caller = _caller(ctx)
    task = {**_own_task(caller, task_id), "resumable": _get_manager().resumable(task_id)}
    return with_links(task, task_links(task)) if origin_of(ctx) else task


@mcp.tool()
async def task_output(task_id: str, ctx: Context) -> dict:
    """The full report and the session log of one task, for debugging.

    history holds the reports of the earlier workers of a resumed task.
    """
    task = _own_task(_caller(ctx), task_id)
    full = _get_manager().store.get_task_full(task["task_id"]) or {}
    report = full.get("report") or {}
    return {
        "task_id": task["task_id"],
        "status": task["status"],
        "error": task["error"],
        "report": {key: value for key, value in report.items() if key != "log"} or None,
        # The report's log when the worker sent one, else the lines from /worker/log.
        "log": report.get("log") or full.get("session_log") or "",
        "history": full.get("history") or [],
    }


@mcp.tool()
async def list_tasks(ctx: Context, limit: int = 10) -> dict:
    """The recent tasks of the person, the newest first. limit is 1 to 100."""
    caller = _caller(ctx)
    limit = max(1, min(int(limit), MAX_LIST))
    tasks = _get_manager().store.list_tasks(caller.person, limit)
    return {"tasks": tasks}


@mcp.tool()
async def get_settings(ctx: Context) -> dict:
    """The person's settings: git_name, git_email, default_persona, and notify."""
    person = _person(ctx)
    return _get_manager().effective_settings(person)


@mcp.tool()
async def set_settings(
    ctx: Context,
    git_name: str | None = None,
    git_email: str | None = None,
    default_persona: str | None = None,
    notify: str | None = None,
) -> dict:
    """Change the person's settings. Returns the settings after the change.

    Give only the fields to change. An empty string removes the change, and
    the value from the addon configuration applies again. git_name and
    git_email go on the person's commits. default_persona is a name from
    list_personas. notify is the chat that gets a report.
    """
    person = _person(ctx)
    manager = _get_manager()
    for name, value in (("git_name", git_name), ("git_email", git_email), ("notify", notify)):
        if value is not None and len(value) > 320:
            return rejected("invalid_arguments", f"{name} is longer than 320 characters")
    if git_email and ("@" not in git_email or any(c.isspace() for c in git_email)):
        return rejected("invalid_arguments", "git_email is not an email address")
    if default_persona and default_persona not in manager.config.personas:
        return rejected(
            "unknown_persona",
            f"the persona {default_persona!r} is not known; list_personas names the personas",
        )
    manager.store.set_settings(
        person,
        git_name=git_name,
        git_email=git_email,
        default_persona=default_persona,
        notify=notify,
    )
    logger.info({"message": "settings changed", "person": person})
    return manager.effective_settings(person)


@mcp.tool()
async def list_personas(ctx: Context) -> dict:
    """The personas: the model, the effort, the turn limit, and the timeout of each.

    default is the persona a task gets when the call names none.
    """
    caller = _caller(ctx)
    manager = _get_manager()
    return {
        "personas": {
            name: persona.model_dump() for name, persona in manager.config.personas.items()
        },
        "default": manager.resolve_persona(caller.person, None),
    }


# --- HTTP ----------------------------------------------------------------


class BearerAuthMiddleware:
    """Require a known bearer on every path except ``OPEN_PATHS``.

    Skips the check when no bearer is configured: the network is the
    boundary in that case.
    """

    def __init__(self, app: ASGIApp, settings: Settings) -> None:
        self.app = app
        self.settings = settings

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or self.settings.open or scope["path"] in OPEN_PATHS:
            await self.app(scope, receive, send)
            return
        headers = dict(scope["headers"])
        raw = headers.get(b"authorization", b"").decode("latin-1")
        if find_caller(self.settings, raw) is None:
            logger.warning({"message": "rejected request: missing or wrong token"})
            response = JSONResponse({"error": "unauthorized"}, status_code=401)
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)


async def healthz(request: Request) -> Response:
    return JSONResponse({"ok": True})


def job_of(task: dict[str, Any]) -> dict[str, Any]:
    """One job of ``GET /v1/jobs``, from the columns of a task.

    ``notify_channel`` is the notify reference of the task: ``workspace:<id>``
    for a task that a workspace dispatched, else the chat of the task.
    ``tokens`` is the input and the output tokens together, and ``tokens`` and
    ``cost`` are 0 for a task with no usage yet. ``reason`` is why a cancelled
    task was stopped, and None for every other task.
    """
    workspace = task["workspace"]
    return {
        "id": task["task_id"],
        "kind": task["task_type"],
        "project": task["repo"],
        "branch": task["branch_name"],
        "status": task["status"],
        "started_at": task["started_at"],
        "notify_channel": f"workspace:{workspace}" if workspace else task["notify"],
        "workspace": workspace,
        "question": task["open_question"],
        "question_at": task["asked_at"],
        "reason": task["cancel_reason"],
        "tokens": (task["input_tokens"] or 0) + (task["output_tokens"] or 0),
        "cost": task["estimated_cost"] or 0.0,
    }


def job_limit(raw: str | None) -> int:
    """The ``limit`` query as a count of 1 to ``MAX_JOBS``. A bad value gives the most."""
    try:
        value = int(raw) if raw else MAX_JOBS
    except ValueError:
        value = MAX_JOBS
    return max(1, min(value, MAX_JOBS))


def job_statuses(raw: str | None) -> list[str]:
    """The ``status`` query as status names. With no query, the active statuses."""
    if not raw:
        return list(ACTIVE_STATUSES)
    return [name for name in (part.strip() for part in raw.split(",")) if name in STATUSES]


async def jobs(request: Request) -> Response:
    """``GET /v1/jobs``: the jobs the viewer shows, the newest first.

    With no query, the active jobs only. ``status`` is a comma-separated list
    of status names, and ``limit`` caps the count. A caller with no person
    reads the jobs of every person; a person reads their own.
    """
    caller = find_caller(_get_manager().settings, request.headers.get("authorization"))
    if caller is None:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    tasks = _get_manager().store.list_jobs(
        caller.person,
        job_statuses(request.query_params.get("status")),
        job_limit(request.query_params.get("limit")),
    )
    return JSONResponse({"jobs": [job_of(task) for task in tasks]})


mcp.custom_route("/healthz", methods=["GET"])(healthz)
mcp.custom_route("/v1/jobs", methods=["GET"])(jobs)


def make_runtime(manager: Manager, settings: Settings, stub_delay_s: float | None) -> Runtime:
    """The runtime that ``WORKER_RUNTIME`` names."""
    if settings.worker_runtime == "docker":
        from joshua_developer.runtime_docker import DockerRuntime

        runtime = DockerRuntime(manager, settings)
        runtime.pull_image()
        return runtime
    if settings.worker_runtime == "kubernetes":
        from joshua_developer.runtime_k8s import KubernetesRuntime

        return KubernetesRuntime(manager, settings)
    if settings.worker_runtime == "stub":
        return StubRuntime(manager, delay_s=stub_delay_s)
    raise RuntimeError(f"the {settings.worker_runtime} runtime is not in this release")


def start(settings: Settings, stub_delay_s: float | None = 1.0) -> Manager:
    """Open the store, build the manager and its runtime, and recover from a restart.

    It also builds the worker API app, the git host tunnel, and, when
    ``packages.enabled`` is true, the package proxy for the manager.
    """
    global _manager, worker_app, git_proxy, package_proxy
    if _manager is not None:
        _manager.store.close()
    store = TaskStore(settings.db_path)
    manager = Manager(settings, store, LockManager())
    _manager = manager
    active = manager.recover()
    manager.runtime = make_runtime(manager, settings, stub_delay_s)
    worker_app = build_worker_app(manager)
    git_proxy = GitProxy(lambda token: task_target(manager, token))
    packages = settings.config.packages
    package_proxy = PackageProxy(packages.hosts) if packages.enabled else None
    logger.info(
        {
            "message": "developer ready",
            "people": sorted(c.person for c in settings.tokens.values() if c.person),
            "open": settings.open,
            "runtime": settings.worker_runtime,
            "network": settings.config.network,
            "packages": sorted(packages.hosts) if packages.enabled else [],
            "active_at_start": len(active),
        }
    )
    return manager


def build_app(settings: Settings | None = None, stub_delay_s: float | None = 1.0) -> ASGIApp:
    """Build the addon's ASGI app: the MCP routes plus the auth wrapper.

    The manager starts here, before the first request. The app lifespan
    watches the workers that still run again, sends the reports of the
    tasks whose worker is gone, and starts the resume timer of the runs that
    wait for a usage limits reset.
    ``host="0.0.0.0"`` turns off the SDK's loopback-only DNS-rebinding guard:
    a caller reaches this addon by its cluster or compose hostname, never by
    ``localhost``, and the guard would otherwise reject every real request.
    """
    settings = settings or settings_from_env()
    manager = start(settings, stub_delay_s)
    inner = mcp.streamable_http_app(streamable_http_path="/mcp", host="0.0.0.0")
    session_lifespan = inner.router.lifespan_context

    @contextlib.asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[None]:
        async with session_lifespan(app):
            # A restart leaves the workers running: watch them again before
            # the first request, and fail only the tasks with no worker.
            await manager.reattach_workers()
            await manager.send_recovered_reports()
            sweeper = asyncio.create_task(manager.sweep_forever())
            # The runs that wait for a limits reset: the timer reads them
            # from the store, so a restart does not lose a pause.
            limits = asyncio.create_task(manager.runs.watch_limits_forever())
            try:
                yield
            finally:
                for job in (sweeper, limits):
                    job.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await job

    inner.router.lifespan_context = lifespan
    return BearerAuthMiddleware(inner, settings)
