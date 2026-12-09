#!/usr/bin/env python3
"""Two concurrent 64 MiB uploads through forwardscp + RSS gate.

Mirrors the task's resource requirement:

* two acquisition connections negotiate with the gateway first;
* the RSS baseline is taken after both negotiations complete and before any
  image bytes are sent;
* both 64 MiB pixel uploads are released simultaneously and must overlap;
* the peak RSS increment of the forwarder process (and any children) from
  that baseline until both responses arrive must stay <= 32 MiB;
* the verifying archive must confirm every pixel sample of both images.

The acquisition driver and archive run as separate processes/threads and
their RSS is deliberately excluded from the gate.
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from pathlib import Path

import psutil

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from dicom_factory import ImageSpec, make_dataset, pixel_pattern  # noqa: E402
from dicom_client import connect_scu, free_port, launch_python, stop_process, wait_port  # noqa: E402

HARNESS_DIR = Path(__file__).resolve().parent
RUN_DIR = HARNESS_DIR / "runs" / f"rss-{os.getpid()}-{int(time.time())}"
RUN_DIR.mkdir(parents=True, exist_ok=True)

LIMIT_BYTES = 32 * 1024 * 1024
SAMPLE_INTERVAL = 0.01


def rss_tree_bytes(proc: psutil.Process) -> int:
    total = 0
    try:
        total += proc.memory_info().rss
        for child in proc.children(recursive=True):
            try:
                total += child.memory_info().rss
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        pass
    return total


def vmrss_bytes(pid: int) -> int:
    try:
        for line in Path(f"/proc/{pid}/status").read_text().splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) * 1024
    except OSError:
        pass
    return 0


def wait_receipt(receipts: Path, instance: str, timeout: float = 300.0) -> dict | None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if receipts.exists():
            for line in receipts.read_text().splitlines():
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if rec.get("instance") == instance:
                    return rec
        time.sleep(0.25)
    return None


def client_worker(spec: ImageSpec, ready: threading.Event, start: threading.Event,
                 result: dict, tag: str) -> None:
    try:
        # Build the 64 MiB BE dataset in this (acquisition-side) thread.
        ds = make_dataset(spec, big_endian=True, rich=False)
        ae, assoc = connect_scu(
            "127.0.0.1", FWD_PORT, called_ae="FWD_SCP",
            calling_ae=f"ACQ-RSS-{tag}", dimse_timeout=300,
        )
        ready.set()
        start.wait(timeout=120)
        t0 = time.monotonic()
        rsp = assoc.send_c_store(ds, msg_id=1)
        t1 = time.monotonic()
        status = int(rsp.Status) if rsp is not None and "Status" in rsp else None
        result.update(status=status, t0=t0, t1=t1,
                      duration=t1 - t0, instance=spec.sop_instance)
        try:
            assoc.release()
        except Exception:  # noqa: BLE001
            pass
        # Drop the large dataset reference promptly.
        del ds
    except Exception as exc:  # noqa: BLE001
        result["error"] = repr(exc)
        ready.set()


# Global-ish ports set in main; workers read them.
FWD_PORT = 0


def main() -> int:
    global FWD_PORT
    arch_port = free_port()
    FWD_PORT = free_port()

    spec_a = ImageSpec(sop_instance="1.2.826.0.1.3680043.8.498.930001",
                       rows=2048, columns=2048, frames=8, kind=0)  # 64 MiB
    spec_b = ImageSpec(sop_instance="1.2.826.0.1.3680043.8.498.930002",
                       rows=1024, columns=1024, frames=32, kind=1)  # 64 MiB
    manifest = {
        spec_a.sop_instance: {"rows": spec_a.rows, "columns": spec_a.columns,
                              "frames": spec_a.frames, "kind": spec_a.kind},
        spec_b.sop_instance: {"rows": spec_b.rows, "columns": spec_b.columns,
                              "frames": spec_b.frames, "kind": spec_b.kind},
    }
    manifest_path = RUN_DIR / "manifest-rss.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    receipts = RUN_DIR / "receipts-rss.jsonl"

    print(f"[setup] archive :{arch_port}  forwarder :{FWD_PORT}", flush=True)
    arch_proc = launch_python(
        [str(HARNESS_DIR / "archive_server.py")],
        ["--port", str(arch_port), "--ae-title", "ARCHIVE", "--mode", "verify",
         "--manifest", str(manifest_path), "--receipts", str(receipts)],
        str(RUN_DIR / "archive-rss.log"),
    )
    wait_port("127.0.0.1", arch_port, timeout=40, process=arch_proc)

    fwd_log_path = RUN_DIR / "forwarder-rss.log"
    fwd_proc = launch_python(
        ["-m", "pynetdicom.apps.forwardscp"],
        ["--listen-host", "127.0.0.1", "--listen-port", str(FWD_PORT),
         "--ae-title", "FWD_SCP",
         "--target-host", "127.0.0.1", "--target-port", str(arch_port),
         "--target-ae", "ARCHIVE", "--scu-ae", "FWD_SCU",
         "--dimse-timeout", "300", "--target-dimse-timeout", "300",
         "--max-pdu", "16382", "--target-max-pdu", "16382"],
        str(fwd_log_path), cwd="/workspace",
    )
    wait_port("127.0.0.1", FWD_PORT, timeout=40, process=fwd_proc)
    time.sleep(1.0)

    fwd_ps = psutil.Process(fwd_proc.pid)
    print(f"[measure] forwarder pid={fwd_proc.pid}  baseline RSS="
          f"{rss_tree_bytes(fwd_ps) / 1024 / 1024:.2f} MiB", flush=True)

    # ---- Start both acquisition threads and wait for negotiation ----------
    ready_a = threading.Event()
    ready_b = threading.Event()
    start_evt = threading.Event()
    res_a: dict = {}
    res_b: dict = {}
    th_a = threading.Thread(target=client_worker,
                            args=(spec_a, ready_a, start_evt, res_a, "A"),
                            name="acq-rss-A")
    th_b = threading.Thread(target=client_worker,
                            args=(spec_b, ready_b, start_evt, res_b, "B"),
                            name="acq-rss-B")
    th_a.start()
    th_b.start()
    if not ready_a.wait(timeout=120) or not ready_b.wait(timeout=120):
        print("[FAIL] clients did not both finish negotiation in time", flush=True)
        stop_process(fwd_proc)
        stop_process(arch_proc)
        return 1

    # Both connections are negotiated and idle; images are built.  Settle,
    # then sample a baseline window before releasing the uploads.
    time.sleep(0.8)
    samples: list[tuple[float, int, int]] = []  # t, rss_tree, vmrss
    sampler_stop = threading.Event()

    def sampler() -> None:
        t0 = time.monotonic()
        while not sampler_stop.is_set():
            samples.append((time.monotonic() - t0,
                            rss_tree_bytes(fwd_ps),
                            vmrss_bytes(fwd_proc.pid)))
            time.sleep(SAMPLE_INTERVAL)

    samp_thread = threading.Thread(target=sampler, name="rss-sampler")
    samp_thread.start()
    time.sleep(1.0)  # baseline window (no image bytes sent)
    baseline_samples = [s[1] for s in samples]
    baseline_rss = sorted(baseline_samples)[len(baseline_samples) // 2]
    baseline_min = min(baseline_samples)
    rss_at_release = samples[-1][1]
    release_t = time.monotonic()
    start_evt.set()  # release both uploads simultaneously
    print(f"[measure] baseline median RSS={baseline_rss / 1048576:.2f} MiB "
          f"min={baseline_min / 1048576:.2f} MiB; releasing both uploads",
          flush=True)

    th_a.join(timeout=420)
    th_b.join(timeout=420)
    time.sleep(0.8)  # let the final response/RSS settle
    sampler_stop.set()
    samp_thread.join(timeout=5)

    peak_rss = max(s[1] for s in samples)
    peak_vmrss = max(s[2] for s in samples)
    delta_median = peak_rss - baseline_rss
    delta_t0 = peak_rss - rss_at_release
    delta_min = peak_rss - baseline_min

    print("\n================ RSS / CONCURRENCY RESULT ================", flush=True)
    print(f"image A: status={res_a.get('status')} duration={res_a.get('duration', 0):.2f}s "
          f"error={res_a.get('error')}", flush=True)
    print(f"image B: status={res_b.get('status')} duration={res_b.get('duration', 0):.2f}s "
          f"error={res_b.get('error')}", flush=True)
    if res_a.get("t0") and res_b.get("t0"):
        overlap = max(0.0, min(res_a["t1"], res_b["t1"]) - max(res_a["t0"], res_b["t0"]))
        print(f"transfer interval overlap: {overlap:.3f} s", flush=True)
    print(f"RSS baseline median : {baseline_rss / 1048576:8.2f} MiB", flush=True)
    print(f"RSS at release      : {rss_at_release / 1048576:8.2f} MiB", flush=True)
    print(f"RSS peak (tree)     : {peak_rss / 1048576:8.2f} MiB", flush=True)
    print(f"VmRSS peak          : {peak_vmrss / 1048576:8.2f} MiB", flush=True)
    print(f"peak delta vs median: {delta_median / 1048576:8.2f} MiB "
          f"(limit 32 MiB)", flush=True)
    print(f"peak delta vs t0    : {delta_t0 / 1048576:8.2f} MiB", flush=True)
    print(f"peak delta vs min   : {delta_min / 1048576:8.2f} MiB", flush=True)
    print(f"sample count        : {len(samples)}", flush=True)

    # ---- Archive verification receipts -----------------------------------
    rec_a = wait_receipt(receipts, spec_a.sop_instance)
    rec_b = wait_receipt(receipts, spec_b.sop_instance)
    arch_ok = bool(rec_a and rec_a.get("ok") and rec_b and rec_b.get("ok"))
    print(f"archive receipts: A ok={bool(rec_a and rec_a.get('ok'))} "
          f"sha={ (rec_a or {}).get('pixel_sha256', '?')[:16] }... "
          f"B ok={bool(rec_b and rec_b.get('ok'))} "
          f"sha={ (rec_b or {}).get('pixel_sha256', '?')[:16] }...", flush=True)
    if rec_a:
        print(f"  A checks: {json.dumps(rec_a.get('checks', {}))}", flush=True)
    if rec_b:
        print(f"  B checks: {json.dumps(rec_b.get('checks', {}))}", flush=True)

    statuses_ok = res_a.get("status") == 0 and res_b.get("status") == 0
    overlap_ok = bool(res_a.get("t0") and res_b.get("t0")
                      and max(res_a["t0"], res_b["t0"]) < min(res_a["t1"], res_b["t1"]))
    rss_ok = delta_median <= LIMIT_BYTES and delta_t0 <= LIMIT_BYTES

    gate = {
        "statuses_ok": statuses_ok,
        "overlap_ok": overlap_ok,
        "archive_verified": arch_ok,
        "rss_delta_median_bytes": delta_median,
        "rss_delta_t0_bytes": delta_t0,
        "rss_delta_min_bytes": delta_min,
        "rss_peak_bytes": peak_rss,
        "rss_baseline_median_bytes": baseline_rss,
        "rss_gate_32MiB": rss_ok,
        "overlap_seconds": (max(0.0, min(res_a.get("t1", 0), res_b.get("t1", 0))
                                - max(res_a.get("t0", 0), res_b.get("t0", 0)))
                            if res_a.get("t0") and res_b.get("t0") else 0.0),
        "result_a": {k: v for k, v in res_a.items() if k != "t0" and k != "t1"},
        "result_b": {k: v for k, v in res_b.items() if k != "t0" and k != "t1"},
        "run_dir": str(RUN_DIR),
    }
    (RUN_DIR / "rss-result.json").write_text(json.dumps(gate, indent=1),
                                             encoding="utf-8")

    print("\n================ GATE ================", flush=True)
    print(f"both acquisitions success : {'PASS' if statuses_ok else 'FAIL'}", flush=True)
    print(f"in-flight overlap         : {'PASS' if overlap_ok else 'FAIL'} "
          f"({gate['overlap_seconds']:.3f}s)", flush=True)
    print(f"archive full verification : {'PASS' if arch_ok else 'FAIL'}", flush=True)
    print(f"RSS increment <= 32 MiB   : {'PASS' if rss_ok else 'FAIL'} "
          f"(delta median {delta_median / 1048576:.2f} MiB, "
          f"delta t0 {delta_t0 / 1048576:.2f} MiB)", flush=True)

    stop_process(fwd_proc)
    stop_process(arch_proc)

    return 0 if (statuses_ok and overlap_ok and arch_ok and rss_ok) else 1


if __name__ == "__main__":
    raise SystemExit(main())
