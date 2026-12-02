# ipad-tablet

iPad + Apple Pencil as a pressure-sensitive pen tablet for this laptop, over Tailscale.
The iPad runs a web page and this machine replays the strokes through a virtual
uinput tablet called "iPad Pencil", which Hyprland maps onto one monitor.
Krita, GIMP, Xournal++ and similar apps see it as a normal pen with pressure and tilt.

Built for Arch Linux + Hyprland 0.57+ (Lua config). Needs Tailscale on both devices,
`wf-recorder` for screen mirroring, and optionally `qrencode` and Intel VAAPI.

## One-time setup
1. iPad: install Tailscale from the App Store and sign in with the same account as the laptop.
2. Laptop:

       sudo pacman -S wf-recorder qrencode
       python -m venv .venv && .venv/bin/pip install -r requirements.txt
       ln -s "$PWD/ipad-tablet" ~/.local/bin/ipad-tablet
       sudo ./setup.sh

   - adds the udev rule `/etc/udev/rules.d/60-uinput.rules` (lets your desktop session use /dev/uinput)
   - adds one rule to `/etc/nftables.conf` that allows port 8765 on `tailscale0` only (backup saved as `.bak-ipad-tablet`)

## Use
    ipad-tablet                  # start; prints the link and a QR code
    ipad-tablet --output eDP-1   # map to the laptop screen instead
    ipad-tablet --new-key        # rotate the secret (old links stop working)

Scan the QR code on the iPad, then Share → Add to Home Screen for a fullscreen app.
The box has the same shape as the target monitor and shows that monitor live
("Screen" toggles it). wf-recorder grabs a frame only when something changes, sends it as
a JPEG, and the server drops old frames if Wi-Fi falls behind. Toolbar buttons switch the
monitor, Pen/Eraser (Krita etc. switch to the eraser automatically), and finger input.
`--video-width` and `--quality` trade sharpness for speed.
The pen only moves while the server is running. Ctrl+C removes the virtual device.

## Security
- Reachable only over the tailnet: it binds to the Tailscale IP and the firewall opens the
  port on `tailscale0` only. Traffic is WireGuard-encrypted end to end.
- Each connection needs the 32-char key in `~/.config/ipad-tablet/token` (mode 600).
- The virtual device is a pen only (no keyboard), so someone who did get in could move
  the cursor and click on the mapped monitor, but couldn't type. With mirroring on they
  would also see that monitor, so treat the link like a password.
- Main trade-off: the udev rule lets any program running as you create virtual input
  devices, keyboards included. You're already in the `input` group, which lets any of
  your programs read every keyboard, so this doesn't add much.
- Undo: delete `/etc/udev/rules.d/60-uinput.rules` and the `ipad-tablet` line in
  `/etc/nftables.conf`, then run `sudo nft -f /etc/nftables.conf`.

## Lag notes
Measured 2 Dec 2026: pen data stalled about 100–200 ms at a time (the Wi-Fi beacon interval)
because the laptop's Realtek Wi-Fi was power saving. Turning that off for the home network
took the worst-10% delay from 131 ms to 4 ms:
`nmcli con modify <wifi-name> 802-11-wireless.powersave 2`, then reconnect (undo: set it to `0`).
`ipad-tablet --stats FILE` logs per-message timing if lag comes back.
