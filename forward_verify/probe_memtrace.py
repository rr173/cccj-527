#!/usr/bin/env python3
"""Run one 64MiB upload against the tracemalloc-instrumented forwarder."""
from __future__ import annotations
import json, os, signal, subprocess, sys, time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from dicom_factory import ImageSpec, make_dataset
from dicom_client import connect_scu, free_port, launch_python, stop_process, wait_port

H = Path(__file__).resolve().parent
RUN = H / "runs" / f"memtrace-{os.getpid()}-{int(time.time())}"
RUN.mkdir(parents=True, exist_ok=True)
out_csv = RUN / "trace.csv"
top_txt = RUN / "top.txt"

arch_port = free_port(); fwd_port = free_port()
spec = ImageSpec(sop_instance="1.2.826.0.1.3680043.8.498.92001",
                 rows=2048, columns=2048, frames=8, kind=0)
manifest = RUN / "m.json"
manifest.write_text(json.dumps({spec.sop_instance: {
    "rows": 2048, "columns": 2048, "frames": 8, "kind": 0}}))
receipts = RUN / "r.jsonl"
arch = launch_python([str(H / "archive_server.py")],
                     ["--port", str(arch_port), "--mode", "verify",
                      "--manifest", str(manifest), "--receipts", str(receipts)],
                     str(RUN / "arch.log"))
wait_port("127.0.0.1", arch_port, process=arch)

env = dict(os.environ)
env["PYTHONPATH"] = "/workspace"
env["PYTHONUNBUFFERED"] = "1"
env["MEM_TRACE_OUT"] = str(out_csv)
env["MEM_TRACE_TOP"] = str(top_txt)
fwd_log = open(RUN / "fwd.log", "ab", buffering=0)
fwd = subprocess.Popen(
    [sys.executable, str(H / "mem_trace_launcher.py"),
     "--listen-host", "127.0.0.1", "--listen-port", str(fwd_port),
     "--ae-title", "FWD_SCP", "--target-host", "127.0.0.1",
     "--target-port", str(arch_port), "--target-ae", "ARCHIVE",
     "--dimse-timeout", "300", "--target-dimse-timeout", "300"],
    stdout=fwd_log, stderr=subprocess.STDOUT, env=env, start_new_session=True)
wait_port("127.0.0.1", fwd_port, process=fwd)
time.sleep(2)

ds = make_dataset(spec, big_endian=True, rich=False)
_ae, assoc = connect_scu("127.0.0.1", fwd_port, calling_ae="ACQ-MEM", dimse_timeout=300)
time.sleep(0.5)
t0 = time.monotonic()
rsp = assoc.send_c_store(ds, msg_id=1)
print(f"status={getattr(rsp, 'Status', None)} duration={time.monotonic()-t0:.2f}", flush=True)
time.sleep(2)
os.kill(fwd.pid, signal.SIGUSR1)
time.sleep(2)
try:
    assoc.release()
except Exception:
    pass
stop_process(fwd)
stop_process(arch)
print("RUN DIR:", RUN)
if out_csv.exists():
    lines = out_csv.read_text().splitlines()
    peaks = [int(l.split("peak=")[1]) for l in lines]
    print("tracemalloc max peak bytes:", max(peaks), f"({max(peaks)/1048576:.2f} MiB)")
    print("last samples:", lines[-3:])
if top_txt.exists():
    print(top_txt.read_text()[:6000])
