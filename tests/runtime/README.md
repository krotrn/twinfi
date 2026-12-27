# Runtime tests

The other tests fake every system call. These run the real hotspot: twinfi
starts hostapd, dnsmasq and NAT on a virtual WiFi radio of the kernel's
`mac80211_hwsim` driver, and "phones" (more virtual radios, each in a network
namespace of its own) join it with wpa_supplicant, get addresses and reach a
fake internet behind a veth pair. CI runs them on every pull request
(`.github/workflows/runtime.yml`), in jobs that run at the same time; a new test
class goes into one of them (`tests/unit/test_runtime_jobs.py` checks that). Once a week
(`weekly.yml`) they run on an ARM computer as well.

`test_hotspot_runtime.py`:

| Test | What it checks |
| ---- | -------------- |
| `LabTest` | The lab itself: a phone joins a plain hostapd. If this fails, the environment is broken, not twinfi. |
| `HotspotTest` | A phone joins (WPA2), gets an address and DNS from the hotspot, pings it and reaches the fake internet, which sees this computer's address (NAT); `status` and `clients` list it; `stop` leaves no rule, process, interface, address or changed sysctl. With the iptables and the nftables backend. |
| `SecurityTest` | WPA3 (SAE) and WPA2 phones join the default hotspot; with `security=wpa2`, a WPA3-only phone can't. |
| `BlockTest` | `clients disconnect --block` drops a phone, which can't rejoin, even after the hotspot restarts, until `clients unblock`. |
| `LiveSettingsTest` | A new password, name, security and `metered` reach a running hotspot without a restart; the phone gets the same address again. |
| `PeopleTest` | `people add` gives someone a password that works at once; `people remove` disconnects their phone and keeps it out, and leaves the other phone alone. |
| `GuestNetworkTest` | `guest on` while a phone is connected leaves it alone; a guest reaches the fake internet, but not this computer by any address, the network next to it or the other phone; pausing and blocking hold there; `guest off` leaves the hotspot up. With iptables and with nftables. |
| `IsolationTest` | Two phones reach each other, but not with `isolate=yes`; both reach the internet either way. |
| `Ipv6Test` | `ipv6=yes`: a phone gets an fd00::/8 address and reaches the fake IPv6 internet through NAT66; stop puts forwarding and accept_ra back. |
| `CrashTest` | A start killed with `kill -9` part-way: the next start works and its stop leaves nothing behind. |
| `SpeedLimitTest` | `clients limit` slows a phone's downloads, `unlimit` lifts it. |
| `PauseTest` | `clients pause` takes a phone's internet but not its connection: it can still join again and get an address. `resume` gives it back, a speed limit or not. |

`test_devices_runtime.py`, what the owner decides about devices:

| Test | What it checks |
| ---- | -------------- |
| `SitesTest` | A site blocked for one device or all: also when it asks another DNS server, or an encrypted one. With iptables and with nftables. |
| `GroupsTest` | Pausing a group, or blocking a site for it, holds for its devices only. |
| `DataCapTest` | A device past its data cap is slowed until the cap is raised, and its usage is kept; past the cap for all, the hotspot stops. |
| `TimesTest` | Downtime begins and ends, screen time is used up, a guest pass ends. |
| `WhoMayJoinTest` | Only devices on the allowlist join; a hidden hotspot is joined by name only. |
| `ForwardsTest` | A TCP and a UDP port of this computer lead to a phone, whose address stays the same. With iptables and with nftables. |
| `IdleStopTest` | The hotspot stops when nobody uses it, not before. |

`test_vpn_runtime.py`, with WireGuard and OpenVPN servers in the fake internet, which also records what
reaches it by this computer's own connection:

| Test | What it checks |
| ---- | -------------- |
| `WireGuardTest` | All devices or a chosen one go through the VPN, their DNS too. When it drops, or isn't up yet, nothing of them gets out until it is back. With iptables and with nftables. |
| `VpnFileTest` | A VPN from a WireGuard file, and from an OpenVPN file with a password: real NetworkManager connects it, and again after it drops; deleting it leaves nothing. |

`test_phone_runtime.py`: `PhonePageTest`: an allowed phone logs in to the page, pauses another
phone and lets it go on; another device, a guest and the network outside can't open it.

`test_system_runtime.py`:

| Test | What it checks |
| ---- | -------------- |
| `BootServiceTest` | `twinfi enable`: the service starts the hotspot, brings it back after hostapd is killed, and stops it. |
| `WatcherTest` | A hotspot whose interface is gone comes back. |
| `SleepTest` | Before sleep a hotspot that nothing watches is stopped, and it is back after with its options; a watched one is its watcher's. |
| `ScheduleTest` | The schedule starts and stops the hotspot, also by systemd's timer; `off` leaves none. |
| `BackupTest` | Phones join with the passwords they know after everything was lost and restored. |
| `ReportTest` | A problem report has no names, passwords or addresses. |
| `FirewalldTest` | A hotspot with guests, a blocked site and a forwarded port through firewalld, which is as before after the stop. |

`test_upgrade_runtime.py`: `UpgradeTest`: from the latest release to this version with `install.sh`.
A hotspot stays up through it, is still brought back when its interface goes, and stops whole; names,
blocked devices, the password and the boot service are as before.

`test_package_runtime.py`: `PackageTest`: the package of Debian, Fedora, openSUSE and Arch, in a container that
systemd starts there. Installing it turns nothing on; an update, from the latest release too, brings back the
hotspot that ran, and only that; removing it ends everything but keeps the settings. Together with some of
the tests above it also tries the distribution's own hostapd, dnsmasq and nftables. With a directory that has
the package, and the latest release's in `old/`:
`sudo PACKAGES=DIRECTORY tests/runtime/init/run.sh debian tests.runtime.test_package_runtime`.

`test_soak_runtime.py`: `SoakTest`: phones join, use the hotspot and leave, over and over, for `TWINFI_RT_SOAK`
minutes (default 10; 300 once a week). twinfi, hostapd and dnsmasq may not grow, nor their open files,
the firewall's rules and the files in `/run/twinfi`, and nothing may have started again.

`test_init_runtime.py`: `InitServiceTest`: `twinfi enable` without systemd, with OpenRC on Alpine and
runit on Void. The service starts the hotspot, brings it back, leaves a stopped one alone, and goes
without ending it; pm-utils' sleep hook. `init/run.sh` runs it in a container of the distribution,
which its own init starts and which uses this computer's network and radios (needs Docker, and no lab set up):
`sudo tests/runtime/init/run.sh alpine tests.runtime.test_init_runtime`.

`test_modes_runtime.py`, with this computer on a Wi-Fi network itself:

| Test | What it checks |
| ---- | -------------- |
| `WifiTest` | One card, one channel: the hotspot shares the Wi-Fi's, phones reach the internet through it, and when the router changes its channel both follow. |
| `IwdTest` | The Wi-Fi is joined by iwd, not wpa_supplicant, by itself and for NetworkManager: a hotspot next to it, which neither ends the other. |
| `OwnChannelTest` | A card for two channels (`TWINFI_LAB_CHANNELS=2`): a hotspot on a channel of its own, with hostapd and with Wi-Fi Direct. |
| `FiveGhzTest` | A hotspot on 5 GHz, 20 and 80 MHz wide. |
| `NetworkManagerTest` | NetworkManager's own hotspot, on an interface of its own and on the card itself. |

## Running them

On a Linux computer with root, systemd, and the `mac80211_hwsim` module (on
Ubuntu in `linux-modules-extra-$(uname -r)`, which setup.sh installs if it's
missing). The tests move `/etc/twinfi` and `/var/lib/twinfi` aside and put
them back at the end; they refuse to run while a hotspot is running. On
Debian or Ubuntu:

```bash
sudo apt-get install hostapd dnsmasq-base wpasupplicant iw nftables iptables iproute2 curl busybox bind9-dnsutils
# for the VPN, NetworkManager and firewalld tests (those need them all; they start and stop the services)
sudo apt-get install wireguard-tools conntrack openvpn openssl network-manager network-manager-openvpn firewalld
python3 -m venv .venv && .venv/bin/pip install -e .
sudo tests/runtime/setup.sh
sudo TWINFI_RUNTIME=1 .venv/bin/python -m unittest -v tests.runtime.test_hotspot_runtime
sudo ./install.sh  # the boot service runs the installed twinfi
sudo TWINFI_RUNTIME=1 TWINFI_RT_BIN=/usr/local/bin/twinfi .venv/bin/python -m unittest -v tests.runtime.test_system_runtime
# the update: the latest release's sources in a directory of their own
git worktree add --detach ../twinfi-release "$(git tag --sort=-v:refname | head -n 1)"
sudo TWINFI_RUNTIME=1 TWINFI_RT_BIN=/usr/local/bin/twinfi TWINFI_RT_OLD="$(realpath ../twinfi-release)" \
    .venv/bin/python -m unittest -v tests.runtime.test_upgrade_runtime
sudo tests/runtime/teardown.sh
```

`setup.sh` builds the lab: four hwsim radios (one stays in the root
namespace for twinfi, two go to the namespaces `twinfi-phone1` and
`twinfi-phone2`, one to `twinfi-inet` as the router of a Wi-Fi network), the uplink `twinfi-up` to the namespace `twinfi-inet`, where
`echo_server.py` answers on 203.0.113.10 and 2001:db8:203::10 port 8080 with
the address a request came from, and a DNS server on 203.0.113.53, and an `/etc/hosts` entry for
`internet.twinfi.test` that the hotspot's DNS answers. It writes what the tests
need to `/run/twinfi-runtime/env`, next to the phones' wpa_supplicant logs.
NetworkManager, if it runs, is told to leave the radios alone.
`teardown.sh` removes it all and unloads hwsim.

Without `TWINFI_RUNTIME=1` every test here is skipped, so `make check` and the
CI test job pass over them. With it, a missing lab or no root is an error.
