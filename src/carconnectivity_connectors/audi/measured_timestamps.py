"""Keep ``last_updated`` equal to the car's capture time when a value is re-delivered.

``GenericAttribute._set_value`` (carconnectivity <= 0.11.11) documents that it sets
``last_updated`` to the measured time, but when the same measured time arrives again
(every poll re-delivers unchanged data) it falls into the ``else`` branch and stores
*now* instead. The next measurement the car captured before that poll, but which only
reached the backend after it, then looks older than ``last_updated`` and is dropped as a
"value from the past". This bites right after a wake or remote command: the car
captures at 22:49:57, a poll at 22:50:00 still sees the old data and moves
``last_updated`` to 22:50:00, and the fresh data is discarded at the next poll.

The wrapper restores the measured time in exactly that case and changes nothing else:
flags, ``last_updated_local`` and value handling stay as the library does them.

It also ignores an Enum *class* passed as a value. ``Doors.Door`` (carconnectivity
<= 0.11.11) creates ``lock_state``/``open_state`` with ``value=Doors.LockState``
instead of ``value_type=``, which stored the class as the value with
``last_updated = now``: after every restart each door published ``<enum 'LockState'>``
(openHAB contacts went NULL) and the car's real state was dropped as "from the past"
until the car uploaded something newer than the restart.
"""

from __future__ import annotations

import functools
from enum import Enum
from typing import TYPE_CHECKING

from carconnectivity.attributes import GenericAttribute

if TYPE_CHECKING:
    from datetime import datetime
    from typing import Any, Optional

_PATCH_MARKER = "_audi_keeps_measured_timestamp"


def install() -> None:
    """Patch ``GenericAttribute._set_value`` once per process (idempotent)."""
    original = GenericAttribute._set_value  # pylint: disable=protected-access
    if getattr(original, _PATCH_MARKER, False):
        return

    @functools.wraps(original)
    def _set_value(
        self: GenericAttribute,
        value: Any,
        measured: Optional[datetime] = None,
        unit: Any = None,
        source: Optional[Any] = None,
    ) -> None:
        if isinstance(value, type) and issubclass(value, Enum):
            return  # an Enum class is a type declaration, not a value
        with self.value_lock:  # re-entrant; held across the original call
            redelivered = measured is not None and self.last_updated == measured
            original(self, value, measured=measured, unit=unit, source=source)
            if redelivered:
                self.last_updated = measured

    setattr(_set_value, _PATCH_MARKER, True)
    GenericAttribute._set_value = _set_value  # pylint: disable=protected-access
