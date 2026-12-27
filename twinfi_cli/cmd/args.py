"""The parsed command line, typed.

argparse gives an untyped namespace; :func:`from_namespace` turns it into
:class:`Args` once, checking each value, so the commands read typed fields and
a misspelt option name is a type error instead of an AttributeError at run
time. Options a command doesn't have keep their defaults.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass, fields
from typing import Dict, List, Optional, Tuple, Union


@dataclass
class Args:
    command: str = ""
    action: Optional[str] = None  # clients and profile: the subcommand
    json: bool = False
    csv: bool = False  # usage
    # start, run
    method: Optional[str] = None
    allow_disconnect: bool = False
    wait_sta: float = 0.0
    interface: Optional[str] = None
    automatic: bool = False  # not an option: a start no one asked for now (the schedule's), which `twinfi stop` ends
    # start
    ssid: Optional[str] = None
    password_stdin: bool = False  # also config
    resume: bool = False
    # stop
    for_resume: bool = False
    # status, with the deprecated aliases of apsta <= 0.6
    clients: bool = False
    check: bool = False
    serve: bool = False
    disconnect: Optional[str] = None
    limit_client: Optional[str] = None
    limit_kbps: Optional[int] = None
    use_profile: Optional[str] = None
    # clients
    client: Optional[str] = None
    block: bool = False
    kbps: Optional[int] = None
    size: Optional[str] = None  # clients cap
    length: Optional[str] = None  # clients guest
    address: Optional[str] = None  # clients address
    port: Optional[str] = None  # clients forward, unforward
    to_port: Optional[str] = None
    udp: bool = False
    # sites
    sites: Optional[List[str]] = None
    devices: Optional[List[str]] = None
    device: Optional[str] = None
    switch: Optional[str] = None  # ads: on, off, update
    # vpn
    only: Optional[List[str]] = None  # the devices that go through it
    all_devices: bool = False
    vpn: Optional[str] = None  # one added from a file
    username: Optional[str] = None
    no_connect: bool = False
    log: bool = False  # show what happens while it connects
    # schedule, clients downtime
    window: Optional[str] = None  # "08:00-23:00" or "off"
    days: Optional[str] = None
    # config
    assignments: Optional[List[str]] = None  # --set KEY=VALUE, repeatable
    generate_password: bool = False
    show_password: bool = False
    # profile; clients name (the device's new name)
    name: Optional[str] = None
    from_profile: Optional[str] = None
    # backup, restore
    file: Optional[str] = None
    speed: bool = False
    undo: bool = False
    # uninstall
    keep_config: bool = False
    yes: bool = False
    # completion
    shell: Optional[str] = None
    profile_names: bool = False


def required(value: Optional[str], what: str) -> str:
    """A positional argument the parser always gives; UsageError if a caller left it out."""
    if value is None:
        from ..core.errors import UsageError

        raise UsageError(f"Missing {what}.")
    return value


def _value(values: Dict[str, object], name: str, kind: Union[type, Tuple[type, ...]], default: object) -> object:
    value = values.get(name, default)
    if value is not None and not isinstance(value, kind):
        raise TypeError(f"--{name.replace('_', '-')}: unexpected value {value!r}")
    return value


def _text(values: Dict[str, object], name: str) -> Optional[str]:
    value = _value(values, name, str, None)
    return value if isinstance(value, str) else None


def _flag(values: Dict[str, object], name: str) -> bool:
    return _value(values, name, bool, False) is True


def _int(values: Dict[str, object], name: str) -> Optional[int]:
    value = _value(values, name, int, None)
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _texts(values: Dict[str, object], name: str) -> Optional[List[str]]:
    value = _value(values, name, list, None)
    if value is None:
        return None
    assert isinstance(value, list)
    return [str(item) for item in value]


def from_namespace(namespace: argparse.Namespace) -> Args:
    """``namespace`` from :func:`twinfi_cli.cmd.registry.build_parser` as :class:`Args`.

    TypeError if it holds an option :class:`Args` doesn't declare, or a value
    of another type: the parser and this class have to agree.
    """
    values: Dict[str, object] = dict(vars(namespace))
    unknown = set(values) - {f.name for f in fields(Args)}
    if unknown:
        raise TypeError(f"options Args doesn't declare: {sorted(unknown)}")
    wait_sta = _value(values, "wait_sta", (int, float), 0.0)
    return Args(
        command=_text(values, "command") or "",
        action=_text(values, "action"),
        json=_flag(values, "json"),
        csv=_flag(values, "csv"),
        method=_text(values, "method"),
        allow_disconnect=_flag(values, "allow_disconnect"),
        wait_sta=float(wait_sta) if isinstance(wait_sta, (int, float)) else 0.0,
        interface=_text(values, "interface"),
        ssid=_text(values, "ssid"),
        password_stdin=_flag(values, "password_stdin"),
        resume=_flag(values, "resume"),
        for_resume=_flag(values, "for_resume"),
        clients=_flag(values, "clients"),
        check=_flag(values, "check"),
        serve=_flag(values, "serve"),
        disconnect=_text(values, "disconnect"),
        limit_client=_text(values, "limit_client"),
        limit_kbps=_int(values, "limit_kbps"),
        use_profile=_text(values, "use_profile"),
        client=_text(values, "client"),
        block=_flag(values, "block"),
        kbps=_int(values, "kbps"),
        size=_text(values, "size"),
        length=_text(values, "length"),
        address=_text(values, "address"),
        port=_text(values, "port"),
        to_port=_text(values, "to_port"),
        udp=_flag(values, "udp"),
        sites=_texts(values, "sites"),
        devices=_texts(values, "devices"),
        device=_text(values, "device"),
        switch=_text(values, "switch"),
        only=_texts(values, "only"),
        all_devices=_flag(values, "all_devices"),
        vpn=_text(values, "vpn"),
        username=_text(values, "username"),
        no_connect=_flag(values, "no_connect"),
        log=_flag(values, "log"),
        window=_text(values, "window"),
        days=_text(values, "days"),
        assignments=_texts(values, "assignments"),
        generate_password=_flag(values, "generate_password"),
        show_password=_flag(values, "show_password"),
        name=_text(values, "name"),
        from_profile=_text(values, "from_profile"),
        keep_config=_flag(values, "keep_config"),
        yes=_flag(values, "yes"),
        file=_text(values, "file"),
        undo=_flag(values, "undo"),
        speed=_flag(values, "speed"),
        shell=_text(values, "shell"),
        profile_names=_flag(values, "profile_names"),
    )
