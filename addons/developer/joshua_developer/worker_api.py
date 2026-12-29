"""The worker API: the routes a worker calls on the manager, on port 8001.

Every route but ``GET /healthz`` needs ``Authorization: Bearer <task token>``.
The manager mints one task token for each task when it dispatches the task.
The token names the task, so a worker reaches only its own task. A missing
or wrong token gets 401. A worker may also send ``X-Task-Id``; when it names
another task than the token, the reply is 404. A task that ended gets 409 on
every route, so the token is of no use after the report.

Routes:

- ``GET /worker/brief``: what the worker needs to do the task, with the git
  token, its user name for git, the platform kind, and the CA bundle of
  ``GIT_CA_BUNDLE`` when it is set. 503 when the token variable is not set.
  The first brief call marks the task ``running`` and starts its clock.
- ``POST /worker/running``: the worker starts its session.
- ``POST /worker/report``: the report (``runtime.Report``). The task ends.
- ``POST /worker/ask`` ``{"question"}``: send a question to the person's chat.
  202 ``{"asked": true, "sent": true}``, or ``{"asked": true, "sent": false,
  "reason"}`` when nobody gets it (``no_destination`` or ``send_failed``).
  The question is stored in both cases. A question that was sent pauses the
  task clock (``asked_at``).
- ``POST /worker/ask/stop``: the worker stops waiting for the answer
  (the task used its ``ask_wait_s``). The clock starts again and the question stays
  open. 200 ``{"paused_s"}``.
- ``GET /worker/answer``: wait up to 25 s for the answer. 200 ``{"answer",
  "waited_s"}``, or 204 when no answer came in that time.
- ``GET /worker/reference?uri=<uri>``: the content of one reference of the
  task. 200 ``{"content", "truncated"}``. The URI must be in the reference
  list of the task. Every other URI gets 404.
- ``POST /worker/limits`` ``{"name", "used_pct", "resets_at"}``: one usage
  limits window that the session saw. 200 ``{"recorded": true, "paused":
  <bool>}``; ``paused`` is true when the window paused the run of the task.
  The task that runs is never stopped.
- ``POST /worker/log`` ``{"text"}``: add text to the session log.
- ``PUT /worker/bundle``: store a git bundle of the commits that the push did
  not send, as the raw body. It replaces an earlier bundle of the task. 413
  over ``MAX_BUNDLE``, and 400 when the body is not a git bundle.
- ``GET /worker/bundle``: the bundle of the task, for a resumed worker. 404
  when the task has none.
- ``/worker/claude/{path}``, any method: the Claude forwarder.

A body over 2 MiB on a ``/worker/`` POST route other than the forwarder gets
413, before the manager reads it all.

The Claude forwarder sends a request on to ``https://api.anthropic.com/{path}``
only when ``path`` is in ``CLAUDE_PATHS``. Another path gets 403. The manager
answers ``api/hello`` itself, with no task token: it is the connectivity
probe of the Claude CLI.

The forwarder streams the body in both directions, so a server-sent event stream arrives
at the worker as the API sends it. It replaces ``Authorization`` with the
manager's ``CLAUDE_CODE_OAUTH_TOKEN``, drops ``x-api-key``, sets ``Host`` for
the API, and passes the other headers on. The worker sets:

    ANTHROPIC_BASE_URL=http://<MANAGER_HOST>:8001/worker/claude
    CLAUDE_CODE_OAUTH_TOKEN=<TASK_TOKEN>

The Claude CLI then sends its task token as a Claude token. It is a fake
Claude token: the real token stays in the manager.

The forwarder also counts the tokens of each ``v1/messages`` answer as it
passes, for the task of the worker (see ``usage``). The counting never
changes the bytes that reach the worker: the counter reads a decoded copy of
an answer that the API compressed.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
from pydantic import ValidationError
from starlette.applications import Starlette
from starlette.background import BackgroundTask
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from joshua_developer import platforms, references, usage
from joshua_developer.log import get_logger
from joshua_developer.manager import BUNDLE_SIGNATURES, MAX_BUNDLE, MAX_QUESTION, Manager
from joshua_developer.platforms import PlatformConfigError
from joshua_developer.runs import Window
from joshua_developer.runtime import Report
from joshua_developer.store import TERMINAL_STATUSES

logger = get_logger("joshua_developer.worker_api")

CLAUDE_API = "https://api.anthropic.com"
ANSWER_POLL_S = 25.0
MAX_LOG_CALL = 256 * 1024
MAX_BODY = 2 * 1024 * 1024
_BEARER = "Bearer "

# What the label of a reference calls the page of each scheme.
REFERENCE_KINDS = {"wiki": "wiki page", "document": "document", "repo": "file"}

# The API paths that the Claude CLI calls. The forwarder refuses every other
# path. Confirm this list against the gateway log on the next live run.
CLAUDE_PATHS = frozenset({"v1/messages", "v1/messages/count_tokens", "v1/models"})
# v1/models/<model id>: one more path segment, with no dot segment.
_MODEL_PATH = re.compile(r"v1/models/[A-Za-z0-9_-][A-Za-z0-9._-]*")
# The connectivity probe of the Claude CLI. The manager answers it.
CLAUDE_PROBE = "api/hello"


def claude_path_allowed(path: str) -> bool:
    """True when the forwarder sends ``path`` on to the Claude API."""
    return path in CLAUDE_PATHS or (_MODEL_PATH.fullmatch(path) is not None and ".." not in path)


# Headers that never go on to the Claude API. Authorization comes back with
# the manager's token. Host comes from the upstream URL.
_DROP_REQUEST = frozenset(
    {
        "authorization",
        "x-api-key",
        "x-task-id",
        "host",
        "connection",
        "keep-alive",
        "proxy-authorization",
        "proxy-connection",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
    }
)
_DROP_RESPONSE = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
    }
)


def _error(status: int, reason: str) -> JSONResponse:
    return JSONResponse({"error": reason}, status_code=status)


def repo_url(repo: str) -> str:
    """The https clone URL of a ``host/owner/name`` repository."""
    return f"https://{repo}.git"


def reference_label(uri: str) -> str:
    """The short name of a reference URI, for the brief.

    The label says what the reference is and names its file, such as ``wiki
    page panel-layout.md``. A ``repo:`` reference names its repository too.
    """
    scheme, _, rest = uri.partition(":")
    kind = REFERENCE_KINDS.get(scheme, "reference")
    if scheme == "repo":
        repo, colon, path = rest.rpartition(":")
        if colon and path.strip():
            return f"{kind} {path.strip()} of {repo}"
    name = rest.rsplit("/", 1)[-1].strip()
    return f"{kind} {name}" if name else kind


def read_ca_bundle(path: str) -> str | None:
    """The text of the CA bundle at ``path``, or None when ``path`` is empty or unreadable."""
    if not path:
        return None
    try:
        return Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        logger.warning(
            {"message": "GIT_CA_BUNDLE could not be read", "error_type": type(exc).__name__}
        )
        return None


def build_brief(manager: Manager, task: dict[str, Any]) -> dict[str, Any]:
    """The brief of a task (the full row) for its worker.

    It holds the git token of the task's host, and the token of the host of
    each reference repository. It names each reference of the task in
    ``references``, and holds no content of a reference: the worker reads one
    page with ``GET /worker/reference``. The brief goes only to the
    worker that holds the task token, over the internal network. Raises
    PlatformConfigError when the token is gone.
    """
    resolved = platforms.resolve(manager.config, task["person"], task["repo"])
    refs: list[dict[str, str]] = []
    # One credential for each host of a reference repository that is not the
    # host of the task repository.
    credentials: dict[str, dict[str, str]] = {}
    for ref in task.get("refs") or []:
        ref_resolved = platforms.resolve(manager.config, task["person"], ref)
        refs.append({"repo": ref, "repo_url": repo_url(ref)})
        if ref_resolved.host != resolved.host and ref_resolved.host not in credentials:
            credentials[ref_resolved.host] = {
                "host": ref_resolved.host,
                "username": ref_resolved.credential_username,
                "token": ref_resolved.token,
            }
    persona_name = task["persona"]
    persona = manager.config.personas.get(persona_name)
    if persona is None:
        persona_name = manager.config.default_persona
        persona = manager.config.personas[persona_name]
    person = manager.effective_settings(task["person"])
    history = task.get("history") or []
    previous = history[-1] if history else {}
    push_only = bool(history) and manager.push_only(task)
    return {
        "task_id": task["task_id"],
        "task_type": task["task_type"],
        "repo": task["repo"],
        "repo_url": repo_url(task["repo"]),
        "branch": task["branch_name"],
        "base_branch": task["base_branch"],
        "persona": {"name": persona_name, **persona.model_dump(exclude={"ask_wait_s"})},
        "git": {"name": person["git_name"], "email": person["git_email"]},
        "git_token": resolved.token,
        "git_username": resolved.credential_username,
        "platform_kind": resolved.kind,
        "brief": task["brief"],
        # The reference repositories: cloned read-only, never pushed.
        "refs": refs,
        # The pages of the task. The worker reads one with
        # GET /worker/reference, so the brief holds no content of a page.
        "references": [
            {"uri": uri, "label": reference_label(uri)} for uri in task.get("references") or []
        ],
        # The git credentials of the hosts of refs, beside git_token.
        "ref_credentials": list(credentials.values()),
        "feedback": task["instructions"],
        "answer": task["answer"],
        # The total time the worker waits for answers, over all its questions.
        "ask_wait_s": manager.config.ask_wait_of(persona_name),
        # The CA bundle of the git host, for git in the worker. None when
        # GIT_CA_BUNDLE is not set.
        "git_ca_pem": read_ca_bundle(manager.settings.git_ca_bundle),
        # A resumed task: an earlier worker pushed the branch and stopped.
        "resumed": bool(history),
        # Where the earlier worker stopped, for a resumed task.
        "note": previous.get("summary") or None,
        # A resumed task restores the commits that an earlier worker saved.
        "bundle": bool(history) and manager.has_bundle(task["task_id"]),
        # The earlier session was complete: push the saved commits, with no session.
        "push_only": push_only,
        # The report fields of that session, for the report of the task.
        "saved": (
            {
                "summary": previous.get("summary") or "",
                "files_changed": previous.get("files_changed") or [],
                "tests_run": previous.get("tests_run") or [],
            }
            if push_only
            else None
        ),
    }


def build_worker_app(
    manager: Manager,
    *,
    claude_client: httpx.AsyncClient | None = None,
    claude_base: str = CLAUDE_API,
    poll_s: float = ANSWER_POLL_S,
) -> Starlette:
    """Build the worker API over ``manager``.

    ``claude_client`` is the HTTP client of the forwarder. Without one, the
    app makes one on first use and closes it at shutdown.
    """
    holder: dict[str, httpx.AsyncClient] = {}
    if claude_client is not None:
        holder["client"] = claude_client

    def client() -> httpx.AsyncClient:
        if "client" not in holder:
            holder["client"] = httpx.AsyncClient(
                timeout=httpx.Timeout(connect=10.0, read=600.0, write=60.0, pool=10.0)
            )
        return holder["client"]

    def authorize(request: Request) -> tuple[str, dict[str, Any]] | Response:
        raw = request.headers.get("authorization", "")
        token = raw[len(_BEARER) :] if raw.startswith(_BEARER) else ""
        task_id = manager.store.find_task_by_worker_token(token)
        if task_id is None:
            logger.warning(
                {
                    "message": "worker request refused: missing or wrong token",
                    "path": request.url.path,
                }
            )
            return _error(401, "unauthorized")
        named = request.headers.get("x-task-id")
        if named is not None and named != task_id:
            logger.warning({"message": "worker token used for another task", "task_id": task_id})
            return _error(404, "not_found")
        task = manager.store.get_task_full(task_id)
        assert task is not None
        if task["status"] in TERMINAL_STATUSES:
            return _error(409, "task_ended")
        return task_id, task

    async def read_body(request: Request) -> bytes | Response:
        """The body, or 413 when it is over ``MAX_BODY``. The size is checked as it arrives."""
        length = request.headers.get("content-length")
        if length is not None and (not length.isdigit() or int(length) > MAX_BODY):
            logger.warning({"message": "worker body too large", "path": request.url.path})
            return _error(413, "body_too_large")
        chunks: list[bytes] = []
        size = 0
        async for chunk in request.stream():
            size += len(chunk)
            if size > MAX_BODY:
                logger.warning({"message": "worker body too large", "path": request.url.path})
                return _error(413, "body_too_large")
            chunks.append(chunk)
        return b"".join(chunks)

    async def json_body(request: Request) -> dict[str, Any] | Response | None:
        """The JSON object of the body, 413 when it is too large, or None."""
        raw = await read_body(request)
        if isinstance(raw, Response):
            return raw
        try:
            data = json.loads(raw)
        except ValueError:
            return None
        return data if isinstance(data, dict) else None

    async def brief(request: Request) -> Response:
        found = authorize(request)
        if isinstance(found, Response):
            return found
        task_id, task = found
        try:
            body = build_brief(manager, task)
        except PlatformConfigError as exc:
            logger.warning(
                {"message": "brief refused: no git token", "task_id": task_id, "reason": exc.reason}
            )
            return _error(503, exc.reason)
        manager.mark_running(task_id)
        logger.debug({"message": "brief served", "task_id": task_id})
        return JSONResponse(body)

    async def running(request: Request) -> Response:
        found = authorize(request)
        if isinstance(found, Response):
            return found
        task_id, _ = found
        if isinstance(body := await read_body(request), Response):
            return body
        manager.mark_running(task_id)
        return JSONResponse({"status": "running"})

    async def report(request: Request) -> Response:
        found = authorize(request)
        if isinstance(found, Response):
            return found
        task_id, _ = found
        data = await json_body(request)
        if isinstance(data, Response):
            return data
        if data is None:
            return _error(400, "bad_request")
        try:
            parsed = Report.model_validate(data)
        except ValidationError as exc:
            return JSONResponse(
                {"error": "bad_request", "detail": [e["loc"] for e in exc.errors()]},
                status_code=400,
            )
        await manager.record_report(task_id, parsed)
        return JSONResponse({"recorded": True})

    async def ask(request: Request) -> Response:
        found = authorize(request)
        if isinstance(found, Response):
            return found
        task_id, _ = found
        data = await json_body(request)
        if isinstance(data, Response):
            return data
        question = data.get("question") if data else None
        if not isinstance(question, str) or not question.strip():
            return _error(400, "bad_request")
        if len(question) > MAX_QUESTION:
            return _error(400, "question_too_long")
        sent, reason = await manager.ask(task_id, question.strip())
        body: dict[str, Any] = {"asked": True, "sent": sent}
        if not sent:
            body["reason"] = reason
        return JSONResponse(body, status_code=202)

    async def answer(request: Request) -> Response:
        found = authorize(request)
        if isinstance(found, Response):
            return found
        task_id, task = found
        if not task["answer"]:
            event = manager.answer_event(task_id)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(event.wait(), poll_s)
            task = manager.store.get_task_full(task_id) or task
            if task["status"] in TERMINAL_STATUSES:
                return _error(409, "task_ended")
        if task["answer"]:
            return JSONResponse({"answer": task["answer"], "waited_s": task["last_wait_s"] or 0})
        return Response(status_code=204)

    async def stop_ask(request: Request) -> Response:
        found = authorize(request)
        if isinstance(found, Response):
            return found
        task_id, _ = found
        if isinstance(body := await read_body(request), Response):
            return body
        return JSONResponse({"paused_s": manager.stop_wait(task_id)})

    async def reference(request: Request) -> Response:
        found = authorize(request)
        if isinstance(found, Response):
            return found
        task_id, task = found
        uri = (request.query_params.get("uri") or "").strip()
        if uri not in (task.get("references") or []):
            # The reference list of the task is the whole allowlist: a URI
            # outside it is not found, as the task of another person is.
            logger.warning(
                {"message": "reference refused: the task does not name it", "task_id": task_id}
            )
            return _error(404, "not_found")
        text = await manager.references.read(task_id, task["person"], uri)
        return JSONResponse({"content": text, "truncated": references.was_cut(text)})

    async def limits(request: Request) -> Response:
        found = authorize(request)
        if isinstance(found, Response):
            return found
        task_id, _ = found
        data = await json_body(request)
        if isinstance(data, Response):
            return data
        if data is None:
            return _error(400, "bad_request")
        try:
            window = Window.model_validate(data)
        except ValidationError:
            return _error(400, "bad_request")
        paused = await manager.record_rate_limit(task_id, window)
        return JSONResponse({"recorded": True, "paused": paused})

    async def log(request: Request) -> Response:
        found = authorize(request)
        if isinstance(found, Response):
            return found
        task_id, _ = found
        data = await json_body(request)
        if isinstance(data, Response):
            return data
        text = data.get("text") if data else None
        if not isinstance(text, str):
            return _error(400, "bad_request")
        if len(text) > MAX_LOG_CALL:
            return _error(400, "text_too_long")
        return JSONResponse({"appended": manager.append_log(task_id, text)})

    async def save_bundle(request: Request) -> Response:
        found = authorize(request)
        if isinstance(found, Response):
            return found
        task_id, _ = found
        length = request.headers.get("content-length")
        if length is not None and (not length.isdigit() or int(length) > MAX_BUNDLE):
            logger.warning({"message": "bundle too large", "task_id": task_id})
            return _error(413, "body_too_large")
        target = manager.bundle_path(task_id)
        target.parent.mkdir(parents=True, exist_ok=True)
        partial = target.with_name(f"{target.name}.part")
        size = 0
        head = b""
        try:
            with partial.open("wb") as handle:
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > MAX_BUNDLE:
                        logger.warning({"message": "bundle too large", "task_id": task_id})
                        return _error(413, "body_too_large")
                    if len(head) < 16:
                        head += chunk[: 16 - len(head)]
                    handle.write(chunk)
            if not head.startswith(BUNDLE_SIGNATURES):
                return _error(400, "not_a_bundle")
            partial.replace(target)
        finally:
            partial.unlink(missing_ok=True)
        logger.info({"message": "bundle saved", "task_id": task_id, "bytes": size})
        return JSONResponse({"saved": True, "bytes": size})

    async def get_bundle(request: Request) -> Response:
        found = authorize(request)
        if isinstance(found, Response):
            return found
        task_id, _ = found
        path = manager.bundle_path(task_id)
        if not path.is_file():
            return _error(404, "no_bundle")
        return FileResponse(path, media_type="application/octet-stream")

    async def claude(request: Request) -> Response:
        path = request.path_params["path"]
        if path == CLAUDE_PROBE and request.method in ("GET", "HEAD"):
            return JSONResponse({})
        found = authorize(request)
        if isinstance(found, Response):
            return found
        task_id, _ = found
        if not claude_path_allowed(path):
            logger.warning(
                {
                    "message": "forwarder refused a path",
                    "task_id": task_id,
                    "method": request.method,
                    "api_path": path[:200],
                }
            )
            return _error(403, "path_not_allowed")
        token = manager.settings.claude_token
        if not token:
            return _error(503, "claude_token_not_configured")
        url = httpx.URL(f"{claude_base.rstrip('/')}/{path}")
        if request.url.query:
            url = url.copy_with(query=request.url.query.encode())
        headers = [
            (key, value)
            for key, value in request.headers.items()
            if key.lower() not in _DROP_REQUEST
        ]
        headers.append(("authorization", f"Bearer {token}"))
        has_body = "content-length" in request.headers or "transfer-encoding" in request.headers
        upstream_request = client().build_request(
            request.method,
            url,
            headers=headers,
            content=request.stream() if has_body else None,
        )
        try:
            upstream = await client().send(upstream_request, stream=True)
        except httpx.HTTPError as exc:
            logger.warning(
                {
                    "message": "the Claude API did not answer",
                    "task_id": task_id,
                    "error_type": type(exc).__name__,
                }
            )
            return _error(502, "claude_unreachable")
        response_headers = {
            key: value
            for key, value in upstream.headers.items()
            if key.lower() not in _DROP_RESPONSE
        }
        body = upstream.aiter_raw()
        counter = usage.counter_for(
            path, upstream.status_code, upstream.headers.get("content-type", "")
        )
        if counter is not None:
            # The worker reads the raw bytes, which fit the content-encoding
            # and the content-length of the API. The counter reads a decoded
            # copy of the same bytes.
            counted = usage.DecodedCounter(
                counter, upstream.headers.get("content-encoding", ""), task_id
            )
            body = usage.counted_stream(body, counted, manager.usage, task_id)
        return StreamingResponse(
            body,
            status_code=upstream.status_code,
            headers=response_headers,
            background=BackgroundTask(upstream.aclose),
        )

    async def healthz(request: Request) -> Response:
        return JSONResponse({"ok": True})

    @contextlib.asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[None]:
        yield
        made = holder.get("client")
        if made is not None and claude_client is None:
            await made.aclose()

    methods = ["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"]
    return Starlette(
        routes=[
            Route("/healthz", healthz, methods=["GET"]),
            Route("/worker/brief", brief, methods=["GET"]),
            Route("/worker/running", running, methods=["POST"]),
            Route("/worker/report", report, methods=["POST"]),
            Route("/worker/ask", ask, methods=["POST"]),
            Route("/worker/ask/stop", stop_ask, methods=["POST"]),
            Route("/worker/answer", answer, methods=["GET"]),
            Route("/worker/reference", reference, methods=["GET"]),
            Route("/worker/limits", limits, methods=["POST"]),
            Route("/worker/log", log, methods=["POST"]),
            Route("/worker/bundle", save_bundle, methods=["PUT"]),
            Route("/worker/bundle", get_bundle, methods=["GET"]),
            Route("/worker/claude/{path:path}", claude, methods=methods),
        ],
        lifespan=lifespan,
    )
