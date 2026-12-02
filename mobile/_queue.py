"""Serial generation queue with request coalescing.

Before this module, each share tap spawned its own background render.  Two
taps in quick succession produced two cards racing to finish, and whichever
thread happened to write last won - often the *older* request.  This queue
enforces the three properties the flow actually needs:

* **Serial** - at most one job executes at a time (``max_concurrent=1`` by
  default); the queue is FIFO.
* **Deduplicated** - if an identical request is already running or queued, a
  new submission joins it and receives the same ``SharedFuture`` instead of
  enqueuing a second render.  ``replace=True`` supersedes a *queued* job with
  the newer submission (last request wins) instead of running both.
* **Ordered results** - every submission carries a monotonically increasing
  sequence number, so callers (and the callback layer) can prove which result
  belongs to which tap even when completion order differs.

Two execution modes use the same state machine:

* ``background=True`` (default) - a single daemon worker thread drains the
  queue; ``submit`` never blocks on the render itself.
* ``background=False`` - fully deterministic/inline: jobs execute when
  ``drain()`` is called (or eagerly at submit time with ``eager=True``).
"""

from __future__ import annotations

import hashlib
import itertools
import json
import threading
import time
from collections import OrderedDict, deque

QUEUED = "queued"
RUNNING = "running"
DONE = "done"
FAILED = "failed"
CANCELLED = "cancelled"
SUPERSEDED = "superseded"


class SerialDedupError(RuntimeError):
    pass


class JobCancelled(RuntimeError):
    def __init__(self, job_id):
        self.job_id = job_id
        super().__init__(f"job {job_id!r} cancelled")


class SharedFuture:
    """A result handle shared by every submission coalesced onto one job."""

    __slots__ = ("job", "_condition", "_callbacks")

    def __init__(self, job):
        self.job = job
        self._condition = threading.Condition()
        self._callbacks = []

    @property
    def sequence(self):
        return self.job.sequence

    @property
    def cancelled(self):
        return self.job.state in (CANCELLED, SUPERSEDED)

    def done(self) -> bool:
        return self.job.state in (DONE, FAILED, CANCELLED, SUPERSEDED)

    def result(self, timeout=None):
        with self._condition:
            self._condition.wait_for(self.done, timeout=timeout)
            if self.job.state == FAILED:
                error = self.job.error
                raise error if isinstance(error, BaseException) else SerialDedupError(
                    str(error)
                )
            if self.job.state in (CANCELLED, SUPERSEDED):
                raise JobCancelled(self.job.job_id)
            if not self.done():
                raise TimeoutError(f"job {self.job.job_id} not finished")
            return self.job.result

    def exception(self, timeout=None):
        try:
            self.result(timeout=timeout)
        except JobCancelled:
            return None
        except BaseException as exc:  # noqa: BLE001
            return exc
        return None

    def add_done_callback(self, callback):
        with self._condition:
            already = self.done()
            if not already:
                self._callbacks.append(callback)
        if already:
            callback(self)
        return self

    def _notify(self):
        with self._condition:
            callbacks, self._callbacks = self._callbacks, []
            self._condition.notify_all()
        for callback in callbacks:
            try:
                callback(self)
            except Exception:
                pass

    def to_dict(self):
        return self.job.to_dict()


class _CoalesceSource:
    """Minimal stand-in for a submission that is being folded into a job."""

    __slots__ = ("waiters", "future")

    def __init__(self):
        self.waiters = 1
        self.future = SharedFuture(None)


def _merge_waiters(target, source):
    """Re-point every submission of ``source`` at ``target`` when coalescing."""

    target.waiters += source.waiters
    # Callbacks that were registered on the superseded future still need to
    # run when the surviving job finishes.
    if source.future is not None and source.future is not target.future:
        with source.future._condition:
            callbacks, source.future._callbacks = source.future._callbacks, []
        if callbacks:
            with target.future._condition:
                target.future._callbacks.extend(callbacks)
    return target.future


class SerialJob:
    __slots__ = (
        "job_id",
        "sequence",
        "key",
        "payload",
        "state",
        "result",
        "error",
        "created_at",
        "started_at",
        "finished_at",
        "waiters",
        "generation",
        "future",
        "attempts",
    )

    def __init__(self, sequence, key, payload, generation=0, job_id=None):
        self.job_id = job_id or f"job-{sequence:05d}-{key[:10]}"
        self.sequence = sequence
        self.key = key
        self.payload = payload
        self.state = QUEUED
        self.result = None
        self.error = None
        self.created_at = time.monotonic()
        self.started_at = None
        self.finished_at = None
        self.waiters = 1
        self.generation = generation
        self.future = SharedFuture(self)
        self.attempts = 0

    def duration_ms(self):
        if self.started_at is None:
            return 0.0
        end = self.finished_at if self.finished_at is not None else time.monotonic()
        return round((end - self.started_at) * 1000, 2)

    def to_dict(self):
        return {
            "job_id": self.job_id,
            "sequence": self.sequence,
            "key": self.key,
            "state": self.state,
            "waiters": self.waiters,
            "generation": self.generation,
            "attempts": self.attempts,
            "duration_ms": self.duration_ms(),
            "error": None if self.error is None else str(self.error),
        }


def make_request_key(payload) -> str:
    """Canonical hash of a request; equal payloads yield equal keys.

    Callables are rendered by their code identity (module, qualname, code
    hash and default arguments) rather than by ``repr`` - two closures created
    from the same lambda in a loop share a key, so duplicate taps coalesce,
    while genuinely different render functions stay distinct.
    """

    if isinstance(payload, str):
        raw = "str:" + payload
    elif callable(payload):
        raw = "callable:" + _callable_signature(payload)
    else:
        try:
            raw = "json:" + json.dumps(
                payload, sort_keys=True, default=repr, ensure_ascii=False
            )
        except (TypeError, ValueError):
            raw = "repr:" + repr(payload)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20]


def _callable_signature(payload) -> str:
    target = payload
    while hasattr(target, "__wrapped__"):
        target = target.__wrapped__  # unwrap functools.wraps-style decorators
    code = getattr(target, "__code__", None)
    defaults = getattr(target, "__defaults__", None)
    closure = getattr(target, "__closure__", None)
    closure_values = []
    if closure:
        for cell in closure:
            try:
                value = cell.cell_contents
            except ValueError:
                value = "<empty>"
            if isinstance(value, (str, int, float, bool, type(None))):
                closure_values.append(value)
            else:
                closure_values.append(type(value).__name__)
    parts = [
        getattr(payload, "__module__", ""),
        getattr(getattr(payload, "__func__", payload), "__qualname__", ""),
        getattr(code, "co_name", ""),
        getattr(code, "co_filename", ""),
        str(getattr(code, "co_firstlineno", "")),
        repr(defaults),
        repr(closure_values),
    ]
    return "|".join(parts)


class SerialDedupQueue:
    """FIFO, single-worker, dedup-by-key task queue with futures."""

    def __init__(self, max_concurrent=1, background=False, eager=False,
                 executor=None):
        self.max_concurrent = max(1, int(max_concurrent))
        self.executor = executor
        self._background = bool(background)
        self._eager = bool(eager)
        self._queue: "deque[SerialJob]" = deque()
        self._active: "OrderedDict[str, SerialJob]" = OrderedDict()
        self._running: list[SerialJob] = []
        self._sequence = itertools.count(0)
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._stop = False
        self._worker = None
        self._stats = {
            "submitted": 0,
            "coalesced": 0,
            "superseded": 0,
            "started": 0,
            "completed": 0,
            "failed": 0,
            "cancelled": 0,
        }
        self._history: "deque[dict]" = deque(maxlen=64)
        if self._background:
            self._ensure_worker()

    # -- worker ----------------------------------------------------------
    def _ensure_worker(self):
        with self._lock:
            if self._worker is not None and self._worker.is_alive():
                return self._worker
            self._stop = False
            self._worker = threading.Thread(
                target=self._worker_loop, name="sharecard-render-queue", daemon=True
            )
            self._worker.start()
            return self._worker

    def _worker_loop(self):
        while True:
            with self._cond:
                while not self._stop and (
                    not self._queue or len(self._running) >= self.max_concurrent
                ):
                    self._cond.wait(0.25)
                if self._stop and not self._queue:
                    return
                job = self._next_job_locked()
            if job is None:
                continue
            self._run_job(job)
        return  # pragma: no cover

    # -- submission ------------------------------------------------------
    def submit(self, payload, key=None, replace=False, job_id=None, generation=None):
        """Enqueue ``payload``; returns ``(future, created)``.

        ``created`` is False when the submission joined an existing identical
        job or superseded a queued one.  Payloads may be callables (executed
        by the worker) or plain values.
        """

        key = key if key is not None else make_request_key(payload)
        with self._cond:
            self._stats["submitted"] += 1
            existing = self._find_active_locked(key)
            notify_superseded = None
            if existing is not None:
                if existing.state == QUEUED and replace:
                    existing.state = SUPERSEDED
                    try:
                        self._queue.remove(existing)
                    except ValueError:
                        pass
                    self._active.pop(key, None)
                    self._stats["superseded"] += 1
                    notify_superseded = existing
                else:
                    _merge_waiters(existing, _CoalesceSource())
                    self._stats["coalesced"] += 1
                    if self._eager and not self._background:
                        self._cond.release()
                        try:
                            self.drain()
                        finally:
                            self._cond.acquire()
                    return existing.future, False
            sequence = next(self._sequence)
            job = SerialJob(
                sequence,
                key,
                payload,
                generation=(
                    generation
                    if generation is not None
                    else (existing.generation + 1 if existing else 0)
                ),
                job_id=job_id,
            )
            self._queue.append(job)
            self._active[key] = job
            if notify_superseded is not None:
                notify_superseded.future._notify()
            self._cond.notify_all()
            if self._background:
                self._ensure_worker()
        if self._eager and not self._background:
            self.drain()
        return job.future, True

    def _find_active_locked(self, key):
        job = self._active.get(key)
        if job is None:
            return None
        if job.state not in (QUEUED, RUNNING):
            self._active.pop(key, None)
            return None
        return job

    # -- execution -------------------------------------------------------
    def _next_job_locked(self):
        while self._queue:
            job = self._queue.popleft()
            if job.state != QUEUED:
                continue
            job.state = RUNNING
            job.started_at = time.monotonic()
            job.attempts += 1
            self._running.append(job)
            self._stats["started"] += 1
            return job
        return None

    def _run_job(self, job):
        try:
            raw = self._execute(job.payload)
            self._finish(job, DONE, result=raw)
        except BaseException as exc:  # noqa: BLE001 - recorded on the future
            self._finish(job, FAILED, error=exc)
        finally:
            with self._cond:
                self._cond.notify_all()

    def _execute(self, payload):
        if self.executor is not None:
            return self.executor(payload)
        if callable(payload):
            return payload()
        return payload

    def _finish(self, job, state, result=None, error=None):
        with self._cond:
            job.state = state
            job.result = result
            job.error = error
            job.finished_at = time.monotonic()
            try:
                self._running.remove(job)
            except ValueError:
                pass
            if self._active.get(job.key) is job:
                self._active.pop(job.key, None)
            if state == DONE:
                self._stats["completed"] += 1
            elif state == FAILED:
                self._stats["failed"] += 1
            elif state == CANCELLED:
                self._stats["cancelled"] += 1
            self._history.append(job.to_dict())
            self._cond.notify_all()
        job.future._notify()

    def _drain_locked(self):
        while len(self._running) < self.max_concurrent:
            job = self._next_job_locked()
            if job is None:
                return
            # Release the lock around user code so callbacks/submissions from
            # other threads (and re-entrant submissions) cannot deadlock.
            try:
                raw = self._execute(job.payload)
                self._finish(job, DONE, result=raw)
            except BaseException as exc:  # noqa: BLE001
                self._finish(job, FAILED, error=exc)

    # -- draining / waiting ---------------------------------------------
    def drain(self):
        """Execute every queued job (synchronous mode)."""

        if self._background:
            self.wait_idle()
            return self
        while True:
            with self._cond:
                if not self._queue:
                    return self
                job = self._next_job_locked()
            if job is None:
                return self
            self._run_job(job)

    def wait_idle(self, timeout=None):
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._cond:
            while self._queue or self._running:
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    return False
                self._cond.wait(remaining if remaining is not None else 0.25)
            return True

    @property
    def pending_count(self) -> int:
        with self._cond:
            return len(self._queue) + len(self._running)

    def is_idle(self) -> bool:
        return self.pending_count == 0

    def cancel(self, job_id=None, future=None):
        cancelled = 0
        with self._cond:
            if future is not None:
                targets = [future.job]
            elif job_id is not None:
                targets = [
                    job
                    for job in list(self._queue) + list(self._running)
                    if job.job_id == job_id
                ]
            else:
                targets = list(self._queue)
            for job in targets:
                if job.state == QUEUED:
                    job.state = CANCELLED
                    try:
                        self._queue.remove(job)
                    except ValueError:
                        pass
                    if self._active.get(job.key) is job:
                        self._active.pop(job.key, None)
                    self._stats["cancelled"] += 1
                    cancelled += 1
                    job.future._notify()
            self._cond.notify_all()
        return cancelled

    def cancel_all(self):
        return self.cancel()

    def shutdown(self):
        with self._cond:
            self._stop = True
            self._cond.notify_all()
        worker = self._worker
        if worker is not None and worker.is_alive():
            worker.join(timeout=2)

    def snapshot(self) -> dict:
        with self._cond:
            return {
                "queued": [job.to_dict() for job in self._queue],
                "running": [job.to_dict() for job in self._running],
                "stats": dict(self._stats),
                "pending": len(self._queue) + len(self._running),
                "max_concurrent": self.max_concurrent,
                "history": list(self._history),
            }

    def __len__(self):
        return self.pending_count


def submit_and_run(queue, payload, key=None, timeout=None):
    """Synchronous helper: submit, drain, return ``(result, created, job)``."""

    future, created = queue.submit(payload, key=key)
    queue.drain()
    return future.result(timeout=timeout), created, future.job


class KeyedDeduper:
    """Tiny single-flight/last-wins deduper for synchronous callers."""

    def __init__(self, max_entries=None):
        self._lock = threading.RLock()
        self._latest: "OrderedDict[str, object]" = OrderedDict()
        self._max_entries = max_entries
        self._counts = {"calls": 0, "deduped": 0, "executed": 0}

    def run(self, key: str, factory):
        with self._lock:
            self._counts["calls"] += 1
            if key in self._latest:
                self._counts["deduped"] += 1
                return self._latest[key]
        value = factory()
        with self._lock:
            self._latest[key] = value
            if self._max_entries is not None and len(self._latest) > self._max_entries:
                self._latest.popitem(last=False)
            self._counts["executed"] += 1
        return value

    def forget(self, key):
        with self._lock:
            self._latest.pop(key, None)

    def reset(self):
        with self._lock:
            self._latest.clear()

    def stats(self):
        with self._lock:
            return dict(self._counts)


__all__ = [
    "SerialDedupQueue",
    "SharedFuture",
    "SerialJob",
    "JobCancelled",
    "SerialDedupError",
    "make_request_key",
    "submit_and_run",
    "KeyedDeduper",
    "QUEUED",
    "RUNNING",
    "DONE",
    "FAILED",
    "CANCELLED",
    "SUPERSEDED",
]
