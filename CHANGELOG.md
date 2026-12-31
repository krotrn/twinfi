# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/).

## [Unreleased]

## [0.18.2] - 2026-12-31

### Fixed

- No hotspot where SELinux is enforcing, as on Fedora: hostapd and dnsmasq weren't allowed to read
  their settings in `/run/twinfi`. Their files now have the labels the system's policy has for them.
  (#80)
- A hotspot counted as live when dnsmasq had ended at once, so devices got no address; with Wi-Fi
  Direct it was restarted every few seconds. Now that start fails, and the next method is tried.
- `nmcli` is no longer tried on cards that have one station interface at a time, such as Intel's:
  NetworkManager can't bring its hotspot's interface up there. It took 10 seconds and ended in "No
  suitable device found" about another device. The next method is tried at once, and `twinfi detect`
  says why instead of "ready". `detect --json` adds `capability.two_stations`.

### Changed

- When hostapd or dnsmasq doesn't start and SELinux may be why, the message says so, and how to see
  what was denied.

## [0.18.1] - 2026-12-28

### Fixed

- The app said "Another program uses port 8443" while the page for phones was up. Where two watchers
  run, as with twinfi.service and twinfi-watch.service, each started a page; the one that found the
  port taken wrote over what the other had said. Now only one starts it, and the other takes over if
  that one ends.

## [0.18.0] - 2026-12-27

### Added

- The page for phones shares the Wi-Fi: the hotspot's name, password and QR code, after the page's
  password is given again.
- More to do from the page for phones: tap a device to name it, limit its speed, data or hours a day,
  or block sites for it; switch the VPN and choose who goes through it; block sites and ads; see the
  usage day by day; find out why it is slow; turn the guest network off; and restart or stop the
  hotspot, after the page's password is given again.

## [0.17.1] - 2026-12-27

### Added

- After an update, the app offers to restart itself; hidden in the tray, it does so at once. Until now
  it stayed the old version until it was quit from its menu or the tray. The hotspot stays on.

## [0.17.0] - 2026-12-27

### Added

- Everyday actions without a password: a switch in the app's settings, or
  `sudo twinfi no-password on`. Start, stop, pause, block, limits and the VPN's switch then work at once
  for you, in the app, its tray icon and the desktop's panel. It is off until you turn it on; settings, passwords
  and files still ask.
- While a VPN from a file is being connected, the app says how far it is and for how long, shows
  NetworkManager's and OpenVPN's log as it comes, and can cancel it. In a terminal:
  `sudo twinfi vpn connect NAME --log`, also for `twinfi vpn import`.

### Changed

- The app answers a click at once: what you clicked shows a spinner until its result does, a switch
  stays where you put it meanwhile, and what you click next waits its turn instead of being refused.
- Commands start faster, `twinfi status` by a sixth, and with firewalld a change asks it once whether
  it runs instead of up to three times.
- The app reads the status from one `twinfi status --serve` that stays running while it is open,
  instead of starting a `twinfi` each time. It looks every two seconds instead of five.

### Fixed

- Where NetworkManager is set to manage every Wi-Fi interface, as on Ubuntu Server, it took the
  hotspot's for a moment at each start. Now and then its wpa_supplicant then reset the interface under
  the running hotspot, which devices saw but couldn't join until it was started again.
- Where systemd-networkd is set to configure every interface, or every Wi-Fi one, it could take the
  hotspot's address away right after a start: devices joined, but got no address.
- Without systemd, stopping the hotspot didn't wait until hostapd and dnsmasq had let go of everything,
  so that a start right after it could fail.
- The app could show the old state for five more seconds after an action, if its regular refresh was
  under way when the action ended.
- `--password-stdin` asks for the password it sets: the guest network's, a person's or the page for
  phones' was called the hotspot's.

## [0.16.0] - 2026-12-27

### Added

- A VPN from its file: `sudo twinfi vpn import FILE` takes OpenVPN's `.ovpn` and WireGuard's
  `.conf`, asks for the login if there is one, and connects it through NetworkManager.
  `twinfi vpn connect`, `disconnect` and `delete` do the rest, and while the hotspot runs the
  VPN is connected again when it drops. A file that would run commands on this computer is
  refused. In the app: *Settings → VPN → Add a VPN File…*.
- Devices through a VPN: `sudo twinfi vpn on` sends the hotspot's devices, all or only
  those you choose, through a VPN this computer is connected to, with their DNS. While
  the VPN is down they have no internet, so nothing gets past it. Restored settings
  (`twinfi restore`) apply it to a running hotspot too. In the app:
  *Settings → VPN*.
- A hotspot doesn't start by itself (at boot, after sleep, on schedule, by the watcher)
  while `config.json` is damaged: it would come back with the default settings.
  `twinfi status` and the app say so.
- Changing something while `config.json` is damaged or gone no longer loses the passwords,
  people and guest networks of the other profiles: they are kept in `/etc/twinfi`
  (`secrets.json.lost-TIME` and the like).
- Control the hotspot from your phone: `sudo twinfi phone on PHONE`, or *Control from a
  phone* in the app's settings. A page on this computer shows who is connected, pauses
  and blocks devices, and shows guests the code they join with. Only phones on the
  hotspot that you allow can open it, with a password and over HTTPS.
- `twinfi report`, and *Report a Problem* in the app's menu: one file with what an
  issue needs (versions, what the card can do, settings, logs), without your
  passwords and the names and addresses of networks, devices and people.
- A switch for the hotspot in the panel, without the app running: a Quick Settings
  toggle for GNOME 45 and later, and a widget for KDE Plasma 6. They show the name
  and how many devices are connected. The packages and `install.sh` install both;
  the README says how to turn them on. `twinfi-gtk --settings` opens the app's
  settings.
- A package for Fedora and openSUSE: `twinfi-*.noarch.rpm` in every release, used by
  `get.sh`, `sudo twinfi update` and `sudo twinfi uninstall`.
- A Nix flake: `nix run github:krotrn/twinfi`, and a NixOS module, `programs.twinfi`.
- `twinfi why-slow --speed`, *Measure* in the app under *Is it slow?*, measures the
  internet connection and the hotspot's Wi-Fi to each device, and says which one is
  the slow part.
- Groups of devices, such as *Kids*: set a pause, downtime, screen time and blocked
  sites once for all of them, with `twinfi groups` or in the app under *Settings →
  Groups*. A device's own page says which group it is in.
- The app announces a device that was never on your hotspot before as new, and says
  when a device's screen time is almost or all used. *Settings → Startup and
  notifications* can limit the news to new devices.
- `twinfi backup` saves every setting to one file, with the passwords, and `twinfi
  restore` puts it back, here or on another computer. `twinfi restore --undo` takes
  that back. In the app: *Settings → Backup*.
- A guest network: `twinfi guest on Visitors` opens a second network with a name
  and password of its own. Guests reach the internet, but not your devices, this
  computer or each other. In the app: *Settings → Guest network*. For cards that
  can run two hotspot networks at once, which `twinfi detect` now says.
- `twinfi why-slow`, and *Is it slow?* in the app: what slows the hotspot, or one
  device, and what to do about it. It looks at speed limits and data caps, how
  well this computer hears your WiFi and the devices, the band, the channel's
  width and how crowded it is.
- Fewer restarts: with hostapd, a new network name, password, security (except
  turning WPA3 on), hidden name or list of allowed devices applies to the running
  hotspot in a second. So does `metered`, also with Wi-Fi Direct, and when this
  computer's connection becomes metered. Devices join again; they keep their
  addresses, and nothing they used is forgotten.
- Passwords for people: `twinfi people add Ana` gives someone a password (and QR
  code) of their own. `twinfi people remove Ana` makes it stop working and
  disconnects only their devices. In the app: *Settings → People*. With these the
  hotspot uses WPA2, because WPA3 can't tell several passwords apart.
- Ad and site blocking: `twinfi sites block example.com` for everyone, `twinfi
  sites block tiktok --device tablet` for one device, `twinfi sites ads on` for
  ads and trackers. In the app: *Settings → Blocked sites*, and each device's page.
- Port forwarding: `twinfi clients forward laptop 8080 80` leads this computer's
  port 8080 to a server or a game on a device; also on its page in the app.
- Fixed addresses for devices: `twinfi clients address laptop 50`.
- Screen time: how long a device has internet each day, such as `twinfi clients
  screentime tablet 2h`; also on its page in the app, which shows how much is
  used. Time counts while the device really uses the internet.
- Blocking devices, and guest passes, work in every mode, not only with hostapd:
  also on a Wi-Fi Direct or NetworkManager hotspot.
- A guide for the first start in the app: what your Wi-Fi card can do, a name
  and a password, and the QR code to join. Also in the menu (*Setup Guide…*).
- Pausing a device: `twinfi clients pause` and `resume`, or *Pause* on its
  page in the app. It stays connected, without internet.
- Downtime for a device: no internet at set times, such as `twinfi clients
  downtime tablet 21:00-07:00 --days mon-fri`; also in the app.
- A data cap for the whole hotspot, `total_cap`. Once all devices together
  used it up, every device is slowed or the hotspot stops (`total_cap_action`).
  The app shows how much is used, and says so at 80%.
- Each device's speed now in the app's Devices tab, and which one uses the most.
- `twinfi usage --csv`, and *Export…* in the app's Usage tab: the usage history
  for a spreadsheet.
- `twinfi restart` stops the hotspot and starts it again the same way. The app
  offers *Restart Now* when a saved setting waits for it.
- *Undo* in the app after blocking a device, or removing a speed limit, a data
  cap or downtime.
- A window with the app's keyboard shortcuts, and Ctrl+1
  to Ctrl+4 to open a tab.
- Descriptions for screen readers of the app's graphs, device rows and buttons.
- The app's Settings show the schedule and set or remove it (times and days),
  as `twinfi schedule` does. `status --json` reports it as `schedule`.
- A *Support twinfi* link in the app's About window.
- A new look for the app: a sidebar (a bottom bar in a narrow window), a status
  card and the hotspot's numbers at a glance, and clearer device rows with an
  icon, signal and badges for limits and caps. Save in Settings is offered only
  once something changed.
- A page for each connected device in the app: its connection in numbers, how
  much of its data cap it used, its name, speed limit and data cap, and
  disconnecting or blocking it. Choose a device to open it.
- The app's Settings are split into short pages, each with its own Save button.
  The list says which pages have changes that aren't saved.
- An IPv6 switch in the app's Settings (the `ipv6` setting), and the devices'
  IPv6 network among the technical details of a running hotspot.
- A Usage tab in the app: data used today, in the last 7 and 30 days, each day
  as a graph, and by device. The Hotspot tab shows the speed now with the last
  5 minutes as a graph, and a device's page what it used lately.
- Guest passes in the app: let a device stay for an hour up to a week on its
  page, after which it is blocked, or call the pass off, as `twinfi clients
  guest` does.
- The app sets or removes a device's own data cap, as `twinfi clients cap` and
  `uncap` do.
- `status --json` and `clients --json` report each device's data cap and what
  counts against it (`cap_bytes`, `cap_used_bytes`).

### Changed

- CI requires 97 % test coverage, up from 94 %. `make mutate` shows which
  small changes to a module its tests don't notice (see `CONTRIBUTING.md`).

### Fixed

- The hotspot no longer keeps this computer off its WiFi. On cards that use one channel at a
  time, a WiFi that was gone for more than about a minute (a router that restarts, say) and came
  back on another channel than the hotspot's couldn't connect until the hotspot was stopped.
  Now the hotspot stays up while the WiFi is away, twinfi looks for it and for other networks you
  saved, and the hotspot moves to its channel once it is there, as on a phone. It doesn't look
  if you disconnected the WiFi yourself.
- Installing the Debian and Ubuntu package no longer turns the hotspot on. It started one at once
  and at every boot, which only `sudo twinfi enable` should do. An update leaves it as it is: if
  yours starts at boot and you don't want that, run `sudo twinfi disable` once.
- Updating the Debian, Ubuntu or Arch package while a hotspot runs starts it again afterwards,
  as the Fedora package and `install.sh` do. It stayed off. An update doesn't start one you
  stopped, and removing these packages turns off the start at boot too.
- The hotspot comes back after sleep on computers where systemd is installed but another init
  system runs, such as Debian with sysvinit.
- `twinfi stop` holds while the hotspot waits for the WiFi before it starts: at boot, after sleep
  and after an update. It said that no hotspot was running, and up to 30 seconds later one started.
- Stopping the hotspot takes all of it down: systemd could end a command that was doing that, and
  the guest network's hostapd, for one, kept running.
- `twinfi enable` works on Alpine: its service asked for one named `NetworkManager`, which is
  `networkmanager` there, so OpenRC refused to start it.
- Running `install.sh` again to update works on Ubuntu 26.04. It stopped at the panel toggles,
  and kept the old shell completions: `install` there can't replace a file with a command's output.
- `twinfi enable` within seconds of `twinfi disable` starts the hotspot on Void (runit) too.
- `twinfi stop` after a hotspot run by NetworkManager (`method=nmcli`, `nmcli-single`) turns
  IPv4 forwarding off again if it was off before: NetworkManager leaves it on.
- The hotspot started at boot (`twinfi enable`, with systemd) can use hostapd mode:
  its service didn't get hostapd's answers, took it for broken, and fell back to a
  NetworkManager hotspot or none.
- With firewalld and Docker on the same computer, the hotspot's devices have internet, and
  forwarded ports work: Docker has iptables drop what this computer forwards, which
  firewalld's zones can't change.
- A hotspot in hostapd or Wi-Fi Direct mode no longer makes this computer a
  router between its other networks (a VPN, virtual machines, ethernet): if
  IPv4 forwarding was off, only the hotspot's traffic is forwarded while it
  runs, as with IPv6. If it was on (Docker, for example), other forwarding is
  left alone.
- `twinfi stop` after a start that was killed before it saved its state now
  stops the hostapd and dnsmasq that start left running, deletes its virtual
  interface and gives it back to NetworkManager. The next start, in any mode,
  does the same first. Before, only the NAT and IPv6 rules were removed.
- `twinfi clients limit` failed for a second device, or when a limit was
  changed ("Could not attach a clsact qdisc"), on current kernels. So did a
  data cap that slowed more than one device.
- With the OpenRC or runit service, a stop (`twinfi stop`, `idle_stop`) could
  be undone at once: the supervisor ran the watcher again, which started the
  hotspot. The watcher now stays and waits for the next start.

### Security

- With twinfi installed by `install.sh`, `sudo twinfi` no longer loads Python
  files from the current directory, where a planted one would have run as root.
  `cd / && sudo twinfi update` replaces the affected commands; packages and pip
  installs were not affected. `scripts/hardware_check.sh` had the same problem.

## [0.15.0] - 2026-12-21

### Added

- IPv6 for devices: `sudo twinfi config --set ipv6=yes` gives devices IPv6
  addresses in a private prefix that stays the same, shared with NAT66 like
  IPv4, when this computer's connection has IPv6 (hostapd and Wi-Fi Direct
  modes). Without it, or if it can't be set up, devices get IPv4 and
  `twinfi status` says why. `status --json` reports `hotspot.ipv6`. Devices
  reach IPv6-only sites over it; most prefer IPv4 for sites that have both,
  as they do with any private IPv6 address.
- A usage history: the watcher keeps what each device used, day by day, for
  90 days, across restarts and reboots (`/var/lib/twinfi/history.json`).
  `twinfi usage` shows today, the last 7 and the last 30 days per device;
  `--json` gives every day.
- A schedule: `sudo twinfi schedule 08:00-23:00` starts and stops the
  hotspot every day at those times (`--days weekdays`, `weekends`, or days
  such as `mon-fri`), with systemd timers. Setting one applies it at once;
  the timers catch up on a time missed while the computer was off, apply
  the window after a boot, and a failed start is tried again (also with
  systemd older than 244).
  `twinfi schedule` shows it (`--json` too), `sudo twinfi schedule off`
  removes it, and so does removing twinfi.
- Guest passes: `sudo twinfi clients guest phone 3h` lets a device join for
  three hours (also `90m`, `1h30m`, `2d`), then the watcher blocks it.
  `twinfi clients guest` lists the passes, and `guest phone off` calls one
  off. Saved in the profile as `guest_passes`; needs hostapd mode, like
  blocking.
- A data cap per device: `sudo twinfi clients cap phone 500MB` gives a
  device its own cap instead of `data_cap` (`off`: none for it), and
  `twinfi clients uncap phone` the profile's again. Saved in the profile as
  `client_caps`; the watcher follows changes while the hotspot runs.
- A daily data cap: `sudo twinfi config --set data_cap_period=daily` (or
  *Data cap lasts: Every day* in the app's Settings) counts each device's
  data from midnight, and lets slowed devices go at midnight, so the cap
  works for a hotspot that runs for days. `session`, the default, counts
  from the start as before. USED in `twinfi clients` and the totals in
  `twinfi status` and the app still count from the start.
- `twinfi clients` has a USED column: what each device used since the
  hotspot started, across reconnects.
- The app says when a device uses its data cap and is slowed, like it says
  when one joins: a toast, or a desktop notification that opens the
  *Devices* tab while the app is in the tray. The *Device news* switch in
  *Settings* turns both off.
- How much data the hotspot carried. `twinfi status` says how much all
  devices used since the start ("1.2 GB used since the start"), devices that
  left included when the watcher counted them, and so do the app's Hotspot
  tab and the tray icon's tooltip. `status --json` reports it as
  `data_used_bytes`.
- A data cap per device. With `sudo twinfi config --set data_cap=2GB` (or
  *Data cap per device* in the app's Settings), a device that has used that
  much since the hotspot started, counted across reconnects, is slowed to
  256 Kbps until the hotspot stops. The watcher counts, as for `idle_stop`.
  `twinfi clients` marks such devices `(data cap)`, the app says so in their
  row, and `status --json` gives each device's `used_bytes` and `capped`.
  A device that reconnected shows its total since the start in the app's
  *Devices* tab ("1.9 GB since start"). Where nothing watches a hotspot the
  app starts (no systemd), saving *Stop when unused* or a data cap in the app
  says that it won't apply, as the CLI does.
- Keep devices apart. The new `isolate` setting (`sudo twinfi config --set
  isolate=yes`, or *Keep devices apart* in the app's Settings) lets devices
  reach the internet but not each other, for guests. hostapd mode isolates
  them on the radio and in the firewall; NetworkManager does it from version
  1.28. Methods that can't (Wi-Fi Direct, older NetworkManager) are skipped,
  so a hotspot never starts unprotected. `status --json` reports
  `hotspot.isolated`.
- Name your devices. `sudo twinfi clients name MAC "Mia's phone"` (or
  *Name* in a device's menu in the app) gives a device a name that
  `twinfi clients`, the app's lists and its join notifications show instead
  of what the device calls itself, and that `disconnect`, `limit` and the
  rest accept. Names are kept for every profile; `--json` has them as
  `name` on each client and `config.device_names` in `status`.
- The app tells you when a device joins the hotspot: a message in the
  window, or a desktop notification while it's in the tray. Devices that
  were already connected, or rejoin within five minutes (after a restart,
  say), aren't announced. Clicking the notification opens the *Devices*
  tab. *Settings*, *Notifications* turns it off.
- The hotspot can stop itself when nobody uses it. With the new `idle_stop`
  setting (minutes, off by default), the watcher stops the hotspot once no
  device has been connected for that long, as `twinfi stop` would, so it
  doesn't restart after suspend. `sudo twinfi config --set idle_stop=30`;
  in the app, *Stop when unused* in *Settings*. A change applies to a
  running hotspot. `twinfi status` (`idle_stop_at` in `--json`) and the
  app's *Hotspot* tab say when it will stop. Without systemd only the service and `twinfi run` watch
  the hotspot; `config` and `start` say when nothing will stop it.
- Phones save data on a metered connection. The new `metered` setting
  (`auto`, `yes` or `no`) tells Android devices the hotspot is metered, so
  they hold back updates, backups and large downloads. `auto`, the default,
  does so when this computer's own connection is metered (tethered to a
  phone, a mobile modem), as NetworkManager judges it, in every method. If
  that changes while the hotspot runs (seen twice, a minute apart), the
  watcher restarts it, since devices learn it only when they join;
  `status --json` reports it as `hotspot.metered`. The app has it as
  *Metered connection* in *Settings*.
- Data used, signal and connection time for each device. `twinfi clients`
  and the app's *Devices* tab show what each device downloaded and uploaded
  during this connection, how strong its signal is and how long it has been
  connected; `--json` has them as `download_bytes`, `upload_bytes`,
  `signal_dbm` and `connected_seconds`.
- Blocked devices stay blocked. `twinfi clients disconnect --block` (and
  *Block* in the app) now saves the device in the profile's new
  `blocked_macs` setting, and `unblock` removes it, so a block holds after a
  stop, a restart, suspend or a reboot. Set the list directly with
  `sudo twinfi config --set blocked_macs="aa:bb:cc:dd:ee:ff"`. Like
  `allowed_macs`, it needs hostapd: with devices blocked, twinfi won't fall
  back to a method that would let them in. `twinfi clients unblock MAC` also
  works while the hotspot is off, and the app's *Devices* tab lists saved
  blocked devices, with *Unblock*, while the hotspot is off. Changing
  `blocked_macs` with `twinfi config` applies to a running hotspot at once.
- WPA3. In hostapd mode the hotspot is now a WPA2/WPA3 network
  (transition mode): devices that support WPA3 join with it, with protected
  management frames, and older ones keep using WPA2. If hostapd exits with
  WPA3 offered (some drivers and hostapd builds can't do it), twinfi starts
  it with WPA2 only and says so. The app's *Security* row says when the
  chosen method can only do WPA2. The new `security` setting (`auto`,
  `wpa2`) turns WPA3 off for devices that won't join a mixed network.
- Speed limits stay set. `twinfi clients limit` (and *Limit speed* in the
  app) now saves the limit in the profile's new `client_limits` setting, so
  it holds after a stop, a restart or a reboot, and `unlimit` removes it.
  Both take a MAC address while the hotspot is off, and
  `twinfi config --set client_limits="aa:bb:cc:dd:ee:ff=8000"` applies to a
  running hotspot at once. The app's *Devices* tab lists saved limits of
  devices that aren't connected, with *Remove limit*.
- The app's Settings tab can now set everything a profile holds: it adds
  *Security*, *Only these devices may join* (`allowed_macs`), *New Random
  Password* and deleting a profile (with a second click to confirm).
- In hostapd and Wi-Fi Direct mode, devices get this computer's DNS search
  domains over DHCP, so single-word names such as `intranet` resolve for
  them as they do here.
- With nftables, `twinfi start` and `twinfi status` warn when another
  table's input chain drops traffic by default, which keeps devices from
  getting an address or DNS.

### Changed

- The watcher's own loop is tested end to end against the simulated system,
  on a fake clock: an unused hotspot stops itself after `idle_stop`, and a
  connected device keeps it up until it leaves.
- The code is type-checked with mypy in strict mode, with no `Any` written
  anywhere: the CLI, the desktop app's GTK code (against the pygobject-stubs
  type stubs, which `make dev` installs), the tests and the scripts. The
  `--json` documents are typed in `twinfi_cli/schema.py`, which the CLI
  builds them from and the app reads them as, and the tests check every
  command's `--json` output against its type.
- A state file (`/run/twinfi/state.json`) with a value of the wrong type is
  treated as unreadable, like a corrupt one, instead of being used.
- The app checks each document it reads from the CLI (`status`, `detect`,
  `config --json`) against its type and treats one that doesn't match as a
  failed read, instead of failing later on a missing or mistyped value. Keys
  a newer CLI adds are allowed.
- The command-line options are a typed `Args` class, checked against the
  parser by the tests, so a misspelled option fails the type check instead
  of a run.
- The code is organised so each fact lives in one place: commands are
  declared once in `cmd/registry.py` (help, arguments, handler, required tools); the
  method, band, width and security values once in `config/validate.py`, the
  CLI's choices and the app's lists following them (a test ties the methods
  to the hotspot strategies); the Wi-Fi share text and QR code in
  `twinfi_cli/share.py` for both the CLI and the app, whose two copies had
  drifted. The hotspot service is split into lifecycle, starting, live
  changes and overview modules behind the same interface, and long
  functions into small steps; ruff now rejects functions over complexity
  10. No behaviour changes: help text and completion scripts are
  identical.
- Secrets leave through one door. Every password, QR code and
  `--show-password` document twinfi shows goes through one function in
  `core/output.py`, which never logs, and `config --json` without
  `--show-password` is built without reading the password at all. A test
  lists the modules allowed to read a password, so a new one is a
  deliberate change.
- The layers are checked, not just documented: a test fails when an import
  points up the layers or the app imports CLI code that does I/O. The
  command table moved to `cmd/registry.py`, the four hotspot methods to a
  module each in `net/strategies/`, and the tray to one module per D-Bus
  protocol in `twinfi_gui/tray/`, its menu now unit-tested. ruff also
  requires a reason on catch-all `except Exception` and rejects `global`.
- pyright now checks the CLI, the app and the scripts next to mypy. It
  catches what mypy can't, such as reading a key a document's type marks
  optional.
- jeepney and qrcode, which ship no type information, are checked against
  small stubs in `typings/`, and most modules may not use `Any` even where a
  library returns it (mypy's `disallow_any_expr`).

### Fixed

- A start that was killed after it added its NAT rules, but before it saved
  the hotspot's state, left them behind: the next start added a second copy,
  and its stop removed only one, also leaving IPv4 forwarding on. twinfi now
  writes down what it changes before changing it, and the next start or
  stop removes it.
- Changing `idle_stop`, `data_cap` or `data_cap_period` while the hotspot
  runs no longer says to restart it (in the app too): the watcher follows
  them as they change, and a restart would reset every device's count.
- A new hotspot could inherit an earlier one's data count and idle time.
  When no hotspot is recorded, `start` now clears what an earlier one left in
  `/run/twinfi` (a watcher could write there just after a stop), so no device
  starts out slowed by an old count.
- After the watcher restarted the hotspot (a channel change, a resume),
  `twinfi status` and the app stopped showing when an idle hotspot would
  stop. The watcher now records it again, from when the hotspot went idle.
- `twinfi stop` failed, leaving the hotspot recorded as running, when the
  saved state's firewall record was damaged or named an unknown backend.
  It now warns that NAT rules may remain and finishes the stop.
- Every command run as root loaded the update and boot-service code to
  check for an old apsta install; it now loads it only when there is one
  (a root `twinfi status` is about 12 % faster).
- The app's *Copy* buttons (the network name on the *Hotspot* tab, and the
  name and password in the *Share* dialog) copied nothing: they called a
  clipboard function PyGObject doesn't have.
- `twinfi qr` and the app's *Share* dialog showed the saved name and
  password even when they had changed since the hotspot started, so phones
  couldn't join with them. They now show the running network's, and say
  when the saved settings apply only after a restart.
- With `twinfi.service` (or the OpenRC service) watching, `twinfi stop` and
  the app's *Stop* could be undone: if the watcher looked while the stop was
  taking the hotspot down, or while it waited for the WiFi before a
  restart, it started the hotspot again. A stop now holds off the
  watcher's restarts until the next start.
- `twinfi uninstall` could have the hotspot restarted by `twinfi.service`'s
  watcher while it removed twinfi.
- The app said only "Settings saved." (or "Using profile …") while the
  hotspot ran, though the changes apply at the next start; it now says so.
  The CLI's restart hint now appears only when a setting's value changed,
  not whenever one is named.
- A failed first start of the service (no WiFi at boot) kept retrying
  after `twinfi stop`; the retries now end there too.
- Arch with `nftables.service`: the default `/etc/nftables.conf` drops
  forwarded and incoming traffic, so clients got no address or internet,
  and because twinfi used iptables (iptables-nft) it didn't say why. The
  warning about another table's drop policy now appears with iptables too.
- The watcher `twinfi start` launches could exit on an unexpected error
  (a full disk, a bug) while restarting the hotspot, leaving it down for
  good. It now logs the error and tries again, and systemd runs a watcher
  that crashed again (up to 5 times in 10 minutes).
- After `twinfi profile use`, an automatic restart (the WiFi changed
  channel, resume, a driver reset) brought the hotspot back with the newly
  chosen profile's name and password, so every connected device dropped off.
  Automatic restarts now keep the running hotspot's profile; the active
  profile applies at the next `twinfi start`.
- After `twinfi profile use` switched profiles while a hotspot ran,
  changing `blocked_macs` or `client_limits` changed the running hotspot,
  which belongs to the other profile. The change now waits for that
  profile to start, and blocks and limits set with `twinfi clients` are
  saved in the running hotspot's own profile. The running hotspot's profile
  can no longer be deleted (in the app it isn't offered) until it stops.
- A device blocked while the hotspot runs is now also written to hostapd's
  deny file, so the block holds when hostapd itself restarts.
- `twinfi clients unblock MAC` failed while a NetworkManager or Wi-Fi
  Direct hotspot ran; it now removes the saved block.
- A hotspot on the WiFi interface itself (`nmcli-single`) left its speed
  limit filters on that interface after `twinfi stop`.
- `twinfi start --wait-sta` held twinfi's lock while it waited, so
  `twinfi status`, `stop` and the app had to wait too.
- `twinfi scan-usb` didn't list adapters still in their driver-CD (USB
  storage) mode; it now names them and says to install `usb_modeswitch`.
- The app no longer stays busy (every button greyed out) when a background
  task fails unexpectedly, and checks the status less often while it is
  hidden in the tray.
- Blocked devices could join again when twinfi restarted the hotspot by
  itself (the WiFi changed channel, the hotspot went down after resume or a
  driver reset). Speed limits now also stay in force across those restarts.
- A start that fails after the DHCP server was up no longer leaves its
  lease file behind.
- After suspend, a hotspot started with `--method`, `--allow-disconnect` or
  `--interface` came back without them, and with `--allow-disconnect` could
  fail to come back at all: the sleep hook stopped it, together with the
  watcher that remembered those options, and started it again with plain
  `twinfi start`. When that watcher runs, the hook now leaves the restart to
  it, as it already did for `twinfi.service`. Without systemd, where there is
  no such watcher, the hook now saves those options before sleep and starts
  the hotspot with them after resume.
- Choosing the least crowded channel: networks on overlapping 2.4 GHz
  channels (e.g. 3 or 9) now count against 1, 6 and 11 instead of being
  ignored, and 6 GHz networks no longer count as neighbours on the 2.4 or
  5 GHz channel with the same number.
- nftables: starting after a crash replaces the `twinfi` table left behind
  instead of adding a second copy of its rules.
- `twinfi config --set channel=…` rejects non-ASCII digits (such as `²`)
  with a clear message instead of crashing, and accepts surrounding spaces.
- `twinfi detect` no longer says "ready" when the WiFi is connected on
  6 GHz, or on a radar (DFS) channel the driver doesn't flag, on cards whose
  hotspot must share the WiFi's channel: `twinfi start` refuses those, and
  detect now makes the same check.
- *Hotspot on 5 GHz* in `twinfi detect` and the app counted 6 GHz channels,
  where twinfi can't host.
- `twinfi scan-usb` no longer lists wireless mouse and keyboard receivers or
  Bluetooth dongles as Wi-Fi adapters.
- *Start at login* in the app wrote a launcher that didn't start when the
  app's path has spaces or a `%`.
- The watcher (`twinfi run`, the service) no longer exits when it can't stop
  a failing hotspot because another twinfi action holds the lock; it tries
  again at the next check.
- The `get.sh` tests pass when run as root.

## [0.14.0] - 2026-12-08

### Added

- Faster hotspots: twinfi can now use 80 MHz channels (40 MHz where 80
  doesn't fit) on 5 GHz, the short guard interval, and Wi-Fi 6 when the card
  supports them for a hotspot. Before, every hotspot ran on a 20 MHz channel.
  On an Intel laptop, downloads to a phone went from 86 to 414 Mbit/s. The
  wide channels need 5 GHz (see the `band` setting below). They're on by
  default for Wi-Fi Direct on Intel cards, where this has been tested. On other
  setups, turn them on with
  `sudo twinfi config --set width=wide`, and please report how it goes. If the
  driver or hostapd refuses, twinfi steps down, in the end to the settings it
  used before. 2.4 GHz stays at 20 MHz, because wider channels there collide
  with the neighbours. Wi-Fi Direct over D-Bus (Fedora, openSUSE, Alpine,
  Void) also stays at 20 MHz: wpa_supplicant has no option for it there.
- `band=auto` (*Automatic* in the app), the default for new installs: 5 GHz
  when the hotspot has a channel of its own and the card may host there, else
  2.4 GHz. If the hotspot doesn't start on 5 GHz, twinfi tries 2.4 GHz.
  Existing profiles keep their band; to switch, run
  `sudo twinfi config --set band=auto`. Devices without 5 GHz need `band=bg`.
- The `width` setting (*Speed* in the app): `auto`, `wide` (the fastest the
  card can do) or `20` (the settings used before, the most compatible).
- If the hotspot or your WiFi drops within two minutes of a start with faster
  settings, the watcher restarts the hotspot with the compatible ones. This
  needs systemd or the boot service (`twinfi enable`).
- `twinfi status` says how wide the hotspot's channel is, and in hostapd mode
  whether it uses Wi-Fi 6. `status --json` has `hotspot.width`, and
  `detect --json` has `capability.bands`.

## [0.13.4] - 2026-11-08

### Fixed

- The tray icon shows in Quickshell-based shells (Noctalia, Caelestia,
  DankMaterialShell, end-4 and others). They showed a magenta-and-black
  "missing icon" picture instead: twinfi told the tray to look for its icons
  in a folder that Quickshell reads differently. twinfi now sends the icon by
  name only when it's installed in the system icon theme, as the packages do,
  and otherwise sends the picture itself, which every tray can draw.

## [0.13.3] - 2026-11-08

### Added

- *Hide tray icon while the hotspot is off* in Settings → Startup. KDE
  Plasma then moves the icon into its hidden icons until the hotspot starts.
  It's off by default, because waybar and some other bars hide such icons
  completely.

### Fixed

- The tray icon no longer looks like the network applet's Wi-Fi icon. It
  showed the theme's Wi-Fi icons, so with Wi-Fi off it looked like a
  full-signal connection. It now shows twinfi's own icon: faded and struck
  through while the hotspot is off, and with a "!" when twinfi can't report
  its status.
- The tray icon follows the panel's text colour on KDE Plasma. On a dark
  panel it was drawn dark grey and was hard to see.

### Changed

- The desktop app no longer needs Pillow. The share dialog draws its QR code
  directly from python-qrcode, so the packages, `get.sh` and the `gui` extra
  drop `python3-pil` / `python-pillow`. This also ends the Pillow security
  advisories against the locked development dependencies: no fixed Pillow
  supports Python 3.10, which twinfi still runs on (Ubuntu 22.04).

## [0.13.2] - 2026-10-14

### Fixed

- zsh completion for `twinfi` works after upgrading from apsta. The Arch and
  Debian packages now also ship `_apsta`, which completes the `apsta` command
  and makes zsh rebuild its stale completion cache. Before, swapping `_apsta`
  for `_twinfi` kept zsh's file count the same, so it never noticed. On 0.13.0
  or 0.13.1, `rm ~/.zcompdump*` and opening a new shell fixes it right away.

## [0.13.1] - 2026-10-14

### Security

- `twinfi qr` no longer writes the hotspot password to `/var/log/twinfi.log`.
  Without python-qrcode installed it printed the QR text, which contains the
  password, and also logged it. The log is readable only by root. If you ran
  `twinfi qr` that way, delete the `QR payload` lines from the log, or change
  the password with `sudo twinfi config --generate-password`.
- `twinfi update` on Python older than 3.10.12 now refuses a source archive
  containing links or paths outside the folder it unpacks into.

## [0.13.0] - 2026-10-13

### Changed

- **apsta is now called twinfi.** The command, the desktop app, the
  packages and the settings directory (`/etc/twinfi`) use the new name, and
  environment variables start with `TWINFI_`. The `apsta` command still works
  for now: it runs twinfi and prints a reminder.
- The first `sudo twinfi` command after the update moves `/etc/apsta` to
  `/etc/twinfi`, replaces a boot service set up by `apsta enable` (systemd
  units are enabled under the new name; OpenRC and runit ask you to run
  `sudo twinfi enable`) and renames an `[apsta]` section in `pacman.conf`.
- Moving over, by install route:
  - Ubuntu PPA: `sudo apt upgrade`. The `apsta` package becomes a
    transitional package that installs twinfi; remove it whenever you like.
  - Arch pacman repository: `sudo pacman -Syu` replaces apsta with twinfi.
  - Release `.deb`: `sudo apsta update` installs twinfi.
  - pipx: `sudo pipx uninstall --global apsta && sudo pipx install --global twinfi`.
  - pip: `pip install --upgrade apsta` installs twinfi (the last `apsta`
    release on PyPI depends on it); use the `twinfi` command afterwards.
  - `install.sh` or anything else: run `get.sh` again, which removes the
    apsta install it replaces.
- A hotspot started by apsta can't be stopped by twinfi; stop it before
  updating, or restart the computer.

### Fixed

- The boot service failed at every start until settings had been saved once:
  its sandbox made `/etc` read-only and skipped the settings directory when it
  didn't exist yet. systemd now creates `/etc/twinfi` for it.

## [0.12.0] - 2026-10-10

### Added

- One-command install for any distribution:
  `curl -fsSL https://raw.githubusercontent.com/krotrn/apsta/main/get.sh | sh`.
  It uses the pacman repository, the PPA or the release `.deb` where they
  exist and otherwise installs from source with the distribution's
  dependencies, adding hostapd, dnsmasq and (in a graphical session) the
  desktop app's libraries.
- The Arch and Debian/Ubuntu packages install bash, zsh and fish completions,
  so `apsta <Tab>` works right after installing.
- `sudo apsta update` (or `upgrade`) installs the latest release and
  `sudo apsta uninstall` removes apsta completely: its boot service, package,
  pacman repository or PPA, settings and log (`--keep-config` keeps the
  settings). Both go through whatever installed apsta: the pacman repository,
  the PPA, the release `.deb` (checked against `SHA256SUMS`) or `install.sh`.
- Shell completion suggests your profile names for `apsta profile show`, `use`
  and `delete`, and for `apsta profile create --from`.

## [0.11.1] - 2026-10-10

### Changed

- When another nftables chain drops forwarded traffic, the warning that clients
  may get no internet is now one of the hotspot's notes, so `apsta status`
  (and `status --json`, and so the desktop app) shows it for as long as the
  hotspot runs, not only `apsta start`.
- `apsta recommend` checks the same card as `apsta detect` (the one connected
  to WiFi first), instead of possibly a different one.
- `apsta config --set active_profile=` (empty) says a profile name is needed.

## [0.11.0] - 2026-10-06

### Added

- System tray icon for the desktop app (StatusNotifierItem, so it works on KDE
  Plasma, Xfce, Cinnamon, MATE, Budgie, LXQt, waybar and other Wayland bars,
  and GNOME with the AppIndicator extension). It shows the hotspot's state and
  device count; its menu starts/stops and shares the hotspot, switches profile
  and band, turns *Start automatically* on or off, and opens the device list or
  Settings. With a tray, closing the window keeps the app running there.
- *Show in the tray at login* (Settings), or `apsta-gtk --background`, starts
  the app straight into the tray.

### Fixed

- Turning off *Start automatically* (`apsta disable`) no longer stops a
  hotspot the service had started. On systemd the watcher `apsta start` uses
  takes over; on OpenRC and runit the hotspot keeps running unwatched until
  you stop it.

## [0.10.0] - 2026-10-06

### Added

- AppStream metainfo (`com.github.apsta.Gtk.metainfo.xml`), installed by the
  .deb, the Arch package, `install.sh` and the wheel, so software centers such
  as GNOME Software and KDE Discover list the app.
- Documentation website at [krotrn.github.io/apsta](https://krotrn.github.io/apsta/).

### Changed

- README: a one-line definition, a comparison with other hotspot tools, a
  supported-hardware table and an FAQ; it now renders correctly on PyPI.

## [0.9.0] - 2026-10-05

### Added

- Wi-Fi Direct fallback (method `p2p`), as Windows' Mobile Hotspot does: when
  your WiFi is on a channel the card can't host on (radar/DFS channels 52–144,
  such as campus networks, 5 GHz channels the firmware marks "no IR", or
  6 GHz), cards that can run a Wi-Fi Direct group on a second channel (most
  Intel cards) now give the hotspot a channel of its own instead of refusing.
  Same name, password, DHCP and NAT as hostapd mode; the radio switches
  between the two channels, so they share its speed. apsta asks
  NetworkManager's wpa_supplicant for the group through its control socket
  (Arch, Debian, Ubuntu) or over D-Bus with the Python library jeepney
  (Fedora, openSUSE, Alpine, Void); the password is never on a command line.
  `apsta detect` and the GUI show whether it's available and what's missing.
  See [docs/wifi-direct.md](docs/wifi-direct.md).
- `method` setting: choose how the hotspot runs (`auto`, `hostapd`, `nmcli`,
  `p2p`, `nmcli-single`) for `start`, the app, autostart and the watcher, not
  only per run with `--method`. With a method that has its own channel
  (`p2p`), your `band` and `channel` settings are always followed.
- Notes that explain every choice: which method and why the others were
  skipped, which channel and why, and any setting that couldn't be followed
  (for example *"Your band setting is 5 GHz, but the hotspot is on 2.4 GHz
  because it shares your WiFi's channel"*). Shown by `apsta start` and
  `apsta status`, in `status --json` (`hotspot.notes`), in the app's new *Why
  it runs this way* section, and written to `/var/log/apsta.log`.
- App: *Method* and *Channel* choices in Settings.
- Optional dependency `jeepney` (`pip install "apsta[p2p]"`; recommended by
  the .deb, optional on Arch).

### Changed

- `channel` is now followed whenever the hotspot has a channel of its own.
  Before, a scan for the least crowded channel overrode it. The new default
  `channel=auto` keeps that scan; profiles from earlier versions that still
  have the old default (`6`) become `auto`.
- On 5 GHz, the least crowded channel is chosen from 149–165 as well as
  36–48, and only among channels the card may start a network on (Intel
  cards often block 36–48).

## [0.8.0] - 2026-10-05

### Added

- `hidden` setting: don't broadcast the network name (hostapd and
  NetworkManager). The QR code carries the hidden flag so phones still join.
- `allowed_macs` setting: only the listed devices may join, even with the
  password (hostapd mode). NetworkManager can't enforce it, so apsta refuses
  those methods instead of starting an open hotspot. Blocking an allowlisted
  client still works.
- `apsta qr`: a QR code in the terminal for joining with a phone camera.
- GUI: "Hide network name" switch in Settings.

### Fixed

- A hotspot started with `apsta start` or the GUI no longer cuts off your
  internet when the WiFi network changes channel (for example a phone hotspot
  switching to 5 GHz). `start` now runs the watcher in the background
  (`apsta-watch.service`, systemd only): it stops the hotspot so the WiFi can
  reconnect, and brings it back once the network is on a channel the card can
  host on. Before, the laptop stayed disconnected until `apsta stop`.
- The watcher no longer holds the command lock while waiting for WiFi to
  reconnect, so `apsta stop` and the GUI aren't blocked meanwhile.
- The service's and the watcher's messages reach the journal as they happen,
  not in blocks when Python's output buffer fills.
- `--allow-disconnect` hotspots are no longer restarted every 20 s by the
  service because the WiFi they dropped on purpose was "lost".

### Documentation

- `docs/5ghz-wifi.md`: on Intel cards the firmware's "no IR" rules can be
  stricter than the law; how to check, and the driver patch (maintained by
  linux-wifi-hotspot) that hands the decision back to the kernel, with its
  costs.
- `docs/5ghz-wifi.md`: what happens when the network switches band while the
  hotspot is running (phone hotspots do this by themselves), and how the
  service recovers.
- Mermaid diagrams in the README (method selection), `docs/ARCHITECTURE.md`
  (layers, start and rollback, the watcher, the GUI's data flow),
  `docs/5ghz-wifi.md` and `CONTRIBUTING.md` (release pipeline).

## [0.7.1] - 2026-10-04

### Fixed

- Hosting on a channel the WiFi card isn't allowed to start a network on.
  Intel cards mark 5 GHz channels 36–144 "no IR"; when the card has to share
  the WiFi connection's channel and that channel is one of them, `start` used
  to try hostapd and NetworkManager and fail with driver errors. apsta now
  reads which channels allow an AP, refuses up front with the fix (switch the
  network to 2.4 GHz), and `--allow-disconnect` hosts on an allowed channel
  instead. When free to choose, it only picks allowed channels (e.g. 5 GHz
  149–165) and falls back to 2.4 GHz.
- `detect` warns about this before you start, and shows "Hotspot on 5 GHz";
  the desktop app's hardware report too. `detect --json` adds
  `capability.ap_frequencies` and `verdict.warnings`.
- NetworkManager fallback: wait until NetworkManager has adopted the new
  interface instead of failing with "No suitable device found".

### Documentation

- `docs/5ghz-wifi.md`: why the hotspot can't start while your WiFi is on some
  5 GHz channels, how to check, and the fixes. Linked from the error, from
  `apsta detect` and from the README.

## [0.7.0] - 2026-10-04

Rewrite of the internals around a layered architecture
(see `docs/ARCHITECTURE.md`), fixing a series of correctness, reliability and
security problems.

### Upgrade notes

- **Stop a running hotspot before upgrading from 0.6** (`sudo apsta stop`).
  Runtime state moved from `/etc/apsta/config.json` to `/run/apsta`. The .deb
  and Arch packages do this for you.
- `--force` is now an alias of `--allow-disconnect`. It no longer skips the
  hostapd method; it only *allows* falling back to a mode that drops WiFi.
- `status --disconnect/--limit-client/--use-profile` still work but are
  deprecated. Use `apsta clients …` and `apsta profile use`.
- `detect --json`: `supports_ap_sta_concurrent`/`supports_ap_sta_split` are
  replaced by `ap_sta` and `same_channel_required`.
- Python ≥ 3.10 is required (3.9 reached end of life in October 2025).

### Fixed

- AP+STA detection now applies per-group limits. Cards whose AP and managed
  types share a group limited to one interface are no longer reported as
  concurrent, and multi-channel cards are no longer reported as unsupported.
- hostapd config sets the regulatory `country_code` (5 GHz no longer fails on
  the world domain) and enables 802.11n/ac + WMM (no more 54 Mbps cap).
- 6 GHz WiFi connections are detected; iw ≥ 6 frequency output (`5180.0`) is parsed.
- Start is all-or-nothing: partial failures roll back, and dnsmasq, IP and
  NAT failures are errors, not warnings.
- Starting twice no longer orphans hostapd/dnsmasq; stale state after a crash
  is cleaned up automatically.
- Hotspot subnet is chosen to avoid existing networks. DNS uses the system
  resolver instead of hard-coded 8.8.8.8.
- NAT works with firewalld, nftables, ufw and docker, and through any uplink
  (ethernet, VPN), not only the WiFi interface. `ip_forward` is restored on stop.
- Client list shows associated stations instead of stale DHCP leases.
  Disconnect works (hostapd control socket); clients can be blocked.
- Per-client bandwidth limits no longer overwrite each other. Limits can be removed.
- The resume hook waits for WiFi to reassociate before choosing a channel.
- config.json is written atomically. A corrupt file is backed up instead of
  silently replaced by defaults.
- GUI no longer overwrites fields while you type.
- Found on real hardware (Intel AX201, NetworkManager 1.58):
  - NetworkManager adopted the new AP interface and its wpa_supplicant blocked
    hostapd ("Match already configured"). apsta now marks the interface
    unmanaged through a runtime NetworkManager config before creating it.
  - A hotspot was reported live although hostapd had failed: a `__ap`
    interface reports type AP immediately. apsta now waits for hostapd's
    `state=ENABLED`, and status checks look for an actual broadcasting SSID.
  - Failing hostapd/dnsmasq units restarted forever; now at most 5 times a minute.
  - The regulatory country now comes from the card's self-managed domain (e.g.
    `IN`) when the global one is the world domain `00`.
  - The P2P-device entry in `iw dev` no longer corrupts the interface list.
- Added `scripts/hardware_check.sh` for real-hardware testing.
- `--json` output is clean JSON: progress messages go to stderr (`start --json`
  mixed them into stdout).
- `status --limit-kbps` without `--limit-client` is a usage error instead of a crash.

### Security

- No shared default password: a random one is generated on first start.
- Passwords are no longer printed to the journal or passed on command lines
  (nmcli, pkexec).
- GUI uses `pkexec apsta` with a dedicated polkit action instead of `pkexec sh -c`.
- Runtime files moved from `/tmp` to `/run/apsta`; no `shell=True` anywhere.

### Added

- `apsta run`: foreground supervisor used by the service. It restarts the
  hotspot after resume or a driver reset and follows WiFi channel changes.
- hostapd/dnsmasq run as supervised transient systemd units, with logs in the journal.
- `apsta clients` (list/disconnect/`--block`/unblock/limit/unlimit).
- `apsta start --method`, `--wait-sta`, `--ssid`, `--password-stdin`, `--interface`.
- `apsta config --password-stdin`, `--generate-password`, `--show-password`, repeatable `--set`.
- `apsta status --check` (exit code only).
- `apsta enable` supports OpenRC and runit.
- Shell completions generated from the CLI definition.
- Unit and integration test suites (no root or hardware needed), tests for
  the sleep hook, coverage gate in CI (≥ 94 %).

### GUI

- Redesigned: Hotspot / Devices / Settings tabs. A status hero with one
  start/stop button, a device list with per-device speed limit, disconnect and
  block, a Share dialog (QR code + password, fetched with authentication),
  network settings with band and interface pickers, profiles, a start-at-boot
  toggle, a hardware report, toasts, keyboard shortcuts and an About window.
- Uses the newest libadwaita widgets when present (ToolbarView, adaptive
  tabs with a bottom bar on narrow windows, SwitchRow, ButtonRow, Adw.Dialog
  sheets, AboutDialog, Adw.Spinner) and falls back on older versions.
- Runs on libadwaita ≥ 1.1 / GTK ≥ 4.6. It previously crashed on Ubuntu/Pop!_OS
  22.04, Linux Mint 21 and Debian 12 (`Adw.ToolbarView`, `Adw.Banner`,
  `Adw.EntryRow`). Newer widgets go through `apsta_gui/compat.py`.
- CI builds every view on Ubuntu 22.04, Debian 12, Ubuntu 24.04, Fedora and
  Arch (`scripts/gui_smoke.py`) and uploads screenshots.
- User-supplied text (SSIDs, hostnames) is escaped before display; it was
  previously interpreted as Pango markup.
- pkexec failures are explained (cancelled, not authorized, no polkit agent).
  Shows a helpful window instead of exiting when the CLI isn't installed.
- Works around libadwaita 1.5 (Ubuntu 24.04) collapsing page width when the
  session sets no font DPI. Replaces the deprecated `Gdk.Texture.new_for_pixbuf`.
- Own app icon; the desktop file's `StartupWMClass` now matches the app ID, so
  docks group the window with its launcher.

### Documentation

- `docs/ARCHITECTURE.md`: layers, design decisions, the GUI's structure and
  compatibility strategy, testing.
- `docs/json-output.md`: the `--json` output of every command and exit codes,
  now a documented, stable interface. `detect --json` and `status --json`
  share one interface shape (`type`, not `iftype`).
- `CONTRIBUTING.md` (development, GUI rules, releasing), `SECURITY.md`,
  issue and pull request templates.

### Removed

- `setup.py` (pyproject.toml only), `gtk-ui/` launcher scripts (entry points
  and `install.sh` replace them).

## [0.6.2] and earlier

See the git history.
