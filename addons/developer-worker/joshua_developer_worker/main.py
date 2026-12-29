"""The flow of one worker, from the brief to the report.

1. Get the brief from the manager.
2. Configure git, clone the repository (or continue in a kept checkout), and
   check out the branch.
3. Read ``CLAUDE.md`` of the checkout as text, if there is one.
4. Tell the manager the session runs, and run the session until it ends or
   its clock runs out. The clock has the persona timeout minus
   ``DEADLINE_MARGIN_S`` of work. It pauses while ``ask`` waits for an
   answer, for up to ``ask_wait_s`` seconds in total for the task.
5. Always: push the branch when the model made commits, and send the report.
   When the push fails, store a bundle of the commits on the manager first,
   so that an ``answer`` can resume the task from them.

When ``/work`` already holds a checkout of the repository, from an earlier
worker of the task, the worker continues in it instead of cloning: the
commits that the earlier worker made and did not push stay, and the push
sends them (``git.resume_checkout``).

A resumed task whose brief has ``bundle`` restores the commits of the bundle
on the branch after the checkout, unless a kept checkout already has commits
that the remote does not have. With ``push_only``, the session of the
earlier worker was complete: the worker pushes the commits and reports, with
no session.

When the manager says that the task ended, as it does after a ``stop_task``,
the worker stops: the session ends, no branch is pushed, and no report is
sent.

Every call to the manager is tried again for ``MANAGER_GRACE_S`` seconds
(default 600) while the manager does not answer, so the worker keeps its
session and its commits through a manager restart. When the report still
cannot be sent, the worker writes it to its log as the last line
(``unsent report``), and a manager that starts again reads it from there.

The exit code is 0 when the manager accepted the report, or when the task
had already ended. It is 1 only when the report could not be sent.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from joshua_developer_worker import git, log, prompt, session
from joshua_developer_worker.clock import Clock
from joshua_developer_worker.manager_client import (
    DEFAULT_GRACE_S,
    ManagerClient,
    ManagerError,
    Report,
    TaskEnded,
)

logger = log.get_logger("joshua_developer_worker.main")

WORKDIR = Path("/work")
CHECKOUT = "repo"
# The reference repositories of the task: <workdir>/refs/<host>/<owner>/<name>.
REFS = "refs"
DEFAULT_TIMEOUT_S = 2400
DEFAULT_MAX_TURNS = 80
# The session stops this long before the persona timeout, so the push and the
# report fit before the manager kills the container.
DEADLINE_MARGIN_S = 90
MAX_REPORT_LOG = 64_000
MAX_SUMMARY = 8_000
# The bundle files, in the work directory and outside the checkout.
SAVED_BUNDLE = "saved.bundle"
RESTORED_BUNDLE = "restored.bundle"
SAVED_NOTE = (
    "The commits are saved on the developer manager. "
    "Correct the cause, then call answer to push them."
)
LOST_NOTE = "The commits could not be saved on the developer manager, and are lost."
# The log message that holds a report the manager did not take.
UNSENT_REPORT = "unsent report"
START_PROMPT = "Do the task in your instructions. End with the structured result."


@dataclass(frozen=True)
class WorkerEnv:
    """What the worker takes from its environment."""

    task_id: str
    manager_url: str
    token: str
    proxy_url: str | None
    home: Path
    config_dir: Path
    # A test aid: "1" or "ask" runs the scripted session, not Claude Code.
    fake_session: str | None = None
    # How long a call waits for a manager that does not answer (MANAGER_GRACE_S).
    manager_grace_s: float = DEFAULT_GRACE_S


def read_env(environ: Mapping[str, str]) -> WorkerEnv | None:
    """The worker environment, or None when a required variable is missing."""
    task_id = environ.get("TASK_ID", "")
    manager_url = environ.get("MANAGER_URL", "")
    token = environ.get("TASK_TOKEN", "")
    if not (task_id and manager_url and token):
        return None
    home = Path(environ.get("HOME") or "/work/home")
    return WorkerEnv(
        task_id=task_id,
        manager_url=manager_url,
        token=token,
        proxy_url=environ.get("GIT_PROXY_URL") or None,
        home=home,
        config_dir=Path(environ.get("CLAUDE_CONFIG_DIR") or home / ".claude"),
        fake_session=session.fake_mode(environ),
        manager_grace_s=_grace(environ.get("MANAGER_GRACE_S", "")),
    )


def _grace(raw: str) -> float:
    """``MANAGER_GRACE_S`` as seconds. Empty or not a positive number gives the default."""
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_GRACE_S
    return value if value > 0 else DEFAULT_GRACE_S


@contextlib.contextmanager
def step(name: str, task_id: str) -> Iterator[None]:
    """Log one JSON line for a step: its name, the task id, the duration, and the outcome."""
    started = time.monotonic()
    ok = True
    try:
        yield
    except BaseException:
        ok = False
        raise
    finally:
        logger.info(
            {
                "message": "step",
                "step": name,
                "task_id": task_id,
                "duration_ms": round((time.monotonic() - started) * 1000),
                "ok": ok,
            }
        )


def read_claude_md(dest: Path) -> str | None:
    """``CLAUDE.md`` at the root of the checkout, as text, or None."""
    path = dest / "CLAUDE.md"
    if not path.is_file() or path.is_symlink():
        return None
    with path.open("rb") as handle:
        raw = handle.read(prompt.MAX_CLAUDE_MD * 4 + 4)
    return raw.decode("utf-8", "replace")


async def _send(client: ManagerClient, report: Report) -> int:
    with step("report", client.task_id):
        try:
            await client.report(report)
        except TaskEnded:
            logger.warning(
                {"message": "the task ended before the report", "task_id": client.task_id}
            )
            return 0
        except (ManagerError, httpx.HTTPError) as exc:
            logger.error(
                {
                    "message": "the report could not be sent",
                    "task_id": client.task_id,
                    "error_type": type(exc).__name__,
                }
            )
            # The last line of the log. A manager that starts again after the
            # worker gave up reads the report from here.
            logger.error(
                {
                    "message": UNSENT_REPORT,
                    "task_id": client.task_id,
                    "report": report.model_dump(),
                }
            )
            return 1
    return 0


def _stop_note(reason: str, pushed: bool, branch: str, waited_s: float = 0.0) -> str:
    where = f"The work so far is on branch {branch}." if pushed else "No work was pushed."
    note = f"Stopped: {reason}. {where}"
    if waited_s >= 1:
        note += f" Waited {session.duration(waited_s)} for an answer."
    return note


_ARTIFACT_DIRS = ("__pycache__/", ".pytest_cache/", ".ruff_cache/", ".mypy_cache/", "node_modules/")


def _artifact(path: str) -> bool:
    """True for a build or test artifact, which the report need not name."""
    return path.endswith((".pyc", ".pyo")) or any(part in path for part in _ARTIFACT_DIRS)


def finish(
    dest: Path,
    brief: dict[str, Any],
    clone_head: str,
    result: session.SessionResult,
    asker: session.Asker,
    log_: session.SessionLog,
    created_branch: bool = False,
    push_retry_s: float = 0.0,
) -> Report:
    """Push the model's commits and build the report after the session.

    The worker makes no commit of its own. A file the model left uncommitted
    is named in the report and is not pushed.
    """
    branch = str(brief["branch"])
    structured = result.structured
    if result.timed_out:
        reason = "the time limit ran out"
    elif result.is_error:
        reason = "the session failed"
    elif structured and structured["blocked"]:
        reason = "blocked on a question"
    else:
        reason = "the session ended"

    error = result.error
    pushed = False
    push_failed = False
    new_head: str | None = clone_head
    left: list[str] = []
    try:
        left = [path for path in git.uncommitted(dest) if not _artifact(path)]
        new_head = git.head(dest)
        if new_head and new_head != clone_head:
            with step("push", asker.client.task_id):
                pushed, push_error = git.push(dest, branch, push_retry_s)
            if not pushed:
                push_failed = True
                error = f"the push of {branch} failed: {push_error}"
                log_.add(error)
    except git.GitError as exc:
        push_failed = True
        error = f"the push after the session failed: {exc}"
        log_.add(error)
    moved = bool(new_head) and new_head != clone_head

    open_question: str | None = None
    if result.timed_out:
        status = "timed_out"
        if asker.open_question:
            status = "blocked"
            open_question = asker.open_question
    elif result.is_error:
        status = "failed"
    elif structured and structured["blocked"]:
        status = "blocked"
        open_question = structured["blocked"]
    else:
        status = "success"
    unpushed_status = None
    if push_failed:
        unpushed_status = status if moved else None
        status = "failed"

    body = structured["summary"] if structured else result.text
    if result.timed_out or status == "blocked":
        summary = _stop_note(reason, pushed, branch, asker.waited_s)
        if open_question:
            summary += f" Open question: {open_question}"
        if body:
            summary += f"\n\n{body}"
    else:
        summary = body
    if left:
        shown = ", ".join(left[:20]) + (", ..." if len(left) > 20 else "")
        summary = f"{summary}\n\nLeft uncommitted and not pushed: {shown}."
    files: list[str] = list(structured["files_changed"]) if structured else []
    if not files and moved:
        with contextlib.suppress(git.GitError):
            files = git.changed_files(dest, clone_head)
    tests = structured["tests_run"] if structured else ""
    usage = result.usage or {}
    return Report(
        status=status,
        summary=summary[:MAX_SUMMARY],
        files_changed=files,
        tests_run=[tests] if tests else [],
        open_question=open_question,
        pushed=pushed,
        head=branch if pushed else None,
        clone_head=clone_head,
        created_branch=created_branch,
        commit_hash=new_head if moved else None,
        unpushed_status=unpushed_status,
        error=error,
        input_tokens=usage.get("input_tokens"),
        output_tokens=usage.get("output_tokens"),
        estimated_cost=result.cost_usd,
        log=log_.text()[-MAX_REPORT_LOG:],
    )


async def save_work(
    dest: Path,
    workdir: Path,
    branch: str,
    report: Report,
    client: ManagerClient,
    log_: session.SessionLog,
) -> Report:
    """Store a bundle of the commits that the push did not send. Returns the report.

    A report with ``unpushed_status`` has commits after ``clone_head`` that
    are not on the remote. The manager keeps the bundle, so that an
    ``answer`` resumes the task from these commits. When the bundle cannot be
    made or stored, the report says that the commits are lost.
    """
    if report.unpushed_status is None or not report.clone_head:
        return report
    path = workdir / SAVED_BUNDLE
    try:
        with step("save_bundle", client.task_id):
            git.bundle(dest, report.clone_head, branch, path)
            await client.save_bundle(path.read_bytes())
    except TaskEnded:
        raise
    except (git.GitError, ManagerError, httpx.HTTPError, OSError) as exc:
        detail = git.scrub(f"the bundle was not saved: {type(exc).__name__}: {exc}")[:500]
        log_.add(detail)
        logger.error(
            {
                "message": "the bundle was not saved",
                "task_id": client.task_id,
                "error_type": type(exc).__name__,
            }
        )
        return report.model_copy(
            update={"error": f"{report.error}. {LOST_NOTE}", "log": log_.text()[-MAX_REPORT_LOG:]}
        )
    log_.add("the bundle of the commits that were not pushed is saved")
    return report.model_copy(
        update={
            "bundle_saved": True,
            "error": f"{report.error}. {SAVED_NOTE}",
            "log": log_.text()[-MAX_REPORT_LOG:],
        }
    )


async def restore_work(dest: Path, workdir: Path, branch: str, client: ManagerClient) -> str:
    """Restore the commits of the bundle of an earlier worker. Returns the new head."""
    path = workdir / RESTORED_BUNDLE
    path.write_bytes(await client.bundle())
    return git.restore(dest, path, branch)


def push_saved(
    dest: Path,
    brief: dict[str, Any],
    clone_head: str,
    created_branch: bool,
    log_: session.SessionLog,
    push_retry_s: float = 0.0,
) -> Report:
    """Push the restored commits of a complete session, with no new session.

    The summary, the files, and the tests come from the report of the
    earlier worker (``saved`` in the brief).
    """
    branch = str(brief["branch"])
    saved = brief.get("saved") or {}
    new_head = git.head(dest)
    pushed, push_error = git.push(dest, branch, push_retry_s)
    files = list(saved.get("files_changed") or [])
    if not files:
        with contextlib.suppress(git.GitError):
            files = git.changed_files(dest, clone_head)
    error = None
    if not pushed:
        error = f"the push of {branch} failed: {push_error}"
        log_.add(error)
    else:
        log_.add(f"pushed the saved commits of {branch}")
    return Report(
        status="success" if pushed else "failed",
        summary=str(saved.get("summary") or "")[:MAX_SUMMARY],
        files_changed=files,
        tests_run=list(saved.get("tests_run") or []),
        pushed=pushed,
        head=branch if pushed else None,
        clone_head=clone_head,
        created_branch=created_branch,
        commit_hash=new_head,
        unpushed_status=None if pushed else "success",
        error=error,
        log=log_.text()[-MAX_REPORT_LOG:],
    )


def reference_path(refs_root: Path, repo: str) -> Path:
    """The folder of the reference repository ``repo`` (host/owner/name) under ``refs_root``."""
    parts = [part.replace(":", "_") for part in repo.split("/") if part not in ("", ".", "..")]
    return refs_root.joinpath(*parts)


def clone_references(workdir: Path, brief: dict[str, Any], log_: session.SessionLog) -> list[str]:
    """Clone the reference repositories of the brief, read-only. Returns their paths.

    A kept work directory can hold the clones of an earlier worker. They are
    deleted and cloned again, so each worker reads the current default branch.
    """
    refs = brief.get("refs") or []
    root = workdir / REFS
    if root.exists():
        git.set_read_only(root, False)
        shutil.rmtree(root)
    paths: list[str] = []
    for ref in refs:
        dest = reference_path(root, str(ref["repo"]))
        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            git.clone_reference(str(ref["repo_url"]), dest)
        except git.GitError as exc:
            raise git.GitError(
                f"the reference repository {ref['repo']} was not cloned: {exc}"
            ) from None
        log_.add(f"cloned the reference repository {ref['repo']} read-only")
        paths.append(str(dest))
    return paths


def kept_checkout(dest: Path, repo_url: str, log_: session.SessionLog) -> bool:
    """True when ``dest`` holds a checkout of ``repo_url`` that an earlier worker left.

    A kept ``/work`` holds the checkout of an earlier worker of the task when
    the manager keeps the work directories. A directory that is not a
    checkout of the same repository is deleted, and the worker clones fresh.
    """
    if not dest.exists():
        return False
    if (dest / ".git").is_dir() and git.origin_url(dest) == repo_url:
        return True
    log_.add("the work directory held no checkout of this repository; it is cloned fresh")
    shutil.rmtree(dest)
    return False


async def _work(
    env: WorkerEnv,
    client: ManagerClient,
    brief: dict[str, Any],
    workdir: Path,
    started: float,
    client_factory: Callable[..., Any] | None,
) -> Report:
    task_id = env.task_id
    branch = str(brief["branch"])
    persona = brief.get("persona") or {}
    timeout_s = int(persona.get("timeout_s") or DEFAULT_TIMEOUT_S)
    clock = Clock(timeout_s - DEADLINE_MARGIN_S, start=started)
    ask_wait_s = float(brief.get("ask_wait_s") or session.DEFAULT_ASK_WAIT_S)
    dest = workdir / CHECKOUT
    log_ = session.SessionLog(client)
    kept = False

    person = brief.get("git") or {}
    if not person.get("name") or not person.get("email"):
        return Report(
            status="failed",
            error="the person has no git name or email; set them with set_settings",
        )
    try:
        with step("git_configure", task_id):
            git.configure(
                env.home,
                person["name"],
                person["email"],
                str(brief.get("git_username") or "git"),
                str(brief["git_token"]),
                urlsplit(str(brief["repo_url"])).netloc,
                env.proxy_url,
                brief.get("git_ca_pem") or None,
                [
                    (str(c["username"]), str(c["token"]), str(c["host"]))
                    for c in brief.get("ref_credentials") or []
                ],
            )
        # A rework, or a resumed task, works on a branch that exists. A task
        # with a bundle, or a kept checkout, can resume a branch that was
        # never pushed.
        create = bool(brief.get("bundle")) or (
            brief.get("task_type") != "rework" and not brief.get("resumed")
        )
        kept = kept_checkout(dest, str(brief["repo_url"]), log_)
        if kept:
            with step("resume_checkout", task_id):
                clone_head, created_branch = git.resume_checkout(
                    dest,
                    branch,
                    brief.get("base_branch"),
                    create_if_missing=create or brief.get("task_type") != "rework",
                )
            log_.add(f"continued in the kept checkout of {branch}, from {clone_head[:12]}")
        else:
            with step("clone", task_id):
                git.clone(str(brief["repo_url"]), dest)
            with step("checkout", task_id):
                clone_head, created_branch = git.checkout(
                    dest, branch, brief.get("base_branch"), create_if_missing=create
                )
        if brief.get("bundle") and not (kept and git.has_commits_after(dest, clone_head)):
            with step("restore_bundle", task_id):
                await restore_work(dest, workdir, branch, client)
    except (git.GitError, ManagerError, OSError) as exc:
        error = str(exc)
        if kept:
            error = f"the kept checkout could not continue: {git.scrub(error)}"
        elif brief.get("bundle"):
            error = f"the saved commits were not restored: {git.scrub(error)}"
        return Report(status="failed", error=error, log=log_.text())

    reference_dirs: list[str] = []
    if brief.get("refs") and not brief.get("push_only"):
        try:
            with step("clone_references", task_id):
                reference_dirs = clone_references(workdir, brief, log_)
        except (git.GitError, OSError) as exc:
            return Report(status="failed", error=git.scrub(str(exc))[:2000], log=log_.text())

    if brief.get("bundle") and brief.get("push_only"):
        with step("push_saved", task_id):
            report = push_saved(dest, brief, clone_head, created_branch, log_, env.manager_grace_s)
        return await save_work(dest, workdir, branch, report, client, log_)

    claude_md = read_claude_md(dest)
    with step("running", task_id):
        await client.running()

    env.config_dir.mkdir(parents=True, exist_ok=True)
    asker = session.Asker(client, clock, ask_wait_s)
    options = session.build_options(
        prompt.compose(brief, claude_md, reference_dirs),
        dest,
        persona.get("model"),
        int(persona.get("max_turns") or DEFAULT_MAX_TURNS),
        session.ask_server(asker, session.ReferenceReader(client)),
        effort=persona.get("effort"),
        env=session.cli_env(
            env.manager_url, env.token, env.home, env.config_dir, env.manager_grace_s
        ),
        stderr=lambda line: log_.add(f"cli: {line}"),
        add_dirs=reference_dirs,
    )
    kwargs: dict[str, Any] = {
        "log": log_,
        "asker": asker,
        "fake": env.fake_session,
        "manager": client,
    }
    if client_factory is not None:
        kwargs["client_factory"] = client_factory
    with step("session", task_id):
        result = await session.run(options, START_PROMPT, clock, **kwargs)
    with step("finish", task_id):
        report = finish(
            dest, brief, clone_head, result, asker, log_, created_branch, env.manager_grace_s
        )
    return await save_work(dest, workdir, branch, report, client, log_)


async def run_task(
    environ: Mapping[str, str],
    *,
    workdir: Path = WORKDIR,
    manager: ManagerClient | None = None,
    client_factory: Callable[..., Any] | None = None,
) -> int:
    """Do the task of this worker. Returns the exit code."""
    started = time.monotonic()
    env = read_env(environ)
    if env is None:
        logger.error({"message": "TASK_ID, MANAGER_URL, or TASK_TOKEN is not set"})
        return 1
    git.register_secret(env.token)
    git.register_secret(env.proxy_url)
    client = manager or ManagerClient(
        env.manager_url, env.task_id, env.token, grace_s=env.manager_grace_s
    )
    try:
        with step("brief", env.task_id):
            try:
                brief = await client.brief()
            except TaskEnded:
                logger.warning(
                    {"message": "the task ended before the brief", "task_id": env.task_id}
                )
                return 0
            except ManagerError as exc:
                return await _send(
                    client,
                    Report(status="failed", error=f"the manager refused the brief: {exc.reason}"),
                )
            except httpx.HTTPError as exc:
                logger.error(
                    {
                        "message": "the brief could not be read",
                        "task_id": env.task_id,
                        "error_type": type(exc).__name__,
                    }
                )
                return 1
        git.register_secret(str(brief.get("git_token") or ""))
        try:
            report = await _work(env, client, brief, workdir, started, client_factory)
        except TaskEnded:
            logger.warning(
                {"message": "the task ended while the worker ran", "task_id": env.task_id}
            )
            return 0
        except Exception as exc:  # noqa: BLE001 — every failure becomes a report
            logger.error(
                {
                    "message": "the worker failed",
                    "task_id": env.task_id,
                    "error_type": type(exc).__name__,
                }
            )
            report = Report(
                status="failed",
                error=git.scrub(f"the worker failed: {type(exc).__name__}: {exc}")[:500],
            )
        return await _send(client, report)
    finally:
        await client.aclose()


def main() -> int:
    """Run the worker with the process environment."""
    log.configure()
    return asyncio.run(run_task(os.environ))
