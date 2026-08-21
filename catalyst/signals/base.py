from __future__ import annotations

import abc
from dataclasses import dataclass, field
from typing import Any


@dataclass
class RawEvent:
    """Single observed item from a signal source. The (source, source_id) pair must
    uniquely identify the item across all polls — used for dedup at the DB layer."""
    source: str
    source_id: str
    title: str = ""
    body: str = ""
    url: str = ""
    raw: dict[str, Any] = field(default_factory=dict)


class SignalSource(abc.ABC):
    """Base for any source that produces RawEvents. Sources are polled by the
    Aggregator on independent schedules. Each source MUST:
      - Be tolerant of network/parse failures (return empty list, never raise)
      - Have stable source_id values across polls (URLs or numeric IDs work)
      - Have a sensible poll_interval_s (don't hammer endpoints we don't control)
    """

    name: str = "abstract"
    poll_interval_s: float = 30.0

    @abc.abstractmethod
    def fetch(self) -> list[RawEvent]:
        """Return current batch of items. Aggregator handles dedup; sources can
        return everything they see — duplicates are dropped at the DB UNIQUE
        constraint level."""
        ...
