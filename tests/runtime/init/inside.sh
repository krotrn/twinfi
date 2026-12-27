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
# The packages of this distribution, not of others that may be there too.
if [ -e /etc/debian_version ]; then
    kind='twinfi_*.deb'
elif command -v pacman >/dev/null; then
    kind='twinfi-*.pkg.tar.zst'
else
    kind='twinfi-*.noarch.rpm'
fi
package() { # package DIRECTORY
    find "$1" -maxdepth 1 -name "$kind" 2>/dev/null | head -n 1 || true
}
export TWINFI_RT_PACKAGE TWINFI_RT_OLD_PACKAGE TWINFI_RT_BIN
TWINFI_RT_PACKAGE=$(package /packages)
TWINFI_RT_OLD_PACKAGE=$(package /packages/old)
if [ -n "$TWINFI_RT_PACKAGE" ]; then
    TWINFI_RT_BIN=/usr/bin/twinfi
    case $TWINFI_RT_PACKAGE in
        *.deb) dpkg -i "$TWINFI_RT_PACKAGE" ;;
        *.rpm) rpm -U --nosignature "$TWINFI_RT_PACKAGE" ;; # it has none
        *) pacman -U --noconfirm "$TWINFI_RT_PACKAGE" ;;
    esac
else
    TWINFI_RT_BIN=/usr/local/bin/twinfi
    ./install.sh
fi
twinfi --version
echo "nameserver 203.0.113.53" >/etc/resolv.conf # the lab's; there is no systemd-resolved to tell

status=0
tests/runtime/setup.sh
TWINFI_RUNTIME=1 python3 -m unittest -v "$@" || status=$?
if [ "$status" -ne 0 ]; then
    cat /var/log/twinfi.log /var/log/messages 2>/dev/null | tail -n 200 || true
    if [ -d /run/systemd/system ]; then
        journalctl -b --no-pager | tail -n 300
        echo "-- all of the hotspot's daemons, since the first test"
        journalctl -b --no-pager -u 'twinfi*'
    fi
    ps -ef
fi
tests/runtime/teardown.sh
if [ -z "$TWINFI_RT_PACKAGE" ]; then
    ./install.sh --uninstall
fi
exit "$status"
