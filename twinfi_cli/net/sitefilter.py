"""Blocking sites: devices ask this computer for a site's address, and it says there is none.

dnsmasq answers for everyone, so what is blocked for all is in its configuration. A device with
sites of its own gets a second, small dnsmasq that knows only those and asks the first one the
rest; rules send the device's questions there. The same rules bring back questions sent to other
DNS servers, and refuse encrypted DNS on its own port (853), which would go around this. DNS
hidden in web traffic (DoH) can't be told apart: browsers are asked not to use it (CANARIES).

What was added is written down in ``paths.SITES_SHARED`` first, as in :mod:`.forwards`.
"""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Dict, Iterator, List, Mapping, Optional, Sequence, Tuple

from ..config import sites
from ..core import fsutil, paths, shell
from ..core.errors import SetupError
from ..schema import SitesRecord, conforms
from . import firewall, ports, supervisor

logger = logging.getLogger(__name__)

TABLE = "twinfi_sites"  # nftables, one for each family
FIRST_PORT = 10053
ANSWER_SECONDS = 3.0  # to start a dnsmasq
# Names whose absence tells Firefox and Apple's Private Relay that this network filters DNS.
CANARIES = ("use-application-dns.net", "mask.icloud.com", "mask-h2.icloud.com")


def lines(names: Sequence[str]) -> List[str]:
    """dnsmasq options that say ``names``, and all under them, don't exist."""
    return [f"local=/{name}/" for name in (*names, *CANARIES)] if names else []


def daemon(index: int) -> supervisor.Daemon:
    """The dnsmasq of the ``index``-th device list."""
    conf, pid = paths.RUN_DIR / f"dnsmasq-sites{index}.conf", paths.RUN_DIR / f"dnsmasq-sites{index}.pid"
    return supervisor.Daemon(
        name="dnsmasq",
        instance=f"-sites{index}",
        foreground=["dnsmasq", "--keep-in-foreground", f"--conf-file={conf}"],
        background=["dnsmasq", f"--conf-file={conf}", f"--pid-file={pid}"],
        pidfile=pid,
        conf=conf,
    )


def render(ap: str, gateway: str, port: int, names: Sequence[str]) -> str:
    return "\n".join(
        [
            f"port={port}",
            f"interface={ap}",
            "except-interface=lo",
            "bind-interfaces",
            "no-hosts",
            "no-resolv",
            f"server={gateway}",
            *lines(names),
            "",
        ]
    )


def apply(
    ap: str, gateway: str, everyone: bool, devices: Mapping[str, Sequence[str]], ipv6: bool, kind: Optional[str]
) -> None:
    """Send the DNS of the hotspot's devices where sites are blocked; SetupError if it can't be done.

    ``everyone``: sites are blocked for all, by the main dnsmasq. ``devices``: MAC -> the sites
    blocked for it too. ``kind``: the hotspot's supervisor. What is in place already is left alone:
    taking it down, if only for a moment, would let everything through.
    """
    groups: Dict[Tuple[str, ...], List[str]] = {}  # devices with the same list share a dnsmasq
    for mac, chosen in sorted(devices.items()):
        groups.setdefault(tuple(sites.names(chosen)), []).append(mac)
    before = _remembered()
    if before is not None and _in_place(before, ap, gateway, everyone, groups, ipv6, kind):
        return
    clean_up()
    if not everyone and not groups:
        return
    free = _free_ports()
    backend = "iptables" if firewall.detect().name == "iptables" else "nftables"  # beside firewalld's own tables
    record: SitesRecord = {
        "backend": backend,
        "ap": ap,
        "gateway": gateway,
        "everyone": everyone,
        "ipv6": ipv6,
        "resolvers": [{"port": next(free), "macs": macs, "names": list(names)} for names, macs in groups.items()],
    }
    try:
        _set_up(record, kind)
    except SetupError:
        if before is not None:
            try:
                _set_up(before, kind)  # what worked until now
            except SetupError as exc:
                logger.warning("Could not block again the sites blocked before: %s", exc)
        raise


def _in_place(
    record: SitesRecord,
    ap: str,
    gateway: str,
    everyone: bool,
    groups: Mapping[Tuple[str, ...], List[str]],
    ipv6: bool,
    kind: Optional[str],
) -> bool:
    return (
        (record["ap"], record["gateway"], record["everyone"], record["ipv6"]) == (ap, gateway, everyone, ipv6)
        and {tuple(r["names"]): r["macs"] for r in record["resolvers"]} == groups
        and all(supervisor.get(kind).running(daemon(index)) for index in range(len(record["resolvers"])))
    )


def _free_ports() -> Iterator[int]:
    for port in range(FIRST_PORT, 65536):
        if not any(ports.in_use(port, protocol) for protocol in ("tcp", "udp")):
            yield port


def _set_up(record: SitesRecord, kind: Optional[str]) -> None:
    """Start the device lists' dnsmasqs, then send DNS to them; SetupError leaves nothing."""
    try:
        paths.ensure_run_dir()
        fsutil.atomic_write(paths.SITES_SHARED, json.dumps(record), mode=0o600)
        for index, resolver in enumerate(record["resolvers"]):
            started, port = daemon(index), resolver["port"]
            assert started.conf is not None
            fsutil.atomic_write(started.conf, render(record["ap"], record["gateway"], port, resolver["names"]))
            supervisor.get(kind).start(started)
            if not _answers(port):  # systemd-run doesn't say; its devices would have no DNS at all
                raise SetupError("The dnsmasq for a device's sites didn't start.")
        if record["backend"] == "nftables":
            shell.run(["nft", "-f", "-"], input=_nft_ruleset(record)).check("Blocking sites")
        for argv in _commands(record, add=True):
            shell.run(argv).check("Blocking sites")
    except (SetupError, OSError) as exc:
        clean_up()
        raise exc if isinstance(exc, SetupError) else SetupError(f"Could not block sites: {exc}") from exc


def _answers(port: int) -> bool:
    deadline = time.monotonic() + ANSWER_SECONDS
    while not ports.in_use(port, "udp"):
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)
    return True


def caveats(ap: str, ipv6: bool) -> List[str]:
    """Why a device with sites of its own may get no DNS: a drop outside twinfi's rules."""
    record = _remembered()
    if record is None or not record["resolvers"] or not firewall.input_dropped(ipv6):
        return []
    needed = ", ".join(str(resolver["port"]) for resolver in record["resolvers"])
    return [
        "Another nftables input chain has 'policy drop', so devices with blocked sites of their own may get no "
        f"DNS: allow UDP/TCP {needed} on {ap} in your nftables config."
    ]


def clean_up() -> None:
    """Undo :func:`apply`, if it did anything; never fails."""
    record = _remembered()
    if record is not None:
        for argv in _commands(record, add=False):
            shell.run(argv)
        if record["backend"] == "nftables":
            for family in _families(record):
                shell.run(["nft", "delete", "table", family, TABLE])
        for index in range(len(record["resolvers"])):
            stopped = daemon(index)
            supervisor.stop_left_behind(stopped)
            assert stopped.conf is not None
            _remove(stopped.conf)
    _remove(paths.SITES_SHARED)


def _remove(path: Path) -> None:
    try:
        fsutil.remove(path)
    except OSError as exc:
        logger.warning("Could not remove %s: %s", path, exc)


def _remembered() -> Optional[SitesRecord]:
    try:
        data: object = json.loads(paths.SITES_SHARED.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if conforms(data, SitesRecord) else None


def _families(record: SitesRecord) -> List[str]:
    return ["ip", "ip6"] if record["ipv6"] else ["ip"]


def _whose(record: SitesRecord) -> List[Tuple[Optional[str], int]]:
    """(MAC, port its DNS goes to), the devices with their own sites first; None: every device."""
    own: List[Tuple[Optional[str], int]] = [(mac, r["port"]) for r in record["resolvers"] for mac in r["macs"]]
    return own + ([(None, 53)] if record["everyone"] else [])


def _commands(record: SitesRecord, add: bool) -> List[List[str]]:
    """The iptables commands that add or remove the rules; [] for nftables."""
    if record["backend"] != "iptables":
        return []
    tag = ["-m", "comment", "--comment", firewall.COMMENT]
    rules: List[Tuple[str, str, List[str]]] = []
    for mac, port in reversed(_whose(record)):  # each goes in front of the last
        source = ["-i", record["ap"], *(["-m", "mac", "--mac-source", mac] if mac else [])]
        for protocol in ("udp", "tcp"):
            send = ["--dport", "53", *tag, "-j", "REDIRECT", "--to-ports", str(port)]
            rules.append(("nat", "PREROUTING", [*source, "-p", protocol, *send]))
            rules.append(("filter", "FORWARD", [*source, "-p", protocol, "--dport", "853", *tag, "-j", "REJECT"]))
    for resolver in record["resolvers"]:
        for protocol in ("udp", "tcp"):
            to_it = ["-i", record["ap"], "-p", protocol, "--dport", str(resolver["port"])]
            rules.append(("filter", "INPUT", [*to_it, *tag, "-j", "ACCEPT"]))
    return [
        [binary, "-w", "-t", table, *(["-I", chain, "1"] if add else ["-D", chain]), *spec]
        for binary in (["iptables", "ip6tables"] if record["ipv6"] else ["iptables"])
        for table, chain, spec in rules
    ]


def _nft_ruleset(record: SitesRecord) -> str:
    send, refuse = [], []
    for mac, port in _whose(record):
        source = f'iifname "{record["ap"]}"' + (f" ether saddr {mac}" if mac else "")
        for protocol in ("udp", "tcp"):
            send.append(f"{source} {protocol} dport 53 redirect to :{port}")
            refuse.append(f"{source} {protocol} dport 853 reject")
    between = "\n        "
    return "".join(
        f"""table {family} {TABLE}
delete table {family} {TABLE}
table {family} {TABLE} {{
    chain prerouting {{
        type nat hook prerouting priority dstnat - 1; policy accept;
        {between.join(send)}
    }}
    chain forward {{
        type filter hook forward priority filter - 1; policy accept;
        {between.join(refuse)}
    }}
}}
"""
        for family in _families(record)
    )
