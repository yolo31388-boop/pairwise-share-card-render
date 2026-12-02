"""Callback ownership and truthful reporting.

Two related bugs share one root cause: results and analytics were dispatched
against whatever state the UI happened to have *when the callback fired*,
rather than against the request that produced them.

* ``CallbackDispatcher`` binds every asynchronous result to the request /
  generation that owns it.  A result whose generation is older than the panel
  that is currently open is dropped (``stale``), a result from a request the
  user cancelled is dropped, and a result that arrives twice is delivered
  once.  The owner of the *callback* is therefore the owner of the *request*,
  no matter what order background work completes in.

* ``ShareReporter`` derives analytics from the real terminal outcome.  The
  share panel reports one of ``completed``/``cancelled``/``failed``; the
  reporter maps surface events (``panel_opened``, ``panel_dismissed``,
  ``platform_returned``...) to a single terminal event and refuses to emit a
  success event for a cancelled share.  Every emitted event carries the
  owning request id, generation and the evidence (status) it was derived
  from, so an audit can reconstruct the chain.
"""

from __future__ import annotations

import hashlib
import itertools
import threading
import time

# Dispatcher outcomes -------------------------------------------------------
DELIVERED = "delivered"
STALE = "stale"
CANCELLED = "cancelled"
DUPLICATE = "duplicate"
ORPHAN = "orphan"
NOT_OWNER = "not_owner"

# Terminal share statuses ---------------------------------------------------
COMPLETED = "completed"
PANEL_CANCELLED = "cancelled"
SHARE_FAILED = "failed"
ABANDONED = "abandoned"

STATUS_ALIASES = {
    "success": COMPLETED,
    "succeeded": COMPLETED,
    "ok": COMPLETED,
    "done": COMPLETED,
    "shared": COMPLETED,
    "sent": COMPLETED,
    "error": SHARE_FAILED,
    "failure": SHARE_FAILED,
    "fail": SHARE_FAILED,
    "cancelled": PANEL_CANCELLED,
    "canceled": PANEL_CANCELLED,
    "cancel": PANEL_CANCELLED,
    "dismissed": PANEL_CANCELLED,
    "dismiss": PANEL_CANCELLED,
    "closed": PANEL_CANCELLED,
    "back": PANEL_CANCELLED,
    "abandoned": ABANDONED,
    "timeout": SHARE_FAILED,
}

# Surface events that may reach analytics ----------------------------------
OPEN_EVENTS = frozenset(
    {"share_panel_open", "share_panel_opened", "panel_open", "panel_opened", "open"}
)
DISMISS_EVENTS = frozenset(
    {
        "share_panel_cancel",
        "share_panel_cancelled",
        "panel_cancel",
        "panel_cancelled",
        "panel_dismissed",
        "dismissed",
        "cancelled",
        "cancel",
        "close",
        "back",
    }
)
RETURN_EVENTS = frozenset(
    {
        "platform_return",
        "platform_returned",
        "share_return",
        "app_returned",
        "resume",
        "onresume",
    }
)
SUCCESS_EVENTS = frozenset(
    {"share_success", "share_completed", "success", "shared", "completed"}
)
FAILURE_EVENTS = frozenset({"share_failed", "share_error", "error", "failed"})


def _now_ms() -> float:
    return round(time.monotonic() * 1000, 3)


class CallbackBinding:
    """One request waiting for its result."""

    __slots__ = (
        "request_id",
        "generation",
        "owner",
        "slot",
        "callback",
        "cancelled",
        "delivered",
        "created_at",
        "result",
        "outcome",
        "attempts",
    )

    def __init__(self, request_id, generation, owner, callback, slot=None):
        self.request_id = request_id
        self.generation = generation
        self.owner = owner
        self.slot = slot
        self.callback = callback
        self.cancelled = False
        self.delivered = False
        self.created_at = _now_ms()
        self.result = None
        self.outcome = None
        self.attempts = 0

    @property
    def supersedes(self) -> bool:
        """Only same-slot requests replace one another."""

        return self.slot is not None

    def to_dict(self):
        return {
            "request_id": self.request_id,
            "generation": self.generation,
            "owner": self.owner,
            "slot": self.slot,
            "cancelled": self.cancelled,
            "delivered": self.delivered,
            "outcome": self.outcome,
        }


class CallbackDispatcher:
    """Deliver each async result to the request that owns it.

    Ownership is scoped by ``(owner, slot)``:

    * **No slot** - every request is independent.  Two taps that render
      different platforms in parallel both deliver; only an explicit cancel or
      a duplicate delivery is rejected.
    * **With a slot** - the slot is a single visible surface (for example the
      share panel's preview).  A newer generation replaces the older one, so a
      slow render from the previous tap can never overwrite the current card.
    """

    def __init__(self, active_generation=None):
        self._lock = threading.RLock()
        self._bindings = {}
        self._active_generation = dict(active_generation or {})
        self._counters = itertools.count(1)
        self._log = []
        self._stats = {DELIVERED: 0, STALE: 0, CANCELLED: 0, DUPLICATE: 0, ORPHAN: 0}

    # -- registration ----------------------------------------------------
    def mint_request(self, owner, generation=None, slot=None):
        """Create a request id; every new share tap gets a new one."""

        with self._lock:
            number = next(self._counters)
            request_id = f"{owner or 'share'}-{number:05d}"
            key = (owner, slot)
            if generation is None:
                generation = self._active_generation.get(key, 0) + 1
            if slot is not None:
                # Only a same-slot request advances that slot's generation.
                self._active_generation[key] = max(
                    generation, self._active_generation.get(key, 0)
                )
            return request_id, generation

    def register(self, request_id, callback, owner=None, generation=None,
                 slot=None):
        """Bind ``callback`` to ``request_id``."""

        with self._lock:
            existing = self._bindings.get(request_id)
            if existing is not None and existing.delivered:
                return existing
            stale = (
                slot is not None
                and generation is not None
                and generation < self._active_generation.get((owner, slot), generation)
            )
            binding = CallbackBinding(request_id, generation, owner, callback, slot)
            binding.outcome = STALE if stale else None
            self._bindings[request_id] = binding
            return binding

    def cancel(self, request_id):
        with self._lock:
            binding = self._bindings.get(request_id)
            if binding is None:
                return False
            binding.cancelled = True
            return True

    def cancel_owner(self, owner, except_request=None, slot=None):
        with self._lock:
            count = 0
            for binding in self._bindings.values():
                if binding.owner != owner:
                    continue
                if slot is not None and binding.slot != slot:
                    continue
                if binding.request_id == except_request:
                    continue
                if not binding.delivered:
                    binding.cancelled = True
                    count += 1
            return count

    def is_current(self, request_id) -> bool:
        with self._lock:
            binding = self._bindings.get(request_id)
            if binding is None:
                return False
            if (
                binding.slot is not None
                and binding.generation is not None
            ):
                return binding.generation >= self._active_generation.get(
                    (binding.owner, binding.slot), binding.generation
                )
            return not binding.cancelled

    def current_generation(self, owner, slot=None):
        with self._lock:
            return self._active_generation.get((owner, slot))

    # -- delivery --------------------------------------------------------
    def deliver(self, request_id, result, owner=None, generation=None, metadata=None):
        """Deliver ``result`` if and only if it belongs to ``request_id``.

        Returns a dict describing the decision; a rejected result is *never*
        passed to a callback, which is what stops a slow older render from
        overwriting the card the user is currently looking at.
        """

        with self._lock:
            binding = self._bindings.get(request_id)
            if binding is not None and binding.owner is not None and owner is not None:
                if owner != binding.owner:
                    return self._record(
                        request_id, NOT_OWNER, owner=owner, generation=generation
                    )
            if binding is None:
                return self._record(request_id, ORPHAN, owner=owner)
            binding.attempts += 1
            if binding.delivered:
                return self._record(request_id, DUPLICATE)
            if binding.cancelled:
                binding.outcome = CANCELLED
                return self._record(request_id, CANCELLED)
            if (
                binding.slot is not None
                and binding.owner is not None
                and binding.generation is not None
            ):
                active = self._active_generation.get(
                    (binding.owner, binding.slot), binding.generation
                )
                if binding.generation < active:
                    binding.outcome = STALE
                    return self._record(request_id, STALE)
                if generation is not None and generation != binding.generation:
                    binding.outcome = STALE
                    return self._record(
                        request_id, STALE, generation=generation
                    )
            binding.delivered = True
            binding.result = result
            binding.outcome = DELIVERED
            callback = binding.callback
            self._stats[DELIVERED] = self._stats.get(DELIVERED, 0) + 1
            self._log.append(
                {
                    "request_id": request_id,
                    "outcome": DELIVERED,
                    "at_ms": _now_ms(),
                    "owner": binding.owner,
                    "generation": binding.generation,
                }
            )
        if callback is not None:
            callback(result)
        return {"request_id": request_id, "outcome": DELIVERED, "delivered": True}

    def reject(self, request_id, reason=CANCELLED):
        with self._lock:
            binding = self._bindings.get(request_id)
            if binding is not None:
                binding.outcome = reason
        return self._record(request_id, reason)

    def _record(self, request_id, outcome, owner=None, generation=None, _count=True):
        with self._lock:
            if _count:
                self._stats[outcome] = self._stats.get(outcome, 0) + 1
                self._log.append(
                    {
                        "request_id": request_id,
                        "outcome": outcome,
                        "at_ms": _now_ms(),
                        "owner": owner,
                        "generation": generation,
                    }
                )
            return {
                "request_id": request_id,
                "outcome": outcome,
                "delivered": False,
                "owner": owner,
                "generation": generation,
            }

    def pending(self):
        with self._lock:
            return [
                binding.to_dict()
                for binding in self._bindings.values()
                if not binding.delivered and not binding.cancelled
            ]

    def stats(self):
        with self._lock:
            return dict(self._stats)

    def log(self):
        with self._lock:
            return list(self._log)

    def clear(self):
        with self._lock:
            self._bindings.clear()
            self._log.clear()


def callback_owner(dispatch, request_id, owner=None, generation=None, slot=None):
    """Public helper: does ``request_id`` still belong to the live owner?"""

    if isinstance(dispatch, CallbackDispatcher):
        binding = dispatch._bindings.get(request_id)
        binding_slot = slot if slot is not None else (binding.slot if binding else None)
        return {
            "request_id": request_id,
            "owner": owner,
            "slot": binding_slot,
            "generation": generation,
            "current_generation": dispatch.current_generation(owner, binding_slot),
            "current": dispatch.is_current(request_id),
            "pending": dispatch.pending(),
        }
    return {
        "request_id": request_id,
        "owner": owner,
        "slot": slot,
        "generation": generation,
        "current": True,
    }


# ---------------------------------------------------------------------------
# reporting
# ---------------------------------------------------------------------------

TERMINAL_EVENTS = frozenset(
    {"share_completed", "share_cancelled", "share_failed", "share_abandoned"}
)


class ShareReporter:
    """Translate surface events into exactly one truthful terminal event."""

    def __init__(self, sink=None, clock=None):
        self._lock = threading.RLock()
        self.sink = sink
        self._events = []
        self._states = {}
        self._clock = clock or _now_ms
        self._stats = {
            "opened": 0,
            "completed": 0,
            "cancelled": 0,
            "failed": 0,
            "suppressed": 0,
        }

    def _state(self, request_id):
        return self._states.setdefault(
            request_id,
            {
                "request_id": request_id,
                "generation": None,
                "owner": None,
                "opened_at": None,
                "status": None,
                "terminal": None,
                "attempted_success": 0,
            },
        )

    # -- event intake ----------------------------------------------------
    def on_open(self, request_id, platform=None, owner=None, generation=None):
        with self._lock:
            state = self._state(request_id)
            state["opened_at"] = self._clock()
            state["platform"] = platform
            state["owner"] = owner or state.get("owner")
            if generation is not None:
                state["generation"] = generation
            self._stats["opened"] += 1
            return self._emit(
                "share_panel_opened",
                request_id,
                status="opened",
                platform=platform,
                owner=owner,
                generation=generation,
            )

    def on_result(self, request_id, status, platform=None, owner=None, generation=None,
                  evidence=None):
        """Record the real outcome returned by the share sheet / platform."""

        raw_status = "" if status is None else str(status).strip().lower()
        normalised = STATUS_ALIASES.get(raw_status, raw_status)
        if normalised in ("", None):
            normalised = SHARE_FAILED
        if normalised not in (COMPLETED, PANEL_CANCELLED, SHARE_FAILED, ABANDONED):
            normalised = SHARE_FAILED
        with self._lock:
            state = self._state(request_id)
            state["status"] = normalised
            state["attempted_success"] += 1 if normalised == COMPLETED else 0
            if generation is not None:
                state["generation"] = generation
            if platform is not None:
                state["platform"] = platform
            if owner is not None:
                state["owner"] = owner
            terminal = {
                COMPLETED: "share_completed",
                PANEL_CANCELLED: "share_cancelled",
                SHARE_FAILED: "share_failed",
                ABANDONED: "share_abandoned",
            }[normalised]
            state["terminal"] = terminal
            self._stats[normalised if normalised in self._stats else normalised] = (
                self._stats.get(normalised, 0) + 1
            )
            self._stats.setdefault(normalised, 0)
            return self._emit(
                terminal,
                request_id,
                status=normalised,
                platform=platform,
                owner=owner,
                generation=generation,
                evidence=evidence,
            )

    def on_event(self, event, request_id, payload=None, platform=None, owner=None,
                 generation=None):
        """Map an arbitrary surface event to a truthful transition.

        The critical rule: ``panel_dismissed`` (the user pressed back/cancel
        on the share panel) is a cancellation, and any later "success" claim
        for that request is suppressed.  A ``platform_return`` only becomes a
        success when the payload explicitly says the platform reported a
        completed share.
        """

        payload = dict(payload or {})
        name = str(event or "").strip().lower()
        generation = payload.get("generation", generation)
        platform = payload.get("platform", platform)
        owner = payload.get("owner", owner)
        if name in OPEN_EVENTS:
            return self.on_open(request_id, platform=platform, owner=owner,
                                generation=generation)
        if name in DISMISS_EVENTS:
            return self.on_result(
                request_id,
                payload.get("status", PANEL_CANCELLED),
                platform=platform,
                owner=owner,
                generation=generation,
                evidence={"event": name, "raw": payload.get("status")},
            )
        if name in SUCCESS_EVENTS:
            return self.on_result(
                request_id,
                payload.get("status", COMPLETED),
                platform=platform,
                owner=owner,
                generation=generation,
                evidence={"event": name},
            )
        if name in FAILURE_EVENTS:
            return self.on_result(
                request_id,
                payload.get("status", SHARE_FAILED),
                platform=platform,
                owner=owner,
                generation=generation,
                evidence={"event": name},
            )
        if name in RETURN_EVENTS:
            status = payload.get("status")
            if status is None:
                # Returning to the app is not evidence of a completed share.
                # Treat it as still open / abandoned rather than success.
                status = ABANDONED
            return self.on_result(
                request_id,
                status,
                platform=platform,
                owner=owner,
                generation=generation,
                evidence={"event": name},
            )
        return self.on_result(
            request_id,
            payload.get("status", SHARE_FAILED),
            platform=platform,
            owner=owner,
            generation=generation,
            evidence={"event": name},
        )

    def claim_success(self, request_id, platform=None):
        """A late success claim; suppressed if the panel was cancelled."""

        with self._lock:
            state = self._state(request_id)
            if state["status"] in (PANEL_CANCELLED, SHARE_FAILED, ABANDONED):
                self._stats["suppressed"] += 1
                outcome = "suppressed"
                self._emit(
                    "share_success_suppressed",
                    request_id,
                    status=state["status"],
                    platform=platform,
                    evidence={"claimed": COMPLETED, "actual": state["status"]},
                )
            else:
                outcome = "accepted"
                self.on_result(
                    request_id, COMPLETED, platform=platform,
                    evidence={"claimed": COMPLETED},
                )
            return {
                "request_id": request_id,
                "outcome": outcome,
                "truthful": outcome == "accepted",
                "actual_status": state["status"],
            }

    def status(self, request_id):
        with self._lock:
            state = self._states.get(request_id)
            return None if state is None else dict(state)

    def _emit(self, event, request_id, status, platform=None, owner=None,
              generation=None, evidence=None):
        record = {
            "event": event,
            "request_id": request_id,
            "status": status,
            "platform": platform,
            "owner": owner,
            "generation": generation,
            "at_ms": self._clock(),
            "evidence": evidence or {},
        }
        self._events.append(record)
        sink = self.sink
        if sink is not None:
            try:
                sink(record)
            except Exception:
                pass
        return record

    def events(self):
        with self._lock:
            return list(self._events)

    def terminal_events(self):
        with self._lock:
            return [event for event in self._events if event["event"] in TERMINAL_EVENTS]

    def truth_report(self):
        with self._lock:
            terminals = [
                event for event in self._events if event["event"] in TERMINAL_EVENTS
            ]
            reported_success = sum(
                1 for event in terminals if event["event"] == "share_completed"
            )
            actual_success = sum(
                1
                for state in self._states.values()
                if state["status"] == COMPLETED
            )
            cancelled = sum(
                1 for state in self._states.values() if state["status"] == PANEL_CANCELLED
            )
            failed = sum(
                1 for state in self._states.values() if state["status"] == SHARE_FAILED
            )
            return {
                "requests": len(self._states),
                "terminal_events": len(terminals),
                "reported_success": reported_success,
                "actual_success": actual_success,
                "cancelled": cancelled,
                "failed": failed,
                "suppressed_success": self._stats["suppressed"],
                "truthful": reported_success == actual_success,
                "events": [dict(event) for event in terminals],
                "stats": dict(self._stats),
            }

    def reset(self):
        with self._lock:
            self._states.clear()
            self._events.clear()
            for key in self._stats:
                self._stats[key] = 0


def report_truth(reporter, request_id=None, status=None, **kwargs):
    """Public helper around :class:`ShareReporter`."""

    if isinstance(reporter, ShareReporter):
        if status is None:
            return reporter.truth_report()
        return reporter.on_result(request_id or "share", status, **kwargs)
    if isinstance(reporter, (list, tuple, dict)):
        items = (
            list(reporter.values()) if isinstance(reporter, dict) else list(reporter)
        )
        return summarise_outcomes(items)
    return {
        "request_id": request_id,
        "status": status,
        "truthful": True,
        "records": [],
    }


def summarise_outcomes(records):
    """Audit helper: compare intended vs recorded success for plain records."""

    total = 0
    successes = 0
    cancellations = 0
    mismatches = []
    for record in records:
        if not isinstance(record, dict):
            continue
        total += 1
        status = STATUS_ALIASES.get(
            str(record.get("status", "")).lower(), record.get("status")
        )
        reported = str(record.get("reported", record.get("event", ""))).lower()
        claimed_success = reported in ("share_completed", "success", "completed")
        if status == COMPLETED:
            successes += 1
            if not claimed_success:
                mismatches.append(record)
        elif status == PANEL_CANCELLED:
            cancellations += 1
            if claimed_success:
                mismatches.append(record)
        elif claimed_success and status != COMPLETED:
            mismatches.append(record)
    return {
        "total": total,
        "successes": successes,
        "cancellations": cancellations,
        "mismatches": mismatches,
        "truthful": not mismatches,
    }
