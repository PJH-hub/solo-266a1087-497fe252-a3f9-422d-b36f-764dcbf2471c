"""Acceptance checks for the host-to-host startup-block handover (A -> B).

Prerequisites: origin + cache A + cache B running (docker compose, or the
three local processes described in the README).  Defaults match compose:

    python3 tests/test_handover.py
    python3 tests/test_handover.py --base-b http://localhost:8080 \
        --base-a http://localhost:8082 --origin http://localhost:8081

The script uses only the Python standard library.  The final "A is gone"
check is a documented manual step (stop cache-a, confirm B still reads with the
origin failing); this suite covers the logic that makes it possible.
"""
from __future__ import annotations

import argparse
import base64
import json
import sys
import threading
import time
import urllib.error
import urllib.request

PASS = 0
FAIL = 0


def req(method: str, url: str, body=None, expect_error: bool = False, timeout: float = 40):
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(url, data=data, method=method)
    if data is not None:
        r.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(r, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        payload = e.read().decode()
        try:
            payload = json.loads(payload)
        except Exception:
            pass
        if expect_error:
            return e.code, payload
        raise AssertionError(f"{method} {url} -> HTTP {e.code}: {payload}")


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS  {name}")
    else:
        FAIL += 1
        print(f"  FAIL  {name}  {detail}")


def wait_ready(base: str, path: str = "/api/meta") -> None:
    deadline = time.time() + 40
    while time.time() < deadline:
        try:
            req("GET", f"{base}{path}")
            return
        except Exception:
            time.sleep(0.3)
    raise RuntimeError(f"{base} did not become ready")


def state(base: str) -> dict:
    return req("GET", f"{base}/api/state")[1]


def entries(base: str) -> dict[int, dict]:
    return {e["block"]: e for e in state(base)["entries"]}


def origin_counts(origin: str) -> dict[str, int]:
    return req("GET", f"{origin}/stats")[1]["per_block"]


def reset_all(b: str, a: str, origin: str) -> None:
    req("POST", f"{b}/api/reset", {})
    req("POST", f"{a}/api/reset", {})
    req("POST", f"{origin}/stats/reset", {})


def payload_of(idx: int) -> bytes:
    header = f"BLOCK {idx:03d} / 016\n".encode("ascii")
    marker = f"<<< block-{idx:03d} payload >>>\n".encode("ascii")
    body = marker * ((4096 // len(marker)) + 1)
    return (header + body)[:4096]


def prewarm(base: str, blocks: list[int]) -> dict:
    return req("POST", f"{base}/api/prewarm", {"blocks": blocks})[1]


def run(b: str, a: str, origin: str) -> int:
    wait_ready(b)
    wait_ready(a)
    wait_ready(origin, "/blocks/meta")
    cap = req("GET", f"{b}/api/meta")[1]["capacity"]

    print("# H1. mixed batch: B-resident blocks count, A-resident blocks are taken")
    reset_all(b, a, origin)
    prewarm(a, [0, 1, 2, 3])            # what A has resident (incl. startup blocks)
    req("GET", f"{a}/api/blocks/2")     # read -> converts to startup on A
    prewarm(b, [5])                     # B already caches 5
    before_origin = origin_counts(origin)
    _, r = req("POST", f"{b}/api/handover", {"blocks": [0, 1, 2, 5], "delay_seconds": 0})
    check("handover commits as one batch",
          r["action"] == "committed" and r["reason"] == "ok", str(r))
    check("B-resident block counted, not re-taken",
          5 in r["already_resident"] and 5 not in r["committed_blocks"], str(r))
    check("A-resident blocks committed to B", r["committed_blocks"] == [0, 1, 2], str(r))
    check("handover itself never touched the origin",
          origin_counts(origin) == before_origin, f"{before_origin} -> {origin_counts(origin)}")
    ents = entries(b)
    check("handed-over blocks are startup-capable (kind=handover)",
          all(ents[i]["kind"] == "handover" for i in (0, 1, 2)), str(ents))
    # Verify via B's ordinary read: hit, no origin traffic, correct bytes.
    counts_before = origin_counts(origin)
    _, hit = req("GET", f"{b}/api/blocks/0")
    data = base64.b64decode(hit["content"]["base64"])
    check("B read after handover is a hit", hit["result"] == "hit", str(hit.get("result")))
    check("B read returns the original block content",
          data == payload_of(0), f"{len(data)} bytes")
    check("hit caused no origin fetch", origin_counts(origin) == counts_before,
          str(origin_counts(origin)))

    print("# H2. missing block rejects the whole batch (nothing half-written)")
    reset_all(b, a, origin)
    prewarm(a, [1, 2])
    req("GET", f"{a}/api/blocks/1")     # 0 is deliberately absent on A
    prewarm(b, [7])
    _, r = req("POST", f"{b}/api/handover", {"blocks": [0, 1, 2], "delay_seconds": 0})
    check("missing block rejects the batch",
          r["action"] == "rejected" and r["reason"] == "handover-missing-blocks", str(r))
    check("rejection names the missing block", r.get("missing_blocks") == [0], str(r))
    ents = entries(b)
    check("no partial write: only B's pre-existing block remains",
          set(ents) == {7}, str(sorted(ents)))
    check("rejected batch never touched the origin",
          origin_counts(origin).get("0", 0) == 0 and origin_counts(origin).get("1", 0) == 1,
          str(origin_counts(origin)))
    check("rejection released its staged slots",
          state(b)["handovers"] == [] and state(b)["reserved"] <= state(b)["used"],
          str(state(b)["handovers"]))

    print("# H3. insufficient free space rejects up front; never evicts B's blocks")
    reset_all(b, a, origin)
    prewarm(a, [8, 9, 10, 11])          # resident on A, absent from B
    prewarm(b, list(range(cap)))        # B is completely full (0..cap-1)
    before = entries(b)
    before_counts = origin_counts(origin)
    _, r = req("POST", f"{b}/api/handover", {"blocks": [8, 9, 10, 11], "delay_seconds": 0})
    check("full B rejects for insufficient space",
          r["action"] == "rejected" and r["reason"] == "handover-insufficient-space", str(r))
    check("rejection reports needed and free slots",
          r["needed_blocks"] == [8, 9, 10, 11] and r["free_slots"] == 0, str(r))
    check("B's cached blocks untouched by rejection", entries(b) == before, "entries changed")
    check("no fetch to origin during/after rejection",
          origin_counts(origin) == before_counts, str(origin_counts(origin)))
    check("space rejection held no staged slots",
          state(b)["handovers"] == [] and state(b)["reserved"] == cap,
          str(state(b)["handovers"]))

    print("# H4. slow handover: ordinary reads proceed; a read with no usable slot still returns bytes")
    reset_all(b, a, origin)
    prewarm(a, [0, 1, 2, 3, 4, 5])
    cap = req("GET", f"{b}/api/meta")[1]["capacity"]
    sel = [0, 1, 2]                      # 3 slots needed
    fill = [i for i in range(16) if i not in sel][: cap - len(sel)]
    prewarm(b, fill)                     # exactly 3 free, evictable, slots left
    read_block = next(i for i in range(16) if i not in sel and i not in fill)
    out = {}

    def do_handover():
        out["r"] = req("POST", f"{b}/api/handover", {"blocks": sel, "delay_seconds": 1.0})[1]

    th = threading.Thread(target=do_handover)
    t0 = time.time()
    th.start()
    time.sleep(0.5)
    hs = state(b)["handovers"]
    check("slow handover is visible with slots held, not yet committed",
          hs and hs[0]["held_slots"] and not hs[0]["received"] and
          set(hs[0]["held_slots"]) == set(sel) and hs[0]["received"] == [], str(hs))
    # 4a. Ordinary read while slots are held: allowed to evict an existing
    # block (handover only forbids *itself* from evicting), must stay fast.
    t1 = time.time()
    _, rr = req("GET", f"{b}/api/blocks/{read_block}")
    dt = time.time() - t1
    check("unrelated startup read during slow handover is fast (<1s)", dt < 1.0, f"{dt:.2f}s")
    check("unrelated read fetched from origin", rr["result"] == "miss", str(rr.get("result")))
    check("unrelated read still returned the bytes",
          rr.get("content") and
          base64.b64decode(rr["content"]["base64"]) == payload_of(read_block),
          str(rr.get("content", {}).get("bytes")))
    check("read used the eviction path while handover slots were held",
          any(e["event"] == "evict" for e in state(b)["events"]), "no evict event")
    th.join(timeout=15)
    check("slow handover still committed", out.get("r", {}).get("action") == "committed",
          str(out.get("r")))
    ents = entries(b)
    check("handover committed all selected blocks",
          all(i in ents and ents[i]["kind"] == "handover" for i in sel), str(sorted(ents)))
    check("whole slow handover took about len(sel)*delay",
          0.8 <= time.time() - t0 <= len(sel) * 1.0 + 2.0, f"{time.time() - t0:.2f}s")

    print("# H4b. handover holds all remaining free slots: read returns bytes, stores nothing")
    reset_all(b, a, origin)
    cap = req("GET", f"{b}/api/meta")[1]["capacity"]
    # B holds cap-3 blocks, all of them selected for the handover (so they are
    # pinned); A contributes the other 3.  While those 3 staged slots are held,
    # every slot of B is pinned and an ordinary read has nowhere to go.
    resident_on_b = [i for i in range(cap - 3)]
    needed_from_a = [cap - 3, cap - 2, cap - 1]
    prewarm(b, resident_on_b)
    prewarm(a, needed_from_a)
    sel = resident_on_b + needed_from_a
    read_block = cap                     # uncached everywhere
    out = {}

    def do_handover2():
        out["r"] = req("POST", f"{b}/api/handover", {"blocks": sel, "delay_seconds": 1.0})[1]

    th = threading.Thread(target=do_handover2)
    th.start()
    time.sleep(0.4)
    before_origin = origin_counts(origin)
    before_entries = set(entries(b))
    t1 = time.time()
    _, rr = req("GET", f"{b}/api/blocks/{read_block}")
    dt = time.time() - t1
    check("read during slot-exhausting handover is still fast (<1s)", dt < 1.0, f"{dt:.2f}s")
    check("read fetched from origin", rr["result"] == "miss" and rr["origin_fetch"] is True,
          str(rr.get("result")))
    check("read reports no usable slot", rr.get("store_no_slot") is True, str(rr.get("store_no_slot")))
    check("read still returned all block bytes",
          rr.get("content") and
          base64.b64decode(rr["content"]["base64"]) == payload_of(read_block),
          str(rr.get("content", {}).get("bytes")))
    check("origin did serve the read (so bytes came from origin)",
          origin_counts(origin)[str(read_block)] == before_origin[str(read_block)] + 1,
          str(origin_counts(origin)))
    check("read did not evict any entry (all entries pinned or already used)",
          set(entries(b)) == before_entries, f"{sorted(before_entries)} -> {sorted(entries(b))}")
    th.join(timeout=15)
    check("handover committed normally after the no-slot read",
          out.get("r", {}).get("action") == "committed", str(out.get("r")))
    ents = entries(b)
    check("A-contributed blocks present as handover after commit",
          all(i in ents and ents[i]["kind"] == "handover" for i in needed_from_a),
          str(sorted(ents)))
    check("B-resident selected blocks still there (counted, untouched)",
          all(i in ents for i in resident_on_b), str(sorted(ents)))
    check("no-slot read block was not cached", read_block not in ents, str(sorted(ents)))

    print("# H5. after handover the blocks come from B with zero origin traffic")
    counts_before = origin_counts(origin)
    for i in sel:
        _, rr = req("GET", f"{b}/api/blocks/{i}")
        data = base64.b64decode(rr["content"]["base64"])
        check(f"B block {i}: hit with original bytes",
              rr["result"] == "hit" and data == payload_of(i), str(rr.get("result")))
    check("all post-handover reads avoided the origin",
          origin_counts(origin) == counts_before, str(origin_counts(origin)))

    print("# H6. a second handover while one is running is refused")
    reset_all(b, a, origin)
    prewarm(a, [0, 1, 2, 3])

    def slow():
        req("POST", f"{b}/api/handover", {"blocks": [0, 1], "delay_seconds": 1.0})

    th = threading.Thread(target=slow)
    th.start()
    time.sleep(0.5)
    _, r = req("POST", f"{b}/api/handover", {"blocks": [2, 3], "delay_seconds": 0})
    check("concurrent handover refused as busy",
          r["action"] == "rejected" and r["reason"] == "handover-busy", str(r))
    th.join(timeout=10)
    check("first handover completed normally",
          all(i in entries(b) for i in (0, 1)), str(sorted(entries(b))))

    print("# H7. source host data endpoint only serves resident blocks")
    reset_all(b, a, origin)
    prewarm(a, [4])
    _, r = req("GET", f"{a}/api/handover/data?blocks=4,7")
    check("source returns resident block",
          "4" in r["blocks"] and r["origin_fetch"] is False, str(list(r["blocks"])))
    check("source reports non-resident block as missing (no origin fallback)",
          r["missing"] == [7], str(r["missing"]))
    check("source lookup did not fetch block 7 from the origin",
          origin_counts(origin).get("7", 0) == 0, str(origin_counts(origin)))

    print(f"\n== {PASS} passed, {FAIL} failed ==")
    return 1 if FAIL else 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-b", default="http://localhost:8080")
    ap.add_argument("--base-a", default="http://localhost:8082")
    ap.add_argument("--origin", default="http://localhost:8081")
    args = ap.parse_args()
    sys.exit(run(args.base_b, args.base_a, args.origin))
