"""``twinfi run``: start the hotspot and keep it healthy (what the service runs).

Every few seconds the watcher checks that:

* the hotspot is still up (hostapd alive, AP interface present) — it isn't
  after suspend/resume or a driver reset;
* on single-channel radios, the WiFi connection hasn't moved to another
  channel (router channel change, roaming) — the AP must follow it;
* on single-channel radios, a lost WiFi connection isn't back within reach on
  another channel — the AP is what blocks it from connecting there then
  (:mod:`.rejoin`).

* the devices that go through a VPN (``vpn``) still do, or have no internet:
  it follows the VPN when that goes down, comes back or changes its name;
* the WiFi connection survives the first minutes of a hotspot with faster
  radio settings, on every radio;
* with the profile's ``idle_stop`` set, a device has been connected within
  that many minutes. If not, it stops the hotspot as ``twinfi stop`` would;
* with ``metered`` set to ``auto``, this computer's connection is still as
  metered as at the start. Devices learn it only when they join, so a change
  restarts the hotspot.

It also counts the data each device uses (:mod:`twinfi_cli.net.usage`), for
``twinfi status``, and with the profile's ``data_cap`` set slows the devices
that pass it. With ``total_cap`` set, it slows every device or stops the
hotspot once all of them together used that much.

If any check fails it tears the hotspot down, lets the WiFi settle and starts
it again. ``twinfi start`` runs the same watcher in the background (see
:mod:`.guard`). Trouble soon after a start with faster radio settings is
blamed on them: from then on this watcher starts it with the plain ones. The
decision logic is the pure function :func:`decide`.
"""

from __future__ import annotations

import copy
import dataclasses
import os
import signal
import threading
import time
import traceback
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import IO, Callable, Dict, List, Mapping, Optional, Set, Tuple

from .. import state as state_store
from .. import units
from ..config import model, store, validate
from ..config.groups import with_groups
from ..core import fsutil, lock, output, paths
from ..core.errors import AlreadyRunning, SettingsLost, SetupError, TwinfiError
from ..hw import interfaces
from ..net import channels, clients, nm, usage
from ..schema import CapDay, PendingHistory
from ..state import HotspotState
from . import hotspot, live, phone, rejoin, vpnfiles

POLL_SECONDS = 5.0
STA_LOST_GRACE = rejoin.LOST_GRACE
TRIAL_SECONDS = 120.0  # trouble this soon after a fast start is blamed on the speed settings
RETRY_MIN, RETRY_MAX = 10.0, 300.0
IDLE_CHECK_SECONDS = 30.0  # how often idle_stop looks for connected devices
METERED_CHECK_SECONDS = 60.0  # how often metered=auto looks at this computer's connection
USAGE_CHECK_SECONDS = 30.0  # how often the data devices used is counted (data_cap)
GUEST_MEND_SECONDS = 15.0  # between two tries at putting the guest network right
VPN_MEND_SECONDS = 15.0  # as GUEST_MEND_SECONDS, for the way to the VPN; the devices are cut off meanwhile
VPN_LOOK_SECONDS = 60.0  # how often the VPN's DNS servers are asked for too
ACTIVE_BYTES_PER_SECOND = 3000  # a device moving less than this is only connected, which uses no screen time
PAUSE_CHECK_SECONDS = 15.0  # how often the devices' downtime is followed
PASS_CHECK_SECONDS = 30.0  # how often guest passes are checked for their end
HISTORY_SAVE_SECONDS = 300.0  # how often the history is written to disk (and when the watcher ends)
RECORD_LOCK_SECONDS = 2.0  # how long a record for `twinfi status` waits for the command lock


@dataclass
class Observation:
    state_present: bool
    alive: bool
    sta_channel: Optional[channels.Channel]
    age: float = float("inf")  # seconds since the hotspot started


@dataclass
class Memory:
    vpn_keeper: vpnfiles.Keeper = field(default_factory=vpnfiles.Keeper)
    sta_lost_since: Optional[float] = None
    idle_since: Optional[float] = None  # when the hotspot was last seen with no device, if it has none
    idle_checked: float = float("-inf")  # when idle_stop last looked
    idle_recorded: bool = False  # idle_since is in paths.IDLE_SINCE, for `twinfi status`
    metered_checked: float = float("-inf")  # when metered=auto last looked
    metered_seen: Optional[bool] = None  # a metered state unlike the hotspot's, seen once
    usage_checked: float = float("-inf")  # when the data devices used was last counted
    # What each device used (paths.USAGE). Kept across the watcher's restarts of the
    # hotspot, so a restart doesn't reset anyone's data_cap.
    usage: Optional[usage.Usage] = None
    passes_checked: float = float("-inf")  # when the guest passes were last checked
    unblocked: Set[str] = dataclasses.field(default_factory=set)  # pass ended, block failed: tried again
    pauses_checked: float = float("-inf")  # when the devices' downtime was last followed
    pause_failed: Set[str] = dataclasses.field(default_factory=set)  # couldn't be paused (said once)
    guest_mended: float = float("-inf")  # when the guest network was last put right
    vpn_mended: float = float("-inf")  # when the way to the VPN was last put right
    vpn_looked: float = float("-inf")  # when its DNS servers were last asked for
    frozen: bool = False  # said that the settings are lost, so all stays as it is
    past_vpn: Optional[str] = None  # why devices can't be kept to the VPN: the hotspot stops
    pending: Optional[PendingHistory] = None  # counted since the history was saved (None: not kept yet)
    history_lock: Optional[IO[str]] = None  # held while this watcher keeps the history
    history_elsewhere: bool = False  # another watcher keeps it (said once)
    history_saved: Optional[float] = None  # when the history was last saved
    cap_day: Optional[CapDay] = None  # where today began in ``usage`` (data_cap_period=daily)
    total_said: bool = False  # that most of the total_cap is used
    total_used_up: Optional[int] = None  # the total_cap (MB) that was used up, if that stops the hotspot
    hotspot: Optional[str] = None  # the started_at of the hotspot watched; see follow_hotspot


def _on_trial(st: HotspotState, obs: Observation) -> bool:
    return st.fast and obs.age < TRIAL_SECONDS


def blames_speed(st: Optional[HotspotState], obs: Observation) -> bool:
    """Given that a restart is needed: is it likely because of the faster radio settings?"""
    return st is not None and _on_trial(st, obs) and (not obs.alive or obs.sta_channel is None)


def age(st: HotspotState) -> float:
    """Seconds since ``st`` started, by the wall clock so that time asleep counts."""
    try:
        return (datetime.now(timezone.utc) - datetime.fromisoformat(st.started_at)).total_seconds()
    except (TypeError, ValueError):
        return float("inf")


def decide(st: Optional[HotspotState], obs: Observation, now: float, mem: Memory) -> Optional[str]:
    """Return "exit", a restart reason, or None to keep going."""
    if st is None or not obs.state_present:
        return "exit"
    if not obs.alive:
        return "the hotspot went down"
    if not st.same_channel_required and not _on_trial(st, obs):
        mem.sta_lost_since = None
        return None
    if obs.sta_channel is not None:
        mem.sta_lost_since = None
        if st.same_channel_required and obs.sta_channel.number != st.channel:
            return f"WiFi moved to channel {obs.sta_channel.number}"
        return None
    if st.sta_ssid_at_start:
        mem.sta_lost_since = mem.sta_lost_since or now
        if now - mem.sta_lost_since >= STA_LOST_GRACE:
            mem.sta_lost_since = None
            return rejoin.LOST
    return None


def _is_back(st: HotspotState) -> bool:
    """Is the hotspot that looked down up after all? Another command may have been restarting one of
    its daemons: look again once it is done (still at work: at the next look)."""
    try:
        with lock.command_lock("watcher", wait_seconds=RECORD_LOCK_SECONDS):
            current = state_store.load()
            if current is None or current.started_at != st.started_at:
                return True  # stopped, or started again: the next look sees it
            return hotspot.is_alive(st)
    except TwinfiError:
        return True


def idle_expired(minutes: Optional[int], anyone: bool, now: float, mem: Memory) -> bool:
    """Has the hotspot had no device for ``minutes``? ``anyone``: whether a device is connected now."""
    if not minutes or anyone:
        mem.idle_since = None
        return False
    if mem.idle_since is None:
        mem.idle_since = now
    return now - mem.idle_since >= minutes * 60


def metered_changed(announced: bool, metered: bool, mem: Memory) -> bool:
    """Has this computer's connection become ``metered`` while devices are told ``announced``?

    Only once seen on two checks in a row: a passing state isn't worth a restart.
    """
    if metered == announced:
        mem.metered_seen = None
        return False
    if mem.metered_seen == metered:
        mem.metered_seen = None
        return True
    mem.metered_seen = metered
    return False


def idle_minutes(st: HotspotState) -> Optional[int]:
    """The idle_stop setting of the profile ``st`` runs, read now: a change applies without a restart."""
    return model.profile_or_active(store.load(), st.profile)["idle_stop"]


def data_cap(st: HotspotState) -> Optional[int]:
    """The data_cap (MB) of the profile ``st`` runs, read now, like :func:`idle_minutes`."""
    return model.profile_or_active(store.load(), st.profile)["data_cap"]


def device_caps(st: HotspotState) -> Dict[str, int]:
    """The client_caps (MAC -> MB; 0: no cap) of the profile ``st`` runs, read now, like :func:`data_cap`."""
    return model.profile_or_active(store.load(), st.profile)["client_caps"] or {}


def total_cap(st: HotspotState) -> Tuple[Optional[int], str]:
    """The total_cap (MB) and total_cap_action of the profile ``st`` runs, read now, like :func:`data_cap`."""
    settings = model.profile_or_active(store.load(), st.profile)
    return settings["total_cap"], settings["total_cap_action"]


def data_cap_period(st: HotspotState) -> str:
    """The data_cap_period of the profile ``st`` runs, read now, like :func:`data_cap`."""
    return model.profile_or_active(store.load(), st.profile)["data_cap_period"]


def _now() -> datetime:
    return datetime.now(timezone.utc)


def today() -> date:
    """The local date: data_cap_period=daily starts again at midnight here."""
    return datetime.now().astimezone().date()


def _slow(st: HotspotState, over: Set[str]) -> None:
    """Bring the devices slowed for the data_cap in line with ``over``, saying who changed.
    Nothing if ``st`` is no longer the recorded hotspot: ``over`` was counted on another."""
    with lock.command_lock("data_cap"):
        current = state_store.load()
        if current is None or current.started_at != st.started_at:
            return
        slowed, released = hotspot.apply_data_cap(over)
    until = usage.slowed_until(data_cap_period(st))
    for mac in slowed:
        output.info(f"{mac} is past the data cap; slowed to {clients.CAPPED_KBPS} Kbps {until}.")
    for mac in released:
        output.info(f"{mac} is under the data cap now; no longer slowed.")


def observe(st: Optional[HotspotState]) -> Observation:
    if st is None:
        return Observation(False, False, None)
    link = interfaces.sta_link(st.base_interface)
    return Observation(
        True, hotspot.is_alive(st) or _is_back(st), channels.from_freq(link.freq) if link else None, age(st)
    )


def _report_unexpected(doing: str, exc: Exception) -> None:
    """Log an error that isn't twinfi's own, with its traceback (it goes to the journal)."""
    output.err(f"Unexpected error while {doing}: {exc}")
    traceback.print_exc()


def follow_hotspot(mem: Memory, started_at: str, own: Optional[str]) -> None:
    """Note the hotspot recorded now; ``own`` is the last one this watcher started itself.
    Another new one (stopped and started by someone else between two looks) begins with
    no count and no idle time of the last one's; the watcher's own restart keeps them."""
    if mem.hotspot is not None and mem.hotspot != started_at and started_at != own:
        mem.usage = None
        mem.cap_day = None
        mem.idle_since = None
        mem.total_said, mem.total_used_up = False, None
    mem.hotspot = started_at


def _for_hotspot(st: HotspotState, write: Callable[[], None]) -> bool:
    """Run ``write``, which records something about ``st`` for `twinfi status`, if ``st`` is still the
    recorded hotspot. Under the command lock, so a stop or a start can't come in between and leave
    the record to the next hotspot; False if ``st`` stopped meanwhile or the lock is busy."""
    try:
        with lock.command_lock("watch", wait_seconds=RECORD_LOCK_SECONDS):
            current = state_store.load()
            if current is None or current.started_at != st.started_at:
                return False
            write()
            return True
    except TwinfiError:  # another action holds the lock: the next look writes it
        return False


def _keep_history(st: HotspotState, mem: Memory, counted: usage.Usage) -> None:
    """Keep the usage history, unless another watcher does (then try again next time): carry on
    from where the last one stopped noting it; without its notes, from what ``st``'s devices had
    used already (counted before the history was, not again as today's)."""
    if not paths.RUN_DIR.is_dir():
        return
    mem.history_lock = lock.try_hold(paths.HISTORY_LOCK)
    if mem.history_lock is None:
        if not mem.history_elsewhere:
            output.info("Another watcher keeps the usage history.")
            mem.history_elsewhere = True
        return
    try:
        mem.pending = _carry_on(st, counted)
    finally:
        if mem.pending is None:  # let another watcher, or this one next time, try
            release_history(mem)


def _carry_on(st: HotspotState, counted: usage.Usage) -> Optional[PendingHistory]:
    """The notes the last watcher left, for ``st``; None until the history can be read."""
    pending = state_store.load_pending_history()
    try:
        saved = state_store.load_history()
    except OSError as exc:  # which pending days are saved isn't known: next time
        output.warn(f"Could not read the usage history: {exc}")
        if pending["hotspot"] is None:  # no notes at all: counted from here
            pending["hotspot"], pending["devices"] = st.started_at, copy.deepcopy(counted)
            state_store.save_pending_history(pending)
        return None
    usage.settle(saved, pending)
    if pending["hotspot"] != st.started_at:  # no one kept this hotspot's history yet
        # What it used so far is today's. With no notes at all (twinfi was just installed or
        # updated), what it used before the history was kept doesn't count.
        if pending["hotspot"] is not None:
            usage.add_history(pending["days"], today(), usage.by_device(counted))
        pending["hotspot"], pending["devices"] = st.started_at, copy.deepcopy(counted)
    return pending


def release_history(mem: Memory) -> None:
    """Let another watcher keep the history (this one ends, having saved it)."""
    if mem.history_lock is not None:
        mem.history_lock.close()
    mem.history_lock, mem.pending = None, None


def _note_day(st: HotspotState, mem: Memory, counted: usage.Usage) -> CapDay:
    """Where today began in ``counted``, the count before this look: what each device had
    used then. Noted whatever data_cap_period is, so a switch to daily counts from midnight.
    Kept in paths.CAP_DAY for the next watcher, which without it counts from its first look."""
    day = today().isoformat()
    noted: Optional[CapDay] = mem.cap_day or state_store.load_cap_day()  # else an earlier watcher's
    if noted is None or noted["day"] < day:  # ISO dates; a clock put back isn't a new day
        noted = {"day": day, "base": usage.by_device(counted)}
    if noted is not mem.cap_day or not paths.CAP_DAY.exists():  # new, or a restart removed it
        current = noted
        _for_hotspot(st, lambda: state_store.save_cap_day(current))
    mem.cap_day = noted
    return noted


def _count_screen_time(st: HotspotState, before: Mapping[str, int], after: Mapping[str, int], seconds: float) -> None:
    """Add the last ``seconds`` to today's record of the devices with a screen time that used the
    internet in them: more bytes than a device left alone sends and gets (ACTIVE_BYTES_PER_SECOND)."""
    limited = with_groups(model.profile_or_active(store.load(), st.profile))["client_screen_time"] or {}
    active = [
        mac
        for mac in limited
        if mac in before
        and mac not in st.paused
        and after.get(mac, 0) - before[mac] >= ACTIVE_BYTES_PER_SECOND * seconds
    ]
    if not active or not paths.RUN_DIR.is_dir():  # uninstalled meanwhile: bring nothing back
        return
    day = today()
    used = state_store.load_screen_time(day)
    used.update({mac: used.get(mac, 0) + round(seconds) for mac in active})
    try:
        state_store.save_screen_time(day, used)
    except OSError as exc:  # a full disk: the data caps are still to be followed
        output.warn(f"Could not note the screen time used: {exc}")


def _block_ended_passes(st: HotspotState, mem: Memory) -> Tuple[List[str], Optional[str]]:
    """Move the ended passes of ``st``'s profile to its blocklist and block them on the air, if
    ``st`` is still the recorded hotspot; the devices, and what happened in words. Under the lock.
    The devices are kept in ``mem.unblocked`` until they are blocked, to try again."""
    current = state_store.load()
    if current is None or current.started_at != st.started_at:
        return [], None
    config = store.load()
    ended = model.end_passes(config, _now(), st.profile)
    if ended:
        store.save(config)
        mem.unblocked |= set(ended)  # before blocking: a failure below is tried again
    blocked = model.profile_or_active(config, st.profile)["blocked_macs"] or []
    message = hotspot.apply_blocklist(blocked)
    mem.unblocked = _not_blocked_yet(mem.unblocked, blocked)
    return ended, message


def _not_blocked_yet(macs: Set[str], blocked: List[str]) -> Set[str]:
    """Of ``macs``, still in the profile's ``blocked``, those the running hotspot doesn't block yet."""
    current = state_store.load()
    if current is None:
        return set()
    return {mac for mac in macs if mac in blocked and mac not in current.blocked}


def _record_idle(st: HotspotState, mem: Memory, now: float) -> None:
    """Keep paths.IDLE_SINCE in step with ``mem``, so `twinfi status` can say when the hotspot stops.

    Written again when missing: the watcher's own restart of the hotspot removes it.
    """
    if mem.idle_since is None:
        if mem.idle_recorded or paths.IDLE_SINCE.exists():  # also one an earlier watcher left
            mem.idle_recorded = not _for_hotspot(st, lambda: fsutil.remove(paths.IDLE_SINCE))
    elif not mem.idle_recorded or not paths.IDLE_SINCE.exists():
        began = datetime.now(timezone.utc) - timedelta(seconds=now - mem.idle_since)
        mem.idle_recorded = _for_hotspot(st, lambda: state_store.save_idle_since(began))


def supervised() -> bool:
    """Does what runs this watcher start it again whenever it exits, as runit and OpenRC do?
    Exiting would undo a stop then, so it waits for the next hotspot instead."""
    try:
        parent = Path(f"/proc/{os.getppid()}/comm").read_text(encoding="utf-8").strip()
    except OSError:
        return False
    return parent in ("runsv", "supervise-daemon"[:15])  # the kernel keeps 15 characters


def _report(exc: TwinfiError) -> None:
    output.err(exc.message)
    for hint in exc.hints:
        output.hint(hint)


def _say_through(before: Optional[str], through: Optional[str]) -> None:
    if through != before:
        down = "The VPN is down: the devices that go through it have no internet until it is back."
        output.info(f"Devices go through the VPN {through} now." if through else down)


class Watcher:
    def __init__(self, opts: hotspot.StartOptions, poll: float = POLL_SECONDS, phones: Optional[phone.Keeper] = None):
        self.opts = opts
        self.poll = poll
        self.stop_event = threading.Event()
        self.started: Optional[str] = None  # started_at of the last hotspot this watcher started
        self.refused = False  # a start gave way to `twinfi stop`
        self.rejoin = rejoin.Rejoin()
        self.phones = phones  # None: no page for phones

    def install_signal_handlers(self) -> None:
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(sig, lambda *_: self.stop_event.set())

    def _wait_for_wifi(self, seconds: float) -> None:
        """Give the WiFi time to (re)connect so the hotspot can share its channel.

        Done here rather than through ``StartOptions.wait_sta`` so the command
        lock isn't held meanwhile: ``twinfi stop`` must not have to wait.
        """
        deadline = time.monotonic() + seconds
        try:
            name = hotspot.select_interface(hotspot.load_settings(self.opts)["interface"], self.opts.interface).name
        except TwinfiError:
            return
        while time.monotonic() < deadline and interfaces.sta_link(name) is None:
            if paths.STOP_REQUEST.exists():
                return  # `twinfi stop` ran: the start refuses at once
            if self.stop_event.wait(1.0):
                return

    def _start(self) -> bool:
        patience = max(self.opts.wait_sta, rejoin.JOIN_SECONDS if self.rejoin.leaving else 0.0)
        self.rejoin.leaving = False
        if patience:
            stop_before = hotspot.last_stop()
            self._wait_for_wifi(patience)
            if self.stop_event.is_set():
                return False
            if hotspot.last_stop() not in (None, stop_before):
                self.opts = dataclasses.replace(self.opts, automatic=True)  # `twinfi stop` meanwhile: it holds
        wifi = self.rejoin.ssid
        if wifi is None and self.started is None and self.opts.wait_sta:
            wifi = ""  # it waited for one: should that come later, it is welcome
        try:
            result = hotspot.start(dataclasses.replace(self.opts, wait_sta=0.0, unattended=True, wifi=wifi))
        except AlreadyRunning:
            output.info("Adopting the hotspot that is already running.")
            return True
        except hotspot.StopRequested as exc:
            output.info(exc.message)
            self.refused = True  # done watching, as when the hotspot is stopped while up
            return False
        except hotspot.StartRefused as exc:  # until someone starts it, or restores the settings and starts it
            _report(exc)
            self.refused = True
            return False
        except TwinfiError as exc:
            _report(exc)
            return False
        except Exception as exc:  # noqa: BLE001 - the watcher outlives any one failure
            # The start rolled back; a crash here would leave the hotspot down for good.
            _report_unexpected("starting the hotspot", exc)
            return False
        self.started = result.state.started_at
        output.ok(f"Hotspot '{result.state.ssid}' up on {result.state.ap_interface} (channel {result.state.channel})")
        return True

    def _start_with_retry(self) -> bool:
        delay = RETRY_MIN
        while not self.stop_event.is_set():
            if self._start():
                return True
            if self.stop_event.is_set() or self.refused:
                break
            output.info(f"Retrying in {delay:.0f}s")
            if self.stop_event.wait(delay):
                return False
            delay = min(delay * 2, RETRY_MAX)
            # Retries are the watcher's own doing: `twinfi stop` ends them.
            self.opts = dataclasses.replace(self.opts, automatic=True)
        return False

    def run(self) -> int:
        first = self.opts
        while True:
            if self._start_with_retry():
                mem = Memory()
                try:
                    self._watch(mem)
                finally:
                    self._stop_phones()
                    self._save_history(mem)  # what the last minutes added
                    release_history(mem)
            if self.stop_event.is_set() or not supervised() or not self._wait_while_stopped():
                return 0
            self.refused = False
            self.rejoin = rejoin.Rejoin()
            self.opts = dataclasses.replace(first, automatic=True, wait_sta=0.0)

    def _wait_while_stopped(self) -> bool:
        """Wait as long as `twinfi stop` holds: until someone starts a hotspot again, also when that
        start failed (a resume, say) and is this watcher's to retry. False when the service stops."""
        output.info("Waiting until the hotspot is started again.")
        while not self.stop_event.wait(self.poll):
            if not paths.STOP_REQUEST.exists():
                return True
        return False

    def _watch(self, mem: Memory) -> None:
        while not self.stop_event.wait(self.poll):
            st = state_store.load()
            if st is not None:
                if mem.hotspot not in (None, st.started_at) and st.started_at != self.started:
                    self.rejoin = rejoin.Rejoin()  # someone else's: it has nothing to do with the last one's WiFi
                follow_hotspot(mem, st.started_at, self.started)
            obs = observe(st)
            action = decide(st, obs, time.monotonic(), mem)
            if action == "exit":
                output.info("The hotspot was stopped.")
                return
            if st is not None and not hotspot.settings_lost(st):
                action = self._reason_to_restart(action, st, obs, mem)
            if self.stop_event.is_set():
                break  # told to while it looked: the hotspot is not to go down for a restart any more
            if action and not self._restart(action, st, obs):
                if self.refused:
                    return  # it is down, and one started since isn't this watcher's to stop
                break
            if not action and st is not None and self._look_after(st, mem):
                return
        self._finish()

    def _reason_to_restart(
        self, action: Optional[str], st: HotspotState, obs: Observation, mem: Memory
    ) -> Optional[str]:
        """``action`` (from :func:`decide`), or one that takes a look around or at the settings."""
        if action == rejoin.LOST and not blames_speed(st, obs):
            action = None  # it stays up until the WiFi is there again
        return action or self._look_for_wifi(st, obs) or self._metered_change(st, mem)

    def _look_for_wifi(self, st: HotspotState, obs: Observation) -> Optional[str]:
        """Why to make room for the WiFi now, if it is lost and there again."""
        try:
            return self.rejoin.look(st, obs.sta_channel is not None, time.monotonic())
        except Exception as exc:  # noqa: BLE001 - the watcher outlives any one failure
            _report_unexpected("looking for the WiFi", exc)
            return None

    def _look_after(self, st: HotspotState, mem: Memory) -> bool:
        """Do for a hotspot that is up what its settings ask for now; True if that stopped it."""
        self._keep_out(st)
        self._keep_phones(st)  # its settings are its own
        self._keep_connected(mem)  # and so are the VPNs' made from a file
        if self._frozen(st, mem):
            self._keep_frozen(st, mem)
            return mem.past_vpn is not None and self._stop_frozen(mem.past_vpn, st)
        self._count_usage(st, mem)
        self._end_passes(st, mem)
        self._follow_downtime(st, mem)
        self._note_people(st)
        self._keep_to_vpn(st, mem)
        self._keep_guest_network(st, mem)
        return self._stop_wanted(st, mem)

    def _stop_wanted(self, st: HotspotState, mem: Memory) -> bool:
        """Stop the hotspot if the settings ask for that now; True if it stopped."""
        if mem.past_vpn and self._stop_if(mem.past_vpn, st, lambda now: not hotspot.vpn_is_well(now)):
            return True
        if mem.total_used_up and self._stop_used_up(mem.total_used_up):
            return True
        idle = self._idle(st, mem)
        return idle is not None and self._stop_idle(idle)

    def _restart(self, why: str, st: Optional[HotspotState], obs: Observation) -> bool:
        """Stop the hotspot and start it again; False if it can't come back (stop watching)."""
        if st is not None and hotspot.settings_lost(st):  # it would come back without the VPN
            why = f"The hotspot needs a restart, but its settings are lost: {why}"
            self.refused = self._stop_frozen(why, st)
            return not self.refused
        output.warn(f"Restarting the hotspot: {why}.")
        # From here on, starts are restarts: they give way to `twinfi stop`.
        self.opts = dataclasses.replace(self.opts, automatic=True)
        if st is not None and st.profile:
            # Come back as the same network, even after `twinfi profile use`.
            self.opts = dataclasses.replace(self.opts, profile=st.profile)
        if blames_speed(st, obs) and not self.rejoin.leaving:
            output.info("Using the most compatible speed settings from now on.")
            self.opts = dataclasses.replace(self.opts, basic_radio=True)
        try:
            hotspot.stop(st.started_at if st is not None else None)  # not one `twinfi restart` started since
        except TwinfiError as exc:  # e.g. another action holds the lock: try again next poll
            output.warn(f"Could not stop the hotspot: {exc.message}")
            self.rejoin.not_now()
            return True
        except Exception as exc:  # noqa: BLE001 - the watcher outlives any one failure
            _report_unexpected("stopping the hotspot", exc)
            self.rejoin.not_now()
            return True
        if st is not None and self.rejoin.leaving:
            self.rejoin.made_room(st.base_interface, time.monotonic())
        return self._start_with_retry()

    def _metered_change(self, st: HotspotState, mem: Memory) -> Optional[str]:
        """Why to restart, if metered=auto no longer matches what devices were told."""
        now = time.monotonic()
        if now - mem.metered_checked < METERED_CHECK_SECONDS:
            return None
        mem.metered_checked = now
        try:
            if model.profile_or_active(store.load(), st.profile)["metered"] != "auto":
                mem.metered_seen = None
                return None
            if not metered_changed(st.metered, nm.computer_metered(), mem):
                return None
            if self._announce_metered(st):
                return None
        except TwinfiError as exc:  # e.g. another action holds the lock: looked at again later
            output.dbg("Could not tell the devices whether the connection is metered", reason=exc.message)
            return None
        except Exception as exc:  # noqa: BLE001 - the watcher outlives any one failure
            _report_unexpected("checking whether the connection is metered", exc)
            return None
        state = "no longer metered" if st.metered else "metered"
        return f"this computer's connection is {state} now, and devices learn it when they join"

    @staticmethod
    def _announce_metered(seen: HotspotState) -> bool:
        """Tell the devices of the hotspot ``seen`` that its ``metered`` changed; False if that takes a restart."""
        with lock.command_lock("watch"):
            st = hotspot.current()
            if st is None or (st.started_at, st.metered) != (seen.started_at, seen.metered):
                return True  # another one runs, or they know
            if model.profile_or_active(store.load(), st.profile)["metered"] != "auto":
                return True  # set meanwhile
            if not hotspot.set_metered(st, not seen.metered):
                return False
        output.info(f"This computer's connection is {'no longer ' if seen.metered else ''}metered now; devices know.")
        return True

    def _count_usage(self, st: HotspotState, mem: Memory) -> None:
        """Count what each device used, and slow those past the data_cap. Every USAGE_CHECK_SECONDS."""
        now = time.monotonic()
        if now - mem.usage_checked < USAGE_CHECK_SECONDS:
            return
        since, mem.usage_checked = now - mem.usage_checked, now
        try:
            if mem.usage is None:
                mem.usage = state_store.load_usage()  # an earlier watcher's count
            counted = mem.usage
            day = _note_day(st, mem, counted)
            if mem.pending is None:
                _keep_history(st, mem, counted)
            stations = clients.stations(st)
            before = usage.by_device(counted)
            changed = usage.tally(counted, stations)
            if mem.pending is not None and since < 2 * USAGE_CHECK_SECONDS:  # else another watcher counts it
                _count_screen_time(st, before, usage.by_device(counted), since)
            self._note_history(st, mem, stations)
            if changed or (counted and not paths.USAGE.exists()):  # also after a restart removed it
                _for_hotspot(st, lambda: state_store.save_usage(counted))
            base = day["base"] if data_cap_period(st) == "daily" else None
            over = usage.over_cap(counted, data_cap(st), base, device_caps(st))
            if self._over_total(st, mem, usage.total(counted, base)):
                over |= {*counted, *stations}
            if over != set(st.capped):
                _slow(st, over)
        except TwinfiError as exc:  # e.g. another action holds the lock: try again next time
            output.warn(f"Could not apply the data_cap: {exc.message}")
        except Exception as exc:  # noqa: BLE001 - the watcher outlives any one failure
            _report_unexpected("counting the data devices used", exc)

    def _over_total(self, st: HotspotState, mem: Memory, used: int) -> bool:
        """Did all devices together use up the total_cap (``used`` bytes), and does that slow them? With
        total_cap_action=stop it is noted in ``mem`` instead. Says so once when most of it is used."""
        cap, action = total_cap(st)
        share = used / (cap * usage.MB) if cap else 0.0
        mem.total_used_up = cap if action == "stop" and share >= 1 else None
        if not cap or share < validate.TOTAL_CAP_WARN:
            mem.total_said = False
        elif not mem.total_said:
            mem.total_said = True
            then = "the hotspot stops" if action == "stop" else "every device is slowed"
            output.info(f"{share:.0%} of the total_cap ({units.megabytes(cap)}) is used. When all of it is, {then}.")
        return share >= 1 and action == "slow"

    def _note_history(self, st: HotspotState, mem: Memory, stations: Mapping[str, clients.StationStats]) -> None:
        """Add what devices used since the last count to today's history: noted in /run at once
        (a killed watcher's counts carry over), saved to disk every HISTORY_SAVE_SECONDS."""
        if mem.pending is None or not paths.RUN_DIR.is_dir():  # another watcher keeps it; or uninstalled
            return
        try:
            if usage.note(mem.pending, st.started_at, stations, today()):
                state_store.save_pending_history(mem.pending)
        except OSError as exc:
            output.warn(f"Could not note the usage history: {exc}")
        now = time.monotonic()
        if mem.history_saved is None:
            mem.history_saved = now
        elif now - mem.history_saved >= HISTORY_SAVE_SECONDS:
            self._save_history(mem)

    def _save_history(self, mem: Memory) -> None:
        """Fold what was counted into the history on disk. Every few minutes, and when the watcher ends."""
        mem.history_saved = time.monotonic()
        # `twinfi uninstall` removes the run directory first: a watcher ending then normally brings back neither.
        if mem.pending is None or not mem.pending["days"] or not paths.RUN_DIR.is_dir():
            return
        try:
            history = state_store.load_history(for_update=True)
            usage.fold(history, mem.pending, today())
            state_store.save_history(history)
            mem.pending["saves"], mem.pending["days"] = history["saves"], {}
            state_store.save_pending_history(mem.pending)
        except OSError as exc:  # a full disk: the counts stay noted, for the next try
            output.warn(f"Could not save the usage history: {exc}")

    def _end_passes(self, st: HotspotState, mem: Memory) -> None:
        """Block the devices whose guest pass ended, in the profile ``st`` runs and on the air.
        Every PASS_CHECK_SECONDS; a block that failed (the lock busy, hostapd refused) is tried again."""
        now = time.monotonic()
        if now - mem.passes_checked < PASS_CHECK_SECONDS:
            return
        mem.passes_checked = now
        try:
            passes = model.profile_or_active(store.load(), st.profile)["guest_passes"]
            if not model.ended_passes(passes, _now()) and not mem.unblocked:
                return
            with lock.command_lock("guest pass", wait_seconds=RECORD_LOCK_SECONDS):
                ended, message = _block_ended_passes(st, mem)
            for mac in ended:
                output.info(f"The guest pass of {mac} ended.")
            if message:
                output.info(message)
        except TwinfiError as exc:  # e.g. another action holds the lock: try again next time
            output.warn(f"Could not end a guest pass: {exc.message}")
            mem.passes_checked = float("-inf")
        except Exception as exc:  # noqa: BLE001 - the watcher outlives any one failure
            _report_unexpected("ending guest passes", exc)

    def _follow_downtime(self, st: HotspotState, mem: Memory) -> None:
        """Take the internet from devices when their downtime begins and give it back when it ends.
        Every PAUSE_CHECK_SECONDS; what failed is tried again."""
        now = time.monotonic()
        if now - mem.pauses_checked < PAUSE_CHECK_SECONDS:
            return
        mem.pauses_checked = now
        try:
            wanted = live.offline_now(model.profile_or_active(store.load(), st.profile))
            if wanted == set(st.paused):
                mem.pause_failed.clear()
                return
            with lock.command_lock("downtime", wait_seconds=RECORD_LOCK_SECONDS):
                current = state_store.load()
                if current is None or current.started_at != st.started_at:
                    return
                paused, resumed, failed = hotspot.sync_paused()
        except TwinfiError as exc:  # e.g. another action holds the lock: try again next time
            output.warn(f"Could not follow the devices' downtime: {exc.message}")
            return
        except Exception as exc:  # noqa: BLE001 - the watcher outlives any one failure
            _report_unexpected("following the devices' downtime", exc)
            return
        for mac in paused:
            output.info(f"{mac} has no internet now (downtime, or its screen time is used up).")
        for mac in resumed:
            output.info(f"{mac} has internet again.")
        for mac in set(failed) - mem.pause_failed:
            output.warn(failed[mac])
        mem.pause_failed = set(failed)

    def _keep_out(self, st: HotspotState) -> None:
        """Send away the blocked devices that joined again (hostapd refuses them itself)."""
        try:
            for mac in clients.keep_out(st):
                output.dbg("Sent a blocked device away", mac=mac)
        except Exception as exc:  # noqa: BLE001 - the watcher outlives any one failure
            _report_unexpected("keeping blocked devices out", exc)

    def _note_people(self, st: HotspotState) -> None:
        try:
            hotspot.note_people(st)
        except Exception as exc:  # noqa: BLE001 - the watcher outlives any one failure
            _report_unexpected("noting whose password devices use", exc)

    def _keep_guest_network(self, st: HotspotState, mem: Memory) -> None:
        """Bring the guest network back when it went down, and keep guests off networks this computer joined."""
        now = time.monotonic()
        try:
            if now - mem.guest_mended < GUEST_MEND_SECONDS or hotspot.guest_is_well(st):
                return
            mem.guest_mended = now
            with lock.command_lock("watch"):
                hotspot.mend_guest()
        except Exception as exc:  # noqa: BLE001 - the watcher outlives any one failure
            _report_unexpected("keeping the guest network going", exc)

    def _keep_phones(self, st: HotspotState) -> None:
        """Keep the page that phones control the hotspot with."""
        if self.phones is None:
            return
        try:
            self.phones.follow(st.started_at)
        except Exception as exc:  # noqa: BLE001 - the watcher outlives any one failure
            _report_unexpected("keeping the page for phones", exc)

    def _stop_phones(self) -> None:
        if self.phones is not None:
            self.phones.stop()

    @staticmethod
    def _keep_connected(mem: Memory) -> None:
        """Connect the VPN that was made from a file, and connect it again when it drops."""
        try:
            name = mem.vpn_keeper.look(time.monotonic())
            if name is not None:
                output.info(f"Connecting the VPN {name}")
        except Exception as exc:  # noqa: BLE001 - the watcher outlives any one failure
            _report_unexpected("connecting the VPN", exc)

    def _keep_to_vpn(self, st: HotspotState, mem: Memory) -> None:
        """Follow the VPN when it goes down, comes back or changes, and put back what keeps devices to it."""
        now = time.monotonic()
        closer = now - mem.vpn_looked >= VPN_LOOK_SECONDS
        try:
            if now - mem.vpn_mended < VPN_MEND_SECONDS:
                return
            mem.past_vpn = None
            if closer:
                mem.vpn_looked = now
            if hotspot.vpn_is_well(st, closer):
                return
            mem.vpn_mended = now
            with lock.command_lock("watch"):
                before, info = hotspot.vpn_through(), hotspot.mend_vpn()
            if info is not None:
                _say_through(before, info["interface"])
        except hotspot.PastTheVpn as exc:
            mem.past_vpn = f"Devices can't be kept to the VPN: {exc.message}"
        except SettingsLost:
            pass  # since the look: the next one leaves all as it is
        except Exception as exc:  # noqa: BLE001 - the watcher outlives any one failure
            _report_unexpected("keeping devices to the VPN", exc)

    @staticmethod
    def _frozen(st: HotspotState, mem: Memory) -> bool:
        """Are the settings of ``st`` lost, which keep its devices to a VPN? Nothing is done by the settings then."""
        frozen = hotspot.settings_lost(st)
        if frozen and not mem.frozen:
            output.warn("The hotspot stays as it is, with its devices kept to the VPN they went through.")
            _report(SettingsLost())
        if frozen != mem.frozen:  # what was found before was by other rules: look again at once
            mem.past_vpn, mem.vpn_mended = None, float("-inf")
        mem.frozen = frozen
        return frozen

    def _keep_frozen(self, st: HotspotState, mem: Memory) -> None:
        """Follow the VPN for a hotspot whose settings are lost; it stops only if devices can't be kept to it."""
        now = time.monotonic()
        closer = now - mem.vpn_looked >= VPN_LOOK_SECONDS
        try:
            if now - mem.vpn_mended < VPN_MEND_SECONDS:
                return
            mem.past_vpn = None
            if closer:
                mem.vpn_looked = now
            if hotspot.frozen_is_well(st, closer):
                return
            mem.vpn_mended = now
            with lock.command_lock("watch"):
                current = hotspot.current()
                if current is None or not hotspot.settings_lost(current):
                    return  # stopped, or restored
                before = hotspot.vpn_through()
                try:
                    problem = hotspot.follow_vpn_frozen(current)
                except SetupError as exc:
                    mem.past_vpn = f"The hotspot can't stay as it is, and its settings are lost: {exc.message}"
                    return
            through = hotspot.vpn_through()
            if problem and before and not through:
                output.warn(f"Devices that go through the VPN have no internet now. {problem}")
            else:
                _say_through(before, through)
        except Exception as exc:  # noqa: BLE001 - the watcher outlives any one failure
            _report_unexpected("keeping devices to the VPN", exc)

    def _idle(self, st: HotspotState, mem: Memory) -> Optional[int]:
        """The idle_stop minutes, if the hotspot has gone unused that long. Looks every IDLE_CHECK_SECONDS."""
        now = time.monotonic()
        if now - mem.idle_checked < IDLE_CHECK_SECONDS:
            return None
        mem.idle_checked = now
        try:
            minutes = idle_minutes(st)
            expired = idle_expired(minutes, bool(minutes) and clients.anyone_connected(st), now, mem)
            _record_idle(st, mem, now)
        except Exception as exc:  # noqa: BLE001 - the watcher outlives any one failure
            _report_unexpected("checking for connected devices", exc)
            return None
        return minutes if expired else None

    def _stop_idle(self, minutes: int) -> bool:
        return self._stop_for(f"No device has been connected for {minutes} min (idle_stop)")

    def _stop_used_up(self, cap: int) -> bool:
        return self._stop_for(f"All devices together used {units.megabytes(cap)} (total_cap)")

    def _stop_frozen(self, why: str, st: HotspotState) -> bool:
        stopped = self._stop_if(why, st, hotspot.settings_lost)
        if stopped:
            _report(SettingsLost(taken_down=True))
        return stopped

    @staticmethod
    def _stop_if(why: str, st: HotspotState, still: Callable[[HotspotState], bool]) -> bool:
        """Stop ``st`` for good as _stop_for, unless a command put it right, or stopped it, meanwhile."""
        try:
            stopped = hotspot.stop_if(st, still)
        except TwinfiError as exc:  # as in _stop_for
            output.warn(f"{why}. Could not stop the hotspot: {exc.message}")
            return False
        if stopped:
            output.info(f"{why}; stopped the hotspot.")
        return stopped

    @staticmethod
    def _stop_for(why: str) -> bool:
        """Stop the hotspot as `twinfi stop` would, so nothing restarts it; False if it couldn't."""
        output.info(f"{why}; stopping the hotspot.")
        hotspot.request_stop()
        try:
            hotspot.stop()
        except TwinfiError as exc:  # e.g. another action holds the lock: try again next time
            output.warn(f"Could not stop the hotspot: {exc.message}")
            return False
        return True

    def _finish(self) -> None:
        if paths.KEEP_MARKER.exists():
            # `twinfi disable` is stopping the service, not the hotspot.
            fsutil.remove(paths.KEEP_MARKER)
            output.info("No longer watching; the hotspot keeps running.")
        else:
            hotspot.stop()
