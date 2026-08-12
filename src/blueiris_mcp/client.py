"""Async client for the Blue Iris NVR JSON API.

Blue Iris (https://blueirissoftware.com/) exposes a JSON-RPC-style API at
``/json`` on its web server port, plus two plain HTTP endpoints for frame
retrieval (``/image/<camera>`` for live, ``/time/<camera>`` for historical).

Authentication is a two-step session handshake, not a bearer token:

1. ``POST /json {"cmd": "login"}`` returns a per-connection ``session`` id.
2. ``POST /json {"cmd": "login", "session": <id>, "response": <hash>}``
   where ``hash = md5("{user}:{session}:{password}")`` (a single MD5 pass,
   no realm string -- this is Blue Iris's own scheme, not HTTP digest auth).

This client re-authenticates on every call rather than caching a session,
since Blue Iris sessions are cheap to establish and call volume through an
MCP tool is inherently low (a human or LLM driving it, not a hot loop).
"""

from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass
from typing import Any, Optional

import httpx


class BlueIrisError(RuntimeError):
    """Raised for any Blue Iris API failure (auth, transport, or protocol)."""


@dataclass
class BlueIrisConfig:
    url: str
    user: str
    password: str


async def _login(client: httpx.AsyncClient, cfg: BlueIrisConfig) -> str:
    handshake = await client.post(f"{cfg.url}/json", json={"cmd": "login"})
    handshake.raise_for_status()
    data = handshake.json()
    session = data.get("session")
    if not session:
        raise BlueIrisError(f"login handshake returned no session: {data}")

    response_hash = hashlib.md5(f"{cfg.user}:{session}:{cfg.password}".encode()).hexdigest()
    resp = await client.post(
        f"{cfg.url}/json",
        json={"cmd": "login", "session": session, "response": response_hash},
    )
    resp.raise_for_status()
    result = resp.json()
    if result.get("result") != "success":
        raise BlueIrisError(f"login failed: {result}")

    return session


async def _call(cfg: BlueIrisConfig, cmd: str, **params: Any) -> Any:
    """Log in, issue one JSON command, and return its ``data`` field."""
    async with httpx.AsyncClient(timeout=15.0) as client:
        session = await _login(client, cfg)
        resp = await client.post(f"{cfg.url}/json", json={"cmd": cmd, "session": session, **params})
        resp.raise_for_status()
        result = resp.json()

    if result.get("result") != "success":
        raise BlueIrisError(f"{cmd} failed: {result}")
    return result.get("data")


async def list_cameras(cfg: BlueIrisConfig) -> list[dict]:
    """Return configured cameras with live health fields.

    ``isNoSignal`` is the actual "no video / placeholder" state -- distinct
    from ``isOnline``, which just means the camera isn't disabled. A camera
    can be online but signal-lost (feed down, showing Blue Iris's grey
    placeholder). The pseudo-cameras Blue Iris injects (``Index``,
    ``@Index`` -- the "all cameras" group views) are filtered out since
    they aren't real feeds.
    """
    raw = await _call(cfg, "camlist")
    cameras = []
    for cam in raw:
        name = cam.get("optionValue", "")
        if not name or name in ("Index",) or name.startswith("@"):
            continue
        cameras.append({
            "name": name,
            "display_name": cam.get("optionDisplay", name),
            "is_online": cam.get("isOnline"),
            "is_no_signal": cam.get("isNoSignal"),
            "is_paused": cam.get("isPaused"),
            "is_recording": cam.get("isRecording"),
            "ptz_capable": cam.get("ptz"),
            "fps": cam.get("FPS"),
            "error": cam.get("error") or None,
            "new_alerts": cam.get("newalerts"),
            "clip_count": cam.get("nClips"),
        })
    return cameras


async def get_snapshot(cfg: BlueIrisConfig, camera: str, pos_ms: Optional[int] = None) -> bytes:
    """Fetch a JPEG frame -- live if ``pos_ms`` is omitted, else historical.

    ``pos_ms`` is Unix epoch milliseconds. Blue Iris returns JSON (not a
    JPEG) on failure -- e.g. unknown camera or a timestamp outside the
    archive window -- which is surfaced as a ``BlueIrisError``.
    """
    async with httpx.AsyncClient(timeout=20.0) as client:
        session = await _login(client, cfg)

        if pos_ms is not None:
            url = f"{cfg.url}/time/{camera}"
            params = {"jpeg": "", "pos": str(pos_ms), "session": session, "w": "", "h": "", "stream": "0"}
        else:
            url = f"{cfg.url}/image/{camera}"
            params = {"session": session, "w": "", "h": ""}

        resp = await client.get(url, params=params)
        resp.raise_for_status()
        content_type = resp.headers.get("content-type", "")
        if "image" not in content_type:
            raise BlueIrisError(
                f"expected an image, got content-type={content_type!r}: {resp.text[:300]}"
            )
        return resp.content


async def list_clips(cfg: BlueIrisConfig, camera: str, limit: Optional[int] = None) -> list[dict]:
    """List recorded segments for a camera, newest first.

    Covers Blue Iris's full retention window for that camera (no separate
    date-range params exist on this endpoint -- it returns everything
    currently on disk). ``date`` is Unix epoch *seconds*; multiply by 1000
    and pass to ``get_snapshot``'s ``pos_ms`` to pull a frame from within
    a given segment.
    """
    raw = await _call(cfg, "cliplist", camera=camera)
    clips = raw or []
    if limit is not None:
        clips = clips[:limit]
    return clips


async def list_alerts(cfg: BlueIrisConfig, camera: str, limit: Optional[int] = None) -> list[dict]:
    """List motion/AI alerts for a camera, newest first.

    ``memo`` carries Blue Iris's own AI recognition result when available
    (e.g. ``"Rahi:74%"`` for a matched face) -- this answers "who was at
    the door and when" directly, without a separate face-recognition
    pipeline lookup. ``date`` is Unix epoch seconds, same convention as
    ``list_clips``.
    """
    raw = await _call(cfg, "alertlist", camera=camera)
    alerts = raw or []
    if limit is not None:
        alerts = alerts[:limit]
    return alerts


PTZ_DIRECTIONAL = {"left": 0, "right": 1, "up": 2, "down": 3}
PTZ_INSTANT = {"home": 4, "zoom_in": 5, "zoom_out": 6, "stop": 64}
MAX_PTZ_DURATION_S = 3.0


async def ptz_move(cfg: BlueIrisConfig, camera: str, direction: str, duration_s: float) -> dict:
    """Momentary directional move: press, hold ``duration_s``, release."""
    if direction not in PTZ_DIRECTIONAL:
        raise BlueIrisError(f"unknown direction {direction!r}, expected one of {list(PTZ_DIRECTIONAL)}")
    duration_s = max(0.1, min(duration_s, MAX_PTZ_DURATION_S))
    button = PTZ_DIRECTIONAL[direction]

    async with httpx.AsyncClient(timeout=15.0) as client:
        session = await _login(client, cfg)
        start = await client.post(
            f"{cfg.url}/json",
            json={"cmd": "ptz", "camera": camera, "session": session, "button": button, "updown": 1},
        )
        start.raise_for_status()

        import asyncio
        await asyncio.sleep(duration_s)

        stop = await client.post(
            f"{cfg.url}/json",
            json={"cmd": "ptz", "camera": camera, "session": session, "button": button, "updown": 0},
        )
        stop.raise_for_status()

    return {"camera": camera, "action": direction, "duration_s": duration_s}


async def ptz_button(cfg: BlueIrisConfig, camera: str, button: int, action_label: str) -> dict:
    """Fire a single instant PTZ button press (home, zoom, stop, or a preset)."""
    result = await _call(cfg, "ptz", camera=camera, button=button)
    return {"camera": camera, "action": action_label, "result": result}
