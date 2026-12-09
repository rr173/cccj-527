#!/usr/bin/env python3
"""Trace-memory launcher wrapper around the forwardscp CLI (test only)."""
import os
import sys
import threading
import time
import tracemalloc

tracemalloc.start(12)
OUT = os.environ.get("MEM_TRACE_OUT", "/tmp/memtrace.csv")
TOP = os.environ.get("MEM_TRACE_TOP", "/tmp/memtrace-top.txt")
stop = threading.Event()
dumped = threading.Event()


def write_snapshot(tag: str) -> None:
    snap = tracemalloc.take_snapshot()
    cur, pk = tracemalloc.get_traced_memory()
    with open(TOP, "w", encoding="utf-8") as f:
        f.write(f"[{tag}] cur={cur} peak={pk}\n")
        for stat in snap.statistics("lineno")[:50]:
            f.write(repr(stat) + "\n")
        f.write("\n--- by traceback (top 12) ---\n")
        for stat in snap.statistics("traceback")[:12]:
            f.write(str(stat) + "\n\n")


def monitor() -> None:
    peak = 0
    with open(OUT, "a", encoding="utf-8") as f:
        while not stop.is_set():
            cur, pk = tracemalloc.get_traced_memory()
            peak = max(peak, pk)
            f.write(f"{time.monotonic():.3f} cur={cur} peak={pk}\n")
            f.flush()
            if cur > 40 * 1024 * 1024 and not dumped.is_set():
                dumped.set()
                try:
                    write_snapshot(f"threshold cur={cur}")
                except Exception as exc:  # noqa: BLE001
                    with open(TOP, "a", encoding="utf-8") as tf:
                        tf.write(f"snapshot failed: {exc!r}\n")
            time.sleep(0.05)


threading.Thread(target=monitor, daemon=True).start()

from pynetdicom.apps.forwardscp.cli import main  # noqa: E402

sys.argv = ["forwardscp"] + sys.argv[1:]
rc = main()
stop.set()
try:
    write_snapshot("final")
except Exception:  # noqa: BLE001
    pass
sys.exit(rc)
