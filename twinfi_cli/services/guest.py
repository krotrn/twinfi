"""The guest network: turning it on and off, and keeping it in line with the settings."""

from __future__ import annotations

import logging
from typing import List, Optional

from .. import state as state_store
from ..config import model, sites, store, validate
from ..core.errors import HardwareError, SetupError, TwinfiError, UsageError
from ..hw import capability, interfaces
from ..net import adlist, guestwall, hostapd, sitefilter
from ..net.strategies import guest
from ..net.strategies.base import DeviceRules
from ..schema import Config, Join
from ..state import HotspotState
from . import detect, lifecycle

logger = logging.getLogger(__name__)

NEEDS_HOSTAPD = "It needs hostapd (method)."
NEEDS_CARD = "This Wi-Fi card can't run a second hotspot network next to its Wi-Fi connection."
FAILED = "No guest network: "  # how the note about it starts


def guest_has_password(config: Config, password: Optional[str], profile: Optional[str] = None) -> bool:
    """Is that the password of the guest network of ``profile`` (None: the active one)?"""
    name = profile if profile in config["profiles"] else model.active_name(config)
    return password is not None and store.load_guest(name).get("password") == password


def turn_on_guest(ssid: Optional[str], password: Optional[str], profile: Optional[str] = None) -> Optional[str]:
    """Give ``profile`` (None: the active one) a guest network, and the running hotspot too. The name and
    the password are those given, else those it had last. What is in the way of using it now, or None.
    The caller holds the command lock."""
    config, st = store.load(), lifecycle.current()
    _require_card(config, st)
    profile = profile if profile in config["profiles"] else model.active_name(config)
    settings, known = config["profiles"][profile], store.load_guest(profile)
    was = settings["guest_ssid"]
    ssid = ssid or was or known.get("ssid") or _default_ssid(settings["ssid"])
    password = password or known.get("password") or validate.generate_password()
    join = state_store.load_join() if st is not None else None
    if password in (settings["password"], join["password"] if join else None, *store.load_people(profile).values()):
        raise UsageError("Your own network has that password: guests could join it. Choose another.")
    if join is not None and ssid == join["ssid"]:
        raise UsageError("The guest network needs a name of its own, or devices can't tell the two apart.")
    model.set_guest_ssid(config, ssid, profile)
    store.save_guest(config, profile, ssid, password)  # first: a network must not be without one
    store.save(config)
    if st is None:
        return None
    try:
        _sync(st, config)
    except SetupError:
        if known:  # as it was, or it would fail again at each start
            store.save_guest(config, profile, known["ssid"], known["password"])
        model.set_guest_ssid(config, was, profile)
        store.save(config)
        follow_guest(st)
        state_store.save(st)
        raise
    return guest_problem()


def turn_off_guest(profile: Optional[str] = None) -> bool:
    """Take the guest network away; its name and password are kept for the next time. False if there
    was none. The caller holds the command lock."""
    config, st = store.load(), lifecycle.current()
    was = model.profile_or_active(config, profile)["guest_ssid"]
    if was is not None:
        model.set_guest_ssid(config, None, profile)
        store.save(config)
    return (_sync(st, config) if st is not None else False) or was is not None


def guest_join(profile: Optional[str] = None) -> Join:
    """What guests join with (root)."""
    config = store.load()
    name = profile if profile in config["profiles"] else model.active_name(config)
    ssid, password = config["profiles"][name]["guest_ssid"], store.load_guest(name).get("password")
    if ssid is None:
        raise UsageError("There is no guest network.", hints=["Turn it on: sudo twinfi guest on"])
    if password is None:
        raise TwinfiError("The guest network's password is lost.", hints=["Make a new one: sudo twinfi guest on"])
    return {"ssid": ssid, "password": password, "hidden": False}


def guest_problem() -> Optional[str]:
    """Why guests can't join the running hotspot's guest network now; None if they can, or none runs."""
    st = lifecycle.current()
    if st is None or guest.on_air(st):
        return None
    if st.method != "hostapd":
        return NEEDS_HOSTAPD
    failed = next((note for note in st.notes if note.startswith(FAILED)), None)
    return failed[len(FAILED) :] if failed else "Restart the hotspot to apply: sudo twinfi restart"


def follow_guest(st: HotspotState, config: Optional[Config] = None) -> List[str]:
    """Bring the guest network in line with the settings (None: as saved); notes on what went wrong, which
    never keeps the hotspot itself from working. The caller holds the command lock, and saves ``st``."""
    if lifecycle.settings_lost(st):
        return []  # it stays as it is
    st.notes = [note for note in st.notes if not note.startswith(FAILED)]
    try:
        _follow(st, config or store.load())
    except SetupError as exc:
        logger.warning("No guest network: %s %s", exc.message, " ".join(exc.hints))
        note = f"{FAILED}{exc.message}"
        st.notes.append(note)
        return [note]
    return []


def guest_is_well(st: HotspotState) -> bool:
    """Is the guest network of ``st``, if it has one, on the air, with a wall that knows this computer's networks?"""
    return st.guest is None or (guest.on_air(st) and guestwall.covers_networks())


def mend_guest() -> None:
    """Put right what :func:`guest_is_well` found; if that fails, there is none, and a note says why.
    The caller holds the command lock."""
    st = lifecycle.current()
    if st is not None and st.guest is not None:
        follow_guest(st)
        state_store.save(st)


def _sync(st: HotspotState, config: Config) -> bool:
    st.notes = [note for note in st.notes if not note.startswith(FAILED)]
    try:
        return _follow(st, config)
    except SetupError as exc:
        if exc.message == NEEDS_HOSTAPD:
            return False  # saved for a hotspot that can (guest_problem says so)
        raise
    finally:
        state_store.save(st)


def _follow(st: HotspotState, config: Config) -> bool:
    settings = model.profile_or_active(config, st.profile)
    ssid = settings["guest_ssid"]
    if ssid is None:
        return guest.sync(st, None)
    if st.method != "hostapd":
        raise SetupError(NEEDS_HOSTAPD)
    if st.guest is None and not capability.probe(st.base_interface).guest_network:
        raise SetupError(NEEDS_CARD)
    name = st.profile if st.profile in config["profiles"] else model.active_name(config)
    password = store.load_guest(name).get("password")
    if password is None:
        raise SetupError("its password is lost (sudo twinfi guest on makes a new one).")
    rules = DeviceRules.of(settings)
    blocked = sitefilter.lines(sites.names([*rules.sites, *(adlist.load() if rules.ads else [])]))
    wpa3 = st.security == "wpa2/wpa3" and hostapd.can_offer_wpa3(password)
    return guest.sync(st, guest.GuestNetwork(ssid, password, wpa3, st.metered, blocked))


def _require_card(config: Config, st: Optional[HotspotState]) -> None:
    """HardwareError if the card can't do it; one that isn't plugged in now may."""
    if st is not None:
        name = st.base_interface
    else:
        cards = [i for i in interfaces.client_interfaces() if config["interface"] in (None, i.name)]
        if not cards:
            return
        name = detect.target_interface(cards).name
    if not capability.probe(name).guest_network:
        raise HardwareError(NEEDS_CARD, hints=["See what it can do: twinfi detect"])


def _default_ssid(ssid: str) -> str:
    """The hotspot's name with "Guest" after it, in the 32 bytes a name can have."""
    return ssid.encode("utf-8")[:26].decode("utf-8", "ignore") + " Guest"
