#!/usr/bin/env python3
"""Direct tests for the streaming BE->LE converter and strict validation."""

from __future__ import annotations

import os
import struct
import sys
import tempfile

import numpy as np
import pydicom
from pydicom.tag import Tag
from pydicom.uid import ExplicitVRBigEndian, ExplicitVRLittleEndian, UID, generate_uid

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from dicom_factory import (  # noqa: E402
    ITEM, ITEM_DELIM, SEQ_DELIM, SC_CLASS,
    cs_element, ev_header, fffe_header, is_element, make_dataset, make_spec,
    minimal_valid_be_dataset, pixel_pattern, uid_element, us_element,
)
from pynetdicom.apps.forwardscp.streaming import (  # noqa: E402
    IdentityMismatchError, PixelLengthError, StructureError,
    TruncatedDatasetError, UnsupportedDatasetError, convert_dicom_file,
)
from pynetdicom.dsutils import create_file_meta  # noqa: E402
from pydicom.filewriter import write_file_meta_info  # noqa: E402

PASS = 0
FAIL = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS  {name}")
    else:
        FAIL += 1
        print(f"  FAIL  {name}  {detail}")


def wrap_dicom_file(path: str, dataset_bytes: bytes, class_uid: str,
                    inst_uid: str, ts: UID = ExplicitVRBigEndian) -> None:
    meta = create_file_meta(
        sop_class_uid=UID(class_uid),
        sop_instance_uid=UID(inst_uid),
        transfer_syntax=ts,
    )
    with open(path, "wb") as f:
        f.write(b"\x00" * 128 + b"DICM")
        write_file_meta_info(f, meta)
        f.write(dataset_bytes)


def convert_bytes(dataset_bytes: bytes, *, class_uid=None, inst_uid=None,
                  src_be=True):
    """Wrap raw dataset bytes and convert; return (info, out_path)."""
    tmp = tempfile.mkdtemp(prefix="fwd-unit-")
    src = os.path.join(tmp, "src.dcm")
    dst = os.path.join(tmp, "dst.dcm")
    cls = class_uid or SC_CLASS
    ins = inst_uid or generate_uid()
    wrap_dicom_file(src, dataset_bytes, cls, ins,
                    ExplicitVRBigEndian if src_be else ExplicitVRLittleEndian)
    info = convert_dicom_file(
        src, dst, source_big_endian=src_be,
        expected_sop_class_uid=cls, expected_sop_instance_uid=ins,
    )
    return info, dst, ins


def assert_datasets_equal(src: pydicom.Dataset, dst: pydicom.Dataset,
                          prefix: str = "") -> None:
    for elem in src:
        tag = elem.tag
        if tag == Tag(0x7FE0, 0x0010):
            src_v = np.frombuffer(elem.value, dtype=">u2").astype(np.uint16)
            dst_v = np.frombuffer(dst.PixelData, dtype="<u2").astype(np.uint16)
            check(f"{prefix}PixelData samples equal after swap",
                  np.array_equal(src_v, dst_v),
                  f"len {len(src_v)} vs {len(dst_v)}")
            continue
        if elem.VR == "SQ":
            dst_sq = dst[tag].value
            check(f"{prefix}SQ {tag_name(tag)} item count",
                  len(elem.value) == len(dst_sq),
                  f"{len(elem.value)} vs {len(dst_sq)}")
            for i, (s_item, d_item) in enumerate(zip(elem.value, dst_sq)):
                assert_datasets_equal(s_item, d_item, f"{prefix}SQ[{i}] ")
            continue
        sv = elem.value
        dv = dst[tag].value if tag in dst else None
        if isinstance(sv, bytes):
            check(f"{prefix}bytes element {tag_name(tag)}", sv == dv,
                  f"{sv[:16]!r} vs {dv[:16] if dv else None!r}")
        elif isinstance(sv, list):
            check(f"{prefix}list element {tag_name(tag)}", list(sv) == list(dv),
                  f"{sv} vs {dv}")
        else:
            check(f"{prefix}element {tag_name(tag)} ({elem.keyword})",
                  str(sv) == str(dv), f"{sv!r} vs {dv!r}")


def tag_name(tag) -> str:
    return f"({tag.group:04X},{tag.element:04X})"


def test_rich_roundtrip():
    print("\n[1] rich pydicom BE dataset -> LE round trip")
    spec = make_spec(rows=6, columns=8, frames=3, kind=0)
    ds = make_dataset(spec, big_endian=True, rich=True)
    tmp = tempfile.mkdtemp(prefix="fwd-rich-")
    src = os.path.join(tmp, "src.dcm")
    dst = os.path.join(tmp, "dst.dcm")
    pydicom.dcmwrite(src, ds, write_like_original=False)
    info = convert_dicom_file(
        src, dst, source_big_endian=True,
        expected_sop_class_uid=spec.sop_class,
        expected_sop_instance_uid=spec.sop_instance,
    )
    check("info identity", info.sop_instance_uid == spec.sop_instance)
    check("info pixel length", info.pixel_data_length == spec.pixel_bytes,
          f"{info.pixel_data_length} vs {spec.pixel_bytes}")
    check("info frames", info.number_of_frames == 3)
    out = pydicom.dcmread(dst)
    check("output TS is Explicit VR LE",
          out.file_meta.TransferSyntaxUID == ExplicitVRLittleEndian)
    check("output encoding explicit LE",
          out.is_little_endian is True and out.is_implicit_VR is False)
    src_read = pydicom.dcmread(src)
    assert_datasets_equal(src_read, out)
    # Spot-check the AT element conversion (0020,9065 -> Tag(0028,0010)).
    at_val = out[Tag(0x0020, 0x9065)].value
    check("AT element value preserved", at_val == Tag(0x0028, 0x0010), str(at_val))
    # OB element byte-for-byte.
    ob = out[Tag(0x0042, 0x0011)].value
    check("OB element copied verbatim", ob == (bytes(range(256)) * 2),
          f"len {len(ob)}")
    # Sequence order preserved.
    rss = out.ReferencedStudySequence
    check("top-level sequence item order/count", len(rss) == 2)
    check("nested sequence in item1",
          len(rss[0].ReferencedSeriesSequence) == 2)
    check("nested sequence in item2",
          len(rss[1].ReferencedSeriesSequence) == 1
          and rss[1].ReferencedSeriesSequence[0].SeriesDescription == "NESTED-ITEM")


def test_undefined_length_sequences():
    print("\n[2] hand-built undefined-length SQ/items")
    cls = SC_CLASS
    inst = generate_uid()
    ref_inst = generate_uid()
    body = b""
    body += uid_element(0x00080016, cls)
    body += uid_element(0x00080018, inst)
    body += cs_element(0x00280004, "MONOCHROME2")
    body += us_element(0x00280002, 1)
    body += us_element(0x00280010, 2)
    body += us_element(0x00280011, 2)
    body += is_element(0x00280008, 1)
    body += us_element(0x00280100, 16)
    body += us_element(0x00280103, 0)

    item1_content = uid_element(0x00081150, cls) + uid_element(0x00081155, ref_inst)
    sq = fffe_header(ITEM, 0xFFFFFFFF) + item1_content + fffe_header(ITEM_DELIM, 0)
    item2_content = cs_element(0x0008103E, "DEFINED-ITEM")
    sq += fffe_header(ITEM, len(item2_content)) + item2_content
    sq += fffe_header(SEQ_DELIM, 0)
    body += ev_header(0x00081115, "SQ", 0, undefined=True) + sq

    pix = pixel_pattern(4, 1).astype(">u2").tobytes()
    body += ev_header(0x7FE00010, "OW", len(pix)) + pix

    info, dst, ins = convert_bytes(body, class_uid=cls, inst_uid=inst)
    check("converted identity", ins == inst)
    raw_out = open(dst, "rb").read()
    # Output must contain LE-encoded undefined length markers.
    check("output keeps undefined SQ length (LE FFFFFFFF)",
          struct.pack("<I", 0xFFFFFFFF) in raw_out)
    check("output has LE Sequence Delimiter",
          fffe_header(SEQ_DELIM, 0, big_endian=False) in raw_out)
    check("output has LE Item Delimiter",
          fffe_header(ITEM_DELIM, 0, big_endian=False) in raw_out)
    out = pydicom.dcmread(dst)
    sq_out = out.ReferencedSeriesSequence
    check("undefined SQ parsed: 2 items in order", len(sq_out) == 2)
    check("undefined item UIDs preserved",
          sq_out[0].ReferencedSOPInstanceUID == ref_inst)
    check("defined item text preserved",
          sq_out[1].SeriesDescription == "DEFINED-ITEM")
    pv = np.frombuffer(out.PixelData, dtype="<u2").astype(np.uint16)
    check("undefined-structure image pixels correct",
          np.array_equal(pv, pixel_pattern(4, 1)))


def _expect_error(name, dataset_bytes, exc_type, **kw):
    print(f"\n[case] {name}")
    try:
        convert_bytes(dataset_bytes, **kw)
    except exc_type as exc:
        print(f"    -> {type(exc).__name__}: {exc}")
        check(name, True)
        return exc
    except Exception as exc:  # noqa: BLE001
        check(name, False, f"expected {exc_type.__name__}, got {type(exc).__name__}: {exc}")
    else:
        check(name, False, "no exception raised")
    return None


def test_corruptions():
    print("\n[3] corruption / validation cases")
    cls = SC_CLASS
    inst = generate_uid()

    # 3a. truncated value (file cut mid PixelData)
    good = minimal_valid_be_dataset(sop_class=cls, sop_instance=inst,
                                     rows=4, columns=4, frames=1)
    _expect_error("truncated element value", good[:-5], TruncatedDatasetError,
                  class_uid=cls, inst_uid=inst)

    # 3b. element declared length crosses its defined item boundary.
    item_content = ev_header(0x00080018, "UI", 100)  # header only, claims 100
    seq_content = fffe_header(ITEM, len(item_content)) + item_content
    body = uid_element(0x00080016, cls) + uid_element(0x00080018, inst)
    body += us_element(0x00280010, 4) + us_element(0x00280011, 4)
    body += us_element(0x00280100, 16)
    body += ev_header(0x00081115, "SQ", len(seq_content)) + seq_content
    pix = pixel_pattern(16, 0).astype(">u2").tobytes()
    body += ev_header(0x7FE00010, "OW", len(pix)) + pix
    _expect_error("element crosses owning item", body, StructureError,
                  class_uid=cls, inst_uid=inst)

    # 3c. undefined SQ missing Sequence Delimiter at EOF.
    sq = fffe_header(ITEM, 0xFFFFFFFF) + uid_element(0x00081155, generate_uid())
    sq += fffe_header(ITEM_DELIM, 0)
    body = uid_element(0x00080016, cls) + uid_element(0x00080018, inst)
    body += ev_header(0x00081115, "SQ", 0, undefined=True) + sq
    _expect_error("missing sequence end marker", body, StructureError,
                  class_uid=cls, inst_uid=inst)

    # 3d. undefined item missing Item Delimiter at EOF.
    sq = fffe_header(ITEM, 0xFFFFFFFF) + uid_element(0x00081155, generate_uid())
    body = uid_element(0x00080016, cls) + uid_element(0x00080018, inst)
    body += ev_header(0x00081115, "SQ", 0, undefined=True) + sq
    _expect_error("missing item end marker", body, StructureError,
                  class_uid=cls, inst_uid=inst)

    # 3e. pixel byte count mismatch (declared 34 vs 4*4*2=32).
    bad_pix = pixel_pattern(17, 0).astype(">u2").tobytes()  # 34 bytes
    body = minimal_valid_be_dataset(sop_class=cls, sop_instance=inst,
                                    rows=4, columns=4, frames=1,
                                    pixel_bytes=bad_pix)
    _expect_error("pixel length mismatch", body, PixelLengthError,
                  class_uid=cls, inst_uid=inst)

    # 3f. identity mismatch vs command UID.
    body = minimal_valid_be_dataset(sop_class=cls, sop_instance=inst,
                                    rows=2, columns=2, frames=1)
    _expect_error("identity mismatch", body, IdentityMismatchError,
                  class_uid=cls, inst_uid=generate_uid())

    # 3g. unsupported UN VR.
    body = uid_element(0x00080016, cls) + uid_element(0x00080018, inst)
    body += ev_header(0x00280010, "UN", 4) + b"\x00\x00\x00\x00"
    pix = pixel_pattern(4, 0).astype(">u2").tobytes()
    body += us_element(0x00280010, 2) + us_element(0x00280011, 2)
    body += us_element(0x00280100, 16)
    body += cs_element(0x00280004, "MONOCHROME2") + us_element(0x00280002, 1)
    body += ev_header(0x7FE00010, "OW", len(pix)) + pix
    _expect_error("UN VR rejected", body, UnsupportedDatasetError,
                  class_uid=cls, inst_uid=inst)

    # 3h. unsupported photometric profile.
    body = minimal_valid_be_dataset(sop_class=cls, sop_instance=inst,
                                    rows=2, columns=2, frames=1)
    body = body.replace(cs_element(0x00280004, "MONOCHROME2"),
                        cs_element(0x00280004, "RGB"))
    _expect_error("RGB profile rejected", body, UnsupportedDatasetError,
                  class_uid=cls, inst_uid=inst)


def main() -> int:
    test_rich_roundtrip()
    test_undefined_length_sequences()
    test_corruptions()
    print(f"\n==== converter unit: {PASS} passed, {FAIL} failed ====")
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
