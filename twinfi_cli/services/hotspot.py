"""Start, stop and inspect the hotspot.

This layer turns configuration + hardware facts into a :class:`StartContext`,
tries the strategies in order and records the result. It never prints how to
fix things itself; errors carry hints and the CLI renders them.
"""

from __future__ import annotations

import copy
import os
from dataclasses import dataclass, field, replace
from typing import Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .. import state as state_store
from ..config import model, store
from ..core import fsutil, lock, log, output, paths
from ..core.errors import AlreadyRunning, HardwareError, PermissionDenied, SetupError, TwinfiError, UsageError
from ..hw import capability, interfaces
from ..net import channels, clients, iface, nm, strategies
from ..net.strategies import StartContext, Strategy
from ..net.transaction import Transaction
from ..schema import Config, Join, JoinStatus, ResumeOptions, Status
from ..state import HotspotState
from . import autostart


def require_root(action: str = "This command") -> None:
    if os.geteuid() != 0:
        raise PermissionDenied(f"{action} needs root.", hints=["Run it with sudo."])


@dataclass
class StartOptions:
    method: Optional[str] = None  # None: the profile's ``method`` setting
    allow_disconnect: bool = False
    wait_sta: float = 0.0
    interface: Optional[str] = None
    basic_radio: bool = False  # plain 20 MHz, whatever the width setting says
    # Start with this profile without making it the active one: an automatic restart
    # keeps the running hotspot's profile even after `twinfi profile use`. None: the active one.
    profile: Optional[str] = None
    # A restart by a watcher, not a start someone asked for: it gives way to `twinfi stop`.
    automatic: bool = False


class StopRequested(TwinfiError):
    """An automatic restart was refused because `twinfi stop` ran meanwhile."""


def request_stop() -> None:
    """Note that the user stopped the hotspot, so no watcher brings it back.

    A watcher may be about to restart it (it saw the hotspot go down while
    ``stop`` took it apart, or it waits for the WiFi). Cleared by the next
    start that isn't automatic.
    """
    paths.ensure_run_dir()
    fsutil.atomic_write(paths.STOP_REQUEST, "", mode=0o644)


def load_settings(opts: StartOptions) -> Config:
    """The configuration a start uses: ``opts.profile``'s settings, else the active profile's.

    Not saved: the active profile stays what it is. An unknown profile, or one with
    no password yet, gives the active one.
    """
    config = store.load()
    name = opts.profile
    profile = config["profiles"].get(name) if name else None
    if not name or name == model.active_name(config) or profile is None or not profile["password"]:
        return config
    config = copy.deepcopy(config)
    model.use_profile(config, name)
    return config


@dataclass
class StartResult:
    state: HotspotState
    strategy: Strategy
    generated_password: Optional[str] = None
    skipped: Dict[str, str] = field(default_factory=dict)


# ── liveness ──────────────────────────────────────────────────────────────────


def is_alive(st: HotspotState) -> bool:
    if not state_store.interface_exists(st.ap_interface):
        return False
    if not iface.is_broadcasting(st.ap_interface):
        return False
    if st.method == "hostapd":
        return strategies.HostapdStrategy.daemons_running(st)
    if st.method == "p2p":
        return strategies.P2pStrategy.daemons_running(st)
    return True


def _reap_stale() -> None:
    st = state_store.load()
    if st is None:
        return
    if is_alive(st):
        raise AlreadyRunning(
            f"A hotspot is already running on {st.ap_interface} ('{st.ssid}').",
            hints=["Stop it first: sudo twinfi stop"],
        )
    output.warn("Cleaning up a hotspot that stopped unexpectedly.")
    strategies.for_state(st).stop(st)
    state_store.clear()


# ── start ─────────────────────────────────────────────────────────────────────


def select_interface(configured: Optional[str], override: Optional[str]) -> interfaces.WifiInterface:
    """The interface to host on: ``override``, else the configured one, else the best client interface."""
    ifaces = interfaces.client_interfaces()
    if not ifaces:
        raise HardwareError("No WiFi interfaces found.", hints=["Check: twinfi detect"])
    wanted = override or configured
    if wanted:
        for candidate in ifaces:
            if candidate.name == wanted:
                return candidate
        raise UsageError(
            f"Configured interface '{wanted}' not found.",
            hints=["Reset to auto-detect: sudo twinfi config --set interface=auto", "List interfaces: twinfi detect"],
        )

    def preference(i: interfaces.WifiInterface) -> Tuple[bool, bool, str]:
        # The interface that carries the current WiFi connection first.
        return i.connected_ssid is None, i.state != "UP", i.name

    return min(ifaces, key=preference)


def ensure_password(config: Config) -> Optional[str]:
    """Generate and save a random password if the active profile has none."""
    if config.get("password"):
        return None
    password = store.generate_password()
    model.set_field(config, "password", password)
    store.save(config)
    return password


def resolve_method(config: Config, opts: StartOptions) -> str:
    """``--method`` for this run, else the profile's setting."""
    return opts.method or config.get("method") or "auto"


# Methods that never share the WiFi's channel: the hotspot may use any channel the card allows.
OWN_CHANNEL_METHODS = ("p2p", "nmcli-single")


@dataclass
class ChannelChoice:
    plan: channels.ChannelPlan
    notes: List[str]  # the hotspot's channel explained, in words for the user
    problem: Optional[HardwareError] = None  # why the WiFi's channel can't host, if it can't

    @property
    def sta_channel_usable(self) -> bool:
        return self.problem is None


def choose_channel(
    cap: capability.HardwareCapability,
    sta_channel: Optional[channels.Channel],
    config: Config,
    method: str,
    allow_disconnect: bool,
    scan: Callable[[], Iterable[Tuple[int, int]]],
) -> ChannelChoice:
    """Share the WiFi's channel when the card needs to, else pick one; ``scan`` runs only for the latter."""
    allowed = channels.allowed_channels(cap.ap_frequencies)
    band, wanted = config["band"], config.get("channel")
    problem = None
    shared: Optional[channels.ChannelPlan] = None
    try:
        shared = channels.plan(sta_channel, cap.same_channel_required, band, wanted, (), allowed)
    except HardwareError as exc:
        if not (allow_disconnect or cap.p2p_go_own_channel or method in OWN_CHANNEL_METHODS):
            raise
        # The WiFi's channel can't host an AP. A Wi-Fi Direct group on a channel
        # of its own still can, or (if the user accepts dropping WiFi) the
        # single-interface method: either way, on a channel the card allows.
        problem = exc

    def own_channel() -> channels.ChannelPlan:
        return channels.plan(None, cap.same_channel_required, band, wanted, scan(), allowed)

    notes = [f"{problem.message.split('. ')[0]}."] if problem else []
    # The WiFi's channel, when the hotspot has to share it.
    tied = sta_channel if problem is None and cap.same_channel_required else None
    if tied is None:
        plan = own_channel()  # not tied to the WiFi: scan and pick
    elif method in OWN_CHANNEL_METHODS:
        # Forced to a method with its own channel: keep the WiFi's channel only
        # when it is what the settings ask for anyway (no radio switching then).
        # "auto" is happy on the WiFi's band, unless the WiFi drops anyway.
        wanted_band = band
        if band == "auto":
            wanted_band = tied.band if method == "p2p" else channels.pick_band(wanted, allowed)
        if wanted not in (None, "auto") or tied.band != wanted_band:
            plan = own_channel()
        else:
            plan = channels.ChannelPlan(tied, "the same as your WiFi's, so the radio doesn't have to switch")
    else:
        assert shared is not None  # tied implies the shared plan succeeded
        plan = shared
        notes.extend(_sharing_notes(cap, tied, band, wanted))
    notes.extend(plan.notes)  # what couldn't be followed, before what was done instead
    notes.append(f"Channel {plan.channel.number} ({plan.channel.label}): {plan.reason}.")
    return ChannelChoice(plan, notes, problem)


def _sharing_notes(
    cap: capability.HardwareCapability, tied: channels.Channel, band: str, wanted: Optional[str]
) -> List[str]:
    """Settings the hotspot can't follow because it shares the WiFi's channel."""
    if band not in ("auto", tied.band):
        hint = (
            "To always use your band, set method to p2p (Wi-Fi Direct; shares the radio's speed)."
            if cap.p2p_go_own_channel
            else "This card can't run the hotspot on another channel while connected."
        )
        return [
            f"Your band setting is {channels.Channel(1, band).label}, but the hotspot is on "
            f"{tied.label} because it shares your WiFi's channel. {hint}"
        ]
    if wanted not in (None, "auto") and int(wanted) != tied.number:
        return [f"Your channel setting ({wanted}) is not used: the hotspot shares your WiFi's channel."]
    return []


Hardware = Tuple[interfaces.WifiInterface, capability.HardwareCapability, Optional[interfaces.StaLink]]


def _wait_for_wifi(opts: StartOptions) -> None:
    """Wait up to ``opts.wait_sta`` seconds for the WiFi to connect, unless the start can't go ahead anyway."""
    if current() is not None:
        return  # the start refuses at once
    try:
        base = select_interface(load_settings(opts)["interface"], opts.interface)
    except TwinfiError:
        return  # the start reports it
    interfaces.wait_for_sta(base.name, opts.wait_sta)


def _hardware(config: Config, opts: StartOptions) -> Hardware:
    """The interface to host on, what it can do, and its WiFi connection (waiting for it if asked)."""
    base = select_interface(config["interface"], opts.interface)
    cap = capability.probe(base.name)
    if not cap.supports_ap:
        raise HardwareError(
            f"{base.name} does not support AP (hotspot) mode.",
            hints=["See which USB adapters work: twinfi recommend"],
        )
    link = interfaces.wait_for_sta(base.name, opts.wait_sta) if opts.wait_sta else interfaces.sta_link(base.name)
    return base, cap, link


def build_context(config: Config, opts: StartOptions, method: str, hardware: Hardware) -> StartContext:
    base, cap, link = hardware
    sta_channel = channels.from_freq(link.freq) if link else None
    choice = choose_channel(
        cap,
        sta_channel,
        config,
        method,
        opts.allow_disconnect,
        scan=lambda: list(channels.parse_nmcli_scan(nm.scan(base.name))),
    )
    plan = choice.plan
    output.dbg("Channel plan", channel=plan.channel.number, band=plan.channel.band, reason=plan.reason)
    notes = list(choice.notes)
    if opts.basic_radio:
        notes.append("Using the most compatible speed settings, because the connection dropped with faster ones.")
    password = config["password"]
    if not password:  # ensure_password() set one; unreadable only without root
        raise PermissionDenied("Can't read the hotspot password.", hints=["Run with sudo."])
    return StartContext(
        base=base,
        capability=cap,
        ssid=config["ssid"],
        password=password,
        channel=plan.channel,
        country=interfaces.reg_country(cap.phy or base.phy),
        sta_ssid=link.ssid if link else None,
        allow_disconnect=opts.allow_disconnect,
        sta_channel_usable=choice.sta_channel_usable,
        hidden=bool(config.get("hidden")),
        allowed_macs=list(config.get("allowed_macs") or []),
        blocked=list(config.get("blocked_macs") or []),
        channel_problem=choice.problem,
        notes=notes,
        sta_channel=sta_channel,
        width="20" if opts.basic_radio else config["width"],
        security=config["security"],
    )


def start(opts: StartOptions, candidates: Optional[Sequence[Strategy]] = None) -> StartResult:
    require_root("Starting the hotspot")
    if opts.wait_sta:
        # Wait for the WiFi before taking the lock: after resume or at boot this can
        # take half a minute, and every other twinfi action would fail meanwhile.
        _wait_for_wifi(opts)
        opts = replace(opts, wait_sta=0.0)
    with lock.command_lock("start"):
        if opts.automatic:
            if paths.STOP_REQUEST.exists():
                raise StopRequested("The hotspot was stopped with twinfi stop; not restarting it.")
        else:
            fsutil.remove(paths.STOP_REQUEST)
        _reap_stale()
        config = load_settings(opts)
        generated = ensure_password(config)  # only ever the active profile's: the others have one
        method = resolve_method(config, opts)
        hardware = _hardware(config, opts)
        ctx = build_context(config, opts, method, hardware)
        methods = candidates if candidates is not None else strategies.candidates(method)

        result, skipped, failures = _try_methods(ctx, method, methods)
        if result is None and failures and _may_change_band(config, ctx):
            output.warn("The hotspot didn't start on 5 GHz. Trying 2.4 GHz.")
            ctx = build_context({**config, "band": "bg"}, opts, method, hardware)
            ctx.notes.insert(0, "The hotspot didn't start on 5 GHz, so it uses 2.4 GHz.")
            result, skipped, failures = _try_methods(ctx, method, methods)
        if result is not None:
            result.generated_password = generated
            result.state.profile = model.active_name(config)
            result.state.start_options = resume_options(replace(opts, profile=result.state.profile))
            # Every limit is saved in the profile, so a restart (the watcher's too) keeps them.
            _restore_limits(result.state, config.get("client_limits") or {})
            state_store.save(result.state)
            state_store.save_join(result.state.ssid, ctx.password, ctx.hidden)
            return result

        hints = [f"{name}: {why}" for name, why in skipped.items()] + failures
        if ctx.channel_problem is not None:
            # Say why the WiFi's channel doesn't work, not only why each method was skipped.
            problem = ctx.channel_problem
            tried = [h for h in hints if h.startswith(("p2p:", "nmcli-single:"))]
            raise HardwareError(problem.message, hints=problem.hints + tried)
        raise TwinfiError("Could not start the hotspot.", hints=hints)


def _restore_limits(st: HotspotState, limits: Dict[str, int]) -> None:
    """Apply ``limits`` to the new hotspot; say which couldn't be."""
    for mac, kbps in limits.items():
        try:
            clients.set_limit(st, mac, kbps)
        except TwinfiError as exc:
            st.notes.append(f"The speed limit for {mac} was lost: {exc.message}")


def resume_options(opts: StartOptions) -> ResumeOptions:
    """The options of ``opts`` that the profile doesn't hold, to start the same way after resume."""
    return {
        "method": opts.method,
        "interface": opts.interface,
        "allow_disconnect": opts.allow_disconnect,
        "profile": opts.profile,
    }


def with_resume_options(opts: StartOptions, saved: Mapping[str, object]) -> StartOptions:
    """``opts`` completed with ``saved`` (from :func:`resume_options`); what ``opts`` sets itself wins."""
    method, interface, profile = saved.get("method"), saved.get("interface"), saved.get("profile")
    return replace(
        opts,
        profile=opts.profile or (profile if isinstance(profile, str) else None),
        method=opts.method or (method if isinstance(method, str) else None),
        interface=opts.interface or (interface if isinstance(interface, str) else None),
        allow_disconnect=opts.allow_disconnect or saved.get("allow_disconnect") is True,
    )


def _may_change_band(config: Config, ctx: StartContext) -> bool:
    """Was 5 GHz twinfi's own pick, not the user's setting or the WiFi's channel?"""
    return (
        config["band"] == "auto"
        and config["channel"] == "auto"
        and ctx.channel.band == "a"
        and ctx.channel != ctx.sta_channel
    )


def _try_methods(
    ctx: StartContext, method: str, candidates: Sequence[Strategy]
) -> Tuple[Optional[StartResult], Dict[str, str], List[str]]:
    """Start with the first method that works: (result or None, why others were skipped, what failed)."""
    skipped: Dict[str, str] = {}
    failures: List[str] = []
    for strategy in candidates:
        reason = strategy.unavailable(ctx)
        if reason:
            skipped[strategy.name] = reason
            output.dbg("Strategy unavailable", strategy=strategy.name, reason=reason)
            continue
        output.info(f"Using {strategy.description}")
        if not strategy.keeps_wifi and ctx.sta_ssid:
            output.warn(f"Your WiFi connection to '{ctx.sta_ssid}' will drop while the hotspot runs.")
        try:
            with Transaction() as tx:
                st = strategy.start(ctx, tx)
                st.notes = _decision_notes(method, strategy, ctx, skipped, failures) + st.notes
                state_store.save(st)
                tx.commit()
        except SetupError as exc:
            output.warn(f"{strategy.name}: {exc.message}")
            failures.append(f"{strategy.name}: {exc.message}")
            continue
        log.event("info", "hotspot_started", method=st.method, channel=st.channel, notes=st.notes)
        return StartResult(st, strategy, skipped=skipped), skipped, failures
    return None, skipped, failures


def _decision_notes(
    method: str, strategy: Strategy, ctx: StartContext, skipped: Dict[str, str], failures: List[str]
) -> List[str]:
    """Why the hotspot runs the way it does, in words for the user (CLI, status, GUI, log)."""
    if method != "auto":
        notes = [f"Method {strategy.name}: chosen in your settings."]
    elif not skipped and not failures:
        notes = [f"Method {strategy.name}: the best one for this card and setup."]
    else:
        by_reason: Dict[str, List[str]] = {}
        for name, why in skipped.items():
            by_reason.setdefault(why, []).append(name)
        passed = [
            f"{' and '.join(names)} {'was' if len(names) == 1 else 'were'} skipped ({why})"
            for why, names in by_reason.items()
        ]
        passed += [f"{failure} (failed)" for failure in failures]
        notes = [f"Method {strategy.name}: " + "; ".join(passed) + "."]
    return notes + ctx.notes


# ── stop / status ─────────────────────────────────────────────────────────────


def stop() -> Optional[HotspotState]:
    require_root("Stopping the hotspot")
    with lock.command_lock("stop"):
        st = state_store.load()
        if st is None:
            return None
        if st.client_limits and state_store.interface_exists(st.ap_interface):
            clients.clear_limits(st)
        strategies.for_state(st).stop(st)
        state_store.clear()
        return st


def current() -> Optional[HotspotState]:
    """The running hotspot, or None (also when the recorded one has died)."""
    st = state_store.load()
    return st if st is not None and is_alive(st) else None


def join_details(config: Config) -> Optional[JoinStatus]:
    """Name, password and hidden flag phones use to join, or None before a password exists.

    While the hotspot runs, those of the running network (the profile may have
    changed since), with ``"restart_needed"`` set when the profile no longer matches.
    Root only: it reads the password.
    """
    saved: Optional[Join] = None
    if config["password"]:
        saved = {"ssid": config["ssid"], "password": config["password"], "hidden": config["hidden"]}
    running = state_store.load_join() if current() is not None else None
    if running is None:
        return None if saved is None else {**saved, "restart_needed": False}
    return {**running, "restart_needed": saved is not None and saved != running}


def status() -> Status:
    st = state_store.load()
    live = st if st is not None and is_alive(st) else None
    config = store.load()
    return {
        "active": live is not None,
        "stale": st is not None and live is None,
        "hotspot": live.to_dict() if live else None,
        "clients": [c.to_dict() for c in clients.list_clients(live)] if live else [],
        "interfaces": [interfaces.to_json(i) for i in interfaces.list_wifi_interfaces()],
        "autostart": autostart.info(),
        "config": {
            "active_profile": model.active_name(config),
            "profiles": model.profile_names(config),
            "ssid": config["ssid"],
            "band": config["band"],
            "channel": config["channel"],
            "width": config["width"],
            "security": config["security"],
            "method": config["method"],
            "interface": config["interface"],
            "hidden": config["hidden"],
            "allowed_macs": config["allowed_macs"],
            "blocked_macs": config["blocked_macs"],
            "client_limits": config["client_limits"],
        },
    }


def runs_other_profile(config: Config) -> Optional[str]:
    """The running hotspot's profile when it isn't the active one, else None."""
    st = current()
    if st is None or st.profile is None or st.profile == model.active_name(config):
        return None
    return st.profile


def remember_block(mac: str, blocked: bool, profile: Optional[str] = None) -> bool:
    """Save ``mac`` in (or remove it from) a profile's blocklist, for later starts.

    The profile is ``profile`` if it still exists, else the active one. True if
    that changed the list. The caller holds the command lock.
    """
    config = store.load()
    changed = model.set_blocked(config, mac, blocked, profile)
    if changed:
        store.save(config)
    return changed


def remember_limit(mac: str, kbps: Optional[int], profile: Optional[str] = None) -> bool:
    """Save a speed limit (None: remove it) in a profile, as remember_block. The caller holds the command lock."""
    config = store.load()
    changed = model.set_limit(config, mac, kbps, profile)
    if changed:
        store.save(config)
    return changed


def apply_limits(limits: Optional[Dict[str, int]]) -> Optional[str]:
    """Bring the running hotspot's speed limits in line with ``limits``, the profile's new ones.

    Returns what happened, in words for the user, or None when nothing changed.
    The caller holds the command lock.
    """
    st = current()
    if st is None:
        return None
    wanted = dict(limits or {})
    changed = {mac: kbps for mac, kbps in wanted.items() if clients.saved_kbps(st.client_limits, mac) != kbps}
    removed = [mac for mac in st.client_limits if mac not in wanted]
    failed = []
    for mac, kbps in changed.items():
        try:
            clients.set_limit(st, mac, kbps)
        except TwinfiError:
            failed.append(mac)
    for mac in removed:
        clients.clear_limit(st, mac)
    state_store.save(st)
    if failed:
        return f"Couldn't limit {', '.join(failed)} now; that applies when the hotspot next starts."
    if changed or removed:
        return "Applied to the running hotspot."
    return None


def apply_blocklist(blocked: Optional[List[str]]) -> Optional[str]:
    """Bring the running hotspot's blocks in line with ``blocked``, the profile's new list.

    Returns what happened, in words for the user, or None when no hotspot runs.
    The caller holds the command lock.
    """
    st = current()
    if st is None:
        return None
    wanted = list(blocked or [])
    if st.method != "hostapd" and wanted:
        return f"The running hotspot ({st.method}) can't block devices; the list applies when it next starts."
    if st.method != "hostapd":
        return None  # nothing was blocked, so nothing to undo
    added = [mac for mac in wanted if mac not in st.blocked]
    removed = [mac for mac in st.blocked if mac not in wanted]
    failed = []
    for mac in added:
        try:
            clients.disconnect(st, mac, block=True)
        except TwinfiError:
            failed.append(mac)
    for mac in removed:
        clients.unblock(st, mac)
    state_store.save(st)
    if failed:
        return f"hostapd refused to block {', '.join(failed)}; that applies when the hotspot next starts."
    if added or removed:
        return "Applied to the running hotspot."
    return None


def with_running_state(action: str) -> HotspotState:
    """Load the live state for a client-management action (root, locked)."""
    require_root(action)
    st = current()
    if st is None:
        raise TwinfiError("The hotspot is not running.", hints=["Start it: sudo twinfi start"])
    return st
