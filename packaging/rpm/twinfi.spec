Name:           twinfi
Version:        0.17.1
Release:        1
Summary:        Run a Wi-Fi hotspot while staying connected to Wi-Fi (AP+STA)
License:        MIT
URL:            https://github.com/krotrn/twinfi
Source0:        %{url}/archive/refs/tags/v%{version}.tar.gz#/%{name}-%{version}.tar.gz
BuildArch:      noarch

BuildRequires:  desktop-file-utils
BuildRequires:  openssl
BuildRequires:  python3 >= 3.10
BuildRequires:  python3-jeepney
BuildRequires:  systemd-rpm-macros

Requires:       python3 >= 3.10
Requires:       NetworkManager
Requires:       NetworkManager-wifi
Requires:       iw
Requires:       iproute
# tc: speed limits. On openSUSE it is in iproute2.
Requires:       (iproute-tc or iproute2)
Requires:       usbutils
Requires:       pciutils
Requires:       hicolor-icon-theme
# hostapd mode: a hotspot next to the Wi-Fi connection, and device management.
Recommends:     hostapd
Recommends:     dnsmasq
Recommends:     (nftables or iptables-nft)
# Wi-Fi Direct: Fedora's wpa_supplicant has no control socket.
Recommends:     python3-jeepney
# twinfi vpn import, for an .ovpn file.
Suggests:       NetworkManager-openvpn
# twinfi-gtk, the desktop app.
Recommends:     python3-gobject
Recommends:     gtk4
Recommends:     libadwaita
Recommends:     openssl
Recommends:     python3-qrcode
Recommends:     polkit
# The same on openSUSE.
Recommends:     python3-gobject-Gdk
Recommends:     typelib(Gtk) = 4.0
Recommends:     typelib(Adw) = 1
Recommends:     pkexec

# Everything is in a directory of its own, not in site-packages: those belong to one
# Python version, and this package is for every Fedora and openSUSE release.
%global appdir %{_datadir}/%{name}
%global restart_service /run/twinfi-restart-service

# openSUSE has the same directories, but no macros for them.
%{!?_metainfodir:%global _metainfodir %{_datadir}/metainfo}
%{!?bash_completions_dir:%global bash_completions_dir %{_datadir}/bash-completion/completions}
%{!?zsh_completions_dir:%global zsh_completions_dir %{_datadir}/zsh/site-functions}
%{!?fish_completions_dir:%global fish_completions_dir %{_datadir}/fish/vendor_completions.d}

%description
twinfi broadcasts a Wi-Fi hotspot while the computer stays connected to its own
Wi-Fi network. It has a command line (twinfi) and a GTK 4 desktop app
(twinfi-gtk).

%prep
%autosetup

%build
# Nothing to compile.

%install
install -d %{buildroot}%{appdir} %{buildroot}%{_bindir}
cp -R twinfi_cli twinfi_gui %{buildroot}%{appdir}/
find %{buildroot}%{appdir} -name __pycache__ -prune -exec rm -rf {} +
for tool in twinfi:twinfi_cli.cli:main twinfi-everyday:twinfi_cli.cli:run_everyday twinfi-gtk:twinfi_gui.app:main; do
    code=${tool#*:}
    # Not "python3 -m", which would load modules from the current directory, as root too.
    cat > %{buildroot}%{_bindir}/${tool%%%%:*} <<PY
#!/usr/bin/python3
import sys

sys.path.insert(0, "%{appdir}")

from ${code%%%%:*} import ${code#*:}

sys.exit(${code#*:}())
PY
    chmod 755 %{buildroot}%{_bindir}/${tool%%%%:*}
done

install -Dm644 twinfi_cli/data/twinfi.service -t %{buildroot}%{_unitdir}/
install -Dm755 twinfi_cli/data/twinfi-sleep -t %{buildroot}%{_prefix}/lib/systemd/system-sleep/
install -Dm644 twinfi_cli/data/com.github.twinfi.policy -t %{buildroot}%{_datadir}/polkit-1/actions/
install -Dm644 twinfi_gui/data/com.github.twinfi.Gtk.desktop -t %{buildroot}%{_datadir}/applications/
install -Dm644 twinfi_gui/data/com.github.twinfi.Gtk.metainfo.xml -t %{buildroot}%{_metainfodir}/
for kind in scalable symbolic; do
    install -Dm644 twinfi_gui/data/icons/hicolor/$kind/apps/*.svg -t %{buildroot}%{_datadir}/icons/hicolor/$kind/apps/
done
panel/install.sh %{buildroot}%{_datadir}

export PYTHONDONTWRITEBYTECODE=1
install -d %{buildroot}%{bash_completions_dir} %{buildroot}%{zsh_completions_dir} %{buildroot}%{fish_completions_dir}
python3 -m twinfi_cli completion bash > %{buildroot}%{bash_completions_dir}/twinfi
python3 -m twinfi_cli completion zsh > %{buildroot}%{zsh_completions_dir}/_twinfi
python3 -m twinfi_cli completion fish > %{buildroot}%{fish_completions_dir}/twinfi.fish

%check
desktop-file-validate %{buildroot}%{_datadir}/applications/com.github.twinfi.Gtk.desktop
PYTHONDONTWRITEBYTECODE=1 python3 -m tests.run

%pre
if [ $1 -gt 1 ]; then
    # Stop a hotspot started by the old version while its code is still installed;
    # %posttrans starts it again.
    # stop-requested: a user stopped the hotspot, and the service is about to end.
    if systemctl is-active --quiet twinfi.service 2>/dev/null && [ ! -e /run/twinfi/stop-requested ]; then
        touch %{restart_service}
    fi
    twinfi stop --for-resume >/dev/null 2>&1 || :
    find %{appdir} -name __pycache__ -prune -exec rm -rf {} + 2>/dev/null || :
fi

%post
%systemd_post twinfi.service
# Compiled here, as each release has its own Python version.
/usr/bin/python3 -m compileall -q %{appdir} >/dev/null 2>&1 || :
if [ -f /etc/twinfi/config.json ] || [ -d /etc/apsta ]; then
    # Loading the config as root brings one from an older version up to date.
    twinfi config >/dev/null 2>&1 || :
fi

%posttrans
if [ -e %{restart_service} ]; then
    rm -f %{restart_service} /run/twinfi/resume-pending
    systemctl restart --no-block twinfi.service >/dev/null 2>&1 || :
elif [ -e /run/twinfi/resume-pending ]; then
    %{_prefix}/lib/systemd/system-sleep/twinfi-sleep post || :
fi

%preun
%systemd_preun twinfi.service
if [ $1 -eq 0 ]; then
    twinfi schedule off >/dev/null 2>&1 || :  # its timers would run a binary that is gone
    twinfi stop >/dev/null 2>&1 || :
    find %{appdir} -name __pycache__ -prune -exec rm -rf {} + 2>/dev/null || :
fi

# No changelog here: CHANGELOG.md has it.
%files
%license LICENSE
%doc README.md CHANGELOG.md
%{_bindir}/twinfi
%{_bindir}/twinfi-everyday
%{_bindir}/twinfi-gtk
%{appdir}/
%{_unitdir}/twinfi.service
%{_prefix}/lib/systemd/system-sleep/twinfi-sleep
%{_datadir}/polkit-1/actions/com.github.twinfi.policy
%{_datadir}/applications/com.github.twinfi.Gtk.desktop
%{_metainfodir}/com.github.twinfi.Gtk.metainfo.xml
%{_datadir}/icons/hicolor/scalable/apps/com.github.twinfi.Gtk*.svg
%{_datadir}/icons/hicolor/symbolic/apps/com.github.twinfi.Gtk*.svg
# No dependency on either desktop: their directories are this package's too.
%dir %{_datadir}/gnome-shell
%dir %{_datadir}/gnome-shell/extensions
%{_datadir}/gnome-shell/extensions/twinfi@krotrn.github.io/
%dir %{_datadir}/plasma
%dir %{_datadir}/plasma/plasmoids
%{_datadir}/plasma/plasmoids/com.github.twinfi.plasma/
%{bash_completions_dir}/twinfi
%{zsh_completions_dir}/_twinfi
%{fish_completions_dir}/twinfi.fish
