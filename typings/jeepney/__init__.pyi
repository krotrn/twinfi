from typing import Optional, Tuple

from .low_level import Message as Message

class DBusAddress:
    def __init__(self, object_path: str, bus_name: Optional[str] = None, interface: Optional[str] = None) -> None: ...

def new_method_call(
    remote_obj: DBusAddress, method: str, signature: Optional[str] = None, body: Tuple[object, ...] = ()
) -> Message: ...
def new_method_return(
    parent_msg: Message, signature: Optional[str] = None, body: Tuple[object, ...] = ()
) -> Message: ...
def new_error(
    parent_msg: Message, error_name: str, signature: Optional[str] = None, body: Tuple[object, ...] = ()
) -> Message: ...
