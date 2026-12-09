#!/usr/bin/env python3
"""Smoke: new CLI aliases, C-ECHO, and multi-TS (BE+LE) client negotiation."""
from __future__ import annotations
import json, os, sys, time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from dicom_factory import ImageSpec, make_dataset
from dicom_client import connect_scu, free_port, launch_python, stop_process, wait_port
from pydicom.uid import ExplicitVRBigEndian, ExplicitVRLittleEndian
from pynetdicom import AE

VERIFICATION_SOP_CLASS = "1.2.840.10008.1.1"

H = Path(__file__).resolve().parent
RUN = H / "runs" / f"smoke-{os.getpid()}-{int(time.time())}"
RUN.mkdir(parents=True, exist_ok=True)

arch_port, fwd_port = free_port(), free_port()
spec = ImageSpec(sop_instance="1.2.826.0.1.3680043.8.498.940001",
                 rows=4, columns=4, frames=1, kind=0)
manifest = RUN / "m.json"
manifest.write_text(json.dumps({spec.sop_instance: {
    "rows": 4, "columns": 4, "frames": 1, "kind": 0}}))
receipts = RUN / "r.jsonl"
arch = launch_python([str(H / "archive_server.py")],
                     ["--port", str(arch_port), "--mode", "verify",
                      "--manifest", str(manifest), "--receipts", str(receipts)],
                     str(RUN / "arch.log"))
wait_port("127.0.0.1", arch_port, process=arch)

# New CLI: positional listen port + --target host:port alias + quiet.
fwd = launch_python(["-m", "pynetdicom.apps.forwardscp"],
                    [str(fwd_port), "--target", f"127.0.0.1:{arch_port}",
                     "--target-ae", "ARCHIVE", "-q"],
                    str(RUN / "fwd.log"), cwd="/workspace")
wait_port("127.0.0.1", fwd_port, process=fwd)
time.sleep(1.5)
ok = True

# 1) C-ECHO against the ingress (BE context for verification).
echo_ae = AE(ae_title="ACQ-ECHO")
echo_ae.add_requested_context(VERIFICATION_SOP_CLASS,
                              [ExplicitVRBigEndian, ExplicitVRLittleEndian])
eassoc = echo_ae.associate("127.0.0.1", fwd_port, ae_title="FWD_SCP")
print("echo assoc established:", eassoc.is_established)
if eassoc.is_established:
    est = eassoc.send_c_echo()
    echo_status = int(est.Status) if est and "Status" in est else None
    print("C-ECHO status:", hex(echo_status) if echo_status is not None else None)
    ok &= echo_status == 0
    eassoc.release()

# 2) Client offering [BE, LE] for SC -> acceptor must select BE and store OK.
ae = AE(ae_title="ACQ-MULTITS")
ae.add_requested_context(
    "1.2.840.10008.5.1.4.1.1.7",
    [ExplicitVRBigEndian, ExplicitVRLittleEndian],
)
assoc = ae.associate("127.0.0.1", fwd_port, ae_title="FWD_SCP")
print("multi-TS assoc established:", assoc.is_established)
cx = assoc.accepted_contexts[0]
print("accepted TS:", cx.transfer_syntax[0], "result:", hex(cx.result))
ok &= assoc.is_established and str(cx.transfer_syntax[0]) == str(ExplicitVRBigEndian)
ds = make_dataset(spec, big_endian=True, rich=False)
rsp = assoc.send_c_store(ds, msg_id=1)
st = int(rsp.Status) if rsp and "Status" in rsp else None
print("C-STORE status:", hex(st) if st is not None else None)
ok &= st == 0
assoc.release()

# 3) Archive receipt.
deadline = time.time() + 30
rec = None
while time.time() < deadline:
    if receipts.exists():
        for line in receipts.read_text().splitlines():
            r = json.loads(line)
            if r.get("instance") == spec.sop_instance:
                rec = r
    if rec:
        break
    time.sleep(0.3)
print("archive receipt ok:", rec and rec.get("ok"), "checks:", rec and rec.get("checks"))
ok &= bool(rec and rec.get("ok"))

print("SMOKE RESULT:", "PASS" if ok else "FAIL", "run:", RUN)
stop_process(fwd)
stop_process(arch)
sys.exit(0 if ok else 1)
