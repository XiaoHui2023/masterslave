from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import time
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

from .executor import Executor, SubprocessExecutor
from .ids import new_id
from .log_files import MIB, append_lifecycle
from .models import (
    TERMINAL_STATES,
    StopAction,
    StopStrategy,
    TaskCreate,
    TaskRecord,
    TaskState,
    TaskStatus,
    freeze_command_working_directory,
    resolve_source_files,
)
from .settings import LoggingSettings, RetentionSettings
from .storage import Store
from .task_environment import cleanup_environment_probes
from .terminal_windows import terminal_window

logger = logging.getLogger(__name__)
TASK_PAGE_SIZE = 10_000


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _elapsed(task: TaskRecord) -> float | None:
    if task.started_monotonic is None:
        return None
    current = time.monotonic()
    if current < task.started_monotonic:
        return None
    return current - task.started_monotonic


class TaskService:
    def __init__(
        self,
        root: Path,
        store: Store,
        executor: Executor,
        max_concurrency: int | None = None,
        on_terminal=None,
        retention: RetentionSettings | None = None,
        logging_settings: LoggingSettings | None = None,
        result_evaluator=None,
        working_root: Path | None = None,
    ) -> None:
        self.root, self.store, self.executor = root, store, executor
        self.working_root = (working_root or root).resolve()
        self.max_concurrency = max_concurrency
        self._scheduler: asyncio.Task[None] | None = None
        self._starters: dict[str, asyncio.Task[None]] = {}
        self._waiters: dict[str, asyncio.Task[None]] = {}
        self._interrupts: dict[str, asyncio.Task[None]] = {}
        self._interrupt_advances: dict[str, asyncio.Event] = {}
        self._wake = asyncio.Event()
        self._stopping = False
        self._on_terminal = on_terminal
        self.retention = retention or RetentionSettings()
        self.logging_settings = logging_settings or LoggingSettings()
        self._result_evaluator = result_evaluator
        self._last_cleanup = 0.0
        self._queue_cursor: tuple[str, str] | None = None

    def _all_tasks(self, states: list[TaskState | str]):
        """Iterate scheduler-owned task state without a presentation-size ceiling."""
        cursor: tuple[str, str] | None = None
        while True:
            page = self.store.list_tasks(
                states=states,
                limit=TASK_PAGE_SIZE,
                after=cursor,
                ascending=True,
            )
            if not page:
                return
            yield from page
            if len(page) < TASK_PAGE_SIZE:
                return
            tail = page[-1]
            cursor = (tail.created_at.isoformat(), tail.id)

    def submit(self, draft: TaskCreate) -> TaskRecord:
        draft = self._prepare_draft(draft)
        record = self.store.create_task(new_id(), draft)
        self._log_lifecycle(
            record,
            "task.queued",
            name=record.name,
            working_directory=record.working_directory,
            command=json.dumps(record.command, ensure_ascii=False),
        )
        name = " ".join(draft.name.split())[:160]
        logger.info("task queued task_id=%s name=%s", record.id, name)
        self._wake.set()
        return record

    def submit_batch(
        self,
        template: str,
        values: dict,
        drafts: list[TaskCreate],
        idempotency: tuple[str, str, str] | None = None,
    ) -> tuple[str, list[TaskRecord]]:
        drafts = [self._prepare_draft(draft) for draft in drafts]
        batch_id = new_id()
        task_drafts = [(new_id(), draft) for draft in drafts]
        response = {
            "batch_id": batch_id,
            "task_ids": [task_id for task_id, _draft in task_drafts],
            "count": len(task_drafts),
        }
        reservation = (*idempotency, response) if idempotency is not None else None
        records, previous = self.store.create_batch(
            batch_id, template, values, task_drafts, reservation
        )
        if previous is not None:
            return str(previous["batch_id"]), records
        for record in records:
            self._log_lifecycle(
                record,
                "task.queued",
                name=record.name,
                working_directory=record.working_directory,
                command=json.dumps(record.command, ensure_ascii=False),
                batch_id=batch_id,
            )
        logger.info(
            "batch queued batch_id=%s tasks=%s template=%s", batch_id, len(records), template
        )
        self._wake.set()
        return batch_id, records

    def _prepare_draft(self, draft: TaskCreate) -> TaskCreate:
        """Freeze a controller-root-relative cwd as an absolute task snapshot."""
        working_directory = Path(draft.working_directory)
        if not working_directory.is_absolute():
            working_directory = self.working_root / working_directory
        frozen_directory = str(working_directory.resolve())
        source_files = resolve_source_files(draft.source, frozen_directory)
        return draft.model_copy(
            update={
                "working_directory": frozen_directory,
                "command": freeze_command_working_directory(
                    draft.command, frozen_directory, draft.source
                ),
                "custom": {
                    **draft.custom,
                    **({"_source_files": source_files} if source_files else {}),
                    **(
                        {
                            "_source_invocations": [
                                {"path": path} for path in source_files
                            ]
                        }
                        if source_files
                        else {}
                    ),
                },
            }
        )

    def _terminal(self) -> None:
        if self._on_terminal:
            self._on_terminal()

    def _log_lifecycle(self, task: TaskRecord, event: str, **fields: object) -> None:
        path = self.root / "logs" / task.id / "output.log"
        try:
            append_lifecycle(
                path,
                self.logging_settings.task_file_mb * MIB,
                self.logging_settings.keep_free_mb * MIB,
                event,
                task_id=task.id,
                **fields,
            )
        except OSError:
            logger.exception("task lifecycle log could not be written task_id=%s", task.id)

    async def start(self) -> None:
        self._stopping = False
        await self.recover()
        self.maintain()
        self._scheduler = asyncio.create_task(self._loop(), name="localflow-scheduler")

    async def stop(self) -> None:
        self._stopping = True
        self._wake.set()
        if self._scheduler:
            await self._scheduler
        starters = list(self._starters.values())
        if starters:
            await asyncio.gather(*starters, return_exceptions=True)
        observers = [*self._waiters.values(), *self._interrupts.values()]
        for observer in observers:
            observer.cancel()
        if observers:
            await asyncio.gather(*observers, return_exceptions=True)

    async def shutdown_all(self, timeout_seconds: float = 60) -> None:
        """Stop every queued/running task and verify that no process tree remains."""
        # Close the launch side of the lifecycle before taking the shutdown
        # snapshot.  A task already handed to systemd-run must finish that
        # ownership transfer before cleanup starts; otherwise its unit could
        # appear after the final cgroup check.
        self._stopping = True
        self._wake.set()
        if self._scheduler:
            await self._scheduler
        starters = list(self._starters.values())
        if starters:
            await asyncio.gather(*starters, return_exceptions=True)
        active_states = [
            TaskState.QUEUED,
            TaskState.STARTING,
            TaskState.RUNNING,
            TaskState.STOPPING,
        ]
        # Drain in pages. A controller can have substantially more queued
        # records than running slots, and shutdown must not strand records
        # beyond the first storage page.
        interruptible_states = [TaskState.QUEUED, TaskState.STARTING, TaskState.RUNNING]
        while True:
            batch = self.store.list_tasks(
                states=interruptible_states, limit=10_000, ascending=True
            )
            if not batch:
                break
            for task in batch:
                await self.interrupt(task.id)
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            remaining = list(self._all_tasks(active_states))
            if not remaining:
                return
            await asyncio.sleep(0.1)
        remaining = list(self._all_tasks(active_states))
        forced_sequences = []
        for task in remaining:
            sequence = self._interrupts.get(task.id)
            if sequence is not None:
                sequence.cancel()
                forced_sequences.append(sequence)
        if forced_sequences:
            await asyncio.gather(*forced_sequences, return_exceptions=True)
        for task in remaining:
            logger.warning("shutdown force cleanup task_id=%s", task.id)
            self.store.transition(
                task.id,
                [TaskState.STARTING, TaskState.RUNNING, TaskState.STOPPING],
                TaskState.STOPPING,
                interrupt_stage="sigkill",
            )
            await self.executor.interrupt(task.id, "sigkill")
        for task in remaining:
            await self._confirm_forced_exit(task.id)

    async def recover(self) -> None:
        boot_id = None
        try:
            boot_id = str(UUID(Path("/proc/sys/kernel/random/boot_id").read_text().strip()))
        except (OSError, ValueError) as exc:
            if os.name != "nt":
                logger.warning("Host boot ID unavailable; inspecting actual task owners: %s", exc)
        marker = self.root / "runtime" / "host-boot.json"
        previous_boot = None
        if marker.exists():
            try:
                payload = json.loads(marker.read_text())
                if not isinstance(payload, dict) or payload.get("version") != 1:
                    raise ValueError("unknown host boot receipt version")
                previous_boot = str(UUID(str(payload["boot_id"])))
            except (OSError, ValueError, KeyError, TypeError):
                logger.warning("Invalid host boot receipt; inspecting actual task owners")
        host_restarted = boot_id is not None and previous_boot is not None and boot_id != previous_boot
        # Recovery follows every persisted owner, independent of today's
        # optional admission limit and of the storage page size.
        for task in self._all_tasks(["starting", "running", "stopping"]):
            if host_restarted:
                self.store.transition(
                    task.id,
                    [TaskState.STARTING, TaskState.RUNNING, TaskState.STOPPING],
                    TaskState.LOST,
                    ended_at=_now(),
                    elapsed_seconds=None,
                )
                self.store.append_event(task.id, "task.host_restarted", {
                    "previous_boot_id": previous_boot, "boot_id": boot_id,
                })
                self._terminal()
                continue
            completed_code = await self.executor.completed_code(task.id)
            running = await self.executor.is_running(task)
            if completed_code is not None and not running:
                state = TaskState.SUCCEEDED if completed_code == 0 else TaskState.FAILED
                if task.interrupt_stage:
                    state = TaskState.CANCELLED
                status_override, custom = await asyncio.to_thread(
                    self._evaluate_result, task, completed_code
                )
                log = self.root / "logs" / task.id / "output.log"
                self.store.transition(
                    task.id,
                    [TaskState.STARTING, TaskState.RUNNING, TaskState.STOPPING],
                    state,
                    ended_at=_now(),
                    exit_code=completed_code,
                    log_size=log.stat().st_size if log.exists() else 0,
                    elapsed_seconds=_elapsed(task),
                    status_override=status_override,
                    custom_json=json.dumps(custom, ensure_ascii=False),
                )
                self._terminal()
            elif running:
                self._waiters[task.id] = asyncio.create_task(self._wait(task.id))
                if task.interrupt_stage:
                    self._start_interrupt(task, 20, 10)
            elif task.interrupt_stage == "sigkill":
                self.store.transition(
                    task.id,
                    [TaskState.STARTING, TaskState.RUNNING, TaskState.STOPPING],
                    TaskState.CANCELLED,
                    ended_at=_now(),
                    exit_code=137,
                    elapsed_seconds=_elapsed(task),
                )
                self._terminal()

            else:
                self.store.transition(
                    task.id,
                    [TaskState.STARTING, TaskState.RUNNING, TaskState.STOPPING],
                    TaskState.LOST,
                    ended_at=_now(),
                )
                self._terminal()

        if boot_id is not None:
            marker.parent.mkdir(parents=True, exist_ok=True)
            temporary = marker.with_suffix(".tmp")
            temporary.write_text(json.dumps({"version": 1, "boot_id": boot_id}), encoding="ascii")
            os.chmod(temporary, 0o600)
            os.replace(temporary, marker)

    async def _loop(self) -> None:
        while not self._stopping:
            if time.monotonic() - self._last_cleanup >= self.retention.cleanup_interval_seconds:
                self.maintain()
            await self._schedule()
            with suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), 0.5)
            self._wake.clear()

    def maintain(self, now: datetime | None = None) -> dict[str, int]:
        cleanup_environment_probes(self.root)
        now = now or datetime.now(UTC)
        task_before = (now - timedelta(days=self.retention.task_days)).isoformat()
        event_before = task_before
        deleted_ids = self.store.purge_retention(
            tasks_before=task_before,
            events_before=event_before,
            idempotency_before=event_before,
        )
        logs_root = (self.root / "logs").resolve()
        logs_root.mkdir(parents=True, exist_ok=True)
        removed = 0
        for task_id in set(deleted_ids):
            task_log = (logs_root / task_id).resolve()
            if task_log.parent == logs_root and task_log.is_dir():
                shutil.rmtree(task_log)
                removed += 1
                self.store.set_log_size(task_id, 0)
        total_limit = self.logging_settings.task_total_mb * MIB
        task_directories = [
            path for path in logs_root.iterdir() if path.is_dir() and path.name != "service"
        ]
        total_size = sum(
            file.stat().st_size
            for directory in task_directories
            for file in directory.rglob("*")
            if file.is_file()
        )
        for task_id in self.store.terminal_task_ids_oldest():
            if total_size <= total_limit:
                break
            task_log = (logs_root / task_id).resolve()
            if task_log.parent != logs_root or not task_log.is_dir():
                continue
            size = sum(file.stat().st_size for file in task_log.rglob("*") if file.is_file())
            if not self.store.purge_terminal_task(task_id):
                continue
            shutil.rmtree(task_log)
            total_size -= size
            removed += 1
            deleted_ids.append(task_id)
        instances = (self.root / "runtime" / "instances").resolve()
        for task_id in set(deleted_ids):
            if os.name != "nt":
                from .control import control_socket_path

                control_socket_path(self.root, task_id).unlink(missing_ok=True)
            for suffix in (".json", ".exit", ".sock", ".env.json"):
                candidate = (instances / f"{task_id}{suffix}").resolve()
                if candidate.parent == instances:
                    candidate.unlink(missing_ok=True)
        from .runtime_cache import collect_runtime_cache

        collect_runtime_cache(self.root)
        self._last_cleanup = time.monotonic()
        logger.debug(
            "retention complete tasks=%s log_directories=%s task_log_bytes=%s",
            len(deleted_ids),
            removed,
            total_size,
        )
        return {"tasks": len(deleted_ids), "log_directories": removed}

    async def _schedule(self) -> None:
        active = self._all_tasks(["starting", "running", "stopping"])
        capacity = self.max_concurrency
        holders: dict[str, list[str]] = {}
        for task in active:
            if capacity is not None:
                capacity -= 1
            for key in task.mutex_keys:
                holders.setdefault(key, []).append(task.id)
        held = set(holders)
        if capacity is not None:
            capacity = max(0, capacity)
        if capacity == 0:
            return
        # Unlimited admission still uses bounded pages so a large backlog
        # cannot monopolize the controller event loop. The cursor advances and
        # the next scheduler tick continues immediately through the backlog.
        scan_limit = (
            TASK_PAGE_SIZE
            if capacity is None
            else min(TASK_PAGE_SIZE, max(500, capacity * 4))
        )
        queued = self.store.list_tasks(
            states=["queued"],
            limit=scan_limit,
            after=self._queue_cursor,
            ascending=True,
        )
        if not queued and self._queue_cursor is not None:
            self._queue_cursor = None
            queued = self.store.list_tasks(
                states=["queued"], limit=scan_limit, ascending=True
            )
        last_scanned: TaskRecord | None = None
        scanned_all = True
        for task in queued:
            if capacity == 0:
                scanned_all = False
                break
            last_scanned = task
            if held.intersection(task.mutex_keys):
                blocked_keys = sorted(held.intersection(task.mutex_keys))
                blockers = [owner for key in task.mutex_keys for owner in holders.get(key, [])]
                self.store.set_blocked_by(task.id, blockers, blocked_keys)
                continue
            self.store.set_blocked_by(task.id, [], [])
            if self.store.transition(
                task.id,
                [TaskState.QUEUED],
                TaskState.STARTING,
                started_at=_now(),
                started_monotonic=time.monotonic(),
            ):
                for key in task.mutex_keys:
                    holders.setdefault(key, []).append(task.id)
                held.update(task.mutex_keys)
                starter = asyncio.create_task(self._start(task.id), name=f"task-start-{task.id}")
                self._starters[task.id] = starter
                starter.add_done_callback(
                    lambda _finished, task_id=task.id: self._starters.pop(task_id, None)
                )
                if capacity is not None:
                    capacity -= 1
        if last_scanned is not None:
            self._queue_cursor = (last_scanned.created_at.isoformat(), last_scanned.id)
        if scanned_all and len(queued) < scan_limit:
            self._queue_cursor = None

    async def _start(self, task_id: str) -> None:
        task = self.store.get_task(task_id)
        self._log_lifecycle(task, "task.starting", backend=type(self.executor).__name__)
        try:
            result = await self.executor.start(task, self.root / "logs" / task.id / "output.log")
        except Exception as exc:
            logger.error("task failed to start task_id=%s", task.id)
            logger.debug("task start exception task_id=%s", task.id, exc_info=True)
            self.store.append_event(task.id, "task.start_error", {"error": str(exc)})
            self._log_lifecycle(
                task,
                "task.start_failed",
                error=f"{type(exc).__name__}: {exc}",
            )
            log = self.root / "logs" / task.id / "output.log"
            self.store.transition(
                task.id,
                [TaskState.STARTING],
                TaskState.FAILED,
                ended_at=_now(),
                exit_code=127,
                log_size=log.stat().st_size if log.exists() else 0,
                elapsed_seconds=_elapsed(task),
            )
            self._terminal()
            self._wake.set()
            return
        self.store.transition(
            task.id,
            [TaskState.STARTING],
            TaskState.RUNNING,
            pid=result.pid,
            executor_ref=result.reference,
        )
        logger.info("task started task_id=%s", task.id)
        self._waiters[task.id] = asyncio.create_task(self._wait(task.id))

    async def _wait(self, task_id: str) -> None:
        try:
            failures = 0
            while True:
                try:
                    code = await self.executor.wait(task_id)
                    break
                except Exception as exc:
                    failures += 1
                    logger.error(
                        "task result could not be collected; checking ownership "
                        "task_id=%s attempt=%s",
                        task_id,
                        failures,
                    )
                    logger.debug("task wait exception task_id=%s", task_id, exc_info=True)
                    self.store.append_event(
                        task_id,
                        "task.wait_error",
                        {"attempt": failures, "error": str(exc)},
                    )
                    current = self.store.get_task(task_id)
                    try:
                        running = await self.executor.is_running(current)
                        completed = await self.executor.completed_code(task_id)
                    except Exception as probe_exc:
                        self.store.append_event(
                            task_id,
                            "task.wait_probe_error",
                            {"attempt": failures, "error": str(probe_exc)},
                        )
                        running, completed = True, None
                    if completed is not None and not running:
                        code = completed
                        break
                    if not running:
                        self.store.transition(
                            task_id,
                            [TaskState.RUNNING, TaskState.STARTING, TaskState.STOPPING],
                            TaskState.LOST,
                            ended_at=_now(),
                            elapsed_seconds=_elapsed(current),
                        )
                        self._terminal()
                        return
                    self.store.append_event(
                        task_id,
                        "task.wait_retry",
                        {"attempt": failures, "process_tree_running": True},
                    )
                    await asyncio.sleep(min(0.25 * failures, 2.0))
            task = self.store.get_task(task_id)
            if task.state in TERMINAL_STATES:
                return
            state = TaskState.SUCCEEDED if code == 0 else TaskState.FAILED
            if task.interrupt_stage:
                state = TaskState.CANCELLED
            status_override, custom = await asyncio.to_thread(self._evaluate_result, task, code)
            log = self.root / "logs" / task_id / "output.log"
            self.store.transition(
                task_id,
                [TaskState.RUNNING, TaskState.STARTING, TaskState.STOPPING],
                state,
                ended_at=_now(),
                exit_code=code,
                log_size=log.stat().st_size if log.exists() else 0,
                elapsed_seconds=_elapsed(task),
                status_override=status_override,
                custom_json=json.dumps(custom, ensure_ascii=False),
            )
            logger.info("task finished task_id=%s state=%s exit_code=%s", task_id, state, code)
            self._terminal()
        finally:
            self._waiters.pop(task_id, None)
            self._wake.set()

    def _evaluate_result(self, task: TaskRecord, code: int):
        if task.interrupt_stage or not self._result_evaluator:
            return None, task.custom
        try:
            evaluated = self._result_evaluator(
                task.model_copy(update={"exit_code": code}),
                {"root": str(self.working_root)},
            )
            if evaluated and code != 0 and evaluated[0].tone == "success":
                status, custom = evaluated
                return (
                    TaskStatus(key="execution_failed", label="进程失败", tone="danger", finished=True),
                    {**custom, "reported_result_status": status.model_dump()},
                )
            return evaluated if evaluated else (None, task.custom)
        except Exception as exc:
            logger.error("plugin result evaluation failed task_id=%s error=%s", task.id, exc)
            self.store.append_event(task.id, "task.result_evaluation_error", {"error": str(exc)})
            return (
                TaskStatus(key="evaluation_error", label="结果解析失败", tone="danger", finished=True),
                {**task.custom, "result_evaluation_error": str(exc)},
            )

    async def interrupt(
        self, task_id: str, sigint_grace: float = 20, sigterm_grace: float = 10
    ) -> TaskRecord:
        task = self.store.get_task(task_id)
        if task.state == TaskState.QUEUED:
            logger.info("queued task cancelled task_id=%s", task_id)
            self.store.transition(
                task_id,
                [TaskState.QUEUED],
                TaskState.CANCELLED,
                ended_at=_now(),
                interrupt_stage="queued",
            )
            self._terminal()
        elif (
            task.state in {TaskState.STARTING, TaskState.RUNNING}
            and task_id not in self._interrupts
        ):
            if task.stop is None:
                self.store.snapshot_stop(
                    task_id,
                    StopStrategy(
                        actions=[
                            StopAction(
                                type="signal", signal="SIGINT", timeout_seconds=sigint_grace
                            ),
                            StopAction(
                                type="signal", signal="SIGTERM", timeout_seconds=sigterm_grace
                            ),
                        ]
                    ),
                )
                task = self.store.get_task(task_id)
            self.store.transition(
                task_id,
                [TaskState.STARTING, TaskState.RUNNING],
                TaskState.STOPPING,
                interrupt_stage="requested",
            )
            task = self.store.get_task(task_id)
            self._start_interrupt(task, sigint_grace, sigterm_grace)
            logger.info("task stop requested task_id=%s", task_id)
        elif task_id in self._interrupt_advances:
            self._interrupt_advances[task_id].set()
            self.store.append_event(task_id, "task.interrupt_advanced", {})
            logger.info("task stop advanced task_id=%s", task_id)
        return self.store.get_task(task_id)

    def _start_interrupt(self, task: TaskRecord, sigint_grace: float, sigterm_grace: float) -> None:
        advance = asyncio.Event()
        self._interrupt_advances[task.id] = advance
        self._interrupts[task.id] = asyncio.create_task(
            self._interrupt_sequence(task.id, sigint_grace, sigterm_grace, advance)
        )

    async def _interrupt_sequence(
        self,
        task_id: str,
        sigint_grace: float,
        sigterm_grace: float,
        advance: asyncio.Event,
    ) -> None:
        try:
            task = self.store.get_task(task_id)
            actions = (
                task.stop.actions
                if task.stop
                else [
                    StopAction(type="signal", signal="SIGINT", timeout_seconds=sigint_grace),
                    StopAction(type="signal", signal="SIGTERM", timeout_seconds=sigterm_grace),
                ]
            )
            start_index = self._interrupted_action_index(task.interrupt_stage)
            for index, action in enumerate(actions[start_index:], start=start_index):
                current = self.store.get_task(task_id)
                if current.state in TERMINAL_STATES:
                    return
                stage = f"stop:{index}:{action.type}"
                self.store.transition(
                    task_id,
                    [TaskState.STARTING, TaskState.RUNNING, TaskState.STOPPING],
                    TaskState.STOPPING,
                    interrupt_stage=stage,
                )
                log_path = self.root / "logs" / task_id / "output.log"
                offset = log_path.stat().st_size if log_path.exists() else 0
                try:
                    remaining = await self._apply_stop_action(current, action)
                except Exception as exc:
                    logger.exception("task stop action failed task_id=%s stage=%s", task_id, stage)
                    self.store.append_event(task_id, "task.stop_action_error", {
                        "stage": stage, "error": f"{type(exc).__name__}: {exc}",
                    })
                    self._log_lifecycle(current, "task.stop_action_error", stage=stage, error=str(exc))
                    continue
                await self._wait_stop_action(task_id, action, offset, advance, remaining)
            current = self.store.get_task(task_id)
            # systemd may need one scheduler tick to publish the exit file and
            # empty the control group after the last graceful action returned.
            for _ in range(10):
                if current.state in TERMINAL_STATES:
                    return
                await asyncio.sleep(0.05)
                current = self.store.get_task(task_id)
            if current.state not in TERMINAL_STATES:
                logger.warning("task stop escalated to force cleanup task_id=%s", task_id)
                self.store.transition(
                    task_id,
                    [TaskState.STARTING, TaskState.RUNNING, TaskState.STOPPING],
                    TaskState.STOPPING,
                    interrupt_stage="sigkill",
                )
                await self.executor.interrupt(task_id, "sigkill")
                await self._confirm_forced_exit(task_id)
        finally:
            self._interrupts.pop(task_id, None)
            self._interrupt_advances.pop(task_id, None)

    @staticmethod
    def _interrupted_action_index(stage: str | None) -> int:
        if not stage or not stage.startswith("stop:"):
            return 0
        try:
            return max(0, int(stage.split(":", 2)[1]))
        except (ValueError, IndexError):
            return 0

    async def _apply_stop_action(self, task: TaskRecord, action: StopAction) -> float:
        started = time.monotonic()
        if action.type == "signal":
            stage = "sigint" if action.signal == "SIGINT" else "sigterm"
            await self.executor.interrupt(task.id, stage)
        elif action.type == "input":
            await self.executor.write(task.id, action.data.encode())
        else:
            helper = SubprocessExecutor(
                self.logging_settings.task_file_mb * MIB,
                self.logging_settings.keep_free_mb * MIB,
            )
            helper_task = task.model_copy(update={"command": action.command, "custom": {}})
            await helper.start(
                helper_task, self.root / "logs" / task.id / "stop-actions.log"
            )
            waiter = asyncio.create_task(helper.wait(task.id))
            try:
                await asyncio.wait_for(asyncio.shield(waiter), timeout=action.timeout_seconds)
            except (TimeoutError, asyncio.CancelledError) as exc:
                await helper.interrupt(task.id, "sigkill")
                await asyncio.shield(waiter)
                if isinstance(exc, asyncio.CancelledError):
                    raise
        return max(0, action.timeout_seconds - (time.monotonic() - started))

    async def _wait_stop_action(
        self,
        task_id: str,
        action: StopAction,
        offset: int,
        advance: asyncio.Event,
        timeout_seconds: float,
    ) -> None:
        now = time.monotonic()
        deadline = now + timeout_seconds
        elapsed_in_apply = max(0.0, action.timeout_seconds - timeout_seconds)
        hard_deadline = (
            now + max(0.0, action.max_timeout_seconds - elapsed_in_apply)
            if action.max_timeout_seconds is not None
            else deadline
        )
        needle = action.output_contains.encode() if action.output_contains else None
        tail = b""
        advance.clear()
        while time.monotonic() < min(deadline, hard_deadline):
            if self.store.get_task(task_id).state in TERMINAL_STATES:
                return
            if advance.is_set():
                advance.clear()
                return
            if needle or action.extend_timeout_on_output:
                chunk, offset = self.read_log(task_id, offset, 65536)
                if chunk:
                    if action.extend_timeout_on_output:
                        deadline = min(
                            time.monotonic() + action.timeout_seconds,
                            hard_deadline,
                        )
                    if needle:
                        tail = (tail + chunk)[-max(len(needle) * 2, 1024) :]
                        if needle in tail:
                            return
            await asyncio.sleep(0.05)

    async def _confirm_forced_exit(self, task_id: str) -> None:
        """Keep ownership until the real process tree is gone; never report a guessed exit."""
        attempt = 0
        while True:
            current = self.store.get_task(task_id)
            if current.state in TERMINAL_STATES:
                return
            await asyncio.sleep(min(2.0 + attempt, 10.0))
            current = self.store.get_task(task_id)
            if current.state in TERMINAL_STATES:
                return
            try:
                running = await self.executor.is_running(current)
                completed = await self.executor.completed_code(task_id)
            except Exception as exc:
                self.store.append_event(
                    task_id,
                    "task.exit_confirmation_error",
                    {"attempt": attempt + 1, "error": str(exc)},
                )
                running, completed = True, None
            if completed is not None and not running:
                log = self.root / "logs" / task_id / "output.log"
                if self.store.transition(
                    task_id,
                    [TaskState.STOPPING],
                    TaskState.CANCELLED,
                    ended_at=_now(),
                    exit_code=completed,
                    log_size=log.stat().st_size if log.exists() else 0,
                    elapsed_seconds=_elapsed(current),
                ):
                    logger.info(
                        "forced task exit confirmed task_id=%s exit_code=%s", task_id, completed
                    )
                    self._terminal()
                    self._wake.set()
                return
            attempt += 1
            self.store.append_event(
                task_id,
                "task.force_cleanup_retry",
                {"attempt": attempt, "process_tree_running": running},
            )
            logger.error(
                "task process tree still awaiting confirmed exit task_id=%s attempt=%s",
                task_id,
                attempt,
            )
            await self.executor.interrupt(task_id, "sigkill")

    def read_log(self, task_id: str, offset: int = 0, limit: int = 262144) -> tuple[bytes, int]:
        self.store.get_task(task_id)
        path = self.root / "logs" / task_id / "output.log"
        if not path.exists():
            return b"", offset
        with path.open("rb") as stream:
            stream.seek(max(offset, 0))
            data = stream.read(min(max(limit, 1), 1048576))
            return data, stream.tell()

    def terminal_window(self, task_id: str, start: int, end: int, columns: int = 80,
                        direction: str = "tail", hit: int | None = None) -> dict[str, int]:
        self.store.get_task(task_id)
        return terminal_window(self.root / "logs" / task_id / "output.log",
                               start, end, columns, direction, hit)

    def search_log(
        self,
        task_id: str,
        query: str,
        *,
        max_results: int = 200,
        timeout_seconds: float = 14.0,
    ) -> dict[str, object]:
        self.store.get_task(task_id)
        if not query:
            return {"items": [], "truncated": False}
        # Search is deliberately literal and case-insensitive.  Terminal users
        # need a compact find field, not a second regular-expression language.
        pattern = re.compile(re.escape(query), re.IGNORECASE)
        path = self.root / "logs" / task_id / "output.log"
        if not path.exists():
            return {"items": [], "truncated": False}
        items: list[dict[str, object]] = []
        overlap = b""
        absolute = 0
        lines_seen = 0
        deadline = time.monotonic() + timeout_seconds
        with path.open("rb") as stream:
            # A live producer must not extend this scan indefinitely. Search
            # the size observed on open; a later search sees later output.
            remaining = os.fstat(stream.fileno()).st_size
            while remaining and (raw := stream.read(min(1024 * 1024, remaining))):
                remaining -= len(raw)
                if time.monotonic() >= deadline:
                    raise TimeoutError("log search timed out")
                combined = overlap + raw
                # Surrogate escape preserves each undecodable input byte. A
                # replacement character re-encodes to three bytes and corrupts
                # every later archive offset on that block.
                text = combined.decode("utf-8", errors="surrogateescape")
                overlap_lines = overlap.count(b"\n")
                for match in pattern.finditer(text):
                    if time.monotonic() >= deadline:
                        raise TimeoutError("log search timed out")
                    before = text[: match.start()]
                    through = text[: match.end()]
                    relative = len(before.encode("utf-8", errors="surrogateescape")) - len(overlap)
                    relative_end = len(through.encode("utf-8", errors="surrogateescape")) - len(overlap)
                    # A hit wholly inside the overlap was already reported. A hit
                    # crossing the block boundary belongs to this block and must
                    # not be discarded.
                    if relative_end <= 0:
                        continue
                    if len(items) >= max_results:
                        return {"items": items, "truncated": True}
                    left = max(text.rfind("\n", 0, match.start()) + 1, match.start() - 160)
                    right_break = text.find("\n", match.end())
                    right = min(
                        len(text) if right_break < 0 else right_break,
                        match.end() + 240,
                    )
                    items.append(
                        {
                            "offset": max(0, absolute + relative),
                            "line": lines_seen - overlap_lines + before.count("\n") + 1,
                            "preview": text[left:right].encode(
                                "utf-8", errors="surrogateescape"
                            ).decode("utf-8", errors="replace").rstrip("\r")[:400],
                        }
                    )
                lines_seen += raw.count(b"\n")
                absolute += len(raw)
                overlap = combined[-4096:]
        return {"items": items, "truncated": False}

    async def write_terminal(self, task_id: str, data: bytes) -> bool:
        task = self.store.get_task(task_id)
        if task.state not in {TaskState.STARTING, TaskState.RUNNING, TaskState.STOPPING}:
            return False
        return await self.executor.write(task_id, data)

    async def resize_terminal(self, task_id: str, rows: int, cols: int) -> bool:
        task = self.store.get_task(task_id)
        if task.state not in {TaskState.STARTING, TaskState.RUNNING, TaskState.STOPPING}:
            return False
        if not (2 <= rows <= 1000 and 2 <= cols <= 1000):
            return False
        return await self.executor.resize(task_id, rows, cols)
