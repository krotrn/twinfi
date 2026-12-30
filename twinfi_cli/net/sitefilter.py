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
from pathlib import Path
from typing import Dict, Iterator, List, Mapping, Optional, Sequence, Tuple

from ..config import sites
from ..core import fsutil, paths, selinux, shell
from ..core.errors import SetupError
from ..schema import SiteResolver, SitesRecord, VpnDns, conforms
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


def render(ap: str, gateway: str, port: int, names: Sequence[str], upstream: int = 53) -> str:
    return "\n".join(
        [
            f"port={port}",
            f"interface={ap}",
            "except-interface=lo",
            "bind-interfaces",
            "no-hosts",
            "no-resolv",
            f"server={gateway}" + (f"#{upstream}" if upstream != 53 else ""),
            *lines(names),
            "",
        ]
    )


Group = Tuple[Tuple[str, ...], int]  # the sites blocked, and the port of the dnsmasq that is asked the rest


def apply(
    ap: str,
    gateway: str,
    everyone: bool,
    devices: Mapping[str, Sequence[str]],
    ipv6: bool,
    kind: Optional[str],
    vpn: Optional[VpnDns] = None,
) -> None:
    """Send the DNS of the hotspot's devices where sites are blocked; SetupError if it can't be done.

    ``everyone``: sites are blocked for all, by the main dnsmasq. ``devices``: MAC -> the sites
    blocked for it too. ``kind``: the hotspot's supervisor. What is in place already is left alone:
    taking it down, if only for a moment, would let everything through. ``vpn``: who is answered by
    the VPN's dnsmasq (:mod:`.vpnwall`), which blocks everyone's sites as the main one does.
    """
    groups: Dict[Group, List[str]] = {}  # devices with the same list share a dnsmasq
    for mac, chosen in sorted(devices.items()):
        by_vpn = vpn is not None and (vpn["macs"] is None or mac in vpn["macs"])
        upstream = vpn["port"] if vpn is not None and by_vpn else 53
        groups.setdefault((tuple(sites.names(chosen)), upstream), []).append(mac)
    before = _remembered()
    if before is not None and _in_place(before, ap, gateway, everyone, groups, ipv6, kind, vpn):
        return
    clean_up()
    if not everyone and not groups and vpn is None:
        return
    free = _free_ports()
    backend = "iptables" if firewall.detect().name == "iptables" else "nftables"  # beside firewalld's own tables
    record: SitesRecord = {
        "backend": backend,
        "ap": ap,
        "gateway": gateway,
        "everyone": everyone,
        "ipv6": ipv6,
        "resolvers": [
            {"port": next(free), "macs": macs, "names": list(names), "upstream": upstream}
            for (names, upstream), macs in groups.items()
        ],
        "vpn": vpn,
    }
    try:
        _set_up(record, kind)
    except SetupError:
        # What worked until now; not if names went, or would go, past the VPN then: rather none.
        if before is not None and before.get("vpn") == vpn:
            try:
                _set_up(before, kind)
            except SetupError as exc:
                logger.warning("Could not block again the sites blocked before: %s", exc)
        raise


def _in_place(
    record: SitesRecord,
    ap: str,
    gateway: str,
    everyone: bool,
    groups: Mapping[Group, List[str]],
    ipv6: bool,
    kind: Optional[str],
    vpn: Optional[VpnDns],
) -> bool:
    return (
        (record["ap"], record["gateway"], record["everyone"], record["ipv6"]) == (ap, gateway, everyone, ipv6)
        and record.get("vpn") == vpn
        and {(tuple(r["names"]), r.get("upstream", 53)): r["macs"] for r in record["resolvers"]} == groups
        and _works(record, kind)
    )


def stands(kind: Optional[str], vpn: Optional[VpnDns]) -> bool:
    """Is the devices' DNS sent to the VPN's dnsmasq ``vpn``, and to all else that was set up?"""
    record = _remembered()
    return record is not None and record.get("vpn") == vpn and _works(record, kind)


def _works(record: SitesRecord, kind: Optional[str]) -> bool:
    sup = supervisor.get(kind)
    return all(sup.running(daemon(index)) for index in range(len(record["resolvers"]))) and _rules_stand(record)


def _rules_stand(record: SitesRecord) -> bool:
    """Are the rules in the firewall? Another program may have emptied it."""
    if record["backend"] != "iptables":
        whose = _whose(record)
        listed = [shell.out(["nft", "list", "table", family, TABLE]) for family in _families(record)]
        return all(
            text.count(" redirect to :") >= 2 * len(whose)
            and text.count(" reject") >= 2 * sum(blocked for _, _, blocked in whose)
            for text in listed
        )
    wanted: Dict[Tuple[str, str], List[Tuple[str, str, str]]] = {}
    for argv in _commands(record, add=True):
        chain, dport, target = argv[5], argv[argv.index("--dport") + 1], " ".join(argv[argv.index("-j") :])
        wanted.setdefault((argv[0], argv[3]), []).append((chain, dport, target))
    for (binary, table), rules in wanted.items():
        saved = [f"{line} " for line in shell.out([f"{binary}-save", "-t", table]).splitlines()]
        for rule in set(rules):
            chain, dport, target = rule
            found = [line for line in saved if line.startswith(f"-A {chain} -i {record['ap']} ")]
            if sum(f"--dport {dport} " in line and f"{target} " in line for line in found) < rules.count(rule):
                return False
    return True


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
            fsutil.atomic_write(started.conf, _conf(record, resolver), label=selinux.DNSMASQ)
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


def _conf(record: SitesRecord, resolver: SiteResolver) -> str:
    upstream = resolver.get("upstream", 53)
    return render(record["ap"], record["gateway"], resolver["port"], resolver["names"], upstream)


def _answers(port: int) -> bool:
    return ports.wait_until_used(port, "udp", ANSWER_SECONDS)


CAVEAT = "If devices with blocked sites of their own, or that go through the VPN, get no DNS: "


def caveats(ap: str, ipv6: bool) -> List[str]:
    """What to look at if a device with sites of its own gets no DNS: a drop outside twinfi's rules. Whether
    it is one can't be told for sure, as other rules may let the questions in."""
    record = _remembered()
    if record is None or not _own_ports(record) or not firewall.input_dropped(ap, _own_ports(record), ipv6):
        return []
    needed = ", ".join(map(str, _own_ports(record)))
    return [
        f"{CAVEAT}another nftables input chain has 'policy drop'. "
        f"Unless a rule there lets them in, allow UDP/TCP {needed} on {ap} in your nftables config."
    ]


def _own_ports(record: SitesRecord) -> List[int]:
    """The ports devices are sent to other than 53, which the hotspot's rules open."""
    vpn = record.get("vpn")
    return [resolver["port"] for resolver in record["resolvers"]] + ([vpn["port"]] if vpn is not None else [])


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


def _whose(record: SitesRecord) -> List[Tuple[Optional[str], int, bool]]:
    """(MAC, port its DNS goes to, are sites blocked for it?), the devices with their own sites first;
    None: every device."""
    vpn, everyone = record.get("vpn"), record["everyone"]
    found: List[Tuple[Optional[str], int, bool]] = [
        (m, r["port"], True) for r in record["resolvers"] for m in r["macs"]
    ]
    if vpn is not None and vpn["macs"] is None:
        return [*found, (None, vpn["port"], everyone)]
    own = {mac for mac, _, _ in found}
    if vpn is not None and vpn["macs"] is not None:
        found += [(mac, vpn["port"], everyone) for mac in vpn["macs"] if mac not in own]
    return [*found, (None, 53, True)] if everyone else found


def _commands(record: SitesRecord, add: bool) -> List[List[str]]:
    """The iptables commands that add or remove the rules; [] for nftables."""
    if record["backend"] != "iptables":
        return []
    tag = ["-m", "comment", "--comment", firewall.COMMENT]
    rules: List[Tuple[str, str, List[str]]] = []
    for mac, port, blocked in reversed(_whose(record)):  # each goes in front of the last
        source = ["-i", record["ap"], *(["-m", "mac", "--mac-source", mac] if mac else [])]
        for protocol in ("udp", "tcp"):
            send = ["--dport", "53", *tag, "-j", "REDIRECT", "--to-ports", str(port)]
            rules.append(("nat", "PREROUTING", [*source, "-p", protocol, *send]))
            if blocked:
                refuse = ["--dport", "853", *tag, "-j", "REJECT"]
                rules.append(("filter", "FORWARD", [*source, "-p", protocol, *refuse]))
    for port in _own_ports(record):
        for protocol in ("udp", "tcp"):
            to_it = ["-i", record["ap"], "-p", protocol, "--dport", str(port)]
            rules.append(("filter", "INPUT", [*to_it, *tag, "-j", "ACCEPT"]))
    return [
        [binary, "-w", "-t", table, *(["-I", chain, "1"] if add else ["-D", chain]), *spec]
        for binary in (["iptables", "ip6tables"] if record["ipv6"] else ["iptables"])
        for table, chain, spec in rules
    ]


def _nft_ruleset(record: SitesRecord) -> str:
    send, refuse = [], []
    for mac, port, blocked in _whose(record):
        source = f'iifname "{record["ap"]}"' + (f" ether saddr {mac}" if mac else "")
        for protocol in ("udp", "tcp"):
            send.append(f"{source} {protocol} dport 53 redirect to :{port}")
            if blocked:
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
