# Contributing

Thanks for looking. ipad-tablet is two files that matter: `server.py` (pen, screen stream, WebSocket
server) and `index.html` (the page the iPad runs). No build step, no framework.

## Getting set up

```bash
python -m venv .venv
.venv/bin/pip install -r requirements.txt pytest ruff
```

You don't need an iPad, a GPU or Hyprland to work on most of it. `--dry-run` prints the evdev frames
instead of creating the device:

```bash
.venv/bin/python server.py --host 127.0.0.1 --dry-run
```

## Before you open a pull request

```bash
.venv/bin/ruff check . && .venv/bin/pytest -q
```

That's what CI runs. The end-to-end test starts the real server with fake `hyprctl` and `wf-recorder`
scripts on `PATH`, so it covers auth, the pen's event sequence and the screen stream in under a second.

If you change the pen logic, check it with a real tablet app (Krita's brush preview shows pressure well).
If you change the stream, run with `--stats FILE` and compare timing before and after.

## Ideas that would be welcome

- **H.264 over WebCodecs** behind `tailscale serve` (HTTPS): roughly a tenth of the JPEG bandwidth.
- **Other compositors.** Only `map_to()` is Hyprland-specific; Sway (`swaymsg input … map_to_output`)
  and KDE would need their own versions, and wlroots compositors already work with `wf-recorder`.
- **Pencil Pro squeeze and double-tap**, if Safari ever exposes them.
