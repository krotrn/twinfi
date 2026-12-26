#!/bin/bash
# The widget in a real Plasma 6 panel, on a virtual screen: it loads, shows a start and a stop, and a click in
# its popup starts the hotspot. Run by session.sh in a container.
set -uo pipefail

Xvfb :7 -screen 0 1280x800x24 >/dev/null 2>&1 &
cp /usr/share/color-schemes/BreezeDark.colors "$HOME/.config/kdeglobals"
printf '[General]\nColorScheme=BreezeDark\n[Icons]\nTheme=breeze-dark\n' >>"$HOME/.config/kdeglobals"
printf '[Theme]\nname=breeze-dark\n' >"$HOME/.config/plasmarc"
# shellcheck source=tests/panel/checks.sh
. "$(dirname "$0")/checks.sh"

wait_for "the screen" 15 test -S /tmp/.X11-unix/X7
kbuildsycoca6 >/dev/null 2>&1
kwin_x11 >/dev/null 2>&1 &
plasmashell --no-respawn >/tmp/shell.log 2>&1 &
qdbus=$(command -v qdbus6 || ls /usr/lib/qt6/bin/qdbus)
script() { "$qdbus" org.kde.plasmashell /PlasmaShell org.kde.PlasmaShell.evaluateScript "$1" 2>&1; }
shot() { import -window root "/panel-screenshots/plasma-$1.png"; }
shell_is_ready() { [[ $(script "print(panels().length)") == [1-9]* ]]; }
asked() { grep -q "^$1" /tmp/calls; }

wait_for "Plasma and its panel" 90 shell_is_ready
: >/tmp/calls
script 'const w = panels()[0].addWidget("com.github.twinfi.plasma"); print(w.type + " " + w.id)'
wait_for "the widget to ask for the hotspot's state" 20 asked status
shot off
: >/tmp/calls
twinfi start
: >/tmp/calls
wait_for "it to see a start elsewhere" 15 asked status
sleep 1
shot on
twinfi stop
sleep 2

: >/tmp/calls
xdotool mousemove 1250 770 click 1 # the widget, at the end of the panel
sleep 2
: >/tmp/calls
xdotool mousemove 1245 677 click 1 # the switch in its popup
wait_for "a click on its switch to start the hotspot" 10 asked start
wait_for "it to ask again once that is done" 10 asked status
sleep 1
shot popup
no_errors() { ! grep -F "plasmoids/com.github.twinfi.plasma/" /tmp/shell.log; }
check "no errors in Plasma's log" no_errors
finish
