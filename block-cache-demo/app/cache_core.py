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
    done: asyncio.Event = field(default_factory=asyncio.Event)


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
        """Slots occupied by cached entries plus in-flight reservations."""
        return len(self.entries) + len(self.jobs)

    def _evict_one_locked(self, needed_for: int) -> int | None:
        """Evict under the lock. Prefer never-used prewarmed blocks."""
        prewarm_unused = [
            e for e in self.entries.values() if e.kind == KIND_PREWARM and not e.used
        ]
        if prewarm_unused:
            victim = min(prewarm_unused, key=lambda e: e.created_at)
        else:
            # Fallback: least recently read entry of any kind.
            victim = min(self.entries.values(), key=lambda e: e.last_read_at)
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
                    await self._store_after_fetch_locked(idx, job)
                else:
                    # Rule: a failed fetch never removes an existing block.
                    self.log(
                        "fetch-fail-kept-old",
                        idx,
                        kept=idx in self.entries,
                        reason=REASON_REFRESH if job.reason == REASON_REFRESH else job.reason,
                    )
            job.done.set()

    async def _store_after_fetch_locked(self, idx: int, job: FetchJob) -> None:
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
            return

        # No entry: need a free slot. Startup reads may oversubscribe slightly;
        # prewarm reserved its slot up front.
        while self._reserved() >= self.capacity:
            if not self.entries:
                self.log("store-oversubscribed", idx, kind=kind)
                break
            self._evict_one_locked(idx)
        self.entries[idx] = Entry(index=idx, data=job.data, kind=kind, used=(kind == KIND_STARTUP))
        self.log("store", idx, kind=kind, waiters=sorted(job.waiters))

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
            stored_kind=KIND_STARTUP,
        )
        return {
            "block": idx,
            "result": "miss",
            "shared_inflight": shared,
            "origin_fetch": True,
            "data": data,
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
            "stats": {str(i): self.stats.get(i, {}) for i in self.stats},
        }
