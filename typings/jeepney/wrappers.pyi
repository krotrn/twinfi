from typing import Optional, Tuple

from .low_level import Message

class DBusErrorResponse(Exception):
    name: Optional[str]
    data: Tuple[object, ...]

def unwrap_msg(msg: Message) -> Tuple[object, ...]: ...
