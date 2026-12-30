"""dnsmasq configuration for DHCP + DNS forwarding on the hotspot interface."""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional

from ..core import paths, selinux
from ..core.errors import SetupError
from . import ports, supervisor

_DOMAIN_RE = re.compile(
    r"^(?=.{1,253}$)[a-z0-9_]([a-z0-9_-]{0,61}[a-z0-9_])?(\.[a-z0-9_]([a-z0-9_-]{0,61}[a-z0-9_])?)*$"
)
MAX_DOMAINS = 6
READY_SECONDS = 10.0  # a long ad list takes a slow computer a while


@dataclass
class DnsmasqConfig:
    interface: str
    gateway: str
    dhcp_start: str
    dhcp_end: str
    leases_file: str
    # The host's DNS search domains, handed to devices so single-word names
    # (e.g. "intranet") resolve for them as they do on this computer.
    search_domains: List[str] = field(default_factory=list)
    # Tell Android devices the connection is metered (DHCP option 43), so they save
    # data; NetworkManager's own shared connections do the same.
    metered: bool = False
    fixed: Dict[str, str] = field(default_factory=dict)  # MAC -> the address it always gets
    blocked: List[str] = field(default_factory=list)  # the options that block sites (net/sitefilter.py)
    # For the guest network: names of this computer's own network lead nowhere.
    guests: bool = False
    upstream: Optional[str] = None  # the only DNS server to ask, such as "10.42.42.1#10153"; None: this computer's
    # IPv6 for devices: router advertisements for the prefix (SLAAC), DNS by stateless DHCPv6.
    ipv6_prefix: Optional[str] = None
    ipv6_gateway: Optional[str] = None


def search_domains(text: str) -> List[str]:
    """Search domains from resolv.conf text (``search``, or the older ``domain``); the last line wins."""
    found: List[str] = []
    for line in text.splitlines():
        words = line.split("#", 1)[0].split()
        if words and words[0] in ("search", "domain"):
            found = words[1:]
    domains = []
    for name in found:
        name = name.lower().rstrip(".")
        # Only plain names go into dnsmasq.conf: nothing that could add an option.
        if _DOMAIN_RE.match(name) and name not in domains:
            domains.append(name)
    return domains[:MAX_DOMAINS]


def host_search_domains() -> List[str]:
    try:
        return search_domains(paths.RESOLV_CONF.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return []


def render(cfg: DnsmasqConfig) -> str:
    # DNS is forwarded to the host's own resolvers (/etc/resolv.conf, including
    # systemd-resolved's stub). Hard-coding public DNS broke captive portals,
    # corporate networks that block outside DNS, and internal hostnames.
    return (
        "\n".join(
            [
                f"interface={cfg.interface}",
                "bind-interfaces",
                f"listen-address={cfg.gateway}",
                "except-interface=lo",
                f"dhcp-range={cfg.dhcp_start},{cfg.dhcp_end},255.255.255.0,12h",
                f"dhcp-option=option:router,{cfg.gateway}",
                f"dhcp-option=option:dns-server,{cfg.gateway}",
                f"dhcp-leasefile={cfg.leases_file}",
                "dhcp-authoritative",
                "domain-needed",
                "bogus-priv",
            ]
            + (
                [
                    f"dhcp-option=option:domain-name,{cfg.search_domains[0]}",
                    f"dhcp-option=option:domain-search,{','.join(cfg.search_domains)}",
                ]
                if cfg.search_domains
                else []
            )
            + (["dhcp-option-force=43,ANDROID_METERED"] if cfg.metered else [])
            + [f"dhcp-host={mac},{address}" for mac, address in sorted(cfg.fixed.items())]
            + (["no-hosts", "stop-dns-rebind"] if cfg.guests else [])
            + (["no-resolv", f"server={cfg.upstream}"] if cfg.upstream is not None else [])
            + _ipv6_lines(cfg)
            + cfg.blocked
        )
        + "\n"
    )


def start(sup: supervisor.Supervisor, daemon: supervisor.Daemon, gateway: str) -> None:
    """Start ``daemon``, which serves the devices from ``gateway``; SetupError if it doesn't stay up.

    Started by itself, dnsmasq says so when it can't run. systemd-run returns before it has even
    read its configuration, and a hotspot without it gives devices no address.
    """
    sup.start(daemon)
    if sup.kind != "systemd":
        return
    deadline = time.monotonic() + READY_SECONDS
    while sup.running(daemon):
        # One that runs but isn't seen to answer may be all right: the watcher notices if it ends.
        if ports.answers_at(gateway, 53) or time.monotonic() >= deadline:
            return
        time.sleep(0.05)
    logs = sup.logs(daemon)
    raise SetupError(
        f"dnsmasq, which gives devices their addresses, didn't start.{selinux.explain(logs)}",
        hints=logs.splitlines()[-4:],
    )


def _ipv6_lines(cfg: DnsmasqConfig) -> List[str]:
    if not (cfg.ipv6_prefix and cfg.ipv6_gateway):
        return []
    network, _, length = cfg.ipv6_prefix.partition("/")
    return [
        f"listen-address={cfg.ipv6_gateway}",
        "enable-ra",
        f"dhcp-range={network},ra-stateless,{length},12h",
        "dhcp-option=option6:dns-server,[::]",  # dnsmasq's own address
    ] + ([f"dhcp-option=option6:domain-search,{','.join(cfg.search_domains)}"] if cfg.search_domains else [])


def parse_leases(text: str) -> List[Dict[str, str]]:
    """Parse a dnsmasq lease file: ``<expiry> <mac> <ip> <hostname> <client-id>``."""
    leases = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 4:
            continue
        leases.append({"mac": parts[1].lower(), "ip": parts[2], "hostname": "" if parts[3] == "*" else parts[3]})
    return leases
