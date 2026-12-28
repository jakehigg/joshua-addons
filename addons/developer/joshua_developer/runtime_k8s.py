"""The Kubernetes runtime: one Job for each task, in the manager's namespace.

The manager calls the Kubernetes API with its ServiceAccount. The chart's
``rbac`` block gives it a Role in its own namespace: create, read, and delete
Jobs, read pods, and read pod logs.

A worker pod gets the same five variables as a Docker worker, and nothing
else:

    TASK_ID          the task id
    MANAGER_URL      http://<MANAGER_HOST>:8001
    GIT_PROXY_URL    http://task:<TASK_TOKEN>@<MANAGER_HOST>:8002
    TASK_TOKEN       the task token
    MANAGER_GRACE_S  worker.manager_grace

On Kubernetes, ``MANAGER_HOST`` is the name of the manager's Service, which
is the Helm release name. With ``packages.enabled`` in developer.yaml, the
pod also gets the three proxy variables of the package proxy, and the
``worker.env`` block of developer.yaml adds the variables of another worker
image (see ``runtime_docker``).

The container pulls its image with ``WORKER_IMAGE_PULL_POLICY``, which is
``IfNotPresent`` by default.

The pod runs as uid 1000 with no Linux capabilities, no privilege
escalation, and a read-only root file system. ``/work`` and ``/tmp`` are
emptyDir volumes, each with the ``sizeLimit`` ``worker.disk``, and the
container has the ``ephemeral-storage`` limit ``worker.disk``. With
``WORKER_WORK_CLAIM``, ``/work`` is instead the directory of the task on that
claim (``subPath`` = the task id), which the manager makes before the Job
starts, so the commits of the worker stay when the pod goes. The pod gets
no ServiceAccount token and no Service variables. The chart's
``networkPolicy`` block limits where it can connect.

After a manager restart, ``reattach`` finds the Job of an active task by its
name and its task label, and a new supervisor watches it. ``remove_orphans``
then deletes the Jobs that no supervisor watches. ``stop`` finds the Job of
one task by its name too, deletes it, and waits until its pod is gone.

A supervisor reads the Job every ``poll_s`` seconds. When the Job ends and
the task has no report, it records the report that the worker wrote to its
log (``unsent report``), else a ``failed`` report with the end of the pod
log. When the deadline passes, it deletes the Job, waits until its pod
is gone, and then, if no report came, records ``timed_out``: the worker
cannot push after the status is final. The deadline is the same as on
Docker: from the time the worker read its brief, the persona timeout, plus a
grace time, plus the time the worker waited for answers
(``runtime.Deadline``). A worker that has not read its brief
``WORKER_START_GRACE_S`` seconds after the Job starts (a slow or failed image
pull) is deleted the same way, and its task fails. The Job's
``activeDeadlineSeconds`` is the hard cap, ``timeout_s + ask_wait_s + grace +
WORKER_START_GRACE_S``, so Kubernetes stops the pod if the manager cannot.
When the supervisor ends, it deletes the Job: the log tail is in the report,
and a finished Job has no other use. ``ttlSecondsAfterFinished`` removes a
Job that no supervisor deletes.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from kubernetes import client as k8s_client
from kubernetes import config as k8s_config
from kubernetes.client.exceptions import ApiException

from joshua_developer.config import Settings
from joshua_developer.log import get_logger
from joshua_developer.runtime import (
    Deadline,
    Report,
    Reporter,
    no_start_report,
    unsent_report,
    worker_name,
)
from joshua_developer.runtime_docker import (
    GRACE_S,
    LABEL,
    LABEL_VALUE,
    LOG_TAIL_CHARS,
    POLL_S,
    TASK_LABEL,
    worker_environment,
)
from joshua_developer.store import utcnow

logger = get_logger("joshua_developer.runtime_k8s")

NAME_LABEL = "app.kubernetes.io/name"
NAME_VALUE = "joshua-addon-developer-worker"
SELECTOR = f"{LABEL}={LABEL_VALUE},{NAME_LABEL}={NAME_VALUE}"
TTL_S = 3600
LOG_TAIL_LINES = 1000
# The lines at the end of a pod log where an unsent report can be.
REPORT_TAIL_LINES = 20
WORKER_UID = 1000
SA_NAMESPACE_FILE = Path("/var/run/secrets/kubernetes.io/serviceaccount/namespace")
DEFAULT_NAMESPACE = "default"
# How long a stop waits for the pod of a deleted Job to go.
KILL_WAIT_S = 60.0
_MEMORY_UNITS = {"b": "", "k": "Ki", "m": "Mi", "g": "Gi"}


def memory_quantity(memory: str) -> str:
    """Change a Docker memory value (``2g``, ``512m``) to a Kubernetes quantity."""
    unit = memory[-1]
    if unit in _MEMORY_UNITS:
        return memory[:-1] + _MEMORY_UNITS[unit]
    return memory


def cpu_quantity(cpus: float) -> str:
    """Change a CPU count (``1.5``) to millicores (``1500m``)."""
    return f"{round(cpus * 1000)}m"


def pod_namespace(settings: Settings, namespace_file: Path = SA_NAMESPACE_FILE) -> str:
    """``POD_NAMESPACE``, else the namespace of the ServiceAccount, else ``default``."""
    if settings.pod_namespace:
        return settings.pod_namespace
    try:
        found = namespace_file.read_text(encoding="utf-8").strip()
    except OSError:
        found = ""
    return found or DEFAULT_NAMESPACE


def load_clients() -> tuple[Any, Any]:
    """The Batch and Core API clients: in-cluster config, else the kubeconfig."""
    try:
        k8s_config.load_incluster_config()
    except k8s_config.ConfigException:
        k8s_config.load_kube_config()
    return k8s_client.BatchV1Api(), k8s_client.CoreV1Api()


def job_manifest(
    settings: Settings, task: dict[str, Any], namespace: str, deadline_s: int
) -> dict[str, Any]:
    """The Job for the worker of ``task`` (the full row)."""
    labels = {NAME_LABEL: NAME_VALUE, LABEL: LABEL_VALUE, TASK_LABEL: task["task_id"]}
    limits = settings.config.worker
    quantities = {
        "memory": memory_quantity(limits.memory),
        "cpu": cpu_quantity(limits.cpus),
        "ephemeral-storage": limits.disk,
    }
    env = [{"name": k, "value": v} for k, v in worker_environment(settings, task).items()]
    pod: dict[str, Any] = {
        "restartPolicy": "Never",
        "automountServiceAccountToken": False,
        "enableServiceLinks": False,
        "securityContext": {
            "runAsNonRoot": True,
            "runAsUser": WORKER_UID,
            "fsGroup": WORKER_UID,
            "seccompProfile": {"type": "RuntimeDefault"},
        },
        "containers": [
            {
                "name": "worker",
                "image": settings.worker_image,
                "imagePullPolicy": settings.worker_image_pull_policy,
                "env": env,
                "resources": {"requests": dict(quantities), "limits": dict(quantities)},
                "securityContext": {
                    "allowPrivilegeEscalation": False,
                    "capabilities": {"drop": ["ALL"]},
                    "readOnlyRootFilesystem": True,
                },
                "volumeMounts": [
                    {"name": "work", "mountPath": "/work"},
                    {"name": "tmp", "mountPath": "/tmp"},
                ],
            }
        ],
        "volumes": [
            {"name": "work", "emptyDir": {"sizeLimit": limits.disk}},
            {"name": "tmp", "emptyDir": {"sizeLimit": limits.disk}},
        ],
    }
    if settings.worker_work_claim:
        # One directory of the claim, the one of this task, and never the
        # whole claim: a worker cannot read the work of another task.
        pod["volumes"][0] = {
            "name": "work",
            "persistentVolumeClaim": {"claimName": settings.worker_work_claim},
        }
        pod["containers"][0]["volumeMounts"][0]["subPath"] = task["task_id"]
        # The manager made the directory as uid 1000, so no recursive chown
        # of the kept checkout at each start.
        pod["securityContext"]["fsGroupChangePolicy"] = "OnRootMismatch"
    if settings.worker_image_pull_secret:
        pod["imagePullSecrets"] = [{"name": settings.worker_image_pull_secret}]
    return {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {"name": worker_name(task), "namespace": namespace, "labels": labels},
        "spec": {
            # A worker that stops is reported failed, never started again: a
            # second pod would run the model twice on one task.
            "backoffLimit": 0,
            "activeDeadlineSeconds": deadline_s,
            "ttlSecondsAfterFinished": TTL_S,
            "template": {"metadata": {"labels": dict(labels)}, "spec": pod},
        },
    }


def _job_state(job: Any) -> str | None:
    """``complete``, ``failed``, ``deadline``, or None while the Job runs."""
    status = job.status
    for condition in getattr(status, "conditions", None) or []:
        if condition.status != "True":
            continue
        if condition.type == "Failed":
            return "deadline" if condition.reason == "DeadlineExceeded" else "failed"
        if condition.type == "Complete":
            return "complete"
    if getattr(status, "failed", None):
        return "failed"
    if getattr(status, "succeeded", None):
        return "complete"
    return None


class KubernetesRuntime:
    """Start one worker Job for each task, and watch it."""

    def __init__(
        self,
        reporter: Reporter,
        settings: Settings,
        batch: Any | None = None,
        core: Any | None = None,
        namespace: str | None = None,
        grace_s: float = GRACE_S,
        poll_s: float = POLL_S,
        now: Callable[[], datetime] = utcnow,
        kill_wait_s: float = KILL_WAIT_S,
    ) -> None:
        if not settings.worker_image:
            raise ValueError("WORKER_IMAGE is required for the kubernetes runtime")
        if batch is None or core is None:
            batch, core = load_clients()
        self.reporter = reporter
        self.settings = settings
        self.batch = batch
        self.core = core
        self.namespace = namespace or pod_namespace(settings)
        self.grace_s = grace_s
        self.poll_s = poll_s
        self.now = now
        self.kill_wait_s = kill_wait_s
        self._supervisors: set[asyncio.Task[None]] = set()
        # The Job names that a supervisor of this manager watches.
        self._watched: set[str] = set()

    def _jobs(self) -> list[Any]:
        return list(
            self.batch.list_namespaced_job(namespace=self.namespace, label_selector=SELECTOR).items
        )

    def count_active(self) -> int:
        return sum(1 for job in self._jobs() if _job_state(job) is None)

    def remove_orphans(self) -> int:
        """Delete every worker Job whose task is not active. Returns the count.

        The manager calls it at start after ``reattach``: a Job of an active
        task has a supervisor again and stays. A Job of an ended task, or of
        an earlier worker of a resumed task, goes.
        """
        removed = 0
        for job in self._jobs():
            task_id = (job.metadata.labels or {}).get(TASK_LABEL, "")
            if task_id and job.metadata.name in self._watched and self.reporter.is_active(task_id):
                continue
            if self._delete(job.metadata.name):
                removed += 1
        if removed:
            logger.info({"message": "removed old workers", "count": removed})
        return removed

    def _deadline(self, task: dict[str, Any]) -> Deadline:
        config = self.settings.config
        return Deadline(
            self.reporter,
            task["task_id"],
            config.persona_of(task["persona"]).timeout_s,
            config.ask_wait_of(task["persona"]),
            self.grace_s,
            self.settings.worker_start_grace_s,
            now=self.now,
        )

    def _hard_cap_s(self, task: dict[str, Any]) -> int:
        """The Job's ``activeDeadlineSeconds``.

        ``timeout_s + ask_wait_s + grace + WORKER_START_GRACE_S``: the Job's
        clock starts before the image pull, and the task clock after it.
        """
        config = self.settings.config
        persona = config.persona_of(task["persona"])
        return int(
            persona.timeout_s
            + config.ask_wait_of(task["persona"])
            + self.grace_s
            + self.settings.worker_start_grace_s
        )

    async def start(self, task: dict[str, Any]) -> str:
        manifest = job_manifest(self.settings, task, self.namespace, max(self._hard_cap_s(task), 1))
        name = manifest["metadata"]["name"]
        await asyncio.to_thread(
            self.batch.create_namespaced_job, namespace=self.namespace, body=manifest
        )
        logger.info({"message": "worker started", "task_id": task["task_id"], "job": name})
        self._watch(task, name)
        return name

    def _watch(self, task: dict[str, Any], name: str) -> None:
        self._watched.add(name)
        job = asyncio.create_task(
            self._supervise(task["task_id"], task.get("worker_token"), name, self._deadline(task))
        )
        self._supervisors.add(job)
        job.add_done_callback(self._supervisors.discard)

    async def reattach(self, task: dict[str, Any]) -> bool:
        """Watch the Job of ``task`` again after a manager restart.

        The Job of the current worker has the name ``worker_name(task)`` and
        the task label. When it is there, running or ended, a new supervisor
        watches it: a Job that ended while the manager was away gets its
        outcome from the report in its log, or from its state.
        """
        name = worker_name(task)
        try:
            job = await asyncio.to_thread(
                self.batch.read_namespaced_job, name=name, namespace=self.namespace
            )
        except ApiException as exc:
            if exc.status == 404:
                return False
            raise
        if (job.metadata.labels or {}).get(TASK_LABEL) != task["task_id"]:
            return False
        logger.info({"message": "worker reattached", "task_id": task["task_id"], "job": name})
        self._watch(task, name)
        return True

    async def stop(self, task: dict[str, Any]) -> bool:
        """Delete the Job of ``task`` and wait for its pod to go.

        False when no Job is there. The task row is final before the stop,
        so the supervisor of the Job records no report for it.
        """
        name = worker_name(task)
        try:
            await asyncio.to_thread(
                self.batch.read_namespaced_job, name=name, namespace=self.namespace
            )
        except ApiException as exc:
            if exc.status == 404:
                return False
            raise
        await asyncio.to_thread(self._stop, name)
        self._watched.discard(name)
        logger.info({"message": "worker stopped", "task_id": task["task_id"], "job": name})
        return True

    async def _supervise(
        self, task_id: str, token: str | None, name: str, deadline: Deadline
    ) -> None:
        state: str | None = None
        # A supervisor that is cancelled, as on a manager shutdown, leaves the
        # Job: the worker runs on, and the next manager reattaches to it.
        cancelled = False
        try:
            while True:
                try:
                    job = await asyncio.to_thread(
                        self.batch.read_namespaced_job, name=name, namespace=self.namespace
                    )
                except ApiException as exc:
                    if exc.status != 404:
                        raise
                    state = "gone"
                    break
                state = _job_state(job)
                if state is not None:
                    break
                state = deadline.check()
                if state is not None:
                    logger.warning(
                        {
                            "message": "worker ran past its timeout"
                            if state == "deadline"
                            else "worker did not start in time",
                            "task_id": task_id,
                        }
                    )
                    break
                await asyncio.sleep(self.poll_s)
            if self.reporter.is_active(task_id, token):
                tail = await asyncio.to_thread(self._log_tail, name)
                report: Report | None = None
                if state in ("deadline", "no_start"):
                    # The pod goes before the report, so the worker cannot
                    # push after the status is final.
                    await asyncio.to_thread(self._stop, name)
                else:
                    report = await asyncio.to_thread(self._unsent_report, name, task_id)
                if report is not None:
                    logger.info({"message": "report read from the worker log", "task_id": task_id})
                else:
                    report = _report(state, tail, self.settings.worker_start_grace_s)
                await self.reporter.record_report(task_id, report)
        except asyncio.CancelledError:
            cancelled = True
            raise
        except Exception as exc:
            logger.error(
                {
                    "message": "the supervisor of a worker failed",
                    "task_id": task_id,
                    "error_type": type(exc).__name__,
                }
            )
        finally:
            if not cancelled:
                await asyncio.to_thread(self._delete, name)

    def _log_tail(self, name: str) -> str:
        """The last characters of the pod log of the Job ``name``, or an empty string."""
        try:
            pods = self.core.list_namespaced_pod(
                namespace=self.namespace, label_selector=f"job-name={name}"
            ).items
            if not pods:
                return ""
            text = self.core.read_namespaced_pod_log(
                name=pods[-1].metadata.name, namespace=self.namespace, tail_lines=LOG_TAIL_LINES
            )
        except ApiException:
            return ""
        return str(text or "")[-LOG_TAIL_CHARS:]

    def _unsent_report(self, name: str, task_id: str) -> Report | None:
        """The report that the worker of Job ``name`` wrote to its log, or None."""
        try:
            pods = self.core.list_namespaced_pod(
                namespace=self.namespace, label_selector=f"job-name={name}"
            ).items
            if not pods:
                return None
            text = self.core.read_namespaced_pod_log(
                name=pods[-1].metadata.name,
                namespace=self.namespace,
                tail_lines=REPORT_TAIL_LINES,
            )
        except ApiException:
            return None
        return unsent_report(str(text or ""), task_id)

    def _stop(self, name: str) -> None:
        """Delete the Job ``name`` and wait up to ``kill_wait_s`` for its pod to go."""
        self._delete(name)
        end = time.monotonic() + self.kill_wait_s
        while True:
            try:
                pods = self.core.list_namespaced_pod(
                    namespace=self.namespace, label_selector=f"job-name={name}"
                ).items
            except ApiException:
                return
            if not pods:
                return
            if time.monotonic() >= end:
                logger.warning(
                    {"message": "the pod of a stopped worker is still there", "job": name}
                )
                return
            time.sleep(min(self.poll_s, 1.0))

    def _delete(self, name: str) -> bool:
        """Delete the Job and its pod. False when the API refuses."""
        try:
            self.batch.delete_namespaced_job(
                name=name, namespace=self.namespace, propagation_policy="Background"
            )
        except ApiException as exc:
            if exc.status == 404:
                return True
            logger.warning(
                {"message": "could not delete a worker job", "job": name, "status": exc.status}
            )
            return False
        return True


def _report(state: str | None, tail: str, start_grace_s: float) -> Report:
    if state == "no_start":
        return no_start_report(start_grace_s, tail)
    if state == "deadline":
        return Report(
            status="timed_out",
            error="the worker ran past the persona timeout and sent no report",
            log=tail,
        )
    if state == "complete":
        error = "the worker exited with code 0 and sent no report"
    elif state == "gone":
        error = "the worker job was deleted before the worker sent a report"
    else:
        error = "the worker failed and sent no report"
    return Report(status="failed", error=error, log=tail)
