#!/usr/bin/env python3
"""Malformed Explicit VR Big Endian dataset cases for failure-path tests."""

from __future__ import annotations

from dataclasses import dataclass

from dicom_factory import (
    ITEM, ITEM_DELIM, SEQ_DELIM, SC_CLASS,
    cs_element, ev_header, fffe_header, is_element,
    minimal_valid_be_dataset, pixel_pattern, uid_element, us_element,
)

UID_PREFIX = "1.2.826.0.1.3680043.8.498.fwdfunc"


def uid(suffix: str) -> str:
    return f"{UID_PREFIX}.{suffix}"


@dataclass(frozen=True)
class BadCase:
    name: str
    dataset: bytes
    cmd_class: str
    cmd_instance: str
    #: UIDs that must never appear in the archive's receipts.
    forbidden_uids: tuple[str, ...]
    #: Words expected in the gateway log line explaining the failure.
    reason_words: tuple[str, ...]


def _base_identity(inst: str) -> bytes:
    return uid_element(0x00080016, SC_CLASS) + uid_element(0x00080018, inst)


def build_bad_cases() -> list[BadCase]:
    cases: list[BadCase] = []

    # 1) Value truncated mid-element (file cut inside PixelData).
    inst = uid("bad-trunc")
    good = minimal_valid_be_dataset(
        sop_class=SC_CLASS, sop_instance=inst, rows=4, columns=4, frames=1
    )
    cases.append(BadCase(
        name="truncated-value",
        dataset=good[:-5],
        cmd_class=SC_CLASS, cmd_instance=inst,
        forbidden_uids=(inst,),
        reason_words=("truncated",),
    ))

    # 2) Element declared length crosses its defined owning item boundary.
    inst = uid("bad-cross")
    bogus_element_header = ev_header(0x00080018, "UI", 100)
    seq_content = fffe_header(ITEM, len(bogus_element_header)) + bogus_element_header
    body = _base_identity(inst)
    body += us_element(0x00280010, 4) + us_element(0x00280011, 4)
    body += us_element(0x00280100, 16)
    body += ev_header(0x00081115, "SQ", len(seq_content)) + seq_content
    pix = pixel_pattern(16, 0).astype(">u2").tobytes()
    body += ev_header(0x7FE00010, "OW", len(pix)) + pix
    cases.append(BadCase(
        name="element-crosses-item",
        dataset=body,
        cmd_class=SC_CLASS, cmd_instance=inst,
        forbidden_uids=(inst,),
        reason_words=("crosses", "owning item"),
    ))

    # 3) Undefined-length sequence missing its Sequence Delimitation.
    inst = uid("bad-no-seqdelim")
    sq = (fffe_header(ITEM, 0xFFFFFFFF)
          + uid_element(0x00081155, uid("bad-no-seqdelim-ref"))
          + fffe_header(ITEM_DELIM, 0))
    body = _base_identity(inst)
    body += ev_header(0x00081115, "SQ", 0, undefined=True) + sq
    cases.append(BadCase(
        name="missing-sequence-delimiter",
        dataset=body,
        cmd_class=SC_CLASS, cmd_instance=inst,
        forbidden_uids=(inst, uid("bad-no-seqdelim-ref")),
        reason_words=("Sequence Delimitation", "missing"),
    ))

    # 4) Undefined-length item missing its Item Delimitation.
    inst = uid("bad-no-itemdelim")
    sq = (fffe_header(ITEM, 0xFFFFFFFF)
          + uid_element(0x00081155, uid("bad-no-itemdelim-ref")))
    body = _base_identity(inst)
    body += ev_header(0x00081115, "SQ", 0, undefined=True) + sq
    cases.append(BadCase(
        name="missing-item-delimiter",
        dataset=body,
        cmd_class=SC_CLASS, cmd_instance=inst,
        forbidden_uids=(inst, uid("bad-no-itemdelim-ref")),
        reason_words=("Item Delimitation", "missing"),
    ))

    # 5) Pixel byte count inconsistent with dimensions/frames.
    inst = uid("bad-pixlen")
    bad_pix = pixel_pattern(17, 0).astype(">u2").tobytes()  # 34 vs expected 32
    body = minimal_valid_be_dataset(
        sop_class=SC_CLASS, sop_instance=inst,
        rows=4, columns=4, frames=1, pixel_bytes=bad_pix,
    )
    cases.append(BadCase(
        name="pixel-length-mismatch",
        dataset=body,
        cmd_class=SC_CLASS, cmd_instance=inst,
        forbidden_uids=(inst,),
        reason_words=("PixelData byte count", "does not match"),
    ))

    # 6) Dataset identity differs from the C-STORE command.
    dataset_inst = uid("bad-identity-ds")
    cmd_inst = uid("bad-identity-cmd")
    body = minimal_valid_be_dataset(
        sop_class=SC_CLASS, sop_instance=dataset_inst, rows=2, columns=2, frames=1
    )
    cases.append(BadCase(
        name="identity-mismatch",
        dataset=body,
        cmd_class=SC_CLASS, cmd_instance=cmd_inst,
        forbidden_uids=(dataset_inst, cmd_inst),
        reason_words=("mismatch",),
    ))

    # 7) Unsupported UN VR.
    inst = uid("bad-un")
    body = _base_identity(inst)
    body += ev_header(0x00280010, "UN", 4) + b"\x00\x00\x00\x00"
    pix = pixel_pattern(4, 0).astype(">u2").tobytes()
    body += (us_element(0x00280010, 2) + us_element(0x00280011, 2)
             + us_element(0x00280100, 16)
             + cs_element(0x00280004, "MONOCHROME2")
             + us_element(0x00280002, 1)
             + ev_header(0x7FE00010, "OW", len(pix)) + pix)
    cases.append(BadCase(
        name="un-vr-unsupported",
        dataset=body,
        cmd_class=SC_CLASS, cmd_instance=inst,
        forbidden_uids=(inst,),
        reason_words=("UN", "not supported"),
    ))

    return cases


def good_followup_specs(n: int = 8):
    """Fixed small legal specs used as same-connection follow-ups."""
    from dicom_factory import ImageSpec
    specs = []
    for i in range(n):
        specs.append(ImageSpec(
            sop_instance=uid(f"good-follow-{i}"),
            rows=4, columns=4, frames=1, kind=i % 2,
        ))
    return specs
