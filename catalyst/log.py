from __future__ import annotations

import sys
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import IO

_LEVELS = {"DEBUG": 10, "INFO": 20, "WARN": 30, "ERR": 40, "TRADE": 25}


class Logger:
    """Thread-safe logger that writes to stdout and an append-only file.
    No external deps; minimal surface area on purpose.

    Size-based rotation (2026-07-19): catalyst.log had grown to 17MB
    unbounded. Because every write opens/closes the file, rotating is a
    plain rename — no handle juggling. Keeps `backups` generations
    (.1 = newest)."""

    def __init__(self, path: Path, level: str = "INFO",
                 max_bytes: int = 20_000_000, backups: int = 2) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.min_level = _LEVELS.get(level.upper(), 20)
        self.max_bytes = max_bytes
        self.backups = backups
        self._lock = threading.Lock()

    def _rotate_if_needed(self) -> None:
        try:
            if self.max_bytes <= 0 or not self.path.exists():
                return
            if self.path.stat().st_size < self.max_bytes:
                return
            # Shift generations: log.1 -> log.2, then log -> log.1
            for i in range(self.backups, 0, -1):
                src = self.path if i == 1 else self.path.with_name(f"{self.path.name}.{i-1}")
                dst = self.path.with_name(f"{self.path.name}.{i}")
                if src.exists():
                    src.replace(dst)
        except Exception:
            pass  # rotation must never break logging

    def _write(self, level: str, msg: str, *, stream: IO[str] = sys.stdout) -> None:
        if _LEVELS.get(level, 20) < self.min_level:
            return
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        line = f"[{ts}] [{level}] {msg}"
        with self._lock:
            print(line, file=stream, flush=True)
            try:
                self._rotate_if_needed()
                with self.path.open("a", encoding="utf-8") as f:
                    f.write(line + "\n")
            except Exception:
                pass

    def debug(self, msg: str) -> None: self._write("DEBUG", msg)
    def info(self, msg: str) -> None: self._write("INFO", msg)
    def warn(self, msg: str) -> None: self._write("WARN", msg, stream=sys.stderr)
    def err(self, msg: str) -> None: self._write("ERR", msg, stream=sys.stderr)
    def trade(self, msg: str) -> None: self._write("TRADE", msg)
