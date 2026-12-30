"""Shared test helpers: isolated paths, a scriptable fake shell, fixtures."""

from __future__ import annotations

import tempfile
import unittest
import unittest.mock as mock
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Dict, List, Optional, Protocol, Sequence, Tuple, Union

from twinfi_cli.core import paths, shell
from twinfi_cli.schema import problems
from twinfi_cli.state import HotspotState

if TYPE_CHECKING:
    from jeepney import Message

FIXTURES = Path(__file__).parent / "fixtures"


class Patcher(Protocol):
    """What :func:`start_patch` needs of a ``mock.patch(...)``."""

    def start(self) -> object:
        """Apply the patch."""

    def stop(self) -> object:
        """Undo it."""


def start_patch(testcase: unittest.TestCase, patcher: Patcher) -> None:
    """Start ``patcher`` (``mock.patch(...)``) for the rest of the test."""
    patcher.start()
    testcase.addCleanup(patcher.stop)


def fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def isolate_paths(testcase: unittest.TestCase, root: Optional[Path] = None) -> Path:
    """Point every twinfi path into a fresh temp dir for the duration of the test."""
    if root is None:
        tmp = tempfile.TemporaryDirectory()
        testcase.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
    etc, run = root / "etc", root / "run"
    values = {
        "CONFIG_DIR": etc,
        "CONFIG_PATH": etc / "config.json",
        "SECRETS_PATH": etc / "secrets.json",
        "PEOPLE_PATH": etc / "people.json",
        "GUESTS_PATH": etc / "guests.json",
        "VPN_DIR": etc / "vpn",
        "BEFORE_RESTORE": etc / "before-restore.json",
        "POLKIT_POLICY": root / "polkit" / "twinfi.policy",
        "POLKIT_RULES": root / "polkit" / "rules.d",
        "POLKIT_OLD_RULES": root / "polkit" / "localauthority",
        "NO_PASSWORD": etc / "no-password.json",
        "PHONE_PATH": etc / "phone.json",
        "PHONE_PASSWORD": etc / "phone-password.json",
        "PHONE_CERTIFICATE": etc / "phone.pem",
        "RUN_DIR": run,
        "PHONE_RUNNING": run / "phone.json",
        "PHONE_PORT_SHARED": run / "phone-port.json",
        "STATE_PATH": run / "state.json",
        "JOIN_PATH": run / "join.json",
        "KEEP_MARKER": run / "keep-hotspot",
        "IDLE_SINCE": run / "idle-since",
        "USAGE": run / "usage.json",
        "CAP_DAY": run / "cap-day.json",
        "HISTORY_PENDING": run / "history-pending.json",
        "IPV6_SHARED": run / "ipv6-shared.json",
        "FIREWALL_SHARED": run / "firewall-shared.json",
        "SITES_SHARED": run / "sites-shared.json",
        "FORWARDS_SHARED": run / "forwards-shared.json",
        "GUEST_SHARED": run / "guest-shared.json",
        "VPN_SHARED": run / "vpn-shared.json",
        "VPN_DNSMASQ_CONF": run / "dnsmasq-vpn.conf",
        "VPN_DNSMASQ_PID": run / "dnsmasq-vpn.pid",
        "HAD_WALL": etc / "had-wall",
        "GUEST_HOSTAPD_CONF": run / "guest-hostapd.conf",
        "GUEST_HOSTAPD_PID": run / "guest-hostapd.pid",
        "GUEST_DNSMASQ_CONF": run / "guest-dnsmasq.conf",
        "GUEST_DNSMASQ_PID": run / "guest-dnsmasq.pid",
        "GUEST_LEASES": run / "guest-dnsmasq.leases",
        "PROC_NET": root / "proc-net",
        "HISTORY_LOCK": run / "history.lock",
        "PHONE_LOCK": run / "phone.lock",
        "DATA_DIR": root / "lib",
        "HISTORY": root / "lib" / "history.json",
        "SCREEN_TIME": root / "lib" / "screen-time.json",
        "AD_LIST": root / "lib" / "ads.txt",
        "SYSTEMD_UNIT_DIR": root / "systemd",
        "NIXOS": root / "NIXOS",
        "NIX_STORE": root / "nix" / "store",
        "NIX_PROFILE": root / "nix" / "profiles" / "default",
        "LOCK_PATH": run / "lock",
        "RESUME_MARKER": run / "resume-pending",
        "STOP_REQUEST": run / "stop-requested",
        "HOSTAPD_CONF": run / "hostapd.conf",
        "HOSTAPD_ACCEPT": run / "hostapd.accept",
        "HOSTAPD_DENY": run / "hostapd.deny",
        "HOSTAPD_PSKS": run / "hostapd.psks",
        "PEOPLE_SEEN": run / "people-seen.json",
        "HOSTAPD_CTRL_DIR": run / "hostapd",
        "HOSTAPD_CLIENT_DIR": run / "hostapd-cli",
        "HOSTAPD_PID": run / "hostapd.pid",
        "DNSMASQ_CONF": run / "dnsmasq.conf",
        "DNSMASQ_PID": run / "dnsmasq.pid",
        "DNSMASQ_LEASES": run / "dnsmasq.leases",
        "WPA_CTRL_DIR": run / "wpa_supplicant",
        "NM_KEYFILE_DIR": root / "nm-saved",
        "NM_RUNTIME_KEYFILE_DIR": run / "NetworkManager",
        "NM_RUNTIME_CONF_DIR": run / "NetworkManager-conf.d",
        "NETWORKD_RUNTIME_DIR": run / "systemd-network",
        "LOG_PATH": root / "twinfi.log",
        "LEGACY_CONFIG_DIR": root / "etc-apsta",
        "LEGACY_RUN_DIR": root / "run-apsta",
        "SYSFS_NET": root / "sys" / "class" / "net",
        "IP_FORWARD": root / "ip_forward",
        "IPV4_CONF": root / "ipv4-conf",
        "IPV6_CONF": root / "ipv6-conf",
        "SELINUX_DIR": root / "selinux",
        "MACHINE_ID": etc / "machine-id",
        "RESOLV_CONF": etc / "resolv.conf",
    }
    # A path added to core/paths.py but not here would be the real one: tests would write /run.
    for name in dir(paths):
        value = getattr(paths, name)
        kept = isinstance(value, Path) and any(
            value.is_relative_to(d) for d in (paths.CONFIG_DIR, paths.RUN_DIR, paths.DATA_DIR)
        )
        if kept and name not in values:
            raise AssertionError(f"isolate_paths doesn't move paths.{name}")
    values["SYSFS_NET"].mkdir(parents=True, exist_ok=True)
    values["IP_FORWARD"].write_text("0\n")
    (values["IPV6_CONF"] / "all").mkdir(parents=True, exist_ok=True)
    (values["IPV6_CONF"] / "all" / "forwarding").write_text("0\n")
    for name, value in values.items():
        start_patch(testcase, mock.patch.object(paths, name, value))
    # The apsta migration runs before every root command; keep it off the real system.
    from twinfi_cli import legacy

    old = root / "legacy"
    legacy_paths: Dict[str, object] = {
        "SYSTEMD_LOCAL_UNIT": old / "apsta.service",
        "SYSTEMD_WANTS_LINK": old / "wants" / "apsta.service",
        "OPENRC_SCRIPT": old / "init.d" / "apsta",
        "RUNIT_DIR": old / "sv" / "apsta",
        "STRAY_FILES": (old / "apsta-sleep",),
    }
    for name, legacy_path in legacy_paths.items():
        start_patch(testcase, mock.patch.object(legacy, name, legacy_path))
    start_patch(testcase, mock.patch.object(paths, "PACMAN_CONF", old / "pacman.conf"))
    # Never reach the real system bus (a developer's wpa_supplicant) from tests.
    start_patch(testcase, mock.patch("twinfi_cli.net.wpa.dbus_available", return_value=False))
    # Nor the host's systemd: a stop or start with no hotspot stops what a killed start
    # left, and the transient units it would stop are the developer's own hotspot's.
    start_patch(testcase, mock.patch.dict("os.environ", {"TWINFI_SUPERVISOR": "pidfile"}))
    return root


Response = Union[shell.Result, Callable[[List[str]], shell.Result]]


class FakeShell:
    """Replaces ``shell.run``: answers by argv prefix and records every call."""

    def __init__(self, tools: Sequence[str] = ()):
        self.calls: List[List[str]] = []
        self.inputs: List[Optional[str]] = []
        self._rules: List[Tuple[List[str], Optional[Callable[[List[str]], shell.Result]], int, str, str]] = []
        self.tools = set(tools)

    def on(
        self,
        *prefix: str,
        stdout: str = "",
        rc: int = 0,
        stderr: str = "",
        fn: Optional[Callable[[List[str]], shell.Result]] = None,
    ) -> FakeShell:
        self._rules.append((list(prefix), fn, rc, stdout, stderr))
        return self

    def __call__(
        self,
        argv: Sequence[object],
        input: Optional[str] = None,
        timeout: Optional[float] = None,
        daemonizes: bool = False,
    ) -> shell.Result:
        args = [str(a) for a in argv]
        self.calls.append(args)
        self.inputs.append(input)
        for prefix, fn, rc, stdout, stderr in reversed(self._rules):
            if args[: len(prefix)] == prefix:
                if fn is not None:
                    return fn(args)
                return shell.Result(args, rc, stdout, stderr)
        return shell.Result(args, 0, "", "")

    def install(self, testcase: unittest.TestCase) -> FakeShell:
        for target, value in (
            ("twinfi_cli.core.shell.run", self),
            ("twinfi_cli.core.shell.which", lambda name: f"/usr/bin/{name}" if name in self.tools else None),
        ):
            start_patch(testcase, mock.patch(target, value))
        return self

    def called(self, *prefix: str) -> bool:
        return any(c[: len(prefix)] == list(prefix) for c in self.calls)

    def matching(self, *prefix: str) -> List[List[str]]:
        return [c for c in self.calls if c[: len(prefix)] == list(prefix)]


def as_root(testcase: unittest.TestCase) -> None:
    start_patch(testcase, mock.patch("os.geteuid", return_value=0))


class FakeWpaSupplicant:
    """A wpa_supplicant control socket on a thread: records commands, answers via ``handler``.

    ``handler(command) -> reply``; the default (:meth:`default`) keeps network
    blocks like wpa_supplicant does, including the copy it stores of a
    persistent group when the group starts. ``networks`` maps id -> settings.
    """

    def __init__(self, path: Path, handler: Optional[Callable[[str], Optional[str]]] = None):
        import socket
        import threading

        self.path = path
        self.commands: List[str] = []
        self.handler = handler or self.default
        self.networks: Dict[int, Dict[str, Union[str, bool]]] = {}
        path.parent.mkdir(parents=True, exist_ok=True)
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        self.sock.bind(str(path))
        self.sock.settimeout(0.2)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _new_id(self) -> int:
        return max(self.networks, default=-1) + 1  # what wpa_supplicant does too

    def default(self, command: str) -> str:
        verb, _, rest = command.partition(" ")
        args = rest.split()
        if verb == "ADD_NETWORK":
            net_id = self._new_id()
            self.networks[net_id] = {}
            return f"{net_id}\n"
        if verb == "SET_NETWORK":
            self.networks[int(args[0])][args[1]] = args[2] if len(args) > 2 else ""
        if verb == "P2P_GROUP_ADD":
            # wpa_supplicant records the running group: one copy per name, reused.
            ssid = str(self.networks[int(args[0].split("=")[1])].get("ssid", ""))
            copies = [i for i, n in self.networks.items() if n.get("copy") and n.get("ssid") == ssid]
            if not copies:
                self.networks[self._new_id()] = {"ssid": ssid, "disabled": "2", "copy": True}
        if verb == "LIST_NETWORKS":
            lines = ["network id / ssid / bssid / flags"]
            for net_id, n in self.networks.items():
                flags = "[DISABLED][P2P-PERSISTENT]" if n.get("disabled") == "2" else ""
                lines.append(f"{net_id}\t{bytes.fromhex(str(n.get('ssid', ''))).decode()}\tany\t{flags}")
            return "\n".join(lines) + "\n"
        if verb == "GET_NETWORK":
            return f'"{bytes.fromhex(str(self.networks[int(args[0])].get("ssid", ""))).decode()}"\n'
        if verb == "REMOVE_NETWORK":
            return "OK\n" if self.networks.pop(int(args[0]), None) is not None else "FAIL\n"
        return "OK\n"

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                data, addr = self.sock.recvfrom(4096)
            except OSError:
                continue
            command = data.decode()
            self.commands.append(command)
            try:
                reply = self.handler(command)
            except (KeyError, ValueError, IndexError):
                reply = "FAIL\n"  # e.g. an unknown network id, as wpa_supplicant answers
            if reply is not None:
                self.sock.sendto(reply.encode(), addr)

    def close(self) -> None:
        self._stop.set()
        self._thread.join()
        self.sock.close()

    def install(self, testcase: unittest.TestCase) -> FakeWpaSupplicant:
        testcase.addCleanup(self.close)
        return self


# A D-Bus method call's arguments, and FakeBus's answer: (signature, reply
# arguments), or ("error", error name).
Body = Tuple[object, ...]
BusReply = Tuple[str, Union[Body, str]]
BusHandler = Callable[[str, str, Body], BusReply]


def variant(props: object, key: str) -> object:
    """The value of ``props[key]``, a D-Bus variant (signature, value) in a dict of properties."""
    assert isinstance(props, dict)
    entry = props[key]
    assert isinstance(entry, tuple) and len(entry) == 2
    return entry[1]


class FakeBus:
    """Stands in for a jeepney connection to wpa_supplicant's D-Bus API.

    ``handler(path, member, body)`` returns ``(signature, body)`` for a reply
    or ``("error", name)`` for a D-Bus error; the default plays a well-behaved
    wpa_supplicant. Every call is recorded as ``(path, member, body)``.
    """

    ROOT = "/fi/w1/wpa_supplicant1"

    def __init__(self, handler: Optional[BusHandler] = None):
        self.calls: List[Tuple[str, str, Body]] = []
        self.handler: BusHandler = handler or self.default
        self.interfaces: Dict[str, int] = {}
        self.groups: Dict[str, str] = {}  # persistent group path -> ssid as wpa_supplicant reports it ('"name"')
        self._next_group = 0

    def iface_path(self, name: str) -> str:
        return f"{self.ROOT}/Interfaces/{self.interfaces.setdefault(name, len(self.interfaces))}"

    def _add_group(self, iface: str, ssid: str) -> str:
        group = f"{iface}/PersistentGroups/{self._next_group}"
        self._next_group += 1
        self.groups[group] = ssid
        return group

    def default(self, path: str, member: str, body: Body) -> BusReply:
        if member == "GetInterface":
            return "o", (self.iface_path(str(body[0])),)
        if member == "AddPersistentGroup":
            ssid = variant(body[0], "ssid")
            assert isinstance(ssid, bytes)
            return "o", (self._add_group(path, f'"{ssid.decode()}"'),)
        if member == "GroupAdd":
            # Like wpa_supplicant: store a copy of the running group, one per name.
            ssid = self.groups[str(variant(body[0], "persistent_group_object"))]
            if list(self.groups.values()).count(ssid) < 2:
                self._add_group(path, ssid)
        if member == "RemovePersistentGroup" and self.groups.pop(str(body[0]), None) is None:
            return "error", "fi.w1.wpa_supplicant1.PersistentGroupUnknown"
        if member == "Get" and body[1] == "PersistentGroups":
            return "v", (("ao", list(self.groups)),)
        if member == "Get" and body[1] == "Properties":
            return "v", (("a{sv}", {"ssid": ("s", self.groups[path]), "mode": ("s", "3")}),)
        return "", ()

    def send_and_get_reply(self, msg: Message, timeout: Optional[float] = None) -> Message:
        from jeepney import new_error, new_method_return
        from jeepney.low_level import HeaderFields

        path, member = str(msg.header.fields[HeaderFields.path]), str(msg.header.fields[HeaderFields.member])
        body = tuple(msg.body)
        self.calls.append((path, member, body))
        signature, reply = self.handler(path, member, body)
        if signature == "error":
            return new_error(msg, str(reply), "s", ("refused",))
        assert isinstance(reply, tuple)
        return new_method_return(msg, signature or None, reply)

    def close(self) -> None:
        pass

    def members(self) -> List[str]:
        return [member for _, member, _ in self.calls]

    def install(self, testcase: unittest.TestCase) -> FakeBus:
        for target, value in (
            ("twinfi_cli.net.wpa._connect", lambda: self),
            ("twinfi_cli.net.wpa.dbus_available", lambda: True),
        ):
            start_patch(testcase, mock.patch(target, value))
        return self


def schema_errors(value: object, expected: object) -> List[str]:
    """Where ``value`` doesn't match ``expected``, missing and undeclared keys included."""
    return problems(value, expected, strict=True)


def make_state(**changes: object) -> HotspotState:
    """A hostapd-style hotspot state on wlo1, channel 6, with ``changes``, checked like the state file."""
    base: Dict[str, object] = {
        "method": "hostapd",
        "base_interface": "wlo1",
        "ap_interface": "wlo1_ap",
        "ssid": "S",
        "channel": 6,
        "band": "bg",
        "same_channel_required": True,
    }
    unknown = set(changes) - set(HotspotState.__dataclass_fields__)
    assert not unknown, f"not HotspotState fields: {sorted(unknown)}"
    return HotspotState.from_dict({**base, **changes})
