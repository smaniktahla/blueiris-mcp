"""MCP server exposing a Blue Iris NVR: camera status, snapshots, the clip/alert
archive, and PTZ control.

Configuration is via environment variables:

- ``BI_URL`` -- Blue Iris web server base URL (default ``http://localhost:81``)
- ``BI_USER`` -- Blue Iris account username (required)
- ``BI_PASSWORD`` -- Blue Iris account password (required)

Run directly with stdio transport (the standard way to wire this into an
MCP client's config, e.g. as a ``command``/``args`` entry):

    BI_URL=http://camera-host:81 BI_USER=... BI_PASSWORD=... blueiris-mcp
"""

from __future__ import annotations

import os

from mcp.server.fastmcp import FastMCP, Image

from . import client
from .client import BlueIrisConfig, BlueIrisError, PTZ_DIRECTIONAL, PTZ_INSTANT

mcp = FastMCP("blueiris")


def _config() -> BlueIrisConfig:
    user = os.environ.get("BI_USER")
    password = os.environ.get("BI_PASSWORD")
    if not user or not password:
        raise BlueIrisError("BI_USER and BI_PASSWORD must be set")
    url = os.environ.get("BI_URL", "http://localhost:81").rstrip("/")
    return BlueIrisConfig(url=url, user=user, password=password)


@mcp.tool()
async def list_cameras() -> list[dict]:
    """List configured Blue Iris cameras with live health status.

    Each entry includes ``is_no_signal`` (true when the feed is down and
    Blue Iris is showing its grey "no video" placeholder -- this is
    different from ``is_online``, which only means the camera isn't
    disabled), ``fps``, ``error``, and ``ptz_capable``.
    """
    cfg = _config()
    return await client.list_cameras(cfg)


@mcp.tool()
async def get_snapshot(camera: str, pos_ms: int | None = None) -> Image:
    """Fetch a JPEG frame from a camera.

    Omit ``pos_ms`` for the current live frame. Pass ``pos_ms`` (Unix epoch
    milliseconds) to pull a historical frame instead -- use ``list_clips``
    or ``list_alerts`` to find a timestamp of interest first (their
    ``date`` field is epoch *seconds*; multiply by 1000).
    """
    cfg = _config()
    jpeg_bytes = await client.get_snapshot(cfg, camera, pos_ms)
    return Image(data=jpeg_bytes, format="jpeg")


@mcp.tool()
async def list_clips(camera: str, limit: int | None = 20) -> list[dict]:
    """List recorded video segments for a camera, newest first.

    Covers Blue Iris's full retention window for that camera (typically a
    few days, depending on configured storage limits -- there's no
    separate date-range filter on this endpoint, it returns everything
    currently on disk). Each entry's ``date`` (epoch seconds) and ``msec``
    (segment duration) can be used with ``get_snapshot`` to pull a frame
    from within that segment.
    """
    cfg = _config()
    return await client.list_clips(cfg, camera, limit)


@mcp.tool()
async def list_alerts(camera: str, limit: int | None = 20) -> list[dict]:
    """List motion/AI alerts for a camera, newest first.

    This is the fast path for "who/what triggered this camera and when" --
    Blue Iris's own ``memo`` field carries AI recognition results when
    available (e.g. ``"Rahi:74%"`` for a matched face), so this often
    answers identity questions directly without a separate face-recognition
    lookup. ``date`` is epoch seconds, same convention as ``list_clips``.
    """
    cfg = _config()
    return await client.list_alerts(cfg, camera, limit)


@mcp.tool()
async def ptz(camera: str, action: str, duration_s: float = 0.5, preset: int | None = None) -> dict:
    """Pan/tilt/zoom a PTZ-capable camera, or jump to a saved preset.

    ``action`` is one of: left, right, up, down (momentary move, held for
    ``duration_s`` seconds, capped at 3.0), home, zoom_in, zoom_out, stop,
    or goto_preset (requires ``preset``, 0-99).

    Only cameras with PTZ hardware respond -- check ``list_cameras``'
    ``ptz_capable`` field first. If this Blue Iris instance has an
    automated pipeline that also drives a camera's PTZ (e.g. a monitoring
    script using a dedicated preset slot), avoid sending competing PTZ
    commands to that camera at the same time -- Blue Iris does not
    arbitrate between simultaneous PTZ sources and the result is erratic
    movement.
    """
    cfg = _config()

    if action in PTZ_DIRECTIONAL:
        return await client.ptz_move(cfg, camera, action, duration_s)
    if action in PTZ_INSTANT:
        return await client.ptz_button(cfg, camera, PTZ_INSTANT[action], action)
    if action == "goto_preset":
        if preset is None or not (0 <= preset <= 99):
            raise BlueIrisError("goto_preset requires an integer 'preset' in 0-99")
        return await client.ptz_button(cfg, camera, 100 + preset, f"goto_preset_{preset}")

    valid = sorted(list(PTZ_DIRECTIONAL) + list(PTZ_INSTANT) + ["goto_preset"])
    raise BlueIrisError(f"unknown action {action!r}. Valid actions: {valid}")


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
