#!/usr/bin/env bash
# Real-hardware check: start the hotspot, keep it up while you join from a
# phone, stop it, and verify that everything was cleaned up. Ends with a
# PASS/FAIL summary; the exit code is 1 if anything failed.
#
#   sudo scripts/hardware_check.sh [SECONDS]     # default: keep it up 60 s
#   sudo METHOD=p2p scripts/hardware_check.sh    # test one method (here Wi-Fi Direct)
#
# More settings, given the same way as METHOD:
#   BAND=a          use this band for the test (auto, a: 5 GHz, bg: 2.4 GHz), then restore yours
#   CHANNEL=149     use this channel if the hotspot has one of its own, then restore yours
#   WIDTH=80        ask for the fastest settings, and fail unless the channel is this wide (MHz)
#   IPERF=1         run an iperf3 server on the hotspot, to measure speed from a device
#   TWINFI_REPO=dir test the twinfi in another checkout, e.g. to compare with main
#
# Runs the twinfi in this checkout by default. Writes a report to $REPORT
# (default /tmp/twinfi-hardware-report.txt) that you can attach to an issue.
# The hotspot password is shown on your terminal only, never in the report.
set -uo pipefail

HOLD=${1:-60}
START_ARGS=()
[[ -n ${METHOD:-} ]] && START_ARGS=(--method "$METHOD")
REPO=${TWINFI_REPO:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}
REPORT=${REPORT:-/tmp/twinfi-hardware-report.txt}
twinfi() { python3 "$REPO/twinfi.py" "$@"; }
# json EXPRESSION: evaluate it on the JSON document on stdin, as "d".
json() { python3 -I -c 'import json,sys; d=json.load(sys.stdin); v=eval(sys.argv[1]); print("" if v is None else v)' "$1"; }
RESULTS=()
FAILED=0
pass() { RESULTS+=("PASS  $*"); }
skip() { RESULTS+=("SKIP  $*"); }
fail() { RESULTS+=("FAIL  $*"); FAILED=1; }
summary() {
    section "summary"
    printf '%s\n' "${RESULTS[@]}"
    echo "Report: $REPORT"
}
connected() { iw dev "$1" link 2>/dev/null | grep -q '^Connected'; }
section() { printf '\n===== %s =====\n' "$*"; }

if [[ $EUID -ne 0 ]]; then
    echo "Run with sudo: sudo $0 $*" >&2
    exit 1
fi

# The password goes to the terminal on fd 3, not into the report.
if ! { exec 3>/dev/tty; } 2>/dev/null; then
    exec 3>&1
fi
exec > >(tee "$REPORT") 2>&1

STARTED=0
OLD_BAND=
OLD_WIDTH=
OLD_CHANNEL=
IPERF_PID=
cleanup() {
    if [[ -n $IPERF_PID ]]; then
        kill "$IPERF_PID" 2>/dev/null
        IPERF_PID=
    fi
    if [[ $STARTED -eq 1 ]]; then
        section "stop"
        twinfi stop || fail "twinfi stop reported an error"
        STARTED=0
    fi
    if [[ -n $OLD_BAND ]]; then
        twinfi config --set "band=$OLD_BAND" || echo "COULD NOT RESTORE your band setting: $OLD_BAND"
        OLD_BAND=
    fi
    if [[ -n $OLD_WIDTH ]]; then
        twinfi config --set "width=$OLD_WIDTH" || echo "COULD NOT RESTORE your width setting: $OLD_WIDTH"
        OLD_WIDTH=
    fi
    if [[ -n $OLD_CHANNEL ]]; then
        twinfi config --set "channel=$OLD_CHANNEL" || echo "COULD NOT RESTORE your channel setting: $OLD_CHANNEL"
        OLD_CHANNEL=
    fi
}
trap cleanup EXIT
trap 'echo; echo "Interrupted, stopping the hotspot."; exit 130' INT TERM

snapshot() {
    echo "-- links";        ip -br link | grep -vE '^(lo|docker|veth|br-)' || true
    echo "-- ip_forward";   cat /proc/sys/net/ipv4/ip_forward
    echo "-- iptables rules tagged twinfi: $(iptables -S 2>/dev/null | grep -c twinfi; iptables -t nat -S 2>/dev/null | grep -c twinfi)"
    echo "-- nftables table twinfi: $(nft list tables 2>/dev/null | grep -c twinfi)"
    echo "-- NM connection twinfi-hotspot: $(nmcli -t -f NAME connection show 2>/dev/null | grep -c '^twinfi-hotspot$')"
    echo "-- transient units:"; systemctl list-units --no-legend 'twinfi-*' 2>/dev/null || true
    # Without what twinfi keeps there until a reboot: its locks, that it was stopped, and the usage history's notes.
    echo "-- /run/twinfi:"
    find "${TWINFI_RUN_DIR:-/run/twinfi}" -mindepth 1 -maxdepth 1 2>/dev/null | sed 's|.*/||' | sort |
        grep -vxE 'lock|stop-requested|history\.lock|history-pending\.json|vpn-.*\.lock' || echo "(none)"
    if [[ -e /run/NetworkManager/conf.d/90-twinfi-unmanaged.conf ]]; then
        echo "-- NM runtime conf: present"
    else
        echo "-- NM runtime conf: none"
    fi
}

section "system"
grep PRETTY_NAME /etc/os-release
uname -r
twinfi --version
echo "commit: $(git -C "$REPO" rev-parse --short HEAD 2>/dev/null || echo unknown)"

section "detect"
twinfi detect --json

was_connected=0
for name in $(twinfi status --json | json '" ".join(i["name"] for i in d["interfaces"] if i["connected_ssid"])'); do
    connected "$name" && was_connected=1
done

section "before"
snapshot > /tmp/twinfi-before.$$
cat /tmp/twinfi-before.$$

if twinfi status --check; then
    echo "A hotspot is already running. Stop it first: sudo twinfi stop"
    exit 1
fi
if [[ -n ${BAND:-} ]]; then
    OLD_BAND=$(twinfi config --json | json 'd["settings"]["band"]')
    twinfi config --set "band=$BAND" || exit 1
fi

if [[ -n ${CHANNEL:-} ]]; then
    OLD_CHANNEL=$(twinfi config --json | json 'd["settings"]["channel"]')
    twinfi config --set "channel=$CHANNEL" || exit 1
fi
if [[ -n ${WIDTH:-} ]]; then
    OLD_WIDTH=$(twinfi config --json | json 'd["settings"].get("width")')
    twinfi config --set "width=$([[ $WIDTH == 20 ]] && echo 20 || echo wide)" || exit 1
fi

section "start"
began=$SECONDS
if TWINFI_DEBUG=1 twinfi start "${START_ARGS[@]}"; then
    STARTED=1
    pass "hotspot started in $(( SECONDS - began )) s"
else
    fail "hotspot did not start (exit $?)"
    section "logs"
    journalctl -u twinfi-hostapd -u twinfi-dnsmasq -u wpa_supplicant -n 60 --no-pager 2>/dev/null
    tail -n 40 /var/log/twinfi.log 2>/dev/null
    summary
    exit 1
fi

section "status"
twinfi status --json
status=$(twinfi status --json)
base=$(json '(d["hotspot"] or {}).get("base_interface")' <<<"$status")
ap=$(json '(d["hotspot"] or {}).get("ap_interface")' <<<"$status")
gateway=$(json '(d["hotspot"] or {}).get("gateway")' <<<"$status")
started_at=$(json '(d["hotspot"] or {}).get("started_at")' <<<"$status")
if [[ -z $ap ]]; then
    fail "hotspot not running right after start"
    summary
    exit 1
fi
method=$(json 'd["hotspot"]["method"]' <<<"$status")
echo "-- WiFi link:"; iw dev "$base" link
echo "-- AP interface:"; iw dev "$ap" info
width=$(iw dev "$ap" info | sed -n 's/.*width: \([0-9]*\) MHz.*/\1/p')
reported=$(json 'd["hotspot"]["channel"]' <<<"$status")
actual=$(iw dev "$ap" info | sed -n 's/^[[:space:]]*channel \([0-9]*\).*/\1/p')
channel="method $method, channel ${actual:-unknown}, ${width:-unknown} MHz wide"
if [[ -n $actual && $actual != "$reported" ]]; then
    fail "twinfi reports channel $reported, but the hotspot is on $actual"
fi
if [[ -n ${WIDTH:-} && $width != "$WIDTH" ]]; then
    fail "$channel (expected $WIDTH MHz)"
else
    pass "$channel"
fi
echo "-- hostapd.conf (password removed):"; grep -v -E '^wpa_(passphrase|psk)=' /run/twinfi/hostapd.conf 2>/dev/null

if [[ -n ${IPERF:-} ]]; then
    if [[ -n $gateway ]] && command -v iperf3 >/dev/null; then
        iperf3 --server --bind "$gateway" > /dev/null 2>&1 &
        IPERF_PID=$!
    else
        echo "No speed test: it needs iperf3 and the hostapd or p2p method."
    fi
fi

ssid=$(twinfi config --json | json 'd["settings"]["ssid"]')
password=$(twinfi config --json --show-password | json 'd["password"]')
{
    echo
    echo "  >>> Join \"$ssid\" from your phone now. Password: $password"
    echo "  >>> Then open a website on the phone to check internet access."
    if [[ -n $IPERF_PID ]]; then
        echo "  >>> Speed test from the device: iperf3 -c $gateway -R   (download; without -R: upload)"
    fi
    echo "  >>> Keeping the hotspot up for $HOLD seconds (Ctrl+C to stop early)."
    echo
} >&3

section "while it runs (every 5 s)"
joined=0
wifi_lost=0
down=0
restarted=0
end=$(( SECONDS + HOLD ))
while (( SECONDS < end )); do
    sleep 5
    now=$(twinfi status --json)
    ap_now=$(json '(d["hotspot"] or {}).get("ap_interface")' <<<"$now")
    echo "-- $(( end > SECONDS ? end - SECONDS : 0 )) s left; devices: $(json '[c["hostname"] or c["mac"] for c in d["clients"]]' <<<"$now")"
    connected "$base" || { wifi_lost=$(( wifi_lost + 1 )); echo "WiFi NOT CONNECTED"; }
    if [[ -z $ap_now ]]; then
        down=$(( down + 1 ))
        echo "Hotspot NOT RUNNING"
        continue
    fi
    if [[ $(json 'd["hotspot"]["started_at"]' <<<"$now") != "$started_at" ]]; then
        restarted=1
    fi
    stations=$(iw dev "$ap_now" station dump | grep -E '^Station|signal:|[rt]x bitrate:')
    if [[ -n $stations ]]; then
        joined=1
        echo "$stations"
    fi
done

if [[ $was_connected -eq 0 ]]; then
    skip "WiFi stays connected (it wasn't connected before the start)"
elif [[ $wifi_lost -eq 0 ]]; then
    pass "WiFi stayed connected"
else
    fail "WiFi was disconnected in $wifi_lost checks"
fi
if [[ $down -eq 0 && $restarted -eq 0 ]]; then
    pass "hotspot stayed up for $HOLD s"
else
    fail "hotspot went down or was restarted (down in $down checks)"
fi
if [[ $joined -eq 1 ]]; then
    pass "a device joined (its link speeds are above)"
else
    skip "no device joined"
fi

section "daemon logs"
journalctl -u twinfi-hostapd -u twinfi-dnsmasq -n 30 --no-pager 2>/dev/null

cleanup

section "after (should match before)"
snapshot > /tmp/twinfi-after.$$
cat /tmp/twinfi-after.$$
if diff -q /tmp/twinfi-before.$$ /tmp/twinfi-after.$$ >/dev/null; then
    pass "cleanup: system state is back to how it was"
else
    fail "cleanup left differences (see above)"; diff /tmp/twinfi-before.$$ /tmp/twinfi-after.$$
fi
rm -f /tmp/twinfi-before.$$ /tmp/twinfi-after.$$

summary
exit $FAILED
