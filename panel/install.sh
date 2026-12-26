#!/bin/sh
# Copy the GNOME Shell extension and the Plasma widget into a data directory:
#
#   panel/install.sh /usr/share                         as the packages do
#   panel/install.sh /usr/share /usr/local/bin/twinfi   for a twinfi elsewhere than in /usr/bin
#
# Both stay off until a user turns them on (see README).
set -eu

share=${1:?usage: panel/install.sh DATA_DIR [TWINFI]}
twinfi=${2:-/usr/bin/twinfi}
here=$(cd "$(dirname "$0")" && pwd)
gnome=$share/gnome-shell/extensions/twinfi@krotrn.github.io
plasma=$share/plasma/plasmoids/com.github.twinfi.plasma

install -d "$gnome" "$plasma/contents/ui"
install -m644 "$here/gnome/metadata.json" "$here/gnome/extension.js" "$gnome/"
install -m644 "$here/plasma/metadata.json" "$plasma/"
install -m644 "$here/plasma/contents/ui/main.qml" "$plasma/contents/ui/"
for dir in "$gnome" "$plasma/contents/ui"; do
    sed "s|/usr/bin/twinfi|$twinfi|" "$here/logic.mjs" > "$dir/logic.mjs"
    chmod 644 "$dir/logic.mjs"
done
