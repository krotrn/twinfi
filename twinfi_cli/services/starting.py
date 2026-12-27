"""Starting the hotspot.

Turns configuration and hardware facts into a :class:`StartContext`, tries the
strategies in order and records the result. It never prints how to fix things
itself; errors carry hints and the CLI renders them.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .. import state as state_store
from ..config import model, store, validate
from ..core import fsutil, lock, log, output, paths
from ..core.errors import HardwareError, PermissionDenied, SetupError, TwinfiError, UsageError
from ..hw import capability, interfaces
from ..net import channels, clients, firewall, nm, strategies, vpnwall
from ..net.strategies import StartContext, Strategy
from ..net.strategies.base import DeviceRules, VpnChoice
from ..net.transaction import Transaction
from ..schema import Config, ResumeOptions
from ..state import HotspotState
from . import guest, lifecycle, live
from .lifecycle import StartOptions, StartResult, StopRequested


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
    password = validate.generate_password()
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
    if lifecycle.current() is not None:
        return  # the start refuses at once
    try:
        base = select_interface(lifecycle.load_settings(opts)["interface"], opts.interface)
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
    metered = nm.announce_metered(config["metered"])
    if metered:
        notes.append(live.METERED_NOTE)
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
        metered=metered,
        isolate=bool(config.get("isolate")),
        ipv6=bool(config.get("ipv6")),
        rules=DeviceRules.of(config),
        people=_people(config),
        vpn=VpnChoice.of(config),
    )


def _people(config: Config) -> Dict[str, str]:
    known = store.load_people(model.active_name(config))
    return {name: known[name] for name in config["people"] or [] if name in known}


def _end_passes(profile: str) -> None:
    """Block, in ``profile``, the devices whose guest pass ended while nothing watched, as the
    watcher would have: the start reads the blocklist next. The caller holds the command lock."""
    config = store.load()
    if model.end_passes(config, datetime.now(timezone.utc), profile):
        store.save(config)


def start(opts: StartOptions, candidates: Optional[Sequence[Strategy]] = None) -> StartResult:
    lifecycle.require_root("Starting the hotspot")
    stop_before = lifecycle.last_stop()
    waited = bool(opts.wait_sta)
    if waited:
        # Wait for the WiFi before taking the lock: after resume or at boot this can
        # take half a minute, and every other twinfi action would fail meanwhile.
        _wait_for_wifi(opts)
        opts = replace(opts, wait_sta=0.0)
    with lock.command_lock("start"), firewall.one_look():
        by_someone = not (opts.automatic or opts.unattended)
        stop = lifecycle.last_stop()
        if stop is not None and (opts.automatic or (waited and stop != stop_before)):
            raise StopRequested("The hotspot was stopped with twinfi stop; not restarting it.")
        fsutil.remove(paths.STOP_REQUEST)
        lifecycle.reap_stale()
        if opts.restart:
            lifecycle.require_settings()
        if by_someone:
            lifecycle.begin_anew(opts)
        else:
            lifecycle.refuse_without_settings(opts)
        _end_passes(model.active_name(lifecycle.load_settings(opts)))
        config = lifecycle.load_settings(opts)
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
            wifi = result.state.sta_ssid_at_start or opts.wifi
            result.state.start_options = resume_options(replace(opts, profile=result.state.profile, wifi=wifi))
            guest.follow_guest(result.state, config)
            # Every limit is saved in the profile, so a restart (the watcher's too) keeps them.
            _restore_limits(result.state, config.get("client_limits") or {})
            _pause_offline(result.state, config)
            if ctx.people and result.state.method != "hostapd":
                result.state.notes.append(live.PEOPLE_NEED_HOSTAPD)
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


def _pause_offline(st: HotspotState, config: Config) -> None:
    """Take the internet from the devices that shouldn't have it now; say where that failed."""
    for mac in sorted(live.offline_now(config)):
        try:
            clients.pause(st, mac)
        except TwinfiError as exc:
            st.notes.append(f"{mac} has internet, though it should not: {exc.message}")


def resume_options(opts: StartOptions) -> ResumeOptions:
    """The options of ``opts`` that the profile doesn't hold, to start the same way after resume."""
    return {
        "method": opts.method,
        "interface": opts.interface,
        "allow_disconnect": opts.allow_disconnect,
        "profile": opts.profile,
        "wifi": opts.wifi,
    }


def with_resume_options(opts: StartOptions, saved: Mapping[str, object]) -> StartOptions:
    """``opts`` completed with ``saved`` (from :func:`resume_options`); what ``opts`` sets itself wins."""
    method, interface, profile = saved.get("method"), saved.get("interface"), saved.get("profile")
    wifi = saved.get("wifi")
    return replace(
        opts,
        profile=opts.profile or (profile if isinstance(profile, str) else None),
        method=opts.method or (method if isinstance(method, str) else None),
        interface=opts.interface or (interface if isinstance(interface, str) else None),
        allow_disconnect=opts.allow_disconnect or saved.get("allow_disconnect") is True,
        wifi=opts.wifi or (wifi if isinstance(wifi, str) else None),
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
                tx.on_rollback("take down the VPN's rules", vpnwall.fall)  # first in, so last out
                st = strategy.start(ctx, tx)
                _keep_out(st, ctx.blocked, tx)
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


def _keep_out(st: HotspotState, blocked: List[str], tx: Transaction) -> None:
    """Block the profile's blocked devices, or fail: never run a hotspot that lets them in."""
    if st.method == "hostapd" or not blocked:
        return  # it started with its deny list
    tx.on_rollback("remove the blocks", lambda: clients.clear_filters(st))
    for mac in blocked:
        clients.disconnect(st, mac, block=True)  # it may have joined since the network came up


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
