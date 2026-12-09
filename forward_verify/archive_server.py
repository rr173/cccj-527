#!/usr/bin/env python3
"""Configurable target archive for forwardscp end-to-end tests.

Negotiates ONLY Explicit VR Little Endian for Secondary Capture Image
Storage, mirroring the new archive in the task.  Modes:

* verify  - fully checks each received object against a JSON manifest and
            appends a JSONL receipt; returns success only when everything
            matches (fields, sequence structure, every pixel sample).
* reject  - returns a C-STORE failure status for every object.
* abort   - aborts the association inside the C-STORE handler before any
            confirmation (simulates archive disconnect).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import threading
import time

import numpy as np
from pydicom.dataset import Dataset
from pydicom.tag import Tag
from pydicom.uid import ExplicitVRLittleEndian, SecondaryCaptureImageStorage

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from dicom_factory import SC_CLASS, pixel_pattern_at  # noqa: E402

from pynetdicom import AE, evt  # noqa: E402

RECEIPT_LOCK = threading.Lock()


def load_manifest(path: str | None) -> dict:
    if not path or not os.path.exists(path):
        return {}
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def write_receipt(path: str | None, receipt: dict) -> None:
    line = json.dumps(receipt, sort_keys=True)
    print(f"RECEIPT {line}", flush=True)
    if path:
        with RECEIPT_LOCK, open(path, "a", encoding="utf-8") as f:
            f.write(line + "\n")


def check_pixels(pixel_bytes: bytes, n_samples: int, kind: int) -> tuple[bool, int]:
    """Chunked exact sample verification; returns (ok, bad_count)."""
    arr = np.frombuffer(pixel_bytes, dtype="<u2")
    if arr.size != n_samples:
        return False, n_samples
    chunk = 1 << 20
    bad = 0
    for start in range(0, n_samples, chunk):
        end = min(start + chunk, n_samples)
        idx = np.arange(start, end, dtype=np.uint64)
        expected = pixel_pattern_at(idx, kind)
        actual = arr[start:end].astype(np.uint16, copy=False)
        mism = int(np.count_nonzero(actual != expected))
        bad += mism
        if bad:
            return False, bad
    return bad == 0, 0


def verify_rich(ds: Dataset, detail: dict) -> bool:
    ok = True

    def expect(name: str, cond: bool, got=None) -> None:
        nonlocal ok
        detail[name] = {"ok": bool(cond), "got": str(got)[:200]}
        ok = ok and bool(cond)

    expect("PatientName", str(ds.PatientName) == "ZHANG^SAN", ds.PatientName)
    expect("PatientID", str(ds.PatientID) == "PID-0001", ds.PatientID)
    expect("Manufacturer", str(ds.Manufacturer) == "LEGACY-COLLECTOR")
    expect("ImageComments", ds.ImageComments == "rich element coverage\nline two",
           repr(ds.ImageComments))
    at_val = ds[Tag(0x0020, 0x9065)].value
    expect("AT_DimensionIndexPointer", at_val == Tag(0x0028, 0x0010), at_val)
    ob = ds[Tag(0x0042, 0x0011)].value
    expect("OB_EncapsulatedDocument", ob == (bytes(range(256)) * 2), len(ob))
    expect("FL", abs(float(ds[Tag(0x0028, 0x3002)].value) - 1.5) < 1e-6)
    expect("FD", abs(float(ds[Tag(0x0028, 0x3003)].value) - 2.5) < 1e-9)

    rss = ds.ReferencedStudySequence
    expect("RSS_count", len(rss) == 2, len(rss))
    expect("RSS0_nested", len(rss[0].ReferencedSeriesSequence) == 2)
    expect("RSS1_nested", len(rss[1].ReferencedSeriesSequence) == 1)
    expect("RSS1_text",
           rss[1].ReferencedSeriesSequence[0].SeriesDescription == "NESTED-ITEM")
    # Order of the two nested UIDs in item 0 must be preserved.
    nested = rss[0].ReferencedSeriesSequence
    expect("nested_uid_order",
           str(nested[0].ReferencedSOPClassUID) == SC_CLASS
           and str(nested[1].ReferencedSOPClassUID) == SC_CLASS)
    return ok


def make_handler(mode: str, manifest: dict, receipts_path: str | None):
    def handle_store(event):
        t0 = time.monotonic()
        ds = event.dataset
        inst = str(ds.SOPInstanceUID) if "SOPInstanceUID" in ds else \
            str(event.request.AffectedSOPInstanceUID)
        cls = str(ds.SOPClassUID) if "SOPClassUID" in ds else \
            str(event.request.AffectedSOPClassUID)

        if mode == "reject":
            write_receipt(receipts_path, {
                "instance": inst, "class": cls, "mode": mode,
                "ok": False, "action": "rejected",
            })
            rsp = Dataset()
            rsp.Status = 0xA700
            rsp.ErrorComment = "archive injected rejection"
            print(f"ARCHIVE reject {inst}", flush=True)
            return rsp

        if mode == "abort":
            print(f"ARCHIVE aborting association for {inst} before confirmation",
                  flush=True)
            try:
                event.assoc.abort()
            except Exception:  # noqa: BLE001
                pass
            return 0xC000

        spec = manifest.get(inst)
        receipt = {
            "instance": inst, "class": cls, "mode": "verify",
            "received_at": time.time(),
            "handler_seconds": None,
            "ok": False,
            "checks": {},
        }
        if spec is None:
            receipt["error"] = "instance not in manifest"
            write_receipt(receipts_path, receipt)
            rsp = Dataset()
            rsp.Status = 0xA900
            rsp.ErrorComment = "unknown SOP instance"
            return rsp

        checks = receipt["checks"]
        checks["class"] = cls == SC_CLASS
        checks["rows"] = int(ds.Rows) == int(spec["rows"])
        checks["columns"] = int(ds.Columns) == int(spec["columns"])
        checks["samples_per_pixel"] = int(ds.SamplesPerPixel) == 1
        checks["bits_allocated"] = int(ds.BitsAllocated) == 16
        checks["pixel_representation"] = int(ds.PixelRepresentation) == 0
        checks["photometric"] = str(ds.PhotometricInterpretation) == "MONOCHROME2"
        frames = int(str(ds.NumberOfFrames)) if "NumberOfFrames" in ds else 1
        checks["frames"] = frames == int(spec["frames"])

        pix = ds.PixelData
        expected_len = int(spec["rows"]) * int(spec["columns"]) * \
            int(spec["frames"]) * 2
        checks["pixel_length"] = len(pix) == expected_len
        receipt["pixel_bytes"] = len(pix)
        receipt["pixel_sha256"] = hashlib.sha256(pix).hexdigest()

        pix_ok, bad = check_pixels(
            pix, int(spec["rows"]) * int(spec["columns"]) * int(spec["frames"]),
            int(spec["kind"]),
        )
        checks["pixels_exact"] = pix_ok
        checks["pixel_bad_samples"] = bad

        rich_detail: dict = {}
        rich_ok = True
        if spec.get("rich"):
            rich_ok = verify_rich(ds, rich_detail)
            receipt["rich"] = rich_detail
        checks["rich"] = rich_ok

        # Every entry in ``checks`` is a boolean except the informational
        # ``pixel_bad_samples`` integer, so gate on the boolean checks only.
        ok = all(v is True for k, v in checks.items() if k != "pixel_bad_samples")
        receipt["ok"] = ok
        receipt["handler_seconds"] = round(time.monotonic() - t0, 3)
        write_receipt(receipts_path, receipt)
        print(f"ARCHIVE verified {inst} ok={ok} "
              f"({len(pix)} pixel bytes, {receipt['handler_seconds']}s)",
              flush=True)
        if ok:
            return 0x0000
        rsp = Dataset()
        rsp.Status = 0xC000
        failed = [k for k, v in checks.items() if v is False]
        rsp.ErrorComment = ("archive verification failed: " + ",".join(failed))[:64]
        return rsp

    handle_store.__name__ = "archive_handle_store"
    return handle_store


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, required=True)
    ap.add_argument("--ae-title", default="ARCHIVE")
    ap.add_argument("--mode", choices=["verify", "reject", "abort"],
                    default="verify")
    ap.add_argument("--manifest", default=None)
    ap.add_argument("--receipts", default=None)
    args = ap.parse_args()

    manifest = load_manifest(args.manifest)
    print(f"ARCHIVE starting AE={args.ae_title} port={args.port} mode={args.mode} "
          f"manifest={len(manifest)} entries", flush=True)

    ae = AE(ae_title=args.ae_title)
    ae.maximum_pdu_size = 16382
    ae.dimse_timeout = 300
    ae.add_supported_context(
        SecondaryCaptureImageStorage, [ExplicitVRLittleEndian]
    )
    handler = make_handler(args.mode, manifest, args.receipts)
    ae.start_server(("127.0.0.1", args.port),
                    evt_handlers=[(evt.EVT_C_STORE, handler)])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
