# Runtime tests

The other tests fake every system call. These run the real hotspot: twinfi
starts hostapd, dnsmasq and NAT on a virtual WiFi radio of the kernel's
`mac80211_hwsim` driver, and "phones" (more virtual radios, each in a network
namespace of its own) join it with wpa_supplicant, get addresses and reach a
fake internet behind a veth pair. CI runs them on every pull request
(`.github/workflows/runtime.yml`).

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

## Running them

On a Linux computer with root, systemd, and the `mac80211_hwsim` module (on
Ubuntu in `linux-modules-extra-$(uname -r)`, which setup.sh installs if it's
missing). The tests move `/etc/twinfi` and `/var/lib/twinfi` aside and put
them back at the end; they refuse to run while a hotspot is running. On
Debian or Ubuntu:

```bash
sudo apt-get install hostapd dnsmasq-base wpasupplicant iw nftables iptables iproute2 curl busybox bind9-dnsutils
python3 -m venv .venv && .venv/bin/pip install -e .
sudo tests/runtime/setup.sh
sudo TWINFI_RUNTIME=1 .venv/bin/python -m unittest -v tests.runtime.test_hotspot_runtime
sudo tests/runtime/teardown.sh
```

`setup.sh` builds the lab: three hwsim radios (one stays in the root
namespace for twinfi, two go to the namespaces `twinfi-phone1` and
`twinfi-phone2`), the uplink `twinfi-up` to the namespace `twinfi-inet`, where
`echo_server.py` answers on 203.0.113.10 and 2001:db8:203::10 port 8080 with
the address a request came from, and an `/etc/hosts` entry for
`internet.twinfi.test` that the hotspot's DNS answers. It writes what the tests
need to `/run/twinfi-runtime/env`, next to the phones' wpa_supplicant logs.
NetworkManager, if it runs, is told to leave the radios alone.
`teardown.sh` removes it all and unloads hwsim.

Without `TWINFI_RUNTIME=1` every test here is skipped, so `make check` and the
CI test job pass over them. With it, a missing lab or no root is an error.
