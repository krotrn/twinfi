"""NAT/forwarding for hostapd mode, via whichever firewall the system uses.

Each backend's ``apply`` returns the data its ``revert`` needs, which is
stored in the runtime state, so teardown removes exactly what was added and
nothing the user configured.

* firewalld: rules added with iptables/nft are overridden by firewalld's own
  drop policies, so use firewalld itself (runtime-only changes). Nor can its
  zones override iptables' policy, which Docker sets to drop: direct rules
  let the hotspot's traffic pass there.
* iptables (legacy or nft shim): rules inserted at the top of each chain,
  tagged ``twinfi``, so they come before ufw/docker policies.
* nftables: a private ``ip twinfi`` table.

If forwarding was off, turning it on would also make this computer a router
between its other networks. A rule then drops whatever is forwarded but isn't
the hotspot's ("the fence"), for IPv6 too (:mod:`.ipv6`).

What :func:`apply` changes is also written to /run before it is changed, so a
start killed before it saved the hotspot's state is undone by the next start
or stop (:func:`clean_up`), as IPv6 sharing does.
"""

from __future__ import annotations

import json
import logging
import re
from contextlib import contextmanager
from typing import Dict, Iterator, List, Optional, Sequence, Set, Tuple, Union

from .. import state as state_store
from ..core import fsutil, paths, shell
from ..core.errors import SetupError
from ..schema import FirewallRecord, conforms
from . import iface

# A backend's own record of what it changed, for its revert().
UndoData = Dict[str, List[str]]
# In a backend's undo data: the hotspot interface whose devices may not be routed to each other.
ISOLATED = "isolated"
# And the one whose traffic is all this computer may forward (it forwarded nothing before).
FENCED = "fenced"
# With firewalld: the one whose traffic iptables lets pass, whatever its policy (Docker's is to drop).
PASSES = "passes"

logger = logging.getLogger(__name__)

COMMENT = "twinfi"
NETWORKMANAGER = "networkmanager"  # in a record: it shares the connection, see remember_forwarding


# ── IP forwarding ─────────────────────────────────────────────────────────────


def enable_forwarding() -> str:
    """Turn on IPv4 forwarding and return the previous value so stop can restore it."""
    try:
        previous = paths.IP_FORWARD.read_text().strip()
        if previous != "1":
            paths.IP_FORWARD.write_text("1\n")
        return previous
    except OSError as exc:
        raise SetupError(f"Could not enable IPv4 forwarding: {exc}") from exc


def restore_forwarding(previous: str) -> None:
    if previous and previous != "1":
        try:
            paths.IP_FORWARD.write_text(previous + "\n")
        except OSError as exc:
            logger.warning("Could not restore ip_forward=%s: %s", previous, exc)


# ── the fence ─────────────────────────────────────────────────────────────────


def fence(ap_iface: str) -> List[str]:
    """iptables arguments for forwarded traffic that isn't the hotspot's, IPv4 or IPv6."""
    return ["!", "-i", ap_iface, "!", "-o", ap_iface]


def nft_fence(*ifaces: str) -> str:
    """The nftables rule that drops forwarded traffic of none of ``ifaces``, IPv4 or IPv6."""
    own = f'"{ifaces[0]}"' if len(ifaces) == 1 else f"""{{ {", ".join(f'"{name}"' for name in ifaces)} }}"""
    return f"iifname != {own} oifname != {own} drop"


def _marks(ap_iface: str, isolate: bool, fenced: bool) -> UndoData:
    """Undo data for the drops that not every hotspot has."""
    return {mark: [ap_iface] for mark, wanted in ((ISOLATED, isolate), (FENCED, fenced)) if wanted}


# ── Backends ──────────────────────────────────────────────────────────────────


class IptablesBackend:
    name = "iptables"
    OWN_TABLES = {("ip", "filter"), ("ip6", "filter")}  # see caveats

    @staticmethod
    def caveats(ap_iface: str, ipv6: bool = False) -> List[str]:
        # iptables may run on nftables (iptables-nft) next to native nftables tables, such
        # as Arch's default nftables.conf, whose drop policies twinfi's rules can't override.
        # Its own "ip filter" table doesn't count: twinfi's rules come first there (ufw, Docker).
        # ip6tables' "ip6 filter" table likewise, for IPv6.
        return nft_drop_caveats(ap_iface, IptablesBackend.OWN_TABLES, ipv6)

    @staticmethod
    def rules(
        ap_iface: str, subnet: str, isolate: bool = False, fenced: bool = False
    ) -> List[Tuple[str, str, List[str]]]:
        tag = ["-m", "comment", "--comment", COMMENT]
        # Each rule is inserted first, so the drop, listed last, comes before the accepts.
        hairpin = [("filter", "FORWARD", ["-i", ap_iface, "-o", ap_iface, *tag, "-j", "DROP"])] if isolate else []
        return [
            # No "-o <iface>": traffic may leave via ethernet, a VPN, or WiFi.
            ("nat", "POSTROUTING", ["-s", subnet, "!", "-d", subnet, *tag, "-j", "MASQUERADE"]),
            # This computer forwards only for the hotspot (it forwarded nothing before).
            *([("filter", "FORWARD", [*fence(ap_iface), *tag, "-j", "DROP"])] if fenced else []),
            ("filter", "FORWARD", ["-i", ap_iface, *tag, "-j", "ACCEPT"]),
            (
                "filter",
                "FORWARD",
                ["-o", ap_iface, "-m", "conntrack", "--ctstate", "RELATED,ESTABLISHED", *tag, "-j", "ACCEPT"],
            ),
            # DHCP and DNS from clients, in case INPUT defaults to DROP (ufw).
            ("filter", "INPUT", ["-i", ap_iface, "-p", "udp", "--dport", "67", *tag, "-j", "ACCEPT"]),
            ("filter", "INPUT", ["-i", ap_iface, "-p", "udp", "--dport", "53", *tag, "-j", "ACCEPT"]),
            ("filter", "INPUT", ["-i", ap_iface, "-p", "tcp", "--dport", "53", *tag, "-j", "ACCEPT"]),
            *hairpin,
        ]

    def apply(self, ap_iface: str, subnet: str, isolate: bool = False, fenced: bool = False) -> UndoData:
        applied = []
        try:
            for table, chain, spec in self.rules(ap_iface, subnet, isolate, fenced):
                shell.run(["iptables", "-w", "-t", table, "-I", chain, "1", *spec]).check(f"iptables {chain} rule")
                applied.append((table, chain, spec))
        except SetupError:
            for table, chain, spec in reversed(applied):
                shell.run(["iptables", "-w", "-t", table, "-D", chain, *spec])
            raise
        return _marks(ap_iface, isolate, fenced)

    def revert(self, ap_iface: str, subnet: str, data: UndoData) -> None:
        isolate, fenced = ap_iface in data.get(ISOLATED, []), ap_iface in data.get(FENCED, [])
        for table, chain, spec in self.rules(ap_iface, subnet, isolate, fenced):
            shell.run(["iptables", "-w", "-t", table, "-D", chain, *spec])


class NftablesBackend:
    name = "nftables"
    TABLE = "twinfi"
    OWN_TABLES = {("ip", TABLE), ("ip6", TABLE)}

    @classmethod
    def ruleset(cls, ap_iface: str, subnet: str, isolate: bool = False, fenced: bool = False) -> str:
        hairpin = f'iifname "{ap_iface}" oifname "{ap_iface}" drop\n        ' if isolate else ""
        # The guest network's traffic too (guestwall.py), if there comes to be one: no accept elsewhere undoes a drop.
        fence_rule = f"\n        {nft_fence(ap_iface, iface.guest_name(ap_iface))}" if fenced else ""
        # Declare, delete, then define the table in one atomic load: a table
        # left by a crash is replaced instead of getting a second copy of the rules.
        return f"""table ip {cls.TABLE}
delete table ip {cls.TABLE}
table ip {cls.TABLE} {{
    chain postrouting {{
        type nat hook postrouting priority srcnat; policy accept;
        ip saddr {subnet} ip daddr != {subnet} masquerade
    }}
    chain forward {{
        type filter hook forward priority filter - 1; policy accept;
        {hairpin}iifname "{ap_iface}" accept
        oifname "{ap_iface}" ct state established,related accept{fence_rule}
    }}
}}
"""

    def apply(self, ap_iface: str, subnet: str, isolate: bool = False, fenced: bool = False) -> UndoData:
        ruleset = self.ruleset(ap_iface, subnet, isolate, fenced)
        shell.run(["nft", "-f", "-"], input=ruleset).check("Loading nftables rules")
        return _marks(ap_iface, isolate, fenced)  # to know; deleting the table removes everything

    @staticmethod
    def caveats(ap_iface: str, ipv6: bool = False) -> List[str]:
        return nft_drop_caveats(ap_iface, NftablesBackend.OWN_TABLES, ipv6)

    def revert(self, ap_iface: str, subnet: str, data: UndoData) -> None:
        shell.run(["nft", "delete", "table", "ip", self.TABLE])


def dropping_hooks(ruleset: str, skip_tables: Set[Tuple[str, str]]) -> Set[str]:
    """Hooks ("input", "forward") that a base chain of ``nft list ruleset`` output drops by default.

    Tables in ``skip_tables`` (family, name) don't count.
    """
    hooks: Set[str] = set()
    table: Optional[Tuple[str, str]] = None
    for line in ruleset.splitlines():
        words = line.split()
        if len(words) >= 3 and words[0] == "table":
            table = (words[1], words[2])
            continue
        hook = re.search(r"\bhook (input|forward)\b", line)
        if hook and table not in skip_tables and re.search(r"\bpolicy drop\b", line):
            hooks.add(hook.group(1))
    return hooks


def _tables(ruleset: str) -> Set[Tuple[str, str]]:
    return {(w[1], w[2]) for w in (line.split() for line in ruleset.splitlines()) if len(w) >= 3 and w[0] == "table"}


def _dropped(skip_tables: Set[Tuple[str, str]], ipv6: bool) -> Set[str]:
    if not shell.have("nft"):
        return set()
    ruleset = shell.out(["nft", "list", "ruleset"])
    if not ipv6:
        skip_tables = skip_tables | {table for table in _tables(ruleset) if table[0] == "ip6"}
    return dropping_hooks(ruleset, skip_tables)


def input_dropped(ap_iface: str, ports: Sequence[int], ipv6: bool = False) -> bool:
    """Is there a chain that twinfi's rules can't override, which drops what devices send to these ``ports`` of
    this computer, as far as its own rules tell? Not when each port has a rule there that accepts it."""
    backend = detect()
    if isinstance(backend, FirewalldBackend) or "input" not in _dropped(backend.OWN_TABLES, ipv6):
        return False
    ruleset = shell.out(["nft", "list", "ruleset"])
    chains = re.findall(r"^\s*chain \S+ \{\n(.*?)^\s*\}", ruleset, re.MULTILINE | re.DOTALL)
    dropping = [body for body in chains if re.search(r"\bhook input\b.*\bpolicy drop\b", body)]
    return not dropping or not all(_accepts(body, ap_iface, port) for body in dropping for port in ports)


def _accepts(chain: str, ap_iface: str, port: int) -> bool:
    """Does a rule of this nftables chain accept UDP to ``port`` from the hotspot's devices?"""
    for rule in chain.splitlines():
        found = re.search(r"\b(?:udp|th) dport (\{[^}]*\}|\S+)", rule)
        other = re.search(r'\biif(?:name)? "([^"]+)"', rule)
        if not re.search(r"\baccept\b", rule) or found is None or (other and other.group(1) != ap_iface):
            continue
        ranges = [each.partition("-") for each in re.findall(r"\d+(?:-\d+)?", found.group(1))]
        if any(int(first) <= port <= int(last or first) for first, _, last in ranges):
            return True
    return False


def nft_drop_caveats(ap_iface: str, skip_tables: Set[Tuple[str, str]], ipv6: bool = False) -> List[str]:
    """A drop in any table's base chain is final, so twinfi's own accepts can't override it.

    Tables of the ip6 family only matter when devices get IPv6 too.
    """
    hooks = _dropped(skip_tables, ipv6)
    notes = []
    if "forward" in hooks:
        notes.append(
            "Another nftables forward chain has 'policy drop', so clients may get no internet: "
            f"allow forwarding from {ap_iface} in your nftables config."
        )
    if "input" in hooks:
        also = ", ICMPv6 and UDP 547" if ipv6 else ""
        notes.append(
            "Another nftables input chain has 'policy drop', so clients may get no address or DNS: "
            f"allow UDP 67 and UDP/TCP 53{also} on {ap_iface} in your nftables config."
        )
    return notes


AP_ZONE = "trusted"  # firewalld's zone for the hotspot's interface


class FirewalldBackend:
    name = "firewalld"

    def __init__(self) -> None:
        self._planned: Optional[List[str]] = None  # the zones plan() wrote down, which apply() then changes

    @staticmethod
    def caveats(ap_iface: str, ipv6: bool = False) -> List[str]:
        return []

    @staticmethod
    def _fw(*args: str) -> shell.Result:
        return shell.run(["firewall-cmd", *args])

    @staticmethod
    def uplink_interfaces() -> List[str]:
        text = shell.out(["ip", "-4", "route", "show", "default"])
        return sorted(set(re.findall(r"\bdev\s+(\S+)", text)))

    @staticmethod
    def _direct(action: str, ap_iface: str, mark: str) -> shell.Result:
        """Add or remove the direct rules that ``mark`` stands for, until one fails; lower numbers go first."""
        rules = {
            ISOLATED: [["0", "-i", ap_iface, "-o", ap_iface, "-j", "DROP"]],
            PASSES: [
                ["1", "-i", ap_iface, "-j", "ACCEPT"],
                # DNAT: a forwarded port (net/forwards.py).
                ["1", "-o", ap_iface, "-m", "conntrack", "--ctstate", "RELATED,ESTABLISHED,DNAT", "-j", "ACCEPT"],
            ],
            FENCED: [["2", *fence(ap_iface), "-j", "DROP"]],
        }[mark]
        change = ("--direct", f"--{action}-rule", "ipv4", "filter", "FORWARD")
        result = FirewalldBackend._fw(*change, *rules[0])
        for rule in rules[1:]:
            if result.ok or action == "remove":
                result = FirewalldBackend._fw(*change, *rule)
        return result

    def uplink_zones(self) -> List[str]:
        zones = set()
        for dev in self.uplink_interfaces():
            zone = shell.out(["firewall-cmd", f"--get-zone-of-interface={dev}"])
            zones.add(zone or shell.out(["firewall-cmd", "--get-default-zone"]))
        return sorted(zone for zone in zones if zone)

    def unmasqueraded_zones(self) -> List[str]:
        """The uplinks' zones that don't masquerade yet: those :meth:`apply` will make masquerade."""
        return [zone for zone in self.uplink_zones() if not self._fw(f"--zone={zone}", "--query-masquerade").ok]

    def plan(self, ap_iface: str, isolate: bool = False, fenced: bool = False) -> UndoData:
        """What :meth:`apply` will change, so it can be written down first: undoing it all is safe."""
        self._planned = self.unmasqueraded_zones()
        return {"masquerade_zones": list(self._planned), PASSES: [ap_iface], **_marks(ap_iface, isolate, fenced)}

    def apply(self, ap_iface: str, subnet: str, isolate: bool = False, fenced: bool = False) -> UndoData:
        self._fw(f"--zone={AP_ZONE}", f"--add-interface={ap_iface}").check("firewalld: trusting the hotspot interface")
        done: UndoData = {}
        zones: List[str] = []
        try:
            if isolate:
                self._direct("add", ap_iface, ISOLATED).check("firewalld: keeping devices apart")
                done[ISOLATED] = [ap_iface]
            done[PASSES] = [ap_iface]  # some of them, if not all
            self._direct("add", ap_iface, PASSES)  # fails without iptables, which then has no policy either
            if fenced:
                result = self._direct("add", ap_iface, FENCED)
                if result.ok:
                    done[FENCED] = [ap_iface]
                else:  # direct rules need iptables, which may be missing: share anyway (caveats() says so)
                    logger.warning("firewalld didn't add the rule against routing other networks: %s", result.stderr)
            for zone in self._planned if self._planned is not None else self.unmasqueraded_zones():
                self._fw(f"--zone={zone}", "--add-masquerade").check(f"firewalld: masquerade on {zone}")
                zones.append(zone)
        except SetupError:
            self.revert(ap_iface, subnet, {"masquerade_zones": zones, **done})
            raise
        return {"masquerade_zones": zones, **done}

    def revert(self, ap_iface: str, subnet: str, data: UndoData) -> None:
        self._fw(f"--zone={AP_ZONE}", f"--remove-interface={ap_iface}")
        for mark in (ISOLATED, PASSES, FENCED):
            if ap_iface in data.get(mark, []):
                self._direct("remove", ap_iface, mark)
        for zone in data.get("masquerade_zones", []):
            self._fw(f"--zone={zone}", "--remove-masquerade")


BACKENDS = {b.name: b for b in (FirewalldBackend, IptablesBackend, NftablesBackend)}


Backend = Union[FirewalldBackend, IptablesBackend, NftablesBackend]


_firewalld: List[Optional[bool]] = []  # inside one_look(): whether it runs, once that was asked


@contextmanager
def one_look() -> Iterator[None]:
    """Ask only once whether firewalld runs: firewall-cmd takes a third of a second to say so."""
    if _firewalld:
        yield
        return
    _firewalld.append(None)
    try:
        yield
    finally:
        _firewalld.clear()


def _firewalld_runs() -> bool:
    known = _firewalld[0] if _firewalld else None
    if known is None:
        known = shell.have("firewall-cmd") and shell.run(["firewall-cmd", "--state"]).ok
        if _firewalld:
            _firewalld[0] = known
    return known


def detect() -> Backend:
    if _firewalld_runs():
        return FirewalldBackend()
    if shell.have("iptables"):
        return IptablesBackend()
    if shell.have("nft"):
        return NftablesBackend()
    raise SetupError(
        "No firewall tool found to share the internet connection.",
        hints=["Install iptables or nftables."],
    )


def by_name(name: str) -> Optional[Backend]:
    """The backend a record names, or None for a name this version doesn't know."""
    backend = BACKENDS.get(name)
    return backend() if backend is not None else None


def apply(ap_iface: str, subnet: str, isolate: bool = False) -> FirewallRecord:
    """Enable forwarding + NAT; with ``isolate``, never route between two devices on ``ap_iface``.
    If forwarding was off, nothing but the hotspot's traffic is forwarded. Returns undo data
    for :func:`revert`."""
    # What a killed start left, or a hotspot whose state is damaged (this start takes its place):
    # never a second copy of the rules, nor its forwarding taken for how this computer always is.
    _undo_remembered()
    backend = detect()
    previous = forwarding()
    fenced = previous == "0"  # else it routes already (Docker, virtual machines, a VPN): leave that alone
    # Written down before any change, so what a killed start leaves is undone in full.
    if isinstance(backend, FirewalldBackend):
        planned = backend.plan(ap_iface, isolate, fenced)
    else:
        planned = _marks(ap_iface, isolate, fenced)
    record: FirewallRecord = {"backend": backend.name, "ip_forward_prev": previous, "data": planned}
    try:
        _remember(ap_iface, subnet, record)
    except OSError as exc:
        raise SetupError(f"Could not write {paths.FIREWALL_SHARED}: {exc}") from exc
    applied = False
    try:
        enable_forwarding()
        record["data"] = backend.apply(ap_iface, subnet, isolate, fenced)
        applied = True
        _remember(ap_iface, subnet, record)  # with all the backend's undo data
    except (SetupError, OSError) as exc:
        # A SetupError from apply has taken back its own rules; anything else may not have. The
        # planned or applied undo data then: removing a rule that was never added does nothing.
        if applied or not isinstance(exc, SetupError):
            backend.revert(ap_iface, subnet, record["data"])
        restore_forwarding(previous)
        _forget()
        if isinstance(exc, SetupError):
            raise
        raise SetupError(f"Could not write {paths.FIREWALL_SHARED}: {exc}") from exc
    return record


def remember_forwarding(ap_iface: str) -> FirewallRecord:
    """For a hotspot that NetworkManager shares: it turns IPv4 forwarding on, and never off again. Returns undo
    data for :func:`revert`, written down first, as :func:`apply` does."""
    _undo_remembered()
    record: FirewallRecord = {"backend": NETWORKMANAGER, "ip_forward_prev": forwarding(), "data": {}}
    try:
        _remember(ap_iface, "", record)
    except OSError as exc:
        raise SetupError(f"Could not write {paths.FIREWALL_SHARED}: {exc}") from exc
    return record


def forwarding() -> str:
    try:
        return paths.IP_FORWARD.read_text().strip()
    except OSError as exc:
        raise SetupError(f"Could not enable IPv4 forwarding: {exc}") from exc


def caveats(ap_iface: str, record: FirewallRecord, ipv6: bool = False) -> List[str]:
    """What the user should know about the firewall: rules outside twinfi's that may stop clients
    reaching the internet, and a fence that couldn't be added.

    ``ipv6``: devices get IPv6 too.
    """
    backend = by_name(record.get("backend", ""))
    if backend is None:
        return []
    notes = backend.caveats(ap_iface, ipv6)
    if record.get("ip_forward_prev") == "0" and FENCED not in record.get("data", {}):
        notes.append(
            "While the hotspot runs, this computer may also route traffic between its other networks: "
            f"{backend.name} couldn't add the rule against it."
        )
    return notes


def revert(ap_iface: str, subnet: str, record: FirewallRecord) -> None:
    """Undo :func:`apply`. Never fails on a damaged record: stop must always finish."""
    _revert(ap_iface, subnet, record)
    left = _remembered()
    if left is not None and left != (ap_iface, subnet, record):
        _revert(*left)  # a start killed after this one was saved: its rules too
    _forget()


def _forget() -> None:
    """Forget what apply wrote down; never fails (a record left is undone again: harmless)."""
    try:
        fsutil.remove(paths.FIREWALL_SHARED)
    except OSError as exc:
        logger.warning("Could not remove %s: %s", paths.FIREWALL_SHARED, exc)


def clean_up() -> None:
    """Undo what a start that was killed before it saved its state left behind; never fails."""
    if state_store.damaged():
        return  # it may be a hotspot that still runs: its rules stay (as reap_stale leaves it)
    _undo_remembered()


def _undo_remembered() -> None:
    left = _remembered()
    if left is not None:
        logger.info("Removing the NAT rules or IPv4 forwarding a start that didn't finish left for %s.", left[0])
        revert(*left)


def _revert(ap_iface: str, subnet: str, record: FirewallRecord) -> None:
    if not record:
        return
    backend = by_name(record.get("backend", ""))
    if record.get("backend") == NETWORKMANAGER:
        pass  # the rules are its own
    elif backend is None:
        logger.warning(
            "The hotspot's firewall record names no known backend (%r); its NAT rules may remain until a reboot.",
            record.get("backend"),
        )
    else:
        backend.revert(ap_iface, subnet, record.get("data", {}))
    restore_forwarding(record.get("ip_forward_prev", ""))


# ── what apply changed, kept in /run until it's undone ────────────────────────


def _remember(ap_iface: str, subnet: str, record: FirewallRecord) -> None:
    paths.ensure_run_dir()
    document = {"ap": ap_iface, "subnet": subnet, "record": record}
    fsutil.atomic_write(paths.FIREWALL_SHARED, json.dumps(document), mode=0o600)


def _remembered() -> Optional[Tuple[str, str, FirewallRecord]]:
    """The interface, subnet and record of the last :func:`apply` not undone yet, if any."""
    try:
        data: object = json.loads(paths.FIREWALL_SHARED.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    ap_iface, subnet, record = data.get("ap"), data.get("subnet"), data.get("record")
    if not (isinstance(ap_iface, str) and ap_iface and isinstance(subnet, str) and conforms(record, FirewallRecord)):
        return None
    return ap_iface, subnet, record
