# Security policy

twinfi runs as root and changes firewall, routing and wireless settings, so we
take security reports seriously.

## Reporting a vulnerability

Please **do not open a public issue**. Use GitHub's private vulnerability
reporting (Security → Report a vulnerability) on
https://github.com/krotrn/twinfi. We aim to acknowledge reports within a week.

## Supported versions

Only the latest release receives security fixes.

## Design notes

- Commands run as argv lists only; no shell interpolation of names, SSIDs or
  other external values.
- Hotspot passwords are stored in `/etc/twinfi/secrets.json` (0600) and passed
  to hostapd/NetworkManager through 0600 files or stdin, never as command-line
  arguments. They are printed only to an interactive terminal (never to the
  journal), and logs never contain them.
- No default password: one is generated randomly on first start. The
  `changeme123` default of twinfi ≤ 0.6 is treated as unset.
- The GUI escalates with `pkexec /usr/bin/twinfi …` under the polkit action
  `com.github.twinfi.manage`, never with a root shell.
- With `twinfi no-password on` (off by default), polkit lets that user run
  `twinfi-everyday` as root without a password while they are logged in at the
  computer, and so any program they run. It refuses all but the actions
  listed in `twinfi_cli/config/everyday.py`: none shows or sets a password, reads or
  writes a file the user names, forwards a port, installs or removes anything.
- In hostapd mode the network is WPA2/WPA3 transition mode with protected
  management frames (`ieee80211w=1`), so WPA3 devices use SAE; `security=wpa2`
  turns WPA3 off for devices that can't join a mixed network.
- People's own passwords (`twinfi people`) are in `/etc/twinfi/people.json`
  (0600); hostapd reads the keys made from them in `/run/twinfi/hostapd.psks`
  (0600, removed on stop). Who has one, and which device used it, is readable by
  everyone on the computer. With people in the profile the hotspot offers WPA2
  only, not WPA3.
- The guest network's name and password (`twinfi guest`) are in
  `/etc/twinfi/guests.json` (0600). What guests may not reach is dropped as it
  comes in, before any other rule: this computer (but for DHCP and DNS), private
  addresses, the networks this computer is on, and each other. These rules are
  there before the network is; if they can't be added, there is no guest network.
  Guests get no IPv6. What a guest may reach is decided by address, so a private
  service your router publishes under a public address stays reachable.
- `twinfi backup` needs root, because every password is in the file. It makes a new
  file only you can read (0600). `twinfi restore` checks a file like settings typed
  in, and keeps the settings it replaces in `/etc/twinfi/before-restore.json` (0600).
- Runtime files live in `/run/twinfi` (root-owned, readable by everyone, with no
  secrets), not in world-writable `/tmp`. The running network's name and
  password, for `twinfi qr` and the app's *Share*, are in
  `/run/twinfi/join.json`, readable by root only (0600), and removed on stop.
- Changes twinfi makes (firewall rules, `ip_forward`, IPv6 forwarding and
  `accept_ra`, interfaces) are recorded and reverted on stop. What a start
  changes is written down in `/run/twinfi` before it changes it, so a start
  that was killed is undone by the next start or stop.
- In hostapd and Wi-Fi Direct modes, this computer forwards only for the
  hotspot, IPv4 and (with `ipv6=yes`) IPv6: if forwarding was off, nothing
  between its other networks is routed. If it was on (Docker, a VPN router),
  other forwarding stays as it was. In the `nmcli` modes NetworkManager turns
  forwarding on, and twinfi adds no such rule.
- Site and ad blocking works by name (DNS). It keeps honest devices away from
  sites, but a VPN or a browser with its own encrypted DNS gets around it.
- `twinfi sites ads on` and `update` download the ad list from GitHub over HTTPS.
  Only host names are taken from it; nothing is sent. twinfi doesn't download it
  by itself.
- A port you forward to a device (`port_forwards`) is open to everyone on the
  networks this computer is on. None are by default.
- With `ipv6=yes`, nothing from outside is routed to the devices over IPv6.
- Privacy: the watcher keeps each device's MAC address and the data it used,
  per day, for 90 days in `/var/lib/twinfi/history.json` (readable by everyone
  on the computer, like `twinfi usage`). For devices with a screen time, it also
  keeps how long each used the internet on the last few days it was used, in
  `/var/lib/twinfi/screen-time.json`, readable the same way. Device names you
  set are in `/etc/twinfi/config.json`. `twinfi uninstall` removes all of it
  unless you keep the settings.
