"""Asset readiness gate.

The original flow kicked off the avatar download, immediately composed the
card and exported it.  If the request had not completed, the avatar was drawn
as transparent pixels and the exported image had a hole where the avatar
should be.  This module models assets as tickets with an explicit state
machine and gives the compositor a *gate* it must pass before it may draw:

``pending -> loading -> ready``            (happy path)
``pending/loading -> failed``              (terminal failure)
``pending/loading -> timed_out``           (deadline exceeded)
``ready/failed/timed_out -> stale``        (invalidated by a newer request)

Only ``ready`` counts as usable.  ``failed``/``timed_out`` are *settled* - the
renderer may proceed with a deterministic placeholder - while anything still
pending blocks composition (or triggers ``AssetNotReadyError`` in strict
mode).  A cached entry is only reused while it is ``ready`` and not expired;
a stale cache never silently paints an empty rectangle.
"""

from __future__ import annotations

import hashlib
import threading
import time
from collections import OrderedDict
from collections.abc import Mapping
from pathlib import Path

READY_STATES = frozenset({"ready"})
SETTLED_STATES = frozenset({"ready", "failed", "timed_out", "cancelled"})
PENDING_STATES = frozenset({"pending", "loading"})
ALL_STATES = frozenset(
    {"pending", "loading", "ready", "failed", "timed_out", "cancelled", "stale"}
)


class AssetError(RuntimeError):
    pass


class AssetNotReadyError(AssetError):
    """Raised in strict mode when a required asset has not settled."""

    def __init__(self, asset_id, state, pending):
        self.asset_id = asset_id
        self.state = state
        self.pending = list(pending)
        super().__init__(
            f"asset {asset_id!r} still {state}; pending: {', '.join(self.pending) or '-'}"
        )


class AssetTimeoutError(AssetError):
    def __init__(self, asset_id, waited_ms):
        self.asset_id = asset_id
        self.waited_ms = waited_ms
        super().__init__(f"asset {asset_id!r} did not settle within {waited_ms} ms")


def _now() -> float:
    return time.monotonic()


class AssetTicket:
    """One asynchronous asset load."""

    __slots__ = (
        "asset_id",
        "kind",
        "state",
        "data",
        "error",
        "attempts",
        "created_at",
        "updated_at",
        "settled_at",
        "started_at",
        "deadline_ms",
        "generation",
        "placeholders",
        "metadata",
        "_hooks",
    )

    def __init__(self, asset_id, kind="image", deadline_ms=None, generation=0, metadata=None):
        self.asset_id = str(asset_id)
        self.kind = kind
        self.state = "pending"
        self.data = None
        self.error = None
        self.attempts = 0
        self.created_at = _now()
        self.updated_at = self.created_at
        self.started_at = None
        self.settled_at = None
        self.deadline_ms = deadline_ms
        self.generation = generation
        self.placeholders = 0
        self.metadata = dict(metadata or {})
        self._hooks = []

    # -- transitions -----------------------------------------------------
    def _set_state(self, state: str, data=None):
        self.state = state
        self.updated_at = _now()
        if state in SETTLED_STATES:
            self.settled_at = self.updated_at
        if data is not None:
            self.data = data
        for hook in list(self._hooks):
            try:
                hook(self)
            except Exception:  # hooks must never break the pipeline
                pass
        return self

    def start(self):
        if self.state != "pending":
            raise AssetError(f"cannot start asset {self.asset_id!r} in state {self.state}")
        self.attempts += 1
        self.started_at = _now()
        return self._set_state("loading")

    def resolve(self, data):
        if self.state not in PENDING_STATES:
            if self.state in SETTLED_STATES:
                # A late response after timeout/failure must not resurrect it.
                raise AssetError(
                    f"asset {self.asset_id!r} already settled as {self.state}"
                )
            raise AssetError(f"asset {self.asset_id!r} cannot resolve from {self.state}")
        return self._set_state("ready", data)

    def fail(self, error=None):
        if self.state not in PENDING_STATES:
            raise AssetError(f"asset {self.asset_id!r} cannot fail from {self.state}")
        self.error = str(error) if error is not None else "unknown error"
        return self._set_state("failed")

    def timeout(self):
        if self.state not in PENDING_STATES:
            return self
        return self._set_state("timed_out")

    def cancel(self):
        if self.state in PENDING_STATES:
            return self._set_state("cancelled")
        return self

    def invalidate(self):
        return self._set_state("stale")

    def placeholder(self):
        """Record that the renderer fell back to a placeholder."""
        if self.state not in SETTLED_STATES:
            raise AssetError(
                f"asset {self.asset_id!r} is {self.state}; placeholder is only legal once settled"
            )
        self.placeholders += 1
        return self

    def on_settle(self, hook):
        self._hooks.append(hook)
        return self

    # -- queries ---------------------------------------------------------
    @property
    def is_ready(self) -> bool:
        return self.state == "ready" and self.data is not None

    @property
    def is_settled(self) -> bool:
        return self.state in SETTLED_STATES

    @property
    def is_pending(self) -> bool:
        return self.state in PENDING_STATES

    def waited_ms(self) -> float:
        end = self.settled_at if self.settled_at is not None else _now()
        start = self.started_at if self.started_at is not None else self.created_at
        return round((end - start) * 1000, 3)

    def age_ms(self) -> float:
        return round((_now() - self.created_at) * 1000, 3)

    def expired(self, now=None) -> bool:
        if self.deadline_ms is None:
            return False
        current = _now() if now is None else now
        return (current - self.created_at) * 1000 > self.deadline_ms

    def to_dict(self) -> dict:
        return {
            "asset_id": self.asset_id,
            "kind": self.kind,
            "state": self.state,
            "ready": self.is_ready,
            "settled": self.is_settled,
            "attempts": self.attempts,
            "placeholder": self.placeholders > 0,
            "error": self.error,
            "waited_ms": self.waited_ms(),
            "generation": self.generation,
            "metadata": dict(self.metadata),
        }


class AssetLedger:
    """Registry of every asset a composition depends on."""

    def __init__(self):
        self._entries: "OrderedDict[str, AssetTicket]" = OrderedDict()
        self._lock = threading.RLock()

    # -- registration ----------------------------------------------------
    def register(self, asset_id, kind="image", deadline_ms=None, metadata=None):
        key = str(asset_id)
        with self._lock:
            existing = self._entries.get(key)
            if existing is not None and existing.is_pending:
                return existing
            ticket = AssetTicket(
                key,
                kind=kind,
                deadline_ms=deadline_ms,
                generation=(existing.generation + 1 if existing else 0),
                metadata=metadata,
            )
            if existing is not None:
                existing.invalidate()
            self._entries[key] = ticket
            return ticket

    def track(self, asset_id, loader=None, kind="image", deadline_ms=None, metadata=None):
        """Register and immediately start an asset (optionally with a loader)."""

        ticket = self.register(asset_id, kind, deadline_ms, metadata)
        ticket.start()
        if loader is not None:
            try:
                result = loader(asset_id)
            except Exception as exc:  # loader errors settle the asset
                ticket.fail(exc)
            else:
                if isinstance(result, AssetTicket):
                    pass
                else:
                    ticket.resolve(result)
        return ticket

    def get(self, asset_id):
        with self._lock:
            return self._entries.get(str(asset_id))

    def adopt(self, ticket):
        """Take ownership of an externally-created ticket."""

        with self._lock:
            self._entries[ticket.asset_id] = ticket
        return ticket

    def abandon(self, asset_id):
        with self._lock:
            ticket = self._entries.pop(str(asset_id), None)
        if ticket is not None:
            ticket.cancel()
        return ticket

    def invalidate(self, asset_id):
        ticket = self.get(asset_id)
        if ticket is not None:
            ticket.invalidate()
        return ticket

    # -- readiness -------------------------------------------------------
    def entries(self):
        with self._lock:
            return list(self._entries.values())

    def pending(self):
        return [ticket.asset_id for ticket in self.entries() if ticket.is_pending]

    def required_pending(self):
        return [ticket.asset_id for ticket in self.entries() if ticket.is_pending]

    def is_ready(self, asset_id=None, require=()) -> bool:
        with self._lock:
            if asset_id is not None:
                ticket = self._entries.get(str(asset_id))
                return bool(ticket and ticket.is_ready)
            for key in require:
                ticket = self._entries.get(str(key))
                if ticket is None or not ticket.is_ready:
                    return False
            return not any(ticket.is_pending for ticket in self._entries.values())

    def wait(
        self,
        asset_id=None,
        timeout_ms=None,
        require=(),
        require_all=False,
        poll_interval_ms=2.0,
        sleep=time.sleep,
    ):
        """Block until the requested assets are ready.

        Returns a report dict; raises :class:`AssetNotReadyError` on timeout.
        The wait is event-driven when tickets expose an event; otherwise it
        polls with a short interval.  ``timeout_ms=None`` means "wait until
        settled" but still bounded by each ticket's own deadline.
        """

        with self._lock:
            targets = (
                [self._entries.get(str(asset_id))]
                if asset_id is not None
                else [self._entries.get(str(key)) for key in require]
                if require
                else self.entries()
            )
        targets = [ticket for ticket in targets if ticket is not None]
        if not targets:
            return {
                "waited": True,
                "waited_ms": 0.0,
                "assets": [],
                "pending": [],
                "ready": [],
                "settled": True,
            }
        start = _now()
        poll = max(0.0, float(poll_interval_ms) / 1000.0)
        while True:
            pending = [
                ticket
                for ticket in targets
                if (ticket.is_pending if require_all else not ticket.is_settled)
            ]
            if not pending:
                break
            elapsed_ms = (_now() - start) * 1000
            if timeout_ms is not None and elapsed_ms >= timeout_ms:
                for ticket in pending:
                    ticket.timeout()
                raise AssetTimeoutError(
                    ", ".join(ticket.asset_id for ticket in pending), round(elapsed_ms, 2)
                )
            per_ticket_deadlines = [
                ticket.deadline_ms
                for ticket in pending
                if ticket.deadline_ms is not None
            ]
            if per_ticket_deadlines:
                soonest = min(per_ticket_deadlines)
                if elapsed_ms >= soonest:
                    for ticket in pending:
                        if ticket.deadline_ms is not None and elapsed_ms >= ticket.deadline_ms:
                            ticket.timeout()
                    continue
            sleep(poll if poll else 0.001)
        elapsed_ms = round((_now() - start) * 1000, 3)
        return self.report(targets=targets, waited_ms=elapsed_ms)

    def report(self, targets=None, waited_ms=0.0) -> dict:
        tickets = list(targets) if targets is not None else self.entries()
        assets = [ticket.to_dict() for ticket in tickets]
        ready = [ticket.asset_id for ticket in tickets if ticket.is_ready]
        pending = [ticket.asset_id for ticket in tickets if ticket.is_pending]
        failed = [
            ticket.asset_id
            for ticket in tickets
            if ticket.state in ("failed", "timed_out", "cancelled", "stale")
        ]
        placeholders = [ticket.asset_id for ticket in tickets if ticket.placeholders]
        return {
            "waited": not pending,
            "waited_ms": round(float(waited_ms), 3),
            "assets": assets,
            "ready": ready,
            "pending": pending,
            "failed": failed,
            "placeholder": placeholders,
            "settled": not pending,
            "all_ready": bool(assets) and len(ready) == len(assets),
            "count": len(assets),
        }

    def snapshot(self) -> dict:
        states: dict[str, int] = {}
        for ticket in self.entries():
            states[ticket.state] = states.get(ticket.state, 0) + 1
        return {"count": len(self._entries), "states": states}

    def clear(self):
        with self._lock:
            self._entries.clear()


class AssetCache:
    """Read-through cache where only *ready* data is ever returned."""

    def __init__(self, ttl_ms=None):
        self.ttl_ms = ttl_ms
        self._data: "OrderedDict[str, tuple[object, float]]" = OrderedDict()
        self._lock = threading.RLock()

    def put(self, key, value, ttl_ms=None):
        with self._lock:
            self._data[str(key)] = (value, _now())
            ttl = self.ttl_ms if ttl_ms is None else ttl_ms
            if ttl is None:
                # insertions expire when the cache is full? no - unbounded
                pass
            return value

    def get(self, key, now=None):
        with self._lock:
            entry = self._data.get(str(key))
        if entry is None:
            return None
        value, stored = entry
        ttl = self.ttl_ms
        current = _now() if now is None else now
        if ttl is not None and (current - stored) * 1000 > ttl:
            with self._lock:
                self._data.pop(str(key), None)
            return None
        return value

    def __contains__(self, key):
        return self.get(key) is not None

    def clear(self):
        with self._lock:
            self._data.clear()

    def __len__(self):
        return len(self._data)


def asset_ready(asset, timeout_ms=None, require=(), ledger=None,
                raise_on_timeout=False, **kwargs):
    """Public readiness helper.

    ``asset`` may be:

    * an :class:`AssetTicket` - waits for it, returns its report;
    * an :class:`AssetLedger` - waits for itself (``require`` list or all);
    * an iterable/mapping of assets - builds a ledger around them;
    * an id plus ``ledger=`` - looks the ticket up;
    * a raw value (bytes / Canvas / path) - already loaded, so immediately
      ready.

    Returns a dict with ``ready`` (bool), ``state``, ``waited_ms`` and the
    per-asset ``assets`` detail.  Never returns ``True`` for an asset that is
    still in flight: a timeout surfaces as ``ready=False`` (and
    ``timed_out=True``) rather than being swallowed or turned into a blank
    export.  Pass ``raise_on_timeout=True`` to get :class:`AssetTimeoutError`.
    """

    timeout_ms = _coerce_timeout(timeout_ms)
    try:
        return _asset_ready_impl(asset, timeout_ms, require, ledger, **kwargs)
    except AssetTimeoutError as exc:
        if raise_on_timeout:
            raise
        return {
            "ready": False,
            "state": "timed_out",
            "waited": False,
            "waited_ms": exc.waited_ms,
            "timed_out": True,
            "timed_out_assets": exc.asset_id.split(", ") if exc.asset_id else [],
            "assets": [],
            "pending": exc.asset_id.split(", ") if exc.asset_id else [],
            "failed": [],
            "error": str(exc),
        }


def _asset_ready_impl(asset, timeout_ms, require, ledger, **kwargs):
    if isinstance(asset, AssetLedger):
        report = asset.wait(require=require, timeout_ms=timeout_ms, **kwargs)
        report["ready"] = not report["pending"]
        report["state"] = "ready" if report["ready"] else "pending"
        return report
    if isinstance(asset, AssetTicket):
        ledger = AssetLedger()
        ledger._entries[asset.asset_id] = asset
        report = ledger.wait(asset_id=asset.asset_id, timeout_ms=timeout_ms, **kwargs)
        report["ready"] = not report["pending"]
        report["state"] = asset.state
        return report
    if isinstance(asset, Mapping):
        return _wait_many(list(asset.values()), timeout_ms, **kwargs)
    if isinstance(asset, (list, tuple, set, frozenset)):
        items = list(asset)
        if items and all(isinstance(item, AssetTicket) for item in items):
            ledger = AssetLedger()
            for ticket in items:
                ledger._entries[ticket.asset_id] = ticket
            report = ledger.wait(timeout_ms=timeout_ms, **kwargs)
            report["ready"] = not report["pending"]
            report["state"] = "ready" if report["ready"] else "pending"
            return report
        return _wait_many(items, timeout_ms, **kwargs)
    if isinstance(asset, str) and ledger is not None:
        report = ledger.wait(asset_id=asset, timeout_ms=timeout_ms, **kwargs)
        report["ready"] = not report["pending"]
        report["state"] = (ledger.get(asset) or AssetTicket(asset)).state
        return report
    if isinstance(asset, str) and kwargs.pop("lookup", False):
        ticket = ledger.get(asset) if ledger else None
        if ticket is not None:
            return asset_ready(ticket, timeout_ms=timeout_ms, **kwargs)
    # Raw, already-loaded value: nothing to await.
    return {
        "ready": asset is not None,
        "state": "ready" if asset is not None else "failed",
        "waited": True,
        "waited_ms": 0.0,
        "assets": [],
        "pending": [],
        "failed": [] if asset is not None else ["value"],
        "value": asset,
    }


def _wait_many(items, timeout_ms, **kwargs):
    ledger = AssetLedger()
    for index, item in enumerate(items):
        key = getattr(item, "asset_id", str(index))
        if isinstance(item, AssetTicket):
            ledger._entries[item.asset_id] = item
        else:
            ticket = AssetTicket(key)
            if item is None:
                ticket.fail("empty asset")
            else:
                ticket.resolve(item)
            ledger._entries[key] = ticket
    report = ledger.wait(timeout_ms=timeout_ms, **kwargs)
    report["ready"] = not report["pending"]
    report["state"] = "ready" if report["ready"] else "pending"
    return report


def _coerce_timeout(timeout_ms):
    if timeout_ms is None:
        return None
    value = float(timeout_ms)
    if value < 0:
        return 0.0
    return value


class AssetGate:
    """The gate the compositor must pass before drawing a card.

    ``open`` raises in strict mode when a required asset has not settled.  In
    lenient mode the composition proceeds with placeholders for failed assets
    but still refuses to draw an asset that is merely late (that was the
    original bug's signature).  ``report`` records which assets needed a
    placeholder so the final card can be audited.
    """

    def __init__(self, ledger=None, strict=True, timeout_ms=None):
        self.ledger = ledger or AssetLedger()
        self.strict = bool(strict)
        self.timeout_ms = timeout_ms
        self.placeholders = []
        self.waited_ms = 0.0

    def open(self, require=()):
        try:
            report = self.ledger.wait(
                require=list(require), timeout_ms=self.timeout_ms, require_all=True
            )
        except AssetTimeoutError as exc:
            if self.strict:
                raise
            report = self.ledger.report()
            report["timed_out"] = exc.asset_id
        self.waited_ms = report.get("waited_ms", 0.0)
        pending = report["pending"]
        if pending and self.strict:
            raise AssetNotReadyError(pending[0], "pending", pending)
        if pending and not self.strict:
            for asset_id in pending:
                ticket = self.ledger.get(asset_id)
                if ticket is not None:
                    ticket.timeout()
                    ticket.placeholder()
            self.placeholders.extend(pending)
            report = self.ledger.report()
        ready = [asset_id for asset_id in report.get("ready", [])]
        failed = [
            asset_id
            for asset_id in report.get("failed", [])
        ]
        for asset_id in failed:
            ticket = self.ledger.get(asset_id)
            if ticket is not None and not ticket.placeholders:
                ticket.placeholder()
        self.placeholders = sorted(set(self.placeholders) | set(failed))
        return {
            "opened": not report["pending"],
            "waited_ms": self.waited_ms,
            "ready": ready,
            "failed": failed,
            "placeholders": list(self.placeholders),
            "assets": report["assets"],
        }

    def close(self) -> dict:
        return {
            "placeholders": list(self.placeholders),
            "waited_ms": self.waited_ms,
            "assets": [ticket.to_dict() for ticket in self.ledger.entries()],
        }


def content_hash(value) -> str:
    """Stable hash for asset data used in dedup keys."""

    if value is None:
        return "-"
    if isinstance(value, (bytes, bytearray, memoryview)):
        return hashlib.sha256(bytes(value)).hexdigest()[:16]
    if isinstance(value, str):
        return hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]
    if isinstance(value, AssetTicket):
        return hashlib.sha256(
            f"{value.asset_id}:{value.state}:{value.generation}".encode("utf-8")
        ).hexdigest()[:16]
    if isinstance(value, Mapping):
        return hashlib.sha256(
            repr(sorted((str(k), repr(v)) for k, v in value.items())).encode("utf-8")
        ).hexdigest()[:16]
    return hashlib.sha256(repr(value).encode("utf-8")).hexdigest()[:16]


def decode_asset_value(value):
    """Decode an avatar-like value into a raster image, or ``None``.

    A plain path string that points at an existing file is decoded; a string
    that is *not* an existing file is treated as an unresolved reference
    (``None``) rather than silently producing an empty avatar.
    """

    from ._raster import Canvas, decode_image

    if value is None:
        return None
    if isinstance(value, Canvas):
        return value
    if isinstance(value, (bytes, bytearray, memoryview)):
        return decode_image(bytes(value))
    if isinstance(value, (str,)):
        path = Path(value)
        if path.is_file():
            return decode_image(path)
        return None
    if hasattr(value, "tobytes") and hasattr(value, "size"):  # Pillow Image
        try:  # pragma: no cover - depends on Pillow
            from ._raster import Canvas, _PILImage

            image = value.convert("RGBA")
            canvas = Canvas(image.width, image.height, (0, 0, 0, 0))
            canvas.pixels[:] = image.tobytes()
            return canvas
        except Exception:
            return None
    if isinstance(value, (Path,)):
        return decode_image(value)
    return None


def asset_ready_sync(loader, asset_id="asset", timeout_ms=2000, sleep=time.sleep):
    """Convenience wrapper: run ``loader`` on a thread and wait for it."""

    ticket = AssetTicket(asset_id)
    ledger = AssetLedger()
    ledger._entries[asset_id] = ticket
    ticket.start()

    def worker():
        try:
            ticket.resolve(loader())
        except Exception as exc:
            try:
                ticket.fail(exc)
            except AssetError:
                pass

    thread = threading.Thread(target=worker, name=f"asset-{asset_id}", daemon=True)
    thread.start()
    report = ledger.wait(asset_id=asset_id, timeout_ms=timeout_ms, sleep=sleep)
    report["ready"] = ticket.is_ready
    report["state"] = ticket.state
    report["value"] = ticket.data
    return report
