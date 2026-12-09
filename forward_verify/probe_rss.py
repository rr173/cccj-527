#!/usr/bin/env python3
"""Phase-resolved RSS probe for a single 64 MiB forwarder upload."""
from __future__ import annotations
import json, os, sys, threading, time
from pathlib import Path
import psutil

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from dicom_factory import ImageSpec, make_dataset
from dicom_client import connect_scu, free_port, launch_python, stop_process, wait_port

HARNESS = Path(__file__).resolve().parent
RUN = HARNESS / "runs" / f"probe-{os.getpid()}-{int(time.time())}"
RUN.mkdir(parents=True, exist_ok=True)


def status_fields(pid):
    d = {}
    for line in Path(f"/proc/{pid}/status").read_text().splitlines():
        if line.startswith(("VmRSS:", "RssAnon:", "RssFile:", "RssShmem:", "Threads:")):
            k, v = line.split(":")
            d[k] = int(v.split()[0])  # kB (Threads is count)
    return d


def smaps_top(pid, n=12):
    rows = []
    cur = None
    try:
        for line in Path(f"/proc/{pid}/smaps").read_text().splitlines():
            if len(line) > 0 and line[0] in "0123456789abcdef" and "-" in line[:20]:
                cur = line
            elif line.startswith("Rss:") and cur:
                kb = int(line.split()[1])
                rows.append((kb, cur))
                cur = None
    except OSError:
        pass
    return sorted(rows, reverse=True)[:n]


def main():
    arch_port = free_port(); fwd_port = free_port()
    spec = ImageSpec(sop_instance="1.2.826.0.1.3680043.8.498.probe.a",
                     rows=2048, columns=2048, frames=8, kind=0)
    manifest = RUN / "m.json"
    manifest.write_text(json.dumps({spec.sop_instance: {
        "rows": 2048, "columns": 2048, "frames": 8, "kind": 0}}))
    receipts = RUN / "r.jsonl"
    arch = launch_python([str(HARNESS / "archive_server.py")],
                         ["--port", str(arch_port), "--mode", "verify",
                          "--manifest", str(manifest), "--receipts", str(receipts)],
                         str(RUN / "arch.log"))
    wait_port("127.0.0.1", arch_port, process=arch)
    fwd = launch_python(["-m", "pynetdicom.apps.forwardscp"],
                        ["--listen-host", "127.0.0.1", "--listen-port", str(fwd_port),
                         "--ae-title", "FWD_SCP", "--target-host", "127.0.0.1",
                         "--target-port", str(arch_port), "--target-ae", "ARCHIVE",
                         "--dimse-timeout", "300", "--target-dimse-timeout", "300"],
                        str(RUN / "fwd.log"), cwd="/workspace")
    wait_port("127.0.0.1", fwd_port, process=fwd)
    time.sleep(1.5)
    p = psutil.Process(fwd.pid)
    base = status_fields(fwd.pid)
    print("BASE status:", base, flush=True)
    print("BASE smaps top:", [(k, m[:60]) for k, m in smaps_top(fwd.pid)], flush=True)

    ds = make_dataset(spec, big_endian=True, rich=False)
    _ae, assoc = connect_scu("127.0.0.1", fwd_port, calling_ae="ACQ-PROBE",
                             dimse_timeout=300)
    print("client negotiated", flush=True)
    time.sleep(0.5)
    neg = status_fields(fwd.pid)
    print("AFTER NEG status:", neg, flush=True)

    stop = threading.Event()
    samples = []
    def samp():
        t0 = time.monotonic()
        while not stop.is_set():
            try:
                sf = status_fields(fwd.pid)
                samples.append((time.monotonic() - t0, sf))
            except Exception:
                pass
            time.sleep(0.02)
    th = threading.Thread(target=samp); th.start()
    t0 = time.monotonic()
    rsp = assoc.send_c_store(ds, msg_id=1)
    t1 = time.monotonic()
    print(f"send_c_store returned in {t1-t0:.2f}s status="
          f"{getattr(rsp, 'Status', None)}", flush=True)
    time.sleep(1.0)
    stop.set(); th.join()
    peak = {}
    for _, sf in samples:
        for k, v in sf.items():
            peak[k] = max(peak.get(k, 0), v)
    print("PEAK status (kB):", peak, flush=True)
    print("DELTA kB vs after-neg:", {k: peak.get(k, 0) - neg.get(k, 0)
                                      for k in peak}, flush=True)
    print("PEAK smaps top:", [(k, m[:70]) for k, m in smaps_top(fwd.pid)], flush=True)
    assoc.release()
    time.sleep(1.0)
    after = status_fields(fwd.pid)
    print("AFTER DONE status:", after, flush=True)
    print("AFTER smaps top:", [(k, m[:70]) for k, m in smaps_top(fwd.pid)], flush=True)
    stop_process(fwd); stop_process(arch)


if __name__ == "__main__":
    main()
