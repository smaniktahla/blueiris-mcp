"""Unit tests for the Blue Iris API client, fully mocked -- no live NVR needed."""

import hashlib

import httpx
import pytest
import respx

from blueiris_mcp.client import (
    BlueIrisConfig,
    BlueIrisError,
    get_snapshot,
    list_alerts,
    list_cameras,
    list_clips,
    ptz_move,
)

CFG = BlueIrisConfig(url="http://bi.example.test", user="salil", password="hunter2")


def _login_routes(respx_mock, session="sess123"):
    """Register the two-step login handshake respx expects every client call to make."""
    expected_response = hashlib.md5(f"{CFG.user}:{session}:{CFG.password}".encode()).hexdigest()

    respx_mock.post("http://bi.example.test/json", json={"cmd": "login"}).mock(
        return_value=httpx.Response(200, json={"result": "fail", "session": session})
    )
    respx_mock.post(
        "http://bi.example.test/json",
        json={"cmd": "login", "session": session, "response": expected_response},
    ).mock(return_value=httpx.Response(200, json={"result": "success", "session": session}))
    return session


@pytest.mark.asyncio
@respx.mock
async def test_list_cameras_filters_pseudo_cameras_and_maps_fields():
    session = _login_routes(respx.mock)
    respx.post(
        "http://bi.example.test/json",
        json={"cmd": "camlist", "session": session},
    ).mock(return_value=httpx.Response(200, json={
        "result": "success",
        "data": [
            {"optionValue": "Index", "optionDisplay": "+All cameras"},
            {"optionValue": "@Index", "optionDisplay": "+All cameras cycle"},
            {
                "optionValue": "pool", "optionDisplay": "Pool Camera",
                "isOnline": True, "isNoSignal": False, "isPaused": False,
                "isRecording": True, "ptz": True, "FPS": 16.97, "error": "",
                "newalerts": 14, "nClips": 4,
            },
        ],
    }))

    cameras = await list_cameras(CFG)

    assert len(cameras) == 1
    assert cameras[0]["name"] == "pool"
    assert cameras[0]["is_no_signal"] is False
    assert cameras[0]["ptz_capable"] is True
    assert cameras[0]["error"] is None


@pytest.mark.asyncio
@respx.mock
async def test_get_snapshot_live_frame_returns_bytes():
    session = _login_routes(respx.mock)
    respx.get("http://bi.example.test/image/frontdoor").mock(
        return_value=httpx.Response(200, headers={"content-type": "image/jpeg"}, content=b"\xff\xd8fakejpeg")
    )

    data = await get_snapshot(CFG, "frontdoor")

    assert data == b"\xff\xd8fakejpeg"


@pytest.mark.asyncio
@respx.mock
async def test_get_snapshot_historical_frame_passes_pos_ms():
    session = _login_routes(respx.mock)
    route = respx.get("http://bi.example.test/time/pool").mock(
        return_value=httpx.Response(200, headers={"content-type": "image/jpeg"}, content=b"\xff\xd8old")
    )

    await get_snapshot(CFG, "pool", pos_ms=1786551626000)

    assert route.calls.last.request.url.params["pos"] == "1786551626000"


@pytest.mark.asyncio
@respx.mock
async def test_get_snapshot_raises_on_non_image_response():
    session = _login_routes(respx.mock)
    respx.get("http://bi.example.test/image/badcam").mock(
        return_value=httpx.Response(200, headers={"content-type": "application/json"}, text='{"error":"no such camera"}')
    )

    with pytest.raises(BlueIrisError, match="expected an image"):
        await get_snapshot(CFG, "badcam")


@pytest.mark.asyncio
@respx.mock
async def test_list_clips_applies_limit():
    session = _login_routes(respx.mock)
    clips = [{"camera": "frontdoor", "date": 1786551626 - i, "msec": 1000} for i in range(5)]
    respx.post(
        "http://bi.example.test/json",
        json={"cmd": "cliplist", "session": session, "camera": "frontdoor"},
    ).mock(return_value=httpx.Response(200, json={"result": "success", "data": clips}))

    result = await list_clips(CFG, "frontdoor", limit=2)

    assert len(result) == 2
    assert result == clips[:2]


@pytest.mark.asyncio
@respx.mock
async def test_list_alerts_preserves_memo_field():
    session = _login_routes(respx.mock)
    alerts = [{"camera": "frontdoor", "date": 1786549064, "memo": "Rahi:74%"}]
    respx.post(
        "http://bi.example.test/json",
        json={"cmd": "alertlist", "session": session, "camera": "frontdoor"},
    ).mock(return_value=httpx.Response(200, json={"result": "success", "data": alerts}))

    result = await list_alerts(CFG, "frontdoor")

    assert result[0]["memo"] == "Rahi:74%"


@pytest.mark.asyncio
@respx.mock
async def test_ptz_move_sends_press_then_release():
    session = _login_routes(respx.mock)
    press = respx.post(
        "http://bi.example.test/json",
        json={"cmd": "ptz", "camera": "pool", "session": session, "button": 0, "updown": 1},
    ).mock(return_value=httpx.Response(200, json={"result": "success"}))
    release = respx.post(
        "http://bi.example.test/json",
        json={"cmd": "ptz", "camera": "pool", "session": session, "button": 0, "updown": 0},
    ).mock(return_value=httpx.Response(200, json={"result": "success"}))

    result = await ptz_move(CFG, "pool", "left", duration_s=0.01)

    assert press.called and release.called
    assert result["action"] == "left"


@pytest.mark.asyncio
@respx.mock
async def test_login_failure_raises_blueiris_error():
    respx.post("http://bi.example.test/json", json={"cmd": "login"}).mock(
        return_value=httpx.Response(200, json={"result": "fail", "session": "sess123"})
    )
    respx.post("http://bi.example.test/json").mock(
        return_value=httpx.Response(200, json={"result": "fail"})
    )

    with pytest.raises(BlueIrisError, match="login failed"):
        await list_cameras(CFG)
