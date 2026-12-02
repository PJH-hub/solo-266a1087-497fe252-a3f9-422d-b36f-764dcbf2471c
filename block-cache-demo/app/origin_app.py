"""Sample image origin service.

Serves the blocks of a tiny fake VM image and lets operators inject
per-block latency / failures so the cache's slow-fetch and retry behaviour
can be exercised from the web UI.
"""
from __future__ import annotations

import asyncio

from aiohttp import web

from common import BLOCK_COUNT, BLOCK_SIZE, block_payload

routes = web.RouteTableDef()


class OriginState:
    def __init__(self) -> None:
        # block index -> {"delay_seconds": float, "fail_times": int, "failing": bool}
        self.overrides: dict[int, dict] = {}
        # block index -> number of GET requests that reached the origin
        self.fetch_counts: dict[int, int] = {}
        self.total_fetches = 0

    def cfg(self, idx: int) -> dict:
        # Return the live override object so token-style counters
        # (e.g. fail_times) can be decremented in place.
        ov = self.overrides.get(idx)
        if ov is None:
            return {"delay_seconds": 0.0, "fail_times": 0, "failing": False}
        return ov


@routes.get("/")
async def index(request: web.Request) -> web.Response:
    return web.json_response(
        {
            "service": "image-origin",
            "blocks": BLOCK_COUNT,
            "block_size": BLOCK_SIZE,
            "endpoints": [
                "GET /blocks/meta",
                "GET /blocks/{index}",
                "GET/POST /config",
                "POST /config/blocks/{index}",
                "POST /config/reset",
                "GET /stats",
                "POST /stats/reset",
            ],
        }
    )


@routes.get("/blocks/meta")
async def blocks_meta(request: web.Request) -> web.Response:
    return web.json_response({"block_count": BLOCK_COUNT, "block_size": BLOCK_SIZE})


@routes.get("/blocks/{idx}")
async def get_block(request: web.Request) -> web.Response:
    state: OriginState = request.app["state"]
    try:
        idx = int(request.match_info["idx"])
    except ValueError:
        raise web.HTTPBadRequest(reason="block index must be an integer")
    if not 0 <= idx < BLOCK_COUNT:
        raise web.HTTPNotFound(reason=f"block index out of range (0..{BLOCK_COUNT - 1})")

    cfg = state.cfg(idx)
    state.fetch_counts[idx] = state.fetch_counts.get(idx, 0) + 1
    state.total_fetches += 1

    delay = float(cfg["delay_seconds"])
    if delay > 0:
        await asyncio.sleep(delay)

    # Persistent failure switch.
    if cfg["failing"]:
        raise web.HTTPServiceUnavailable(
            reason=f"origin: block {idx} configured as failing"
        )
    # Transient failures: consume one token per attempt.
    if cfg["fail_times"] > 0:
        cfg["fail_times"] -= 1
        raise web.HTTPServiceUnavailable(
            reason=f"origin: injected failure for block {idx}, "
            f"{cfg['fail_times']} left"
        )

    return web.Response(
        body=block_payload(idx),
        headers={
            "Content-Type": "application/octet-stream",
            "X-Block-Index": str(idx),
            "X-Fetch-Count": str(state.fetch_counts[idx]),
        },
    )


@routes.get("/config")
async def get_config(request: web.Request) -> web.Response:
    state: OriginState = request.app["state"]
    return web.json_response(
        {"blocks": {str(i): state.cfg(i) for i in range(BLOCK_COUNT)}}
    )


@routes.post("/config/blocks/{idx}")
async def set_block_config(request: web.Request) -> web.Response:
    state: OriginState = request.app["state"]
    try:
        idx = int(request.match_info["idx"])
    except ValueError:
        raise web.HTTPBadRequest(reason="block index must be an integer")
    if not 0 <= idx < BLOCK_COUNT:
        raise web.HTTPNotFound(reason=f"block index out of range (0..{BLOCK_COUNT - 1})")

    try:
        body = await request.json()
    except Exception:
        raise web.HTTPBadRequest(reason="body must be JSON")
    if not isinstance(body, dict):
        raise web.HTTPBadRequest(reason="body must be a JSON object")

    ov = state.overrides.setdefault(
        idx, {"delay_seconds": 0.0, "fail_times": 0, "failing": False}
    )
    if "delay_seconds" in body:
        delay = float(body["delay_seconds"])
        if delay < 0:
            raise web.HTTPBadRequest(reason="delay_seconds must be >= 0")
        ov["delay_seconds"] = delay
    if "fail_times" in body:
        n = int(body["fail_times"])
        if n < 0:
            raise web.HTTPBadRequest(reason="fail_times must be >= 0")
        ov["fail_times"] = n
    if "failing" in body:
        ov["failing"] = bool(body["failing"])
    return web.json_response({"index": idx, "config": state.cfg(idx)})


@routes.post("/config")
async def set_config_bulk(request: web.Request) -> web.Response:
    """Bulk form: {"blocks": {"3": {"delay_seconds": 2}, "5": {...}}}."""
    state: OriginState = request.app["state"]
    try:
        body = await request.json()
    except Exception:
        raise web.HTTPBadRequest(reason="body must be JSON")
    blocks = body.get("blocks", {})
    if not isinstance(blocks, dict):
        raise web.HTTPBadRequest(reason="blocks must be an object")
    for raw_idx, cfg_body in blocks.items():
        try:
            idx = int(raw_idx)
        except ValueError:
            raise web.HTTPBadRequest(reason=f"bad block index {raw_idx!r}")
        if not 0 <= idx < BLOCK_COUNT or not isinstance(cfg_body, dict):
            raise web.HTTPBadRequest(reason=f"bad config for block {raw_idx!r}")
        ov = state.overrides.setdefault(
            idx, {"delay_seconds": 0.0, "fail_times": 0, "failing": False}
        )
        if "delay_seconds" in cfg_body:
            ov["delay_seconds"] = max(0.0, float(cfg_body["delay_seconds"]))
        if "fail_times" in cfg_body:
            ov["fail_times"] = max(0, int(cfg_body["fail_times"]))
        if "failing" in cfg_body:
            ov["failing"] = bool(cfg_body["failing"])
    return web.json_response({"blocks": {str(i): state.cfg(i) for i in range(BLOCK_COUNT)}})


@routes.post("/stats/reset")
async def reset_stats(request: web.Request) -> web.Response:
    state: OriginState = request.app["state"]
    state.fetch_counts.clear()
    state.total_fetches = 0
    return web.json_response({"ok": True})


@routes.post("/config/reset")
async def reset_config(request: web.Request) -> web.Response:
    state: OriginState = request.app["state"]
    state.overrides.clear()
    return web.json_response({"ok": True})


@routes.get("/stats")
async def stats(request: web.Request) -> web.Response:
    state: OriginState = request.app["state"]
    return web.json_response(
        {
            "total_fetches": state.total_fetches,
            "per_block": {str(i): state.fetch_counts.get(i, 0) for i in range(BLOCK_COUNT)},
        }
    )


def create_app() -> web.Application:
    app = web.Application()
    app["state"] = OriginState()
    app.add_routes(routes)
    return app


if __name__ == "__main__":
    web.run_app(create_app(), host="0.0.0.0", port=8081)
