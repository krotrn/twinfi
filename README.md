# twinfi: Linux Wi-Fi hotspot that keeps your Wi-Fi connected

**Run a WiFi hotspot on Linux while staying connected to WiFi.**

[![CI](https://github.com/krotrn/twinfi/actions/workflows/ci.yml/badge.svg)](https://github.com/krotrn/twinfi/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/twinfi)](https://pypi.org/project/twinfi/)
[![Python](https://img.shields.io/pypi/pyversions/twinfi)](https://pypi.org/project/twinfi/)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue)](https://github.com/krotrn/twinfi/blob/main/LICENSE)
[![Buy Me a Coffee](https://img.shields.io/badge/Buy%20Me%20a%20Coffee-support-FFDD00?logo=buymeacoffee&logoColor=black)](https://www.buymeacoffee.com/krotrn)

twinfi is a command-line tool and GTK 4 desktop app for Linux that shares your
internet over a Wi-Fi hotspot while the same Wi-Fi card stays connected to
your Wi-Fi network (AP+STA mode). It works with NetworkManager, hostapd and
dnsmasq on Ubuntu, Debian, Fedora, openSUSE, Arch, NixOS and other distributions.

`nmcli device wifi hotspot` takes over your WiFi card and drops your
connection. Most modern cards can actually be a client and an access point at
the same time ("AP+STA"). twinfi finds out whether yours can, sets the hotspot
up the right way for it, keeps it healthy, and cleans up completely when you
stop it.

<p align="center">
  <img src="https://raw.githubusercontent.com/krotrn/twinfi/main/docs/screenshots/detect.gif" alt="twinfi detect in a terminal: the Wi-Fi card can run a hotspot while staying connected to Wi-Fi" width="760">
</p>

<details>
<summary>The same output as text</summary>

```
$ twinfi detect

Capability report for wlo1
  →  Driver:   iwlwifi
  →  Chipset:  Intel Corporation Wi-Fi 6 AX200

     ✔  AP mode (hotspot)                    yes
     ✔  STA mode (WiFi client)               yes
     ✔  AP + STA at the same time            yes
     ✘  Guest network next to them           no
     ✘  AP on a different channel than STA   no

Methods
     hostapd  ready
     nmcli    NetworkManager needs a second station interface for this, and the card allows only one

Verdict
  ✔  Your card can run a hotspot while staying connected to WiFi.
  ✔  The hotspot will use the same channel as your WiFi connection.
  →  Next: sudo twinfi start
```

</details>

<p align="center">
  <img src="https://raw.githubusercontent.com/krotrn/twinfi/main/docs/screenshots/app.gif" alt="A tour of the twinfi desktop app: the hotspot running while Wi-Fi stays connected, the connected devices, one device's page, the data used each day, and the settings" width="760">
</p>

## Features

- **Reads the hardware properly**: parses the driver's interface combinations
  to decide whether AP+STA is possible and whether the hotspot must share the
  WiFi channel.
- **Keeps your connection**: the hotspot runs on a virtual interface. If
  your WiFi's channel can't host (radar/DFS channels, or 5 GHz channels the
  card blocks), it runs as a Wi-Fi Direct group on a channel of its own, as
  Windows does, on cards that support that. A mode that drops WiFi is used
  only if you allow it (`--allow-disconnect`).
- **All-or-nothing setup**: every step registers its own undo, so a failure
  part-way leaves nothing behind, and `stop` removes exactly what `start` added.
- **WPA3**: in hostapd mode, WPA3 devices connect with WPA3 and the rest
  with WPA2.
- **Stays up**: a watcher restarts the hotspot after suspend/resume or a
  driver reset and moves it when your WiFi changes channel. If your WiFi goes
  away, the hotspot stays and twinfi looks for it, or another network you saved,
  and moves to its channel to join it, as phones do. With `idle_stop` set, it stops
  a hotspot nobody has used for a while.
- **Works with your firewall**: firewalld, iptables (including ufw/docker
  setups) and nftables. Picks a hotspot subnet that doesn't clash with your
  networks. DNS goes through your normal resolver, so captive portals and VPN
  DNS keep working.
- **Fast**: up to 80 MHz channels on 5 GHz and Wi-Fi 6 if your card supports
  them: automatic for Wi-Fi Direct on Intel cards, `width=wide` elsewhere. It
  steps down when the driver refuses.
- **Client management**: list, disconnect, pause and speed-limit devices in
  any mode, and give them a daily screen time, downtime (no internet after
  21:00, say) or a data cap, or block them; in hostapd mode, let only the devices you list
  join.
- **Ad and site blocking** for everyone or one device, apps such as TikTok or
  YouTube included.
- **Guest network** with its own name and password, apart from your devices, and
  passwords of their own for people.
- **Through your VPN**: all devices, or those you choose, use the VPN of this
  computer, and have no internet while it is down. Add one from its `.ovpn` or
  WireGuard file.
- **Groups of devices**, such as *Kids*, that are paused and limited together.
- **Is it slow?** says why, and measures whether the internet or the hotspot is the
  slow part.
- **Control from your phone**: see who is connected, pause, block and limit devices, add a guest,
  switch the VPN, block sites and ads, see the usage, restart the hotspot.
- **Backup** of every setting to a file, and back.
- **Problem report**: one file for an issue, without your passwords and names.
- **Fixed addresses and port forwarding**, to reach a game or a server on a
  device from outside the hotspot.
- **Hidden network** option, and a QR code to join (`twinfi qr` or the app).
- **Safe by default**: a random password on first start (never a shared
  default), passwords never on a command line, a scoped polkit action for the
  GUI.
- **Desktop app** (GTK 4/libadwaita) with a guide for the first start, the speed now, a page for each
  device, guest passes, data use by day, QR-code sharing and a system tray
  icon.
- **A switch in the panel**: a Quick Settings toggle for GNOME and a widget for
  KDE Plasma 6 turn the hotspot on and off, without the app running.

## Install

One command for any distribution:

```bash
curl -fsSL https://raw.githubusercontent.com/krotrn/twinfi/main/get.sh | sh
```

It uses the package below for your distribution (pacman repository, PPA, or
the release `.deb` on Debian or `.rpm` on Fedora and openSUSE), and installs from source when there is none,
with the dependencies from your package manager. It also installs `hostapd`
and `dnsmasq`, and the desktop app's libraries when you're in a graphical
session. Run it again to update. Options go after `sh -s --`, e.g.
`curl -fsSL … | sh -s -- --cli-only`: `--cli-only`, `--gui`, `--source`
(skip the packages), `--dry-run` (show what it would run).

> **Coming from apsta?** twinfi is apsta's new name (since 0.13). Packages and
> `get.sh` replace apsta, and the first `sudo twinfi` command moves your
> settings from `/etc/apsta` and your boot service. The `apsta` command still
> works for now and reminds you of the new name. See the
> [changelog](https://github.com/krotrn/twinfi/blob/main/CHANGELOG.md) for each install route.

Or install it yourself:

### Ubuntu / Pop!\_OS (PPA)

```bash
sudo add-apt-repository ppa:krotrn/apsta
sudo apt update
sudo apt install twinfi
```

### Arch Linux and derivatives

```bash
sudo tee -a /etc/pacman.conf >/dev/null <<'CONF'

[twinfi]
SigLevel = Optional TrustAll
Server = https://github.com/krotrn/twinfi/releases/download/arch-repo
CONF
sudo pacman -Sy twinfi          # or: yay -S twinfi
sudo pacman -S --needed hostapd dnsmasq   # recommended (hostapd mode)
```

### Fedora

Download `twinfi-*.noarch.rpm` from the
[latest release](https://github.com/krotrn/twinfi/releases/latest); it works on
every Fedora release. Then:

```bash
sudo dnf install ./twinfi-*.noarch.rpm
```

### openSUSE (Tumbleweed, Leap 16)

The same `twinfi-*.noarch.rpm` from the
[latest release](https://github.com/krotrn/twinfi/releases/latest). It isn't
signed; the release's `SHA256SUMS` has its checksum.

```bash
sudo zypper install --allow-unsigned-rpm ./twinfi-*.noarch.rpm
```

### NixOS

Try it with `nix run github:krotrn/twinfi -- detect`. To install it, add the flake
and its module to your system's `flake.nix`:

```nix
{
  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";
  inputs.twinfi.url = "github:krotrn/twinfi";
  inputs.twinfi.inputs.nixpkgs.follows = "nixpkgs";

  outputs = { nixpkgs, twinfi, ... }: {
    nixosConfigurations.my-computer = nixpkgs.lib.nixosSystem {
      modules = [
        ./configuration.nix
        twinfi.nixosModules.default
        {
          programs.twinfi.enable = true;
          programs.twinfi.startAtBoot = true;  # instead of `twinfi enable`
        }
      ];
    };
  };
}
```

Update it with `nix flake update twinfi` and `sudo nixos-rebuild switch`. NixOS keeps
services in its configuration, so `twinfi enable`, `twinfi schedule` and `twinfi update`
don't change anything there and say what to set instead. With
`networking.nftables.enable`, the firewall must also let devices reach this computer
for an address: `twinfi start` names the interface to allow.

With Nix on another distribution, install it for the whole computer:

```bash
sudo nix profile add --profile /nix/var/nix/profiles/default github:krotrn/twinfi
sudo /nix/var/nix/profiles/default/bin/twinfi enable   # start the hotspot at boot
```

`twinfi enable` and `twinfi schedule` refuse to use a copy in a user's own profile: that
user could replace what root then starts.

### From source (any distribution)

```bash
git clone https://github.com/krotrn/twinfi && cd twinfi
sudo ./install.sh              # installs into /usr/local
sudo ./install.sh --uninstall  # removes it again
```

`sudo twinfi update` and `sudo twinfi uninstall` work the same way it was
installed, whichever route that was: the pacman repository, the PPA, the
`.deb` or `.rpm`, or `install.sh`.

Runtime requirements: Python ≥ 3.10, NetworkManager, `iw`, `iproute2`.
Recommended: `hostapd` + `dnsmasq` (needed for client management), and one of
`iptables`/`nftables`/`firewalld`. On Fedora, openSUSE, Alpine and Void, the
Python library `jeepney` enables the [Wi-Fi Direct fallback](https://github.com/krotrn/twinfi/blob/main/docs/wifi-direct.md). Desktop app: see [Desktop app](#desktop-app).

> **pipx/pip users:** `sudo` can't see `~/.local/bin`. Install system-wide
> with `sudo pipx install --global twinfi` (pipx ≥ 1.5), or use the packages above.

## Usage

```bash
twinfi detect                         # what can my card do?
sudo twinfi start                     # start (keeps WiFi when the card allows it)
sudo twinfi start --allow-disconnect  # also allow a mode that drops WiFi
sudo twinfi stop
sudo twinfi restart                   # stop and start again, for settings that need it
twinfi status                         # --check: exit code only (0 running, 3 not)

sudo twinfi enable                    # start at boot, recover after sleep (systemd/OpenRC/runit)
sudo twinfi disable

sudo twinfi update                    # update to the latest release (alias: upgrade)
sudo twinfi uninstall                 # remove twinfi, its settings and its log (--keep-config keeps settings)
```

### Configuration

```bash
twinfi config                              # show the active profile
sudo twinfi config --set ssid=MyHotspot --set band=a
sudo twinfi config --set method=p2p --set channel=149   # own channel, always on 5 GHz 149
sudo twinfi config --password-stdin        # prompts; nothing ends up in shell history
sudo twinfi config --generate-password
sudo twinfi config --show-password
sudo twinfi qr                             # QR code a phone camera can scan to join

twinfi profile list
sudo twinfi profile create travel
sudo twinfi profile use travel
```

Settings:

| Setting | Values | Meaning |
| ------- | ------ | ------- |
| `ssid`, `password` | | The network's name and password |
| `band` | `auto` (default), `bg` (2.4 GHz), `a` (5 GHz) | Used whenever the hotspot has a channel of its own. `auto` picks 5 GHz if the card may host there, else 2.4 GHz. Choose `bg` for devices without 5 GHz |
| `channel` | `auto` (default) or a number | `auto` picks the least crowded channel the card allows |
| `width` | `auto` (default), `wide`, `20` | `wide` uses the fastest settings the card supports, `20` the most compatible (20 MHz). `auto` is fast only on setups where that has been tested |
| `security` | `auto` (default), `wpa2` | `auto` offers WPA3 next to WPA2 in hostapd mode, so each device uses the best it supports; it falls back to WPA2 only if the card can't. `wpa2`: WPA2 only, for devices that won't join a mixed network |
| `metered` | `auto` (default), `yes`, `no` | `yes` tells Android devices the hotspot is metered, so they hold back updates, backups and large downloads. `auto` does so when this computer's own connection is metered (a phone's hotspot, a mobile modem), as NetworkManager judges it. If that changes while the hotspot runs, devices are made to join again, since they learn it only then (on a NetworkManager hotspot, the watcher restarts it) |
| `method` | `auto` (default), `hostapd`, `nmcli`, `p2p`, `nmcli-single` | How the hotspot runs. `p2p` (Wi-Fi Direct) always uses your band and channel, at the cost of shared speed ([details](https://github.com/krotrn/twinfi/blob/main/docs/wifi-direct.md)) |
| `interface` | `auto` (default) or a name | Which WiFi card to use |
| `hidden` | `yes`, `no` | Stop broadcasting the name; devices type it or scan the QR code |
| `ipv6` | `no` (default), `yes` | Give devices IPv6 too, when this computer's connection has it: addresses in a private (unique local) prefix that stays the same, shared with NAT66 like IPv4. Devices reach IPv6-only sites over it; most prefer IPv4 for sites that have both, as they do with any private IPv6 address. While it runs, this computer routes no other IPv6 (restart Docker or libvirt if they start meanwhile and need it). Needs hostapd or Wi-Fi Direct mode; otherwise, or when it can't be set up, devices get IPv4 and `twinfi status` says why |
| `isolate` | `no` (default), `yes` | Keep devices apart: they reach the internet but not each other (good for guests). Needs hostapd mode, or NetworkManager 1.28 or later; twinfi won't start a hotspot that can't do it |
| `idle_stop` | `off` (default) or minutes (1–1440) | Stop the hotspot once no device has been connected for this long, as `twinfi stop` would. The watcher does it, so it needs the service (`twinfi enable`) or systemd, where `twinfi start` and the app watch too. Changes apply to a running hotspot, and `twinfi status` and the app say when it will stop |
| `data_cap` | `off` (default) or a size per device, such as `500MB` or `2GB` | Once a device has used this much since the hotspot started (download and upload, counted across reconnects), it is slowed to 256 Kbps until the hotspot stops: enough for messages, not for video. The watcher counts, so like `idle_stop` it needs the service or systemd. Raising the cap or turning it off lets slowed devices go |
| `data_cap_period` | `session` (default), `daily` | What `data_cap` counts: `session`, everything since the hotspot started; `daily`, what each device used since midnight (this computer's time). With `daily` the cap starts again every midnight, and slowed devices go back to their own speed. USED in `twinfi clients` still counts from the start |
| `total_cap` | `off` (default) or a size, such as `20GB` | A data cap for all devices together, for a data plan with a limit. The watcher (and the app) say so when 80% is used. Counted in the same period as `data_cap`, and by the watcher too; like it, a count with `session` starts again when the hotspot is started again |
| `total_cap_action` | `slow` (default), `stop` | Once `total_cap` is used up: `slow` every device to 256 Kbps, or `stop` the hotspot. With `daily`, a hotspot started again the same day begins a new count |
| `client_caps` | `MAC=SIZE` list | A device's own data cap instead of `data_cap`, such as `aa:bb:cc:dd:ee:ff=5GB`; `off` gives it no cap. Easier with `twinfi clients cap` (see below) |
| `guest_passes` | `MAC=TIME` list | Devices that may join until a time, then are blocked; easier with `twinfi clients guest` (see below) |
| `paused_macs` | MAC list | Devices without internet until resumed; easier with `twinfi clients pause` (see below) |
| `client_downtime` | `MAC=FROM-UNTIL [DAYS]` list | When a device has no internet, such as `aa:bb:cc:dd:ee:ff=21:00-07:00 mon-fri`; easier with `twinfi clients downtime` (see below) |
| `client_screen_time` | `MAC=LENGTH` list | How long a device has internet each day, such as `aa:bb:cc:dd:ee:ff=2h`; easier with `twinfi clients screentime` (see below) |
| `client_addresses` | `MAC=NUMBER` list | The last number of the address a device always gets, such as `aa:bb:cc:dd:ee:ff=50`; easier with `twinfi clients address` (see below) |
| `port_forwards` | `PORT=MAC/PORT` list | This computer's ports that lead to a device, such as `8080=aa:bb:cc:dd:ee:ff/80` or `5060/udp=…`; easier with `twinfi clients forward` (see below) |
| `block_ads` | `yes`/`no` | Block the sites on the ad list (default `no`); easier with `twinfi sites ads on`, which downloads it |
| `blocked_sites` | list | Sites and apps no device can use, such as `example.com, tiktok`; easier with `twinfi sites block` (see below) |
| `client_blocked_sites` | `MAC=SITE+SITE` list | The same for one device, such as `aa:bb:cc:dd:ee:ff=tiktok+example.com` (see below) |
| `vpn` | `off` (default), `auto` or an interface | The VPN of this computer that devices go through, or have no internet: `auto` is the one that is up. Easier with `twinfi vpn` (see below) |
| `vpn_devices` | MAC list | The devices that go through it; empty: all (see below) |
| `allowed_macs` | MAC list | Only these devices may join (see below) |
| `blocked_macs` | MAC list | These devices may not join, even with the password (see below) |
| `client_limits` | `MAC=KBPS` list | Speed limits per device, upload and download (see below) |

With hostapd, these change on a running hotspot, without a restart: `ssid`,
the password, `security` (except turning WPA3 on), `hidden` and `allowed_macs`.
So do `metered` (also with Wi-Fi Direct) and everything set per device. Devices
join again by themselves, unless the name or password is a new one. The rest,
such as `band` and `isolate`, needs `sudo twinfi restart`; twinfi says so when
you save them.

On most laptop cards a normal hotspot has to share your WiFi's channel, so
`band` and `channel` can't always be followed. twinfi never ignores them
silently: `twinfi start`, `twinfi status` and the app's *Why it runs this way*
section say what it chose and why, and so does `/var/log/twinfi.log`.

In hostapd mode the hotspot is a WPA2/WPA3 network (transition mode): WPA3
devices join with WPA3 and its protected management frames, older ones with
WPA2. `twinfi status` says which the hotspot offers. The NetworkManager and
Wi-Fi Direct methods offer WPA2 only, and so does a 64-digit hex key in place
of a password.

Configuration lives in `/etc/twinfi/` and passwords in the root-only
`/etc/twinfi/secrets.json`.

### Clients

```bash
twinfi clients                               # connected devices: IP, name, data used, signal, time
sudo twinfi clients name aa:bb:cc:dd:ee:ff "Mia's phone"   # name a device
sudo twinfi clients disconnect phone         # by your name for it, hostname, IP or MAC
sudo twinfi clients disconnect phone --block # and keep it out, also after a restart
sudo twinfi clients unblock aa:bb:cc:dd:ee:ff
sudo twinfi clients limit 192.168.42.17 8000 # Kbps, upload and download
sudo twinfi clients unlimit 192.168.42.17
```

For each device, `twinfi clients` and the app's *Devices* tab show what it
downloaded and uploaded during this connection, its signal strength and how
long it has been connected, as the WiFi driver reports them. `twinfi
clients` also shows what it used in all since the hotspot started (USED),
counted across reconnects while a watcher runs.

Devices often call themselves things like `android-3f2a…`. Give one a name
with `twinfi clients name` (or *Name* on its page in the app): it shows in
every list and notification and works wherever twinfi asks for a device, in
every profile. A device that isn't connected is named by its MAC address;
`twinfi clients name MAC` with no name forgets the name, and `twinfi clients
name` alone lists the names.

Listing, disconnecting and speed limits work in every mode. Blocking and the
allowlist below need hostapd mode.

To let only your own devices join, list their MAC addresses. Anyone else is
refused even with the password. This needs hostapd mode; twinfi won't start a
hotspot it can't restrict.

```bash
sudo twinfi config --set allowed_macs="aa:bb:cc:dd:ee:ff, 11:22:33:44:55:66"
sudo twinfi config --set allowed_macs=      # anyone with the password again
```

Blocked devices are saved in the profile's `blocked_macs`, so they stay out
after a stop, a restart or a reboot. You can also edit the list directly; a
running hotspot applies it at once (devices added to it are disconnected).
hostapd refuses them. The other modes have no such list, so there twinfi drops
everything a blocked device sends or gets, and the watcher sends it away again
when it joins: it has no internet, but for a few seconds it may reach your
other devices (`isolate` prevents that).

```bash
sudo twinfi config --set blocked_macs="aa:bb:cc:dd:ee:ff"
sudo twinfi config --set blocked_macs=      # unblock everyone
```

A guest pass lets a device join for a while and then blocks it, for a
visitor's phone. The watcher (the service, or systemd) ends it; a pass that ended while nothing watched is a
block at the next start. Passes are saved in the profile's `guest_passes`.
With an allowlist (`allowed_macs`), add the guest to it first.

```bash
sudo twinfi clients guest phone 3h          # also 90m, 1h30m, 2d; unblocks it if it was blocked
sudo twinfi clients guest                   # the passes, and when they end
sudo twinfi clients guest phone off         # call it off: the device may stay
```

Speed limits are saved the same way, in `client_limits`, and apply from the
moment a device joins, also after a restart. `twinfi clients limit` and
`unlimit` take a MAC address while the hotspot is off.

```bash
sudo twinfi config --set client_limits="aa:bb:cc:dd:ee:ff=8000, 11:22:33:44:55:66=2000"
sudo twinfi config --set client_limits=     # no limits
```

A data cap is the same for every device: `sudo twinfi config --set
data_cap=2GB`. A device past it shows `(data cap)` in `twinfi clients`, and a
speed limit of its own applies again only once the cap is raised or off, or,
with `data_cap_period=daily`, at midnight: `sudo twinfi config --set
data_cap=1GB --set data_cap_period=daily` gives each device 1 GB a day.
A device can have its own cap instead, by MAC address, or by IP or name while
the hotspot runs:

```bash
sudo twinfi clients cap phone 500MB     # this device: 500 MB, then slowed
sudo twinfi clients cap laptop off      # no cap for this one
sudo twinfi clients uncap phone         # the profile's data_cap again
```

To take a device's internet without disconnecting it, pause it; or give it
downtime, a time without internet that comes back every day or on the days
you choose. A window across midnight belongs to the day it begins:

```bash
sudo twinfi clients pause tablet                  # until you resume it
sudo twinfi clients resume tablet
sudo twinfi clients downtime tablet 21:00-07:00   # every night
sudo twinfi clients downtime tablet 21:00-07:00 --days mon-thu,sun   # school nights
twinfi clients downtime                           # who has downtime
sudo twinfi clients downtime tablet off
```

Or give it a screen time, so many hours of internet a day. Once they are used,
it has none until midnight (this computer's time):

```bash
sudo twinfi clients screentime tablet 2h          # also 45m, 1h30m
twinfi clients screentime                         # who has one, and how much is used
sudo twinfi clients screentime tablet off
```

Time counts only while the device really uses the internet: a phone in a pocket
that checks for messages uses none. It is kept across restarts of the hotspot
and the computer. A device that changes its MAC address counts as a new one.

The device stays connected and keeps its address, so it doesn't look for
another network, but nothing it sends or receives gets through. This works in
every mode; the kernel needs `tc` with `cls_flower`, as speed limits do. The
watcher begins and ends downtime and counts screen time, so both need the
service or systemd.

Give people passwords of their own, instead of telling everyone the same one:

```bash
sudo twinfi people add Ana        # a random password, with a QR code to scan
sudo twinfi people show Ana       # show it again
twinfi people                     # who has one, and their devices now
sudo twinfi people remove Ana     # it stops working; only Ana's devices are disconnected
```

The hotspot's own password keeps working. This needs hostapd, and WPA2: a WPA3
hotspot can't tell which of several passwords a device uses, so with people in
the profile twinfi doesn't offer WPA3. Changes apply at once, without a restart.

Give guests a network of their own, apart from your devices:

```bash
sudo twinfi guest on Visitors     # a random password, with a QR code to scan
sudo twinfi guest show            # show it again
twinfi guest                      # who is on it
sudo twinfi guest off             # the name and password are kept for the next time
```

Guests reach the internet, but not your devices, this computer, the networks it
is on, or each other. The guest network comes and goes while your own stays up.
It needs hostapd and a card that can run two hotspot networks next to its WiFi
connection, which many (most Intel ones among them) can't: `twinfi detect` says
whether yours can. Guests get plain 20 MHz speed and IPv4, sites blocked for
everyone are blocked for them, and a blocked device can't join it either.

Send devices through a VPN this computer is connected to, also those that can't run
one themselves, such as a TV:

```bash
sudo twinfi vpn on                   # every device, guests too, by the VPN that is up
sudo twinfi vpn on wg0 --only tv     # this VPN, and only this device (while on, "on" keeps the choice)
sudo twinfi vpn add tablet           # one more; remove tablet: past it again
twinfi vpn                           # how it is now, and the VPNs there are
sudo twinfi vpn off
```

While the VPN is down, or not connected yet, these devices have **no internet** (a kill
switch): nothing they send goes out by this computer's own connection. Their DNS goes
through the VPN too, to its own servers, or to Quad9 and Cloudflare if it names none.
IPv6 isn't sent through it, so it is refused. The watcher puts right what another program
breaks, and stops the hotspot if it can't. Only a program that empties the whole firewall
(`nft flush ruleset`) also removes what keeps devices in, for the seconds until the
watcher looks, or for good without a watcher; `sudo twinfi vpn` then says it isn't applied.

The VPN can be one you add from its file (see below), or one that NetworkManager,
`wg-quick`, OpenVPN or your VPN's own program connects. It has to have an interface, such
as `wg0` or `tun0` (WireGuard, OpenVPN and most VPN apps). The connection your computer itself is online by,
such as mobile data or PPPoE, isn't taken for one. An L2TP or PPTP VPN that carries all of
this computer's traffic looks the same: it is only taken if NetworkManager connected it. If several are up, name one. Your VPN's own
kill switch may refuse to forward for other devices: allow that there. With chosen
devices, remember that one which changes its MAC address (see *Private Wi-Fi Address*
below) isn't chosen any more, so it goes past the VPN; send every device to be sure.
A chosen device has no internet on the guest network. This works with every method.

#### A VPN from its file

Most VPNs give you a file for OpenVPN (`.ovpn`) or WireGuard (`.conf`):

```bash
sudo twinfi vpn import home.ovpn     # asks for the name and password if there are any, and connects
sudo twinfi vpn on home              # send the hotspot's devices through it
sudo twinfi vpn disconnect home      # until: sudo twinfi vpn connect home
sudo twinfi vpn connect home --log   # shows what happens meanwhile, and the VPN's log
sudo twinfi vpn delete home
```

It gets the file's name, up to 15 letters, or the one you give with `--name`. Certificates
in files of their own are read from the same folder. One such VPN is connected at a time, for
this computer too. While the hotspot runs, twinfi connects it (also after a boot) and
connects it again when it drops; without a hotspot, `connect` does. In the app, its row says
how far it is, *Show Log* shows what NetworkManager and OpenVPN say meanwhile, and *Cancel*
stops it. Nothing of that is saved, but it can name your VPN's server: look before you post it.

NetworkManager makes the connection. OpenVPN needs its plugin: `network-manager-openvpn` on
Debian and Ubuntu, `NetworkManager-openvpn` on Fedora and openSUSE, `networkmanager-openvpn`
on Arch. Your login is kept in NetworkManager's file, which only root can read. The VPN
isn't part of a backup: import its file again on another computer.

twinfi refuses a file that runs commands (`up`, `plugin`, `PostUp` and the like), as they
would run as root. Only the usual scripts that set the VPN's DNS are left out instead, since
NetworkManager does that. It also can't use a VPN that asks for a new code each time, a key on
a smart card, or an AmneziaWG file: connect those with their own program. If it leaves out
something else that NetworkManager can't do, it says so. With a VPN that has no IPv6, this
computer's own IPv6 connections go past it; the hotspot's devices have none meanwhile.

#### If the settings are lost

If the settings are lost while such a hotspot runs (`config.json` is damaged or gone), it
stays as it is, devices kept to the VPN, and nothing can be changed: put them back with
`sudo twinfi restore FILE`, or run `sudo twinfi stop` and start again. Until then only the
VPN they used counts, with the DNS servers it had. If that one is down or changed, or
something needs a repair, the devices have no internet, and `twinfi vpn` says why. If the
hotspot needs a restart, or a repair that other devices need too, it stops instead, and doesn't come back by itself. No hotspot starts by
itself (at boot, after sleep, on schedule) while `config.json` is damaged, or gone after a
hotspot that kept devices to a VPN; `twinfi status` and the app say so.

Block ads, sites and apps, for everyone or for one device:

```bash
sudo twinfi sites block example.com               # and everything under it, for everyone
sudo twinfi sites block tiktok --device tablet    # an app, for one device
twinfi sites                                      # what is blocked
sudo twinfi sites unblock example.com             # or: all
sudo twinfi sites ads on                          # downloads the ad list the first time
sudo twinfi sites ads update                      # download it again, now and then
```

The apps it knows are Discord, Facebook, Instagram, Netflix, Roblox, Snapchat,
TikTok, Twitch and YouTube. Changes apply at once, though a device may remember a
site's address for some minutes. It works by name (DNS), with hostapd and Wi-Fi
Direct: a device that asks another DNS server is answered here all the same, and
encrypted DNS on its usual port is refused, so an Android phone whose *Private
DNS* names a provider has no internet until that is set to automatic. A VPN, or a
browser set to its own encrypted DNS, still gets around it. The ad list is
[StevenBlack/hosts](https://github.com/StevenBlack/hosts), downloaded from GitHub
only when you ask for it.

Set limits once for several devices, by putting them in a group:

```bash
sudo twinfi groups add Kids tablet mias-phone     # makes the group; add more later
sudo twinfi groups screentime Kids 2h             # each device gets 2 hours a day
sudo twinfi groups downtime Kids 21:00-07:00      # off: none
sudo twinfi groups block Kids tiktok example.com  # unblock Kids all: none any more
sudo twinfi groups pause Kids                     # and resume
twinfi groups                                     # the groups, their devices and limits
sudo twinfi groups remove Kids tablet             # without a device: delete the group
```

A device is in one group at most. Its own screen time and downtime go before the
group's; it is offline while either is paused, and reaches none of the sites
blocked for either.

To reach a server or a game on a device from the network this computer is on,
forward a port to it. Others then use this computer's address:

```bash
sudo twinfi clients forward laptop 8080 80        # this computer's port 8080 leads to port 80 of laptop
sudo twinfi clients forward console 3074 --udp    # the same port, UDP
twinfi clients forward                            # the ports forwarded
sudo twinfi clients unforward 8080
sudo twinfi clients address laptop 50             # always the address that ends in .50
sudo twinfi clients address laptop off            # any address again, and no ports lead to it
```

A device that a port leads to gets a fixed address by itself. Only the last
number is yours to choose: the rest depends on which networks are in use when
the hotspot starts. A forwarded port is open to everyone on the network this
computer is on, so forward only what they may use; and if a program on this
computer uses the same port, they reach the device instead of it (twinfi says
so). Changes apply at once. Connections already open through a port you remove
end too if `conntrack` is installed; without it they last until they end.

This works with hostapd and Wi-Fi Direct, over IPv4. To reach a device from the
internet, your router has to forward the port to this computer too.

Phones often use a random MAC per network: look up the one they use for your
hotspot (Android: *Wi-Fi → your hotspot → Privacy*, or set it to the device
MAC; iPhone: *Private Wi-Fi Address*).

### Why is it slow?

```bash
twinfi why-slow           # what slows the hotspot, the most telling first
twinfi why-slow phone     # what slows this device
twinfi why-slow --speed   # measure: is it the internet, or the hotspot?
twinfi why-slow --json
```

Each cause comes with what to do about it: a speed limit or a used-up data cap,
a weak signal (this computer's own WiFi, or a device's), one card that receives
and sends everything, the slower 2.4 GHz band, a narrow channel, or one crowded
by the neighbours' networks. It listens for networks nearby, which can pause the
hotspot for a moment. In the app it's *Is it slow?* on the Hotspot tab.

Only `--speed` (*Measure* in the app) sends anything over the internet: it
downloads up to 50 MB, or 10 MB if this computer's connection is metered, from
Cloudflare's speed test (speed.cloudflare.com), which sees your IP address as any
website does. Then it sends up to 20 MB to each of up to five devices, which need
no app for it; that counts as data they used, and devices close to a
data cap are left out. A device's speed limit holds here too.

### Schedule

With systemd, the hotspot can start and stop by itself at set times. Two
timers (`twinfi-on.timer` and `twinfi-off.timer`) run `twinfi schedule
apply`, which starts the hotspot inside the window and stops it outside;
setting a schedule applies it at once, and a start that fails (no WiFi yet)
is tried again a few times. A time missed while the computer was off is
caught up when it starts, a resume after sleep outside the window doesn't
bring the hotspot back, and a
couple of minutes after a boot the window is applied, so a boot service
(`twinfi enable`) starting the hotspot at night is followed by a stop. A
window across midnight, such as `22:00-06:00`, works too: it belongs to the
day it begins.

```bash
sudo twinfi schedule 08:00-23:00                  # every day
sudo twinfi schedule 07:30-18:00 --days weekdays  # or weekends, or mon-fri, sat,sun
twinfi schedule                                   # what is set
sudo twinfi schedule off
```

The stop works like `twinfi stop`, so nothing restarts the hotspot until the
next start. Removing twinfi (`twinfi uninstall`, or the package) removes the
timers.

### Control it from your phone

```bash
sudo twinfi phone on "Mia's phone"   # connect it first; shows the address and a password
twinfi phone                         # the address and its QR code, and which phones may
sudo twinfi phone add PHONE          # let another one, or: remove PHONE
sudo twinfi phone password           # a new password; phones have to log in again
sudo twinfi phone off
```

The phone opens a page on this computer: who is connected and what they used, with
buttons to pause or block a device, and the codes to scan: a guest's for the guest
network, and the hotspot's own for a new device of yours. Tap a device to name it, limit
its speed, data or hours a day, or block sites for it. *More* has the VPN, blocked sites
and ads, the usage day by day, why it is slow, and *Restart or stop*. In the app:
*Settings*, *Control from a phone*.

It asks for its password again before it shows the hotspot's, and before it restarts or
stops the hotspot. Your phone goes offline by those; after a stop, only the computer can
start the hotspot again.

The page is for the phones you allow, with the password, and only over the hotspot:
not from the network this computer is on, the guest network or the internet. The first
time, the browser warns about the certificate, because this computer made it itself;
`sudo twinfi phone` shows its fingerprint to compare. It needs `openssl`, and something
that watches the hotspot (`twinfi start` with systemd, or `sudo twinfi enable`).
A backup doesn't hold any of this.

### Backup

```bash
sudo twinfi backup                 # every setting, in twinfi-backup-DATE.json
sudo twinfi restore FILE           # put them back, here or on another computer
sudo twinfi restore --undo         # have the settings from before that again
```

The file has every profile, device name and limit, the schedule and **all
passwords**, so keep it private. Not in it: the usage history, the ad list, and
whether the hotspot starts at boot (`sudo twinfi enable`).

### Usage history

While the hotspot runs, its watcher (`twinfi enable` or `twinfi start`) also
keeps what each device used, day by day, in `/var/lib/twinfi/history.json`
(saved every few minutes; `twinfi usage` also shows what is counted since):
the last 90 days, across restarts and reboots.

```bash
twinfi usage          # today, the last 7 and the last 30 days, per device
twinfi usage --json   # every day kept
twinfi usage --csv > usage.csv   # the same for a spreadsheet: date, device, MAC, bytes
```

`twinfi uninstall` removes the history too, unless `--keep-config` keeps the
settings; removing only the package keeps both. When no watcher ran for a while on a hotspot that did, what
devices used meanwhile counts on the day the watcher is back. A damaged
history file is moved aside (`history.json.corrupt-…`)
and a new one started.

### Scripting

`status`, `detect`, `config`, `clients`, `schedule`, `usage` and `start` accept `--json`. See
[docs/json-output.md](https://github.com/krotrn/twinfi/blob/main/docs/json-output.md) for the keys and exit codes.

```bash
twinfi status --json | jq -r '.clients[].ip'
```

## Desktop app

<p>
  <img src="https://raw.githubusercontent.com/krotrn/twinfi/main/docs/screenshots/hotspot.png" alt="Hotspot tab, with the speed over the last 5 minutes" width="400">
  <img src="https://raw.githubusercontent.com/krotrn/twinfi/main/docs/screenshots/device.png" alt="A device's page: its connection, data cap and data used" width="400">
</p>
<p>
  <img src="https://raw.githubusercontent.com/krotrn/twinfi/main/docs/screenshots/usage.png" alt="Usage tab: the data used each day and by device" width="400">
  <img src="https://raw.githubusercontent.com/krotrn/twinfi/main/docs/screenshots/settings.png" alt="Settings, as a list of pages" width="400">
</p>
<p>
  <img src="https://raw.githubusercontent.com/krotrn/twinfi/main/docs/screenshots/share.png" alt="Share dialog with QR code" width="250">
  <img src="https://raw.githubusercontent.com/krotrn/twinfi/main/docs/screenshots/guide.png" alt="Setup guide: a name and a password" width="250">
  <img src="https://raw.githubusercontent.com/krotrn/twinfi/main/docs/screenshots/narrow.png" alt="Narrow window with tabs at the bottom" width="190">
</p>

Open **Hotspot (twinfi)** from your app menu, or run `twinfi-gtk`. The first
time, a guide checks your WiFi card, asks for a name and a password, starts the
hotspot and shows the QR code to join; it's in the menu too (*Setup Guide…*).

- **Hotspot**: one button to start/stop, whether you're still connected to
  your WiFi, devices, data and running time at a glance, a graph of the speed
  over the last 5 minutes, how much of the hotspot's data cap is used, a
  profile switcher, and **Share**: a QR code phones
  can scan, plus the password. *Is it slow?* finds out why, with buttons to
  fix what can be fixed.
- **Devices**: everything connected, with each device's speed now and which one
  uses the most. Choose a device for its own page: its
  signal and data, how much of its data cap it used, and its name, speed
  limit, data cap, pausing its internet, screen time, downtime, blocked sites, group,
  fixed address, forwarded ports, guest pass, disconnecting and blocking. Blocked devices can be unblocked here, and what is saved for
  devices that aren't connected removed. Blocking a device or removing a limit
  offers *Undo*. When a
  device joins, is slowed for using its data cap, or has 10 minutes of screen
  time left or none, the app says which one, with a desktop notification while
  it's in the tray. A device that was never on your hotspot before is announced
  as new, and a click opens its page, where you can block it. Under *Settings*,
  *Startup and notifications* you choose to hear about every device, new ones
  only, or nothing. (A phone that changed its private address counts as new.)
- **Usage**: the data used today, in the last 7 and 30 days, each day as a
  graph, and by device, as `twinfi usage` counts it; *Export…* saves it as CSV.
- **Settings**, in short pages: groups of devices that share limits, network name, password (or a new random one), band,
  channel, speed, security (WPA2 and WPA3, or WPA2 only), metered, method,
  interface, IPv6, *Stop when unused*, data caps, the devices allowed to join, passwords
  for people, a guest network, control from a phone, a VPN for devices (also from its file), blocked sites, profiles (create and delete), a backup of
  every setting, notifications, a schedule (start and stop at set
  times; systemd only), *Start automatically* (boot +
  recovery after sleep), *Show in the tray at login*, and what your WiFi
  card supports. When a change waits for a restart, *Restart Now* does it.

The window adapts to its size (the sidebar becomes tabs at the bottom of a narrow one),
and follows your light/dark preference. Shortcuts: <kbd>Ctrl</kbd>+<kbd>R</kbd>
or <kbd>F5</kbd> refresh, <kbd>Ctrl</kbd>+<kbd>1</kbd> to <kbd>4</kbd> open a
tab, <kbd>Ctrl</kbd>+<kbd>Q</kbd> quits; <kbd>Ctrl</kbd>+<kbd>?</kbd> lists them.
Screen readers read the graphs as a sentence.

**System tray.** While the app runs, an icon in the panel shows whether the
hotspot is on (faded and struck through when it's off, with a "!" when
twinfi can't report its status) and, in its tooltip, how many devices are
connected. Right-click it to start or
stop the hotspot, share it, open the device list, switch profile or band, turn
*Start automatically* on or off, or open Settings. Clicking the icon shows or
hides the window, and closing the window keeps the app in the tray. Turn on
*Hide tray icon while the hotspot is off* to let the panel tuck it away until
the hotspot starts (KDE Plasma moves it into the hidden icons; waybar and some
other bars hide it completely).

The icon belongs to the desktop app, not to the hotspot service, so it is
there only while `twinfi-gtk` runs. Turn on *Show in the tray at login* in
Settings (or run `twinfi-gtk --background`) to start straight into the tray.
That setting adds an XDG autostart entry, which desktops such as KDE Plasma,
GNOME and Xfce run at login. Window managers usually don't: on Hyprland (unless
started through uwsm), Sway or i3, start it from your config instead, e.g.
`exec-once = twinfi-gtk --background` in `hyprland.conf` or
`exec twinfi-gtk --background` for Sway and i3. It works wherever the panel supports
StatusNotifierItem: KDE Plasma, Xfce, Cinnamon, MATE, Budgie, LXQt, waybar and
other Wayland bars, and GNOME with the AppIndicator extension (included in
Ubuntu). Bars that only support the old XEmbed tray, such as i3bar and polybar,
need [snixembed](https://git.sr.ht/~steef/snixembed). Without a tray, the app
works as before: closing the window quits it.

**A switch in the panel.** GNOME 45 or later can have the hotspot in Quick
Settings, and Plasma 6 as a widget: turn it on or off, see its name and how many
devices are connected, and open the app or its settings. They work without the
app running. The packages and `install.sh` install both (`pip` doesn't), and they
stay off until you turn them on:

- **GNOME**: log out and in again after installing twinfi, then turn on *Hotspot
  (twinfi)* in the *Extensions* app, or run
  `gnome-extensions enable twinfi@krotrn.github.io`.
- **KDE Plasma**: right-click the panel, *Add or Manage Widgets…*, and drag
  *Hotspot (twinfi)* to the panel. To have it in the system tray instead,
  right-click the tray's arrow, *Configure System Tray…*, *Entries*. There, the
  icon moves behind the arrow while the hotspot is off.

<p align="center">
  <img src="https://raw.githubusercontent.com/krotrn/twinfi/main/docs/screenshots/panel-gnome.png" alt="GNOME's Quick Settings with the hotspot on: its name, 3 devices connected, Open twinfi and Settings" width="330">
  <img src="https://raw.githubusercontent.com/krotrn/twinfi/main/docs/screenshots/panel-plasma.png" alt="The Plasma widget with the hotspot on: a switch, its name, 3 devices connected, Open twinfi and Settings" width="330">
</p>

Starting, stopping and changing settings ask for your password through
polkit. It's remembered for a few minutes while the app stays open.

**Without a password.** *Settings → Startup → Everyday actions without a password*, or
`sudo twinfi no-password on`, stops asking you for starting and stopping, pausing,
blocking and naming devices, their limits, groups, blocked sites, switching profiles, and the VPN
on or off. It is off until you turn it on, and holds only for you, while you are logged in at
this computer: not over SSH, and not for other users. Any program you run can then do these
things too. Settings, passwords, new VPNs, forwarded ports, backups, updates and uninstalling
always ask. `sudo twinfi no-password off` asks for everything again.

**Requirements.** The packages above install everything. From source, install
your distribution's GTK bindings:

| Distribution           | Packages                                                                                   |
| ---------------------- | ------------------------------------------------------------------------------------------ |
| Ubuntu / Debian / Mint | `python3-gi gir1.2-gtk-4.0 gir1.2-adw-1 python3-qrcode`                                    |
| Fedora                 | `python3-gobject gobject-introspection gtk4 libadwaita python3-qrcode`                     |
| openSUSE               | `python3-gobject python3-gobject-Gdk typelib-1_0-Gtk-4_0 typelib-1_0-Adw-1 python3-qrcode` |
| Arch                   | `python-gobject gtk4 libadwaita python-qrcode`                                             |

It works with libadwaita 1.1 / GTK 4.6 and newer, and uses newer libadwaita
features when your system has them. CI checks it on Ubuntu 22.04, Debian 12,
Ubuntu 24.04, Fedora and Arch. `python3-qrcode` is optional; without it,
Share shows the name and password only.

### Shell completion

The Arch and Debian/Ubuntu packages and `install.sh` install completions for
bash, zsh and fish. To install them yourself (for example after `pip install`),
pick your shell (if the folder doesn't exist yet, create it with `sudo mkdir -p`):

```bash
twinfi completion bash | sudo tee /etc/bash_completion.d/twinfi >/dev/null
twinfi completion zsh  | sudo tee /usr/local/share/zsh/site-functions/_twinfi >/dev/null
twinfi completion fish | sudo tee /etc/fish/completions/twinfi.fish >/dev/null
```

Then open a new terminal. zsh caches completions; if `twinfi <Tab>` still
does nothing, run `rm -f ~/.zcompdump*` and open another one.

## How it works

`twinfi start` picks the first method that works on your machine:

| Method         | When                                    | WiFi stays up | Client management |
| -------------- | --------------------------------------- | ------------- | ----------------- |
| `hostapd`      | card supports AP+STA, hostapd installed | yes           | yes               |
| `nmcli`        | card supports AP+STA and two stations   | yes           | list/kick         |
| `p2p`          | WiFi's channel can't host; card can run Wi-Fi Direct on a second channel | yes (speed shared) | list/kick |
| `nmcli-single` | card supports AP only                   | **no**        | list/kick         |

NetworkManager makes the hotspot's interface a second station before it makes it an access point.
Many cards, Intel's among them, have one station at a time (`#{ managed } <= 1` in `twinfi detect`),
so `nmcli` can't work on them.

```mermaid
flowchart LR
    S(["sudo twinfi start"]) --> H{"AP+STA card and<br/>hostapd installed?"}
    H -- "yes" --> HA["hostapd ✔<br/>WiFi stays up"]
    H -- "no / failed" --> N{"AP+STA card that can<br/>have two stations?"}
    N -- "yes" --> NM["nmcli ✔<br/>WiFi stays up"]
    N -- "no / failed" --> P{"Wi-Fi Direct on a<br/>second channel?"}
    P -- "yes" --> PG["p2p ✔<br/>WiFi stays up, own channel"]
    P -- "no / failed" --> D{"WiFi not connected, or<br/>--allow-disconnect?"}
    D -- "yes" --> NS["nmcli-single ✔<br/>WiFi drops"]
    D -- "no" --> E(["Explains why, suggests a fix"])
```

A method that fails part-way is rolled back completely before the next one
is tried.

On single-channel cards (most laptop chips) the hotspot has to use the same
channel as your WiFi. twinfi reads it from the live connection. Some channels
can't host a hotspot: radar (DFS) channels 52–144, 6 GHz, and 5 GHz channels
the card's firmware blocks. On cards that can run a Wi-Fi Direct group on a
second channel (most Intel cards) twinfi then gives the hotspot a channel of
its own; the radio switches between the two, so they share its speed. See
[docs/wifi-direct.md](https://github.com/krotrn/twinfi/blob/main/docs/wifi-direct.md) for which cards and distributions
support it. On other cards twinfi refuses with an explanation; see
[docs/5ghz-wifi.md](https://github.com/krotrn/twinfi/blob/main/docs/5ghz-wifi.md).
The hotspot follows the connection when it changes channel (on systemd,
also when started with `twinfi start` or the GUI).

New to this? [docs/how-it-works.md](https://github.com/krotrn/twinfi/blob/main/docs/how-it-works.md) explains it in plain
language, with the common problems and fixes. For the design, see
[docs/ARCHITECTURE.md](https://github.com/krotrn/twinfi/blob/main/docs/ARCHITECTURE.md).

## Troubleshooting

- **Won't start while connected to a 5 GHz network** (e.g. a phone hotspot
  or a campus network on a DFS channel)? Your card can't host on that channel
  and has no [Wi-Fi Direct fallback](https://github.com/krotrn/twinfi/blob/main/docs/wifi-direct.md) (`twinfi detect`
  shows whether it does, and what's missing).
  Switch the network to 2.4 GHz, or see [docs/5ghz-wifi.md](https://github.com/krotrn/twinfi/blob/main/docs/5ghz-wifi.md)
  for why and the other fixes.
- `TWINFI_DEBUG=1 sudo twinfi start` prints every step; privileged runs also log
  JSON lines to `/var/log/twinfi.log`.
- The service's own log: `journalctl -u twinfi`.
- In hostapd mode, `journalctl -u twinfi-hostapd -u twinfi-dnsmasq` shows the
  daemons' own logs.
- If SELinux (Fedora, openSUSE) keeps them from a file, `sudo ausearch -m AVC -ts recent`
  shows which one.
- Still stuck, or a wrong verdict from `twinfi detect`? Make a report soon after it
  happens, and attach it to a
  [new issue](https://github.com/krotrn/twinfi/issues/new?template=bug_report.yml):

  ```bash
  sudo twinfi report        # twinfi-report-DATE.txt; in the app: Report a Problem in the menu
  ```

  It has versions, what the card can do, the settings, the network's state and the
  logs. Passwords, and the names and addresses of networks, devices and people, are
  replaced by words such as `<network 1>`. Read it before you share it: a name
  twinfi doesn't know could still be in a log.

**Desktop app:**

- *"No polkit authentication agent is running"*: your session has no agent to
  ask for the password. GNOME, KDE, Cinnamon, MATE and Xfce start one; on
  i3/sway/Hyprland start one yourself, e.g. `polkit-gnome` or `lxpolkit`.
- *"Not authorized"*: your account isn't an administrator (not in `sudo` /
  `wheel`).
- *"twinfi is not installed"* window: the desktop app can't find the `twinfi`
  command. Install the CLI (it's in the same package) or put it on `PATH`.
- Settings changes apply to the next start; stop and start the hotspot.
- *No tray icon*: your panel needs StatusNotifierItem support. On GNOME,
  install and turn on the *AppIndicator and KStatusNotifierItem Support*
  extension, or use twinfi's own switch in Quick Settings, which needs no tray
  (*A switch in the panel*, above); on i3bar or polybar, run `snixembed`. Window managers such as
  Hyprland and Sway have no tray of their own: use a bar with one (waybar's
  `tray` module). Without a tray the app still works, it just quits when you
  close the window.
- *No tray icon after login*: *Show in the tray at login* uses an XDG
  autostart entry, which window managers usually ignore. Start
  `twinfi-gtk --background` from your window manager's config.
- *Tray icon hidden while the hotspot is off*: *Hide tray icon while the
  hotspot is off* is on. Turn it off in Settings if your bar hides the icon
  completely.

If your card can't do AP+STA, `twinfi recommend` suggests USB adapters with
in-kernel drivers that can (MediaTek mt7921au, mt7612u, mt7610u, mt7925u).

## Compared with other tools

| | Keeps your Wi-Fi connected | Picks a mode for your card | Own channel when Wi-Fi is on a DFS / "no IR" channel | Undoes a failed start | GUI |
| --- | --- | --- | --- | --- | --- |
| **twinfi** | yes, when the card supports AP+STA | yes (`twinfi detect`) | yes, as a Wi-Fi Direct group (most Intel cards) | yes, step by step | GTK 4 |
| `nmcli device wifi hotspot` / GNOME Settings hotspot | no, the card becomes the hotspot | no | no | n/a | GNOME Settings |
| [create_ap](https://github.com/oblique/create_ap) | yes, with a virtual interface | partly | no | partly | no (archived in 2021) |
| [linux-wifi-hotspot](https://github.com/lakinduakash/linux-wifi-hotspot) | yes, with a virtual interface | partly | no | partly | GTK 3 |
| hostapd + dnsmasq by hand | if you set it up | you decide | you set it up | no | no |

twinfi also handles firewalld, iptables and nftables, picks a subnet that
doesn't clash with your networks, follows your Wi-Fi when it changes
channel, and survives suspend/resume.

## Supported hardware

Any card whose driver reports an AP+STA interface combination can run a
hotspot while staying connected. `twinfi detect` tells you for your card.

| Card / chipset | Driver | Status |
| --- | --- | --- |
| Intel Wi-Fi 6 AX200, AX201 | `iwlwifi` (`iwlmvm`) | AP+STA on the Wi-Fi channel; Wi-Fi Direct fallback tested on AX201 |
| Other Intel Wi-Fi 5/6/6E (7260 … AX211) | `iwlwifi` (`iwlmvm`) | Expected to work like the AX201 |
| Intel Wi-Fi 7 (BE200 …) | `iwlwifi` (`iwlmld`) | Unknown, reports welcome |
| MediaTek USB: mt7921au, mt7925u, mt7612u, mt7610u | `mt76` family | AP+STA (suggested by `twinfi recommend`) |
| Realtek, Qualcomm/Atheros, Broadcom | various | Depends on the driver; run `twinfi detect` |

Tried twinfi on a card that isn't listed? Please
[open a hardware report](https://github.com/krotrn/twinfi/issues/new?template=hardware_report.yml)
with `twinfi detect --json`.

## FAQ

### How do I share Wi-Fi over Wi-Fi on Linux without disconnecting?

Install twinfi and run `sudo twinfi start`. If your card supports AP+STA, the
hotspot runs on a second, virtual interface and your Wi-Fi connection stays
up. `twinfi detect` tells you beforehand whether your card can.

### Why does `nmcli device wifi hotspot` disconnect my Wi-Fi?

NetworkManager's hotspot turns the card itself into an access point, so it
can no longer be a client. twinfi adds a separate access-point interface next
to the client one instead.

### How do I check if my Wi-Fi card supports AP+STA?

Run `twinfi detect`. It reads the driver's interface combinations (the same
data as `iw phy phy0 info`) and says whether AP and client can run at the
same time, and whether they must share a channel.

### Can I run a 5 GHz hotspot while connected to Wi-Fi?

On most laptop cards the hotspot must use the same channel as your Wi-Fi, so
it's 5 GHz when your Wi-Fi is on 5 GHz. Radar (DFS) channels and channels the
firmware blocks can't host a hotspot; on those, twinfi uses a Wi-Fi Direct
group on its own channel when the card supports it. See
[5 GHz Wi-Fi](https://github.com/krotrn/twinfi/blob/main/docs/5ghz-wifi.md).

### Which distributions does it work on?

Any Linux distribution with NetworkManager, `iw` and `iproute2`, and
Python 3.10 or newer. There are packages for Ubuntu and Pop!\_OS (PPA),
Debian, Fedora, openSUSE and Arch Linux, a Nix flake, a package on PyPI, and an installer for everything else. CI
tests Ubuntu 22.04 and 24.04, Debian 12, Fedora and Arch.

### Can I control the hotspot from the system tray?

Yes. While the desktop app runs it shows an icon in the panel: the menu
starts and stops the hotspot, shares it, switches profile or band and opens
Settings. Turn on *Show in the tray at login* in Settings to have it there
after every login. It works on KDE Plasma, Xfce, Cinnamon, MATE, Budgie,
LXQt, waybar and other Wayland bars, and on GNOME with the AppIndicator
extension. GNOME's Quick Settings and KDE Plasma can also have a switch that works
without the app: see [Desktop app](#desktop-app).

### Is twinfi an alternative to create_ap?

Yes. create_ap was archived in September 2021 and is no longer maintained.
twinfi covers the same use case (a hotspot from a Wi-Fi card that stays
connected) and adds capability detection, a Wi-Fi Direct fallback, full
rollback and a desktop app.

## Contributing

Contributions are welcome. See [CONTRIBUTING.md](https://github.com/krotrn/twinfi/blob/main/CONTRIBUTING.md). The test
suite runs without root or WiFi hardware.

Security issues: see [SECURITY.md](https://github.com/krotrn/twinfi/blob/main/SECURITY.md).

## License

MIT

<a href="https://www.buymeacoffee.com/krotrn" target="_blank"><img src="https://cdn.buymeacoffee.com/buttons/v2/default-yellow.png" alt="Buy Me a Coffee" style="height: 60px !important;width: 217px !important;" ></a>
