"""Port forwarding: connections to a port of this computer go on to a device on the hotspot.

Kept apart from the sharing rules (:mod:`.firewall`), so forwards can change while the
hotspot runs. What was added is written down in ``paths.FORWARDS_SHARED`` before it is, so
stop, or the next start after a crash, removes it.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import List, Optional, Sequence

from ..core import fsutil, paths, shell
from ..core.errors import SetupError
from ..schema import ForwardJson, ForwardsRecord, conforms
from . import firewall

logger = logging.getLogger(__name__)

TABLE = "twinfi_forwards"  # nftables


def apply(ap_iface: str, forwards: List[ForwardJson]) -> None:
    """Forward these ports, and no others, to devices on ``ap_iface``; SetupError if it can't be done."""
    clean_up(kept=forwards)
    if not forwards:
        return
    backend = firewall.detect()
    zones = _firewalld_forwards(backend, forwards) if isinstance(backend, firewall.FirewalldBackend) else []
    record: ForwardsRecord = {"backend": backend.name, "ap": ap_iface, "zones": zones, "forwards": forwards}
    try:
        paths.ensure_run_dir()
        fsutil.atomic_write(paths.FORWARDS_SHARED, json.dumps(record), mode=0o600)
    except OSError as exc:
        raise SetupError(f"Could not write {paths.FORWARDS_SHARED}: {exc}") from exc
    try:
        if record["backend"] == "nftables":
            shell.run(["nft", "-f", "-"], input=_nft_ruleset(record)).check("Forwarding ports")
        else:
            for argv in _commands(record, add=True):
                shell.run(argv).check("Forwarding ports")
    except SetupError:
        clean_up()
        raise


def clean_up(kept: Sequence[ForwardJson] = ()) -> None:
    """Remove the forwards :func:`apply` wrote down, if any; never fails. Connections through
    those in ``kept``, about to be added again, stay open."""
    record = _remembered()
    if record is not None:
        if record["backend"] == "nftables":
            shell.run(["nft", "delete", "table", "ip", TABLE])
        for argv in _commands(record, add=False):
            shell.run(argv)
        _end_connections([f for f in record["forwards"] if f not in kept])
    try:
        fsutil.remove(paths.FORWARDS_SHARED)
    except OSError as exc:
        logger.warning("Could not remove %s: %s", paths.FORWARDS_SHARED, exc)


def _end_connections(forwards: List[ForwardJson]) -> None:
    """End what came in by ``forwards``: a connection the kernel knows would go on without their rules.

    Needs the conntrack command; without it, open connections last until they end.
    """
    if not shell.have("conntrack"):
        return
    for f in forwards:
        port, to_port = str(f["port"]), str(f["to_port"])
        ports = ["--orig-port-dst", port, "--reply-port-src", to_port]
        shell.run(["conntrack", "-D", "-p", f["protocol"], *ports, "--reply-src", f["address"]])


def _firewalld_forwards(backend: firewall.FirewalldBackend, forwards: List[ForwardJson]) -> List[List[str]]:
    """The [zone, forward] pairs to add; SetupError if firewalld can't forward from the networks we're on."""
    zones = backend.uplink_zones()
    if not zones:
        raise SetupError("This computer is on no network to forward ports from. Restart the hotspot once it is.")
    if firewall.AP_ZONE in zones:  # its forwards would catch what the devices send out, too
        raise SetupError(f"firewalld has your network in the zone “{firewall.AP_ZONE}”, as the hotspot is.")
    wanted = [
        [zone, f"port={f['port']}:proto={f['protocol']}:toport={f['to_port']}:toaddr={f['address']}"]
        for zone in zones
        for f in forwards
    ]
    return [[z, spec] for z, spec in wanted if not shell.run(_firewalld("query", z, spec)).ok]


def _firewalld(action: str, zone: str, forward: str) -> List[str]:
    return ["firewall-cmd", f"--zone={zone}", f"--{action}-forward-port={forward}"]


def _commands(record: ForwardsRecord, add: bool) -> List[List[str]]:
    """The iptables or firewalld commands that add or remove every forward; [] for nftables."""
    if record["backend"] == "iptables":
        return [argv for forward in record["forwards"] for argv in _iptables(record["ap"], forward, add)]
    if record["backend"] == "firewalld":
        return [_firewalld("add" if add else "remove", zone, forward) for zone, forward in record["zones"]]
    return []


def _iptables(ap_iface: str, forward: ForwardJson, add: bool) -> List[List[str]]:
    tag = ["-m", "comment", "--comment", firewall.COMMENT]
    protocol, address, to_port = forward["protocol"], forward["address"], str(forward["to_port"])
    # Only what is for this computer itself, from outside the hotspot: devices keep reaching other sites' port.
    arrives = ["!", "-i", ap_iface, "-p", protocol, "-m", "addrtype", "--dst-type", "LOCAL"]
    passes = ["!", "-i", ap_iface, "-o", ap_iface, "-p", protocol, "-d", address, "--dport", to_port]
    rules = [
        (
            "nat",
            "PREROUTING",
            [*arrives, "--dport", str(forward["port"]), *tag, "-j", "DNAT", "--to-destination", f"{address}:{to_port}"],
        ),
        ("filter", "FORWARD", [*passes, "-m", "conntrack", "--ctstate", "DNAT", *tag, "-j", "ACCEPT"]),
    ]
    if add:
        return [["iptables", "-w", "-t", table, "-I", chain, "1", *spec] for table, chain, spec in rules]
    return [["iptables", "-w", "-t", table, "-D", chain, *spec] for table, chain, spec in rules]


def _nft_ruleset(record: ForwardsRecord) -> str:
    rules = "\n        ".join(
        f'iifname != "{record["ap"]}" fib daddr type local {f["protocol"]} dport {f["port"]} '
        f"dnat to {f['address']}:{f['to_port']}"
        for f in record["forwards"]
    )
    # As firewall.NftablesBackend: a table left by a crash is replaced.
    return f"""table ip {TABLE}
delete table ip {TABLE}
table ip {TABLE} {{
    chain prerouting {{
        type nat hook prerouting priority dstnat - 1; policy accept;
        {rules}
    }}
}}
"""


def _remembered() -> Optional[ForwardsRecord]:
    try:
        data: object = json.loads(paths.FORWARDS_SHARED.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if conforms(data, ForwardsRecord) else None


def used_here(port: int, protocol: str) -> bool:
    """Does a program on this computer answer on ``port``, for other computers too? A forward takes it over."""
    for name in (protocol, f"{protocol}6"):
        try:
            lines = Path(paths.PROC_NET, name).read_text(encoding="utf-8").splitlines()[1:]
        except OSError:
            continue
        for line in lines:
            fields = line.split()
            if len(fields) < 4:
                continue
            address, _, local_port = fields[1].partition(":")
            open_ = fields[3] == ("0A" if protocol == "tcp" else "07")  # listening; for UDP, not connected
            loopback = address.endswith("7F") and len(address) == 8 or address == "00000000000000000000000001000000"
            if open_ and not loopback and int(local_port, 16) == port:
                return True
    return False
