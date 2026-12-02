"""Block cache core: capacity, prewarm, startup reads, eviction, sharing.

Design rules implemented here
-----------------------------
* The cache holds at most ``capacity`` blocks (counted as cached entries plus
  in-flight reservations, so a slow prewarm occupies a slot).
* Prewarm only fills empty slots: cached blocks and blocks already being
  fetched are skipped with an explicit reason.
* A startup read that hits a prewarmed block converts it into a startup block
  (no origin traffic).
* When a slot is needed, unused prewarmed blocks are evicted first.
* A slow prewarm never blocks other blocks: each prewarm runs as its own
  task; startup reads go to the origin immediately and *share* the in-flight
  fetch for the same block.
* A failed fetch never removes an existing block; the next request retries
  the origin.

Handover
--------
* A batch of startup blocks can be handed over from a peer cache (host A) to
  this cache (host B) before A is retired.  Only blocks already resident on
  A are taken; the origin is never contacted by the handover itself.
* Blocks B already caches count towards the batch and are not re-fetched.
* The whole batch is staged into slots that were free at the moment the
  handover started.  Nothing is committed until every missing block has been
  staged; a rejection or abort leaves the cache exactly as it was.
* Handover never evicts an entry.  If there is not enough free space the
  batch is rejected up front.
* Ordinary startup reads keep working during a slow handover.  Because
  staging holds the free slots, a startup read that fetches from the origin
  may find no slot to keep the result; it still returns the fetched bytes.
"""
from __future__ import annotations

import asyncio
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Awaitable, Callable, Optional

# Entry kinds.
KIND_PREWARM = "prewarm"
KIND_STARTUP = "startup"
KIND_HANDOVER = "handover"

# Request reasons.
REASON_PREWARM = "prewarm"
REASON_STARTUP = "startup"
REASON_REFRESH = "refresh"

# Skip / outcome reasons reported to the UI.
SKIP_CACHED_PREWARM = "skip-already-cached-prewarm"
SKIP_CACHED_STARTUP = "skip-already-cached-startup"
SKIP_INFLIGHT = "skip-inflight-prewarm"
SKIP_FULL = "skip-cache-full"
SKIP_FAILED = "skip-previous-fetch-failed"
SKIP_HANDOVER_TARGET = "skip-handover-target"

# Handover rejection reasons.
HANDOVER_BUSY = "handover-busy"
HANDOVER_INSUFFICIENT_SPACE = "handover-insufficient-space"
HANDOVER_MISSING_BLOCKS = "handover-missing-blocks"
HANDOVER_SOURCE_UNAVAILABLE = "handover-source-unavailable"
HANDOVER_INCOMPLETE = "handover-incomplete-batch"
HANDOVER_EMPTY = "handover-empty-selection"


@dataclass
class Entry:
    index: int
    data: bytes
    kind: str
    used: bool = False
    created_at: float = field(default_factory=time.time)
    last_read_at: float = field(default_factory=time.time)


@dataclass
class FetchJob:
    index: int
    reason: str
    waiter_count: int = 1  # number of requests sharing this fetch
    waiters: dict[str, bool] = field(default_factory=dict)  # reason -> True
    task: Optional[asyncio.Task] = None
    data: Optional[bytes] = None
    error: Optional[str] = None
    stored: bool = False
    done: asyncio.Event = field(default_factory=asyncio.Event)


@dataclass
class HandoverJob:
    targets: list[int]          # every selected block
    needed: list[int]           # selected blocks that must come from A
    data: dict[int, bytes]      # resident content snapshotted from A
    delay: float = 0.0          # simulated per-block transfer delay
    staged: dict[int, bytes] = field(default_factory=dict)  # held slots
    received: set[int] = field(default_factory=set)         # transferred bytes
    generation: int = 0
    started_at: float = field(default_factory=time.time)


class CacheCore:
    def __init__(
        self,
        capacity: int,
        fetch: Callable[[int], Awaitable[bytes]],
        max_events: int = 300,
    ) -> None:
        self.capacity = capacity
        self._fetch = fetch
        self.entries: dict[int, Entry] = {}
        self.jobs: dict[int, FetchJob] = {}
        self.handovers: dict[str, HandoverJob] = {}
        self._lock = asyncio.Lock()
        self._events: deque[dict] = deque(maxlen=max_events)
        # block index -> counters
        self.stats: dict[int, dict] = {}
        self.generation = 0

    # ------------------------------------------------------------------ utils
    def _stat(self, idx: int) -> dict:
        return self.stats.setdefault(
            idx,
            {
                "hits": 0,
                "misses": 0,
                "prewarm_requests": 0,
                "startup_requests": 0,
                "fetches": 0,
                "fetch_failures": 0,
                "evictions": 0,
            },
        )

    def log(self, event: str, index: int | None, **extra) -> None:
        item = {"ts": round(time.time(), 3), "event": event}
        if index is not None:
            item["block"] = index
        item.update(extra)
        self._events.append(item)

    def events(self) -> list[dict]:
        return list(self._events)

    def _reserved(self) -> int:
        """Slots occupied by cached entries, in-flight fetches and handover staging."""
        staged = sum(len(h.staged) for h in self.handovers.values())
        return len(self.entries) + len(self.jobs) + staged

    def _pinned(self) -> set[int]:
        """Indices belonging to an active handover; eviction must leave them."""
        pinned: set[int] = set()
        for job in self.handovers.values():
            pinned.update(job.targets)
        return pinned

    def _evict_one_locked(self, needed_for: int) -> int | None:
        """Evict under the lock. Prefer never-used prewarmed blocks.

        Handover targets are never eviction victims: the batch must be able to
        commit in one piece.  Returns None when every remaining entry is pinned.
        """
        pinned = self._pinned()
        candidates = [e for e in self.entries.values() if e.index not in pinned]
        if not candidates:
            return None
        prewarm_unused = [e for e in candidates if e.kind == KIND_PREWARM and not e.used]
        if prewarm_unused:
            victim = min(prewarm_unused, key=lambda e: e.created_at)
        else:
            # Fallback: least recently read entry of any kind.
            victim = min(candidates, key=lambda e: e.last_read_at)
        del self.entries[victim.index]
        self._stat(victim.index)["evictions"] += 1
        self.log(
            "evict",
            victim.index,
            evicted_kind=victim.kind,
            evicted_used=victim.used,
            to_make_room_for=needed_for,
        )
        return victim.index

    # ------------------------------------------------------------- fetch jobs
    def _start_job_locked(self, idx: int, reason: str) -> FetchJob:
        job = FetchJob(index=idx, reason=reason)
        job.waiters[reason] = True
        self.jobs[idx] = job
        self._stat(idx)["fetches"] += 1
        self.log("fetch-start", idx, reason=reason)
        gen = self.generation
        job.task = asyncio.create_task(self._run_fetch(idx, gen))
        return job

    async def _run_fetch(self, idx: int, gen: int) -> None:
        job = self.jobs.get(idx)
        try:
            data = await self._fetch(idx)
            job.data = data
            self.log("fetch-ok", idx, bytes=len(data), waiters=sorted(job.waiters))
        except Exception as exc:  # noqa: BLE001 - surface any origin failure
            job.error = f"{type(exc).__name__}: {exc}"
            self._stat(idx)["fetch_failures"] += 1
            self.log("fetch-failed", idx, error=job.error, waiters=sorted(job.waiters))
        finally:
            async with self._lock:
                # A reset may have wiped the world while we were away.
                if self.generation != gen or self.jobs.get(idx) is not job:
                    job.done.set()
                    return
                del self.jobs[idx]
                if job.error is None:
                    job.stored = await self._store_after_fetch_locked(idx, job)
                else:
                    # Rule: a failed fetch never removes an existing block.
                    self.log(
                        "fetch-fail-kept-old",
                        idx,
                        kept=idx in self.entries,
                        reason=REASON_REFRESH if job.reason == REASON_REFRESH else job.reason,
                    )
            job.done.set()

    async def _store_after_fetch_locked(self, idx: int, job: FetchJob) -> bool:
        """Store a fetched block if a slot can be had. Returns whether it was."""
        kind = KIND_STARTUP if REASON_STARTUP in job.waiters else KIND_PREWARM
        if idx in self.entries:
            # Refresh path (or an entry that survived a shared-fetch window):
            # replace data, keep/upgrade kind, mark used.
            old = self.entries[idx]
            old.data = job.data
            old.kind = KIND_STARTUP if kind == KIND_STARTUP else old.kind
            old.used = True
            old.last_read_at = time.time()
            self.log("store-replace", idx, kind=old.kind, waiters=sorted(job.waiters))
            return True

        # No entry: need a free slot. Startup reads may oversubscribe slightly;
        # prewarm reserved its slot up front.  A slot held by an active
        # handover is not available: the fetched bytes are returned to the
        # caller anyway (see startup_read), but nothing is stored.
        while self._reserved() >= self.capacity:
            victim = self._evict_one_locked(idx)
            if victim is None:
                self.log(
                    "store-no-slot",
                    idx,
                    kind=kind,
                    reserved=self._reserved(),
                    capacity=self.capacity,
                )
                return False
        self.entries[idx] = Entry(index=idx, data=job.data, kind=kind, used=(kind == KIND_STARTUP))
        self.log("store", idx, kind=kind, waiters=sorted(job.waiters))
        return True

    # ------------------------------------------------------------------ public
    async def request_prewarm(self, idx: int) -> dict:
        """Prewarm one block. Never raises for business skips."""
        async with self._lock:
            self._stat(idx)["prewarm_requests"] += 1
            if idx in self.entries:
                reason = (
                    SKIP_CACHED_PREWARM
                    if self.entries[idx].kind == KIND_PREWARM
                    else SKIP_CACHED_STARTUP
                )
                self.log("prewarm-skip", idx, reason=reason)
                return {"block": idx, "action": "skipped", "reason": reason}
            if idx in self.jobs:
                self.log("prewarm-skip", idx, reason=SKIP_INFLIGHT)
                return {"block": idx, "action": "skipped", "reason": SKIP_INFLIGHT}
            if any(idx in h.targets for h in self.handovers.values()):
                self.log("prewarm-skip", idx, reason=SKIP_HANDOVER_TARGET)
                return {"block": idx, "action": "skipped", "reason": SKIP_HANDOVER_TARGET}
            if self._reserved() >= self.capacity:
                self.log("prewarm-skip", idx, reason=SKIP_FULL, capacity=self.capacity)
                return {"block": idx, "action": "skipped", "reason": SKIP_FULL}
            job = self._start_job_locked(idx, REASON_PREWARM)

        await job.done.wait()
        if job.error is not None:
            return {"block": idx, "action": "failed", "reason": job.error}
        return {"block": idx, "action": "prewarmed", "kind": KIND_PREWARM}

    async def startup_read(self, idx: int) -> dict:
        """VM boot read of one block. Returns data plus hit/miss diagnostics."""
        async with self._lock:
            self._stat(idx)["startup_requests"] += 1
            entry = self.entries.get(idx)
            if entry is not None:
                entry.used = True
                entry.last_read_at = time.time()
                converted = entry.kind == KIND_PREWARM
                if converted:
                    entry.kind = KIND_STARTUP
                self._stat(idx)["hits"] += 1
                self.log(
                    "startup-hit",
                    idx,
                    converted=converted,
                    kind=KIND_STARTUP,
                )
                return {
                    "block": idx,
                    "result": "hit",
                    "converted_from_prewarm": converted,
                    "data": entry.data,
                    "origin_fetch": False,
                }

            self._stat(idx)["misses"] += 1
            job = self.jobs.get(idx)
            if job is not None:
                # Share the in-flight (possibly slow prewarm) fetch.
                job.waiter_count += 1
                job.waiters[REASON_STARTUP] = True
                shared = True
                self.log("startup-join-inflight", idx, original_reason=job.reason)
            else:
                job = self._start_job_locked(idx, REASON_STARTUP)
                shared = False
                self.log("startup-miss-fetch", idx)

        await job.done.wait()
        if job.error is not None:
            self.log("startup-read-failed", idx, error=job.error, shared=shared)
            return {
                "block": idx,
                "result": "error",
                "shared_inflight": shared,
                "origin_fetch": True,
                "error": job.error,
            }

        async with self._lock:
            entry = self.entries.get(idx)
            data = entry.data if entry is not None else job.data
            if entry is not None and entry.kind == KIND_PREWARM:
                entry.kind = KIND_STARTUP
                entry.used = True
        self.log(
            "startup-read-from-origin",
            idx,
            shared_inflight=shared,
            stored_kind=KIND_STARTUP if job.stored else None,
        )
        return {
            "block": idx,
            "result": "miss",
            "shared_inflight": shared,
            "origin_fetch": True,
            "data": data,
            "store_no_slot": not job.stored,
        }

    async def refresh_block(self, idx: int) -> dict:
        """Force a re-fetch while keeping the old block on failure."""
        async with self._lock:
            if idx in self.jobs:
                self.log("refresh-skip", idx, reason=SKIP_INFLIGHT)
                return {"block": idx, "action": "skipped", "reason": SKIP_INFLIGHT}
            had_old = idx in self.entries
            job = self._start_job_locked(idx, REASON_REFRESH)
        await job.done.wait()
        if job.error is not None:
            return {
                "block": idx,
                "action": "failed",
                "reason": job.error,
                "kept_old_block": had_old,
            }
        return {"block": idx, "action": "refreshed", "kept_old_block": had_old}

    # ------------------------------------------------------------- handover
    async def request_handover(
        self,
        handover_id: str,
        blocks: list[int],
        collect: Callable[[list[int]], Awaitable[dict[int, bytes]]],
        delay: float = 0.0,
    ) -> dict:
        """Take a batch of startup blocks from host A into this cache.

        ``collect`` returns the *resident* content of A for the requested
        indices (it must never fall back to the origin).  The batch is staged
        into slots free at start and committed atomically; on any missing
        block, insufficient room or unexpected error nothing is committed.
        """
        if not blocks:
            return {
                "action": "rejected",
                "reason": HANDOVER_EMPTY,
                "detail": "no blocks selected",
            }

        async with self._lock:
            if handover_id in self.handovers or self.handovers:
                self.log("handover-rejected", None, reason=HANDOVER_BUSY, id=handover_id)
                return {
                    "action": "rejected",
                    "reason": HANDOVER_BUSY,
                    "detail": "another handover is already running",
                }
            # Only examine a consistent frame: no fetch may be about to land.
            if self.jobs:
                self.log("handover-rejected", None, reason=HANDOVER_BUSY, id=handover_id,
                         detail=f"fetches in flight: {sorted(self.jobs)}")
                return {
                    "action": "rejected",
                    "reason": HANDOVER_BUSY,
                    "detail": f"origin fetches in flight: {sorted(self.jobs)}",
                }
            resident = [idx for idx in blocks if idx in self.entries]
            needed = [idx for idx in blocks if idx not in self.entries]
            free_slots = self.capacity - self._reserved()
            if len(needed) > free_slots:
                self.log(
                    "handover-rejected", None, reason=HANDOVER_INSUFFICIENT_SPACE,
                    id=handover_id, needed=len(needed), free_slots=free_slots,
                )
                return {
                    "action": "rejected",
                    "reason": HANDOVER_INSUFFICIENT_SPACE,
                    "detail": (
                        f"need {len(needed)} free slot(s) for blocks {needed}, "
                        f"only {max(0, free_slots)} available; handover never evicts"
                    ),
                    "needed_blocks": needed,
                    "free_slots": max(0, free_slots),
                }
            job = HandoverJob(
                targets=list(blocks),
                needed=needed,
                data={},
                delay=max(0.0, delay),
                generation=self.generation,
            )
            self.handovers[handover_id] = job
            # The staged slots are taken now, so normal traffic sees them as
            # unavailable for the whole (possibly slow) transfer.
            job.staged.update({idx: b"" for idx in needed})
            self.log(
                "handover-start", None, id=handover_id, targets=len(blocks),
                resident=resident, needed=needed, delay=job.delay,
            )

        collect_task: Optional[asyncio.Task] = None
        result: dict
        try:
            if needed:
                collect_task = asyncio.create_task(collect(needed))
                try:
                    data = await collect_task
                except Exception as exc:  # noqa: BLE001 - source host unreachable
                    self.log("handover-rejected", None, id=handover_id,
                             reason=HANDOVER_SOURCE_UNAVAILABLE, error=str(exc))
                    result = {
                        "action": "rejected",
                        "reason": HANDOVER_SOURCE_UNAVAILABLE,
                        "detail": f"cannot read resident blocks from source: {exc}",
                    }
                    await self._abort_handover_locked(handover_id, job, str(exc))
                    return result
                missing = sorted(set(needed) - set(data))
                if missing:
                    self.log("handover-rejected", None, id=handover_id,
                             reason=HANDOVER_MISSING_BLOCKS, missing=missing)
                    await self._abort_handover_locked(
                        handover_id, job, f"missing on source: {missing}"
                    )
                    return {
                        "action": "rejected",
                        "reason": HANDOVER_MISSING_BLOCKS,
                        "detail": f"blocks {missing} are not resident on the source host",
                        "missing_blocks": missing,
                    }
                else:
                    job.data.update(data)
                    # Simulate transferring the blocks one by one; each pause
                    # leaves the staged slot held, so startup reads may run.
                    for idx in needed:
                        if self.handovers.get(handover_id) is not job:
                            raise RuntimeError("handover cancelled by reset")
                        if job.delay > 0:
                            await asyncio.sleep(job.delay)
                        async with self._lock:
                            if (
                                self.generation != job.generation
                                or self.handovers.get(handover_id) is not job
                            ):
                                raise RuntimeError("handover cancelled by reset")
                            job.staged[idx] = job.data[idx]
                            job.received.add(idx)
                            self.log("handover-staged", idx, id=handover_id,
                                     staged=len(job.received), held=len(job.staged))
                    result = await self._commit_handover_locked(handover_id, job)
            else:
                result = await self._commit_handover_locked(handover_id, job)
        except asyncio.CancelledError:
            await self._abort_handover_locked(handover_id, job, "canceled")
            raise
        except Exception as exc:  # noqa: BLE001 - never leave a half batch
            # If collect itself failed the job may still be registered.
            if collect_task is not None and not collect_task.done():
                collect_task.cancel()
            await self._abort_handover_locked(
                handover_id, job, f"{type(exc).__name__}: {exc}"
            )
            result = {
                "action": "failed",
                "reason": HANDOVER_INCOMPLETE,
                "detail": f"{type(exc).__name__}: {exc}",
            }
        return result

    async def _commit_handover_locked(self, handover_id: str, job: HandoverJob) -> dict:
        async with self._lock:
            if (
                self.generation != job.generation
                or self.handovers.get(handover_id) is not job
            ):
                return {
                    "action": "failed",
                    "reason": HANDOVER_INCOMPLETE,
                    "detail": "handover cancelled by reset",
                }
            for idx in job.needed:
                self.entries[idx] = Entry(
                    index=idx,
                    data=job.staged[idx],
                    kind=KIND_HANDOVER,
                    used=True,
                )
                self.log("handover-commit", idx, id=handover_id, kind=KIND_HANDOVER)
            already = [idx for idx in job.targets if idx in self.entries and idx not in job.needed]
            del self.handovers[handover_id]
            self.log(
                "handover-ok", None, id=handover_id, committed=len(job.needed),
                already_resident=already, elapsed=round(time.time() - job.started_at, 3),
            )
            return {
                "action": "committed",
                "reason": "ok",
                "blocks": list(job.targets),
                "committed_blocks": list(job.needed),
                "already_resident": already,
                "fetched_from_origin": False,
            }

    async def _abort_handover_locked(
        self, handover_id: str, job: HandoverJob, detail: str
    ) -> None:
        async with self._lock:
            if self.handovers.get(handover_id) is not job:
                return  # already committed or wiped by reset
            del self.handovers[handover_id]
            self.log(
                "handover-abort", None, id=handover_id,
                staged=len(job.staged), detail=detail,
            )

    def handover_snapshot(self) -> list[dict]:
        return [
            {
                "id": hid,
                "targets": list(job.targets),
                "needed": list(job.needed),
                "held_slots": sorted(job.staged),
                "received": sorted(job.received),
                "delay": job.delay,
                "elapsed": round(time.time() - job.started_at, 3),
            }
            for hid, job in self.handovers.items()
        ]

    async def evict(self, idx: int) -> dict:
        async with self._lock:
            if idx in self.jobs:
                return {"block": idx, "action": "skipped", "reason": SKIP_INFLIGHT}
            if idx not in self.entries:
                return {"block": idx, "action": "skipped", "reason": "not-cached"}
            kind = self.entries[idx].kind
            del self.entries[idx]
            self.log("manual-evict", idx, kind=kind)
            return {"block": idx, "action": "evicted", "kind": kind}

    async def reset(self) -> None:
        async with self._lock:
            self.generation += 1
            for job in self.jobs.values():
                if job.task:
                    job.task.cancel()
            self.jobs.clear()
            self.handovers.clear()
            self.entries.clear()
            self.stats.clear()
            self._events.clear()
            self.log("reset", None)

    # --------------------------------------------------------------- snapshots
    def snapshot(self) -> dict:
        entries = [
            {
                "block": e.index,
                "kind": e.kind,
                "used": e.used,
                "bytes": len(e.data),
                "created_at": round(e.created_at, 3),
                "last_read_at": round(e.last_read_at, 3),
            }
            for e in sorted(self.entries.values(), key=lambda e: e.index)
        ]
        inflight = [
            {
                "block": j.index,
                "reason": j.reason,
                "waiters": sorted(j.waiters),
                "waiter_count": j.waiter_count,
            }
            for j in sorted(self.jobs.values(), key=lambda j: j.index)
        ]
        return {
            "capacity": self.capacity,
            "used": len(self.entries),
            "reserved": self._reserved(),
            "entries": entries,
            "inflight": inflight,
            "handovers": self.handover_snapshot(),
            "stats": {str(i): self.stats.get(i, {}) for i in self.stats},
        }
