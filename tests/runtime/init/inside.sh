#!/usr/bin/env bash
# In the container run.sh starts: waits for its init, installs twinfi, builds the lab and runs the tests.
set -euo pipefail

for _ in $(seq 60); do
    if [ "$(nmcli -t -f RUNNING general 2>/dev/null)" = running ]; then
        break
    fi
    sleep 1
done
nmcli general status

# install.sh and Python write next to the sources, which are read-only here.
cp -r /src /tmp/twinfi
cd /tmp/twinfi
./install.sh
twinfi --version
echo "nameserver 203.0.113.53" >/etc/resolv.conf # the lab's; there is no systemd-resolved to tell

status=0
tests/runtime/setup.sh
TWINFI_RUNTIME=1 TWINFI_RT_BIN=/usr/local/bin/twinfi python3 -m unittest -v "$@" || status=$?
if [ "$status" -ne 0 ]; then
    cat /var/log/twinfi.log /var/log/messages 2>/dev/null | tail -n 200 || true
    ps -ef
fi
tests/runtime/teardown.sh
./install.sh --uninstall
exit "$status"
