"""detect: what can this machine's WiFi hardware do, and which method will twinfi use."""

from __future__ import annotations

import json
from typing import Mapping, Sequence

from ..core import output
from ..core.output import C
from ..hw.capability import HardwareCapability
from ..hw.interfaces import WifiInterface
from ..net import channels
from ..schema import Verdict
from ..services import detect
from .args import Args


def cmd_detect(args: Args) -> int:
    found = detect.report()
    if args.json:
        print(json.dumps(found.to_dict(), indent=2))
        return 0
    output.head("twinfi — Hardware Detection")
    output.blank()
    _show_interfaces(found.ifaces)
    _show_capability(found.target, found.cap)
    _show_methods(found.methods)
    _show_verdict(found.verdict)
    output.blank()
    return 0


def _show_interfaces(ifaces: Sequence[WifiInterface]) -> None:
    output.info(f"Found {len(ifaces)} WiFi interface(s):")
    for i in ifaces:
        link = (
            f"connected to {C.GREEN}{i.connected_ssid}{C.RESET}"
            if i.connected_ssid
            else f"{C.DIM}not connected{C.RESET}"
        )
        output.detail(f"{C.BOLD}{i.name}{C.RESET}  [{i.mac}]  {link}")


def _show_capability(target: WifiInterface, cap: HardwareCapability) -> None:
    output.head(f"Capability report for {target.name}")
    if cap.driver:
        output.info(f"Driver:   {cap.driver}")
    if cap.chipset:
        output.info(f"Chipset:  {cap.chipset}")
    output.blank()
    _row("AP mode (hotspot)", cap.supports_ap)
    _row("STA mode (WiFi client)", cap.supports_sta)
    _row("AP + STA at the same time", cap.ap_sta)
    _row("Guest network next to them", cap.guest_network)
    if cap.ap_sta:
        _row("AP on a different channel than STA", not cap.same_channel_required)
        if cap.same_channel_required:
            _row("Wi-Fi Direct group on its own channel", cap.p2p_go_own_channel)
    _row("Hotspot on 5 GHz", channels.hosts_on(cap.ap_frequencies, "a"))
    if cap.combinations:
        output.blank()
        output.info("Interface combinations reported by the driver:")
        for combo in cap.combinations:
            output.detail(f"{C.DIM}{combo}{C.RESET}")


def _show_methods(methods: Mapping[str, str]) -> None:
    output.head("Methods")
    for name, status in methods.items():
        colour = C.GREEN if status == "ready" else C.YELLOW
        output.detail(f"{name:<8} {colour}{status}{C.RESET}")


def _show_verdict(verdict: Verdict) -> None:
    output.head("Verdict")
    say = output.ok if verdict["mode"] == "ap+sta" else {"warn": output.warn}.get(verdict["level"], output.err)
    for msg in verdict["messages"]:
        say(msg)
    for msg in verdict.get("warnings", []):
        output.warn(msg)
    if verdict["mode"] == "single":
        _show_usb_way_out()
    output.info(f"Next: {verdict['next']}")


def _show_usb_way_out() -> None:
    """A single-channel card can't keep WiFi; a second adapter can."""
    capable = detect.capable_usb_adapters()
    if not capable:
        output.info("Keep WiFi with a USB adapter: twinfi recommend")
        return
    output.ok("A compatible USB adapter is plugged in:")
    for dev, chipset in capable:
        output.detail(f"{chipset.chipset}  iface: {dev.interface or 'not yet assigned'}")
    output.info("Use it: sudo twinfi config --set interface=<iface>")


def _row(label: str, value: bool) -> None:
    icon = f"{C.GREEN}✔{C.RESET}" if value else f"{C.RED}✘{C.RESET}"
    text = f"{C.GREEN}yes{C.RESET}" if value else f"{C.RED}no{C.RESET}"
    output.detail(f"{icon}  {label:<36} {text}")
