#!/usr/bin/env bash
# Runs runtime tests on another distribution, in a container its own init started:
#
#   run.sh DISTRIBUTION TEST...      such as: run.sh void tests.runtime.test_init_runtime
#
# A DISTRIBUTION is what has a Dockerfile here. alpine and void have no systemd, and get twinfi by install.sh.
# The others get the distribution's package: $PACKAGES is a directory with it, and in old/ the latest
# release's, if that has one.
#
# It shares this computer's network and kernel, so its radios are the ones setup.sh makes. Needs
# docker and root; the container is thrown away afterwards.
set -euo pipefail

HERE=$(cd "$(dirname "$0")" && pwd)
SOURCE=$(cd "$HERE/../../.." && pwd)
distribution=$1
shift
name=twinfi-init-$distribution

# Docker drops what it doesn't know, in rules that a distribution with the older iptables can't see.
policy=$(iptables -S FORWARD | awk 'NR == 1 { print $3 }')
# This computer's systemd-networkd sees the hotspot too, which the container's twinfi can't tell it to
# leave alone. Set to configure every interface, as GitHub's runners are, it takes the hotspot's address away.
left_alone=/run/systemd/network/00-twinfi-runtime.network
networkd() { systemctl is-active --quiet systemd-networkd.service 2>/dev/null; }
undo() {
    docker rm -f "$name" >/dev/null || true
    if [ -e "$left_alone" ]; then
        rm -f "$left_alone"
        networkctl reload || true
    fi
    iptables -P FORWARD "$policy"
}

docker build -t "$name" -f "$HERE/$distribution.Dockerfile" "$HERE"
trap undo EXIT
iptables -P FORWARD ACCEPT
if networkd; then
    mkdir -p "${left_alone%/*}"
    printf '[Match]\nName=*_ap *_gu\n\n[Link]\nUnmanaged=yes\n' >"$left_alone"
    networkctl reload
fi
packages=()
if [ -n "${PACKAGES:-}" ]; then
    packages=(-v "$(realpath "$PACKAGES"):/packages:ro")
fi
docker run -d --name "$name" --privileged --network host --cgroupns private --tmpfs /run --tmpfs /tmp:exec \
    -v /lib/modules:/lib/modules:ro -v /run/udev:/run/udev:ro -v "$SOURCE:/src:ro" "${packages[@]}" "$name"
docker exec "$name" bash /src/tests/runtime/init/inside.sh "$@"
