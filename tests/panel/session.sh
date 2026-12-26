#!/bin/bash
# session.sh gnome|plasma: tests the panel part in that desktop, in a container that has it (see ci.yml).
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)

"$here/prepare.sh"
export XDG_RUNTIME_DIR=/run/user/0 LIBGL_ALWAYS_SOFTWARE=1
if [ "$1" = gnome ]; then
    python3 -m dbusmock --system --template logind >/dev/null 2>&1 & # GNOME Shell asks for the session
    sleep 1
    export XDG_SESSION_TYPE=wayland XDG_CURRENT_DESKTOP=GNOME
else
    export XDG_CURRENT_DESKTOP=KDE KDE_FULL_SESSION=true KDE_SESSION_VERSION=6 XDG_SESSION_TYPE=x11 LC_ALL=C.UTF-8
    export DISPLAY=:7 QT_QPA_PLATFORM=xcb QT_QUICK_BACKEND=software QT_FORCE_STDERR_LOGGING=1 HOME=/tmp/home
    mkdir -p "$HOME/.config"
fi
# The session's bus starts programs too, so it has to have all of that.
dbus-run-session -- bash "$here/$1.sh"
