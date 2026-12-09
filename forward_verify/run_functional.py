#!/usr/bin/env python3
"""End-to-end functional verification for the forwardscp gateway.

Topology (all processes local; acquisition/archive processes are test
fixtures and are not part of the memory measurement):

  acquisition clients (pynetdicom, Explicit VR Big Endian)
        -> forwardscp subprocess (the feature under test)
        -> archive_server.py subprocess (Explicit VR Little Endian only)

Covers:
  * rich multi-frame Secondary Capture image with all VR families and
    nested fixed/undefined-style sequences (pydicom encoding) round-trips
    with identical fields/order/pixels at the archive;
  * seven malformed objects on ONE connection each getting a non-success
    answer followed immediately by a legal image on the SAME connection;
  * a second concurrent connection stays served during the bad sequence;
  * the archive never receives bad objects;
  * archive rejection (failure status), archive abort before confirmation,
    and an unreachable archive all produce non-success to the acquisition.
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from dicom_factory import ImageSpec, make_dataset, make_spec  # noqa: E402
from dicom_client import (  # noqa: E402
    connect_scu, free_port, launch_python, raw_c_store, send_dataset,
    stop_process, wait_port,
)
from malformed import build_bad_cases, good_followup_specs, uid  # noqa: E402

HARNESS_DIR = Path(__file__).resolve().parent
RUN_DIR = HARNESS_DIR / "runs" / f"func-{os.getpid()}-{int(time.time())}"
RUN_DIR.mkdir(parents=True, exist_ok=True)

RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, cond: bool, detail: str = "") -> bool:
    RESULTS.append((name, bool(cond), detail))
    print(f"[{'PASS' if cond else 'FAIL'}] {name}" + (f" -- {detail}" if detail and not cond else ""),
          flush=True)
    return bool(cond)


def read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                pass
    return out


def wait_receipt(receipts: Path, instance: str, timeout: float = 90.0) -> dict | None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for rec in read_jsonl(receipts):
            if rec.get("instance") == instance:
                return rec
        time.sleep(0.2)
    return None


def wait_no_receipt(receipts: Path, uids: set[str], settle: float = 3.0) -> bool:
    time.sleep(settle)
    seen = {r.get("instance") for r in read_jsonl(receipts)}
    return not (uids & seen)


def start_archive(port: int, mode: str, receipts: Path, manifest: Path | None,
                  log: Path, ae: str = "ARCHIVE"):
    args = ["--port", str(port), "--ae-title", ae, "--mode", mode,
            "--receipts", str(receipts)]
    if manifest is not None:
        args += ["--manifest", str(manifest)]
    proc = launch_python([str(HARNESS_DIR / "archive_server.py")], args, str(log))
    wait_port("127.0.0.1", port, timeout=30, process=proc)
    return proc


def start_forwarder(port: int, target_port: int, log: Path, *,
                    ingress_ae: str = "FWD_SCP", target_ae: str = "ARCHIVE",
                    extra_args: list[str] | None = None):
    args = [
        "--listen-host", "127.0.0.1", "--listen-port", str(port),
        "--ae-title", ingress_ae,
        "--target-host", "127.0.0.1", "--target-port", str(target_port),
        "--target-ae", target_ae, "--scu-ae", "FWD_SCU",
        "-v", "--dimse-timeout", "120", "--target-dimse-timeout", "120",
    ]
    if extra_args:
        args += extra_args
    proc = launch_python(["-m", "pynetdicom.apps.forwardscp"], args, str(log),
                         cwd="/workspace")
    wait_port("127.0.0.1", port, timeout=40, process=proc)
    return proc


def client_status(assoc, ds, msg_id) -> int | None:
    rsp = send_dataset(assoc, ds, msg_id=msg_id)
    if rsp is None or "Status" not in rsp:
        return None
    return int(rsp.Status)


def main() -> int:
    processes: list = []
    try:
        # ---- Manifest for the verifying archive ---------------------------
        rich_spec = ImageSpec(
            sop_instance=uid("rich-main"), rows=8, columns=16, frames=2, kind=0
        )
        followups = good_followup_specs(8)
        conc_spec = ImageSpec(
            sop_instance=uid("concurrent-other-conn"), rows=8, columns=8,
            frames=1, kind=1,
        )
        manifest = {
            rich_spec.sop_instance: {
                "rows": rich_spec.rows, "columns": rich_spec.columns,
                "frames": rich_spec.frames, "kind": rich_spec.kind, "rich": True,
            },
            conc_spec.sop_instance: {
                "rows": conc_spec.rows, "columns": conc_spec.columns,
                "frames": conc_spec.frames, "kind": conc_spec.kind,
            },
        }
        for sp in followups:
            manifest[sp.sop_instance] = {
                "rows": sp.rows, "columns": sp.columns, "frames": sp.frames,
                "kind": sp.kind,
            }
        manifest_path = RUN_DIR / "manifest.json"
        manifest_path.write_text(json.dumps(manifest, indent=1), encoding="utf-8")
        receipts = RUN_DIR / "receipts-verify.jsonl"

        arch_port = free_port()
        fwd_port = free_port()
        print(f"[setup] verify archive :{arch_port}  forwarder :{fwd_port}", flush=True)
        arch = start_archive(arch_port, "verify", receipts, manifest_path,
                             RUN_DIR / "archive-verify.log")
        processes.append(arch)
        fwd = start_forwarder(fwd_port, arch_port, RUN_DIR / "forwarder.log")
        processes.append(fwd)
        time.sleep(0.5)

        # ---- Test A: rich image end-to-end --------------------------------
        print("\n=== Test A: rich BE image -> gateway -> LE archive ===", flush=True)
        _ae, assoc = connect_scu("127.0.0.1", fwd_port, called_ae="FWD_SCP",
                                 calling_ae="ACQ-RICH")
        rich_ds = make_dataset(rich_spec, big_endian=True, rich=True)
        st = client_status(assoc, rich_ds, 1)
        check("A1 rich image acquisition got success (0x0000)", st == 0, f"status={st}")
        assoc.release()
        rec = wait_receipt(receipts, rich_spec.sop_instance, timeout=120)
        check("A2 archive wrote receipt for rich instance", rec is not None)
        if rec:
            check("A3 archive verified all fields/pixels/structure",
                  rec.get("ok") is True, json.dumps(rec.get("checks", {})))
            check("A4 pixel length 8*16*2*2 = 512 bytes",
                  rec.get("pixel_bytes") == rich_spec.pixel_bytes,
                  str(rec.get("pixel_bytes")))
            rich_checks = rec.get("rich", {})
            bad_rich = [k for k, v in rich_checks.items()
                        if isinstance(v, dict) and not v.get("ok")]
            check("A5 rich VR/sequence details all preserved",
                  not bad_rich, f"failed={bad_rich}")

        # ---- Test B: malformed sequence on one connection -----------------
        print("\n=== Test B: malformed objects + same-connection recovery ===",
              flush=True)
        cases = build_bad_cases()
        _ae2, bad_assoc = connect_scu("127.0.0.1", fwd_port, called_ae="FWD_SCP",
                                      calling_ae="ACQ-BADSEQ")
        conc_result: dict = {}

        def concurrent_upload() -> None:
            try:
                _a, c_assoc = connect_scu("127.0.0.1", fwd_port, called_ae="FWD_SCP",
                                          calling_ae="ACQ-CONCURRENT")
                c_ds = make_dataset(conc_spec, big_endian=True, rich=False)
                c_st = client_status(c_assoc, c_ds, 1)
                conc_result["status"] = c_st
                c_assoc.release()
            except Exception as exc:  # noqa: BLE001
                conc_result["error"] = repr(exc)

        t_conc = threading.Thread(target=concurrent_upload, name="concurrent-acq")
        t_conc.start()

        msg_id = 100
        forbidden: set[str] = set()
        for i, case in enumerate(cases):
            forbidden.update(case.forbidden_uids)
            rsp = raw_c_store(bad_assoc, case.cmd_class, case.cmd_instance,
                              case.dataset, msg_id)
            msg_id += 1
            bstatus = int(rsp.Status) if rsp is not None and rsp.Status is not None else None
            comment = getattr(rsp, "ErrorComment", None) if rsp is not None else None
            check(f"B{i+1} bad case '{case.name}' got non-success",
                  bstatus is not None and bstatus != 0,
                  f"status={bstatus} comment={comment!r}")
            print(f"      case {case.name}: rsp status=0x{ bstatus:04X}"
                  f" comment={comment!r}" if bstatus is not None else
                  f"      case {case.name}: no response", flush=True)

            # Immediate legal image on the SAME connection.
            gspec = followups[i % len(followups)]
            gds = make_dataset(gspec, big_endian=True, rich=False)
            gst = client_status(bad_assoc, gds, msg_id)
            msg_id += 1
            check(f"B{i+1} same-connection follow-up '{gspec.sop_instance[-6:]}' "
                  f"got success", gst == 0, f"status={gst}")
            grec = wait_receipt(receipts, gspec.sop_instance, timeout=90)
            check(f"B{i+1} follow-up archived with exact pixels",
                  grec is not None and grec.get("ok") is True,
                  json.dumps(grec.get("checks", {})) if grec else "no receipt")

        t_conc.join(timeout=180)
        check("B-conc concurrent connection thread finished", not t_conc.is_alive())
        check("B-conc other connection got success",
              conc_result.get("status") == 0, str(conc_result))
        crec = wait_receipt(receipts, conc_spec.sop_instance, timeout=90)
        check("B-conc concurrent image archived correctly",
              crec is not None and crec.get("ok") is True,
              json.dumps(crec.get("checks", {})) if crec else "no receipt")

        bad_assoc.release()

        # The archive must never have received any bad object.
        check("B-archive-no-bad: archive receipts contain no forbidden UID",
              wait_no_receipt(receipts, forbidden, settle=2.0),
              f"forbidden={sorted(forbidden & {r.get('instance') for r in read_jsonl(receipts)})}")

        # Gateway log must explain every failure reason.
        fwd_log = (RUN_DIR / "forwarder.log").read_text(encoding="utf-8",
                                                        errors="replace").lower()
        for case in cases:
            words_ok = all(w.lower() in fwd_log for w in case.reason_words)
            check(f"B-log '{case.name}' reason logged ({case.reason_words})",
                  words_ok)

        # ---- Test C: archive rejects -------------------------------------
        print("\n=== Test C: archive rejection -> acquisition non-success ===",
              flush=True)
        rej_port = free_port()
        rej_receipts = RUN_DIR / "receipts-reject.jsonl"
        rej_arch = start_archive(rej_port, "reject", rej_receipts, None,
                                 RUN_DIR / "archive-reject.log")
        processes.append(rej_arch)
        f2_port = free_port()
        f2 = start_forwarder(f2_port, rej_port, RUN_DIR / "forwarder-reject.log",
                             ingress_ae="FWD_REJ")
        processes.append(f2)
        rej_spec = ImageSpec(sop_instance=uid("reject-case"), rows=4, columns=4,
                             frames=1, kind=0)
        _ae3, assoc3 = connect_scu("127.0.0.1", f2_port, called_ae="FWD_REJ",
                                   calling_ae="ACQ-REJ")
        rej_ds = make_dataset(rej_spec, big_endian=True, rich=False)
        rst = client_status(assoc3, rej_ds, 1)
        check("C1 archive rejection relayed as non-success",
              rst is not None and rst != 0, f"status={rst}")
        rrec = wait_receipt(rej_receipts, rej_spec.sop_instance, timeout=30)
        check("C2 rejecting archive recorded the object",
              rrec is not None and rrec.get("action") == "rejected")
        assoc3.release()

        # ---- Test D: archive aborts before confirmation -------------------
        print("\n=== Test D: archive disconnect/abort before confirmation ===",
              flush=True)
        ab_port = free_port()
        ab_receipts = RUN_DIR / "receipts-abort.jsonl"
        ab_arch = start_archive(ab_port, "abort", ab_receipts, None,
                                RUN_DIR / "archive-abort.log")
        processes.append(ab_arch)
        f3_port = free_port()
        f3 = start_forwarder(f3_port, ab_port, RUN_DIR / "forwarder-abort.log",
                            ingress_ae="FWD_ABORT")
        processes.append(f3)
        ab_spec = ImageSpec(sop_instance=uid("abort-case"), rows=4, columns=4,
                            frames=1, kind=1)
        _ae4, assoc4 = connect_scu("127.0.0.1", f3_port, called_ae="FWD_ABORT",
                                   calling_ae="ACQ-ABORT", dimse_timeout=90)
        ab_ds = make_dataset(ab_spec, big_endian=True, rich=False)
        ast = client_status(assoc4, ab_ds, 1)
        check("D1 archive abort before confirm -> acquisition non-success",
              ast is not None and ast != 0, f"status={ast}")
        try:
            assoc4.release()
        except Exception:  # noqa: BLE001
            pass

        # ---- Test E: target archive unreachable ---------------------------
        print("\n=== Test E: unreachable archive -> acquisition non-success ===",
              flush=True)
        dead_port = free_port()  # nothing listening
        f4_port = free_port()
        f4 = start_forwarder(f4_port, dead_port, RUN_DIR / "forwarder-dead.log",
                             ingress_ae="FWD_DEAD",
                             extra_args=["--acse-timeout", "5",
                                         "--network-timeout", "5"])
        processes.append(f4)
        dead_spec = ImageSpec(sop_instance=uid("dead-target-case"), rows=4,
                              columns=4, frames=1, kind=0)
        _ae5, assoc5 = connect_scu("127.0.0.1", f4_port, called_ae="FWD_DEAD",
                                   calling_ae="ACQ-DEAD", dimse_timeout=60)
        dst = client_status(assoc5, make_dataset(dead_spec, big_endian=True,
                                                 rich=False), 1)
        check("E1 unreachable archive -> acquisition non-success",
              dst is not None and dst != 0, f"status={dst}")
        try:
            assoc5.release()
        except Exception:  # noqa: BLE001
            pass

    finally:
        print("\n[cleanup] stopping subprocesses", flush=True)
        for proc in reversed(processes):
            stop_process(proc)

    passed = sum(1 for _, ok, _ in RESULTS if ok)
    failed = sum(1 for _, ok, _ in RESULTS if not ok)
    print(f"\n==== FUNCTIONAL E2E: {passed} passed, {failed} failed ====")
    print(f"logs and receipts under: {RUN_DIR}")
    (RUN_DIR / "summary.json").write_text(json.dumps({
        "passed": passed, "failed": failed,
        "results": [{"name": n, "ok": ok, "detail": d} for n, ok, d in RESULTS],
    }, indent=1), encoding="utf-8")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
