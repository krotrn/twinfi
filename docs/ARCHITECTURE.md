# Architecture

This document describes how twinfi is put together and why. Read it before a
non-trivial change.

## Layers

```mermaid
flowchart TD
    CLI["<b>twinfi_cli/cli.py</b><br/>argparse, dispatch, errors → exit codes"]
    GUI["<b>twinfi_gui</b> (GTK 4 / libadwaita)<br/>a client of the CLI:<br/>--json reads, pkexec writes"]
    PANEL["<b>panel/</b> (GNOME Shell, Plasma 6)<br/>a client of the CLI too"]
    CMD["<b>cmd/*</b> · present<br/>registry.py: COMMANDS<br/>thin handlers: print results"]
    SVC["<b>services/</b> · use cases<br/>hotspot.py: the public interface of<br/>lifecycle (up? stop), starting (strategy selection),<br/>live (blocks, limits), overview (status)<br/>detect.py: what the card can do, which methods are ready<br/>watch.py: twinfi run keeps the hotspot healthy<br/>guard.py: runs it behind twinfi start<br/>slow.py: what makes the hotspot slow (twinfi why-slow)<br/>phone.py: control from a phone<br/>report.py: a problem report, redact.py: with no one in it<br/>vpnfiles.py: VPNs added from a file<br/>schedule.py: timers that start and stop it daily<br/>(the watcher also keeps net/usage.py's day-by-day history)<br/>installation.py: how twinfi was installed, for update / uninstall"]
    CFG["<b>config/</b><br/>model, store, validate<br/>state.py"]
    NET["<b>net/</b><br/>strategies/ (one module per method), transaction<br/>hostapd, dnsmasq, nm<br/>firewall, supervisor<br/>iface, subnet, channels, clients<br/>wpa (wpa_supplicant: socket or D-Bus)"]
    HW["<b>hw/</b><br/>combinations, capability<br/>interfaces, usb"]
    CORE["<b>core/</b><br/>shell (argv only), paths, fsutil (atomic)<br/>selinux (labels), lock, output, log, errors"]

    CLI --> CMD
    GUI & PANEL -. "runs twinfi" .-> CMD
    CMD --> SVC
    SVC --> CFG & NET & HW
    CFG & NET & HW --> CORE
```

Dependencies only point downwards, and `tests/unit/test_architecture.py`
checks it: `core`, `schema`, `share` and `units` import nothing above them; `config`,
`hw` and `state` only those; `net` adds `config`, `hw` and `state`;
`services` adds `net`; `cmd` adds `services`; `cli` is the entry point. The
app may import only `schema`, `share`, `units`, `config.validate`, `config.window` and `config.sites`, which do no
I/O; everything else it gets by running twinfi. When that test fails, move
the code to the layer it belongs in rather than widening the rules.
Decisions live in `services`; a `cmd` handler only presents results. It may
still call `config` (settings are edited through `config.model`, which
validates) and `hw` read-only helpers for display directly.

`hw`, `net` and `config` never decide what the user sees:

- **Failures** raise `TwinfiError` subclasses that carry `hints`; `cli.py`
  renders them and maps them to exit codes.
- **Problems worked around** (a MAC that couldn't be set, a cleanup step that
  failed, a corrupt config file) go to `logging.getLogger(__name__).warning`.
  `cli.py` installs the handler (`output.show_library_messages()`) that shows
  them as warnings and mirrors them to the log.
- **Caveats about the running hotspot** become its `notes` (below), so
  `status` and the GUI show them for as long as it runs.

## Key decisions

### Hardware capability comes from interface combinations

`hw/combinations.py` parses `iw phy <phy> info` into `Combination(groups,
total, channels)` and asks one question: can one `AP` and one `managed`
interface exist at the same time? That means placing each requested
interface into a group with spare capacity, within `total`. `#channels <= 1`
means the AP must share the STA's channel. Earlier versions guessed from
whether AP and managed appeared in the same `#{}` group, which was wrong in
both directions. Real driver outputs live in `tests/fixtures/iw/`.

### Strategies + transactions

The `net/strategies/` package holds four implementations of one interface
(`unavailable`, `start(ctx, tx)`, `stop(state)`, in `base.py`), one module
each: `hostapd` (`hostapd_ap.py`), `nmcli` (virtual interface) and
`nmcli-single` (`nm_hotspot.py`), and `p2p` (`p2p_group.py`, a Wi-Fi Direct
group owner through wpa_supplicant, `net/wpa.py`: its control socket, or
D-Bus where there is no socket; see [wifi-direct.md](wifi-direct.md)).
`sharing.py` gives the hostapd and p2p hotspots addresses, DHCP/DNS and NAT.
The package's `__init__` is the registry and the only interface the rest of
twinfi uses. `services/starting.start` tries them
in order. Each `start` registers an undo step with the `Transaction` after
every side effect, so a failure part-way rolls back to a clean system before
the next strategy is tried.

```mermaid
flowchart TD
    S(["twinfi start"]) --> P["Plan: capability, WiFi channel,<br/>allowed channels, subnet"]
    P -- "WiFi's channel can't host, and no<br/>Wi-Fi Direct or --allow-disconnect" --> E(["HardwareError with hints"])
    P --> N{"Next strategy:<br/>hostapd → nmcli → p2p → nmcli-single"}
    N -- "unavailable" --> N
    N --> T["start(ctx, tx): each side effect<br/>registers its undo step"]
    T -- "all steps OK, hotspot live" --> W["Write /run/twinfi/state.json"] --> D(["Running"])
    T -- "a step fails" --> R["tx.rollback(): undo in reverse order"] --> N
    N -- "none left" --> F(["Error listing what each strategy hit"])
```

`nmcli-single` drops the WiFi connection, so while connected it is only tried
with `--allow-disconnect`.

`nmcli` steps aside on a card that has one station at a time
(`HardwareCapability.two_stations`): NetworkManager resets each interface it
adopts to a station, which then can't come up next to the WiFi connection's.

When the WiFi's channel can't host (DFS, no IR, 6 GHz), the plan picks a
channel of the hotspot's own and marks `sta_channel_usable=False`: `hostapd`
and `nmcli` step aside, leaving `p2p` (cards whose combinations allow a
`P2P-GO` beside `managed` with `#channels >= 2`) and `nmcli-single`. If
neither works, the original channel explanation is raised with their reasons
appended. A `p2p` hotspot records `same_channel_required=False`, so the
watcher doesn't chase the WiFi's channel.

### Channel width and Wi-Fi 6

`hw/bands.py` reads what each band offers in AP mode, and `net/radio.py` turns
that into a short list of `RadioMode`s, best first: Wi-Fi 6 on the widest
channel, the same without Wi-Fi 6, then plain 20 MHz. A 40 or 80 MHz channel
is used only if the card may start a network on every part of it. Drivers
don't always accept what they advertise, so the strategies try the modes in
order (`radio.first_working`) inside their transaction. hostapd and
wpa_supplicant may swap the halves of a wide channel to match a neighbour. If
the hotspot has to stay on the WiFi's channel, that attempt is refused;
otherwise the state records the channel it ended up on.

With `width=auto` only the (method, driver) pairs in `radio.PROVEN` get more
than plain 20 MHz; add a pair once it has passed `scripts/hardware_check.sh`.
No fast attempt begins later than `FAST_ATTEMPTS_SECONDS` into a start, so
the remaining methods get their turn. When a fast hotspot or the WiFi drops
within `watch.TRIAL_SECONDS`, the watcher restarts with `basic_radio=True`.

### Settings, decisions and notes

Whatever twinfi decides on its own, the user can set instead, and whatever it
can't follow, it explains:

- **Method**: `--method` for one run, else the profile's `method` setting,
  else `auto` (`hotspot.resolve_method`). The watcher is launched without
  `--method` unless one was given, so it reads the same setting.
- **Channel**: `net/channels.plan()` returns a `ChannelPlan` with the channel,
  the reason in words ("the least crowded nearby", "your channel setting")
  and `notes` for anything asked for but not granted (a channel on the wrong
  band, or one the card may not start a network on).
- **Band**: `auto` is resolved by `channels.pick_band()`: the band of a fixed
  channel, else 5 GHz if the card is known to host on a channel without radar
  checks, else 2.4 GHz. If every method fails on a 5 GHz channel twinfi picked
  itself, `hotspot.start()` tries once more on 2.4 GHz. Profiles that already
  store `bg` or `a` keep it.
- `hotspot.build_context()` adds notes the planner can't know: the band
  setting differs from a channel the hotspot must share with the WiFi, or the
  WiFi's channel can't host at all. Methods with a channel of their own
  (`p2p`, `nmcli-single`) follow `band` and `channel` instead of sharing.
- `hotspot.start()` puts a note about the method first (chosen in the
  settings, or which methods were skipped and why), and a strategy may add
  its own (`p2p`: the radio's speed is shared; hostapd and p2p: the
  firewall's caveats).

The notes are stored in `HotspotState.notes`, printed by `twinfi start` and
`twinfi status`, exposed as `hotspot.notes` in `status --json` (so the GUI shows
them under *Why it runs this way*), and logged with the `hotspot_started`
event in `/var/log/twinfi.log`. Each is one plain sentence for the user.

### Runtime state lives in /run

`state.py` writes `HotspotState` to `/run/twinfi/state.json` once the hotspot
is fully up, with everything `stop` needs: interface names, subnet, firewall
backend and its undo data, the previous `ip_forward` value, client limits,
and the notes explaining the choices made at start (below).
`/run` is a tmpfs, so a crash or reboot can't leave a stale "running" record.
On start, a recorded hotspot that is no longer alive is cleaned up first.
Configuration (`/etc/twinfi/config.json`, world-readable) and secrets
(`/etc/twinfi/secrets.json` with `people.json` and `guests.json`,
0600) are separate and written atomically.

`services/backup.py` puts all of them, and the schedule, in one document and back.
`store.replace()` writes the files all or none.

### A problem report gives no one away

`services/report.py` collects what an issue needs, each part on its own: one that
fails says so in its place, and no lock is taken, as a stuck command may hold it.
All of it goes through one `Redactor` (`services/redact.py`) as text, so a new part
can't be forgotten. It takes out the passwords and names twinfi knows, however they
are written (in JSON, as `iw` escapes them), those that logs name (`SSID='…'`), and
whatever looks like a MAC, a public or IPv6 address, a key or a UUID. The same thing
gets the same number everywhere. Private IPv4 addresses stay: they are needed to
follow the routes, and are the same in every home.

### Phones talk to a process with no rights

`twinfi phone` lets phones control the hotspot, so everyone on the hotspot can send
something to a program that runs for it. What each could try, and what stops it:

| Who | Tries | Stopped by |
| --- | ----- | ---------- |
| someone on this computer's other networks, or a guest | to open the page | the socket is bound to the hotspot's interface; guests can't reach this computer |
| another device on the hotspot | to open the page | only allowed MAC addresses, as the kernel knows them, get an answer, even a TLS one |
| one that pretends to be an allowed phone | to guess the password | after 5 wrong ones each waits, up to an hour; only a salted scrypt hash is kept |
| one that listens in | to read the password or the cookie | TLS; the certificate stays the same, so another one warns again |
| a web site open on the phone | to send requests, or to reach the page by a name of its own (DNS rebinding) | `Origin`, `Host` and content type are checked; the cookie is `__Host-`, `SameSite=Strict`, `HttpOnly` |
| a device with a hostile name | to run a script in the page | names are set as text; the content security policy allows this computer's files alone |
| whoever finds a hole in the web server | to use root's rights | see below |

The watcher keeps `twinfi phone serve` running (`Keeper`). It forks: the web side
(`net/phoneweb.py`) becomes `nobody` for good and passes on what a phone asks, with
the phone's MAC address, over a socket pair. The root side (`Desk` in
`services/phone.py`) checks each request again, the phone and its login, and
knows a fixed list of actions (`services/phoneacts.py`): it runs `twinfi clients pause MAC`
and the like, with a MAC address it knows itself, and a value it has read as a number, a
site or a name and written anew. The hotspot's password it shows only for the page's own
once more, so not to whoever picks up a phone that is logged in, and the page hides it
when you leave it; a stop and a restart need the page's password too. Those two run apart
from the watcher (a transient systemd unit, else a session of their own): it ends the page
with the hotspot, and would end them halfway. What the root side and the watcher have open
ends with them, so no page stays behind.

### Processes are supervised

`net/supervisor.py` runs hostapd and dnsmasq as transient systemd units
(`twinfi-hostapd.service`, `twinfi-dnsmasq.service`, `Restart=on-failure`,
logs in the journal). On non-systemd systems it falls back to pidfiles, and
checks a pid against `/proc/<pid>/cmdline` before signalling it. If twinfi
is killed after starting them but before the state is saved, the next start
or stop stops them through their unit and their pidfile (it can't know which
ran them), and deletes the interface `hostapd.conf` names, or the one kept from
NetworkManager if it was killed before writing that (`_clean_up_killed_start`
in `services/lifecycle.py`).

### The service watches, not just starts

`twinfi.service` runs `twinfi run --wait-sta 30`. A one-off `twinfi start`
(and so the GUI) launches the same watcher as the transient unit
`twinfi-watch.service` (`services/guard.py`, systemd only), which adopts the
hotspot that is already up; `twinfi stop` stops the watcher before the
hotspot. `services/watch.py` polls every 5 s and `decide()` (a pure function)
restarts the hotspot when:

- it went down (resume from suspend, driver reset, hostapd gave up);
- it shares the WiFi's channel and the WiFi moved to another channel;
- it shares the WiFi's channel, the WiFi is gone, and a network this computer
  knows is there on another channel, which the AP keeps it from joining
  (`services/rejoin.py`, see below);
- with `metered=auto`, this computer's connection has turned metered or
  unmetered (`metered_changed()`, on two checks a minute apart), and
  `live.set_metered()` can't tell the devices: on a NetworkManager hotspot.
  Otherwise it changes dnsmasq's hint and has the devices join again, since
  they get it only then.

While the WiFi is missing, `Rejoin.look()` scans with the hotspot up: after 20 s,
then less and less often (at most `LOOK_MAX` apart), since a scan takes the card
off the hotspot's channel for moments. It looks for the networks NetworkManager
would connect the card to by itself (`nm.joins_by_itself()`): none once the user
disconnected the WiFi or turned it off. The one this computer was on comes first,
unless it didn't connect the last time; another one counts only on a channel
where the card may run a hotspot. On the hotspot's own channel it is asked to
join first, with nothing stopped. When one is there, the hotspot stops,
`nm.join_wifi()` has NetworkManager join it at once (by itself it pauses for
minutes after a few failed tries), and the hotspot starts again on that channel.
If the WiFi doesn't come, the next try is 5 minutes later, then up to an hour.
Where NetworkManager has no say, only the network this computer was on counts,
and after `TRIES_UNKNOWN` tries in vain the user is taken to have disconnected
it. On a card that can't scan while it runs a hotspot (`BLIND_AFTER` looks in a
row fail), the hotspot makes room without having seen a network. A hotspot
started without WiFi never makes room, except the boot service's, which waited
for one first, and one that `twinfi restart` or waking up started again: the
state's `start_options` keep the network's name for them.

With the profile's `idle_stop` set, every `watch.IDLE_CHECK_SECONDS` it also
reads the setting (so a change applies at once) and asks the radio whether
any device is connected (`clients.anyone_connected`). After that many minutes
with none (`idle_expired()`, also pure) it stops the hotspot the way
`twinfi stop` does: it writes the stop request first, so no restart after
suspend brings it back, and exits. While it counts, it keeps the wall-clock
start of the idle time in `/run/twinfi/idle-since`, which `status` turns into
`idle_stop_at`; a stop removes it with the state.

Every `watch.USAGE_CHECK_SECONDS` it also counts the data each device used
(`net/usage.py`, pure). The radio's counters start again at 0 when a device
reconnects, so `tally()` adds each finished connection to the device's record
(a counter that went back, or a shorter connection time, is a new
connection). The records go to `/run/twinfi/usage.json` for `status`, and stay
in the watcher's memory across its own restarts of the hotspot, so a restart
doesn't reset anyone's cap. With `data_cap` set, the devices `over_cap()`
returns are slowed through `live.apply_data_cap()`, under the command lock:
it lists them in the state's `capped` and gives them a `clients.CAPPED_KBPS`
limit. `clients.effective_kbps()` is the one rule for a device's speed, so
`clients limit`, a profile's new `client_limits` and the cap agree: a capped
device runs no faster than the cap's speed until the cap is raised or off.
With `data_cap_period=daily` the cap counts `usage.since()` a baseline: what
each device had used when the local day began (`_note_day()`, kept in
`/run/twinfi/cap-day.json` for the next watcher). The baseline is noted every
day whatever the period, so switching to `daily` counts from midnight. A
device's own cap (`client_caps`, 0 for none) comes before `data_cap` in
`over_cap()`.

`total_cap` is compared with the same count for all devices together
(`usage.total()`, so also those that left). Past it, `total_cap_action=slow`
puts every device among the slowed ones, and `stop` stops the hotspot as
`idle_stop` does, with a stop request, so nothing brings it back. Under runit
and OpenRC, whose supervisors run a program that exits again, the watcher then
stays and waits until a start takes the stop request away (`supervised()`).

`net.clients.block_device()` keeps a device out: with hostapd's deny list, or
in the other methods with `tc` filters that drop every protocol both ways
(`BLOCK_BASE`, before all others; the state's `block_filters`). `starting._keep_out()`
adds them within the method's transaction, so a hotspot that can't keep blocked
devices out doesn't start. Such a device can still join (the handshake may bypass
`tc`, and so does what the radio passes on between devices), so the watcher sends
it away again at every look: `net.clients.keep_out()`.

`net.clients.pause()` takes a device's internet with `tc` filters on the
hotspot's interface, which work in every mode: DHCP passes, other IPv4 and
IPv6 is dropped, and what isn't IP (the WPA handshake, ARP) isn't touched, so
the device stays connected. Their priorities (`PAUSE_BASE`) come before the
speed limits', whose filters end the lookup. `model.offline()` says who should
have none now: `paused_macs`, and the devices in their `client_downtime`
(`config/window.py`, which the schedule uses too) or past their
`client_screen_time`. The watcher counts that (`watch._count_screen_time()`): a
look at which a device moved more than background traffic adds the time since the
last one to `paths.SCREEN_TIME`, today's record, kept across reboots. `live.sync_paused()` brings
the hotspot in line with it: after a change, and every
`watch.PAUSE_CHECK_SECONDS` in the watcher when something differs. A start
pauses them before it reports the hotspot as up.

Every `watch.PASS_CHECK_SECONDS` the watcher also ends guest passes:
`model.end_passes()` moves the devices whose pass ended from the profile's
`guest_passes` to its `blocked_macs`, and `live.apply_blocklist()` blocks
them on the air, under the command lock. A start blocks them too
(`starting._blocked()`), so a pass that ended while nothing watched still
ends. The records themselves still
count from the start, so `status` and the app show the same totals either way;
at midnight the baseline moves up to them and capped devices are let go.

The watcher's records for `status` (`idle-since`, `usage.json`) belong to
one hotspot. It writes them under the command lock, and only while the
state still records the hotspot it watches (same `started_at`;
`_for_hotspot()`), and `start` clears whatever is in the run directory when
no hotspot is recorded. So a watcher still finishing a look when `stop` runs
can't leave its count or idle time to the next hotspot, nor slow a device
on it for the last one's count. If the hotspot changes between two looks and
isn't one the watcher started itself (`Watcher.started`: an adopted hotspot or
a failed stop doesn't count), `follow_hotspot()` drops what it remembered of
the last one.

When the watcher is stopped (SIGTERM) it stops the hotspot, unless
`/run/twinfi/keep-hotspot` exists. `twinfi disable` writes that marker while it
stops the service (`cmd/service.py: keeping_hotspot()`), so turning off *Start
automatically* leaves a running hotspot up; on systemd it then launches
`twinfi-watch.service` to keep watching it. The watcher removes the marker as
it reads it, and `disable` removes it after a synchronous stop, so it never
outlives that one stop.

### Suspend and resume

When a watcher runs (`twinfi.service`, or `twinfi-watch.service` after a
one-off start), the sleep hook (`data/twinfi-sleep`) does nothing: after
resume the watcher finds the hotspot down and restarts it with the options it
was started with. Otherwise the hook runs `twinfi stop --for-resume` before
sleep, which saves the options the hotspot was started with beyond the
profile (`--method`, `--interface`, `--allow-disconnect`, kept in
`state.json` as `start_options`) in `/run/twinfi/resume-pending`. After
resume it runs `twinfi start --resume --wait-sta 30`, which reads and removes
the marker first (a failed start doesn't leave it for the next resume) and
starts with those options. With no marker, `start --resume` does nothing.

```mermaid
flowchart TD
    Poll(["every 5 s"]) --> St{"state.json present?"}
    St -- "no (twinfi stop)" --> Exit(["exit"])
    St -- "yes" --> Alive{"hotspot alive?"}
    Alive -- "no" --> Restart
    Alive -- "yes" --> Same{"hotspot shares the<br/>WiFi's channel?"}
    Same -- "no" --> Poll
    Same -- "yes" --> Link{"WiFi connected?"}
    Link -- "yes, same channel" --> Poll
    Link -- "yes, other channel" --> Restart
    Link -- "no, for 20 s" --> Restart
    Link -- "no, < 20 s" --> Poll
    Restart["stop, then start again<br/>retry 10 s → 20 s → … → 5 min"] --> Poll
```

A `p2p` hotspot never shares the WiFi's channel (`same_channel_required` is
false in its state), so only the first rule applies to it. If the WiFi moved
to a channel the card can't host on, the restart falls back to a `p2p` group
on cards that support it; on others every retry fails with the "no IR"
error until the network moves back. See [5ghz-wifi.md](5ghz-wifi.md) and
[wifi-direct.md](wifi-direct.md).

### Sites are blocked by name, with a second dnsmasq for a device's own

dnsmasq says that a blocked site doesn't exist, so what is blocked for everyone
is in its configuration (`net/sitefilter.py`, `net/adlist.py`). It can't answer
one device differently, so each list that belongs to some devices alone gets a
small dnsmasq of its own on another port: it knows only that list and asks the
main one the rest. Firewall rules send those devices' DNS there by MAC address,
bring back DNS sent to other servers, and refuse encrypted DNS (port 853). They
are recorded in `sites-shared.json` and removed like the forwarded ports. With
firewalld they are in an nftables table beside its own.

### Firewall backends record their own undo data

`net/firewall.py` chooses firewalld (if running), then iptables, then
nftables. Each backend's `apply` returns data its `revert` uses, so teardown
only removes what twinfi added. For example, masquerading is removed only from
zones where twinfi enabled it. Its `caveats` name rules outside twinfi's that
may still block clients (another nftables chain with `policy drop`); they are
added to the hotspot's notes. What `apply` changes (rules and forwarding) is
written to `/run/twinfi/firewall-shared.json` before it is changed, so if
twinfi is killed before the state is saved, the next start or stop removes
it instead of the next start adding a second copy, as with IPv6 below.

`net/forwards.py` keeps the ports forwarded to devices apart, with rules (or an
nftables table) and a record of their own (`forwards-shared.json`), so they
can change while the hotspot runs. They lead to fixed addresses, which dnsmasq
hands out: `sharing.update_dnsmasq()` writes its configuration again and
restarts it. Devices keep their leases and stay connected, and the watcher
looks twice, under the command lock, before it takes a missing daemon for a
hotspot that went down.

The guest network (`net/strategies/guest.py`) has an interface, a hostapd, a
dnsmasq and a subnet of its own next to the hotspot's, on the same channel, so
`guest.sync()` can bring it up, change it and take it down without touching the
other. `net/guestwall.py` drops what guests may not reach as it comes in, before
any accept could count, and is there before the interface is. Its record
(`guest-shared.json`) is what `clean_up()` takes everything down by. Speed
limits, pauses and blocks are put on both interfaces (`clients.py`).

Devices that go through a VPN (`net/vpnlink.py` finds it, `net/vpnwall.py` does it) are
kept to it by the firewall, not by routes, which other programs change. The way in has
two halves. `vpnwall.close()` drops whatever these devices would send anywhere but to
each other; every strategy calls it before a device can join, and there is no hotspot if
it fails. `open_up()` then lets them out by the VPN's interface alone: marked packets use
a routing table of their own that otherwise ends nowhere. So a VPN that drops, a twinfi
that is killed or routes another program flushed leave devices without internet, not past
the VPN; only one that empties the whole firewall opens it, until the watcher looks. DNS is
the other way out: a dnsmasq of their own asks the VPN's servers from the hotspot's
address, which may leave only by the VPN, and the hotspot's main one doesn't answer them
(`sitefilter.py` sends each device to the right one, blocked sites included). `vpn-shared.json` is what everything is taken down by, after the hotspot is
gone: `vpnwall.fall()` refuses while the network is on the air, also after a failed or
killed start, which registers it as the first thing to undo, so the last undone. The watcher
compares it with the kernel every few seconds, follows the VPN, and stops the hotspot if
the wall can't be put back. It compares the devices and interfaces in the loaded rules,
as a twinfi killed halfway may have written down others.

Settings that are lost read as the defaults, which have no VPN. So when a wall is
remembered and `config.json` is missing or damaged, or the running profile is gone
(`lifecycle.settings_lost()`), the hotspot is frozen: the watcher does nothing the
settings ask for, and only lets devices out by the VPN in the record, while that is up with
the DNS servers it had (`vpnwall.follow()`). Another VPN, other DNS servers, or anything else
that isn't as it was set up closes the wall; the record says why, and the watcher looks
again. The hotspot stops if the wall can't be closed, if devices outside it (with chosen
ones) lost their DNS rules or the guests' wall, or if it needs a restart:
`lifecycle.stop_if()` looks once more under the command lock, as a `restore` may have been
faster. Each entry of `cmd/registry.py` says when it changes something, and `cli.main` then
raises `SettingsLost` before its code runs. `hotspot.changing()`, by which commands take the
command lock, looks again, as they may have waited for it; `store` refuses to save over what
is lost, too. Only a start by hand takes what is left, once that hotspot is gone.
`restore` ends it, and so does `stop`. A start no one asked for (`automatic` or `unattended`
in `StartOptions`) is refused while `config.json` is damaged, or missing after a hotspot that
had a wall. `had-wall`, next to `config.json`, says so also after a reboot; turning the VPN
off removes it, or a start by hand without one. It isn't part of a backup.

A VPN can be made from its file. `config/vpnfile.py` reads it without touching anything, so the
app says what is wrong with a file before root is asked for: a file with an option that runs a
program is refused, and what NetworkManager will leave out is named. The app hands root one
text with everything in it, the login too, through standard input, and root reads it again.
`net/nmvpn.py` writes the connection as a keyfile, because `nmcli` takes a password only on its
command line, or in an editor that drops spaces; what OpenVPN's options are called there is
asked of NetworkManager's own importer, by a temporary connection. `services/vpnfiles.py` keeps
the certificates in `/etc/twinfi/vpn/NAME/` (root only), and in `NAME.json` what everyone may
know. Its `Keeper` connects the wanted one from the watcher, without waiting for it and less
often after each failure. A command that connects one notes that in the record, with the VPN
to go back to, and holds the command lock only before and after: whoever disconnects it
meanwhile wins, and what a killed command leaves is settled by the `Keeper`. The wall doesn't know where a VPN comes from.

The top of `vpnwall.py` lists each way past the VPN that was thought of, and what is done
about it.

The network itself changes on a running hostapd too. `hostapd.render()` writes
the options of the radio, which only a start can change, and those of the
network (`hostapd.Network`: name, passwords, security, lists).
`live.apply_network()` replaces the second kind in `hostapd.conf` and has
hostapd read it again (SIGHUP): it disconnects the devices and is back within a
second, on the same interface with its addresses, so dnsmasq and the rules are
left alone. If it doesn't broadcast then, the old options go back and the change
waits for a restart, as it does when another setting saved with it needs one.
WPA3 is only taken away this way: whether the card can offer it, only a start
finds out.

If `net.ipv4.ip_forward` was off, the rules also drop anything forwarded that
isn't the hotspot's (neither in from nor out to its interface), so turning it
on doesn't make this computer a router between its other networks. If it was
on, this computer routes already (Docker, virtual machines, a VPN) and other
forwarding is left alone. The backend's undo data says so (`fenced`), so stop
removes the rule only if the start added it. Forwarding that a killed start
left on is turned off first, so the next start still sees it was off and adds
the rule. Another router started meanwhile (Docker, libvirt) is held back
until the hotspot stops, unless it puts accept rules of its own before
twinfi's in iptables, and stop turns forwarding off as it found it: restart
such a service after. firewalld's zones can't override iptables' policy, which
Docker sets to drop, so direct rules let the hotspot's traffic pass there
(`passes`). It needs iptables for direct rules; if it can't add the one
against routing for others, the hotspot starts without and a note says so. In
the `nmcli` modes NetworkManager turns forwarding on and does the NAT itself,
so twinfi adds no rules there.

With the profile's `isolate` set, the radio stops passing frames between
devices (hostapd's `ap_isolate`, NetworkManager's `wifi.ap-isolation`), and
twinfi's firewall rules also drop traffic routed from the hotspot interface
back out of it, so devices can't reach each other through this computer
either. Wi-Fi Direct and NetworkManager before 1.28 can't isolate, so those
methods report themselves unavailable rather than start without it.

With the profile's `ipv6` set (hostapd and Wi-Fi Direct), `net/ipv6.py`
gives devices a unique local /64 made from `/etc/machine-id` (the same on
every start), advertised by dnsmasq (SLAAC, DNS by stateless DHCPv6), and
masquerades it to the uplink (NAT66) with the same firewall as IPv4:
`ip6tables`, an `ip6 twinfi` nftables table, or firewalld direct rules; with
forwarding on, they also drop anything else routed to the devices and, if
forwarding was off (Linux then forwards no IPv6 at all, whatever an
interface's own setting), anything forwarded that isn't the hotspot's, so
this computer doesn't become a router between its other networks. Another
IPv6 router started meanwhile is held back until the hotspot stops, and stop
turns forwarding off as it found it, as with IPv4 above. The
rules come before dnsmasq starts, so devices never get a route that leads
nowhere. Turning on IPv6 forwarding makes the kernel ignore router
advertisements on interfaces with `accept_ra=1`, so those (and `default`, for
interfaces plugged in later; not the hotspot's) get `accept_ra=2` while the
hotspot runs, and interfaces whose own `forwarding` differed get it back on
stop. What was shared (sysctls, rules, address) is kept in
`/run/twinfi/ipv6-shared.json` until it is undone, so if twinfi is killed
before the state is saved, the next start (in any mode) or stop undoes it first. The uplink
is the interface `ip -6 route get` picks for an internet address (policy
routing included), with a global source address that isn't unique local
(NAT66 sends from it). Without one, or if any of it
fails, the hotspot starts with IPv4 and a note says why. NetworkManager only
shares IPv6 with a prefix delegated by the network, so its modes note that
IPv6 needs hostapd mode. Devices with only a unique local address prefer
IPv4 for sites that have both (RFC 6724), so this mostly serves IPv6-only
sites.

### No shell, no secrets in argv

`core/shell.run` takes argv lists only (no `shell=True` anywhere). Passwords
travel through files: hostapd.conf (0600), NetworkManager keyfiles in
`/run/NetworkManager/system-connections` (0600), and stdin
(`--password-stdin`), never command-line arguments that other users can read
in `ps`.

### hostapd's and dnsmasq's files have their SELinux labels

Fedora and openSUSE confine both programs, which can't open a file with
`/run/twinfi`'s own label (`var_run_t`). So `fsutil.atomic_write(..., label=...)`
gives what they read the type the policy already has for their files
(`hostapd_var_run_t`, `dnsmasq_var_run_t`), before the file has its name.
twinfi needs no policy module, and nothing gets a permission it didn't
have. `core/selinux.py` does nothing where SELinux is off, and
`tests/unit/test_selinux.py` checks that no such file is written without a label.

### Secrets leave through one function

Everything twinfi shows that holds a secret (the password after `start` on
a terminal, `qr`, `config --show-password`, with or without `--json`) is
written by `core.output._disclose`, through `reveal_secret`,
`reveal_field` and `reveal_document`. Those never log, unlike `info` and
`ok`, which mirror to the structured log. The plain `config --json`
document is built by `config_json`, which doesn't read the password;
`with_secrets` copies it and adds the password and join details. So:

- a secret printed anywhere else is a bug, and code scanning reports it as
  a new alert. Its one alert on `_disclose` is the intended output;
- `tests/unit/test_secrets.py` lists the modules that may read a password
  and checks that only `core/output.py` calls `_disclose`. Adding a reader
  means adding it to that list, on purpose.

### The CLI's JSON output is an interface

`status`, `detect`, `config`, `clients` and `start` accept `--json`. The GUI is
built on that output and scripts may be too, so treat its keys as a public
interface: add keys freely, but don't rename or remove them without a
changelog entry. The keys are documented in [json-output.md](json-output.md),
and typed (as `TypedDict`s) in `twinfi_cli/schema.py`: the CLI builds each
document as its type, the GUI reads it as that type, and the integration
tests check every `--json` output against it at runtime
(`schema.problems`). The state file is read back through the same check, so
one written with wrong types counts as unreadable, and so does the GUI
(`schema.conforms`): a document that doesn't match counts as a failed read.

## The GUI

`twinfi_gui` is a GTK 4 / libadwaita application, and a *client of the CLI*.
It never imports `twinfi_cli` logic, only its version string and the types of
the JSON documents it reads (`twinfi_cli/schema.py`). That gives one
implementation of every operation, one privilege boundary, and a GUI that
can't put the system into states the CLI can't explain.

```
app.py        Adw.Application: actions (refresh, about, quit), shortcuts,
              startup fixes (bundled icons, missing font DPI), --background,
              --settings,
              AppTray (tray menu actions → window)
window.py     main window: header, tabs, toasts, busy spinner, 5 s refresh loop,
              run_async / run_privileged helpers used by every page,
              close-to-tray, notifications instead of toasts while hidden
tray/         system tray icon over Gio D-Bus (no GTK): item.py the
              StatusNotifierItem, menu.py com.canonical.dbusmenu,
              bus.py exporting objects, pixmaps.py the icon as pictures
pages/        one class per tab, each builds its widgets and exposes update(data)
  hotspot.py    status card + start/stop, the hotspot in numbers, connection details, profile switcher
  clients.py    device rows that open the device's page, blocked list, what is saved for devices not connected (SavedGroup)
  device.py     one device's page: numbers, data cap used, name, speed limit, data cap, pause, screen time, downtime, guest pass, disconnect, block
  people.py, guest.py, vpn.py, sites.py  the Settings pages for people's passwords, the guest network, the VPN and blocked sites
  slow.py       why the hotspot is slow, in place of the Hotspot tab, with buttons to fix it
  usage.py      data used: totals, a graph of the last 30 days, by device, day by day
  charts.py     the bar chart (drawn with Gtk.Snapshot; no cairo or plotting library)
  widgets.py    what several pages use: number tiles, badges, a field with its own Apply button
  settings.py   a list of pages (PARTS): network, radio, limits (each saves its own settings), profiles, schedule, start at boot and login, hardware report
share.py      Share dialog (QR code + password)
vpnfile.py    adding a VPN from its file: the dialog for its name and login
guide.py      setup guide: the card, a name and password, start, QR code; opens by itself once (GuiPrefs.guide_shown)
data/style.css  the app's own styling: only libadwaita's colours, only GTK 4.6 CSS
compat.py     newest libadwaita widget when available, fallback otherwise
backend.py    runs `twinfi … --json` and `pkexec twinfi …` (no GTK, unit-tested)
protocols.py  what the pages need from the window, and the window from the tray,
              as typing Protocols (keeps the modules free of import cycles)
helpers.py    pure formatting / text logic (no GTK, unit-tested)
```

**Data flow.** Every 5 seconds (and after every action) the window runs
`twinfi status --json` in a worker thread and hands the result to each page's
`update(data)` on the main loop. `twinfi detect --json` runs once at startup,
and `twinfi usage --json` every 30 seconds while the window is shown. The
speed graph is worked out from the growth of the devices' byte counters
between two statuses (`helpers.SpeedTracker`).
Pages never block the main loop: subprocesses always run through
`window.run_async(work, done)`, and widgets are touched only in `done`.

```mermaid
sequenceDiagram
    participant W as window.py (main loop)
    participant T as worker thread
    participant C as twinfi CLI
    loop every 5 s and after each action
        W->>T: run_async(status)
        T->>C: twinfi status --json
        C-->>T: JSON
        T-->>W: done(data)
        W->>W: page.update(data) for each tab
    end
    W->>T: run_privileged(start)
    T->>C: pkexec /usr/bin/twinfi start (secrets via stdin)
    C-->>T: exit code + message
    T-->>W: toast, then refresh
```

**Changes** go through `window.run_privileged(work)`. It shows the spinner,
runs `pkexec /usr/bin/twinfi <args>` in a thread, shows the outcome as a toast
and refreshes. Only one privileged action runs at a time. Secrets (new
passwords, the password fetched for Share) travel over stdin and stdout,
never argv. The polkit action `com.github.twinfi.manage` (`auth_admin_keep`)
names twinfi in the prompt and remembers authentication for a few minutes, for as long as
the app runs.

**Without a password.** Whoever turns `twinfi no-password` on does the everyday actions without one.
polkit decides by program, not by its arguments (0.105, on Ubuntu 22.04, can't even tell the first
one), so these have a program of their own, `twinfi-everyday`, with an action of its own,
`com.github.twinfi.everyday`. As root it runs only what `config/everyday.py` lists, word by word;
the app reads the same list to choose the program. `services/nopassword.py` writes the rule that says yes
to that action for one user in a local, active session, and `without_asking` in the status tells the app.
What shows a password, reads a file, opens a port or changes settings must not be added to the list.

**System tray.** `libayatana-appindicator` is built on GTK 3 and can't load
next to GTK 4, so `tray/` implements the two D-Bus interfaces itself, one
module each (`item.py`, `menu.py`, unit-tested without a bus): it
owns `org.kde.StatusNotifierItem-<pid>-1`, exports the item at
`/StatusNotifierItem` and the menu at `/MenuBar`, and registers with
`org.kde.StatusNotifierWatcher` (or `org.freedesktop.StatusNotifierWatcher`)
whenever one appears on the session bus. The menu is described by
`helpers.tray_state(data, busy)` (pure, unit-tested) and refreshed with the
window's 5-second status, so the tray is just another view of the same data.
The icon is the app's own (`com.github.twinfi.Gtk-symbolic`, with `-off-` and
`-error-` variants) rather than a theme Wi-Fi icon, which would look like the
network applet's. The SVGs are filled outlines in `currentColor` under a
`current-color-scheme` stylesheet, so both GTK and Plasma's KIconLoader
recolour them to the panel's text colour. `IconThemePath` is always empty:
Quickshell reads it as a flat folder rather than a theme tree and shows a
"missing icon" picture. The icon goes out by name only when
`helpers.tray_icons_installed()` finds it in the system theme (a package
install); runs from source send just `IconPixmap`, which every tray draws.
`helpers.tray_status` reports
`Passive` while the hotspot is off if the user turned on *Hide tray icon
while the hotspot is off* (stored per user in `$XDG_CONFIG_HOME/twinfi/gui.json`),
which lets the panel hide the item; it stays `Active` while busy or when the
status is unknown.

### The panel switches are clients of the CLI too

`panel/` has a GNOME Shell extension (`gnome/`) and a Plasma 6 widget
(`plasma/`). They run inside the desktop's shell, so nothing there may wait:
every command runs asynchronously. `logic.mjs` is what both share: which commands
to run and when (one status read at a time, no second click while one is being
done), the words shown, and what a failure means. It needs no desktop, so
`tests/unit/test_panel.py` runs it with node or gjs, and compares its error
messages with the app's. It must stay readable for QML's engine, which knows less
JavaScript than node. Plasma's engine for commands answers one it ran a moment before
with the old output, so the widget makes each command another by a number after it.

They read `twinfi status --json` when `/run/twinfi/state.json` changes, and every
5 seconds only while their menu is open, as devices come and go without touching
that file. Closed, they run nothing. To act they run
`pkexec /usr/bin/twinfi start` or `stop`, by the full path the polkit action
names: the first `twinfi` in `$PATH` could be a file the user's programs can write.
`panel/install.sh` copies them into a data directory, for `install.sh` and the
packages alike, and puts in another path when twinfi isn't in `/usr/bin`.
Menu clicks go through the same `run_privileged` path as the window's
buttons. With no tray on the bus nothing is registered, and closing the
window quits as before; if the tray goes away while the window is hidden,
the window comes back.

**Rules the pages follow:**

- Periodic refreshes must not overwrite a field the user is editing. Pages
  remember the last value they wrote and update a field only if it still
  holds that value.
- Device rows are kept per MAC across refreshes, so the 5-second update
  doesn't take the focus away. An open device page stays when its device
  leaves, with what was being typed.
- Everything user-controlled (SSIDs, hostnames) passes through `compat.esc()`
  before reaching a row title, subtitle, toast or status page, because those
  are Pango markup.

**Supporting old and new libadwaita.** Distros ship very different versions
(1.1 on Ubuntu 22.04, 1.5 on 24.04, the latest on Arch/Fedora). The GUI uses
the newest widgets available and falls back on older systems, entirely inside
`compat.py`:

| Need                  | ≥ this libadwaita                        | Fallback                    |
| --------------------- | ---------------------------------------- | --------------------------- |
| window layout         | ToolbarView (1.4)                        | Gtk.Box                     |
| tabs                  | sidebar (OverlaySplitView) + bottom bar via Breakpoint (1.4) | compact header switcher |
| text fields           | EntryRow / PasswordEntryRow (1.2)        | ActionRow + Gtk.Entry       |
| toggles               | SwitchRow (1.4)                          | ActionRow + Gtk.Switch      |
| action rows           | ButtonRow (1.6)                          | ActionRow + Gtk.Button      |
| busy indicator        | Adw.Spinner (1.6)                        | Gtk.Spinner                 |
| dialogs               | Adw.Dialog (1.5, sheet on narrow)        | modal Adw.Window            |
| about                 | AboutDialog (1.5) / AboutWindow (1.2)    | Gtk.AboutDialog             |

Outside `compat.py` only libadwaita 1.1 / GTK 4.6 API is allowed;
`tests/unit/test_gui.py` fails otherwise. `compat.ensure_font_dpi()` works
around libadwaita 1.5 collapsing page width when the session provides no
font DPI.

Because GTK 4 and libadwaita 1 keep their API stable within the major
version (deprecations warn, nothing is removed) and the app pins
`Gtk 4.0`/`Adw 1` via `gi.require_version`, library updates don't break it.
CI runs the GUI on the newest releases (Arch, Fedora) to catch problems early.

## Extending

| Task                     | Where                                                                      |
| ------------------------ | -------------------------------------------------------------------------- |
| New hotspot method       | subclass `Strategy` in a new module in `net/strategies/`, add it to `STRATEGIES` in that package's `__init__.py` and its name to `METHODS` in `config/validate.py` (a test checks they agree); word it in `METHODS` in `twinfi_gui/helpers.py` (the app won't start without) |
| New setting value        | add it in `config/validate.py`; the CLI's choices follow, and the app's `Choices` must word it |
| New firewall             | class with `name/apply/revert` in `net/firewall.py`, register in `detect()` |
| New init system          | `ENABLE`/`DISABLE` in `cmd/service.py` + a file in `twinfi_cli/data/`        |
| New USB chipset          | `USB_CHIPSET_DB` in `hw/usb.py`                                             |
| Card detected wrongly    | add its `iw phy` output to `tests/fixtures/iw/` with a test                 |
| New command              | a `Command` in `COMMANDS` in `cmd/registry.py` (name, help, its arguments, `"module:function"` handler in `cmd/`, tools it needs); logic in `services/` |
| GUI: new tab             | class in `twinfi_gui/pages/` with `widget` + `update(data, detect)`; register in `window.py` |
| GUI: widget newer than libadwaita 1.1 | add a helper with a fallback to `twinfi_gui/compat.py` |
| GUI: new action          | a `backend.py` method calling the CLI + `window.run_privileged(...)` |

Shell completion is generated from the argparse tree, so new commands and
flags are completable without extra work.

Functions stay small: ruff limits complexity (10), branches and statements
per function, so a long command or page builder is split into steps rather
than growing. Commands dispatch through tables (`COMMANDS`, the clients
actions, the tray's D-Bus methods) instead of if/elif chains.

## Testing

- `tests/unit/`: pure functions and modules with `FakeShell` (a scriptable
  stand-in for `core.shell.run`) and isolated paths (`tests/support.py`).
- `tests/integration/`: the real CLI, in-process, against a simulated
  network stack (`fakeworld.py`). That is fake `iw`, `ip`, `nmcli`, `hostapd`,
  `dnsmasq`, `iptables`, … tools that share state in a JSON file and a fake
  sysfs. They are called directly in place of `subprocess.run`, because starting
  Python for each took most of the time; daemons are real processes. These tests cover full start → clients → stop lifecycles,
  fallback with rollback, stale-state recovery, DFS refusal and more, with no
  root and no hardware. `test_watcher.py` runs the watcher's real loop there
  on a fake clock (its stop event moves time on by each poll), so idle_stop is
  tested from the first poll to the stop in moments.

- `tests/unit/test_panel.py`: the panel switches' shared logic, in node or gjs
  (skipped without either), and where they are installed.
- `tests/panel/`: `extension.js` and `main.qml` in real desktops without a screen,
  GNOME 46, the latest GNOME and Plasma 6, with a stand-in command. They are
  clicked, and told of a start elsewhere. CI runs them in containers
  (`tests/panel/session.sh gnome` or `plasma`, as root); elsewhere the script refuses,
  as it replaces programs in `/usr/bin`.
- `tests/browser/`: the page for phones in a real Chrome at a phone's size, with its
  real server and login. Skipped unless asked for:
  `TWINFI_BROWSER=google-chrome python3 -m unittest tests.browser.test_phone_page`
  (needs `pip install playwright`, which then uses that Chrome).
- `tests/unit/test_gui.py`: the GUI's non-GTK parts (`backend.py`,
  `helpers.py`) and a portability check that GTK code outside `compat.py`
  uses only libadwaita 1.1 API.
- `scripts/gui_smoke.py`: builds every GUI state (on, empty, off, single-radio
  card, CLI unavailable, narrow window, dialogs) against a fake backend on a
  headless display, and drives the tray icon over D-Bus against a fake tray
  (menu layout, start/stop, Settings, close-to-tray, Quit) (Broadway, or Xvfb where GTK lacks Broadway), with GTK
  criticals made fatal. It saves a screenshot of each view. CI runs it on
  Ubuntu 22.04, Debian 12, Ubuntu 24.04, Fedora and Arch.
- `tests/runtime/`: the real thing, as root, on the kernel's virtual WiFi
  radios (`mac80211_hwsim`). twinfi runs hostapd, dnsmasq and NAT on one
  radio; "phones" on the others, each in a network namespace of its own, join
  with wpa_supplicant and reach a fake internet behind a veth pair. They cover
  what devices may do (joining, blocking, limits, times, sites, ports, guests),
  a VPN with real servers, the page for phones, the boot service, watcher and
  schedule, sleep, firewalld, an update from the latest release, OpenRC and runit in
  containers of Alpine and Void, the packages and programs of Debian, Fedora, openSUSE
  and Arch in containers of those (`packages.yml`), and a hotspot next to a Wi-Fi connection by every method,
  and check that stop leaves the computer as it was. Skipped unless
  `TWINFI_RUNTIME=1`; the CI workflow `runtime.yml` runs them on every pull
  request, in jobs side by side, with twinfi installed by `install.sh`. `tests/runtime/README.md` says how to run them on your computer.
  `weekly.yml` runs everything once a week, also on ARM, with a hotspot that runs for
  hours (`test_soak_runtime.py`) and mutation tests of a few modules.
  A bug they find gets a unit test too, so `make check` keeps it covered.

Run `make test`, `make coverage`, `make typecheck` or `make gui-smoke`
(`make check` runs lint, type check and coverage, as CI does). CI enforces
≥ 97 % coverage of `twinfi_cli` and the GUI's non-GTK modules, and mypy in
strict mode, with no explicit `Any`, over the CLI, the whole GUI, the tests
and the scripts; GTK code is checked against the pygobject-stubs type stubs.
pyright checks the shipped code as well, for what mypy can't see, such as
reading a TypedDict key the type marks optional.
GTK widget code is exercised by the smoke test instead of unit tests. Tests
of code that reads the JSON documents build complete ones with
`tests/documents.py`, which `test_schema.py` checks against the types.
