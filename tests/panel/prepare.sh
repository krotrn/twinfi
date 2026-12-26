#!/bin/bash
# In a container (root): puts the panel parts where a package does, with a stand-in command, and starts
# the system bus.
set -euo pipefail
if [ ! -e /.dockerenv ] && [ ! -e /run/.containerenv ] && [ -z "${TWINFI_PANEL_CONTAINER:-}" ]; then
    echo "This replaces programs in /usr/bin: run it in a container only (see ci.yml)." >&2
    exit 1
fi
here=$(cd "$(dirname "$0")" && pwd)
repo=$(cd "$here/../.." && pwd)

"$repo/panel/install.sh" /usr/share
install -m755 "$here/twinfi" /usr/bin/twinfi
(cd "$repo" && python3 -m tests.panel.status) >/usr/bin/panel-status.json
printf '#!/bin/sh\necho "app $*" >>/tmp/calls\n' >/usr/bin/twinfi-gtk
printf '#!/bin/sh\nexec "$@"\n' >/usr/bin/pkexec # no one is there to ask
chmod 755 /usr/bin/twinfi-gtk /usr/bin/pkexec
cp "$repo"/twinfi_gui/data/*.desktop /usr/share/applications/
cp -r "$repo"/twinfi_gui/data/icons/hicolor/. /usr/share/icons/hicolor/
gtk-update-icon-cache -q /usr/share/icons/hicolor 2>/dev/null || true
mkdir -p /run/dbus /run/user/0 /panel-screenshots
mkdir -p /tmp/.X11-unix
chmod 1777 /tmp/.X11-unix
chmod 700 /run/user/0
dbus-daemon --system --fork
