"""why-slow: what slows the hotspot, and what to do about it."""

from __future__ import annotations

import json

from ..config import store
from ..core import output
from ..core.output import C
from ..net import clients
from ..schema import SlowJson
from ..services import hotspot, slow
from .args import Args
from .status import EXIT_INACTIVE

NOTHING = "Nothing in the hotspot slows it down, as far as twinfi can see."
NOTHING_HINT = "If it is slow on this computer too, it's the internet connection itself. Measure: --speed"
MEASURED_HINT = "These are the speeds now; try again when it is slow."


def _show_speed(facts: slow.Facts) -> None:
    if facts.speed is None:
        return
    internet = facts.speed["internet_mbps"]
    output.detail(f"{'Internet':<20} {f'{internet:g} Mbit/s' if internet is not None else 'not measured'}")
    for client in facts.status["clients"]:
        rate = facts.speed["devices"].get(client["mac"])
        if rate is not None:
            name = client["name"] or client["hostname"] or client["mac"]
            output.detail(f"{name[:20]:<20} {rate:g} Mbit/s over the hotspot's Wi-Fi")


def cmd_why_slow(args: Args) -> int:
    live = hotspot.current()
    device = None
    if live and args.client:
        device = clients.resolve(clients.list_clients(live, store.load()["device_names"]), args.client).mac
    status = hotspot.status()
    facts = slow.look(status)
    if facts and live and args.speed:
        if not args.json:
            output.info("Measuring the speed…")
        facts.speed = slow.measure(live, status, device)
    found = slow.findings(facts, device) if facts else []
    if args.json:
        document: SlowJson = {"active": facts is not None, "findings": found, "speed": facts.speed if facts else None}
        print(json.dumps(document, indent=2))
        return 0
    if facts is None:
        output.info("Hotspot is not running.")
        return EXIT_INACTIVE
    output.head("twinfi — Why is it slow?")
    _show_speed(facts)
    for finding in found:
        output.blank()
        output.info(f"{C.BOLD}{finding['title']}{C.RESET}")
        output.detail(finding["detail"])
        output.detail(finding["fix"])
        if finding["settings"]:
            pairs = " ".join(f"--set {key}={value}" for key, value in finding["settings"].items())
            output.detail(f"sudo twinfi config {pairs} && sudo twinfi restart")
    if not found:
        output.ok(NOTHING)
        output.hint(NOTHING_HINT if facts.speed is None else MEASURED_HINT)
    output.blank()
    return 0
