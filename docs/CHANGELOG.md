# Changelog

Each entry names what changed for the person who runs an addon. The
releases, with the images and the packaged chart, are at
<https://github.com/jakehigg/joshua-addons/releases>.

## 0.5.1 - 2027-01-02

### Added

- `chores`: a **Year to date** section shows the XP that a member earned
  since January 1 of the current year. The manager page gives the YTD XP of
  every active member, with the most XP first, and a member who earned
  nothing in the year is in the list with 0. A kiosk screen gives only the
  YTD XP of its own member, in large type, and 0 when that member earned
  nothing. Earned XP is the sum of the ledger rows that add XP, so a
  deduction does not lower the total. The year starts at January 1, 00:00 in
  `CHORES_TZ`. The new open route `GET /api/year-to-date` gives the same
  figures. The database does not change.

- `developer`: a run guards its usage limits itself, and it goes on by itself
  after a limits pause. The run reads the windows before each task, from
  `GET /v1/limits` of core, and during a task, from the rate limit events of
  the Claude CLI: the worker sends each 5-hour window and each 7-day window
  to `POST /worker/limits`. A window at or over its ceiling pauses the run;
  the task that runs goes on to its end, and no next task starts. The run row
  holds the window and the time it resets, and a timer in the manager looks
  at those runs every 5 minutes. After the reset, the run becomes `active`
  again when the window is under its resume level, and its next task starts.
  The chat gets one plain line for the pause and one for the start, and the
  timer costs no model turn. A manager restart does not lose a pause: the
  timer reads the run rows again at start. A pause by a person (`pause_run`)
  holds no window, so the timer never starts such a run. The `runs` block of
  `developer.yaml` gains `resume_five_hour_pct` (default 40) and
  `resume_seven_day_pct` (default 45). The database upgrades on the next
  start: it adds the `limits_window` and `limits_reset_at` columns on `runs`.
  Nothing is dropped. See "The usage limits of a run" in the addon README.

- `developer`: the base worker image holds the validators of a run: `pytest`
  9.1.1, `yamllint` 1.38.0, `helm` 3.16.3, `kustomize` 5.5.0, and
  `kubeconform` 0.6.7 with the schemas of Kubernetes 1.31.0. So a task can
  validate the YAML, the chart, and the manifest that it writes. A task has
  no route to the open web and no package cache, so a tool that is not in the
  image is not available. `WORKER_IMAGE` stays the image of a run: the
  compose file and the chart values name the base image of the release, and
  your own image on it takes their place. See "The base worker image" in the
  addon README.

- `developer`: `develop` and `rework` take `references`, a list of up to 20
  pages for one task. Each entry is one URI: `wiki:<path>` is a page of the
  wiki, `document:<path>` is a document, and
  `repo:<host>/<owner>/<name>:<path>` is one file of the task repository or
  of a repository in `refs`. So a brief names a page, and does not hold the
  text of the page. The list is on the task row, and `task_status` shows it.
  An entry with another scheme, with no path, or with a repository that the
  task does not clone, is refused. The database upgrades on the next start:
  it adds the `references` column on `tasks`. Nothing is dropped.

- `developer`: the manager reads the content of one reference for a worker. A
  `wiki:` reference is one call to the `files` server of the joshua-ai
  gateway, and a `document:` reference one call to the `documents` server.
  Each call carries `JOSHUA_TOKEN_DEVELOPER`, the person of the task, and the
  role `guest`. Set `GATEWAY_URL` for the address of the gateway; without it,
  those references are not read. A `repo:` reference needs no call: the
  answer tells the worker to read the file in the clone of the task. The
  manager holds the content of each pair of a task and a URI for the life of
  the task, so one task reads one page one time, and no task reads the
  content of another task. A reference that does not exist gives `uri not
  found`, and one that the person may not read gives `uri refused`. Neither
  one fails the task. Content longer than 50000 characters is cut.

- `developer`: the brief of a worker names each reference of its task in
  `references`, as `{"uri", "label"}`, and holds no content of a page. The
  worker reads one page with `GET /worker/reference?uri=<uri>` on the worker
  API, and gets `{"content", "truncated"}`. The route takes the task token of
  the task. The reference list of the task is the whole allowlist: a URI that
  the list does not hold gets 404, as the task of another person does. The
  route only reads.

- `developer`: the session of a worker holds a second tool, `read_reference`.
  It takes one URI of the reference list of the task and returns the text of
  that page, through `GET /worker/reference` on the manager with the task
  token. The prompt of a task with references lists each URI with a short
  label, and tells the model to read a page instead of writing from memory
  what it has not read. A task with no references gets no such list. A URI
  that the list does not hold is refused, and a page that the manager cannot
  read does not fail the task. The worker still holds the six file tools,
  the one MCP server `manager`, and no tool of the web: with the two tools
  of that server, its whole tool surface is eight.

- `developer`: `resume` takes `references`, a new reference list for the
  task. The new list replaces the list of the task, the brief of the new
  worker names it, and the manager drops the content of each URI that the new
  list no longer holds. So a worker that reports a broken reference gets the
  corrected page: correct the URI, and resume the task. A `resume` with no
  `references` keeps the list of the task.

- `developer`: `stop_task(task_id, reason?)` stops the worker of one task, so
  a task that is not wanted spends no more tokens. The task ends `cancelled`
  with the reason, which `task_status` gives in `cancel_reason` and the jobs
  route gives in `reason`. A cancelled task is not a failure. The call pushes
  nothing, and the work directory and the commits of the task stay, so
  `resume` takes the task up again. The answer holds the tokens that the task
  spent before the stop. A `stop_task` on a task that ended already changes
  nothing. The database adds the `cancel_reason` column on `tasks` at the
  next start. See "Stopping a task" in the addon README.

### Changed

- `developer`: the worker image runs Claude Code CLI 2.1.280. The worker
  installs `claude-agent-sdk` 0.2.158, which bundles that CLI, and the image
  installs the npm CLI at the same version as the fallback. So a task can use
  a model that the API gives only to CLI 2.1.280 or newer.

- `developer`: the worker installs `claude-agent-sdk` 0.2.205, which is the
  minor that joshua-ai core requires (0.2.165 or newer). The worker image runs
  Claude Code CLI 2.1.358, the CLI that this SDK bundles, and the npm CLI in
  the image is at that version as the fallback. So a task can use the same
  newest models as the core.

- Every addon runs on the `mcp` package 2.4.1. The addons ask for `mcp` 2.4.1
  or newer, and the lock holds that version. The tools, the resources, and the
  HTTP routes of each addon do not change.

- The addons follow the version of joshua-ai. The next release is `v0.5.1`,
  the version of the next joshua-ai release, so one version pins the core and
  the addons together. The addons have no `0.5.0` release: the version goes
  from `0.4.1` to `0.5.1`.

## 0.4.1 - 2026-11-27

A `developer` task ends at the pushed branch, so Joshua writes the pull
request text and opens the pull request. Each repository pattern gets a
class, the credential scan can skip an internal repository, an archived
repository is refused, the tool surface of a worker is pinned, and the new
jobs route reads the live jobs. The `tasks` addon reads one task, keeps a
list inside the result limit, and finds a task by its number.

### Upgrading from 0.4.0

- Set `targetRevision` (ArgoCD) or `JOSHUA_ADDONS_VERSION` (compose) to
  `0.4.1`, as [releasing.md](releasing.md#4-update-an-installation) says.
- `developer`: the manager and the worker image must be of the same
  release. Set the `env.WORKER_IMAGE` tag to `0.4.1` when your own values
  name it.
- `developer`: a caller that reads `pr_url` or `pr_number` from the result
  of `develop` or `run_project` gets neither. Read the branch of the report
  and open the pull request yourself.
- `developer`: a task on an archived repository is refused. Set
  `refuse_archived: false` in `developer.yaml` to work on one.
- `tasks`: `list_tasks` leaves the `notes` field out. Set
  `include_notes: true` when a caller needs the notes.
- The `developer` database upgrades on the next start: it adds the
  `diff_summary` column on `tasks`. Nothing is dropped.

### Added

- `developer`: an archived repository is refused. `develop` and `rework`
  ask the git host whether the repository, and each reference repository,
  is archived, and refuse an archived one with `repo_archived`. So archiving
  an old repository on GitHub or GitLab keeps Joshua out of it, even when a
  pattern such as `gitlab.example.net/*` still matches it. A host that does
  not answer lets the task go on. `refuse_archived: false` in
  `developer.yaml` turns the check off.

- `developer`: `GET /v1/jobs` reads the live jobs. A viewer gets the active
  jobs, and each one holds its kind, its repository, its branch, its status,
  its start time, its chat, its open question, its tokens, and its cost. The
  `status` query asks for other statuses, and `limit` caps the count. The
  route needs the same bearer as `/mcp`, and it carries no brief, no report,
  and no session log (see "The jobs route" in the addon README).

- `developer`: a class for each repository pattern. An entry of `repos`, in
  `developer.yaml`, is a plain pattern of class `public`, or a mapping with
  `pattern` and `class` (`public` or `internal`). `develop` and `rework`
  refuse a task that holds a writable public repository and an internal
  reference repository together, with the reason `repo_class_mixed`, before
  the task takes a lock. Internal text then cannot travel into a public repository
  through one sandbox. An existing file keeps its behavior, because a plain
  pattern is public.

- `developer-worker`: the tool surface of the worker is pinned. The option
  check of the session refuses another tool, another MCP server, and an MCP
  config that is not its own, so the isolation of a worker cannot widen by
  accident. Tests hold the names of the tools and the servers, and prove that
  two tasks of two people get the same worker environment, but their own task
  token.

- `developer-worker`: the prompt forbids a signature and an attribution. The
  worker adds no "written for" line to a commit message, to a pull request, or
  to a file. The `Co-Authored-By:` trailer of Claude Code stays.

- `developer`: `scan.disabled_repos` in `developer.yaml`. The credential scan
  of the push gate skips a push to a repository that a pattern in the
  list admits, and `scan` is then `disabled`. A plaintext secret that belongs
  in an internal repository no longer stops the work. Every pattern in the
  list holds internal repositories only: a pattern that a `public` pattern
  admits stops the addon at start, with the pattern in the message. The list
  changes no rule of `gitleaks.toml`.

- `tasks`: search finds a task by its number. A person who knows the number
  types `284`, or `#284`, in the search box of the web UI, or gives it to
  `search_tasks`, and that task comes first, done or not. The text search
  runs as well, because a title can hold a number, and those matches follow.
  The result row holds the number, the title, and the project.

- `tasks`: read one task, and lists that fit in one result. The new tool
  `get_task(task_id)` gives one task in full, with its notes, its size, its
  due date, its assignee, its project, its group, and its links, so nothing
  has to write to read. `list_tasks` leaves the `notes` field out, which
  keeps a project of 50 tasks with long notes inside the result limit, and
  the new `include_notes` brings the notes back. Its new `group` argument
  reads one group at a time. A result that is still too large holds the
  project, `task_count`, the groups with their counts, `too_large` true, and
  a hint that names `group` and `include_notes`. `search_tasks` takes
  `include_notes` as well, and then each task carries `notes_excerpt`: the
  matched line of the notes and one line on each side.

### Changed

- `developer`: a task ends at the pushed branch. The addon opens no pull
  request and no merge request, for any repository, and it writes no pull
  request text. The report of a task that pushed holds the repository, the
  branch, the base branch, the diff summary, the files changed, and the
  tests, so Joshua writes the text and opens the pull request itself. A run
  of `run_project` works through its tasks as `develop` on one branch, and
  its result and `run_status` no longer hold `pr_url` and `pr_number`. On a
  task, `pr_url` and `pr_number` name the pull request that a `rework` works
  on; a `develop` task has none. The database adds the `diff_summary` column
  on `tasks` at the next start, and drops nothing.

- `developer`: the notice of a question asks for the answer in the thread.
  The notice tells the agent to say what the question was and what it
  answered, so an answered question leaves one visible line with both.

### Fixed

- `developer`: a work directory that holds a reference repository is
  deleted. A worker clones each reference repository read-only, so the
  manager could not delete the directory when the task ended, and logged
  "workspace not deleted" for it at each start. The delete now gives the
  owner the write bit back first, and never follows a symlink.

## 0.4.0 - 2026-11-19

### Upgrading from 0.2.0

- Set `targetRevision` (ArgoCD) or `JOSHUA_ADDONS_VERSION` (compose) to
  `0.4.0`, as [releasing.md](releasing.md#4-update-an-installation) says.
- `developer`: the manager and the worker image must be of the same
  release. Set the `env.WORKER_IMAGE` tag to `0.4.0` when your own values
  name it.
- `developer`: `run_project` needs `TASKS_URL`. Without it, the tool is
  refused.
- `developer`: the usage reporting and the limits need `CORE_URL`. Without
  it, nothing is reported.
- `developer`: the work directory needs the chart value `worker.workClaim`,
  an existing ReadWriteMany claim, on Kubernetes. An empty value keeps the
  `emptyDir`. On compose, the named volume `developer-work` needs Docker
  Engine 26 or later.
- `developer`: the package proxy is off by default. To use it, add the
  `packages` block to `developer.yaml`, and add port 8003 to
  `service.extraPorts`.
- The databases upgrade on the next start: `pantry` adds the `quantity`
  column to `consumption_events`, and `developer` adds the `runs` table and
  the `run_id`, `tasks_task_id`, and `tasks_task_number` columns on `tasks`.
  Nothing is dropped.

### Added

- `developer`: resume a task that ran out of turns. The new tool
  `resume(task_id, note?, persona?)` starts one new worker for a task that
  ended `failed` or `timed_out` at the turn limit, at the session timeout, or
  with its worker gone. The worker gets the same repository, branch, work
  directory, and persona, and a brief that holds the original brief, the
  summary and the error of the worker before it, the `note` when the call has
  one, and the instruction to read the checkout, commit what is not
  committed, and go on. The work stays in one task: the earlier report goes
  into `history`, which `task_output` returns. The new `work.max_resumes` key
  of `developer.yaml` caps the resumes of one task, 2 by default, so a task
  that loops still ends. `task_status` gets `resumable` and `resumes`, and
  the report of a resumable failure says that the task can be resumed. A task
  whose work directory the sweeper deleted, a task that ended for another
  cause, and a task at the cap all get `not_resumable`, and the message names
  the condition that failed.

- `developer`: your own worker image, on both runtimes. The new `worker.env`
  block of `developer.yaml` holds extra environment variables for each
  worker, such as `CARGO_HOME: /tmp/cargo`, which the Docker runtime and the
  Kubernetes runtime both give it. The addon's own variables win: a
  reserved name (`TASK_ID`, `MANAGER_URL`, `GIT_PROXY_URL`, `TASK_TOKEN`,
  `MANAGER_GRACE_S`, `HOME`, `CLAUDE_CONFIG_DIR`, `HTTP_PROXY`,
  `HTTPS_PROXY`, `NO_PROXY`, or `JOSHUA_WORKER_FAKE_SESSION`) in the block
  has no effect. The new `WORKER_IMAGE_PULL_POLICY` sets when a worker pod
  pulls its image, `IfNotPresent` by default, on Kubernetes only. The chart
  gets the named values `worker.image`, `worker.imagePullSecret`, and
  `worker.imagePullPolicy`, so an Application needs no raw `env` override; a
  named value wins over the same name in `env`, and `env` still works. The
  new README section "Using your own worker image" has the run-time contract
  that an image must keep.

- `pantry`: undo a consumption event. The new tool
  `delete_consumption(consumption_id)` deletes one consumption event. It
  then computes the status of the item again from the events that remain, so
  a meal that named the wrong item no longer empties that item for good.
  `get_item_history` gives the id of each event, in `recent_consumptions`.
  The web UI mirrors the tool: the Admin page lists every consumption event,
  and `DELETE /api/consumptions/<id>` deletes one.

- `pantry`: use part of an item. `consume_items` takes a quantity for an
  item, as `{"name": "chia seeds", "quantity": 0.25}`. The quantity comes
  off the stock of the last purchase, and the item stays in stock while
  stock remains. A purchase with no quantity on file counts as one unit. A
  call that passes only names keeps the old behavior: it uses the item up.
  The addon adds the `quantity` column to `consumption_events` on its next
  start.

- `developer`: the token usage of each task goes to joshua-ai core, so the
  usage page counts the work of the addon beside the chat turns. The Claude
  forwarder counts the tokens of each `v1/messages` answer, streaming and
  not, and the manager sends one row to `POST <CORE_URL>/v1/usage` when the
  task ends, with the `JOSHUA_TOKEN_DEVELOPER` bearer. The row holds the kind
  `developer`, the task id, the model, the number of calls, and the input,
  output, cache read, and cache write counts. It needs `CORE_URL`, which a
  run already uses for the limits. Without `CORE_URL`, nothing is reported.
  A core that does not know the kind `developer` answers 400, and the manager
  logs one warning for the task. The counter reads a decoded copy of the
  answer, so a compressed answer (`gzip` or `deflate`) is counted, and the
  worker still gets the bytes of the API. An answer that the counter cannot
  read is one warning in the manager log and no row.

- `developer`: development auto-run. The new tool `run_project(repo, project,
  branch?, persona?, notify?)` works through the open tasks of a tasks
  project, in roadmap order, on one branch and one pull request. When a task
  ends, the manager marks it done in tasks, checks the limits ceilings, and
  starts the next task as `rework` of the pull request. A finished task
  sends a verbatim line to the chat, which costs no model turn. Joshua gets a
  model turn only at the end of a phase, at a ceiling, on a question, on a
  failure that one retry did not fix, and at the end of the project. The new
  tools `run_status`, `pause_run`, `resume_run`, and `stop_run` steer a run.
  `run_project` replaces the project loop of the `40-projects.md` prompt. A
  new `runs` table and new `run_id`, `tasks_task_id`, and `tasks_task_number`
  columns on `tasks` are added when the manager starts. New settings:
  `TASKS_URL` (the tasks addon; without it `run_project` is refused),
  `CORE_URL` (the limits; without it they are unknown and a run goes on), and
  the `runs` block of `developer.yaml` (`ceiling_five_hour_pct`, default 80,
  and `ceiling_seven_day_pct`, default 90). A task that no run started
  behaves as before.

- `developer`: a task that starts in a Joshua workspace keeps the workspace.
  The manager reads `_meta["joshua/workspace"]` on `develop` and `rework`,
  stores it on the task, and sends it as `workspace` in each report and
  question event. With the stamp, `develop`, `rework`, and `task_status` also
  return a `resource_link` to the pull request. A call with no stamp behaves
  as before.

- `developer`: a package proxy in the manager, so a worker can install
  dependencies and run the tests of the project. The new `packages` block in
  `developer.yaml` holds the host names a worker may reach, such as
  `registry.npmjs.org`, `pypi.org`, and `files.pythonhosted.org`. With
  `enabled: true`, the manager listens on port 8003, allows a `CONNECT` to a
  host in the list, and refuses every other host with 403 and one log line.
  A worker gets `HTTPS_PROXY`, `HTTP_PROXY`, and `NO_PROXY`. The proxy
  carries no credential, allows no git host, and gives a worker no new
  access to a repository. `enabled: false` is the default, so an instance
  that does not set the block keeps its behavior. To use it, add the block,
  add port 8003 to `service.extraPorts` (the chart values of the addon do),
  and keep `networkPolicy.workersInternetEgress: false`.

- `developer`: a work directory for each task that a restart keeps, so a
  manager restart, a crash, or a failed push loses no commit. The manager
  mounts the work storage at `DEVELOPER_WORK_DIR` and gives each task its
  own directory, `<task id>`, which the runtime mounts at `/work` in the
  worker. The directory is deleted only when the task ends `success`. A
  resumed task, or a new task of the same person on the same repository and
  branch, continues from the commits in the kept directory. A sweeper
  deletes a kept directory `work.keep_failed` days (default 7) after its
  task ended. The compose file now uses the named volume `developer-work`
  (Docker Engine 26 or later). On Kubernetes, set the new chart value
  `worker.workClaim` to an existing ReadWriteMany claim; empty keeps the
  emptyDir.

- `developer`: a manager restart no longer kills a running task (#71). At
  start, the manager finds the Job or the container of each active task
  again and watches it, and fails a task only when its worker is gone. A
  worker tries each call to the manager again for `worker.manager_grace`
  seconds (default 600), and the Claude CLI gets the same wait. A report
  that cannot be sent goes to the last line of the worker log, and the
  manager reads it from there. The error `manager restarted` is gone: a task
  with no worker fails with `the worker is gone`.

- `developer`: reference repositories for a task (#75). `develop` and
  `rework` take `refs`, a list of up to 5 other repositories. The worker
  clones each one read-only into `/work/refs/<host>/<owner>/<name>` and
  reads the source there, so it can move or port code from one repository
  to another. It still pushes only to `repo`. The git host tunnel also lets
  the task reach the host of each reference repository.

### Changed

- The chart value `networkPolicy.managerPorts` is now `[8001, 8002, 8003]`,
  so a worker pod can reach the package proxy of the `developer` manager.

- `tasks`: a task list of a project shows one row for each task, with the
  number, the title, the size, the due date, the assignee, the done state,
  and the blocked state. The note of a task now sits behind a "note"
  control, which starts closed on every task, also after a reload. A long
  note no longer fills the screen. The API and the MCP tools do not change.

- `tasks`: the home page lists the open projects only, one compact card
  each: the name, a status chip, the progress, then the counts and the
  target date on one quiet line. A card is a link and holds no other
  control, so four cards fit on a phone screen. The text link "Finished and
  archived" at the end of the list opens a page of the done, the closed,
  and the archived projects, with the status and the date of each, where a
  row opens the project and Unarchive brings an archived one back. Every
  project picker offers the open projects only.

- `tasks`: a project can be archived in place, from any status. The text
  action at the end of the project page hides the project as it stands and
  keeps its status; two taps do it. An archived project is on no page but
  the finished and archived one, in no `list_projects` result (with
  `include_finished` true as well), in no `search_tasks` result, and in no
  `next_steps` result; its tasks go with it. A tool that names it by its
  slug or its id still reads it. Two new tools, the 23rd and the 24th:
  `list_archived_projects`, which Joshua uses to find one, and
  `unarchive_project`, which brings one back with the status it had. The
  new route `GET /api/projects/archived` gives the web UI the same list.
  The database needs no change.

- `developer`: the credential scan reads the diff of a push with `gitleaks`,
  in place of its own patterns. The configuration
  `joshua_developer/gitleaks.toml` takes every rule of the gitleaks default
  configuration, and it allowlists placeholder values: a value in angle
  brackets, such as `token = "<long-lived token, set by the Ansible role>"`,
  and a line of prose are not findings. A finding names the gitleaks rule,
  the file, and the line, and never the text that matched. The image holds
  the `gitleaks` binary, pinned to v8.30.1. Without the binary, the scan is
  `unavailable`: a diff that the scan did not read is never `clean`.

- `pantry`: the depletion estimate reads how much was bought, not only how
  often. For an item whose purchases carry a quantity, the addon finds the
  rate in units per day from the last 12 purchase intervals, and the stock
  on hand from the last purchase less each consumption after it. The
  estimate is then the last purchase plus the days that stock lasts at that
  rate. So two gallons of milk last twice as long as one gallon. The cycle
  length on the Analytics page is the days one full purchase lasts. An item
  with fewer than four purchases that carry a quantity keeps the estimate
  from the gaps between its purchases, so an item without quantities is not
  affected. The quantity has no unit, so a history that mixes units for one
  item gives a wrong rate for that item. The database needs no change.

## 0.2.0 - 2026-11-08

Three new addons: `tasks` (projects, phases, goals, and blocking links, with a
dashboard web UI), `chores` (chores and an XP ledger), and `developer` (a
manager that gives a coding task to a worker). `mcp` gains search by meaning,
`vinyl` answers questions about the collection, and the `tasks`, `chores`, and
`pantry` web UIs have the shared Joshua look.

### Upgrading from 0.1.3

- Set `targetRevision` (ArgoCD) or `JOSHUA_ADDONS_VERSION` (compose) to
  `0.2.0`, as [releasing.md](releasing.md#4-update-an-installation) says.
- `tasks`: `list_tasks` returns the tasks with no group as `backlog`, in
  place of `ungrouped`. The new columns and tables are added to an existing
  database on start; nothing is dropped.
- `developer`: the manager and the worker image must be of the same
  release. Set `env.WORKER_IMAGE` to the `0.2.0` worker if your own values
  name it.
- The chart now uses `strategy: Recreate` for a Deployment that mounts the
  claim of the chart, so the old pod stops before the new pod starts.

### Added

- `tasks`, an addon for household task lists: projects, an ordered task
  list, optional groups, notes, and done or not done. Joshua uses 14 MCP
  tools, and people use a web UI on the same port that updates live.
  SQLite by default, or Postgres with `DATABASE_URL`.
  `addons/tasks/README.md` has the tools and the settings.
- `tasks`: goals and phases. A project can have a goal, a target date, and a
  status (`active`, `paused`, `done`, `closed`). Groups are the phases of a
  project and can have a target date; the ungrouped tasks are the backlog
  and come after the phases. A task can have a size (`XS` to `XL`), a due
  date, and an assignee. `list_projects` returns the percent done, a health
  signal, and the next task. Five new tools: `set_project_goal`,
  `complete_project` (refuses while a task is open), `set_project_status`,
  `next_steps`, and `set_group_target_date`. `list_tasks` returns `backlog`
  in place of `ungrouped`. The new columns are added to an existing
  database on start; nothing is dropped.
- `tasks`: search. The new `search_tasks` tool, the twentieth, finds the
  projects and the tasks that hold a word, so Joshua can look for a task
  before it adds one. The match is a case-insensitive substring: a project
  on its name or its goal, a task on its title or its notes. The result
  keeps the projects and the tasks apart. Only open tasks and unfinished
  projects are searched, until `include_done` is true, and an archived
  project is never searched. `GET /api/search` gives the same result to the
  web UI.
- `tasks`: every task has a short number, for example `24`, so a person can
  say which task they mean. One count runs over all the projects. The addon
  gives the number when it makes the task; the number then never changes and
  is never given to another task, not even after a delete. Every tool result
  that holds a task gives its number, and every tool that takes a task takes
  the number or the task id. The tool count stays 20. The REST field `number`
  is new on a task, `GET /api/tasks/by-number/<number>` finds one task, and a
  task link in the web UI is `/p/<slug>#task-<number>`. An existing database
  gets the column on start, and its tasks are numbered oldest first.
- `tasks`: the web UI opens on a dashboard. The home page is one card for
  each project, with the percent done, the counts, the health, the target
  date, and the next task; the project that needs a person comes first.
  "Show finished" adds the done and the closed projects. A search box finds
  a project by its name or its goal and a task by its title or its notes,
  and keeps the two kinds apart; "Include done" adds the done tasks and the
  finished projects. A project is at `/p/<slug>`, and a found task opens its
  project page at the task.
- `tasks`: a task can wait for other tasks. `block_task` makes one link
  ("27 is blocked by 24") and `unblock_task` removes it; each takes the task
  number or the task id, and the blocker can be in another project. A task
  is `blocked` while one of its blockers is open. A blocked task is never
  the next task and never comes back from `next_steps`. A link to the task
  itself or a link that makes a loop is refused. `set_task_done` reports
  the tasks it unblocked, and warns when the task still waits for an open
  blocker. Every task in a tool result and in the REST API carries
  `blocked`, `blockers`, and `blocking`.
  `POST /api/tasks/<task_id>/blockers` and
  `DELETE /api/tasks/<task_id>/blockers/<blocker_id>` make and remove a
  link. The web UI marks a blocked task and links each blocker. The tool
  count is now 22. An existing database gets the new `task_blockers` table
  on start.
- The chart sets `strategy: Recreate` for a Deployment that mounts the claim
  the chart makes. That claim is ReadWriteOnce, and a rolling update waited
  forever on a Multi-Attach error. The chart also takes
  `deploymentAnnotations` and `podAnnotations`, and adds a `checksum/config`
  annotation when `configFile` is on, so a changed config file restarts the
  pod.
- `developer`, an addon that gives a coding task to a worker.
  `addons/developer/README.md` has the full detail and the install steps.

  **What it does.** Joshua calls `develop` or `rework` with a repository and
  a brief. The manager, image `joshua-addons-developer`, starts one worker
  for each task, image `joshua-addons-developer-worker`: a container through
  a Docker socket proxy on compose, or a Job on Kubernetes. The worker
  clones the repository, runs one Claude Code session, pushes one branch,
  and reports. The manager scans the diff of the worker's commits for
  credentials, and then opens the pull request on GitHub or GitLab. A plain
  git host ends at the branch. On a GitHub diff of more than 300 files, the
  scan is `partial`.

  **Security.** The worker holds no Joshua secret and no Claude token. The
  Claude forwarder on the manager sends on only the API paths that the
  Claude CLI uses. With `network: off`, the default, a worker connects to
  the manager only, so it cannot install dependencies. With `network: on`
  on compose, a worker joins the default bridge, so it can also reach the
  host LAN and the ports that the host publishes. A scan hit fails the task,
  and deletes the branch only when the task made it. A task never works on
  its base branch, `main`, or `master`. The branch and the pull request come
  from the manager's data, never from the worker's report. The worker's text
  in a chat event is in a fenced block. The worker API refuses a body over
  2 MiB. A worker has a read-only root file system and a process limit on
  Docker, and a disk limit (`worker.disk`) on Kubernetes. The worker gets
  the `GIT_CA_BUNDLE` of the manager for git. The compose file pins the
  socket proxy to `tecnativa/docker-socket-proxy:0.3.0`. A CI job runs the
  compose file on a real Docker daemon with a scripted worker session
  (`WORKER_FAKE_SESSION`, a test aid), and calls no Claude API.

  **Questions and the clock.** A worker asks with `ask`. The question
  arrives in the person's chat as an event, and Joshua answers with
  `answer`. A worker can ask more than one question. A task is `dispatched`
  until its worker reads its brief, and its clock starts then, so an image
  pull is not on it. A worker that does not read its brief in
  `WORKER_START_GRACE_S` seconds (600 by default) fails its task. The clock
  pauses while a question waits, for up to `ask_wait_s` seconds in total
  for the task (2 hours by default, and a persona can set its own). An
  `answer` that comes after the worker stopped waiting gets `not_waiting`.
  A task ends `blocked` only when the model sets `blocked`, or when the
  clock runs out while a question is open. An `answer` to a task that
  stopped `blocked` or `timed_out` after a push starts a new worker on the
  same branch. On Docker and on Kubernetes, the hard cap on a worker is
  `timeout_s + ask_wait_s + 120` seconds after it reads its brief.

  **Saved commits.** When the push of a worker fails, the worker sends a
  git bundle of its commits to the manager before its report. The manager
  keeps it in `<DEVELOPER_DATA_DIR>/bundles/` (up to 100 MiB), and deletes
  it after a push or after 14 days. The report has `bundle_saved` and
  `unpushed_status`. `answer` on such a `failed` task starts a new worker
  that restores the commits on the branch. When the session of the earlier
  worker completed, the new worker only pushes, with no session. The
  manager and the worker image must be of the same release.

  **Capacity.** Each `dispatched` or `running` task holds a `max_workers`
  slot, a waiting one too. A `develop` and a `rework` on the same branch
  never run together.

  **Logs.** The access line of a `GET /healthz` shows at `DEBUG` only. A log
  record above `DEBUG` names a chat destination by a hash prefix
  (`destination_ref`), never by its text.

  **To run it.** Mint `JOSHUA_TOKEN_DEVELOPER`, and give it to the manager
  and to channels. On compose, add it to the `x-fleet-tokens` block of the
  joshua-ai compose file. Add `developer` to
  `channels.webhooks.allowed_callers`, and add the `developer` entry, with
  one `identities` entry for each person, to `joshua.yaml`. On Kubernetes,
  restart the manager pod after a change to its Secret, or run a Reloader
  with the chart value `deploymentAnnotations`.

  **Not verified yet.** The Docker runtime against a real Docker daemon, the
  arm64 worker image, and `network: on`.
- The chart gains `extraEnv` (raw `env` entries, such as a `fieldRef`),
  `serviceAccount`, `rbac` (a ServiceAccount, a Role, and a RoleBinding in
  the release namespace), and `networkPolicy` (egress limits for worker pods
  and ingress limits for the addon). All are off by default. A worker pod
  can use DNS only on the cluster resolver (`networkPolicy.dns`). With
  `workersInternetEgress`, it cannot connect to link-local (cloud metadata)
  or carrier-grade NAT addresses.

- A push to any branch, `main` included, builds the image of every addon for
  amd64 and publishes it tagged with the commit SHA and `branch-<name>`, so
  `branch-main` always names the newest commit on `main`. To test a branch
  before a release, point the ArgoCD Application at the branch and set
  `image.tag` to `$ARGOCD_APP_REVISION`. `docs/install.md` shows how. A
  release is still one `v*` tag, multi-arch, with a packaged chart. A weekly
  job removes the SHA-tagged branch builds older than two weeks, and the
  untagged layers, from the registry.

- `mcp` gains `semantic_search(query, source?, limit?)`. It finds passages by
  meaning, with Joshua's own index: it calls joshua-ai core's
  `POST /v1/memory/search`. It needs `CORE_URL`, and `CORE_TOKEN` set to
  joshua-ai's `JOSHUA_TOKEN_MCP`. It needs a joshua-ai release that has the
  route. Without the settings, the other tools work as before.

- `mcp` (joshua-mcp), an addon that gives a caller outside the agent access
  to Joshua's wiki, journal, and knowledge folder. Claude Code on a laptop is
  the first such caller. The tools are `search`, `read_page`,
  `list`, `write_page`, `write_journal_entry`, `read_journal`,
  `knowledge_search`, and `knowledge_read`. A write commits to the wiki
  repository, and records the caller in the frontmatter. Each caller has its
  own token (`MCP_TOKENS`), and a caller can be read-only
  (`MCP_READONLY`). The addon mounts the joshua-ai data volume.
- `chores`, an addon that keeps the chores and an XP ledger for the members
  of one household. It has eleven MCP tools. `list_members`, `list_chores`,
  `get_balance`, and `complete_chore` are for each person. `award_xp`,
  `deduct_xp`, `add_chore`, `update_chore`, `retire_chore`, `add_member`,
  and `set_member` are for a manager. The addon does not know who calls, so
  the README shows two `joshua.yaml` entries on one upstream, each with its
  own `allow` and `tools` filter. The web UI at `/` is a
  manager view that needs `MANAGER_PIN`, and `/<slug>` is the kiosk screen
  of one member. `/` and `/api` are open, as in `pantry`. `/mcp` takes the
  bearer token. The data is in SQLite on a volume by default. Set
  `DATABASE_URL` to use Postgres. `CHORES_TZ` sets the date of the
  household, `COOLDOWN_SECONDS` stops a second completion that comes too
  soon, and `XP_PER_DOLLAR` shows a balance in dollars.
- The chart gains `persistence.existingClaim`, to mount a claim that another
  release owns.
- `vinyl` gains the tools that answer a question about the collection, and
  the tools that change it. Seven read the static bundle, so an answer needs
  no network: `vinyl_search` matches the title, the artist or the label and
  tolerates a missing "The"; `vinyl_owned` answers the question asked in a
  shop; `vinyl_details`, `vinyl_stats`, `vinyl_recent` and `vinyl_lent_out`
  report what the house has; and `vinyl_pick` chooses one record to play,
  leaving a record it suggested in the last two weeks alone while anything
  else fits. Nobody reports a play for that to work.
- Four reach Discogs, and say what is missing without a token. `vinyl_lookup`
  searches in the order of the evidence, barcode first, then catalog number,
  then artist and title, and answers with at most three candidates, each with
  the full format line, the release notes, the country and the year.
  `vinyl_label_images` answers with the disc labels as pictures, to compare
  against a photograph of the record. `vinyl_add` and `vinyl_remove` change
  the collection, and each plans first and writes only on a second call with
  `confirm`. An add marks a pressing it cannot confirm in the collection note
  and refuses a release the collection already holds; a removal asks which
  copy when the house owns two.
- Two mark a record as out with somebody without touching Discogs:
  `vinyl_lend` and `vinyl_return`. A lent record keeps its note, its shelf
  section and the date it was added, is never suggested, and the page says
  who has it.
- Four correct the filing: `vinyl_set_sort_name`, `vinyl_set_section`,
  `vinyl_set_genre` and `vinyl_corrections`. The corrections move out of the
  shelf rules file and into the database, because a mounted file is read-only
  and a tool has to be able to write one. A file that still holds an
  `overrides` block is imported one time and then ignored. Every correction
  files the records it touches again at once and writes the page, so the
  shelf is right with no sync.
- A record added, removed, lent or corrected is on the browse page at once.

- `pantry` gains `merge_items(source, target)`. It combines two tracked
  items that are the same food, for example a duplicate from a receipt. The
  purchases, consumption events, products, and aliases of the source move to
  the target. The source name becomes an alias of the target.
- `add_alias` now tells the agent to use `merge_items` when the alias is
  already a tracked item.
- `pantry`: `record_purchase` returns `possible_matches` for each item that
  it creates. These are up to three tracked items that share a significant
  word with the new name. Filler words such as "organic" and "fresh", and
  sizes, do not count. The automatic match does not change, so "almond
  milk" stays a new item and does not merge into "milk". The tool text tells
  the agent to merge each duplicate with `merge_items`, or to keep the new
  item and tell the person.
- `pantry` gains `check_items(names)`. It answers "do we have X?" For each
  name, it lists every tracked item that matches: the same name, an alias,
  or a name that holds every word of the query. Each match has its status
  and its last purchase date. One verdict for each name is `in_stock` when
  one match is in stock. Otherwise the verdict is the best status of the
  matches, or `no_match`. The agent uses it in place of `get_inventory` for
  a question about one food.

### Changed

- `tasks`, `chores`, `pantry`: each web UI has its own icon in the browser tab and
  on a phone home screen, instead of the Joshua elephant. Each is one icon in
  its own color on the Joshua navy tile: a violet checklist for tasks, green
  repeat arrows for chores, and an orange box for pantry. The app bar keeps
  the Joshua logo.
- `scripts/check_test_policy.py` and the CI test job change a dash in an
  addon directory name to an underscore in the package name, so an addon
  such as `developer-worker` gets its test policy and its coverage.
  `scripts/check_chart_version.py` also checks that a pinned `WORKER_IMAGE`
  tag in an addon's `values.yaml` or `docker-compose.yml`, or in a chart
  `ci` values file, is the chart version, and that each `.env.example`
  names the chart version. `docs/releasing.md` lists every file that a
  version change touches, and the release steps.
- The `vinyl` database gains `master_id`, `sort_artist` and `traits` on the
  albums table, and an `overrides` table. A database from an earlier version
  gains the columns when it is opened. `master_id` is what lets the addon say
  the house owns the same album in another pressing, and it fills at the next
  sync.
- `pantry`: the web UI uses the shared Joshua stylesheet (`joshua-ui.css`
  1.0.0): the app bar, the tabs, the list rows, the chips, the tables, and
  the fields. The field that records a purchase stays at the bottom of the
  inventory tab. The API and the behavior do not change.
- `chores`: the web UI uses the shared Joshua stylesheet (`joshua-ui.css`
  1.0.0), as `pantry` and `tasks` do. The manager view and the kiosk screen
  are dark only; the manager view has no light theme now. The manager view
  gets a sign-out button. The API and the behavior do not change.

### Fixed

- `pantry`: a purchase on the same day as a consumption is in stock. A
  receipt with a bare date records the purchase at 00:00 UTC, and
  `consume_items` records the current time. The status now compares the
  dates for such a purchase, so a purchase on the date of the consumption,
  or later, wins. A consumption on a later date still makes the item out of
  stock. `get_item_history` also reads the latest consumption, so its status
  agrees with `get_inventory` and the web page.
- `pantry`: a merge keeps the data of two purchases on the same date. The
  purchase of the target takes each blank field (cost, store, SKU, UPC,
  quantity) from the purchase of the source. When the two purchases hold
  different values for one field, the target keeps its value. `merge_items`
  reports the other value in `purchase_conflicts`.
- `pantry`: a merge moves the products of the source to the target. Before,
  the merge deleted them. These two fixes apply to the web page too.

## 0.1.3 - 2026-09-11

### Added

- `vinyl`, a shelf browser for a record collection kept on Discogs. A
  nightly sync reads the collection (read-only), caches the album art,
  resolves each artist's sort-name from MusicBrainz to derive the shelf
  section, reads each release's tracklist and lowest listed price, and
  writes a static bundle. A page at `/` shows the covers on a 3D shelf with
  a genre filter, search, sort orders, and a detail view that names the
  shelf section and lists the tracks. The facet list and the special sections after Z
  come from a JSON file the operator keeps. One MCP tool, `vinyl_status`.
  `/`, `/bundle`, `/art`, and `/api/status` are open; `/mcp` takes the
  bearer token.

## 0.1.2

### Added

- `pantry` serves its old family web UI at `/` and the REST API it needs at
  `/api/*`, from the same container and port as `/mcp`. `/` and `/api` are
  open, no bearer token -- the same posture the old family UI had; a
  deployer gates access with the ingress or the docker network. `/mcp` and
  `/healthz` keep their existing behavior unchanged.

## 0.1.1

### Fixed

- The chart sets `fsGroup: 1000` on the pod, so an addon with persistence can
  write its volume. Without it, a PersistentVolumeClaim mounts root-owned and
  an addon that stores data (pantry) cannot open its database.

## 0.1.0 - 2026-09-01

### Added

- `pantry`, a receipt-first grocery pantry addon. `record_purchase` turns a
  receipt into pantry state; 16 tools cover inventory status, purchase
  history, price stats, preferred products, aliases, and a bulk `import_data`
  path for a first-time load from another system. SQLite by default, on a
  named volume; set `DATABASE_URL` to use Postgres instead.
- CI: a `postgres:16` service in the test job, so an addon whose tests need
  Postgres (marked `@pytest.mark.integration`) can run them there. An addon
  with none, such as `hello`, is unaffected.

## 0.0.1 - 2026-09-01

The first release.

### Added

- `hello`, the placeholder addon. One container, one MCP tool, over
  streamable HTTP. Use it as the pattern for a new addon.
- A `docker-compose.yml` and `.env.example` for each addon, plus a root
  `Makefile` (`make up ADDON=<name>`, `up-dev`, `down`, `logs`, `ps`) that
  runs any addon from its own compose files.
- `charts/joshua-addon`, one generic Helm chart for every addon. A person
  installs it once for each addon they run, with the values file of that
  addon. One Helm release and one ArgoCD Application per addon.
- CI: a lint job, a test job per addon with `--cov-fail-under=80`, and a
  chart job that renders and validates the chart against every file in
  `charts/joshua-addon/ci/`. A new addon with a `Dockerfile` joins the test
  and build matrix on its own.
- A release workflow. A `v*` tag builds every addon image, for `linux/amd64`
  and `linux/arm64`, packages the chart, and attaches both to a release. The
  chart version, the chart `appVersion`, and every addon image tag are the
  same string.
