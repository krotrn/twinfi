#!/usr/bin/env bash
# Runs runtime tests on a distribution without systemd, in a container its own init started:
#
#   run.sh alpine|void TEST...      such as: run.sh void tests.runtime.test_init_runtime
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
docker run -d --name "$name" --privileged --network host --tmpfs /run \
    -v /lib/modules:/lib/modules:ro -v /run/udev:/run/udev:ro -v "$SOURCE:/src:ro" "$name"
docker exec "$name" bash /src/tests/runtime/init/inside.sh "$@"
