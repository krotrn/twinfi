"""Start, stop and inspect the hotspot: the service layer's public interface.

The commands, the watcher and the guard use the hotspot through this module.
The work is done in:

* :mod:`.lifecycle`: whether a hotspot runs, stopping it, the shared types;
* :mod:`.starting`: choosing interface, channel and method, and starting;
* :mod:`.live`: blocked devices and speed limits, on a running hotspot and saved;
* :mod:`.guest`: the network for guests;
* :mod:`.overview`: ``twinfi status`` and the details phones join with.

Those modules call each other through the module (``lifecycle.current()``), so a
test patches a function where it is looked up: ``hotspot.X`` for what the
commands and the watcher call, ``lifecycle.X`` for what the service layer calls.
"""

from __future__ import annotations

from .guest import (
    guest_has_password,
    guest_is_well,
    guest_join,
    guest_problem,
    mend_guest,
    turn_off_guest,
    turn_on_guest,
)
from .lifecycle import (
    StartOptions,
    StartResult,
    StopRequested,
    current,
    is_alive,
    load_settings,
    request_stop,
    require_root,
    stop,
)
from .live import (
    NETWORK_KEYS,
    apply_blocklist,
    apply_data_cap,
    apply_device_rules,
    apply_groups,
    apply_limits,
    apply_network,
    apply_paused,
    apply_people,
    forget_group,
    give_pass,
    groups_block_sites,
    note_people,
    people_problem,
    remember_address,
    remember_block,
    remember_block_ads,
    remember_cap,
    remember_downtime,
    remember_forward,
    remember_group,
    remember_group_devices,
    remember_limit,
    remember_name,
    remember_paused,
    remember_person,
    remember_screen_time,
    remember_site,
    runs_other_profile,
    screen_time_today,
    set_metered,
    sync_paused,
    with_running_state,
)
from .overview import join_details, status
from .starting import (
    ChannelChoice,
    build_context,
    choose_channel,
    ensure_password,
    resolve_method,
    resume_options,
    select_interface,
    start,
    with_resume_options,
)

__all__ = [
    "ChannelChoice",
    "StartOptions",
    "StartResult",
    "StopRequested",
    "apply_device_rules",
    "apply_groups",
    "apply_blocklist",
    "apply_data_cap",
    "apply_limits",
    "NETWORK_KEYS",
    "apply_network",
    "set_metered",
    "apply_paused",
    "apply_people",
    "forget_group",
    "note_people",
    "people_problem",
    "remember_person",
    "build_context",
    "choose_channel",
    "current",
    "ensure_password",
    "give_pass",
    "groups_block_sites",
    "guest_has_password",
    "guest_is_well",
    "guest_join",
    "guest_problem",
    "mend_guest",
    "turn_off_guest",
    "turn_on_guest",
    "is_alive",
    "join_details",
    "load_settings",
    "remember_address",
    "remember_block",
    "remember_block_ads",
    "remember_site",
    "remember_cap",
    "remember_downtime",
    "remember_forward",
    "remember_group",
    "remember_group_devices",
    "remember_limit",
    "remember_name",
    "remember_paused",
    "remember_screen_time",
    "request_stop",
    "require_root",
    "resolve_method",
    "resume_options",
    "runs_other_profile",
    "screen_time_today",
    "select_interface",
    "start",
    "status",
    "stop",
    "sync_paused",
    "with_resume_options",
    "with_running_state",
]
