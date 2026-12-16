from .low_level import Message

class DBus:
    def NameHasOwner(self, name: str) -> Message: ...

message_bus: DBus
