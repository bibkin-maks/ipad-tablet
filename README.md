<div align="center">

<img src="docs/logo.gif" alt="bibkin-maks logo: an ASCII cat inside a spinning propeller" width="220">

# ipad-tablet

**Draw on Linux with an iPad and Apple Pencil.**<br>
Pressure, tilt, hover and a live view of your screen, over Tailscale. Nothing to install on the iPad.

[![CI](https://github.com/bibkin-maks/ipad-tablet/actions/workflows/ci.yml/badge.svg)](https://github.com/bibkin-maks/ipad-tablet/actions/workflows/ci.yml)
![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776ab)
![Hyprland 0.57+](https://img.shields.io/badge/Hyprland-0.57%2B-58e1ff)
![Tailscale](https://img.shields.io/badge/Tailscale-WireGuard-242424)
![VAAPI](https://img.shields.io/badge/VAAPI-JPEG-0071c5)
![License](https://img.shields.io/badge/License-MIT-blue)

</div>

<div align="center">
<a href="docs/demo.mp4"><img src="docs/demo.webp" alt="Writing with an Apple Pencil on an iPad that mirrors FigJam from the Linux PC, while the PC's screen behind it shows the same strokes landing" width="720"></a>
<br><sub>Drawing in FigJam on the PC from the iPad. The iPad shows the PC's screen; the screen behind it shows the strokes landing. <a href="docs/demo.mp4">▶ video</a></sub>
</div>

---

## What it does

| | |
|---|---|
| **A real pen, not a mouse** | The PC creates a virtual tablet through Linux `uinput`, so drawing apps like Krita, GIMP and Xournal++ see a pen with 4096 pressure levels, tilt, hover and an eraser, the same as a Wacom. |
| **Your screen on the iPad** | The monitor you draw on is mirrored into the drawing area, cursor included, so you can see what you're pointing at. A frame is sent only when something on screen changes. |
| **Any iPad, no app** | It's a web page. Scan the QR code the server prints, add it to the home screen, draw. |
| **Private by default** | Reachable only inside your tailnet, every connection needs a secret key, and the virtual device is a pen only, so it can't type. |

## How it works

```mermaid
flowchart LR
    subgraph iPad["iPad · Safari"]
        PE["Pointer Events<br/><i>pressure · tilt · hover</i>"]
        CV["canvas<br/><i>createImageBitmap</i>"]
    end
    subgraph PC["Linux PC · server.py"]
        WS["WebSocket server<br/><i>key check · one client</i>"]
        PEN["virtual pen<br/><i>uinput</i>"]
        SCR["screen stream<br/><i>newest frame wins</i>"]
    end
    PE -- "pen samples · JSON over Tailscale" --> WS
    WS --> PEN --> LI["libinput → Hyprland"] --> APP["Krita · GIMP · any app"]
    HY["Hyprland output"] --> WF["wf-recorder<br/><i>VAAPI JPEG</i>"] --> SCR
    SCR -- "JPEG frames" --> CV
```

**What one stroke looks like on the wire**

```mermaid
sequenceDiagram
    participant S as Safari (iPad)
    participant P as server.py
    participant K as kernel (uinput)
    participant H as Hyprland
    S->>P: [["t", ms], ["d", x, y, pressure, tiltX, tiltY]]
    P->>K: BTN_TOOL_PEN=1 · X · Y · PRESSURE=0 · SYN
    Note over P,K: proximity first, at zero pressure,<br/>or libinput reads the first pressure as pen wear
    P->>K: X · Y · PRESSURE · BTN_TOUCH=1 · SYN
    K->>H: tablet tool: tip down
    loop every pointermove, coalesced samples batched
        S->>P: [["m", …], ["m", …]]
        P->>K: X · Y · TILT · PRESSURE · SYN
    end
    S->>P: [["u", …]]
    P->>K: PRESSURE=0 · BTN_TOUCH=0 · SYN
```

The page sends normalised coordinates inside a box with the same shape as the target monitor, and
Hyprland maps the virtual tablet onto that monitor with `hl.device { output = … }`. Switching monitors from
the toolbar lifts the pen, re-maps it and restarts the capture at the new aspect ratio.

## Engineering notes

### Finding the lag

The first version worked but felt jerky. So every batch of pen samples now carries the iPad's timestamp, and
`--stats` logs when it arrives. Subtracting the fastest batch gives how long each one spent in flight beyond
the best case. Over 28,000 batches, most were fine (~25 ms), but **474 times a minute** about 9 batches were
held back together for ~107 ms and then delivered at once.

~102 ms is the Wi-Fi beacon interval. The laptop's Realtek card was power saving, so the router queued
packets for it until the next beacon. Turning power saving off for the home network fixed it:

| extra delay over the best case | before | after |
|---|---|---|
| typical (p50) | 25 ms | **2 ms** |
| worst 10 % (p90) | 131 ms | **4 ms** |
| stalls per minute | 474 | **0** |

```bash
nmcli con modify <wifi-name> 802-11-wireless.powersave 2   # then reconnect; 0 puts it back
```

The server also sets `TCP_QUICKACK` after every read, so if the iPad's TCP batches small writes, it isn't
also waiting on Linux's 40 ms delayed ACK.

### Streaming the screen

- `wf-recorder` emits a frame only when the compositor reports damage, so a still screen costs nothing.
- Frames are cut out of its stdout by walking the JPEG segment headers. `FF D9` can legitimately appear
  inside a header segment, so searching for the end marker from the start of the frame is wrong (there's a
  test for exactly that).
- **Newest frame wins.** If Wi-Fi is slower than the screen, the server drops stale frames instead of
  queueing them, and the page does the same while it decodes. Lag can't build up.
- Scaling and JPEG encoding run on the Intel GPU through VAAPI: **~4 % of a core instead of ~75 %** on the CPU.
- JPEG rather than H.264, because Safari only exposes WebCodecs on HTTPS pages, and this runs on plain HTTP
  inside the tailnet. JPEG also needs no keyframes, so a dropped frame never corrupts the next one.

### Performance

Measured on an i5-1334U laptop (Iris Xe), mirroring a 2560×1440 monitor while sending pen samples at 120 Hz:

| | |
|---|---|
| Python server | 8.9 % of one core |
| wf-recorder (VAAPI) | 4.0 % of one core |
| screen stream | 27 fps · 1600×900 · ~124 KB per frame · ~27 Mbit/s |
| pen path | ~2 ms above the network's best case |

## Security

- **Tailnet only.** It binds to the machine's Tailscale IP, never `0.0.0.0`, and the firewall rule opens the
  port on `tailscale0` only. Traffic is WireGuard-encrypted.
- **A key per link.** Every WebSocket must carry the 32-character key from `~/.config/ipad-tablet/token`
  (mode 600, compared in constant time), and the `Origin` must match the host.
- **Pen only.** The virtual device has no keys, so a client can move the cursor and click on one monitor but
  can't type. With mirroring on it can also see that monitor, so treat the link like a password.
  `--new-key` rotates it.
- **One client at a time.** A new connection replaces the old one, and the pen is lifted whenever a socket drops.
- **The trade-off:** the udev rule lets programs running as you create virtual input devices. If you're already
  in the `input` group they can read every keyboard anyway, so it adds little.

## Setup

Built for Arch Linux + Hyprland 0.57+ (the Lua config). Needs Tailscale on both devices, `wf-recorder` for
mirroring, and optionally `qrencode` and an Intel GPU for VAAPI.

1. **iPad:** install Tailscale from the App Store and sign in with the same account as the PC.
2. **PC:**

   ```bash
   sudo pacman -S wf-recorder qrencode
   python -m venv .venv && .venv/bin/pip install -r requirements.txt
   ln -s "$PWD/ipad-tablet" ~/.local/bin/ipad-tablet
   sudo ./setup.sh   # udev rule for /dev/uinput + firewall rule for port 8765 on tailscale0
   ```

## Use

```bash
ipad-tablet                       # prints the link and a QR code
ipad-tablet --output eDP-1        # start on the laptop screen
ipad-tablet --quality 35 --fps 20 # lighter stream on slow Wi-Fi
ipad-tablet --new-key             # rotate the secret; old links stop working
```

Open the link on the iPad, then **Share → Add to Home Screen** for a fullscreen app. The toolbar switches
monitors, Pen / Eraser (Krita and friends switch tools on their own), finger drawing, the fading ink trail
and the mirrored screen. Ctrl+C removes the virtual pen.

| option | default | |
|---|---|---|
| `--output` | largest external monitor | monitor to map the pen to |
| `--video-width` | 1600 | max width of the mirrored screen |
| `--quality` | 50 | JPEG quality, 1–100 |
| `--fps` | 30 | max mirrored frames per second |
| `--cpu-encode` | off | encode on the CPU instead of VAAPI |
| `--stats FILE` | off | log per-batch timing for lag hunting |
| `--dry-run` | off | print pen events instead of creating the device |

## Tests

```bash
.venv/bin/pip install pytest ruff
.venv/bin/ruff check . && .venv/bin/pytest -q
```

No iPad, GPU, `uinput` or Hyprland needed: the end-to-end test starts the real server against fake `hyprctl`
and `wf-recorder` scripts, then checks auth, the pen's evdev frames and the screen stream. CI runs the same on
Python 3.11–3.13.

## Undo

Delete `/etc/udev/rules.d/60-uinput.rules` and the `ipad-tablet` line in `/etc/nftables.conf`, then run
`sudo nft -f /etc/nftables.conf`.

## License

[MIT](LICENSE)
