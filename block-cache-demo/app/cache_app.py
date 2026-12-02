"""Cache service: aiohttp web app exposing the block cache and the web UI."""
from __future__ import annotations

import asyncio
import base64
import itertools
import json
import os
import pathlib

from aiohttp import ClientError, ClientSession, web

from cache_core import CacheCore
from common import BLOCK_COUNT

routes = web.RouteTableDef()

STATIC_DIR = pathlib.Path(__file__).parent / "static"


class OriginClient:
    def __init__(self, base_url: str, timeout: float) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.session: ClientSession | None = None

    async def startup(self) -> None:
        self.session = ClientSession()

    async def close(self) -> None:
        if self.session is not None:
            await self.session.close()

    async def meta(self) -> dict:
        async with self.session.get(
            f"{self.base_url}/blocks/meta", timeout=self.timeout
        ) as resp:
            resp.raise_for_status()
            return await resp.json()

    async def fetch_block(self, idx: int) -> bytes:
        try:
            async with self.session.get(
                f"{self.base_url}/blocks/{idx}", timeout=self.timeout
            ) as resp:
                if resp.status >= 400:
                    text = await resp.text()
                    raise RuntimeError(f"origin HTTP {resp.status}: {text.strip()[:200]}")
                return await resp.read()
        except ClientError as exc:
            raise RuntimeError(f"origin connection error: {exc}") from exc

    async def get_config(self) -> dict:
        async with self.session.get(f"{self.base_url}/config", timeout=self.timeout) as r:
            r.raise_for_status()
            return await r.json()

    async def set_block_config(self, idx: int, body: dict) -> dict:
        async with self.session.post(
            f"{self.base_url}/config/blocks/{idx}", json=body, timeout=self.timeout
        ) as r:
            text = await r.text()
            if r.status >= 400:
                raise web.HTTPBadGateway(reason=text)
            return await r.json(content_type=None)

    async def reset_config(self) -> dict:
        async with self.session.post(
            f"{self.base_url}/config/reset", timeout=self.timeout
        ) as r:
            r.raise_for_status()
            return await r.json(content_type=None)

    async def reset_stats(self) -> dict:
        async with self.session.post(
            f"{self.base_url}/stats/reset", timeout=self.timeout
        ) as r:
            r.raise_for_status()
            return await r.json(content_type=None)

    async def origin_stats(self) -> dict:
        async with self.session.get(f"{self.base_url}/stats", timeout=self.timeout) as r:
            r.raise_for_status()
            return await r.json()


class PeerClient(OriginClient):
    """Client for another cache host's handover endpoints (no origin access)."""

    async def fetch_resident(self, blocks: list[int]) -> dict:
        query = ",".join(str(i) for i in blocks)
        async with self.session.get(
            f"{self.base_url}/api/handover/data",
            params={"blocks": query},
            timeout=self.timeout,
        ) as r:
            text = await r.text()
            if r.status >= 400:
                raise RuntimeError(f"peer HTTP {r.status}: {text.strip()[:200]}")
            return json.loads(text)

    async def resident(self) -> dict:
        async with self.session.get(
            f"{self.base_url}/api/handover/self", timeout=self.timeout
        ) as r:
            text = await r.text()
            if r.status >= 400:
                raise RuntimeError(f"peer HTTP {r.status}: {text.strip()[:200]}")
            return json.loads(text)


def _data_payload(data: bytes) -> dict:
    preview = data[:128].decode("ascii", errors="replace")
    return {
        "bytes": len(data),
        "preview": preview,
        "base64": base64.b64encode(data).decode("ascii"),
    }


@routes.get("/")
async def index(request: web.Request) -> web.Response:
    return web.FileResponse(STATIC_DIR / "index.html")


@routes.get("/api/meta")
async def meta(request: web.Request) -> web.Response:
    core: CacheCore = request.app["core"]
    app: web.Application = request.app
    return web.json_response(
        {
            "block_count": request.app["block_count"],
            "capacity": core.capacity,
            "origin": request.app["origin"].base_url,
            "host": app["host_name"],
            "handover": {
                "enabled": app["handover_source"] is not None,
                "source": app["handover_source"].base_url if app["handover_source"] else None,
                "default_delay": app["handover_delay"],
            },
        }
    )


@routes.get("/api/state")
async def state(request: web.Request) -> web.Response:
    core: CacheCore = request.app["core"]
    snap = core.snapshot()
    snap["events"] = core.events()[-100:][::-1]
    snap["origin_stats"] = await request.app["origin"].origin_stats()
    snap["origin_config"] = await request.app["origin"].get_config()
    return web.json_response(snap)


@routes.get("/api/blocks/{idx}")
async def read_block(request: web.Request) -> web.Response:
    core: CacheCore = request.app["core"]
    idx = _parse_idx(request, request.app["block_count"])
    result = await core.startup_read(idx)
    if result.get("data") is not None:
        result["content"] = _data_payload(result.pop("data"))
    return web.json_response(result)


@routes.post("/api/blocks/{idx}/prewarm")
async def prewarm_block(request: web.Request) -> web.Response:
    core: CacheCore = request.app["core"]
    idx = _parse_idx(request, request.app["block_count"])
    return web.json_response(await core.request_prewarm(idx))


@routes.post("/api/blocks/{idx}/refresh")
async def refresh_block(request: web.Request) -> web.Response:
    core: CacheCore = request.app["core"]
    idx = _parse_idx(request, request.app["block_count"])
    return web.json_response(await core.refresh_block(idx))


@routes.post("/api/blocks/{idx}/evict")
async def evict_block(request: web.Request) -> web.Response:
    core: CacheCore = request.app["core"]
    idx = _parse_idx(request, request.app["block_count"])
    return web.json_response(await core.evict(idx))


@routes.post("/api/prewarm")
async def prewarm_bulk(request: web.Request) -> web.Response:
    """Prewarm many blocks at once; every block gets its own background task,
    so a slow block cannot block the others (nor startup reads)."""
    core: CacheCore = request.app["core"]
    count = request.app["block_count"]
    try:
        body = await request.json()
        indexes = body["blocks"]
    except Exception:
        raise web.HTTPBadRequest(reason='body must be {"blocks": [0, 1, ...]}')
    if not isinstance(indexes, list):
        raise web.HTTPBadRequest(reason="blocks must be a list")
    indexes = [_validate_idx(i, count) for i in indexes]

    results = await asyncio.gather(*(core.request_prewarm(idx) for idx in indexes))
    return web.json_response({"results": list(results)})


@routes.post("/api/reset")
async def reset(request: web.Request) -> web.Response:
    core: CacheCore = request.app["core"]
    await core.reset()
    try:
        await request.app["origin"].reset_config()
        await request.app["origin"].reset_stats()
    except Exception:  # noqa: BLE001 - best effort
        pass
    return web.json_response({"ok": True})


# --------------------------------------------------------------- handover
# Host A exposes its resident blocks here so host B can take them over.  The
# source endpoint only ever reads A's local cache: it never falls back to the
# origin, which is what lets A be switched off afterwards.
@routes.get("/api/handover/self")
async def handover_self(request: web.Request) -> web.Response:
    core: CacheCore = request.app["core"]
    return web.json_response(
        {
            "host": request.app["host_name"],
            "resident": sorted(core.entries),
            "capacity": core.capacity,
        }
    )


@routes.get("/api/handover/data")
async def handover_data(request: web.Request) -> web.Response:
    core: CacheCore = request.app["core"]
    count = request.app["block_count"]
    raw = request.query.get("blocks", "")
    try:
        wants = [_validate_idx(int(x), count) for x in raw.split(",") if x.strip()]
    except ValueError:
        raise web.HTTPBadRequest(reason="blocks must be comma-separated integers")

    found: dict[str, dict] = {}
    missing: list[int] = []
    for idx in wants:
        entry = core.entries.get(idx)
        if entry is None:
            missing.append(idx)
        else:
            found[str(idx)] = {
                "bytes": len(entry.data),
                "kind": entry.kind,
                "base64": base64.b64encode(entry.data).decode("ascii"),
            }
    return web.json_response(
        {
            "host": request.app["host_name"],
            "blocks": found,
            "missing": missing,
            "origin_fetch": False,
        }
    )


_handover_ids = itertools.count(1)


@routes.get("/api/handover/source")
async def handover_source_info(request: web.Request) -> web.Response:
    """Proxy the source host's resident-block list (avoids cross-origin fetch)."""
    source: PeerClient | None = request.app["handover_source"]
    if source is None:
        raise web.HTTPServiceUnavailable(reason="handover source not configured")
    try:
        return web.json_response(await source.resident())
    except Exception as exc:  # noqa: BLE001
        raise web.HTTPBadGateway(reason=f"source unavailable: {exc}")


@routes.post("/api/handover")
async def start_handover(request: web.Request) -> web.Response:
    """Take over startup blocks from another cache host (host A)."""
    core: CacheCore = request.app["core"]
    source: PeerClient | None = request.app["handover_source"]
    count = request.app["block_count"]
    if source is None:
        raise web.HTTPServiceUnavailable(
            reason="handover source not configured (set PEER_URL)"
        )
    try:
        body = await request.json()
    except Exception:
        raise web.HTTPBadRequest(reason="body must be JSON")
    if not isinstance(body, dict):
        raise web.HTTPBadRequest(reason="body must be a JSON object")
    try:
        blocks = [_validate_idx(int(i), count) for i in body.get("blocks", [])]
    except (TypeError, ValueError):
        raise web.HTTPBadRequest(reason="blocks must be a list of integers")
    delay = float(body.get("delay_seconds", request.app["handover_delay"]))
    if delay < 0:
        raise web.HTTPBadRequest(reason="delay_seconds must be >= 0")
    handover_id = f"h{next(_handover_ids)}"

    async def collect(needed: list[int]) -> dict[int, bytes]:
        payload = await source.fetch_resident(needed)
        return {
            int(k): base64.b64decode(v["base64"])
            for k, v in payload.get("blocks", {}).items()
        }

    result = await core.request_handover(handover_id, blocks, collect, delay=delay)
    result["id"] = handover_id
    result["source"] = source.base_url
    return web.json_response(result)


# Origin fault-injection proxies used by the UI.
@routes.get("/api/origin/config")
async def origin_config(request: web.Request) -> web.Response:
    return web.json_response(await request.app["origin"].get_config())


@routes.post("/api/origin/blocks/{idx}/config")
async def set_origin_block_config(request: web.Request) -> web.Response:
    idx = _parse_idx(request, request.app["block_count"])
    try:
        body = await request.json()
    except Exception:
        raise web.HTTPBadRequest(reason="body must be JSON")
    return web.json_response(await request.app["origin"].set_block_config(idx, body))


@routes.post("/api/origin/config/reset")
async def reset_origin_config(request: web.Request) -> web.Response:
    return web.json_response(await request.app["origin"].reset_config())


def _parse_idx(request: web.Request, count: int) -> int:
    try:
        raw = request.match_info["idx"]
        idx = int(raw)
    except (ValueError, KeyError):
        raise web.HTTPBadRequest(reason="block index must be an integer")
    return _validate_idx(idx, count)


def _validate_idx(idx: int, count: int) -> int:
    if not 0 <= idx < count:
        raise web.HTTPNotFound(reason=f"block index out of range (0..{count - 1})")
    return idx


async def on_startup(app: web.Application) -> None:
    origin: OriginClient = app["origin"]
    await origin.startup()
    try:
        meta = await origin.meta()
        app["block_count"] = int(meta["block_count"])
    except Exception as exc:  # noqa: BLE001
        app.logger.warning("origin meta unavailable, using default: %s", exc)
        app["block_count"] = BLOCK_COUNT
    app["core"] = CacheCore(
        capacity=app["capacity"],
        fetch=origin.fetch_block,
    )
    if app["handover_source"] is not None:
        await app["handover_source"].startup()


async def on_cleanup(app: web.Application) -> None:
    await app["origin"].close()
    if app["handover_source"] is not None:
        await app["handover_source"].close()


def create_app() -> web.Application:
    app = web.Application()
    host_port = int(os.environ.get("PORT", "8080"))
    app["host_name"] = os.environ.get("HOST_NAME", "cache")
    app["origin"] = OriginClient(
        base_url=os.environ.get("ORIGIN_URL", "http://localhost:8081"),
        timeout=float(os.environ.get("ORIGIN_TIMEOUT", "30")),
    )
    app["capacity"] = int(os.environ.get("CACHE_CAPACITY", "8"))
    peer_url = os.environ.get("PEER_URL") or os.environ.get("HANDOVER_SOURCE_URL")
    app["handover_source"] = (
        PeerClient(base_url=peer_url, timeout=float(os.environ.get("PEER_TIMEOUT", "30")))
        if peer_url
        else None
    )
    app["handover_delay"] = float(os.environ.get("HANDOVER_DELAY", "0"))
    app.add_routes(routes)
    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    app.router.add_static("/static", STATIC_DIR, show_index=False)
    return app


if __name__ == "__main__":
    web.run_app(
        create_app(),
        host="0.0.0.0",
        port=int(os.environ.get("PORT", "8080")),
    )
