# Machine-readable output

Commands that support `--json` print a single JSON document on stdout. The GUI
is built on this output, and scripts can use it too.

**Stability:** keys may be added in any release. Renaming or removing a key is
a breaking change and is listed in the [changelog](https://github.com/krotrn/twinfi/blob/main/CHANGELOG.md). Ignore
keys you don't know. Errors go to stderr with a non-zero exit code (see
[Exit codes](#exit-codes)).

Values marked *root* are only present, or only accurate, when run with root
privileges.

## `twinfi status --json`

Current hotspot, connected devices and configuration. Works without root.

A program that reads it often can keep one `twinfi status --serve` running instead: it answers
each line on its standard input with this document in one line (`null` if it can't be read), and
ends when its input does.

```json
{
  "version": "0.17.0",
  "active": true,
  "stale": false,
  "settings_lost": false,
  "hotspot": {
    "method": "hostapd",
    "base_interface": "wlo1",
    "ap_interface": "wlo1_ap",
    "ssid": "MyHotspot",
    "channel": 6,
    "band": "bg",
    "width": 20,
    "fast": false,
    "security": "wpa2/wpa3",
    "same_channel_required": true,
    "sta_ssid_at_start": "Home",
    "started_at": "2026-10-05T09:12:44.120931+00:00",
    "subnet": "192.168.42.0/24",
    "gateway": "192.168.42.1",
    "supervisor": "systemd",
    "firewall": {"backend": "iptables", "ip_forward_prev": "0", "data": {"fenced": ["wlo1_ap"]}},
    "connection_id": null,
    "client_limits": {"aa:bb:cc:dd:ee:ff": {"pref": 49152, "kbps": 8000}},
    "blocked": [],
    "notes": [
      "Method hostapd: the best one for this card and setup.",
      "Channel 6 (2.4 GHz): the same as your WiFi's (this card uses one channel for both)."
    ],
    "start_options": {"method": null, "interface": null, "allow_disconnect": false},
    "metered": false,
    "isolated": false,
    "ipv6": {},
    "capped": [],
    "paused": {},
    "block_filters": {},
    "guest": null
  },
  "clients": [
    {
      "mac": "aa:bb:cc:dd:ee:ff", "ip": "192.168.42.17", "hostname": "pixel-8", "name": "Mia's phone", "guest": false, "person": "Mia",
      "limit_kbps": 8000, "blocked": false,
      "download_bytes": 1203398811, "upload_bytes": 84213377, "signal_dbm": -52, "connected_seconds": 1502,
      "used_bytes": 2861023400, "capped": false, "paused": false,
      "cap_bytes": 5000000000, "cap_used_bytes": 2861023400, "screen_time_seconds": 3900
    }
  ],
  "idle_stop_at": null,
  "data_used_bytes": 2861023400,
  "total_cap_bytes": 20000000000,
  "total_cap_used_bytes": 2861023400,
  "ad_list": {"names": 91974, "updated_at": "2026-12-18T12:00:00+00:00"},
  "interfaces": [
    {"name": "wlo1", "mac": "e4:…", "phy": "phy0", "type": "managed", "state": "UP", "connected_ssid": "Home"}
  ],
  "autostart": {"init": "systemd", "enabled": true, "running": true},
  "without_asking": false,
  "schedule": {"on": "08:00", "off": "23:00", "days": "mon-fri"},
  "config": {
    "active_profile": "default",
    "profiles": ["default", "travel"],
    "configured": true,
    "ssid": "MyHotspot",
    "band": "auto",
    "channel": "auto",
    "width": "auto",
    "security": "auto",
    "metered": "auto",
    "method": "auto",
    "interface": null,
    "hidden": false,
    "isolate": false,
    "ipv6": false,
    "idle_stop": null,
    "data_cap": null,
    "data_cap_period": "session",
    "total_cap": 20000,
    "total_cap_action": "slow",
    "allowed_macs": null,
    "blocked_macs": ["aa:bb:cc:dd:ee:ff"],
    "client_limits": {"11:22:33:44:55:66": 8000},
    "client_caps": null,
    "paused_macs": null,
    "client_downtime": {"11:22:33:44:55:66": "21:00-07:00 daily"},
    "client_screen_time": {"aa:bb:cc:dd:ee:ff": 120},
    "client_addresses": {"aa:bb:cc:dd:ee:ff": 50},
    "port_forwards": {"8080/tcp": "aa:bb:cc:dd:ee:ff/80"},
    "block_ads": false,
    "blocked_sites": ["example.com", "tiktok"],
    "client_blocked_sites": {"aa:bb:cc:dd:ee:ff": ["youtube"]},
    "device_groups": {
      "Kids": {
        "devices": ["aa:bb:cc:dd:ee:ff"],
        "paused": false,
        "downtime": "21:00-07:00 daily",
        "screen_time": 120,
        "blocked_sites": ["tiktok"]
      }
    },
    "guest_passes": {"11:22:33:44:55:66": "2026-01-02T18:00:00+00:00"},
    "people": ["Mia"],
    "guest_ssid": null,
    "vpn": null,
    "vpn_devices": null,
    "device_names": {"aa:bb:cc:dd:ee:ff": "Mia's phone"}
  }
}
```

| Key           | Meaning |
| ------------- | ------- |
| `version`     | twinfi's own version. |
| `active`      | A hotspot is running and healthy. |
| `stale`       | A hotspot was recorded but is gone (crash, driver reset). The next `start` cleans it up. |
| `settings_lost` | `config.json` is damaged, or gone after a hotspot that kept devices to a VPN: no hotspot starts by itself until the settings are restored or someone starts one. |
| `hotspot`     | The running hotspot, or `null`. `method` is `hostapd`, `nmcli`, `p2p` or `nmcli-single`. `band` is `bg` (2.4 GHz) or `a` (5 GHz). `width` is the channel width in MHz, or `null` when the driver doesn't report it, and `fast` says whether more than the plain 20 MHz settings are in use. `security` is `wpa2/wpa3` (WPA3 devices use WPA3, the rest WPA2) or `wpa2`. `metered` says whether Android devices are told the connection is metered, and `isolated` whether devices are kept from reaching each other. `ipv6` is `{}` unless devices get IPv6; then `prefix` is their /64 and `gateway` this computer's address in it (its other keys are bookkeeping for `stop`). `capped` lists the MAC addresses slowed for passing the `data_cap` or the `total_cap`, and `paused` has those without internet now (its numbers are bookkeeping, as is `block_filters`). `subnet`/`gateway`/`firewall`/`supervisor` are set in hostapd and p2p mode (`p2p_backend` and `p2p_network` too in p2p mode), `connection_id` in nmcli modes. `firewall` and `client_limits` are internal bookkeeping for `stop`, and `start_options` (what `start` was given beyond the profile) for the restart after suspend; don't rely on their contents. `guest` is the guest network next to it (its `interface`, `ssid`, `subnet` and `gateway`), or `null`. `notes` explains the choices made at start (method, channel, settings that couldn't be followed), one sentence each, for display. |
| `clients`     | Currently associated devices (not stale DHCP leases). `ip` and `hostname` (what the device calls itself) may be empty; `name` is the name you gave it with `twinfi clients name`, or empty. `guest` says it is on the guest network. `person` is whose own password it joined with (`twinfi people`), as the watcher saw, or `null`: the hotspot's, or not known. `download_bytes` and `upload_bytes` are what the device received and sent during this connection, `signal_dbm` its signal strength at the hotspot and `connected_seconds` how long it has been connected; each is `null` when the driver doesn't report it. `used_bytes` is what it used both ways since the hotspot started, across reconnects, as the watcher counts it (without a watcher, this connection's), or `null`. `capped` says it passed the `data_cap` or the `total_cap` and is slowed, and `paused` that it has no internet now: paused, in its downtime, or past its screen time. `screen_time_seconds` is how long it used the internet today, or `null` without a screen time. `cap_bytes` is its data cap (its own, else the profile's), or `null` without one, and `cap_used_bytes` what counts against it: since the start, or since midnight with `data_cap_period=daily`; `null` when it isn't known. |
| `data_used_bytes` | What all devices used, both ways, since the hotspot started: the watcher's count, which includes devices that have left, or without a watcher the connected devices' own figures. `null` while the hotspot is off or the driver doesn't report it. |
| `idle_stop_at` | With `idle_stop` set and no device connected, when the watcher will stop the hotspot unless one connects (ISO 8601, UTC); else `null`. |
| `interfaces`  | WiFi interfaces. `type` is the nl80211 interface type (`managed`, `AP`, …). |
| `autostart`   | `init` is `systemd`, `openrc`, `runit` or `unknown`. `enabled`/`running` are `null` when unknown. |
| `without_asking` | Whether `twinfi no-password` is on for the user who asks: everyday actions then run with `pkexec twinfi-everyday`, without a password. |
| `schedule`    | When the hotspot starts and stops by itself, as in [`schedule --json`](#twinfi-schedule---json), or `null`. |
| `total_cap_bytes`, `total_cap_used_bytes` | The `total_cap`, and what all devices together used of it: since the start, or since midnight with `data_cap_period=daily`. `null` while the hotspot is off or without a cap; the second also when it isn't known. |
| `ad_list` | How many names the ad list on this computer has and when it was downloaded, or `null` if it wasn't. Ads are blocked if `config.block_ads` is `true` too. |
| `vpn`         | The VPN the devices go through, as in [`vpn --json`](#twinfi-vpn---json), or `null`. |
| `vpns`        | The VPNs of this computer, as there. |
| `config`      | The active profile's settings (no password). `interface: null` means automatic; `band`, `channel`, `width`, `security`, `metered` and `method` may be `auto`; `metered` is otherwise `yes` or `no`. `configured` says whether the profile was set up, so has a password; a user who may not read it learns whether any profile has one. `data_cap_period` is `session` (the cap counts since the start) or `daily` (since midnight). `client_caps` maps MAC addresses to a device's own cap in MB (`0`: no cap for it), or is `null`. `total_cap` is the MB all devices may use together, or `null`, and `total_cap_action` what happens then: `slow` or `stop`. `paused_macs` lists the devices without internet until resumed, and `client_downtime` maps MAC addresses to when a device has none (local times, and the days it begins), or either is `null`. `client_screen_time` maps MAC addresses to the minutes of internet a device has each day, or is `null`. `client_addresses` maps MAC addresses to the last number of a device's fixed address, and `port_forwards` this computer's ports to a device's (`MAC/PORT`), or either is `null`. `blocked_sites` lists the sites and apps blocked for everyone, and `client_blocked_sites` those for one device, or either is `null`. `device_groups` maps the names of groups to their devices and what holds for each of them (a device's own `client_downtime` and `client_screen_time` go before its group's), or is `null`. `guest_passes` maps MAC addresses to when their guest pass ends (ISO 8601, with its zone), or is `null`. `people` lists who has a password of their own, or is `null`. `guest_ssid` is the guest network's name, or `null` without one. `vpn` is the VPN that devices go through (`auto`: the one that is up, or its interface), or `null`, and `vpn_devices` the MAC addresses of those that do, or `null` for all. `allowed_macs` and `blocked_macs` are lists of MAC addresses, or `null` for none. `client_limits` maps MAC addresses to speed limits in Kbps, or is `null`. `isolate` asks for devices to be kept apart, and `ipv6` for IPv6 for devices. `data_cap` is the MB each device may use before it is slowed, or `null` for no cap. `idle_stop` is the minutes with no device connected before the hotspot stops itself, or `null` for never. `device_names` maps MAC addresses to the names you gave devices (the same in every profile). |

`twinfi status --check` prints nothing and exits `0` if the hotspot is running,
`3` if not.

## `twinfi detect --json`

What the WiFi hardware can do and which method twinfi would use.

```json
{
  "interfaces": [{"name": "wlo1", "mac": "e4:…", "phy": "phy0", "type": "managed", "state": "UP", "connected_ssid": "Home"}],
  "target_interface": "wlo1",
  "capability": {
    "interface": "wlo1",
    "phy": "phy0",
    "supports_ap": true,
    "supports_sta": true,
    "ap_sta": true,
    "guest_network": false,
    "two_stations": false,
    "same_channel_required": true,
    "max_channels": 1,
    "ap_frequencies": [2412, 2437, 2462, 5745, 5765],
    "supported_modes": ["managed", "AP", "monitor"],
    "combinations": ["#{ managed } <= 1, #{ AP, P2P-client, P2P-GO } <= 1, … total <= 3, #channels <= 1"],
    "driver": "iwlwifi",
    "chipset": "Intel Corporation Wi-Fi 6 AX201",
    "p2p_go_own_channel": true,
    "bands": {
      "bg": {"ht40": true, "short_gi": [20, 40], "vht": false, "he": true, "he80": false},
      "a": {"ht40": true, "short_gi": [20, 40, 80], "vht": true, "he": true, "he80": true}
    }
  },
  "methods": {"hostapd": "ready", "nmcli": "NetworkManager needs a second station interface for this, …", "p2p": "ready"},
  "verdict": {
    "level": "ok",
    "mode": "ap+sta",
    "messages": ["Your card can run a hotspot while staying connected to WiFi."],
    "next": "sudo twinfi start"
  }
}
```

| Key            | Meaning |
| -------------- | ------- |
| `capability.ap_sta` | The radio can run an access point and a WiFi connection at the same time. |
| `capability.guest_network` | It can run two access points next to that connection, so a guest network. |
| `capability.two_stations` | It can have two WiFi connections at the same time, which the `nmcli` method needs. |
| `capability.same_channel_required` | If so, the hotspot must use the WiFi connection's channel. |
| `capability.p2p_go_own_channel` | A Wi-Fi Direct group may use a different channel than the WiFi connection (the `p2p` method's fallback). |
| `capability.bands` | Per band (`bg`, `a`), what a hotspot can use: `ht40` (40 MHz), `short_gi` (widths in MHz with the short guard interval), `vht` (Wi-Fi 5, 80 MHz), `he` (Wi-Fi 6), `he80` (Wi-Fi 6 at 40 and 80 MHz). |
| `methods`      | `"ready"`, or what's missing (e.g. `"needs hostapd, dnsmasq"`) or why the card can't. `p2p` is listed only on cards that support it. |
| `verdict.mode` | `ap+sta` (keeps WiFi), `single` (hotspot drops WiFi) or `unsupported`. `level` is `ok`, `warn` or `error`. `warnings` (optional) explains a `warn`, e.g. the WiFi is on a channel this card can't host on. |

## `twinfi config --json`

The active profile's settings.

```json
{
  "active_profile": "default",
  "profiles": ["default", "travel"],
  "settings": {"ssid": "MyHotspot", "band": "auto", "channel": "auto", "method": "auto", "interface": null},
  "password": "kd7Ws3qPzT9mXbR2"
}
```

`password` is included only with `--show-password`, which requires root.

## `twinfi clients --json`

The same list as `clients` in `status --json`.

## `twinfi people add NAME --json`, `twinfi people show NAME --json`

Root only: the password is in it. `problem` says why the running hotspot doesn't
take the password now, or is `null`.

```json
{"join": {"ssid": "HomeSpot", "password": "…", "hidden": false}, "problem": null}
```

## `twinfi guest on --json`, `twinfi guest show --json`

The same for the guest network: what guests join with, and why they can't now.

## `twinfi phone --json`

```json
{
  "on": true,
  "devices": ["aa:bb:cc:dd:ee:ff"],
  "address": "https://192.168.42.1:8443",
  "fingerprint": null,
  "problem": null,
  "password": null
}
```

| Key           | Meaning |
| ------------- | ------- |
| `on`          | Whether phones can control the hotspot |
| `devices`     | The MAC addresses of the phones that may |
| `address`     | The page's address, or `null` while the hotspot is off |
| `fingerprint` | Its certificate's SHA-256 fingerprint; `null` without root, or before there is one |
| `problem`     | Why it can't be opened now, or `null` |
| `password`    | The new password, from `twinfi phone on --json` and `twinfi phone password --json` if they made or set one; else `null` |

## `twinfi vpn --json`

```json
{
  "vpn": {
    "setting": "auto",
    "devices": ["aa:bb:cc:dd:ee:ff"],
    "state": "on",
    "interface": "wg0",
    "dns": ["10.2.0.1"],
    "problem": null,
    "hint": null
  },
  "vpns": [{"name": "wg0", "kind": "wireguard", "up": true, "imported": false, "wanted": false, "connecting": false}]
}
```

`vpn` is `null` if devices don't go through one. `setting` is `auto` or an interface,
`devices` those that go through it (`null`: all, guests too). `state` is `on`,
`down` (they have no internet: the VPN isn't up, or something is wrong with it or its DNS), `not_applied` (the running hotspot
isn't kept to these settings, so devices may use this computer's own connection) or
`waiting` (no hotspot runs). Only root can see that another program removed the rules, so
without root that still reads `on`. `interface` is the VPN they use now, `null` unless
`on`, and `dns` the servers asked for them. `problem` says what is wrong, also when not
all of the internet is reached, or when the settings of the running hotspot are lost (these
keys then say how it runs, and only the VPN it used counts). `hint` is what to look at if devices get no DNS, as another
program's firewall rules may drop their questions. `vpns` are this computer's, and those
added from a file (`imported`), which twinfi can connect and delete; `kind` is `openvpn` or `wireguard`
for one of these that isn't up. `wanted`: it is connected while a hotspot runs.
`connecting`: a command connects it now.

## `twinfi backup -`

Root only: every password is in it. It is for `twinfi restore`; `twinfi_backup` is
the format's number, and what is in it may change with that. To read settings, use
`twinfi config --json`.

## `twinfi schedule --json`

```json
{"on": "08:00", "off": "23:00", "days": "mon-fri"}
```

`null` when no schedule is set. `on` and `off` are local times; `days` is
`daily`, or days (`mon` … `sun`) and ranges separated by commas, such as
`mon-fri` or `sat,sun`.

## `twinfi usage --json`

```json
{
  "2026-01-19": {"aa:bb:cc:dd:ee:ff": 734000000},
  "2026-01-20": {"aa:bb:cc:dd:ee:ff": 2100000, "11:22:33:44:55:66": 50000000}
}
```

Bytes each device (by MAC) used each day, local dates, the last 90 days.
`{}` before the watcher has counted anything.

## `twinfi why-slow --json`

What slows the hotspot; with a device (`twinfi why-slow phone --json`), only
what slows that one.

| Key        | Meaning |
| ---------- | ------- |
| `active`   | Whether a hotspot runs. If not, `findings` is `[]` (the exit code is 0 either way) |
| `findings` | The causes, the most telling first: `[]` if twinfi finds none |
| `speed`    | With `--speed`, what was measured, in Mbit/s: `internet_mbps` (the download speed of this computer's connection, or `null`, with why in `problem`) and `devices` (MAC address to how fast the hotspot's Wi-Fi sends to it). Otherwise `null` |

Each finding has `title`, `detail` and `fix` (sentences for display), `device`
(the MAC address of the only device it slows, or `null`), `settings` (what to
give `twinfi config --set` to do something about it, such as `{"band": "a"}`;
`{}` if that can't) and `cause`: `paused`, `data-cap`, `limit`, `weak-wifi`
(this computer's own connection), `shared-radio` (one card does both jobs),
`weak-device`, `band`, `width` or `crowded`; and with `--speed` `slow-internet`
`slow-link` (the Wi-Fi to a device) or `no-speed` (the internet connection
could not be measured). More causes may be added.

## `twinfi start --json`

```json
{"hotspot": { "...": "same object as status.hotspot" }, "method": "hostapd"}
```

## Exit codes

| Code | Meaning |
| ---- | ------- |
| 0    | Success |
| 1    | Failed (hardware, setup or other error; message on stderr) |
| 2    | Invalid arguments or configuration value |
| 3    | Hotspot already running (`start`), or not running (`status --check`) |
| 4    | Needs root |
| 130  | Interrupted |
