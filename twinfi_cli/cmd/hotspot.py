"""start / stop / run."""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Dict, Optional

from .. import units
from ..config import validate
from ..core import fsutil, output, paths
from ..core.output import C
from ..hw import interfaces
from ..schema import StartJson
from ..services import guard, hotspot, phone, watch
from ..state import HotspotState
from .args import Args
from .service import twinfi_binary


def _options(args: Args) -> hotspot.StartOptions:
    return hotspot.StartOptions(
        method=args.method or None,  # None: the profile's setting
        allow_disconnect=args.allow_disconnect,
        wait_sta=args.wait_sta,
        interface=args.interface,
        automatic=args.automatic,
    )


def _apply_overrides(args: Args, opts: hotspot.StartOptions) -> None:
    """``start --ssid/--password-stdin``: save to the active profile first (one pkexec prompt for the GUI)."""
    from .config import apply_settings, read_password_stdin

    settings: Dict[str, Optional[str]] = {}
    if args.ssid:
        settings["ssid"] = validate.ssid(args.ssid)
    if args.password_stdin:
        settings["password"] = validate.password(read_password_stdin())
    if settings:
        hotspot.require_root("Changing the configuration")
        hotspot.make_way(opts)
        apply_settings(settings, quiet=True)


def _resume_marker() -> Optional[Dict[str, object]]:
    """The options `stop --for-resume` saved, or None if there is nothing to resume. Removes the marker."""
    try:
        text = paths.RESUME_MARKER.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError:
        text = ""
    # Gone before the start: a start that fails must not leave it for the next resume.
    fsutil.remove(paths.RESUME_MARKER)
    try:
        saved: object = json.loads(text)
    except ValueError:
        return {}  # an empty marker, from a sleep hook before 0.15: start with the profile's settings
    return saved if isinstance(saved, dict) else {}


def cmd_start(args: Args) -> int:
    hotspot.require_root("Starting the hotspot")
    opts = _start_options(args)
    if opts is None:
        output.info("No hotspot to restore after sleep.")
        return 0
    _apply_overrides(args, opts)
    return _start(opts, args.json)


def _start(opts: hotspot.StartOptions, as_json: bool) -> int:
    if not as_json:
        output.head("twinfi — Starting hotspot")
    if hotspot.current() is None:
        guard.stop()  # a watcher still retrying an earlier hotspot would race this start
    result = hotspot.start(opts)
    st = result.state
    watching = guard.launch(twinfi_binary(), opts)
    if not watching and not guard.service_watches():
        _warn_unwatched(st)

    if as_json:
        document: StartJson = {"hotspot": st.to_dict(), "method": result.strategy.name}
        print(json.dumps(document, indent=2))
    else:
        _report_start(result, watching)
    return 0


def _warn_unwatched(st: HotspotState) -> None:
    """idle_stop and the data caps are the watcher's job: say so when nothing watches this hotspot."""
    total = watch.total_cap(st)[0]
    minutes, cap, own = watch.idle_minutes(st), watch.data_cap(st), any(watch.device_caps(st).values())
    if minutes:
        output.warn(f"idle_stop is {minutes} min, but nothing watches this hotspot, so it won't stop by itself.")
    if cap:
        output.warn(f"data_cap is {units.megabytes(cap)}, but nothing watches this hotspot, so no device is slowed.")
    elif own:
        output.warn("Devices have their own data caps, but nothing watches this hotspot, so none is slowed.")
    if total:
        output.warn(f"total_cap is {units.megabytes(total)}, but nothing watches this hotspot, so it isn't followed.")
    if minutes or cap or own or total:
        output.hint("Start it with the watcher instead: sudo twinfi run (or sudo twinfi enable, at boot)")


def _start_options(args: Args) -> Optional[hotspot.StartOptions]:
    """How to start: the command line's options, completed after sleep with how the hotspot
    was started before (None: nothing to resume)."""
    opts = _options(args)
    if not args.resume:
        return opts
    saved = _resume_marker()
    return None if saved is None else replace(hotspot.with_resume_options(opts, saved), unattended=True)


def _report_start(result: hotspot.StartResult, watching: bool) -> None:
    st = result.state
    output.ok(
        f"Hotspot '{st.ssid}' is live on {C.BOLD}{st.ap_interface}{C.RESET} "
        f"({st.method}, channel {st.channel}, {validate.band_name(st.band)})"
    )
    link = interfaces.sta_link(st.base_interface)
    if link and result.strategy.keeps_wifi:
        output.ok(f"Still connected to '{link.ssid}'")
    for note in st.notes:
        output.info(note)
    if st.subnet:
        output.info(f"Clients get addresses in {st.subnet} (gateway {st.gateway})")
    if result.generated_password:
        output.info("No password was set, so a random one was generated.")
    if output.is_interactive():
        # Only on a terminal: under systemd stdout lands in the journal.
        from ..config import store

        password = store.load()["password"]
        if password:
            output.reveal_secret("Password", password)
    else:
        output.info("Show the password with: sudo twinfi config --show-password")
    if watching and st.same_channel_required:
        output.info("If your WiFi network changes channel, the hotspot steps aside and comes back when it can.")
    output.info("Stop with: sudo twinfi stop")
    output.blank()


def cmd_stop(args: Args) -> int:
    hotspot.require_root("Stopping the hotspot")
    output.head("twinfi — Stopping hotspot")
    before = hotspot.current()
    hotspot.request_stop()  # before anything: a watcher must not restart what is being stopped
    watched = guard.stop()  # first, so it can't restart what is being stopped
    st = hotspot.stop() or before
    if args.for_resume and st is not None:
        fsutil.atomic_write(paths.RESUME_MARKER, json.dumps(st.start_options) + "\n", mode=0o644)
    if st is None:
        output.info("Stopped waiting to restart the hotspot." if watched else "No hotspot is running.")
    else:
        output.ok(f"Hotspot '{st.ssid}' on {st.ap_interface} stopped.")
    output.blank()
    return 0


def cmd_restart(args: Args) -> int:
    """Stop and start with what the hotspot was started with, and the active profile as it is now."""
    hotspot.require_root("Restarting the hotspot")
    running = hotspot.current()
    cmd_stop(args)
    opts = _options(args)
    if running is not None:
        opts = hotspot.with_resume_options(opts, {**running.start_options, "profile": None})
    return _start(replace(opts, restart=True), args.json)


def cmd_run(args: Args) -> int:
    hotspot.require_root("Running the hotspot service")
    watcher = watch.Watcher(_options(args), phones=phone.Keeper(lambda: phone.Child(twinfi_binary())))
    watcher.install_signal_handlers()
    return watcher.run()
