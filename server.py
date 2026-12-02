#!/usr/bin/env python3
"""Use an iPad + Apple Pencil as a pen tablet for this machine, over Tailscale.

The iPad opens a web page, sends Pencil samples over a WebSocket, and this
script replays them through a virtual uinput tablet (pressure + tilt), which
Hyprland picks up like a real Wacom-style pen.

Security model:
  * listens on the Tailscale IP only (never 0.0.0.0, never the LAN)
  * every WebSocket needs the secret key in ~/.config/ipad-tablet/token
  * the virtual device is a pen only: no keyboard, so a client can't type
  * one client at a time; the pen is released whenever the socket drops
"""
import argparse
import asyncio
import fcntl
import hmac
import json
import math
import os
import re
import secrets
import socket
import struct
import subprocess
import sys
import time
from http import HTTPStatus
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from websockets.asyncio.server import serve
from websockets.datastructures import Headers
from websockets.http11 import Response

HERE = Path(__file__).resolve().parent
TOKEN_FILE = Path.home() / ".config" / "ipad-tablet" / "token"

# ---- uinput constants (checked against <linux/uinput.h> on x86_64) ----------
UI_DEV_SETUP, UI_ABS_SETUP = 0x405C5503, 0x401C5504
UI_SET_EVBIT, UI_SET_KEYBIT, UI_SET_ABSBIT, UI_SET_PROPBIT = (
    0x40045564, 0x40045565, 0x40045567, 0x4004556E)
UI_DEV_CREATE, UI_DEV_DESTROY = 0x5501, 0x5502
EV_SYN, EV_KEY, EV_ABS = 0, 1, 3
BTN_TOOL_PEN, BTN_TOOL_RUBBER, BTN_TOUCH = 0x140, 0x141, 0x14A
ABS_X, ABS_Y, ABS_PRESSURE, ABS_TILT_X, ABS_TILT_Y = 0, 1, 0x18, 0x1A, 0x1B
INPUT_PROP_DIRECT = 1
BUS_VIRTUAL = 6

DEVICE_NAME = "iPad Pencil"
HYPR_DEVICE = "ipad-pencil"          # how Hyprland names it
XY_MAX, P_MAX = 32767, 4095
# libinput decides "tip down" from a pressure threshold, so contact pressure
# starts at this floor instead of 0; otherwise light strokes get dropped.
P_FLOOR = 0.06


class Pen:
    """Virtual pen tablet. kind: 'h' hover, 'd' down, 'm' move, 'u' up, 'o' out."""

    def __init__(self, dry_run=False):
        self.dry = dry_run
        self.tool = BTN_TOOL_PEN
        self.inrange = self.touching = False
        self.fd = None
        if dry_run:
            return
        try:
            self.fd = os.open("/dev/uinput", os.O_WRONLY | os.O_NONBLOCK)
        except PermissionError:
            sys.exit("No write access to /dev/uinput. Run the one-time setup in README.md.")
        def io(req, arg):
            fcntl.ioctl(self.fd, req, arg)
        for ev in (EV_SYN, EV_KEY, EV_ABS):
            io(UI_SET_EVBIT, ev)
        for key in (BTN_TOOL_PEN, BTN_TOOL_RUBBER, BTN_TOUCH):
            io(UI_SET_KEYBIT, key)
        io(UI_SET_PROPBIT, INPUT_PROP_DIRECT)
        # code, min, max, resolution (units/mm for x/y, units/radian for tilt)
        for code, lo, hi, res in ((ABS_X, 0, XY_MAX, 128), (ABS_Y, 0, XY_MAX, 128),
                                  (ABS_PRESSURE, 0, P_MAX, 0),
                                  (ABS_TILT_X, -90, 90, 57), (ABS_TILT_Y, -90, 90, 57)):
            io(UI_SET_ABSBIT, code)
            io(UI_ABS_SETUP, struct.pack("H2x6i", code, 0, lo, hi, 0, 0, res))
        io(UI_DEV_SETUP, struct.pack("4H80sI", BUS_VIRTUAL, 0x1209, 0x7AB1, 1,
                                     DEVICE_NAME.encode(), 0))
        io(UI_DEV_CREATE, 0)

    def _emit(self, events):
        if self.dry:
            print("  ", events)
            return
        buf = b"".join(struct.pack("qqHHi", 0, 0, t, c, v) for t, c, v in events)
        os.write(self.fd, buf + struct.pack("qqHHi", 0, 0, EV_SYN, 0, 0))

    def set_tool(self, eraser):
        new = BTN_TOOL_RUBBER if eraser else BTN_TOOL_PEN
        if new != self.tool:
            self.release()
            self.tool = new

    def release(self):
        ev = []
        if self.touching:
            ev += [(EV_KEY, BTN_TOUCH, 0), (EV_ABS, ABS_PRESSURE, 0)]
        if self.inrange:
            ev += [(EV_KEY, self.tool, 0)]
        if ev:
            self._emit(ev)
        self.inrange = self.touching = False

    def sample(self, kind, x, y, p, tx, ty):
        if kind == "o":
            return self.release()
        axes = [(EV_ABS, ABS_X, round(x * XY_MAX)), (EV_ABS, ABS_Y, round(y * XY_MAX)),
                (EV_ABS, ABS_TILT_X, round(tx)), (EV_ABS, ABS_TILT_Y, round(ty))]
        if not self.inrange:
            # proximity-in at zero pressure first, like a real pen hovering,
            # so libinput doesn't mistake the first contact pressure for an offset
            self._emit([(EV_KEY, self.tool, 1)] + axes + [(EV_ABS, ABS_PRESSURE, 0)])
            self.inrange = True
        contact = kind in ("d", "m")
        ev = list(axes)
        if contact:
            ev.append((EV_ABS, ABS_PRESSURE, round(P_MAX * (P_FLOOR + (1 - P_FLOOR) * p))))
        if contact != self.touching:
            if not contact:
                ev.append((EV_ABS, ABS_PRESSURE, 0))
            ev.append((EV_KEY, BTN_TOUCH, int(contact)))
            self.touching = contact
        self._emit(ev)

    def close(self):
        self.release()
        if self.fd is not None:
            fcntl.ioctl(self.fd, UI_DEV_DESTROY, 0)
            os.close(self.fd)
            self.fd = None


# ---- monitors (Hyprland) ----------------------------------------------------
def monitors():
    try:
        out = subprocess.run(["hyprctl", "monitors", "-j"], capture_output=True,
                             text=True, timeout=3).stdout
        mons = json.loads(out)
    except Exception:
        return {}
    res = {}
    for m in mons:
        w, h = m["width"], m["height"]
        if m.get("transform", 0) % 2:   # rotated 90/270
            w, h = h, w
        res[m["name"]] = w / h
    return res


def map_to(name):
    """Point the virtual pen at one monitor. Name must come from monitors().
    Hyprland 0.57 config is Lua, so per-device settings go through hl.device()."""
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", name):
        return "bad monitor name"
    lua = f'hl.device({{ name = "{HYPR_DEVICE}", output = "{name}" }})'
    r = subprocess.run(["hyprctl", "eval", lua], capture_output=True, text=True, timeout=3)
    return r.stdout.strip()


# ---- screen mirroring -------------------------------------------------------
CAPTURE_LOG = Path.home() / ".cache" / "ipad-tablet" / "capture.log"
RENDER_NODE = "/dev/dri/renderD128"


def jpeg_end(buf, s):
    """Index just past the JPEG that starts at buf[s], or -1 if it isn't complete yet.
    Walks the header segments to SOS, then looks for EOI in the entropy data
    (where 0xFF is always byte-stuffed, so FFD9 can only be the real end)."""
    i = s + 2
    while True:
        if i + 4 > len(buf):
            return -1
        if buf[i] != 0xFF:
            raise ValueError("bad jpeg")
        marker, seglen = buf[i + 1], int.from_bytes(buf[i + 2:i + 4], "big")
        i += 2 + seglen
        if marker == 0xDA:          # start of scan
            break
    e = buf.find(b"\xff\xd9", i)
    return -1 if e < 0 else e + 2


class Screen:
    """Streams one monitor to the client as JPEG frames, using wf-recorder.
    wf-recorder only emits a frame when the screen changes. If the network is
    slower than the screen, older frames are dropped and only the newest is sent."""

    def __init__(self, ws, quality, fps, gpu=True):
        self.ws, self.quality, self.fps = ws, quality, fps
        self.gpu = gpu and os.path.exists(RENDER_NODE)
        self.proc = self.reader = self.sender = None
        self.params = None
        self.latest, self.ready = None, asyncio.Event()

    def cmd(self, output, w, h):
        base = ["wf-recorder", "-y", "-o", output]
        if self.gpu:   # Intel VAAPI: scale + JPEG on the GPU, ~5% CPU
            enc = ["-c", "mjpeg_vaapi", "-d", RENDER_NODE,
                   "-F", f"scale_vaapi=w={w}:h={h}:format=nv12",
                   "-p", f"global_quality={self.quality}"]
        else:          # CPU fallback, ~75% of a core
            q = max(2, min(31, round((100 - self.quality) / 6)))
            enc = ["-c", "mjpeg", "-x", "yuvj420p", "-F", f"scale={w}:{h}:flags=fast_bilinear",
                   "-p", f"qmin={q}", "-p", f"qmax={q}"]
        return base + enc + ["-m", "mjpeg", "-f", "pipe:1"]

    async def start(self, output, w, h):
        if self.params == (output, w, h) and self.proc and self.proc.returncode is None:
            return
        await self.stop()
        CAPTURE_LOG.parent.mkdir(parents=True, exist_ok=True)
        with open(CAPTURE_LOG, "wb") as log:
            self.proc = await asyncio.create_subprocess_exec(
                *self.cmd(output, w, h), stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=log)
        self.params = (output, w, h)
        self.reader = asyncio.create_task(self._read())
        self.sender = asyncio.create_task(self._send())

    async def _read(self):
        buf = bytearray()
        while chunk := await self.proc.stdout.read(1 << 18):
            buf += chunk
            while True:
                s = buf.find(b"\xff\xd8")
                if s < 0:
                    del buf[:-1]
                    break
                try:
                    e = jpeg_end(buf, s)
                except ValueError:          # lost sync; skip this SOI
                    del buf[:s + 2]
                    continue
                if e < 0:
                    del buf[:s]
                    break
                self.latest = bytes(buf[s:e])
                del buf[:e]
                self.ready.set()

    async def _send(self):
        gap, last = 1 / self.fps, 0.0
        loop = asyncio.get_running_loop()
        while True:
            await self.ready.wait()
            if (wait := last + gap - loop.time()) > 0:
                await asyncio.sleep(wait)   # fps cap; newer frames replace this one meanwhile
            self.ready.clear()
            frame, self.latest = self.latest, None
            if frame:
                last = loop.time()
                await self.ws.send(frame)   # waits for the socket to drain

    async def stop(self):
        if self.sender:
            self.sender.cancel()
        if self.proc and self.proc.returncode is None:
            # keep the reader draining stdout until it exits, or it blocks on a full pipe
            self.proc.terminate()           # SIGTERM: wf-recorder exits cleanly
            try:
                await asyncio.wait_for(self.proc.wait(), 1)
            except TimeoutError:
                self.proc.kill()
                await self.proc.wait()
        if self.reader:
            self.reader.cancel()
        self.proc = self.reader = self.sender = self.params = None


# ---- helpers ----------------------------------------------------------------
def load_token():
    if TOKEN_FILE.exists():
        return TOKEN_FILE.read_text().strip()
    TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
    tok = secrets.token_urlsafe(24)
    fd = os.open(TOKEN_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(tok + "\n")
    return tok


def tailscale_ip():
    try:
        return subprocess.run(["tailscale", "ip", "-4"], capture_output=True, text=True,
                              timeout=5, check=True).stdout.split()[0]
    except Exception:
        sys.exit("Couldn't get a Tailscale IP. Is tailscaled running and logged in?")


def tailscale_name():
    try:
        out = subprocess.run(["tailscale", "status", "--json"], capture_output=True,
                             text=True, timeout=5).stdout
        return json.loads(out)["Self"]["DNSName"].rstrip(".")
    except Exception:
        return None


def num(v, lo, hi):
    v = float(v)
    if not math.isfinite(v):
        raise ValueError
    return min(hi, max(lo, v))


# ---- server -----------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--host", help="bind address (default: this machine's Tailscale IP)")
    ap.add_argument("--output", help="monitor to map to (default: largest external)")
    ap.add_argument("--dry-run", action="store_true", help="print events, no uinput")
    ap.add_argument("--new-key", action="store_true", help="rotate the secret key")
    ap.add_argument("--stats", help="log message timing to this file (for lag debugging)")
    ap.add_argument("--video-width", type=int, default=1600,
                    help="max width of the mirrored screen in pixels (default 1600)")
    ap.add_argument("--quality", type=int, default=50,
                    help="JPEG quality for mirroring, 1-100 (default 50)")
    ap.add_argument("--fps", type=int, default=30, help="max mirrored frames per second")
    ap.add_argument("--cpu-encode", action="store_true", help="encode JPEG on the CPU, not VAAPI")
    args = ap.parse_args()

    if args.new_key and TOKEN_FILE.exists():
        TOKEN_FILE.unlink()
    token = load_token()
    host = args.host or tailscale_ip()
    page = (HERE / "index.html").read_bytes()

    mons = monitors()
    current = args.output if args.output in mons else (
        next((n for n in mons if not n.startswith("eDP")), None) or next(iter(mons), None))

    pen = Pen(args.dry_run)
    if current and not args.dry_run:
        map_to(current)

    state = {"conn": None}

    def http(connection, request):
        url = urlsplit(request.path)
        if url.path == "/ws":
            key = parse_qs(url.query).get("k", [""])[0]
            if not hmac.compare_digest(key.encode(), token.encode()):
                return connection.respond(HTTPStatus.FORBIDDEN, "bad key\n")
            origin = request.headers.get("Origin")
            if origin and urlsplit(origin).netloc != request.headers.get("Host"):
                return connection.respond(HTTPStatus.FORBIDDEN, "bad origin\n")
            return None  # go ahead with the WebSocket handshake
        if url.path in ("/", "/index.html"):
            headers = Headers({"Content-Type": "text/html; charset=utf-8",
                               "Cache-Control": "no-store",
                               "Content-Length": str(len(page))})
            return Response(200, "OK", headers, page)
        return connection.respond(HTTPStatus.NOT_FOUND, "not found\n")

    async def hello(ws):
        await ws.send(json.dumps({"mons": list(mons), "cur": current,
                                  "aspect": mons.get(current, 16 / 9)}))

    async def handler(ws):
        nonlocal current
        old = state["conn"]
        if old is not None:
            await old.close(4000, "another device connected")
        state["conn"] = ws
        print(f"connected: {ws.remote_address[0]}", flush=True)
        await hello(ws)
        sock = ws.transport.get_extra_info("socket")
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        stats = open(args.stats, "a") if args.stats else None  # noqa: SIM115 (closed in finally)
        screen = Screen(ws, args.quality, args.fps, gpu=not args.cpu_encode)
        try:
            async for msg in ws:
                # ACK right away: if the iPad's TCP batches small writes (Nagle),
                # Linux's 40 ms delayed ACK would hold each batch back
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_QUICKACK, 1)
                try:
                    data = json.loads(msg)
                    if data and data[0] == "ping":
                        await ws.send(json.dumps({"pong": data[1]}))
                    elif data and data[0] == "video":
                        if data[1] and current:
                            w = int(num(data[2], 160, args.video_width)) // 2 * 2
                            h = int(w / mons[current]) // 2 * 2
                            try:
                                await screen.start(current, w, h)
                            except FileNotFoundError:
                                err = "screen needs wf-recorder: sudo pacman -S wf-recorder"
                                await ws.send(json.dumps({"error": err}))
                        else:
                            await screen.stop()
                    elif data and data[0] == "tool":
                        pen.set_tool(data[1] == "eraser")
                    elif data and data[0] == "mon":
                        if data[1] in mons:          # only names hyprctl gave us
                            pen.release()            # next prox-in sends fresh x and y
                            current = data[1]
                            if not args.dry_run:
                                map_to(current)
                            await screen.stop()      # client re-requests video for the new shape
                            await hello(ws)
                    else:
                        if stats and data and data[0][0] == "t":
                            stats.write(f"{data[0][1]} {time.monotonic() * 1000:.2f} "
                                        f"{len(data) - 1} {data[1][0] if len(data) > 1 else '-'}\n")
                        for s in data[:64]:
                            kind = s[0]
                            if kind not in ("h", "d", "m", "u", "o"):
                                continue
                            pen.sample(kind, num(s[1], 0, 1), num(s[2], 0, 1),
                                       num(s[3], 0, 1), num(s[4], -90, 90), num(s[5], -90, 90))
                except (ValueError, TypeError, IndexError, KeyError):
                    continue  # ignore junk, keep the connection
        finally:
            pen.release()
            await screen.stop()
            if stats:
                stats.close()
            if state["conn"] is ws:
                state["conn"] = None
            print("disconnected", flush=True)

    async def run():
        async with serve(handler, host, args.port, process_request=http,
                         max_size=8192, compression=None, ping_interval=10, ping_timeout=10):
            name = tailscale_name()
            urls = [f"http://{h}:{args.port}/#k={token}" for h in filter(None, (name, host))]
            print(f"Listening on {host}:{args.port}  (pen mapped to {current})")
            for u in urls:
                print("  " + u)
            if sys.stdout.isatty():
                subprocess.run(["qrencode", "-t", "ANSIUTF8", "-m", "1", urls[0]])
            print("Ctrl+C to stop.", flush=True)
            await asyncio.Future()

    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        pass
    finally:
        pen.close()


if __name__ == "__main__":
    main()
