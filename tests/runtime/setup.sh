#!/usr/bin/env bash
# Builds the lab the runtime tests run in (root, Linux):
#
#   root namespace   hwsim radio 0 (twinfi's hotspot), and the uplink "twinfi-up"
#   twinfi-phone1    hwsim radio 1: a phone
#   twinfi-phone2    hwsim radio 2: a second phone (isolation)
#   twinfi-inet      the far end of twinfi-up: a fake internet with a web server and a
#                    DNS server, and hwsim radio 3: the Wi-Fi this computer may join
#
# TWINFI_LAB_CHANNELS=2 makes cards that can be on two channels at once (default: 1,
# as most laptop cards).
#
# The hwsim radios share one virtual medium whatever namespace they are in, so
# a phone's traffic really crosses the hotspot. What the tests need to know is
# written to $LAB/env. Undo it all with teardown.sh.
set -euo pipefail

LAB=/run/twinfi-runtime
HERE=$(cd "$(dirname "$0")" && pwd)

# The uplink: 198.51.100.0/24 and 2001:db8:100::/64 (documentation ranges) on the
# link; the "internet" server answers on 203.0.113.10 and 2001:db8:203::10 behind it.
UP_IF=twinfi-up
UP_V4=198.51.100.1
FAR_V4=198.51.100.2
UP_V6=2001:db8:100::1
FAR_V6=2001:db8:100::2
SERVER_V4=203.0.113.10
SERVER_V6=2001:db8:203::10
SERVER_PORT=8080
SERVER_NAME=internet.twinfi.test
DNS_V4=203.0.113.53
INNER_NAME=inner.twinfi.test  # only this DNS server knows it, not /etc/hosts
CHANNELS=${TWINFI_LAB_CHANNELS:-1}

if [ "$(id -u)" -ne 0 ]; then
    echo "setup.sh: run as root" >&2
    exit 1
fi
if [ -e "$LAB/env" ]; then
    echo "setup.sh: the lab is already set up ($LAB/env); run teardown.sh first" >&2
    exit 1
fi

load_hwsim() {
    if ! modinfo mac80211_hwsim >/dev/null 2>&1; then
        echo "mac80211_hwsim is missing: installing linux-modules-extra-$(uname -r)"
        DEBIAN_FRONTEND=noninteractive apt-get install -y "linux-modules-extra-$(uname -r)"
    fi
    if [ -d /sys/module/mac80211_hwsim ]; then
        echo "setup.sh: mac80211_hwsim is already loaded; unload it first" >&2
        exit 1
    fi
    modprobe mac80211_hwsim radios=4 channels="$CHANNELS"
}

# The phys hwsim created, in the order of its radios.
hwsim_phys() {
    local radio
    for radio in $(basename -a /sys/devices/virtual/mac80211_hwsim/hwsim* | sort -V); do
        ls "/sys/devices/virtual/mac80211_hwsim/$radio/ieee80211"
    done
}

netdev_of() {
    ls "/sys/class/ieee80211/$1/device/net"
}

mkdir -p "$LAB"
load_hwsim
if command -v udevadm >/dev/null 2>&1; then # not in a container (init/)
    udevadm settle || true
fi

mapfile -t PHYS < <(hwsim_phys)
if [ "${#PHYS[@]}" -ne 4 ]; then
    echo "setup.sh: expected 4 hwsim radios, found ${#PHYS[@]}" >&2
    exit 1
fi
AP_IF=$(netdev_of "${PHYS[0]}")
PHONE1_IF=$(netdev_of "${PHYS[1]}")
PHONE2_IF=$(netdev_of "${PHYS[2]}")
HOME_IF=$(netdev_of "${PHYS[3]}")

# NetworkManager, where it runs, must leave the lab's interfaces alone (twinfi tells
# it the same about its own hotspot interface); also when a test starts it later.
if [ -d /etc/NetworkManager/conf.d ]; then
    printf '[device-twinfi-runtime]\nmatch-device=interface-name:%s\nmanaged=0\n' \
        "$AP_IF" >/etc/NetworkManager/conf.d/90-twinfi-runtime.conf
fi
if command -v nmcli >/dev/null 2>&1 && nmcli -t general status >/dev/null 2>&1; then
    for dev in "$AP_IF" "$PHONE1_IF" "$PHONE2_IF" "$HOME_IF"; do
        nmcli device set "$dev" managed no || true
    done
fi

# The phones: each radio in a namespace of its own, with its own hosts and
# resolv.conf (ip netns exec bind-mounts /etc/netns/<name>/*), so a phone looks
# names up only through the DNS server its DHCP lease names.
phone() {
    local ns=$1 phy=$2 dev=$3
    ip netns add "$ns"
    iw phy "$phy" set netns name "$ns"
    mkdir -p "/etc/netns/$ns"
    printf '127.0.0.1 localhost\n::1 localhost\n' >"/etc/netns/$ns/hosts"
    : >"/etc/netns/$ns/resolv.conf"
    ip -n "$ns" link set lo up
    ip -n "$ns" link set "$dev" up
}
phone twinfi-phone1 "${PHYS[1]}" "$PHONE1_IF"
phone twinfi-phone2 "${PHYS[2]}" "$PHONE2_IF"

# The fake internet.
ip netns add twinfi-inet
iw phy "${PHYS[3]}" set netns name twinfi-inet
mkdir -p /etc/netns/twinfi-inet
: >/etc/netns/twinfi-inet/resolv.conf
ip link add "$UP_IF" type veth peer name wan netns twinfi-inet
ip -n twinfi-inet link set lo up
ip -n twinfi-inet link set wan up
ip -n twinfi-inet addr add "$FAR_V4/24" dev wan
ip -n twinfi-inet -6 addr add "$FAR_V6/64" dev wan nodad
ip -n twinfi-inet addr add "$SERVER_V4/32" dev lo
ip -n twinfi-inet addr add "$DNS_V4/32" dev lo
ip -n twinfi-inet -6 addr add "$SERVER_V6/128" dev lo
ip -n twinfi-inet route add default via "$UP_V4"
ip -n twinfi-inet -6 route add default via "$UP_V6"

ip link set "$UP_IF" up
ip addr add "$UP_V4/24" dev "$UP_IF"
ip -6 addr add "$UP_V6/64" dev "$UP_IF" nodad
ip route add 203.0.113.0/24 via "$FAR_V4" dev "$UP_IF"
ip -6 route add 2001:db8:203::/48 via "$FAR_V6" dev "$UP_IF"
# Its last choice for everything else, so a computer without internet looks online too.
ip route add default via "$FAR_V4" dev "$UP_IF" metric 30000
# twinfi gives devices IPv6 only when this computer reaches the IPv6 internet
# (and dnsmasq advertises a default route only then): a default route through the
# fake internet, unless the computer has IPv6 of its own.
if [ -z "$(ip -6 route show default)" ]; then
    ip -6 route add default via "$FAR_V6" dev "$UP_IF" metric 4096
fi

# The hotspot's DNS server (dnsmasq) answers from this computer's /etc/hosts.
printf '%s %s # twinfi-runtime\n%s %s # twinfi-runtime\n' \
    "$SERVER_V4" "$SERVER_NAME" "$SERVER_V6" "$SERVER_NAME" >>/etc/hosts

# The fake internet's own DNS server. Its log says who asked it for what.
ip netns exec twinfi-inet dnsmasq --conf-file=/dev/null --no-hosts --no-resolv --user=root \
    --listen-address="$DNS_V4" --bind-interfaces --log-queries --log-facility="$LAB/dns.log" \
    --address="/$SERVER_NAME/$SERVER_V4" --address="/$INNER_NAME/$SERVER_V4" \
    --pid-file="$LAB/dns.pid"

# This computer's own resolver asks it for its names. (Without systemd-resolved, make
# it the first nameserver in /etc/resolv.conf.)
if [ -d /run/systemd/system ] && systemctl is-active --quiet systemd-resolved; then
    resolvectl dns "$UP_IF" "$DNS_V4"
    resolvectl domain "$UP_IF" "~twinfi.test"
fi

# The web server: says which address a request came from, and sends blobs. Also on the
# port of encrypted DNS, which a hotspot that blocks sites refuses.
ip netns exec twinfi-inet python3 "$HERE/echo_server.py" "$SERVER_PORT" 853 \
    >"$LAB/echo_server.log" 2>&1 &
echo $! >"$LAB/echo_server.pid"

for _ in $(seq 50); do
    if ip netns exec twinfi-inet curl -sf -o /dev/null "http://$SERVER_V4:$SERVER_PORT/ip"; then
        break
    fi
    sleep 0.2
done
ip netns exec twinfi-inet curl -sf "http://$SERVER_V4:$SERVER_PORT/ip" >/dev/null

cat >"$LAB/env" <<ENV
AP_IF=$AP_IF
PHONE1_IF=$PHONE1_IF
PHONE2_IF=$PHONE2_IF
HOME_IF=$HOME_IF
UP_IF=$UP_IF
UP_V4=$UP_V4
UP_V6=$UP_V6
SERVER_V4=$SERVER_V4
SERVER_V6=$SERVER_V6
SERVER_PORT=$SERVER_PORT
SERVER_NAME=$SERVER_NAME
DNS_V4=$DNS_V4
INNER_NAME=$INNER_NAME
CHANNELS=$CHANNELS
ENV

echo "Lab ready:"
cat "$LAB/env"
iw dev
