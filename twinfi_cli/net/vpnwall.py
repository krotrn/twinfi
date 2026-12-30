"""Devices through a VPN of this computer, or without internet: never past it.

How their traffic could get past the VPN, and what keeps it from that:

* The VPN is down when the hotspot starts, drops, or comes back under another name: the firewall lets
  the devices out by the VPN's interface alone, and by none while there is none. It doesn't rely on
  the routes, which other programs change (systemd-networkd removes the rules of others).
* The hotspot starts: :func:`close` puts the wall up before devices can join, and there is no hotspot
  if it can't. :func:`open_up` then lets them into the VPN.
* twinfi is killed halfway: what is put in place is written down in ``paths.VPN_SHARED`` first, and the
  rules of a table are changed all at once. What is left unfinished only lets less through; the
  watcher finishes it, and stop, or the next start, removes it.
* Names: this computer's own DNS servers would see them. The devices' questions go to a dnsmasq of
  their own, which asks the VPN's servers and sends from the hotspot's address: that has to leave by
  the VPN too. The hotspot's own dnsmasq doesn't answer these devices at all.
* What the internet still sends to a connection that ended with the VPN: this computer would refuse
  it, by its own way to the internet. What says so from the VPN's address leaves by the VPN alone.
* What the VPN still brings for a hotspot that just ended: with its network gone, the way there is this
  computer's own to the internet. Answers to what went through the VPN are only let on to the hotspot.
* IPv6: it isn't sent through the VPN, so it is refused, whoever may have turned it on.
* A device starts to go through the VPN with connections open: they end, as each packet is looked at.
* Port forwards: what a device answers to a connection that came in by one goes back the way that came.
  Only connections seen to come in from outside the VPN are marked so; the device can't start one.
* Guests: with every device, they go through the VPN too. With chosen ones, the guest network doesn't,
  so a chosen device that joins it has no internet there.
* The settings are lost: they would read as the defaults, without a VPN. :func:`follow` goes by the record, and
  lets devices out by the VPN they used alone, as no one can say whether another will do.
* Another program empties the whole firewall (``nft flush ruleset``): the wall is gone until the watcher
  looks, some seconds later. Nothing here can prevent that: :func:`well` notices.
* The network can't be taken down: :func:`fall` leaves the wall until it is off the air.
* A device that changes its MAC address is another one, and with chosen devices goes past the VPN.
  Nothing here can tell: the app and the documentation say so.

A blocked or paused device stays so: those rules are elsewhere, and nothing here lets anything in.
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from ..core import fsutil, paths, selinux, shell
from ..core.errors import SetupError
from ..schema import VpnDns, VpnRecord, conforms
from . import firewall, iface, ports, supervisor, vpnlink

logger = logging.getLogger(__name__)

TABLE = "twinfi_vpn"  # nftables, one for each family; the start of the iptables chains' names
ROUTES = vpnlink.OUR_TABLE
MARK = "0x1000000/0x1000000"  # on packets: they are routed by that table
THROUGH = "0x4000000/0x4000000"  # on connections: made through the VPN, by a device or for its names
OUTSIDE = "0x2000000/0x2000000"  # on connections: they came in by a forwarded port, and not by the VPN
RULE_MARKED, RULE_DNS = "4900", "4901"  # priorities of the routing rules: before those VPNs add
FIRST_PORT = 10153
NO_DNS = "The dnsmasq for the VPN's names stopped, so devices get no DNS."

_BOTH = ("udp", "tcp")
Chains = Dict[str, List[str]]


# ── the wall ──────────────────────────────────────────────────────────────────


def close(ap: str, setting: str, macs: Optional[Sequence[str]]) -> None:
    """Put up the wall around the devices ``macs`` (None: all) of the hotspot on ``ap``: they reach the
    internet through the VPN ``setting`` alone, once :func:`open_up` has found it. SetupError if it can't be.

    A wall that stands already is changed without ever being open.
    """
    _note_for_starts()
    before = remembered()
    if before is not None and before["ap"] != ap:
        fall()
        before = None
    wanted = list(macs) if macs is not None else None
    same = before is not None and (before["setting"], before["macs"]) == (setting, wanted)
    if before is not None and same and before["settled"] and _filters(before):
        return
    record: VpnRecord = {
        "backend": before["backend"] if before is not None else firewall.detect().name,
        "ap": ap,
        "guest": iface.guest_name(ap),
        "setting": setting,
        "macs": wanted,
        "interface": None,
        "via": None,
        "mtu": 0,
        "addresses": [],
        "gateway": None,
        "subnet": None,
        "port": 0,
        "dns": [],
        "dns_of": None,
        "problem": None,
        "guest_dns": False,
        "settled": False,
        "rp_filter": {},
        "zone_ports": [],
    }
    if before is not None:
        kept_guests = before["guest_dns"] and wanted is None
        same = before["setting"] == setting  # the interface stays allowed: other devices go on using it
        record = {**before, "setting": setting, "macs": wanted, "guest_dns": kept_guests, "settled": False}
        if not same:
            record["interface"] = record["via"] = record["dns_of"] = None
    record["port"] = record["port"] or _free_port()
    try:
        _remember(record)
        _filter(record)
    except (SetupError, OSError) as exc:
        if before is None:
            clean_up()
        elif _filters(before):
            _try_to_remember(before)  # that one stands
        raise exc if isinstance(exc, SetupError) else SetupError(f"Could not keep devices to the VPN: {exc}") from exc


def _note_for_starts() -> None:
    """Note, with the settings, that they keep devices to a VPN: that is still known when they are damaged or
    gone, and after a reboot."""
    if paths.HAD_WALL.exists():
        return
    try:
        paths.CONFIG_DIR.mkdir(mode=0o755, parents=True, exist_ok=True)
        fsutil.atomic_write(paths.HAD_WALL, "", mode=0o644)
    except OSError as exc:  # the settings can't be written either, so not damaged by twinfi
        logger.warning("Could not write %s: %s", paths.HAD_WALL, exc)


def forget() -> None:
    """The settings keep no devices to a VPN any more: undo _note_for_starts."""
    try:
        fsutil.remove(paths.HAD_WALL)
    except OSError as exc:
        logger.warning("Could not remove %s: %s", paths.HAD_WALL, exc)


def open_up(gateway: str, subnet: str, blocked: Sequence[str], kind: Optional[str]) -> Optional[str]:
    """Bring the way through the wall in line with the VPN that is up now; why devices have no internet,
    or not all of it, in words. ``gateway`` and ``subnet`` are the hotspot's, ``blocked`` dnsmasq's options for
    the sites no device reaches, ``kind`` the hotspot's supervisor. Whatever goes wrong, the wall stays."""
    before = remembered()
    if before is None:
        return None
    record = _led_to(before, gateway, subnet)
    record["dns"], record["dns_of"] = _dns(record), record["interface"] or before["dns_of"]
    try:
        _let_out(before, record)
        _answer(record, blocked, kind)
        _open_zone(record)  # for the port it has now
    except (SetupError, OSError) as exc:
        logger.warning("Could not send devices through the VPN: %s", exc)
        return _shut(before, record, f"Devices can't be sent through it: {exc}")
    return record["problem"]


def follow(kind: Optional[str], trouble: Optional[str]) -> Optional[str]:
    """Keep the devices to the VPN they went through, by what is remembered alone: for a hotspot whose settings are
    lost. They are let out while that VPN is up with the DNS servers it had and all is as it was set up; else, or
    if there is ``trouble`` elsewhere, the wall is closed. Why devices have no internet, or not all of it, which
    the record says too. SetupError if the wall can't be kept up."""
    before = remembered()
    if before is None:
        raise SetupError("What keeps devices to the VPN isn't known any more.")
    record = _led_to(before, before["gateway"], before["subnet"], frozen=True)
    problem = trouble or _unfit(before, kind) or _unlike(record)
    if problem is None:
        try:
            _let_out(before, record)
            record["settled"] = True
            _remember(record)
            return record["problem"]
        except (SetupError, OSError) as exc:
            problem = f"Devices can't be sent through it: {exc}"
    closed = before["interface"] is None and before["settled"] and before["problem"] == problem
    if not (closed and _filters(before)):
        _shut(before, {**record, "settled": True}, problem)
        if not stands():
            raise SetupError(f"The way out can't be closed. {problem}")
    return problem


def _unfit(record: VpnRecord, kind: Optional[str]) -> Optional[str]:
    """What is missing, besides rules and routes, of what :func:`open_up` set up; it takes the settings to repair."""
    if record["gateway"] is None:
        return "The way to the VPN was never finished."
    if not answers(record, kind):
        return NO_DNS
    if not _asks(record):
        return "The dnsmasq for the VPN's names asks other DNS servers than it should."
    if not _zone_is_open(record):
        return "firewalld doesn't let devices ask for names any more."
    return None


def _unlike(record: VpnRecord) -> Optional[str]:
    """Why the devices can't go through the VPN of ``record``: it isn't up, or not what it was."""
    if record["interface"] is None:
        return record["problem"]
    if _dns(record) != record["dns"]:
        return f"The VPN {record['interface']} doesn't have the DNS servers it had."
    return None


def _asks(record: VpnRecord) -> bool:
    """Does our dnsmasq ask the servers of ``record``? Its configuration is written before it is started, and after
    the record: whatever went wrong on the way, the two differ."""
    try:
        lines = paths.VPN_DNSMASQ_CONF.read_text(encoding="utf-8").splitlines()
    except OSError:
        return False
    return [line for line in lines if line.startswith("server=")] == _servers(record)


def _servers(record: VpnRecord) -> List[str]:
    return [f"server={server}@{record['gateway']}" for server in record["dns"]]


def answers(record: VpnRecord, kind: Optional[str]) -> bool:
    """Does our dnsmasq answer the devices' questions for names? ``kind`` is the hotspot's supervisor."""
    return supervisor.get(kind).running(daemon()) and ports.in_use(record["port"], "udp")


def look_for(record: VpnRecord, frozen: bool = False) -> Tuple[Optional[vpnlink.Tunnel], Optional[str]]:
    """The VPN for these devices, if it is up; else None and why. ``frozen``: only the one they went through, as
    without the settings no one can say that another will do."""
    if not frozen:
        return vpnlink.find(record["setting"], record["interface"])
    if record["dns_of"] is None:
        return None, "No VPN was up yet when the settings were lost."
    return vpnlink.find(record["dns_of"])


def _led_to(before: VpnRecord, gateway: Optional[str], subnet: Optional[str], frozen: bool = False) -> VpnRecord:
    """``before`` with the VPN that is up now, and why there is none, or not for everything."""
    tunnel, problem = look_for(before, frozen)
    via = vpnlink.gateway(tunnel) if tunnel is not None else None
    if tunnel is not None and not tunnel.point_to_point and via is None:
        problem, tunnel = f"The VPN {tunnel.name} has no gateway to send to.", None
    return {
        **before,
        "interface": tunnel.name if tunnel is not None else None,
        "via": via,
        "mtu": tunnel.mtu if tunnel is not None else 0,
        "addresses": vpnlink.addresses(tunnel.name) if tunnel is not None else before["addresses"],
        "gateway": gateway,
        "subnet": subnet,
        "problem": problem or (vpnlink.shortfall(tunnel) if tunnel is not None else None),
        "settled": False,
    }


def _let_out(before: VpnRecord, record: VpnRecord) -> None:
    """Open the wall as ``record`` says, where ``before`` stands now, and lead the devices there."""
    _loosen_rp_filter(record)
    _remember(record)
    if not before["settled"] or not _same_filter(before, record) or not _filters(record):
        _filter(record)
    _route(record)


def _shut(before: VpnRecord, record: VpnRecord, problem: str) -> str:
    """Let the devices out by no VPN, as ``record`` couldn't be set up in full; ``problem``. The watcher tries
    again. What is remembered is what the firewall has: if it takes no rules now, those there were."""
    shut: VpnRecord = {**record, "interface": None, "via": None, "mtu": 0, "problem": problem}
    try:
        _remember(shut)
        _filter(shut)
    except (SetupError, OSError) as exc:
        logger.warning("Could not close the way to the VPN: %s", exc)
        there = next((each for each in (record, before) if _filters(each)), shut)
        _try_to_remember({**there, "port": record["port"], "problem": problem, "settled": False})
    return problem


def settle() -> None:
    """Note that everything that goes with the wall, the devices' DNS too, is in place."""
    _note(settled=True)


def let_guests_ask() -> None:
    """The guest network's dnsmasq asks the VPN's now: guests may ask it. SetupError if the rules can't change."""
    record = remembered()
    if record is not None and record["macs"] is None and not record["guest_dns"]:
        record["guest_dns"] = True
        _filter(record)
        _try_to_remember(record)


def well(kind: Optional[str], frozen: bool = False) -> bool:
    """Is all in place, and the VPN the one that is up (``frozen``: as look_for)? A look that costs little: every
    few seconds."""
    record = remembered()
    if record is None:
        return True
    tunnel, _ = look_for(record, frozen)
    seen = (tunnel.name, tunnel.mtu) if tunnel is not None else (None, 0)
    addresses = vpnlink.addresses(tunnel.name) if tunnel is not None else record["addresses"]
    return (
        record["settled"]
        and seen == (record["interface"], record["mtu"])
        and addresses == record["addresses"]
        and (vpnlink.gateway(tunnel) if tunnel is not None else None) == record["via"]
        and _filters(record)
        and _routes(record)
        and answers(record, kind)
        and _zone_is_open(record)
    )


def dns_changed() -> bool:
    """Has the VPN other DNS servers than it had?"""
    record = remembered()
    return record is not None and record["interface"] is not None and record["dns"] != _dns(record)


def _dns(record: VpnRecord) -> List[str]:
    return vpnlink.dns_servers(record["interface"]) if record["interface"] else record["dns"]


def stands() -> bool:
    """Is there a wall, with its rules in the firewall?"""
    record = remembered()
    return record is not None and _filters(record)


def dns() -> Optional[VpnDns]:
    """Who looks up names through the VPN, and at which port of this computer; None: no one."""
    record = remembered()
    return {"port": record["port"], "macs": record["macs"]} if record is not None else None


def through() -> Optional[str]:
    """The VPN that devices go through now; None if it isn't up, or none do."""
    record = remembered()
    return record["interface"] if record is not None else None


def guests_ask() -> Optional[str]:
    """The DNS server for the guest network's dnsmasq, as its configuration has it; None: this computer's."""
    record = remembered()
    if record is None or record["macs"] is not None or record["gateway"] is None:
        return None
    return f"{record['gateway']}#{record['port']}"


def fall() -> None:
    """:func:`clean_up`, once the hotspot is off the air. SetupError while it isn't: the wall stays."""
    record = remembered()
    if record is not None:
        for name in _sides(record):
            if not iface.wait_until_silent(name):
                raise SetupError(
                    f"The network on {name} is still on the air, so the rules that keep its devices to the VPN stay.",
                    hints=["Turn Wi-Fi off and on, or restart NetworkManager, then: sudo twinfi stop"],
                )
    clean_up()


def clean_up() -> None:
    """Undo :func:`close` and :func:`open_up`, if they did anything; never fails."""
    record = remembered()
    if record is not None:
        supervisor.stop_left_behind(daemon())
        for priority in (RULE_MARKED, RULE_DNS):
            _forget_rules(priority)
        shell.run(["ip", "-4", "route", "flush", "table", ROUTES])
        for zone, port in record["zone_ports"]:
            shell.run(["firewall-cmd", f"--zone={zone}", f"--remove-port={port}"])
        for name, value in record["rp_filter"].items():
            _write_rp_filter(name, value)
        _unload(record)
    for path in (paths.VPN_DNSMASQ_CONF, paths.VPN_SHARED):
        try:
            fsutil.remove(path)
        except OSError as exc:
            logger.warning("Could not remove %s: %s", path, exc)


# ── what was done, kept in /run until it's undone ─────────────────────────────


def remembered() -> Optional[VpnRecord]:
    """The wall that stands, or that a start that was killed left."""
    try:
        data: object = json.loads(paths.VPN_SHARED.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if conforms(data, VpnRecord) else None


def _remember(record: VpnRecord) -> None:
    paths.ensure_run_dir()
    fsutil.atomic_write(paths.VPN_SHARED, json.dumps(record), mode=0o644)  # `twinfi status` reads it without root


def _try_to_remember(record: VpnRecord) -> None:
    try:
        _remember(record)
    except OSError as exc:  # the watcher then finds it isn't settled, and does it again
        logger.warning("Could not write %s: %s", paths.VPN_SHARED, exc)


def _note(settled: bool) -> None:
    record = remembered()
    if record is not None and record["settled"] != settled:
        record["settled"] = settled
        _try_to_remember(record)


def _families() -> List[str]:
    return ["ip", "ip6"] if paths.IPV6_CONF.exists() else ["ip"]


def _binaries() -> List[str]:
    return ["iptables", "ip6tables"] if paths.IPV6_CONF.exists() else ["iptables"]


# ── the firewall ──────────────────────────────────────────────────────────────


def _filter(record: VpnRecord) -> None:
    """Load the rules in place of those there are, each family's or table's at once. IPv6 first: it only drops."""
    if record["backend"] != "iptables":  # beside firewalld's own tables: what this drops stays dropped
        text = "".join(_nft_ruleset(record, family) for family in reversed(_families()))
        shell.run(["nft", "-f", "-"], input=text).check("Keeping devices to the VPN")
        return
    for binary in reversed(_binaries()):
        if not shell.have(binary):
            raise SetupError(f"{binary} is missing (it keeps devices to the VPN, next to iptables).")
        for table, chains in _iptables(record, binary == "ip6tables").items():
            _load(binary, table, chains)


def _same_filter(one: VpnRecord, other: VpnRecord) -> bool:
    return all(_nft_ruleset(one, family) == _nft_ruleset(other, family) for family in ("ip", "ip6"))


def _filters(record: VpnRecord) -> bool:
    """Are the rules of ``record`` in the firewall, for these devices and this VPN? Another program may have
    emptied it, or twinfi was killed after it wrote down what it was about to load."""
    if record["backend"] != "iptables":
        return all(
            _nft_chains(_listed(family))
            == {name: [_essence(rule) for rule in rules[1:]] for name, rules in _nft_rules(record, family).items()}
            for family in _families()
        )
    return all(
        _has_chains(shell.out([f"{binary}-save", "-t", table]), chains)
        for binary in _binaries()
        for table, chains in _iptables(record, binary == "ip6tables").items()
    )


def _listed(family: str) -> str:
    return shell.out(["nft", "list", "table", family, TABLE])


# What a rule is about, however the tool writes the rest of it: devices, interfaces, addresses, verdict.
_ESSENCE = re.compile(
    r'"[^"]+"|(?:! )?-[io] \S+|(?:[0-9a-f]{2}:){5}[0-9a-f]{2}|(?<![\d.])(?:\d+\.){3}\d+(?![\d.])|-j \S+'
    r"|(?:size set|--set-mss) \d+|!= (?=[\"{])|\b(?:accept|drop|reject|masquerade)\b",
    re.IGNORECASE,
)


def _essence(rule: str) -> List[str]:
    return sorted(found.lower().strip() for found in _ESSENCE.findall(rule))  # a set is listed in any order


def _nft_chains(listed: str) -> Dict[str, List[List[str]]]:
    """Chain -> what each of its rules is about, from ``nft list table``."""
    found: Dict[str, List[List[str]]] = {}
    text = re.sub(r"\{[^{}\n]*(?:,\s*\n[^{}\n]*)+\}", lambda match: " ".join(match.group().split()), listed)
    for name, body in re.findall(r"^\s*chain (\w+) \{\n(.*?)^\s*\}$", text, re.MULTILINE | re.DOTALL):
        rules = [line for line in body.splitlines() if line.strip() and not line.strip().startswith("type ")]
        found[name] = [_essence(rule) for rule in rules]
    return found


def _has_chains(saved: str, chains: Chains) -> bool:
    """Is each chain in ``iptables-save`` output, with the rules it should have, and used?"""
    lines = saved.splitlines()
    return all(
        any(line == f"-A {hook} {_jump(hook)}" for line in lines)
        and [_essence(line) for line in lines if line.startswith(f"-A {_chain(hook)} ")]
        == [_essence(f"-A {_chain(hook)} {rule}") for rule in rules]
        for hook, rules in chains.items()
    )


def _chain(hook: str) -> str:
    return f"{TABLE}_{hook.lower()}"


def _jump(hook: str) -> str:
    return f"-m comment --comment {firewall.COMMENT} -j {_chain(hook)}"


def _load(binary: str, table: str, chains: Chains) -> None:
    """Fill our chains of an iptables ``table`` and have its own lead to them, all at once: naming a chain
    of ours empties it, and the others stay as they are (--noflush)."""
    lines = [f"*{table}", *(f":{_chain(hook)} - [0:0]" for hook in chains)]
    lines += [f"-A {_chain(hook)} {rule}" for hook, rules in chains.items() for rule in rules]
    for hook in chains:
        if not shell.run([binary, "-w", "-t", table, "-C", hook, *_jump(hook).split()]).ok:
            lines.append(f"-I {hook} 1 {_jump(hook)}")
    text = "\n".join([*lines, "COMMIT", ""])
    shell.run([f"{binary}-restore", "-w", "--noflush"], input=text).check("Keeping devices to the VPN")


def _unload(record: VpnRecord) -> None:
    """Take the rules out of the firewall, and end the connections made through the VPN: what still comes
    for them could leave by another way without the rules. That needs the conntrack command."""
    if shell.have("conntrack"):
        shell.run(["conntrack", "-D", "--mark", THROUGH])
    if record["backend"] == "iptables":
        for binary in _binaries():
            _take_out(binary)
        return
    for family in _families():
        shell.run(["nft", "delete", "table", family, TABLE])


def _take_out(binary: str) -> None:
    """Remove our chains; one that isn't there doesn't matter."""
    for table, hooks in (("mangle", ("PREROUTING", "INPUT", "FORWARD", "OUTPUT")), ("nat", ("POSTROUTING",))):
        for hook in hooks:
            shell.run([binary, "-w", "-t", table, "-D", hook, *_jump(hook).split()])
            shell.run([binary, "-w", "-t", table, "-F", _chain(hook)])
            shell.run([binary, "-w", "-t", table, "-X", _chain(hook)])


def _outside_known(record: VpnRecord) -> Optional[str]:
    """The VPN's interface, or the one it will have; None if that isn't known, so neither is what is outside it."""
    return record["interface"] or (record["setting"] if record["setting"] != vpnlink.AUTO else None)


def _mss(record: VpnRecord) -> int:
    return max(record["mtu"] - 40, 536)  # the IPv4 and TCP headers


def _iptables(record: VpnRecord, ipv6: bool) -> Dict[str, Chains]:
    """Table -> its chain -> the rules of ours, in the mangle table where no one else lets anything through."""
    ap, vpn = record["ap"], record["interface"]
    through, stopped = _iptables_who(record)
    asks = [f"{who} -p {p} -m {p} --dport 53 -j DROP" for who in [*through, *stopped] for p in _BOTH]
    if record["guest_dns"]:
        asks = [rule for rule in asks if not rule.startswith(f"-i {record['guest']} ")]
    if ipv6:
        refused = [f"{who} ! -o {ap} -j DROP" for who in [*through, *stopped]]
        return {"mangle": {"INPUT": asks, "FORWARD": refused}}
    answers = f"-m conntrack --ctstate DNAT --ctdir REPLY -m connmark --mark {OUTSIDE} -j RETURN"
    syn = "-p tcp -m tcp --tcp-flags SYN,RST SYN -j TCPMSS --set-mss"
    noted = f"-j CONNMARK --set-xmark {THROUGH}"
    outside = _outside_known(record)
    chains: Chains = {
        "PREROUTING": [f"{who} {rule}" for who in through for rule in (answers, f"-j MARK --set-xmark {MARK}")],
        "INPUT": asks,
        "FORWARD": [
            *(f"{who} -j DROP" for who in stopped),
            *(f"{who} {answers}" for who in through),
            *(f"{who} -o {ap} -j RETURN" for who in through),
            *(f"{who} -m conntrack --ctdir ORIGINAL {noted}" for who in through),
            *(f"{who} {f'! -o {vpn} ' if vpn else ''}-j DROP" for who in through),
        ],
    }
    if outside is not None:
        came = "-m conntrack --ctstate NEW -m conntrack --ctstate DNAT -j CONNMARK --set-xmark"
        chains["FORWARD"].append(f"! -i {outside} -o {ap} {came} {OUTSIDE}")
    if vpn is not None:
        ways = [f"-o {vpn}", *(f"-i {vpn} -o {name}" for name in (ap, record["guest"]))]
        chains["FORWARD"] += [f"{way} {syn} {_mss(record)}" for way in ways]
    back = f"-m conntrack --ctdir REPLY -m connmark --mark {THROUGH} -j"
    chains["FORWARD"] += [*(f"-o {name} {back} RETURN" for name in _sides(record)), f"{back} DROP"]
    refusals = ("-p tcp -m tcp --tcp-flags RST RST", "-p icmp -m icmp --icmp-type destination-unreachable")
    chains["OUTPUT"] = ["-o lo -j RETURN"]
    for address in record["addresses"]:
        elsewhere = f"-s {address}/32" + (f" ! -o {vpn}" if vpn else "")
        chains["OUTPUT"] += [f"{elsewhere} {refusal} -j DROP" for refusal in refusals]
    if record["gateway"] is not None:
        source = f"-s {record['gateway']}/32"
        if vpn is not None:
            chains["OUTPUT"].append(f"{source} -o {vpn} {noted}")
        chains["OUTPUT"] += [f"{source} -o {name} -j RETURN" for name in (ap, vpn) if name]
        chains["OUTPUT"].append(f"{source} -j DROP")
    nat: List[str] = []
    if vpn is not None:
        nat.append(f"-o {vpn} -m mark --mark {MARK} -j MASQUERADE")
        if record["gateway"] is not None:
            nat.append(f"-s {record['gateway']}/32 -o {vpn} -j MASQUERADE")
    return {"mangle": chains, "nat": {"POSTROUTING": nat}}


def _iptables_who(record: VpnRecord) -> Tuple[List[str], List[str]]:
    """The devices that go through the VPN, and those that go nowhere: chosen ones on the guest network."""
    if record["macs"] is None:
        return [f"-i {record['ap']}", f"-i {record['guest']}"], []
    own, guests = (
        [f"-i {name} -m mac --mac-source {mac.upper()}" for mac in record["macs"]] for name in _sides(record)
    )
    return own, guests


def _sides(record: VpnRecord) -> Tuple[str, str]:
    return record["ap"], record["guest"]


def _nft_who(record: VpnRecord) -> Tuple[List[str], List[str]]:
    """As _iptables_who."""
    if record["macs"] is None:
        return [f'iifname "{name}"' for name in _sides(record)], []
    devices = f"ether saddr {{ {', '.join(record['macs'])} }}"
    return [f'iifname "{record["ap"]}" {devices}'], [f'iifname "{record["guest"]}" {devices}']


def _nft_rules(record: VpnRecord, family: str) -> Chains:
    ap, vpn = f'"{record["ap"]}"', f'"{record["interface"]}"' if record["interface"] else None
    through, stopped = _nft_who(record)
    asking = [*through, *stopped]
    if record["guest_dns"]:
        asking = [who for who in asking if who != f'iifname "{record["guest"]}"']
    before = "priority filter - 2; policy accept;"
    chains: Chains = {
        "input": [f"type filter hook input {before}", *(f"{who} {p} dport 53 drop" for who in asking for p in _BOTH)],
    }
    if family == "ip6":
        refused = [f"{who} oifname != {ap} reject with icmpv6 type admin-prohibited" for who in [*through, *stopped]]
        chains["forward"] = [f"type filter hook forward {before}", *refused]
        return chains
    mark, outside_mark, through_mark = (each.partition("/")[0] for each in (MARK, OUTSIDE, THROUGH))
    noted = f"ct mark set ct mark or {through_mark}"
    answers = f"ct direction reply ct status dnat ct mark and {outside_mark} == {outside_mark}"
    outside, gateway = _outside_known(record), record["gateway"]
    chains["prerouting"] = [
        "type filter hook prerouting priority mangle; policy accept;",
        *(f"{who} {answers} accept" for who in through),
        *(f"{who} meta mark set meta mark or {mark}" for who in through),
    ]
    chains["forward"] = [
        f"type filter hook forward {before}",
        *(f"{who} drop" for who in stopped),
        *(f"{who} {answers} accept" for who in through),
        *(f"{who} oifname {ap} accept" for who in through),
        *(f"{who} ct direction original {noted}" for who in through),
        *(f"{who} {f'oifname != {vpn} ' if vpn else ''}drop" for who in through),
    ]
    if outside is not None:
        came = f'iifname != "{outside}" oifname {ap} ct state new ct status dnat'
        chains["forward"].append(f"{came} ct mark set ct mark or {outside_mark}")
    chains["output"] = [f"type filter hook output {before}"]
    if record["addresses"]:
        own = ", ".join(name for name in ('"lo"', vpn) if name)
        elsewhere = f"ip saddr {{ {', '.join(record['addresses'])} }} oifname != {{ {own} }}"
        refusals = ("tcp flags & rst == rst", "icmp type destination-unreachable")
        chains["output"] += [f"{elsewhere} {refusal} drop" for refusal in refusals]
    if gateway is not None:
        if vpn is not None:
            chains["output"].append(f"oifname {vpn} ip saddr {gateway} {noted}")
        ways = ", ".join(name for name in ('"lo"', ap, vpn) if name)
        chains["output"].append(f"ip saddr {gateway} oifname != {{ {ways} }} drop")
    chains["postrouting"] = ["type nat hook postrouting priority srcnat - 1; policy accept;"]
    if vpn is not None:
        size = f"tcp flags & (syn | rst) == syn tcp option maxseg size set {_mss(record)}"
        chains["forward"] += [f"oifname {vpn} {size}", f'iifname {vpn} oifname {{ {ap}, "{record["guest"]}" }} {size}']
        chains["postrouting"].append(f"oifname {vpn} meta mark and {mark} == {mark} masquerade")
        if gateway is not None:
            chains["postrouting"].append(f"oifname {vpn} ip saddr {gateway} masquerade")
    back = f"ct direction reply ct mark and {through_mark} == {through_mark}"
    chains["forward"].append(f'{back} oifname != {{ {ap}, "{record["guest"]}" }} drop')
    return chains


def _nft_ruleset(record: VpnRecord, family: str) -> str:
    between = "\n        "
    body = "\n".join(
        f"    chain {name} {{\n        {between.join(rules)}\n    }}"
        for name, rules in _nft_rules(record, family).items()
    )
    # As firewall.NftablesBackend: the table there was is replaced in one step.
    return f"table {family} {TABLE}\ndelete table {family} {TABLE}\ntable {family} {TABLE} {{\n{body}\n}}\n"


def _open_zone(record: VpnRecord) -> None:
    """Have firewalld let the devices ask the VPN's dnsmasq, where the hotspot is in a zone that is choosy:
    NetworkManager's own."""
    if record["backend"] != "firewalld":
        return
    zone = shell.out(["firewall-cmd", f"--get-zone-of-interface={record['ap']}"])
    if not zone or zone == firewall.AP_ZONE:
        return
    for protocol in _BOTH:
        port = f"{record['port']}/{protocol}"
        if shell.run(_zone(zone, "query", port)).ok:
            continue
        if [zone, port] not in record["zone_ports"]:
            record["zone_ports"].append([zone, port])
            _remember(record)
        shell.run(_zone(zone, "add", port)).check("firewalld: letting devices ask for names")


def _zone_is_open(record: VpnRecord) -> bool:
    """Are the ports opened in firewalld open still? A reload closes them, all at once: one tells."""
    return all(shell.run(_zone(zone, "query", port)).ok for zone, port in record["zone_ports"][-1:])


def _zone(zone: str, action: str, port: str) -> List[str]:
    return ["firewall-cmd", f"--zone={zone}", f"--{action}-port={port}"]


# ── the way to the VPN ────────────────────────────────────────────────────────


def _route(record: VpnRecord) -> None:
    """Route the marked packets, and the dnsmasq's, by a table of their own that ends nowhere."""
    last, own = _last_resort(), _own_route(record)
    shell.run(["ip", "-4", "route", "replace", *last, "table", ROUTES]).check("Routing devices to the VPN")
    shell.run(["ip", "-4", "route", "replace", *own, "table", ROUTES]).check("Routing devices to the VPN")
    for priority, what in _rules(record).items():
        if _ruled(priority, what):
            continue
        _forget_rules(priority)
        argv = ["ip", "-4", "rule", "add", "pref", priority, *what, "lookup", ROUTES]
        shell.run(argv).check("Routing devices to the VPN")
    if record["interface"] is None:
        # A VPN that is gone took its route with it; one that isn't the devices' any more didn't.
        shell.run(["ip", "-4", "route", "del", "default", "metric", "1", "table", ROUTES])
    else:
        argv = ["ip", "-4", "route", "replace", *_way(record), "table", ROUTES]
        shell.run(argv).check("Routing devices to the VPN")


def _last_resort() -> List[str]:
    return ["unreachable", "default", "metric", "9999"]


def _own_route(record: VpnRecord) -> List[str]:
    return [str(record["subnet"]), "dev", record["ap"]]  # the dnsmasq's answers


def _way(record: VpnRecord) -> List[str]:
    via = ["via", record["via"]] if record["via"] is not None else []
    return ["default", *via, "dev", str(record["interface"]), "metric", "1"]


def _rules(record: VpnRecord) -> Dict[str, List[str]]:
    return {RULE_MARKED: ["fwmark", MARK], RULE_DNS: ["from", str(record["gateway"]), "iif", "lo"]}


def _listed_rules(priority: str) -> List[str]:
    """The routing rules of ours with this priority, as ``ip rule`` shows them."""
    shown = shell.out(["ip", "-4", "rule", "show"]).splitlines()
    return [line for line in shown if line.startswith(f"{priority}:") and line.split()[-1] == ROUTES]


def _ruled(priority: str, what: List[str]) -> bool:
    listed = _listed_rules(priority)
    return len(listed) == 1 and " ".join(what) in listed[0]


def _forget_rules(priority: str) -> None:
    for _ in _listed_rules(priority):
        shell.run(["ip", "-4", "rule", "del", "pref", priority, "lookup", ROUTES])


def _routes(record: VpnRecord) -> bool:
    """Are the routes of ``record`` there?"""
    if record["gateway"] is None:
        return False
    shown = shell.out(["ip", "-4", "route", "show", "table", ROUTES])
    way = " ".join(_way(record)[:-2]) if record["interface"] is not None else ""
    return (
        "unreachable default" in shown
        and " ".join(_own_route(record)) in shown
        and way in shown
        and all(_ruled(priority, what) for priority, what in _rules(record).items())
    )


def _rp_filter(name: str) -> Path:
    return paths.IPV4_CONF / name / "rp_filter"


def _loosen_rp_filter(record: VpnRecord) -> None:
    """Take what the VPN brings from the internet even though this computer itself would send there by
    another way: a strict rp_filter (1) drops it. Noted in ``record``, to be put back."""
    name = record["interface"]
    if name is None:
        return
    values = {each: _read_rp_filter(each) for each in ("all", name)}
    if max(values.values()) != "1":
        return
    record["rp_filter"].setdefault(name, values[name])
    _remember(record)
    _write_rp_filter(name, "2")


def _read_rp_filter(name: str) -> str:
    try:
        return _rp_filter(name).read_text(encoding="utf-8").strip()
    except OSError:
        return "0"


def _write_rp_filter(name: str, value: str) -> None:
    try:
        _rp_filter(name).write_text(f"{value}\n", encoding="utf-8")
    except FileNotFoundError:
        pass  # the VPN is gone
    except OSError as exc:
        logger.warning("Could not set rp_filter=%s on %s: %s", value, name, exc)


# ── names ─────────────────────────────────────────────────────────────────────


def daemon() -> supervisor.Daemon:
    conf = f"--conf-file={paths.VPN_DNSMASQ_CONF}"
    return supervisor.Daemon(
        name="dnsmasq",
        instance="-vpn",
        foreground=["dnsmasq", "--keep-in-foreground", conf],
        background=["dnsmasq", conf, f"--pid-file={paths.VPN_DNSMASQ_PID}"],
        pidfile=paths.VPN_DNSMASQ_PID,
        conf=paths.VPN_DNSMASQ_CONF,
    )


def render(record: VpnRecord, blocked: Sequence[str]) -> str:
    """The dnsmasq that asks the VPN's servers, from the hotspot's address: _filter lets that out by the VPN
    alone, and _route sends it there."""
    return "\n".join(
        [
            f"port={record['port']}",
            f"interface={record['ap']}",
            "except-interface=lo",
            "bind-interfaces",
            "no-hosts",
            "no-resolv",
            "local=//",  # names without a dot are this network's, not the VPN's business
            *_servers(record),
            *blocked,
            "",
        ]
    )


def _answer(record: VpnRecord, blocked: Sequence[str], kind: Optional[str]) -> None:
    """Have the dnsmasq run as ``record`` says, on another port if a program has taken its own since."""
    sup = supervisor.get(kind)
    runs = sup.running(daemon())
    if runs and ports.in_use(record["port"], "udp"):
        try:
            if paths.VPN_DNSMASQ_CONF.read_text(encoding="utf-8") == render(record, blocked):
                return
        except OSError:
            pass  # not written yet
    taken = not runs and any(ports.in_use(record["port"], protocol) for protocol in _BOTH)
    for _ in range(2):
        if taken:
            record["port"] = _free_port()
            _remember(record)  # where the devices' questions are sent
        fsutil.atomic_write(paths.VPN_DNSMASQ_CONF, render(record, blocked), label=selinux.DNSMASQ)
        sup.start(daemon())  # in place of the one that runs
        # systemd-run doesn't say whether it could take the port: another program may have been faster.
        if ports.wait_until_used(record["port"], "udp") and sup.running(daemon()):
            return
        taken = True
    raise SetupError("The dnsmasq for the VPN's names didn't start.")


def _free_port() -> int:
    for port in range(FIRST_PORT, 65536):
        if not any(ports.in_use(port, protocol) for protocol in _BOTH):
            return port
    raise SetupError("Every port for the VPN's DNS is taken.")
