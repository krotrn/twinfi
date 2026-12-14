#!/usr/bin/env python3
"""USB scan and recommendation command implementations."""

import argparse
import platform
from typing import List, Tuple

from ..core.output import C, head, info, ok, warn
from ..hw.usb import USB_CHIPSET_DB, UsbWifiDevice, scan_usb_wifi
from ..services import detect


def _kernel_version() -> str:
    return platform.release().split("-")[0]


def cmd_scan_usb(args: argparse.Namespace) -> int:
    head("twinfi — USB WiFi Adapter Scan")
    print()

    devices = scan_usb_wifi()

    if not devices:
        info("No USB WiFi adapters detected.")
        info("Plug in a USB adapter, then run:  twinfi scan-usb")
        print()
        info("Don't have one? Run:  twinfi recommend")
        print()
        return 0

    info(f"Found {len(devices)} USB WiFi device(s):")
    print()

    for dev in devices:
        cs = dev.chipset_db
        vid_pid = f"{dev.vid}:{dev.pid}"

        if dev.driver_cd:
            print(f"  {C.BOLD}Wi-Fi adapter in driver-CD mode{C.RESET}  [{vid_pid}]")
            print(f"       Name:    {dev.name}")
            warn("It shows up as a USB drive holding its Windows driver, not as a Wi-Fi adapter yet.")
            info("Install usb_modeswitch (it switches such adapters when they are plugged in),")
            info("then unplug the adapter, plug it back in and run:  twinfi scan-usb")
        elif cs:
            ap_sta_icon = f"{C.GREEN}✔ AP+STA{C.RESET}" if cs.ap_sta else f"{C.RED}✘ no AP+STA{C.RESET}"
            print(f"  {C.BOLD}{cs.chipset}{C.RESET}  [{vid_pid}]  {cs.wifi_gen}  {ap_sta_icon}")
            print(f"       Name:    {dev.name}")
            print(f"       Driver:  {dev.driver or C.DIM + 'not loaded' + C.RESET}")
            iface_display = dev.interface or f"{C.DIM}not assigned{C.RESET}"
            print(f"       Iface:   {iface_display}")
            print(f"       Kernel:  {cs.min_kernel}+ required for AP mode")
            if cs.notes:
                print(f"       Note:    {C.DIM}{cs.notes}{C.RESET}")

            if cs.ap_sta and dev.interface:
                print()
                ok("This adapter supports AP+STA. Use it as your hotspot interface:")
                info(f"  sudo twinfi config --set interface={dev.interface}")
                info("  sudo twinfi start")
            elif cs.ap_sta and not dev.interface:
                print()
                warn("Adapter is recognized but has no kernel interface assigned.")
                info("Two likely causes:")
                info("  1. Driver not loaded — check:  lsmod | grep " + (cs.driver or "mt7921u"))
                info("  2. Missing firmware — check:   sudo dmesg | grep firmware")
        else:
            print(f"  {C.DIM}Unknown chipset{C.RESET}  [{vid_pid}]")
            print(f"       Name:    {dev.name}")
            print(f"       Driver:  {dev.driver or C.DIM + 'unknown' + C.RESET}")
            iface_display = dev.interface or f"{C.DIM}not assigned{C.RESET}"
            print(f"       Iface:   {iface_display}")
            warn("This chipset is not in twinfi's database.")
            info("Run:  twinfi detect   to check AP+STA via iw list")

        print()

    kernel_ver = _kernel_version()
    _warn_kernel_if_needed(devices, kernel_ver)
    return 0


def _warn_kernel_if_needed(devices: List[UsbWifiDevice], kernel_ver: str) -> None:
    def parse_ver(v: str) -> Tuple[int, ...]:
        try:
            return tuple(int(x) for x in v.split(".")[:2])
        except ValueError:
            return (0, 0)

    running = parse_ver(kernel_ver)
    for dev in devices:
        if dev.chipset_db:
            required = parse_ver(dev.chipset_db.min_kernel)
            if running < required:
                warn(
                    f"{dev.chipset_db.chipset} requires kernel {dev.chipset_db.min_kernel}+, "
                    f"but you're running {kernel_ver}."
                )
                info("AP mode will not work until you upgrade your kernel.")


def cmd_recommend(args: argparse.Namespace) -> int:
    head("twinfi — USB Adapter Recommendations")
    print()

    if detect.builtin_supports_ap_sta():
        ok("Your built-in card already supports AP+STA simultaneously.")
        ok("You don't need a USB dongle.")
        info("Run:  sudo twinfi start")
        print()
        return 0

    capable_plugged = detect.capable_usb_adapters()
    if capable_plugged:
        ok("You already have a compatible USB adapter plugged in:")
        for dev, chipset in capable_plugged:
            print(
                f"     {C.BOLD}{chipset.chipset}{C.RESET}  [{dev.vid}:{dev.pid}]"
                f"  iface: {dev.interface or C.DIM + 'not yet assigned' + C.RESET}"
            )
        print()
        info("Configure it:  sudo twinfi config --set interface=<iface>")
        info("Then start:    sudo twinfi start")
        print()
        return 0

    warn("Your built-in card does not support concurrent AP+STA.")
    warn("A USB WiFi dongle is needed to run a hotspot without dropping WiFi.")
    print()
    head("Recommended USB Adapters")
    print()

    recommended = [cs for cs in USB_CHIPSET_DB if cs.ap_sta]
    for cs in recommended:
        wifi_color = C.CYAN if "6" in cs.wifi_gen or "7" in cs.wifi_gen else C.DIM
        print(f"  {C.BOLD}{cs.chipset}{C.RESET}  {wifi_color}{cs.wifi_gen}{C.RESET}  (kernel {cs.min_kernel}+)")
        print(f"       Driver:  {cs.driver}  (in-kernel, plug and play)")
        print(f"       Search:  {C.YELLOW}{cs.buy_search}{C.RESET}")
        if cs.notes:
            print(f"       Notes:   {C.DIM}{cs.notes}{C.RESET}")
        print()

    info("After plugging in an adapter, run:  twinfi scan-usb")
    info("to verify it's detected, then:    sudo twinfi config --set interface=<iface>")
    print()

    kernel_ver = _kernel_version()
    info(f"Your kernel: {kernel_ver}")
    print()
    return 0
