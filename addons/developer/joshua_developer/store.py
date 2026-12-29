"""The task store: SQLite at ``<DEVELOPER_DATA_DIR>/developer.db``.

Three tables, created on first open. A column added after the first release
is added to an old database when it opens. ``tasks`` holds one row for each
``develop`` or ``rework`` call; ``history`` holds the reports of the
earlier workers of a resumed task. ``settings`` holds the values a person changed
from chat. ``runs`` holds the auto-runs (see ``runs``). One connection serves
the process, behind a lock, so a call from any thread is safe.
"""

from __future__ import annotations

import hmac
import json
import sqlite3
import threading
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

TASK_TYPES = ("develop", "rework")
STATUSES = ("dispatched", "running", "success", "failed", "blocked", "timed_out", "cancelled")
ACTIVE_STATUSES = ("dispatched", "running")
TERMINAL_STATUSES = ("success", "failed", "blocked", "timed_out", "cancelled")
RUN_STATUSES = ("active", "paused", "stopped", "done")
# A run in one of these still has work to do, or waits for a person.
OPEN_RUN_STATUSES = ("active", "paused")

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    task_id TEXT PRIMARY KEY,
    person TEXT NOT NULL,
    task_type TEXT NOT NULL,
    repo TEXT NOT NULL,
    scope TEXT NOT NULL,
    branch_name TEXT,
    base_branch TEXT,
    persona TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'dispatched',
    brief TEXT NOT NULL DEFAULT '',
    instructions TEXT,
    pr_url TEXT,
    pr_number INTEGER,
    commit_hash TEXT,
    summary TEXT,
    report TEXT,
    error TEXT,
    cancel_reason TEXT,
    open_question TEXT,
    answer TEXT,
    input_tokens INTEGER,
    output_tokens INTEGER,
    estimated_cost REAL,
    notify TEXT,
    created_at TEXT NOT NULL,
    started_at TEXT,
    completed_at TEXT,
    worker_token TEXT,
    session_log TEXT,
    scan TEXT,
    findings TEXT,
    diff_summary TEXT,
    history TEXT,
    asked_at TEXT,
    paused_s INTEGER NOT NULL DEFAULT 0,
    last_wait_s INTEGER,
    refs TEXT,
    "references" TEXT
);
CREATE INDEX IF NOT EXISTS idx_tasks_person_created ON tasks(person, created_at);
CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);

CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    person TEXT NOT NULL,
    repo TEXT NOT NULL,
    project TEXT NOT NULL,
    project_name TEXT,
    branch TEXT NOT NULL,
    workspace TEXT,
    persona TEXT,
    notify TEXT,
    status TEXT NOT NULL DEFAULT 'active',
    current_task_number INTEGER,
    current_task_id TEXT,
    retried INTEGER NOT NULL DEFAULT 0,
    limits_window TEXT,
    limits_reset_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_runs_person_status ON runs(person, status);

CREATE TABLE IF NOT EXISTS settings (
    person TEXT PRIMARY KEY,
    git_name TEXT,
    git_email TEXT,
    default_persona TEXT,
    notify TEXT,
    updated_at TEXT NOT NULL
);
"""

# The columns task_status and list_tasks return. The brief, the feedback, the
# report, and the answer stay out, to keep a status small.
STATUS_COLUMNS = (
    "task_id",
    "person",
    "task_type",
    "repo",
    "scope",
    "branch_name",
    "base_branch",
    "refs",
    "references",
    "persona",
    "status",
    "pr_url",
    "pr_number",
    "commit_hash",
    "summary",
    "error",
    "cancel_reason",
    "open_question",
    "input_tokens",
    "output_tokens",
    "estimated_cost",
    "notify",
    "scan",
    "findings",
    "diff_summary",
    "created_at",
    "started_at",
    "completed_at",
    "asked_at",
    "paused_s",
    "resumes",
)

# The columns the jobs route reads. The brief, the feedback, the report, the
# session log, the error, and the summary stay out of a job.
JOB_COLUMNS = (
    "task_id",
    "person",
    "task_type",
    "repo",
    "branch_name",
    "status",
    "started_at",
    "notify",
    "workspace",
    "cancel_reason",
    "open_question",
    "asked_at",
    "input_tokens",
    "output_tokens",
    "estimated_cost",
)

# The fields update_task may change.
ALLOWED_UPDATE_FIELDS = frozenset(
    {
        "status",
        "branch_name",
        "base_branch",
        "persona",
        "pr_url",
        "pr_number",
        "commit_hash",
        "summary",
        "report",
        "error",
        "cancel_reason",
        "open_question",
        "answer",
        "input_tokens",
        "output_tokens",
        "estimated_cost",
        "started_at",
        "completed_at",
        "scan",
        "findings",
        "diff_summary",
        "worker_token",
        "history",
        "references",
        "asked_at",
        "paused_s",
        "last_wait_s",
        "resumes",
    }
)

SETTINGS_FIELDS = ("git_name", "git_email", "default_persona", "notify")

# Columns an older database does not have: name to type.
ADDED_COLUMNS = {
    "worker_token": "TEXT",
    "session_log": "TEXT",
    "scan": "TEXT",
    "findings": "TEXT",
    "diff_summary": "TEXT",
    "history": "TEXT",
    "refs": "TEXT",
    "references": "TEXT",
    "asked_at": "TEXT",
    "paused_s": "INTEGER NOT NULL DEFAULT 0",
    "last_wait_s": "INTEGER",
    "workspace": "TEXT",
    "run_id": "TEXT",
    "tasks_task_id": "TEXT",
    "tasks_task_number": "INTEGER",
    "resumes": "INTEGER NOT NULL DEFAULT 0",
    "cancel_reason": "TEXT",
}

# Columns of ``runs`` that an older database does not have: name to type.
ADDED_RUN_COLUMNS = {
    # The window that paused the run for the limits, and the time it resets.
    # A run that waits for a person has none.
    "limits_window": "TEXT",
    "limits_reset_at": "TEXT",
}

# The fields update_run may change.
ALLOWED_RUN_FIELDS = frozenset(
    {
        "project_name",
        "branch",
        "status",
        "current_task_number",
        "current_task_id",
        "retried",
        "limits_window",
        "limits_reset_at",
    }
)

# The columns that hold JSON.
JSON_COLUMNS = ("report", "findings", "history", "refs", "references")

# The session log stops at this size. More text is dropped.
MAX_SESSION_LOG_BYTES = 1024 * 1024


def utcnow() -> datetime:
    return datetime.now(UTC)


def now_iso() -> str:
    return utcnow().isoformat()


def parse_time(value: str | None) -> datetime | None:
    """A stored timestamp as a datetime, or None."""
    return datetime.fromisoformat(value) if value else None


def build_update_sql(task_id: str, fields: dict[str, Any]) -> tuple[str, list[Any]]:
    """Build a parameterized UPDATE from ``fields``.

    Each column name is quoted, because ``references`` is an SQL keyword.
    Raises ValueError for an unknown field, a bad status, or no fields.
    """
    unknown = set(fields) - ALLOWED_UPDATE_FIELDS
    if unknown:
        raise ValueError(f"unknown update fields: {sorted(unknown)}")
    if not fields:
        raise ValueError("no fields to update")
    if "status" in fields and fields["status"] not in STATUSES:
        raise ValueError(f"unknown status: {fields['status']!r}")
    clauses: list[str] = []
    params: list[Any] = []
    for key, value in fields.items():
        clauses.append(f'"{key}" = ?')
        if key in JSON_COLUMNS and value is not None and not isinstance(value, str):
            value = json.dumps(value)
        params.append(value)
    params.append(task_id)
    return f"UPDATE tasks SET {', '.join(clauses)} WHERE task_id = ?", params


def _columns(names: Iterable[str]) -> str:
    """``names`` for a SELECT, each one quoted: ``references`` is an SQL keyword."""
    return ", ".join(f'"{name}"' for name in names)


def _row(row: sqlite3.Row | None, columns: Iterable[str] | None = None) -> dict[str, Any] | None:
    if row is None:
        return None
    data = dict(row)
    if columns is not None:
        data = {key: data[key] for key in columns}
    for key in JSON_COLUMNS:
        if data.get(key):
            data[key] = json.loads(data[key])
    if "asked_at" in data:
        # The time the open question started to wait, while the clock is paused.
        data["waiting_since"] = data["asked_at"]
    return data


def _run_row(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    data = dict(row)
    data["retried"] = bool(data["retried"])
    return data


class TaskStore:
    """The SQLite store for tasks and person settings."""

    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.executescript(SCHEMA)
            have = {row[1] for row in self._conn.execute("PRAGMA table_info(tasks)")}
            for name, kind in ADDED_COLUMNS.items():
                if name not in have:
                    self._conn.execute(f'ALTER TABLE tasks ADD COLUMN "{name}" {kind}')
            have_runs = {row[1] for row in self._conn.execute("PRAGMA table_info(runs)")}
            for name, kind in ADDED_RUN_COLUMNS.items():
                if name not in have_runs:
                    self._conn.execute(f'ALTER TABLE runs ADD COLUMN "{name}" {kind}')

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _execute(self, sql: str, params: Iterable[Any] = ()) -> sqlite3.Cursor:
        with self._lock:
            return self._conn.execute(sql, tuple(params))

    # --- tasks -------------------------------------------------------------

    def create_task(
        self,
        *,
        task_id: str,
        person: str,
        task_type: str,
        repo: str,
        scope: str,
        persona: str,
        brief: str = "",
        instructions: str | None = None,
        branch_name: str | None = None,
        base_branch: str | None = None,
        pr_number: int | None = None,
        pr_url: str | None = None,
        notify: str | None = None,
        worker_token: str | None = None,
        refs: list[str] | None = None,
        references: list[str] | None = None,
        workspace: str | None = None,
        run_id: str | None = None,
        tasks_task_id: str | None = None,
        tasks_task_number: int | None = None,
    ) -> None:
        if task_type not in TASK_TYPES:
            raise ValueError(f"unknown task type: {task_type!r}")
        self._execute(
            """
            INSERT INTO tasks (
                task_id, person, task_type, repo, scope, persona, status, brief,
                instructions, branch_name, base_branch, pr_number, pr_url, notify, created_at,
                worker_token, refs, "references", workspace, run_id, tasks_task_id,
                tasks_task_number
            ) VALUES (
                ?, ?, ?, ?, ?, ?, 'dispatched', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
            )
            """,
            (
                task_id,
                person,
                task_type,
                repo,
                scope,
                persona,
                brief,
                instructions,
                branch_name,
                base_branch,
                pr_number,
                pr_url,
                notify,
                now_iso(),
                worker_token,
                json.dumps(refs) if refs else None,
                json.dumps(references) if references else None,
                workspace,
                run_id,
                tasks_task_id,
                tasks_task_number,
            ),
        )

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        """The status fields of one task."""
        cursor = self._execute(
            f"SELECT {_columns(STATUS_COLUMNS)} FROM tasks WHERE task_id = ?", (task_id,)
        )
        return _row(cursor.fetchone())

    def get_task_full(self, task_id: str) -> dict[str, Any] | None:
        """Every field of one task, with the report parsed."""
        cursor = self._execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,))
        return _row(cursor.fetchone())

    def update_task(self, task_id: str, **fields: Any) -> None:
        sql, params = build_update_sql(task_id, fields)
        self._execute(sql, params)

    def list_tasks(self, person: str | None, limit: int = 10) -> list[dict[str, Any]]:
        """The newest tasks first. ``person`` None lists the tasks of every person."""
        columns = _columns(STATUS_COLUMNS)
        if person is None:
            cursor = self._execute(
                f"SELECT {columns} FROM tasks ORDER BY created_at DESC, rowid DESC LIMIT ?",
                (limit,),
            )
        else:
            cursor = self._execute(
                f"SELECT {columns} FROM tasks WHERE person = ? "
                "ORDER BY created_at DESC, rowid DESC LIMIT ?",
                (person, limit),
            )
        return [row for row in (_row(r) for r in cursor.fetchall()) if row is not None]

    def list_active_tasks(self) -> list[dict[str, Any]]:
        """The tasks in ``dispatched`` or ``running``, oldest first."""
        cursor = self._execute(
            f"SELECT {_columns(STATUS_COLUMNS)} FROM tasks "
            "WHERE status IN ('dispatched', 'running') ORDER BY created_at, rowid"
        )
        return [row for row in (_row(r) for r in cursor.fetchall()) if row is not None]

    def list_jobs(
        self, person: str | None, statuses: Iterable[str], limit: int
    ) -> list[dict[str, Any]]:
        """The ``JOB_COLUMNS`` of the tasks in ``statuses``, the newest first.

        ``person`` None lists the tasks of every person. An empty ``statuses``
        matches no task.
        """
        names = list(statuses)
        if not names:
            return []
        clauses = [f"status IN ({', '.join('?' for _ in names)})"]
        params: list[Any] = [*names]
        if person is not None:
            clauses.append("person = ?")
            params.append(person)
        cursor = self._execute(
            f"SELECT {', '.join(JOB_COLUMNS)} FROM tasks WHERE {' AND '.join(clauses)} "
            "ORDER BY created_at DESC, rowid DESC LIMIT ?",
            (*params, limit),
        )
        return [dict(row) for row in cursor.fetchall()]

    def find_kept_tasks(self, person: str, repo: str, branch: str, exclude: str) -> list[str]:
        """The ended tasks of ``person`` on ``repo`` and ``branch`` that did not end
        ``success``, newest first."""
        cursor = self._execute(
            "SELECT task_id FROM tasks WHERE person = ? AND repo = ? AND branch_name = ? "
            "AND task_id != ? AND status IN ('failed', 'blocked', 'timed_out', 'cancelled') "
            "ORDER BY completed_at DESC, rowid DESC",
            (person, repo, branch, exclude),
        )
        return [str(row[0]) for row in cursor.fetchall()]

    def count_active_tasks(self) -> int:
        """The number of tasks in ``dispatched`` or ``running``."""
        cursor = self._execute(
            "SELECT COUNT(*) FROM tasks WHERE status IN ('dispatched', 'running')"
        )
        return int(cursor.fetchone()[0])

    def fail_active_tasks(self, error: str) -> list[dict[str, Any]]:
        """Mark every active task ``failed`` with ``error``. Returns the tasks it changed."""
        active = self.list_active_tasks()
        stamp = now_iso()
        for task in active:
            self.update_task(
                task["task_id"], status="failed", error=error, completed_at=stamp, asked_at=None
            )
        return active

    def end_wait(self, task_id: str, now: datetime) -> int | None:
        """Close the open wait of a task: add its seconds to ``paused_s``.

        Returns the seconds of the wait, or None when no wait was open.
        """
        with self._lock:
            row = self._conn.execute(
                "SELECT asked_at FROM tasks WHERE task_id = ?", (task_id,)
            ).fetchone()
            asked = parse_time(row[0]) if row is not None else None
            if asked is None:
                return None
            waited = max(0, round((now - asked).total_seconds()))
            self._conn.execute(
                "UPDATE tasks SET paused_s = paused_s + ?, asked_at = NULL, last_wait_s = ? "
                "WHERE task_id = ?",
                (waited, waited, task_id),
            )
        return waited

    # --- runs --------------------------------------------------------------

    def create_run(
        self,
        *,
        run_id: str,
        person: str,
        repo: str,
        project: str,
        branch: str,
        project_name: str | None = None,
        workspace: str | None = None,
        persona: str | None = None,
        notify: str | None = None,
    ) -> None:
        stamp = now_iso()
        self._execute(
            """
            INSERT INTO runs (
                run_id, person, repo, project, project_name, branch, workspace, persona,
                notify, status, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?)
            """,
            (
                run_id,
                person,
                repo,
                project,
                project_name,
                branch,
                workspace,
                persona,
                notify,
                stamp,
                stamp,
            ),
        )

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        cursor = self._execute("SELECT * FROM runs WHERE run_id = ?", (run_id,))
        return _run_row(cursor.fetchone())

    def update_run(self, run_id: str, **fields: Any) -> None:
        unknown = set(fields) - ALLOWED_RUN_FIELDS
        if unknown:
            raise ValueError(f"unknown run fields: {sorted(unknown)}")
        if fields.get("status") not in (None, *RUN_STATUSES):
            raise ValueError(f"unknown run status: {fields['status']!r}")
        if "retried" in fields:
            fields["retried"] = int(bool(fields["retried"]))
        fields["updated_at"] = now_iso()
        assignments = ", ".join(f"{name} = ?" for name in fields)
        self._execute(f"UPDATE runs SET {assignments} WHERE run_id = ?", (*fields.values(), run_id))

    def list_runs(
        self, person: str | None, statuses: Iterable[str] | None = None, limit: int = 20
    ) -> list[dict[str, Any]]:
        """The newest runs first. ``person`` None lists every person's runs."""
        clauses: list[str] = []
        params: list[Any] = []
        if person is not None:
            clauses.append("person = ?")
            params.append(person)
        if statuses is not None:
            names = list(statuses)
            clauses.append(f"status IN ({', '.join('?' for _ in names)})")
            params.extend(names)
        where = f"WHERE {' AND '.join(clauses)} " if clauses else ""
        cursor = self._execute(
            f"SELECT * FROM runs {where}ORDER BY created_at DESC, rowid DESC LIMIT ?",
            (*params, limit),
        )
        return [row for row in (_run_row(r) for r in cursor.fetchall()) if row is not None]

    def find_open_run(self, repo: str, project: str) -> dict[str, Any] | None:
        """The ``active`` or ``paused`` run of ``project`` on ``repo``, or None."""
        cursor = self._execute(
            "SELECT * FROM runs WHERE repo = ? AND project = ? "
            "AND status IN ('active', 'paused') ORDER BY created_at DESC LIMIT 1",
            (repo, project),
        )
        return _run_row(cursor.fetchone())

    def list_limits_paused_runs(self) -> list[dict[str, Any]]:
        """The runs that a limits window paused, oldest first.

        A run that a person paused has no ``limits_window``, so it is not in
        the list and the resume timer leaves it alone.
        """
        cursor = self._execute(
            "SELECT * FROM runs WHERE status = 'paused' AND limits_window IS NOT NULL "
            "ORDER BY updated_at, rowid"
        )
        return [row for row in (_run_row(r) for r in cursor.fetchall()) if row is not None]

    def run_has_active_task(self, run_id: str) -> bool:
        cursor = self._execute(
            "SELECT 1 FROM tasks WHERE run_id = ? AND status IN ('dispatched', 'running') LIMIT 1",
            (run_id,),
        )
        return cursor.fetchone() is not None

    # --- worker tokens and the session log ---------------------------------

    def find_task_by_worker_token(self, token: str) -> str | None:
        """The id of the task that holds ``token``, or None.

        Every stored token is compared with ``hmac.compare_digest``, and the
        loop does not stop at a match.
        """
        if not token:
            return None
        cursor = self._execute(
            "SELECT task_id, worker_token FROM tasks WHERE worker_token IS NOT NULL"
        )
        found = None
        provided = token.encode()
        for task_id, stored in cursor.fetchall():
            if hmac.compare_digest(provided, stored.encode()):
                found = task_id
        return found

    def clear_ended_worker_tokens(self) -> int:
        """Remove the worker token of every task that ended. Returns the count."""
        cursor = self._execute(
            "UPDATE tasks SET worker_token = NULL WHERE worker_token IS NOT NULL "
            "AND status NOT IN ('dispatched', 'running')"
        )
        return cursor.rowcount

    def append_session_log(self, task_id: str, text: str) -> bool:
        """Add ``text`` to the session log of a task.

        Returns False, and adds nothing, when the log would pass
        ``MAX_SESSION_LOG_BYTES``.
        """
        size = len(text.encode("utf-8"))
        cursor = self._execute(
            "UPDATE tasks SET session_log = COALESCE(session_log, '') || ? "
            "WHERE task_id = ? AND length(CAST(COALESCE(session_log, '') AS BLOB)) + ? <= ?",
            (text, task_id, size, MAX_SESSION_LOG_BYTES),
        )
        return cursor.rowcount == 1

    # --- settings ----------------------------------------------------------

    def get_settings(self, person: str) -> dict[str, Any]:
        """The values ``person`` changed from chat. A field never set is None."""
        cursor = self._execute("SELECT * FROM settings WHERE person = ?", (person,))
        row = cursor.fetchone()
        if row is None:
            return dict.fromkeys(SETTINGS_FIELDS)
        return {key: row[key] for key in SETTINGS_FIELDS}

    def set_settings(self, person: str, **fields: str | None) -> dict[str, Any]:
        """Change the given fields. None leaves a field as it is; "" clears it."""
        unknown = set(fields) - set(SETTINGS_FIELDS)
        if unknown:
            raise ValueError(f"unknown settings fields: {sorted(unknown)}")
        current = self.get_settings(person)
        for key, value in fields.items():
            if value is not None:
                current[key] = value or None
        self._execute(
            """
            INSERT INTO settings (person, git_name, git_email, default_persona, notify, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(person) DO UPDATE SET
                git_name = excluded.git_name,
                git_email = excluded.git_email,
                default_persona = excluded.default_persona,
                notify = excluded.notify,
                updated_at = excluded.updated_at
            """,
            (person, *(current[key] for key in SETTINGS_FIELDS), now_iso()),
        )
        return current
