from typing import Optional

from ..low_level import Message

class DBusConnection:
    def send_and_get_reply(self, message: Message, *, timeout: Optional[float] = None) -> Message: ...
    def close(self) -> None: ...

def open_dbus_connection(
    bus: str = "SESSION", enable_fds: bool = False, auth_timeout: float = 1.0
) -> DBusConnection: ...
