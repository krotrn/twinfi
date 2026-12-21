"""IPv6 for the hotspot's devices (hostapd and Wi-Fi Direct modes).

Devices get addresses in a unique local /64 (fd00::/8, RFC 4193) by router
advertisements from dnsmasq, and their traffic is masqueraded (NAT66) to
the computer's own IPv6 address, like IPv4. A unique local prefix works
whatever the uplink hands out: no prefix delegation is needed.

The prefix is made from /etc/machine-id, so it stays the same from one
start to the next and devices keep their addresses.

Forwarding is turned on for IPv6 (all interfaces). The kernel then ignores
router advertisements on an interface whose accept_ra is 1, and this
computer would lose its own IPv6 address and route when they expire: such
uplinks get accept_ra=2 while the hotspot runs. NetworkManager and
systemd-networkd handle advertisements themselves and aren't affected.

:func:`share` returns what it did, which :func:`unshare` undoes exactly.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import logging
import re
import secrets
from typing import Dict, Iterable, List, Optional, Tuple

from .. import state as state_store
from ..core import fsutil, paths, shell
from ..core.errors import SetupError
from ..schema import Ipv6Record
from . import firewall

logger = logging.getLogger(__name__)

PREFIX_LEN = 64
SUBNETS = range(0x42, 0x4A)  # subnet IDs tried under the machine's /48
COMMENT = firewall.COMMENT

Rule = Tuple[str, str, List[str]]  # (table, chain, iptables arguments)


# ── the prefix ────────────────────────────────────────────────────────────────


def pick(machine_id: Optional[str], in_use: Iterable[ipaddress.IPv6Network]) -> ipaddress.IPv6Network:
    """A unique local /64 for ``machine_id`` (random without one) that overlaps no network in use."""
    seed = ("twinfi:" + machine_id).encode() if machine_id else secrets.token_bytes(16)
    global_id = int.from_bytes(hashlib.sha256(seed).digest()[:5], "big")
    used = list(in_use)
    for subnet_id in SUBNETS:
        net = ipaddress.IPv6Network(((0xFD << 120) | (global_id << 80) | (subnet_id << 64), PREFIX_LEN))
        if not any(net.overlaps(u) for u in used):
            return net
    raise SetupError("Every IPv6 prefix twinfi tries overlaps a network in use.")


def parse_networks(text: str) -> List[ipaddress.IPv6Network]:
    nets = []
    for cidr in re.findall(r"(?<![\w:])([0-9a-fA-F]*:[0-9a-fA-F:]*/\d{1,3})\b", text):
        try:
            net = ipaddress.IPv6Network(cidr, strict=False)
        except ValueError:
            continue
        if net.prefixlen > 0:
            nets.append(net)
    return nets


def networks_in_use() -> List[ipaddress.IPv6Network]:
    addrs = shell.out(["ip", "-6", "-o", "addr", "show"])
    routes = shell.out(["ip", "-6", "route", "show", "table", "all"])
    return parse_networks(addrs + "\n" + routes)


def machine_prefix() -> ipaddress.IPv6Network:
    try:
        machine_id: Optional[str] = paths.MACHINE_ID.read_text(encoding="utf-8").strip() or None
    except OSError:
        machine_id = None
    return pick(machine_id, networks_in_use())


_UNIQUE_LOCAL = ipaddress.IPv6Network("fc00::/7")
PROBE = "2001:4860:4860::8888"  # any address on the IPv6 internet: only looked up, nothing is sent


def uplinks() -> List[str]:
    """The interface this computer sends IPv6 to the internet through, if it has one.

    As the kernel would route it (policy routing and multipath included), and only with a
    global address that isn't unique local to send from: NAT66 sends devices' traffic from it.
    """
    route = shell.run(["ip", "-6", "route", "get", PROBE])
    words = route.stdout.split() if route.ok else []
    if not words or words[0] != PROBE or "dev" not in words or "src" not in words:
        return []  # "unreachable ..." and the like start with the route's type
    dev, src = words[words.index("dev") + 1 :][:1], words[words.index("src") + 1 :][:1]
    try:
        usable = bool(dev and src) and ipaddress.IPv6Address(src[0]) not in _UNIQUE_LOCAL
    except ValueError:
        return []
    return dev if usable and dev != ["lo"] else []


# ── sysctls ───────────────────────────────────────────────────────────────────


def _sysctl(name: str, setting: str) -> str:
    if "/" in name or name in ("", ".", ".."):
        raise FileNotFoundError(f"not an interface: {name!r}")
    return str(paths.IPV6_CONF / name / setting)


def _forwarding() -> str:
    return _sysctl("all", "forwarding")


def _read(path: str) -> Optional[str]:
    try:
        with open(path, encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return None


def _write(path: str, value: str) -> None:
    with open(path, "w", encoding="utf-8") as f:
        f.write(value + "\n")


def _interfaces(ap: str) -> List[str]:
    """The interfaces with IPv6 settings, and "default" (for those to come); not ``ap`` or lo."""
    try:
        names = sorted(entry.name for entry in paths.IPV6_CONF.iterdir() if entry.is_dir())
    except OSError:
        return []
    return [name for name in names if name not in ("all", "lo", ap)]


def _plan_forwarding(ap: str, record: Ipv6Record) -> None:
    """Note in ``record`` the sysctls forwarding changes, as they are now (nothing written yet)."""
    previous = _read(_forwarding()) or ""
    record["forwarding_prev"], record["forwarding_kept"], record["accept_ra_prev"] = previous, {}, {}
    # IPv6 is forwarded only while all/forwarding is 1 (an interface's own doesn't count): if it
    # wasn't, nothing was, and rules keep it so but for the hotspot's traffic. Not a router
    # between this computer's other networks (a VPN, containers), even those that come up later.
    record["fenced"] = previous != "1"
    if previous == "1":
        return
    names = _interfaces(ap)
    own = {name: _read(_sysctl(name, "forwarding")) for name in names}
    # Writing "all" sets every interface's forwarding: those that differed are put back on stop.
    record["forwarding_kept"] = {name: v for name, v in own.items() if v is not None and v != previous}
    # Forwarding interfaces ignore router advertisements unless accept_ra is 2.
    record["accept_ra_prev"] = {name: "1" for name in names if _read(_sysctl(name, "accept_ra")) == "1"}


def _turn_on_forwarding(record: Ipv6Record) -> None:
    """Forwarding on, keeping this computer's own IPv6 (as :func:`_plan_forwarding` noted)."""
    if record.get("forwarding_prev") == "1":
        return
    for name in record.get("accept_ra_prev", {}):
        _write(_sysctl(name, "accept_ra"), "2")
    _write(_forwarding(), "1")


def _restore(record: Ipv6Record) -> None:
    """Put the sysctls :func:`share` changed back, and forget them; never fails."""
    previous = record.get("forwarding_prev", "")
    changes = [("all", "forwarding", previous)] if previous and previous != "1" else []
    changes += [(name, "forwarding", value) for name, value in record.get("forwarding_kept", {}).items()]
    changes += [(name, "accept_ra", value) for name, value in record.get("accept_ra_prev", {}).items()]
    failed = False
    for name, setting, value in changes:
        try:
            _write(_sysctl(name, setting), value)
        except FileNotFoundError:
            pass  # the interface is gone: nothing to put back
        except OSError as exc:
            failed = True
            logger.warning("Could not restore %s %s=%s: %s", name, setting, value, exc)
    if not failed:
        paths.IPV6_SHARED.unlink(missing_ok=True)


# ── what is shared, kept in /run until it's undone ────────────────────────────
#
# The hotspot's state is saved only once it has started: if twinfi is killed before that,
# the next start would take forwarding on and accept_ra=2 for how this computer always is,
# and add the firewall rules a second time. This is how it knows what to undo instead.


def _remember(ap: str, record: Ipv6Record) -> None:
    fsutil.atomic_write(paths.IPV6_SHARED, json.dumps({"ap": ap, "record": record}), mode=0o600)


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


def _strings(value: object) -> Dict[str, str]:
    if not isinstance(value, dict):
        return {}
    return {str(k): v for k, v in value.items() if isinstance(v, str)}


def _remembered() -> Optional[Tuple[str, Ipv6Record]]:
    """The interface and record of the last share, if it hasn't been undone."""
    try:
        data = json.loads(paths.IPV6_SHARED.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    raw = data.get("record") if isinstance(data, dict) else None
    if not isinstance(raw, dict) or not _text(data.get("ap")):
        return None
    record: Ipv6Record = {
        "prefix": _text(raw.get("prefix")),
        "gateway": _text(raw.get("gateway")),
        "backend": _text(raw.get("backend")),
        "isolated": raw.get("isolated") is True,
        "forwarding_prev": _text(raw.get("forwarding_prev")),
        "forwarding_kept": _strings(raw.get("forwarding_kept")),
        "accept_ra_prev": _strings(raw.get("accept_ra_prev")),
        "fenced": raw.get("fenced") is True,
    }
    return _text(data.get("ap")), record


def clean_up() -> None:
    """Undo what a share that was never stopped (twinfi was killed) left behind; never fails."""
    if state_store.damaged():
        return  # it may be a hotspot that still runs (as reap_stale leaves it)
    left = _remembered()
    if left:
        logger.info("Undoing the IPv6 sharing a run that didn't stop left on %s.", left[0])
        unshare(*left)


# ── the firewall: NAT66 and forwarding, in the system's own firewall ──────────


def ip6tables_rules(ap: str, prefix: str, isolate: bool, fenced: bool = False) -> List[Rule]:
    tag = ["-m", "comment", "--comment", COMMENT]
    hairpin: List[Rule] = [("filter", "FORWARD", ["-i", ap, "-o", ap, *tag, "-j", "DROP"])] if isolate else []
    # Each rule is inserted first, so the last listed comes first in the chain.
    return [
        ("nat", "POSTROUTING", ["-s", prefix, "!", "-d", prefix, *tag, "-j", "MASQUERADE"]),
        # This computer forwards only for the hotspot (it forwarded nothing before).
        *([("filter", "FORWARD", ["!", "-i", ap, "!", "-o", ap, *tag, "-j", "DROP"])] if fenced else []),
        # Forwarding is on: nothing else may reach the devices (after the accepts below).
        ("filter", "FORWARD", ["-o", ap, *tag, "-j", "DROP"]),
        ("filter", "FORWARD", ["-i", ap, *tag, "-j", "ACCEPT"]),
        ("filter", "FORWARD", ["-o", ap, "-m", "conntrack", "--ctstate", "RELATED,ESTABLISHED", *tag, "-j", "ACCEPT"]),
        # Router solicitations and neighbour discovery, DHCPv6 (DNS servers) and DNS.
        ("filter", "INPUT", ["-i", ap, "-p", "ipv6-icmp", *tag, "-j", "ACCEPT"]),
        ("filter", "INPUT", ["-i", ap, "-p", "udp", "--dport", "547", *tag, "-j", "ACCEPT"]),
        ("filter", "INPUT", ["-i", ap, "-p", "udp", "--dport", "53", *tag, "-j", "ACCEPT"]),
        ("filter", "INPUT", ["-i", ap, "-p", "tcp", "--dport", "53", *tag, "-j", "ACCEPT"]),
        *hairpin,
    ]


def nft_ruleset(ap: str, prefix: str, isolate: bool, fenced: bool = False) -> str:
    hairpin = f'iifname "{ap}" oifname "{ap}" drop\n        ' if isolate else ""
    fence = f'\n        iifname != "{ap}" oifname != "{ap}" drop' if fenced else ""
    table = firewall.NftablesBackend.TABLE
    return f"""table ip6 {table}
delete table ip6 {table}
table ip6 {table} {{
    chain postrouting {{
        type nat hook postrouting priority srcnat; policy accept;
        ip6 saddr {prefix} ip6 daddr != {prefix} masquerade
    }}
    chain forward {{
        type filter hook forward priority filter - 1; policy accept;
        {hairpin}iifname "{ap}" accept
        oifname "{ap}" ct state established,related accept
        oifname "{ap}" drop{fence}
    }}
}}
"""


def firewalld_rules(ap: str, prefix: str, isolate: bool, fenced: bool = False) -> List[List[str]]:
    """Direct rules (table, chain, priority, arguments); the hotspot's interface is already trusted."""
    hairpin = [["filter", "FORWARD", "0", "-i", ap, "-o", ap, "-j", "DROP"]] if isolate else []
    return [
        ["nat", "POSTROUTING", "0", "-s", prefix, "!", "-d", prefix, "-j", "MASQUERADE"],
        *hairpin,
        ["filter", "FORWARD", "1", "-i", ap, "-j", "ACCEPT"],
        ["filter", "FORWARD", "1", "-o", ap, "-m", "conntrack", "--ctstate", "RELATED,ESTABLISHED", "-j", "ACCEPT"],
        ["filter", "FORWARD", "2", "-o", ap, "-j", "DROP"],  # nothing else may reach the devices
        *([["filter", "FORWARD", "2", "!", "-i", ap, "!", "-o", ap, "-j", "DROP"]] if fenced else []),
    ]


def _add_rules(ap: str, record: Ipv6Record) -> None:
    """Add the rules, or none of them (SetupError)."""
    backend = record.get("backend", "")
    if backend == "nftables":
        ruleset = nft_ruleset(ap, record.get("prefix", ""), record.get("isolated", False), record.get("fenced", False))
        shell.run(["nft", "-f", "-"], input=ruleset).check("Loading the NAT66 rules")
        return
    if backend == "iptables" and not shell.have("ip6tables"):
        raise SetupError("ip6tables is missing (IPv6 needs it next to iptables).")
    added: List[List[str]] = []
    try:
        for argv in _rule_commands(ap, record, "add"):
            shell.run(argv).check("Adding the NAT66 rules")
            added.append(argv)
    except SetupError:
        _remove_rules(ap, record, len(added))
        raise


def _rule_commands(ap: str, record: Ipv6Record, action: str) -> List[List[str]]:
    backend, fenced = record.get("backend", ""), record.get("fenced", False)
    prefix, isolate = record.get("prefix", ""), record.get("isolated", False)
    if backend == "iptables":
        op = ["-I", "{chain}", "1"] if action == "add" else ["-D", "{chain}"]
        return [
            ["ip6tables", "-w", "-t", table, *[o.format(chain=chain) for o in op], *spec]
            for table, chain, spec in ip6tables_rules(ap, prefix, isolate, fenced)
        ]
    if backend == "firewalld":
        return [
            ["firewall-cmd", "--direct", f"--{action}-rule", "ipv6", *rule]
            for rule in firewalld_rules(ap, prefix, isolate, fenced)
        ]
    return []


def _remove_rules(ap: str, record: Ipv6Record, count: Optional[int] = None) -> None:
    """Remove the rules (the first ``count`` added, if given); never fails."""
    if record.get("backend") == "nftables":
        shell.run(["nft", "delete", "table", "ip6", firewall.NftablesBackend.TABLE])
        return
    commands = _rule_commands(ap, record, "remove")
    for argv in reversed(commands if count is None else commands[:count]):
        shell.run(argv)


# ── sharing ───────────────────────────────────────────────────────────────────


def share(ap: str, net: ipaddress.IPv6Network, isolate: bool = False) -> Ipv6Record:
    """Route ``net`` on ``ap`` to the uplinks with NAT66. SetupError, having undone it all, if it can't."""
    clean_up()
    backend = firewall.detect().name
    prefix, gateway = str(net), str(net[1])
    record: Ipv6Record = {"prefix": prefix, "gateway": gateway, "backend": backend, "isolated": isolate}
    try:
        _plan_forwarding(ap, record)
        _remember(ap, record)  # before any change
        _turn_on_forwarding(record)
    except OSError as exc:
        _restore(record)
        raise SetupError(f"Could not turn on IPv6 forwarding: {exc}") from exc
    try:
        _add_rules(ap, record)
    except SetupError:
        _restore(record)
        raise
    # replace: an address a crashed run left behind is no error
    result = shell.run(["ip", "-6", "addr", "replace", f"{gateway}/{net.prefixlen}", "dev", ap, "nodad"])
    if not result.ok:
        _remove_rules(ap, record)
        _restore(record)
        result.check(f"Assigning {gateway} to {ap}")
    return record


def unshare(ap: str, record: Ipv6Record) -> None:
    """Undo :func:`share`. Never fails on a damaged record: stop must always finish."""
    left = _remembered()
    if left:  # what was really done, should the state have been saved without it
        ap, record = left
    if not record:
        return
    prefix, gateway = record.get("prefix", ""), record.get("gateway", "")
    if gateway and prefix:
        shell.run(["ip", "-6", "addr", "del", f"{gateway}/{prefix.rsplit('/', 1)[-1]}", "dev", ap])
    backend = record.get("backend", "")
    if backend in firewall.BACKENDS and prefix:
        _remove_rules(ap, record)
    elif backend:
        logger.warning("The hotspot's IPv6 record names no known firewall (%r); its rules may remain.", backend)
    _restore(record)
