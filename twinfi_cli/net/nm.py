"""NetworkManager integration.

Hotspot connections are written as *volatile keyfiles* under
/run/NetworkManager/system-connections and loaded with ``nmcli connection
load``. Compared with ``nmcli device wifi hotspot ... password X`` this means:

* the password never appears on a command line (visible to every user in ps);
* the connection has a fixed, known name so stop never has to guess;
* nothing accumulates in /etc across reboots.
"""

from __future__ import annotations

import re
import time
import uuid
from pathlib import Path
from typing import Dict, Optional, Tuple

from ..core import fsutil, paths, shell
from ..hw import interfaces
from .channels import Channel

CONNECTION_ID = "twinfi-hotspot"
# NetworkManager makes each Wi-Fi interface it adopts a station, whatever it was, and an access point only
# when the hotspot starts. On a card that has one station at a time, next to the WiFi connection's the new
# interface never comes up: it stays "unavailable", and no connection can be activated on it.
ONE_STATION = "NetworkManager needs a second station interface for this, and the card allows only one"
# connection.metered in a keyfile (0 would be "unknown": follow the computer's own state).
METERED_YES, METERED_NO = 1, 2


def escape(value: str) -> str:
    """Escape a GKeyFile string value."""
    out = value.replace("\\", "\\\\").replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t")
    if out.startswith(" "):
        out = "\\s" + out[1:]
    return out


def render_keyfile(
    *,
    interface: str,
    ssid: str,
    password: str,
    channel: Channel,
    cloned_mac: Optional[str] = None,
    connection_uuid: Optional[str] = None,
    hidden: bool = False,
    width: int = 20,
    metered: bool = False,
    isolate: bool = False,
) -> str:
    # SSIDs are written as a byte list, the keyfile form that needs no escaping.
    ssid_bytes = ";".join(str(b) for b in ssid.encode("utf-8")) + ";"
    lines = [
        "[connection]",
        f"id={CONNECTION_ID}",
        f"uuid={connection_uuid or uuid.uuid4()}",
        "type=wifi",
        f"interface-name={interface}",
        "autoconnect=false",
        # NetworkManager tells Android devices on a metered shared connection, so they save data.
        f"metered={METERED_YES if metered else METERED_NO}",
        "",
        "[wifi]",
        "mode=ap",
        f"ssid={ssid_bytes}",
        f"band={channel.band}",
        f"channel={channel.number}",
    ]
    if width > 20:
        lines.append(f"channel-width={width}")  # NetworkManager < 1.50 ignores it
    if cloned_mac:
        lines.append(f"cloned-mac-address={cloned_mac}")
    if hidden:
        lines.append("hidden=true")
    if isolate:
        lines.append("ap-isolation=1")  # NetworkManager >= 1.28 (see has_ap_isolation)
    lines += [
        "",
        "[wifi-security]",
        "key-mgmt=wpa-psk",
        "proto=rsn;",
        "pairwise=ccmp;",
        "group=ccmp;",
        f"psk={escape(password)}",
        "",
        "[ipv4]",
        "method=shared",
        "",
        "[ipv6]",
        "method=ignore",
        "",
    ]
    return "\n".join(lines)


# The first NetworkManager with wifi.ap-isolation; older ones ignore it, so devices wouldn't be kept apart.
AP_ISOLATION_SINCE = (1, 28)


def version() -> Optional[Tuple[int, int]]:
    """NetworkManager's major and minor version, from ``nmcli --version``; None if unknown."""
    match = re.search(r"(\d+)\.(\d+)", shell.out(["nmcli", "--version"]))
    return (int(match.group(1)), int(match.group(2))) if match else None


def has_ap_isolation() -> bool:
    found = version()
    return found is not None and found >= AP_ISOLATION_SINCE


def computer_metered() -> bool:
    """Is this computer's own connection metered, as NetworkManager judges it (guesses included)?"""
    return shell.out(["nmcli", "-g", "METERED", "general"]).lower().startswith("yes")


def announce_metered(setting: str) -> bool:
    """Should devices be told the hotspot is metered? ``setting`` is the profile's metered value."""
    if setting == "auto":
        return computer_metered()
    return setting == "yes"


def keyfile_path() -> Path:
    return paths.NM_RUNTIME_KEYFILE_DIR / f"{CONNECTION_ID}.nmconnection"


def install_connection(keyfile: str) -> None:
    path = keyfile_path()
    path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    fsutil.atomic_write(path, keyfile, mode=0o600)  # NM refuses world-readable keyfiles
    shell.run(["nmcli", "connection", "load", str(path)]).check("Loading the NetworkManager connection")


def remove_connection() -> None:
    shell.run(["nmcli", "connection", "delete", "id", CONNECTION_ID])
    fsutil.remove(keyfile_path())


def installed_on() -> Optional[str]:
    """The interface of the hotspot connection that :func:`install_connection` left; None without one."""
    try:
        found = re.search(r"^interface-name=(\S+)$", keyfile_path().read_text(encoding="utf-8"), re.MULTILINE)
    except (OSError, UnicodeDecodeError):
        return None
    return found.group(1) if found else None


def up(timeout: int = 30) -> None:
    shell.run(["nmcli", "--wait", str(timeout), "connection", "up", "id", CONNECTION_ID], timeout=timeout + 5).check(
        "Activating the hotspot connection"
    )


def down() -> shell.Result:
    return shell.run(["nmcli", "connection", "down", "id", CONNECTION_ID])


def unmanaged_conf_path() -> Path:
    return paths.NM_RUNTIME_CONF_DIR / "90-twinfi-unmanaged.conf"


def render_unmanaged_conf(*ifaces: str) -> str:
    # "+=" appends to the user's own unmanaged-devices instead of replacing it. An exception in that list, such as
    # Ubuntu Server's "except:type:wifi", overrules what is appended, but not what the device's own section says.
    names = [f"interface-name:{name}" for name in ifaces]
    return (
        "# Written by twinfi while a hotspot runs; removed on stop.\n"
        f"[keyfile]\nunmanaged-devices+={';'.join(names)}\n"
        f"[device-twinfi]\nmatch-device={','.join(names)}\nmanaged=0\n"
    )


def keep_away(*ifaces: str) -> None:
    """Stop NetworkManager (and its wpa_supplicant) from touching ``ifaces``.

    Must run before the interface exists. ``nmcli device set X managed no``
    alone isn't enough: NetworkManager may adopt a new interface first and
    attach wpa_supplicant, which then blocks hostapd ("Match already configured").
    """
    fsutil.atomic_write(unmanaged_conf_path(), render_unmanaged_conf(*ifaces), mode=0o644)
    shell.run(["nmcli", "general", "reload", "conf"])


def release(iface: Optional[str] = None) -> None:
    if unmanaged_conf_path().exists():
        fsutil.remove(unmanaged_conf_path())
        shell.run(["nmcli", "general", "reload", "conf"])


def device_state(iface: str) -> str:
    """NetworkManager's state for ``iface`` (e.g. "30 (disconnected)"), "" if unknown."""
    return shell.out(["nmcli", "-g", "GENERAL.STATE", "device", "show", iface])


def wait_until_available(iface: str, timeout: float = 10.0) -> bool:
    """Wait until NetworkManager manages ``iface`` and could activate a connection on it.

    Right after the interface is created, NetworkManager may still list it as
    unmanaged/unavailable and refuse with "No suitable device found".
    """
    deadline = time.monotonic() + timeout
    while True:
        state = device_state(iface)
        if state and not any(word in state for word in ("unmanaged", "unavailable", "unknown")):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.5)


def set_managed(iface: str, managed: bool) -> shell.Result:
    return shell.run(["nmcli", "device", "set", iface, "managed", "yes" if managed else "no"])


def scan_names(iface: str) -> str:
    """The networks around, also with their names, and which one this computer is connected to."""
    fields = "IN-USE,FREQ,SIGNAL,SSID"
    # In the C locale nmcli writes a "?" for any other character.
    return shell.out(["env", "LC_ALL=C.UTF-8", "nmcli", "-t", "-f", fields, "device", "wifi", "list", "ifname", iface])


def scan(iface: str) -> str:
    return shell.out(["nmcli", "-t", "-f", "FREQ,SIGNAL", "device", "wifi", "list", "ifname", iface])


def joins_by_itself(iface: str) -> Optional[Dict[str, str]]:
    """The Wi-Fi networks NetworkManager would connect ``iface`` to by itself: the UUID of each, by name.
    None are left once the user disconnected it or turned Wi-Fi off. None where NetworkManager has no
    say: it isn't installed, or leaves ``iface`` alone."""
    said = shell.out(["nmcli", "-g", "GENERAL.STATE,GENERAL.REASON,GENERAL.AUTOCONNECT", "device", "show", iface])
    state, reason, autoconnect = (said.splitlines() + ["", "", ""])[:3]
    if not state or state.startswith("10 "):
        return None
    turned_off = state.startswith("20 ") or reason.startswith("39 ") or autoconnect == "no"
    return {} if turned_off else _saved_wifi(iface)


def _saved_wifi(iface: str) -> Dict[str, str]:
    listed = shell.out(["nmcli", "-t", "-f", "UUID,TYPE", "connection", "show"]).splitlines()
    uuids = [line.partition(":")[0] for line in listed if line.endswith(":802-11-wireless")]
    if not uuids:
        return {}
    wifi = "802-11-wireless"
    fields = (
        f"connection.uuid,connection.autoconnect,connection.interface-name,{wifi}.ssid,{wifi}.mode,{wifi}.mac-address"
    )
    cards = ("", interfaces.permanent_mac(iface).lower())  # a connection may be tied to one card's address
    show = ["env", "LC_ALL=C.UTF-8", "nmcli", "-e", "no", "-t", "-f", fields, "connection", "show", *uuids]
    saved: Dict[str, str] = {}
    for block in shell.out(show).split("\n\n"):
        about = {key: value for key, _, value in (line.partition(":") for line in block.splitlines())}
        if (
            about.get("connection.autoconnect") == "yes"
            and about.get("connection.interface-name") in ("", iface)
            and about.get(f"{wifi}.mode") in ("infrastructure", "")
            and about.get(f"{wifi}.mac-address", "").lower() in cards
        ):
            saved.setdefault(about[f"{wifi}.ssid"], about["connection.uuid"])
    return saved


def join_wifi(iface: str, connection_uuid: str) -> None:
    """Have NetworkManager connect ``iface`` now. After a few failed tries it waits minutes by itself."""
    shell.run(["nmcli", "--wait", "0", "connection", "up", "uuid", connection_uuid, "ifname", iface])


def join_any_wifi(iface: str) -> None:
    """Have NetworkManager connect ``iface`` now, to the saved network it finds."""
    shell.run(["nmcli", "--wait", "0", "device", "connect", iface])
