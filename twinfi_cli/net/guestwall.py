"""The wall around the guest network: its devices reach the internet, and nothing else.

Not the hotspot's own devices, nor this computer (but for an address and DNS), nor the networks
this computer is on, nor each other. What a guest may not reach is dropped as it comes in, before
any other rule could let it through: where the drops can't be added, there is no guest network.

By IPv6 they reach nothing at all. The interface is given none (strategies/guest.py), but a program
that configures every interface, as systemd-networkd can, may turn it on again.

What was added is written down in ``paths.GUEST_SHARED`` first, as in :mod:`.forwards`.
"""

from __future__ import annotations

import ipaddress
import json
import logging
from typing import Dict, List, Optional, Tuple

from ..core import fsutil, paths, shell
from ..core.errors import SetupError
from ..schema import GuestWallRecord, conforms
from . import firewall, subnet

logger = logging.getLogger(__name__)

TABLE = "twinfi_guest"  # nftables
# Addresses that aren't the internet's: home and office networks, carriers' and VPNs' (Tailscale), link-local.
PRIVATE = ("10.0.0.0/8", "100.64.0.0/10", "169.254.0.0/16", "172.16.0.0/12", "192.168.0.0/16")

_BOTH = ("udp", "tcp")

Rule = Tuple[str, str, List[str]]  # iptables: table, chain, the rest


def apply(iface: str, network: str, gateway: str, plain_dns: bool) -> None:
    """Put the wall around ``iface``, whose devices get addresses in ``network``; SetupError if it can't be.

    Their DNS always comes here. ``plain_dns``: refuse them encrypted DNS, which would go around
    the blocked sites. A wall that stands already is changed without ever being open.
    """
    before = remembered()
    if before is not None and (before["iface"], before["network"]) != (iface, network):
        clean_up()
        before = None
    if before is not None and before["plain_dns"] == plain_dns and covers_networks():
        return
    known = before["apart"] if before is not None else PRIVATE  # one this computer left stays among them
    record: GuestWallRecord = {
        "backend": before["backend"] if before is not None else firewall.detect().name,
        "iface": iface,
        "network": network,
        "gateway": gateway,
        "apart": list(dict.fromkeys([*known, *_public_networks()])),
        "plain_dns": plain_dns,
    }
    try:
        paths.ensure_run_dir()
        fsutil.atomic_write(paths.GUEST_SHARED, json.dumps(record), mode=0o600)
        _build(record, before)
    except (SetupError, OSError) as exc:
        if before is None:  # else the guest network is still there, and goes first (strategies/guest.py)
            clean_up()
        raise exc if isinstance(exc, SetupError) else SetupError(f"Could not keep guests apart: {exc}") from exc


def covers_networks() -> bool:
    """Does the wall know every network this computer is on now? It may have joined one since."""
    record = remembered()
    return record is None or set(_public_networks()) <= set(record["apart"])


def _public_networks() -> List[str]:
    """The networks this computer is on with public addresses, such as a university's."""
    own = subnet.parse_networks(shell.out(["ip", "-4", "-o", "addr", "show"]))
    known = [ipaddress.IPv4Network(cidr) for cidr in (*PRIVATE, "127.0.0.0/8")]
    return [str(net) for net in ipaddress.collapse_addresses(own) if not any(net.overlaps(k) for k in known)]


def _build(record: GuestWallRecord, before: Optional[GuestWallRecord]) -> None:
    if record["backend"] != "iptables":  # beside firewalld's own tables: what this drops stays dropped
        shell.run(["nft", "-f", "-"], input=_nft_ruleset(record)).check("Keeping guests apart")
        if record["backend"] == "firewalld" and before is None:
            zone, *past_the_fence = _firewalld(record, add=True)
            shell.run(zone).check("firewalld: letting guests out")
            for argv in past_the_fence:
                shell.run(argv)  # fails without iptables, and so did the fence
        return
    if before is None and _has_ipv6():
        if not shell.have("ip6tables"):
            raise SetupError("ip6tables is missing (it keeps guests out of this computer, next to iptables).")
        shell.run(_ipv6_drop("-I", record["iface"])).check("Keeping guests apart")
    old, new = _iptables(before) if before is not None else [], _iptables(record)
    added, removed = [rule for rule in new if rule not in old], [rule for rule in old if rule not in new]
    _change(added, removed).check("Keeping guests apart")


def _ipv6_drop(action: str, iface: str) -> List[str]:
    tag = ["-m", "comment", "--comment", firewall.COMMENT]
    return ["ip6tables", "-w", "-t", "mangle", action, "PREROUTING", *tag, "-i", iface, "-j", "DROP"]


def _change(added: List[Rule], removed: List[Rule]) -> shell.Result:
    """Add and remove iptables rules, each table's all at once; what isn't among them stays as it is."""
    changes: Dict[str, List[str]] = {}
    for table, chain, spec in reversed(added):  # each goes in front of the last
        changes.setdefault(table, []).append(" ".join(["-I", chain, "1", *spec]))
    for table, chain, spec in removed:
        changes.setdefault(table, []).append(" ".join(["-D", chain, *spec]))
    text = "".join("\n".join([f"*{table}", *lines, "COMMIT\n"]) for table, lines in changes.items())
    return shell.run(["iptables-restore", "-w", "--noflush"], input=text)


def clean_up() -> None:
    """Undo :func:`apply`, if it did anything; never fails."""
    record = remembered()
    if record is not None:
        if record["backend"] == "iptables":
            if not _change([], _iptables(record)).ok:
                # Killed while it changed: all it may have had. Removing a rule that isn't there does nothing.
                for table, chain, spec in _iptables({**record, "plain_dns": True}):
                    shell.run(["iptables", "-w", "-t", table, "-D", chain, *spec])
            if _has_ipv6():
                shell.run(_ipv6_drop("-D", record["iface"]))
        else:
            for family in ("ip", "ip6") if _has_ipv6() else ("ip",):
                shell.run(["nft", "delete", "table", family, TABLE])
        if record["backend"] == "firewalld":
            for argv in _firewalld(record, add=False):
                shell.run(argv)
    try:
        fsutil.remove(paths.GUEST_SHARED)
    except OSError as exc:
        logger.warning("Could not remove %s: %s", paths.GUEST_SHARED, exc)


def remembered() -> Optional[GuestWallRecord]:
    """The wall that stands, or that a start that was killed left."""
    try:
        data: object = json.loads(paths.GUEST_SHARED.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if conforms(data, GuestWallRecord) else None


def _firewalld(record: GuestWallRecord, add: bool) -> List[List[str]]:
    """The zone that lets the guests' traffic through, and the way past the hotspot's fence (net/firewall.py)."""
    action, iface = "add" if add else "remove", record["iface"]
    direct = ["firewall-cmd", "--direct", f"--{action}-rule", "ipv4", "filter", "FORWARD", "1"]
    return [
        ["firewall-cmd", f"--zone={firewall.AP_ZONE}", f"--{action}-interface={iface}"],
        [*direct, "-i", iface, "-j", "ACCEPT"],
        [*direct, "-o", iface, "-j", "ACCEPT"],
    ]


def _iptables(record: GuestWallRecord) -> List[Rule]:
    """The rules, in the order they are to be looked at."""
    iface, gateway, network = record["iface"], record["gateway"], record["network"]
    tag = ["-m", "comment", "--comment", firewall.COMMENT]
    from_guest, dns = ["-i", iface], ["--dport", "53"]
    first: List[List[str]] = [
        *([*from_guest, "-p", "udp", "-d", to, "--dport", "67", "-j", "ACCEPT"] for to in ("255.255.255.255", gateway)),
        [*from_guest, "!", "-s", network, "-j", "DROP"],
        *([*from_guest, "-p", protocol, "-d", gateway, *dns, "-j", "ACCEPT"] for protocol in _BOTH),
        # This computer, by any of its addresses, and whoever listens to broadcasts.
        [*from_guest, "-m", "addrtype", "!", "--dst-type", "UNICAST", "-j", "DROP"],
        *([*from_guest, "-d", cidr, "-j", "DROP"] for cidr in record["apart"]),
    ]
    refused = [[*from_guest, "-p", p, "--dport", "853", "-j", "REJECT"] for p in _BOTH]
    rules: List[Rule] = [
        *(("mangle", "PREROUTING", rule) for rule in first),
        # What a forwarded port, or another program's rule, sends elsewhere after all.
        ("mangle", "FORWARD", [*from_guest, "-m", "conntrack", "--ctstate", "DNAT", "-j", "DROP"]),
        *(("nat", "PREROUTING", [*from_guest, "-p", p, *dns, "-j", "REDIRECT", "--to-ports", "53"]) for p in _BOTH),
        ("nat", "POSTROUTING", ["-s", network, "!", "-d", network, "-j", "MASQUERADE"]),
        *(("filter", "FORWARD", rule) for rule in (refused if record["plain_dns"] else [])),
        ("filter", "FORWARD", [*from_guest, "-j", "ACCEPT"]),
        ("filter", "FORWARD", ["-o", iface, "-m", "conntrack", "--ctstate", "RELATED,ESTABLISHED", "-j", "ACCEPT"]),
        ("filter", "FORWARD", ["-o", iface, "-j", "DROP"]),
        ("filter", "INPUT", [*from_guest, "-p", "udp", "--dport", "67", "-j", "ACCEPT"]),
        *(("filter", "INPUT", [*from_guest, "-p", p, *dns, "-j", "ACCEPT"]) for p in _BOTH),
    ]
    return [(table, chain, [*tag, *spec]) for table, chain, spec in rules]


def _nft_ruleset(record: GuestWallRecord) -> str:
    iface, gateway, network = f'iifname "{record["iface"]}"', record["gateway"], record["network"]
    refused = [f"{iface} {p} dport 853 reject" for p in _BOTH] if record["plain_dns"] else []
    chains = {
        "prerouting": [
            "type filter hook prerouting priority mangle; policy accept;",
            f"{iface} ip daddr {{ 255.255.255.255, {gateway} }} udp dport 67 accept",
            f"{iface} ip saddr != {network} drop",
            *(f"{iface} ip daddr {gateway} {p} dport 53 accept" for p in _BOTH),
            # This computer, by any of its addresses, and whoever listens to broadcasts.
            f"{iface} fib daddr type != unicast drop",
            f"{iface} ip daddr {{ {', '.join(record['apart'])} }} drop",
        ],
        "dns": [
            "type nat hook prerouting priority dstnat - 1; policy accept;",
            *(f"{iface} {p} dport 53 redirect to :53" for p in _BOTH),
        ],
        "forward": [
            "type filter hook forward priority filter - 1; policy accept;",
            f"{iface} ct status dnat drop",
            *refused,
            f'oifname "{record["iface"]}" ct state established,related accept',
            f'oifname "{record["iface"]}" drop',
        ],
        "postrouting": [
            "type nat hook postrouting priority srcnat; policy accept;",
            f"ip saddr {network} ip daddr != {network} masquerade",
        ],
    }
    if record["backend"] == "firewalld":
        del chains["postrouting"]  # its zones masquerade for the hotspot, and so for guests
    between = "\n        "
    body = "\n".join(f"    chain {name} {{\n        {between.join(rules)}\n    }}" for name, rules in chains.items())
    # As firewall.NftablesBackend: a table left by a crash is replaced.
    text = _nft_table("ip", body)
    if _has_ipv6():
        drop = f"type filter hook prerouting priority mangle; policy accept;{between}{iface} drop"
        text += _nft_table("ip6", f"    chain prerouting {{\n        {drop}\n    }}")
    return text


def _nft_table(family: str, body: str) -> str:
    return f"table {family} {TABLE}\ndelete table {family} {TABLE}\ntable {family} {TABLE} {{\n{body}\n}}\n"


def _has_ipv6() -> bool:
    return paths.IPV6_CONF.exists()
