"""Shared constants and helpers for the origin and cache services."""
from __future__ import annotations

# A tiny "VM image": 16 blocks x 4 KiB = 64 KiB.
BLOCK_SIZE = 4096
BLOCK_COUNT = 16
IMAGE_SIZE = BLOCK_SIZE * BLOCK_COUNT

# Origin behaviour knobs (per-block overrides, block index -> value).
DEFAULT_DELAY = 0.0
DEFAULT_FAIL_TIMES = 0


def block_payload(index: int) -> bytes:
    """Deterministic, human-recognisable content for a given image block."""
    header = f"BLOCK {index:03d} / {BLOCK_COUNT:03d}\n".encode("ascii")
    marker = f"<<< block-{index:03d} payload >>>\n".encode("ascii")
    body = marker * ((BLOCK_SIZE // len(marker)) + 1)
    return (header + body)[:BLOCK_SIZE]
