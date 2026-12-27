"""What NetworkManager does while it connects a VPN, told as it happens: its steps, and its log's lines."""

from __future__ import annotations

import json
import re
import subprocess
import threading
import time
from contextlib import contextmanager
from datetime import datetime
from typing import Callable, Dict, Iterator, List, Optional

from ..core import shell
from ..schema import VPN_STEP

Tell = Callable[[str], object]

LONGEST = 300  # characters of one line
LOOK_SECONDS = 0.4  # between looks at the step
LAST_WORDS = 0.4  # how long after the end the log may still have something to say about it
OPENVPN, MANAGER = "nm-openvpn", "NetworkManager"
# NMVpnConnectionState, whose numbers nmcli shows in every language
STEPS: Dict[str, str] = {
    "1": "Getting ready",
    "2": "Checking the login",
    "3": "Reaching the server",
    "4": "Getting an address",
}
ANSWERED = "The server answered, signing in"
_TRIES = ("link remote:", "Attempting to establish TCP connection")
_ANSWERS = ("TLS: Initial packet", "VERIFY OK", "Peer Connection Initiated")


def _entry(line: str) -> Dict[str, object]:
    """An entry of the journal (``-o json``); empty if it isn't one, or not all of it."""
    try:
        entry: object = json.loads(line)
    except ValueError:
        return {}
    return entry if isinstance(entry, dict) else {}


def message(line: str, name: str, uuid: str) -> Optional[str]:
    """What an entry of the journal says about the VPN; None if it is about something else."""
    entry = _entry(line)
    said: object = entry.get("MESSAGE")
    if not isinstance(said, str):  # not text, or nothing
        return None
    if entry.get("SYSLOG_IDENTIFIER") != OPENVPN:
        said = re.sub(r"^<\w+>\s+\[[\d.]+\]\s*", "", said)
        if uuid not in said and not re.search(rf"\({re.escape(name)}\)", said):
            return None
    # Some of it comes from the server: nothing that a terminal would take for a command.
    clean = " ".join("".join(c if c.isprintable() else " " for c in said).split())
    return clean[:LONGEST] or None


class Steps:
    """Tells each step once."""

    def __init__(self, tell: Tell) -> None:
        self._tell = tell
        self._number = 0
        self._answered = False
        self._lock = threading.Lock()  # one thread follows the log, another the state

    def state(self, shown: str) -> None:
        """``shown``: such as "3 - VPN connecting"."""
        number = shown.partition(" ")[0]
        with self._lock:
            if number in STEPS and int(number) > self._number:
                self._number = int(number)
                self._tell(VPN_STEP + STEPS[number])

    def heard(self, line: str) -> None:
        if any(sign in line for sign in _TRIES):
            self.state("3")
        with self._lock:
            if not self._answered and self._number <= 3 and any(sign in line for sign in _ANSWERS):
                self._answered, self._number = True, 3
                self._tell(VPN_STEP + ANSWERED)


class _Journal:
    """What the journal says about the VPN, from now on: as it comes, and at the end all the rest."""

    def __init__(self, name: str, uuid: str, steps: Steps, tell: Tell) -> None:
        self._name, self._uuid, self._steps, self._tell = name, uuid, steps, tell
        self._from = f"--since=@{int(time.time())}"
        self._follower = self._follow()
        self._thread = threading.Thread(target=self._listen, daemon=True)
        self._thread.start()

    def _follow(self) -> Optional[subprocess.Popen[str]]:
        try:
            return shell.follow(self._argv("--follow", "--no-tail"))
        except OSError as exc:
            self._tell(f"The journal can't be read: {exc.strerror or exc}")
            return None

    def _argv(self, *options: str) -> List[str]:
        who = [f"--identifier={each}" for each in (OPENVPN, MANAGER)]
        return ["journalctl", *options, self._from, "--output=json", *who]

    def _listen(self) -> None:
        for line in (self._follower.stdout if self._follower is not None else None) or ():
            self._hear(line)

    def _hear(self, line: str) -> None:
        said = message(line, self._name, self._uuid)
        if said is not None:
            self._steps.heard(said)
            self._tell(f"{datetime.now():%H:%M:%S} {said}")
        cursor = _entry(line).get("__CURSOR")
        if isinstance(cursor, str):
            self._from = f"--after-cursor={cursor}"

    def end(self) -> None:
        if self._follower is None:
            return
        self._thread.join(LAST_WORDS)
        self._follower.terminate()
        self._follower.wait()
        self._thread.join()
        # A quick connection is up before the follower has opened the journal, on a busy computer.
        shell.run(["journalctl", "--sync"])
        for line in shell.out(self._argv()).splitlines():
            self._hear(line)


@contextmanager
def following(name: str, uuid: str, tell: Optional[Tell]) -> Iterator[None]:
    """While in this block, ``tell`` what NetworkManager does for the VPN; None: don't."""
    if tell is None:
        yield
        return
    steps, over = Steps(tell), threading.Event()
    steps.state("1")  # from now on it can be stopped
    journal = _Journal(name, uuid, steps, tell) if shell.have("journalctl") else None
    if journal is None:
        tell("This system has no journal, so only the steps are shown.")
    looking = threading.Thread(target=_look, args=(uuid, steps, over), daemon=True)
    looking.start()
    try:
        yield
    finally:
        over.set()
        if journal is not None:
            journal.end()
        looking.join()


def _state(shown: str) -> str:
    """nmcli takes a request for only this field for one of the settings, and refuses it."""
    return next((line.partition(":")[2] for line in shown.splitlines() if line.startswith("VPN.VPN-STATE:")), "")


def _look(uuid: str, steps: Steps, over: threading.Event) -> None:
    while True:
        steps.state(_state(shell.out(["nmcli", "-t", "connection", "show", "uuid", uuid])))
        if over.wait(LOOK_SECONDS):
            return
