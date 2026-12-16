"""All-or-nothing setup: each completed step registers how to undo itself.

    with Transaction() as tx:
        create_iface(); tx.on_rollback("delete iface", lambda: delete_iface())
        start_daemon(); tx.on_rollback("stop daemon", stop_daemon)
        tx.commit()

If anything raises before ``commit()``, the registered undo steps run in
reverse order. A failing undo step is reported and doesn't stop the others.
"""

from __future__ import annotations

import logging
from types import TracebackType
from typing import Callable, List, Optional, Tuple, Type

from ..core import output

logger = logging.getLogger(__name__)


class Transaction:
    def __init__(self) -> None:
        self._undo: List[Tuple[str, Callable[[], object]]] = []
        self._committed = False

    def on_rollback(self, description: str, action: Callable[[], object]) -> None:
        self._undo.append((description, action))

    def commit(self) -> None:
        self._committed = True
        self._undo.clear()

    def rollback(self) -> None:
        while self._undo:
            description, action = self._undo.pop()
            output.dbg("Rolling back", step=description)
            try:
                action()
            except Exception as exc:  # noqa: BLE001 - keep undoing the rest
                logger.warning("Cleanup step '%s' failed: %s", description, exc)

    def __enter__(self) -> Transaction:
        return self

    def __exit__(
        self, exc_type: Optional[Type[BaseException]], exc: Optional[BaseException], _tb: Optional[TracebackType]
    ) -> None:
        if exc_type is not None or not self._committed:
            self.rollback()
