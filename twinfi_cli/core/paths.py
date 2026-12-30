"""Every filesystem location twinfi touches, in one place.

Configuration is persistent and lives in /etc. Runtime state lives in /run,
which is a tmpfs: a reboot or crash can never leave a stale "hotspot is
running" record behind. Environment overrides exist for tests and packaging.

Always reference these as ``paths.NAME`` (not ``from paths import NAME``) so
tests can patch them in one place.
"""

from __future__ import annotations

import os
from pathlib import Path


def _env(name: str, default: str) -> Path:
    return Path(os.environ.get(name, default))


# Persistent configuration (root-owned). config.json is world-readable so the
# GUI and `twinfi status` work unprivileged; passwords live in secrets.json (0600).
CONFIG_DIR = _env("TWINFI_CONFIG_DIR", "/etc/twinfi")
# Kept across reboots, but not settings: what devices used, day by day.
DATA_DIR = _env("TWINFI_DATA_DIR", "/var/lib/twinfi")
HISTORY = DATA_DIR / "history.json"
SCREEN_TIME = DATA_DIR / "screen-time.json"  # the watcher: how long devices with a screen time used today
AD_LIST = DATA_DIR / "ads.txt"  # the names twinfi sites ads downloaded
CONFIG_PATH = CONFIG_DIR / "config.json"
SECRETS_PATH = CONFIG_DIR / "secrets.json"
PEOPLE_PATH = CONFIG_DIR / "people.json"  # people's own passwords, root only
GUESTS_PATH = CONFIG_DIR / "guests.json"  # the guest networks' names and passwords, root only
PHONE_PATH = CONFIG_DIR / "phone.json"  # which phones may open the page that controls the hotspot
PHONE_PASSWORD = CONFIG_DIR / "phone-password.json"  # what its password is checked with, root only
PHONE_CERTIFICATE = CONFIG_DIR / "phone.pem"  # its certificate and key, root only
POLKIT_POLICY = Path("/usr/share/polkit-1/actions/com.github.twinfi.policy")
POLKIT_RULES = Path("/etc/polkit-1/rules.d")
POLKIT_OLD_RULES = Path("/etc/polkit-1/localauthority")  # 0.105's (Ubuntu 22.04), which reads no .rules
NO_PASSWORD = CONFIG_DIR / "no-password.json"  # who does everyday actions without a password
VPN_DIR = CONFIG_DIR / "vpn"  # the VPNs made from a file: NAME.json, and NAME/ for root only
BEFORE_RESTORE = CONFIG_DIR / "before-restore.json"  # a backup of the settings `twinfi restore` replaced, root only
# The last hotspot kept devices to a VPN: none starts by itself without its settings, also after a reboot.
HAD_WALL = CONFIG_DIR / "had-wall"

# Volatile runtime state (tmpfs).
RUN_DIR = _env("TWINFI_RUN_DIR", "/run/twinfi")
STATE_PATH = RUN_DIR / "state.json"
JOIN_PATH = RUN_DIR / "join.json"  # 0600: name and password of the running network
LOCK_PATH = RUN_DIR / "lock"
RESUME_MARKER = RUN_DIR / "resume-pending"
STOP_REQUEST = RUN_DIR / "stop-requested"  # `twinfi stop` ran: watchers must not restart the hotspot
KEEP_MARKER = RUN_DIR / "keep-hotspot"  # `twinfi disable`: the stopping service leaves the hotspot up
IDLE_SINCE = RUN_DIR / "idle-since"  # the watcher: when the hotspot last had no device (idle_stop)
USAGE = RUN_DIR / "usage.json"  # the watcher: data each device used since the start (data_cap)
# The watcher: history counted since it last saved HISTORY (cheap to write often; kept across hotspots).
HISTORY_PENDING = RUN_DIR / "history-pending.json"
IPV6_SHARED = RUN_DIR / "ipv6-shared.json"  # what IPv6 sharing changed, until it's put back (survives a crash)
FIREWALL_SHARED = RUN_DIR / "firewall-shared.json"  # the same for the IPv4 NAT rules and forwarding
SITES_SHARED = RUN_DIR / "sites-shared.json"  # DNS rules and resolvers of net/sitefilter.py
FORWARDS_SHARED = RUN_DIR / "forwards-shared.json"  # the same for the ports forwarded to devices
GUEST_SHARED = RUN_DIR / "guest-shared.json"  # the guest network's interface and rules
PHONE_RUNNING = RUN_DIR / "phone.json"  # the page for phones: whose hotspot it is for, or why it isn't there
PHONE_PORT_SHARED = RUN_DIR / "phone-port.json"  # the rule that lets phones reach it
VPN_SHARED = RUN_DIR / "vpn-shared.json"  # the rules and routes of net/vpnwall.py; world-readable, for status
VPN_DNSMASQ_CONF = RUN_DIR / "dnsmasq-vpn.conf"
VPN_DNSMASQ_PID = RUN_DIR / "dnsmasq-vpn.pid"
HISTORY_LOCK = RUN_DIR / "history.lock"  # held by the one watcher that keeps the history
PHONE_LOCK = RUN_DIR / "phone.lock"  # held by the one page for phones, of whichever watcher started it first
CAP_DAY = RUN_DIR / "cap-day.json"  # the watcher: where today began in usage.json (data_cap_period=daily)
SYSTEMD_UNIT_DIR = Path("/etc/systemd/system")  # the schedule's timers
HOSTAPD_CONF = RUN_DIR / "hostapd.conf"
HOSTAPD_ACCEPT = RUN_DIR / "hostapd.accept"  # MAC allowlist
HOSTAPD_DENY = RUN_DIR / "hostapd.deny"  # devices blocked before a restart
HOSTAPD_PSKS = RUN_DIR / "hostapd.psks"  # people's own keys, root only
PEOPLE_SEEN = RUN_DIR / "people-seen.json"  # MAC -> whose password it joined with
HOSTAPD_CTRL_DIR = RUN_DIR / "hostapd"
HOSTAPD_CLIENT_DIR = RUN_DIR / "hostapd-cli"  # the sockets on which hostapd_cli gets its answers
HOSTAPD_PID = RUN_DIR / "hostapd.pid"
DNSMASQ_CONF = RUN_DIR / "dnsmasq.conf"
DNSMASQ_PID = RUN_DIR / "dnsmasq.pid"
DNSMASQ_LEASES = RUN_DIR / "dnsmasq.leases"
# The guest network's own
GUEST_HOSTAPD_CONF = RUN_DIR / "guest-hostapd.conf"
GUEST_HOSTAPD_PID = RUN_DIR / "guest-hostapd.pid"
GUEST_DNSMASQ_CONF = RUN_DIR / "guest-dnsmasq.conf"
GUEST_DNSMASQ_PID = RUN_DIR / "guest-dnsmasq.pid"
GUEST_LEASES = RUN_DIR / "guest-dnsmasq.leases"

# wpa_supplicant's control sockets (NetworkManager starts it with -O here).
WPA_CTRL_DIR = _env("TWINFI_WPA_CTRL_DIR", "/run/wpa_supplicant")

NIXOS = Path("/etc/NIXOS")  # there on NixOS, whose configuration writes /etc/systemd/system
NIX_STORE = Path("/nix/store")
NIX_PROFILE = Path("/nix/var/nix/profiles/default")  # of the whole computer: root's


def nm_run_dir(nixos: bool) -> str:
    """NetworkManager loads a keyfile only by the path it was built with: NixOS's says /var/run."""
    return "/var/run/NetworkManager" if nixos else "/run/NetworkManager"


# NetworkManager reads volatile keyfiles from /run too, so nmcli-mode
# connections disappear on reboot instead of accumulating in /etc.
NM_RUNTIME_KEYFILE_DIR = _env("TWINFI_NM_KEYFILE_DIR", f"{nm_run_dir(NIXOS.exists())}/system-connections")
# The connections that stay across reboots, which NetworkManager keeps here everywhere.
NM_KEYFILE_DIR = _env("TWINFI_NM_SAVED_DIR", "/etc/NetworkManager/system-connections")
NM_RUNTIME_CONF_DIR = _env("TWINFI_NM_CONF_DIR", "/run/NetworkManager/conf.d")
NETWORKD_RUNTIME_DIR = _env("TWINFI_NETWORKD_DIR", "/run/systemd/network")

LOG_PATH = _env("TWINFI_LOG_PATH", "/var/log/twinfi.log")

# Where twinfi kept its files while it was called apsta (until 0.13).
LEGACY_CONFIG_DIR = _env("TWINFI_LEGACY_CONFIG_DIR", "/etc/apsta")
LEGACY_RUN_DIR = _env("TWINFI_LEGACY_RUN_DIR", "/run/apsta")

# Kernel interfaces (overridable so integration tests can run without hardware).
SYSFS_NET = _env("TWINFI_SYSFS_NET", "/sys/class/net")
IP_FORWARD = _env("TWINFI_IP_FORWARD", "/proc/sys/net/ipv4/ip_forward")
PROC_NET = _env("TWINFI_PROC_NET", "/proc/net")  # tcp, udp: the ports in use
IPV4_CONF = _env("TWINFI_IPV4_CONF", "/proc/sys/net/ipv4/conf")  # <iface>/rp_filter
IPV6_CONF = _env("TWINFI_IPV6_CONF", "/proc/sys/net/ipv6/conf")  # <iface>/accept_ra, all/forwarding
SELINUX_DIR = Path("/sys/fs/selinux")  # there where SELinux is on
MACHINE_ID = Path("/etc/machine-id")  # the hotspot's IPv6 prefix is made from it, to stay the same
PACMAN_CONF = Path("/etc/pacman.conf")  # where `update` and `uninstall` find twinfi's repository
RESOLV_CONF = Path("/etc/resolv.conf")  # the host's DNS search domains are passed on to devices


def ensure_run_dir() -> Path:
    """Create the runtime dir: root-writable, world-readable (state has no secrets)."""
    if not RUN_DIR.is_dir():
        RUN_DIR.mkdir(parents=True, exist_ok=True)
        RUN_DIR.chmod(0o755)  # mkdir's mode is cut by the umask: commands read it without root
    return RUN_DIR
