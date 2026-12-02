"""Tests for ipad-tablet. No Hyprland, GPU, uinput or iPad needed:
the end-to-end test runs the real server against fake hyprctl and wf-recorder."""

import asyncio
import json
import os
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest
from websockets.asyncio.client import connect
from websockets.exceptions import InvalidStatus

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import server  # noqa: E402

EV_KEY, EV_ABS = server.EV_KEY, server.EV_ABS


def fake_jpeg(scan=b"\x12\x34\xff\x00\x56"):
    """Smallest byte layout jpeg_end has to understand. The DQT segment contains
    FF D9 on purpose: a naive search for the end marker would stop there."""
    seg = lambda marker, body: b"\xff" + bytes([marker]) + (len(body) + 2).to_bytes(2, "big") + body  # noqa: E731
    return (b"\xff\xd8" + seg(0xE0, b"JFIF\x00") + seg(0xDB, b"\x00\xff\xd9\x01")
            + seg(0xDA, b"\x01\x00") + scan + b"\xff\xd9")


# ---- jpeg_end ----------------------------------------------------------------
def test_jpeg_end_skips_ff_d9_inside_header_segments():
    j = fake_jpeg()
    assert server.jpeg_end(j, 0) == len(j)


def test_jpeg_end_finds_each_frame_in_a_stream():
    a, b = fake_jpeg(), fake_jpeg(b"\x99" * 50)
    buf = a + b
    end = server.jpeg_end(buf, 0)
    assert end == len(a)
    assert server.jpeg_end(buf, end) == len(buf)


@pytest.mark.parametrize("cut", [3, 10, -1])
def test_jpeg_end_reports_incomplete_frames(cut):
    assert server.jpeg_end(fake_jpeg()[:cut], 0) == -1


def test_jpeg_end_rejects_garbage_after_soi():
    with pytest.raises(ValueError):
        server.jpeg_end(b"\xff\xd8\x00\x00\x00\x00", 0)


# ---- Pen: the evdev frames a real tablet would send -------------------------
@pytest.fixture
def pen():
    p = server.Pen(dry_run=True)
    p.frames = []
    p._emit = p.frames.append
    return p


def keys(frame):
    return {(c, v) for t, c, v in frame if t == EV_KEY}


def absval(frame, code):
    return next(v for t, c, v in frame if t == EV_ABS and c == code)


def test_first_contact_enters_proximity_at_zero_pressure(pen):
    # libinput treats pressure at proximity-in as a worn-pen offset, so a stroke
    # that starts with contact has to announce the pen first at zero pressure
    pen.sample("d", 0.5, 0.5, 0.7, 0, 0)
    prox, touch = pen.frames
    assert (server.BTN_TOOL_PEN, 1) in keys(prox)
    assert absval(prox, server.ABS_PRESSURE) == 0
    assert (server.BTN_TOUCH, 1) in keys(touch)
    assert absval(touch, server.ABS_PRESSURE) > 0


def test_light_touch_still_clears_the_tip_threshold(pen):
    pen.sample("d", 0.5, 0.5, 0.0, 0, 0)
    assert absval(pen.frames[-1], server.ABS_PRESSURE) == round(server.P_MAX * server.P_FLOOR)


def test_full_stroke(pen):
    pen.sample("h", 0.0, 0.0, 0, 0, 0)
    pen.sample("d", 1.0, 1.0, 1.0, 30, -30)
    assert absval(pen.frames[-1], server.ABS_X) == server.XY_MAX
    assert absval(pen.frames[-1], server.ABS_PRESSURE) == server.P_MAX
    assert absval(pen.frames[-1], server.ABS_TILT_X) == 30
    pen.sample("u", 1.0, 1.0, 0, 0, 0)
    assert (server.BTN_TOUCH, 0) in keys(pen.frames[-1])
    assert absval(pen.frames[-1], server.ABS_PRESSURE) == 0
    pen.sample("o", 0, 0, 0, 0, 0)
    assert keys(pen.frames[-1]) == {(server.BTN_TOOL_PEN, 0)}
    assert not pen.inrange and not pen.touching


def test_switching_to_eraser_lifts_the_pen_first(pen):
    pen.sample("d", 0.5, 0.5, 0.5, 0, 0)
    pen.set_tool(eraser=True)
    assert {(server.BTN_TOUCH, 0), (server.BTN_TOOL_PEN, 0)} <= keys(pen.frames[-1])
    pen.sample("h", 0.5, 0.5, 0, 0, 0)
    assert (server.BTN_TOOL_RUBBER, 1) in keys(pen.frames[-2])


def test_release_is_a_no_op_when_out_of_range(pen):
    pen.release()
    assert pen.frames == []


# ---- input checks -------------------------------------------------------------
def test_num_clamps_and_rejects_non_finite():
    assert server.num(5, 0, 1) == 1
    assert server.num(-400, -90, 90) == -90
    assert server.num("0.25", 0, 1) == 0.25
    for bad in ("nan", "inf", float("nan")):
        with pytest.raises(ValueError):
            server.num(bad, 0, 1)


def test_map_to_never_passes_odd_names_to_hyprctl(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("hyprctl must not be called")

    monkeypatch.setattr(server.subprocess, "run", boom)
    assert server.map_to('HDMI-A-1" }) os.execute("x') == "bad monitor name"


def test_capture_command_gpu_and_cpu():
    sc = server.Screen(None, quality=50, fps=30)
    sc.gpu = True
    gpu = " ".join(sc.cmd("HDMI-A-1", 1600, 900))
    assert "mjpeg_vaapi" in gpu and "scale_vaapi=w=1600:h=900" in gpu and "-o HDMI-A-1" in gpu
    sc.gpu = False
    cpu = " ".join(sc.cmd("HDMI-A-1", 1600, 900))
    assert "-c mjpeg " in cpu and "qmin=8" in cpu and "scale=1600:900" in cpu


# ---- end to end -----------------------------------------------------------------
FAKE_HYPRCTL = """
import json, sys
if sys.argv[1:2] == ["monitors"]:
    print(json.dumps([{"name": "FAKE-1", "width": 1920, "height": 1080, "transform": 0}]))
else:
    print("ok")
"""

FAKE_WF_RECORDER = f"""
import sys, time
frame = {fake_jpeg()!r}
while True:
    sys.stdout.buffer.write(frame)
    sys.stdout.buffer.flush()
    time.sleep(0.05)
"""


@pytest.fixture(scope="module")
def live(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("live")
    bin_dir = tmp / "bin"
    bin_dir.mkdir()
    for name, body in (("hyprctl", FAKE_HYPRCTL), ("wf-recorder", FAKE_WF_RECORDER)):
        p = bin_dir / name
        p.write_text(f"#!{sys.executable}\n{body}")
        p.chmod(0o755)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    log = open(tmp / "server.log", "w")  # noqa: SIM115
    env = {"PATH": str(bin_dir), "HOME": str(tmp)}
    proc = subprocess.Popen([sys.executable, str(ROOT / "server.py"), "--host", "127.0.0.1",
                             "--port", str(port), "--dry-run"], env=env, stdout=log, stderr=log)
    for _ in range(100):
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.1).close()
            break
        except OSError:
            time.sleep(0.05)
    token = (tmp / ".config" / "ipad-tablet" / "token").read_text().strip()
    assert oct(os.stat(tmp / ".config" / "ipad-tablet" / "token").st_mode & 0o777) == "0o600"
    yield {"port": port, "token": token, "log": tmp / "server.log"}
    proc.terminate()
    proc.wait(5)
    log.close()


def run(coro):
    return asyncio.run(asyncio.wait_for(coro, 10))


def test_serves_the_page(live):
    with urllib.request.urlopen(f"http://127.0.0.1:{live['port']}/") as r:
        assert r.status == 200
        assert "text/html" in r.headers["Content-Type"]
        assert b'<canvas id="ink">' in r.read()


@pytest.mark.parametrize("key, origin", [("wrong", None), (None, "http://evil.example")])
def test_rejects_bad_key_or_foreign_origin(live, key, origin):
    url = f"ws://127.0.0.1:{live['port']}/ws?k={key or live['token']}"

    async def go():
        with pytest.raises(InvalidStatus) as e:
            async with connect(url, origin=origin):
                pass
        assert e.value.response.status_code == 403

    run(go())


def test_pen_and_screen_end_to_end(live):
    url = f"ws://127.0.0.1:{live['port']}/ws?k={live['token']}"

    async def go():
        async with connect(url) as ws:
            hello = json.loads(await ws.recv())
            assert hello["mons"] == ["FAKE-1"] and hello["cur"] == "FAKE-1"
            assert hello["aspect"] == pytest.approx(16 / 9)

            await ws.send(json.dumps([["t", 1.0], ["h", 0.5, 0.5, 0, 0, 0], ["o", 0, 0, 0, 0, 0]]))
            await ws.send(json.dumps(["video", True, 9999, 9999]))   # gets capped
            frames = []
            while len(frames) < 3:
                m = await ws.recv()
                if isinstance(m, bytes):
                    frames.append(m)
            assert all(f == fake_jpeg() for f in frames)

            await ws.send(json.dumps(["ping", 42]))
            while not isinstance(m := await ws.recv(), str) or "pong" not in m:
                pass
            assert json.loads(m) == {"pong": 42}

    run(go())
    # dry-run pen prints its frames; stdout is a file, so wait for the flush on disconnect
    deadline = time.monotonic() + 3
    while f"(1, {server.BTN_TOOL_PEN}, 1)" not in live["log"].read_text():
        assert time.monotonic() < deadline, live["log"].read_text()
        time.sleep(0.05)
