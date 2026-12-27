"""Let the hotspot's devices reach the page for phones, where the firewall would drop them (ufw).

firewalld trusts the hotspot's interface, but not NetworkManager's own hotspots: their zone gets
the port. twinfi can't override another nftables chain that drops. What is added is written down
before that.
"""

from __future__ import annotations

import json
import logging
from typing import List, Optional

from ..core import fsutil, paths, shell
from ..core.errors import SetupError
from ..schema import PhonePortRecord, conforms
from . import firewall

logger = logging.getLogger(__name__)


def _rule(record: PhonePortRecord) -> List[str]:
    match = ["-i", record["ap"], "-p", "tcp", "--dport", str(record["port"])]
    return [*match, "-m", "comment", "--comment", firewall.COMMENT, "-j", "ACCEPT"]


def open_port(ap_iface: str, port: int) -> None:
    close_port()
    backend = firewall.detect()
    if isinstance(backend, firewall.FirewalldBackend):
        zone = shell.out(["firewall-cmd", f"--get-zone-of-interface={ap_iface}"]) or firewall.AP_ZONE
        if zone == firewall.AP_ZONE or _firewalld(zone, "query", port).ok:
            return
        _write({"ap": ap_iface, "port": port, "zone": zone})
        _firewalld(zone, "add", port).check("Letting phones in")
    elif isinstance(backend, firewall.IptablesBackend):
        record: PhonePortRecord = {"ap": ap_iface, "port": port, "zone": None}
        _write(record)
        shell.run(["iptables", "-w", "-t", "filter", "-I", "INPUT", "1", *_rule(record)]).check("Letting phones in")


def _firewalld(zone: str, action: str, port: int) -> shell.Result:
    return shell.run(["firewall-cmd", f"--zone={zone}", f"--{action}-port={port}/tcp"])


def _write(record: PhonePortRecord) -> None:
    try:
        paths.ensure_run_dir()
        fsutil.atomic_write(paths.PHONE_PORT_SHARED, json.dumps(record), mode=0o600)
    except OSError as exc:
        raise SetupError(f"Could not write {paths.PHONE_PORT_SHARED}: {exc}") from exc


def close_port() -> None:
    """Remove what :func:`open_port` added, also in a run that was killed; never fails."""
    record = _remembered()
    if record is not None:
        if record["zone"] is not None:
            removed = _firewalld(record["zone"], "remove", record["port"])
        else:
            removed = shell.run(["iptables", "-w", "-t", "filter", "-D", "INPUT", *_rule(record)])
        # Killed (systemd ends the page and what it runs at once), timed out, or the firewall was busy: still
        # there, for `twinfi stop` or the next start to remove. Any other failure: it wasn't there.
        if removed.returncode < 0 or removed.returncode in (4, 124):
            logger.warning("Could not close the port for phones yet: %s", removed.message())
            return
    try:
        fsutil.remove(paths.PHONE_PORT_SHARED)
    except OSError as exc:
        logger.warning("Could not remove %s: %s", paths.PHONE_PORT_SHARED, exc)


def _remembered() -> Optional[PhonePortRecord]:
    try:
        record: object = json.loads(paths.PHONE_PORT_SHARED.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return record if conforms(record, PhonePortRecord) else None
