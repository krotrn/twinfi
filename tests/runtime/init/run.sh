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
undo() {
    docker rm -f "$name" >/dev/null || true
    iptables -P FORWARD "$policy"
}

docker build -t "$name" -f "$HERE/$distribution.Dockerfile" "$HERE"
trap undo EXIT
iptables -P FORWARD ACCEPT
packages=()
if [ -n "${PACKAGES:-}" ]; then
    packages=(-v "$(realpath "$PACKAGES"):/packages:ro")
fi
docker run -d --name "$name" --privileged --network host --cgroupns private --tmpfs /run --tmpfs /tmp:exec \
    -v /lib/modules:/lib/modules:ro -v /run/udev:/run/udev:ro -v "$SOURCE:/src:ro" "${packages[@]}" "$name"
docker exec "$name" bash /src/tests/runtime/init/inside.sh "$@"
