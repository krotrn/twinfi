"""Control the hotspot from a phone: a page of its own, for the phones you allow, with a password.

Two processes. One runs as no one and talks to the phones (:mod:`twinfi_cli.net.phoneweb`). The
other, here, has root's rights and does only what a :class:`Desk` knows, after it checked that the
phone is allowed and has logged in: whoever takes over the first can still only knock at the second.
The watcher keeps them running (:class:`Keeper`).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import select
import signal
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Callable, Dict, List, Mapping, NamedTuple, NoReturn, Optional, Protocol, Sequence, Tuple, Union

from ..config import store, validate
from ..core import fsutil, lock, output, paths, shell
from ..core.errors import SetupError, TwinfiError, UsageError
from ..net import clients, phoneport, phoneweb
from ..schema import Join, JoinStatus, PhoneJson, PhoneRunning, conforms
from ..share import qr_matrix, wifi_share_string
from ..state import HotspotState
from . import guard, hotspot, phoneacts

SESSION_SECONDS = 12 * 3600.0
SESSIONS_EACH = 5
FREE_TRIES = 5  # wrong passwords in a row before the next has to wait
FIRST_WAIT, LONGEST_WAIT = 30.0, 3600.0
RETRY_MIN, RETRY_MAX = 5.0, 300.0
CHECK_SECONDS = 5.0  # how often the root side looks whether it is still wanted
ACTION_SECONDS = 100.0  # downloading the ad list, or measuring the speed, may take a while
ASKED_UNIT = "twinfi-asked.service"
CERTIFICATE_DAYS = 800  # phones refuse longer ones
_RENEW_SECONDS = 30 * 86400
_MAX_LINE = 65536  # between the two processes
_NOT_YOURSELF = ("pause", "block")


# ── settings ──────────────────────────────────────────────────────────────────


class Settings(NamedTuple):
    on: bool
    devices: List[str]


def _read(path: Path) -> Dict[str, object]:
    try:
        data: object = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def load() -> Settings:
    data = _read(paths.PHONE_PATH)
    listed = data.get("devices")
    devices = []
    for mac in listed if isinstance(listed, list) else []:
        try:
            devices.append(validate.mac(str(mac)))
        except UsageError:
            continue
    return Settings(data.get("on") is True, devices)


def save(on: bool, devices: Sequence[str]) -> None:
    document = {"on": on, "devices": list(dict.fromkeys(devices))}
    fsutil.atomic_write(paths.PHONE_PATH, json.dumps(document, indent=2) + "\n")


def _hash(password: str, salt: bytes) -> bytes:
    return hashlib.scrypt(password.encode("utf-8", "surrogatepass"), salt=salt, n=2**14, r=8, p=1)


def set_password(password: str) -> None:
    """Whoever is logged in has to log in again."""
    salt = secrets.token_bytes(16)
    document = {"salt": salt.hex(), "hash": _hash(password, salt).hex()}
    fsutil.atomic_write(paths.PHONE_PASSWORD, json.dumps(document) + "\n", mode=0o600)


def has_password() -> bool:
    return paths.PHONE_PASSWORD.exists()


def is_password(password: str) -> bool:
    known = _read(paths.PHONE_PASSWORD)
    try:
        salt, expected = bytes.fromhex(str(known.get("salt"))), bytes.fromhex(str(known.get("hash")))
    except ValueError:
        return False
    return len(expected) == 64 and len(salt) == 16 and hmac.compare_digest(_hash(password, salt), expected)


# ── certificate ───────────────────────────────────────────────────────────────


def ensure_certificate(address: str) -> None:
    """Have a certificate; the same one as long as it lasts, since phones remember that you trust it."""
    pem = paths.PHONE_CERTIFICATE
    if not shell.have("openssl"):
        raise SetupError("Making the page's certificate needs openssl.", hints=["Install openssl."])
    if (
        fingerprint() is not None
        and shell.run(["openssl", "x509", "-checkend", str(_RENEW_SECONDS), "-in", str(pem)]).ok
    ):
        return
    pem.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=pem.parent, prefix=".phone-") as folder:
        key, certificate = Path(folder, "key"), Path(folder, "certificate")
        shell.run(
            ["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes"]
            + ["-days", str(CERTIFICATE_DAYS), "-subj", "/CN=twinfi", "-addext", f"subjectAltName=IP:{address}"]
            + ["-addext", "extendedKeyUsage=serverAuth", "-keyout", str(key), "-out", str(certificate)]
        ).check("Making the page's certificate")
        fsutil.atomic_write(pem, key.read_text() + certificate.read_text(), mode=0o600)


def fingerprint() -> Optional[str]:
    """What a phone shows of the certificate, to compare; None without one, or without root."""
    try:
        text = paths.PHONE_CERTIFICATE.read_text(encoding="utf-8")
        found = re.search(r"-----BEGIN CERTIFICATE-----.+?-----END CERTIFICATE-----", text, re.DOTALL)
        der = ssl.PEM_cert_to_DER_cert(found.group()) if found else b""
    except (OSError, ValueError):
        return None
    return hashlib.sha256(der).digest().hex(":").upper() if der else None


def tls_context() -> ssl.SSLContext:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(paths.PHONE_CERTIFICATE)
    return context


# ── what a phone may ask ──────────────────────────────────────────────────────


@dataclass
class _Session:
    mac: str
    ends: float
    password: str  # what the password's file said


@dataclass
class _Tries:
    wrong: int = 0
    wait_until: float = 0.0


class _Refused(Exception):
    def __init__(self, code: int, why: str) -> None:
        super().__init__(why)
        self.code = code


class Desk:
    """Answers what the web side passes on, and trusts nothing in it but that the kernel gave the MAC address."""

    def __init__(
        self,
        run_twinfi: Callable[[Sequence[str]], shell.Result],
        launch: Callable[[Sequence[str]], None],
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """``launch`` starts a command that ends this very process, and must outlive it."""
        self._run_twinfi = run_twinfi
        self._launch = launch
        self._clock = clock
        self._sessions: Dict[str, _Session] = {}  # by the token's hash
        self._tries: Dict[str, _Tries] = {}
        self._does: Dict[str, Callable[[str, Mapping[str, object]], Dict[str, object]]] = {
            "status": lambda mac, _: phoneacts.overview(mac),
            "act": self._act,
            "join": lambda mac, asked: self._hotspot_code(mac, asked.get("password")),
            "guest": lambda *_: _guest_code(),
            "guest_on": lambda *_: {"message": _guest_message(self._run(["guest", "on", "--json"]))},
            "power": lambda mac, asked: self._power(mac, asked.get("action"), asked.get("password")),
            "usage": lambda *_: self._usage(),
            "slow": lambda _, asked: self._slow(asked.get("action") == "speed"),
        }

    def answer(self, asked: Mapping[str, object]) -> Dict[str, object]:
        try:
            return self._answer(asked)
        except _Refused as exc:
            return {"error": str(exc), "code": exc.code}
        except phoneacts.NotOffered:
            return {"error": "The page can't do that.", "code": 400}
        except TwinfiError as exc:
            return {"error": exc.message, "code": 500}
        except Exception as exc:  # noqa: BLE001 - one odd request must not end the page for everyone
            output.err(f"Unexpected error on the page for phones: {type(exc).__name__}: {exc}")
            return {"error": "Something went wrong. The computer's log says more.", "code": 500}

    def _answer(self, asked: Mapping[str, object]) -> Dict[str, object]:
        op, mac = asked.get("op"), asked.get("mac")
        settings = load()
        if not settings.on or not isinstance(mac, str) or mac not in settings.devices:
            raise _Refused(403, "This device may not use the page.")
        if op == "knock":
            return {"ok": True}
        if op == "login":
            return {"token": self._log_in(mac, asked.get("password"))}
        token = _token_hash(asked.get("token"))
        self._require_session(token, mac)
        if op == "logout":
            del self._sessions[token]
            return {"message": "Logged out"}
        does = self._does.get(op) if isinstance(op, str) else None
        if does is None:
            raise phoneacts.NotOffered
        return does(mac, asked)

    def _usage(self) -> Dict[str, object]:
        return phoneacts.usage(self._run(["usage", "--json"]), date.today())

    def _slow(self, measured: bool) -> Dict[str, object]:
        return phoneacts.slowness(self._run(["why-slow", "--json", *(["--speed"] if measured else [])]))

    def _check_password(self, mac: str, password: object, code: int) -> None:
        """Refused, with ``code`` if it is wrong; one that guesses has to wait."""
        now = self._clock()
        tries = self._tries.setdefault(mac, _Tries())
        if now < tries.wait_until:
            raise _Refused(429, f"Too many wrong passwords. Try again in {tries.wait_until - now:.0f} s.")
        if not isinstance(password, str) or len(password) > 200 or not is_password(password):
            tries.wrong += 1
            if tries.wrong >= FREE_TRIES:
                tries.wait_until = now + min(FIRST_WAIT * 2 ** min(tries.wrong - FREE_TRIES, 20), LONGEST_WAIT)
                output.warn(f"{mac} gave {tries.wrong} wrong passwords for the page for phones.")
            raise _Refused(code, "Wrong password.")
        del self._tries[mac]

    def _hotspot_code(self, mac: str, password: object) -> Dict[str, object]:
        """Being logged in isn't enough: whoever picks up the phone would get it."""
        self._check_password(mac, password, 403)  # 401 is for who has to log in
        join = hotspot.join_details(store.load())
        if join is None:
            raise _Refused(500, "The hotspot has no password yet.")
        return _code(join)

    def _log_in(self, mac: str, password: object) -> str:
        self._check_password(mac, password, 401)
        own = [token for token, session in self._sessions.items() if session.mac == mac]
        for token in own[: len(own) - SESSIONS_EACH + 1] if len(own) >= SESSIONS_EACH else []:
            del self._sessions[token]
        token = secrets.token_urlsafe(32)
        self._sessions[_token_hash(token)] = _Session(mac, self._clock() + SESSION_SECONDS, _password_file())
        return token

    def _require_session(self, token: str, mac: str) -> None:
        session = self._sessions.get(token)
        if session is not None and (session.ends <= self._clock() or session.password != _password_file()):
            del self._sessions[token]
            session = None
        if session is None or session.mac != mac:
            raise _Refused(401, "Log in first.")

    def _act(self, own: str, asked: Mapping[str, object]) -> Dict[str, object]:
        action, device, value = asked.get("action"), asked.get("device"), asked.get("value")
        names = phoneacts.shown_macs(own)
        if device is None:
            away = phoneacts.chosen_for_vpn() if action == "vpn_only" else []
            argv = phoneacts.for_everyone(action, value, [*names, *away])
        elif not isinstance(device, str) or device not in names:
            raise phoneacts.NotOffered
        else:
            argv = phoneacts.for_device(action, device, value)
            if device == own and action in _NOT_YOURSELF:
                raise _Refused(400, "That is this phone: do it at the computer.")
        lines = _lines(self._run(argv))
        said = _sentences(lines) if action == "resume" else "".join(lines[:1])  # what else keeps it offline
        for mac, name in names.items():
            said = said.replace(mac, name)
        return {"message": said or "Done"}

    def _power(self, mac: str, action: object, password: object) -> Dict[str, object]:
        """This phone goes offline by it, and after a stop can't undo it: not for whoever picks it up."""
        if action not in ("stop", "restart"):
            raise phoneacts.NotOffered
        self._check_password(mac, password, 403)
        self._launch([str(action)])
        return {"message": "The hotspot stops now." if action == "stop" else "The hotspot restarts now."}

    def _run(self, argv: Sequence[str]) -> str:
        result = self._run_twinfi(argv)
        if not result.ok:
            raise _Refused(500, "".join(_lines(result.stderr or result.stdout)[:1]) or "It didn't work.")
        return result.stdout


def _token_hash(token: object) -> str:
    return hashlib.sha256(str(token).encode("utf-8", "surrogatepass")).hexdigest()


def _password_file() -> str:
    return str(_read(paths.PHONE_PASSWORD).get("hash"))


def _lines(said: str) -> List[str]:
    """The messages in what a command printed, without their marks."""
    lines = (re.sub(r"^\W+", "", line).strip() for line in said.splitlines())
    return [line for line in lines if line]


def _sentences(lines: Sequence[str]) -> str:
    return " ".join(line if line.endswith(".") or line == lines[-1] else f"{line}." for line in lines)


def _guest_message(printed: str) -> str:
    try:
        document: object = json.loads(printed)
    except ValueError:
        document = None
    problem = document.get("problem") if isinstance(document, dict) else None
    return f"Guests can't join yet. {problem}" if problem else "The guest network is on"


def _guest_code() -> Dict[str, object]:
    running = hotspot.current()
    return _code(hotspot.guest_join(running.profile if running else None))


def _code(join: Union[Join, JoinStatus]) -> Dict[str, object]:
    """What a device joins with, for the phone to show."""
    code = qr_matrix(wifi_share_string(join["ssid"], join["password"], join["hidden"]))
    rows = ["".join("1" if dark else "0" for dark in row) for row in code] if code else None
    return {"ssid": join["ssid"], "password": join["password"], "qr": rows}


# ── the two processes ─────────────────────────────────────────────────────────


def ip_of(st: Optional[HotspotState]) -> Optional[str]:
    """This computer's address in the hotspot, if it has one yet."""
    return clients.own_address(st, st.ap_interface) if st is not None else None


def address(st: Optional[HotspotState]) -> Optional[str]:
    ip = ip_of(st)
    return f"https://{ip}:{phoneweb.PORT}" if ip else None


def note_running(st: HotspotState, trouble: Optional[str]) -> None:
    """Tell ``twinfi phone`` that the page is there, or why it isn't."""
    record: PhoneRunning = {"started_at": st.started_at, "problem": trouble}
    paths.ensure_run_dir()
    fsutil.atomic_write(paths.PHONE_RUNNING, json.dumps(record))


def problem() -> Optional[str]:
    """Why phones can't open the page now; None if they can, or if it isn't wanted or no hotspot runs."""
    st = hotspot.current()
    if st is None or not load().on:
        return None
    if not has_password():
        return "It has no password. Set one: sudo twinfi phone password"
    record: object = _read(paths.PHONE_RUNNING)
    if conforms(record, PhoneRunning) and record["started_at"] == st.started_at:
        return record["problem"]
    return "It isn't up yet. It comes up within seconds where something watches the hotspot: sudo twinfi enable"


def info(password: Optional[str] = None) -> PhoneJson:
    settings = load()
    return {
        "on": settings.on,
        "devices": settings.devices,
        "address": address(hotspot.current()),
        "fingerprint": fingerprint(),
        "problem": problem(),
        "password": password,
    }


def serve(binary: str) -> int:
    """Serve the page until the hotspot, or whoever started this, is gone (root)."""
    st = hotspot.current()
    if st is None:
        raise TwinfiError("The hotspot is not running.")
    paths.ensure_run_dir()
    held = lock.try_hold(paths.PHONE_LOCK)
    if held is None:
        return 0  # another watcher's page has the port; its watcher's keeper retries, and takes over if it ends
    try:
        return _serve(st, binary)
    except (TwinfiError, OSError) as exc:
        why = exc.message if isinstance(exc, TwinfiError) else _why(exc)
        note_running(st, why)
        output.err(f"No page for phones: {why}")
        return 1
    finally:
        held.close()


def _why(exc: OSError) -> str:
    if exc.errno == 98:  # EADDRINUSE
        return f"Another program uses port {phoneweb.PORT}."
    return str(exc)


def _serve(st: HotspotState, binary: str) -> int:
    if not has_password():
        raise SetupError("It has no password. Set one: sudo twinfi phone password")
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))  # so that what follows is undone
    ip = ip_of(st)
    if not ip:
        raise SetupError("The hotspot has no address yet.")
    ensure_certificate(ip)
    listener, tls = phoneweb.listen(ip, st.ap_interface), tls_context()
    ours, theirs = socket.socketpair()
    sys.stdout.flush()
    sys.stderr.flush()
    child = os.fork()  # before this process reads anything else that is secret
    if child == 0:
        ours.close()
        _be_the_web_side(listener, tls, theirs, st.ap_interface)
    theirs.close()
    listener.close()
    try:
        phoneport.open_port(st.ap_interface, phoneweb.PORT)
        note_running(st, None)
        output.ok(f"Phones you allowed can control the hotspot at {address(st)}")
        desk = Desk(
            lambda argv: shell.run([binary, *argv], timeout=ACTION_SECONDS), lambda argv: _launch([binary, *argv])
        )
        _answer_until_done(ours, desk, st)
    finally:
        phoneport.close_port()
        fsutil.remove(paths.PHONE_RUNNING)
        ours.close()
        os.kill(child, signal.SIGKILL)
        os.waitpid(child, 0)
    return 0


def _launch(argv: Sequence[str]) -> None:
    """Run ``argv`` apart from the watcher, which would take it down with itself, and once the phone has its answer."""
    later = ["sh", "-c", 'sleep 1; exec "$@"', "sh", *argv]
    if not guard.available():
        shell.leave(later)
        return
    result = shell.run(["systemd-run", f"--unit={ASKED_UNIT}", "--collect", "--quiet", "--", *later])
    if not result.ok:
        raise TwinfiError("It didn't work. Is the hotspot already stopping or restarting?")


def _be_the_web_side(listener: socket.socket, tls: ssl.SSLContext, root: socket.socket, interface: str) -> NoReturn:
    try:
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(sig, signal.SIG_DFL)
        with open(os.devnull, "rb") as nothing:
            os.dup2(nothing.fileno(), 0)  # what tells the root side that whoever started it is gone
        # It reads the page's files, which may be where only root can: twinfi in /root, say.
        server = phoneweb.PhoneServer(listener, tls, _Line(root).ask, lambda ip: phoneweb.mac_of(ip, interface))
        phoneweb.drop_privileges()
        server.serve_forever()
    except Exception as exc:  # noqa: BLE001 - said here, as nothing else would
        sys.stderr.write(f"The page for phones ended: {type(exc).__name__}: {exc}\n")
        sys.stderr.flush()
    finally:  # never go on as a copy of the root side
        os._exit(1)


def _end_with(root: socket.socket) -> None:
    """End this process when the root side does, even if that was killed: the port must be free for the next."""
    closed = select.poll()
    closed.register(root, 0)  # nothing but that the other end is closed
    closed.poll()
    os._exit(0)


class _Line:
    """The web side's end of the socket between the two processes: a line of JSON each way, one phone at a time."""

    def __init__(self, end: socket.socket) -> None:
        self._stream = end.makefile("rwb")
        self._turn = threading.Lock()
        threading.Thread(target=_end_with, args=(end,), daemon=True).start()

    def ask(self, asked: Mapping[str, object]) -> Dict[str, object]:
        with self._turn:
            try:
                self._stream.write(json.dumps(asked).encode() + b"\n")
                self._stream.flush()
                line = self._stream.readline()
            except OSError:
                line = b""
        if not line:
            os._exit(0)  # the root side is gone
        answer: object = json.loads(line)
        return answer if isinstance(answer, dict) else {"error": "odd answer", "code": 500}


def _answer_until_done(line: socket.socket, desk: Desk, st: HotspotState) -> None:
    waiting = b""
    checked = time.monotonic()
    while True:
        ready, _, _ = select.select([line, sys.stdin], [], [], CHECK_SECONDS)
        if sys.stdin in ready and not os.read(sys.stdin.fileno(), 1024):
            return  # the watcher is gone
        if line in ready:
            received = line.recv(_MAX_LINE)
            waiting += received
            if not received or len(waiting) > _MAX_LINE:
                raise SetupError("The part that talks to phones ended.")
            *whole, waiting = waiting.split(b"\n")
            for each in whole:
                line.sendall(json.dumps(desk.answer(_asked(each))).encode() + b"\n")
        if time.monotonic() - checked >= CHECK_SECONDS:
            checked = time.monotonic()
            now = hotspot.current()
            if now is None or now.started_at != st.started_at or not load().on:
                return


def _asked(line: bytes) -> Dict[str, object]:
    try:
        asked: object = json.loads(line)
    except (ValueError, RecursionError):
        return {}
    return asked if isinstance(asked, dict) else {}


# ── the watcher's part ────────────────────────────────────────────────────────


class Process(Protocol):
    def poll(self) -> Optional[int]:
        """Its exit code, once it has ended."""

    def stop(self) -> None:
        """End it, and wait for that."""


class Child:
    """``twinfi phone serve``. It ends when this process does: its stdin closes."""

    def __init__(self, binary: str) -> None:
        self._process = shell.spawn([binary, "phone", "serve"])

    def poll(self) -> Optional[int]:
        return self._process.poll()

    def stop(self) -> None:
        if self._process.stdin is not None:
            self._process.stdin.close()
        try:
            self._process.wait(CHECK_SECONDS)
        except subprocess.TimeoutExpired:
            self._process.terminate()
            self._process.wait()


class Keeper:
    """Keeps the page running for as long as it is wanted and the hotspot runs."""

    def __init__(self, start: Callable[[], Process], clock: Callable[[], float] = time.monotonic) -> None:
        self._start = start
        self._clock = clock
        self._running: Optional[Tuple[Process, str]] = None  # and the started_at of the hotspot it is for
        self._delay = RETRY_MIN
        self._not_before = float("-inf")
        self._since = 0.0

    def follow(self, started_at: str) -> None:
        now = self._clock()
        if self._running is not None:
            process, hotspot_of = self._running
            if process.poll() is not None:
                self._running = None
                if now - self._since > RETRY_MAX:
                    self._delay = RETRY_MIN  # it was well for a while
                self._not_before = now + self._delay
                self._delay = min(self._delay * 2, RETRY_MAX)
            elif hotspot_of != started_at or not load().on:
                self.stop()
        if self._running is None and load().on and now >= self._not_before:
            self._running = (self._start(), started_at)
            self._since = now

    def stop(self) -> None:
        if self._running is not None:
            self._running[0].stop()
            self._running = None
        self._delay, self._not_before = RETRY_MIN, float("-inf")


__all__ = ["Child", "Desk", "Keeper", "Settings", "address", "info", "load", "problem", "save", "serve", "set_password"]
