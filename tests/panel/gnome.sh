#!/bin/bash
# The extension in a real GNOME Shell, without a screen: switched on, clicked, told of a start elsewhere,
# of a failure, and switched off again. Run by session.sh in a container.
set -uo pipefail

gsettings set org.gnome.desktop.interface color-scheme prefer-dark
gsettings set org.gnome.shell welcome-dialog-last-shown-version 999
gnome-shell --headless --unsafe-mode --virtual-monitor 1280x800 >/tmp/shell.log 2>&1 &
# shellcheck source=tests/panel/checks.sh
. "$(dirname "$0")/checks.sh"

ev() { gdbus call --session -d org.gnome.Shell -o /org/gnome/Shell -m org.gnome.Shell.Eval "$1" 2>&1; }
TILE="const q=Main.panel.statusArea.quickSettings; const t=q.menu._grid.get_children().find(c=>c.title==='Hotspot');"
tile() { ev "$TILE JSON.stringify([t.checked, t.subtitle])"; }
is() { [[ $(tile) == *"$1"* ]]; }
click() { ev "$TILE t.emit('clicked', 0); 1" >/dev/null; }
shot() {
    ev "const {Shell,Gio}=imports.gi; const s=new Shell.Screenshot(); const f=Gio.File.new_for_path('/panel-screenshots/gnome-$1.png').replace(null,false,0,null); s.screenshot(false,f,(o,r)=>{o.screenshot_finish(r);f.close(null)}); 1" >/dev/null
    sleep 1.5
}
shell_is_ready() { [[ $(ev "Main.layoutManager._startingUp") == *false* ]]; }

wait_for "GNOME Shell" 60 shell_is_ready
gnome-extensions enable twinfi@krotrn.github.io
wait_for "the extension to be on, with the hotspot off" 15 is '[false,'
ev "Main.overview.hide(); $TILE q.menu.open(); 1" >/dev/null
sleep 1
shot off
click
wait_for "a click to start the hotspot" 10 is '[true,'
check "it ran twinfi start" grep -qx start /tmp/calls
shot on
ev "$TILE q.menu.close(); 1" >/dev/null
twinfi stop
wait_for "a stop elsewhere to show" 10 is '[false,'
twinfi start
wait_for "a start elsewhere to show" 10 is '[true,'
click
wait_for "a click to stop it" 10 is '[false,'
touch /tmp/fail
click
failure_is_told() { [[ $(ev "JSON.stringify(Main.messageTray.getSources().flatMap(s=>s.notifications.map(n=>n.body)))") == *"No Wi-Fi card"* ]]; }
wait_for "a failed start to be told" 10 failure_is_told
check "the hotspot shows as off after it" is '[false,'
shot failure
rm /tmp/fail

gnome-extensions disable twinfi@krotrn.github.io
is_gone() { [[ $(ev "$TILE String(t)") == *undefined* ]]; }
wait_for "the tile to be gone" 10 is_gone
sleep 1
: >/tmp/calls
sleep 6
check "it asks nothing when it is off" test ! -s /tmp/calls
for _ in 1 2 3; do
    gnome-extensions enable twinfi@krotrn.github.io
    gnome-extensions disable twinfi@krotrn.github.io
done
gnome-extensions enable twinfi@krotrn.github.io
wait_for "it to be back after switching it on and off" 15 is '[false,'
no_errors() { ! grep -iE "twinfi.*(error|critical)|JS ERROR|has been already (disposed|finalized)" /tmp/shell.log; }
check "no errors in the shell's log" no_errors
finish
