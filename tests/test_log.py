"""Logger rotation tests — no network.

Run: .venv/bin/python -m tests.test_log
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from catalyst.log import Logger


def test_rotates_at_max_bytes_and_keeps_backups():
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        log_path = td / "t.log"
        lg = Logger(log_path, max_bytes=2_000, backups=2)
        for i in range(200):
            lg.info(f"line {i} " + "x" * 40)
        assert log_path.exists() and log_path.stat().st_size < 4_000
        assert (td / "t.log.1").exists(), "first backup generation missing"
        assert (td / "t.log.2").exists(), "second backup generation missing"
        assert not (td / "t.log.3").exists(), "must keep only `backups` generations"
        # Newest backup ends where the current file begins — no lines lost
        # around the rotation boundary.
        last_rotated = (td / "t.log.1").read_text().splitlines()[-1]
        first_current = log_path.read_text().splitlines()[0]
        n_rot = int(last_rotated.split("line ")[1].split(" ")[0])
        n_cur = int(first_current.split("line ")[1].split(" ")[0])
        assert n_cur == n_rot + 1, f"gap around rotation: {n_rot} -> {n_cur}"
        print("OK: rotates at max_bytes, keeps 2 generations, loses no lines")


def test_rotation_disabled_with_zero_max():
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        lg = Logger(td / "t.log", max_bytes=0)
        for i in range(50):
            lg.info("y" * 100)
        assert not (td / "t.log.1").exists()
        print("OK: max_bytes=0 disables rotation")


if __name__ == "__main__":
    test_rotates_at_max_bytes_and_keeps_backups()
    test_rotation_disabled_with_zero_max()
    print("\nALL LOG TESTS PASSED")
