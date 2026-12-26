#!/usr/bin/env bash
# Undoes setup.sh. Safe to run more than once, and after a setup that failed half-way.
set -uo pipefail

LAB=/run/twinfi-runtime

if [ "$(id -u)" -ne 0 ]; then
    echo "teardown.sh: run as root" >&2
    exit 1
fi

# The phones' programs (wpa_supplicant, DHCP clients) and the fake internet's servers run in their namespaces.
for ns in twinfi-phone1 twinfi-phone2 twinfi-inet; do
    if [ -e "/run/netns/$ns" ]; then
        for pid in $(ip netns pids "$ns"); do
            kill -9 "$pid" 2>/dev/null || true
        done
        ip netns del "$ns"
    fi
    rm -rf "/etc/netns/$ns"
done
ip link del twinfi-up 2>/dev/null || true
ip -6 route del default via 2001:db8:100::2 2>/dev/null || true
sed -i '/# twinfi-runtime$/d' /etc/hosts
rm -f /etc/NetworkManager/conf.d/90-twinfi-runtime.conf

# Radios in a deleted namespace return to the root namespace; unloading hwsim removes them all.
if [ -d /sys/module/mac80211_hwsim ]; then
    modprobe -r mac80211_hwsim
fi
rm -rf "$LAB"
