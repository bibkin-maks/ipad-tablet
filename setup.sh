#!/usr/bin/env bash
# One-time system setup for ipad-tablet.   Run:  sudo ./setup.sh
#  1. udev rule: the logged-in desktop user may create virtual input devices (/dev/uinput)
#  2. nftables: allow the tablet port on the Tailscale interface only (not LAN/Wi-Fi)
set -euo pipefail
[[ $EUID -eq 0 ]] || { echo "run with sudo"; exit 1; }
PORT=${PORT:-8765}
USER_NAME=${SUDO_USER:?run via sudo from your normal user}

echo "== uinput access"
cat > /etc/udev/rules.d/60-uinput.rules <<'EOF'
# ipad-tablet: give the active desktop session access to /dev/uinput
KERNEL=="uinput", SUBSYSTEM=="misc", TAG+="uaccess", OPTIONS+="static_node=uinput"
EOF
udevadm control --reload-rules
udevadm trigger --action=change --name-match=uinput || true
sleep 0.5
if ! getfacl -p /dev/uinput 2>/dev/null | grep -q "user:$USER_NAME:rw"; then
  setfacl -m "u:$USER_NAME:rw" /dev/uinput   # apply now; the udev rule covers future boots
fi
getfacl -p /dev/uinput 2>/dev/null | grep "user:"

echo "== firewall"
CONF=/etc/nftables.conf
if grep -q 'ipad-tablet' "$CONF"; then
  echo "rule already in $CONF"
elif grep -q 'tcp dport ssh accept' "$CONF"; then
  cp "$CONF" "$CONF.bak-ipad-tablet"
  sed -i "/tcp dport ssh accept/a\\    iifname \"tailscale0\" tcp dport $PORT accept comment \"ipad-tablet\"" "$CONF"
  if ! nft -c -f "$CONF"; then
    cp "$CONF.bak-ipad-tablet" "$CONF"; echo "nft syntax check failed, restored backup"; exit 1
  fi
else
  echo "couldn't find the ssh rule in $CONF; add this line to the input chain yourself:"
  echo "    iifname \"tailscale0\" tcp dport $PORT accept"
  exit 1
fi
nft -f "$CONF"      # reloads only 'table inet filter'; Tailscale's own tables are untouched
nft list chain inet filter input | grep -E 'ipad-tablet|dport'
echo "done"
