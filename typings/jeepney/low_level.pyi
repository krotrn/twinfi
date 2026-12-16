from enum import IntEnum
from typing import Dict, Optional, Tuple

class HeaderFields(IntEnum):
    path = 1
    interface = 2
    member = 3
    error_name = 4
    reply_serial = 5
    destination = 6
    sender = 7
    signature = 8
    unix_fds = 9

class Header:
    fields: Dict[HeaderFields, object]

class Message:
    header: Header
    body: Tuple[object, ...]
    def serialise(self, serial: Optional[int] = None) -> bytes: ...
