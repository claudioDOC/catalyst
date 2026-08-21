from __future__ import annotations

import threading
import time
import traceback
from dataclasses import dataclass, field

from ..db import DB
from ..log import Logger
from .base import SignalSource


@dataclass
class SourceStats:
    name: str
    polls: int = 0
    items_seen: int = 0
    new_items: int = 0  # items that passed dedup and got inserted
    errors: int = 0
    last_ok_ts: float = 0.0
    last_err_msg: str = ""


class Aggregator:
    """Runs N signal sources, each on its own polling thread. All sources write
    into the same `events` table; DB UNIQUE constraint handles dedup.

    Threading model: one daemon thread per source. They wake on their own
    poll_interval_s, do one fetch, insert any new events, sleep again.
    The aggregator's `stop()` signals all threads to exit at next wake.
    """

    def __init__(self, db: DB, log: Logger, sources: list[SignalSource]) -> None:
        self.db = db
        self.log = log
        self.sources = sources
        self.stats: dict[str, SourceStats] = {s.name: SourceStats(name=s.name) for s in sources}
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []

    # ---------- lifecycle ----------

    def start(self) -> None:
        if self._threads:
            return  # already running
        names = ", ".join(s.name for s in self.sources)
        self.log.info(f"[AGG] starting {len(self.sources)} sources: {names}")
        for src in self.sources:
            t = threading.Thread(target=self._run_source, args=(src,), daemon=True,
                                  name=f"agg-{src.name}")
            t.start()
            self._threads.append(t)

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        for t in self._threads:
            t.join(timeout=timeout)
        self._threads = []

    # ---------- per-source loop ----------

    def _run_source(self, src: SignalSource) -> None:
        st = self.stats[src.name]
        # Initial small jitter so sources don't all fire at once on boot
        self._stop.wait(0.5)
        while not self._stop.is_set():
            t0 = time.time()
            try:
                items = src.fetch()
                st.polls += 1
                st.items_seen += len(items)
                inserted = 0
                for ev in items:
                    new_id = self.db.insert_event(
                        source=ev.source,
                        source_id=ev.source_id,
                        title=ev.title,
                        body=ev.body,
                        url=ev.url,
                        raw=ev.raw,
                    )
                    if new_id is not None:
                        inserted += 1
                st.new_items += inserted
                st.last_ok_ts = time.time()
                if inserted > 0:
                    # Log new items at INFO so they're visible during shadow runs.
                    # Existing items skip silently via DB UNIQUE.
                    self.log.info(f"[AGG] {src.name}: +{inserted} new (of {len(items)} seen)")
            except Exception as exc:
                st.errors += 1
                st.last_err_msg = str(exc)[:200]
                self.log.warn(f"[AGG] {src.name} error: {exc}")
                # Don't spam tracebacks for ordinary network errors
                if st.errors % 20 == 0:
                    self.log.debug(traceback.format_exc())
            # Sleep the remainder of the poll interval
            elapsed = time.time() - t0
            sleep_s = max(1.0, src.poll_interval_s - elapsed)
            self._stop.wait(sleep_s)

    # ---------- introspection ----------

    def stats_summary(self) -> str:
        parts = []
        for name, st in self.stats.items():
            err_tag = f" err={st.errors}" if st.errors else ""
            parts.append(f"{name}: polls={st.polls} new={st.new_items}{err_tag}")
        return " | ".join(parts)
