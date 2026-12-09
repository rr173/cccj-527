"""Test DICOM factories for the forwardscp verification suite.

All pixel patterns are deterministic uint16 values whose high and low bytes
are always different and whose per-sample value can be recomputed from the
sample index alone.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from typing import Sequence

import numpy as np
from pydicom.dataset import Dataset, FileMetaDataset
from pydicom.sequence import Sequence
from pydicom.tag import Tag
from pydicom.uid import (
    ExplicitVRBigEndian,
    ExplicitVRLittleEndian,
    SecondaryCaptureImageStorage,
    UID,
    generate_uid,
)

SC_CLASS = str(SecondaryCaptureImageStorage)

# A few public, non-standard-looking but legal explicit-VR elements used to
# exercise every supported VR family.  Tags are standard public tags where
# practical; (0042,0011) EncapsulatedDocument is a public OB element.
TAG_DIM_INDEX_POINTER = Tag(0x0020, 0x9065)  # AT
TAG_ENCAP_DOC = Tag(0x0042, 0x0011)          # OB
TAG_PRIVATE_LIKE_TEXT = Tag(0x0008, 0x103E)  # SeriesDescription LO (standard)


def pixel_pattern_at(indices: np.ndarray, kind: int) -> np.ndarray:
    """Return uint16 pattern values for arbitrary sample indices."""
    k = indices.astype(np.uint64, copy=False)
    if kind == 0:
        hi = np.uint16(0x30) + (k & np.uint64(0x0F)).astype(np.uint16)
        lo = np.uint16(0x80) ^ (((k * np.uint64(7) + np.uint64(5)) & np.uint64(0x7F)).astype(np.uint16))
    elif kind == 1:
        hi = np.uint16(0xC0) | (k & np.uint64(0x3F)).astype(np.uint16)
        lo = np.uint16(0x10) | (((k * np.uint64(11)) & np.uint64(0x0F)).astype(np.uint16))
    else:
        raise ValueError(kind)
    return ((hi << np.uint16(8)) | lo).astype(np.uint16)


def pixel_pattern(n_samples: int, kind: int) -> np.ndarray:
    """Return ``n_samples`` logical uint16 values with distinct hi/lo bytes.

    kind 0: high byte in 0x30..0x3F (depends on k mod 16),
            low byte in 0x80..0xFF (depends on k*7).
    kind 1: high byte in 0xC0..0xFF (k low 6 bits),
            low byte in 0x10..0x1F (k*11 low nibble).
    """
    return pixel_pattern_at(np.arange(n_samples, dtype=np.uint64), kind)


@dataclass(frozen=True)
class ImageSpec:
    sop_instance: str
    rows: int
    columns: int
    frames: int
    kind: int
    sop_class: str = SC_CLASS

    @property
    def n_samples(self) -> int:
        return self.rows * self.columns * self.frames

    @property
    def pixel_bytes(self) -> int:
        return self.n_samples * 2


def make_spec(*, rows: int, columns: int, frames: int, kind: int,
              sop_instance: str | None = None) -> ImageSpec:
    return ImageSpec(
        sop_instance=sop_instance or generate_uid(),
        rows=rows, columns=columns, frames=frames, kind=kind,
    )


def _rich_elements(ds: Dataset, spec: ImageSpec) -> None:
    """Add text / byte / numeric / AT / nested sequence elements."""
    # --- Text VRs (AE/CS/LO/LT/SH/PN/UI/...) ---
    ds.PatientName = "ZHANG^SAN"            # PN
    ds.PatientID = "PID-0001"               # LO
    ds.PatientBirthDate = "19900101"        # DA
    ds.PatientSex = "M"                     # CS
    ds.StudyDate = "20261209"               # DA
    ds.StudyTime = "120000"                 # TM
    ds.Modality = "SC"                      # CS
    ds.Manufacturer = "LEGACY-COLLECTOR"    # LO
    ds.ManufacturerModelName = "OLD-GW-9000"  # LO
    ds.InstitutionName = "HOSPITAL-ALL"    # LO
    ds.StationName = "ACQ-01"               # SH
    ds.StudyDescription = "BE-GATEWAY-TEST"  # LO
    ds.SeriesDescription = "MULTIFRAME-SC"   # LO
    ds.ImageComments = "rich element coverage\nline two"  # LT
    ds.ProtocolName = "SC-16BIT-MONO2"      # LO
    ds.BodyPartExamined = "BRAIN"           # CS
    ds.Laterality = ""                      # CS (empty allowed)
    ds.ConversionType = "WSD"               # CS (Secondary Capture)

    # --- Numeric VRs ---
    ds.Rows = spec.rows                     # US
    ds.Columns = spec.columns               # US
    ds.SamplesPerPixel = 1                  # US
    ds.BitsAllocated = 16                   # US
    ds.BitsStored = 16                      # US
    ds.HighBit = 15                         # US
    ds.PixelRepresentation = 0              # US (unsigned)
    ds.PhotometricInterpretation = "MONOCHROME2"  # CS
    ds.NumberOfFrames = str(spec.frames)    # IS
    ds.PixelAspectRatio = [1, 1]            # IS (VM 2)
    ds.PixelSpacing = [0.25, 0.25]         # DS
    ds.StudyInstanceUID = generate_uid()     # UI
    ds.SeriesInstanceUID = generate_uid()   # UI
    ds.StudyID = "STUDY-1"                  # SH
    ds.AccessionNumber = "ACC-1"            # SH
    ds.InstanceNumber = 1                   # IS
    ds.SeriesNumber = 1                      # IS
    # Explicit-width numeric VRs added manually.
    ds.add_new(Tag(0x0018, 0x1000), "LO", "DEV-SN-12345")   # DeviceSerialNumber
    ds.add_new(Tag(0x0018, 0x1020), "LO", "FW-1.2.3")       # SoftwareVersions
    ds.add_new(Tag(0x0028, 0x1050), "DS", "1.0")            # WindowCenter
    ds.add_new(Tag(0x0028, 0x1051), "DS", "65535.0")         # WindowWidth
    ds.add_new(Tag(0x0018, 0x0060), "DS", "70")             # KVP
    ds.add_new(Tag(0x0028, 0x3002), "FL", 1.5)              # LUTDescriptor-area FL
    ds.add_new(Tag(0x0028, 0x3003), "FD", 2.5)             # LUTExplanation-area FD
    ds.add_new(TAG_DIM_INDEX_POINTER, "AT", Tag(0x0028, 0x0010))  # AT -> Rows
    # Public OB byte string with checkable bytes.
    ds.add_new(TAG_ENCAP_DOC, "OB", bytes(range(256)) * 2)

    # --- Nested sequences: fixed-length items produced by pydicom ---
    # Referenced Study Sequence with two items, each containing a nested
    # Referenced Series Sequence.
    ref_series_1 = Dataset()
    ref_series_1.ReferencedSOPClassUID = SecondaryCaptureImageStorage
    ref_series_1.ReferencedSOPInstanceUID = generate_uid()
    ref_series_2 = Dataset()
    ref_series_2.ReferencedSOPClassUID = SecondaryCaptureImageStorage
    ref_series_2.ReferencedSOPInstanceUID = generate_uid()
    nested_sq = Sequence([ref_series_1, ref_series_2])

    item1 = Dataset()
    item1.ReferencedSOPClassUID = SecondaryCaptureImageStorage
    item1.ReferencedSOPInstanceUID = generate_uid()
    item1.ReferencedSeriesSequence = nested_sq

    item2 = Dataset()
    item2.ReferencedSOPClassUID = SecondaryCaptureImageStorage
    item2.ReferencedSOPInstanceUID = generate_uid()
    # A second-level sequence with a single item and text.
    inner = Dataset()
    inner.ReferencedSOPClassUID = SecondaryCaptureImageStorage
    inner.ReferencedSOPInstanceUID = generate_uid()
    inner.SeriesDescription = "NESTED-ITEM"
    item2.ReferencedSeriesSequence = Sequence([inner])

    ds.ReferencedStudySequence = Sequence([item1, item2])


def make_dataset(spec: ImageSpec, *, big_endian: bool = True,
                 rich: bool = True) -> Dataset:
    """Build a complete pydicom Dataset for ``spec``.

    Pixel bytes are encoded in the requested transfer-syntax byte order so
    that sending the dataset over a matching negotiated context reproduces
    a real legacy big-endian instrument.
    """
    ts = ExplicitVRBigEndian if big_endian else ExplicitVRLittleEndian
    file_meta = FileMetaDataset()
    file_meta.FileMetaInformationVersion = b"\x00\x01"
    file_meta.MediaStorageSOPClassUID = UID(spec.sop_class)
    file_meta.MediaStorageSOPInstanceUID = UID(spec.sop_instance)
    file_meta.TransferSyntaxUID = ts
    file_meta.ImplementationClassUID = UID("1.2.826.0.1.3680043.8.498.99001")
    file_meta.ImplementationVersionName = "FWDVERIFY1"

    ds = Dataset()
    ds.file_meta = file_meta
    ds.SOPClassUID = UID(spec.sop_class)
    ds.SOPInstanceUID = UID(spec.sop_instance)

    if rich:
        _rich_elements(ds, spec)
    else:
        ds.Rows = spec.rows
        ds.Columns = spec.columns
        ds.SamplesPerPixel = 1
        ds.BitsAllocated = 16
        ds.BitsStored = 16
        ds.HighBit = 15
        ds.PixelRepresentation = 0
        ds.PhotometricInterpretation = "MONOCHROME2"
        ds.NumberOfFrames = str(spec.frames)
        ds.Manufacturer = "MINIMAL"

    arr = pixel_pattern(spec.n_samples, spec.kind)
    ds.PixelData = arr.astype(">u2" if big_endian else "<u2").tobytes()
    return ds


# ---------------------------------------------------------------------------
# Hand-crafted explicit-VR byte builders (for malformed-frame tests)
# ---------------------------------------------------------------------------

def ev_header(tag: int, vr: str, value_len: int, *, big_endian: bool = True,
              undefined: bool = False) -> bytes:
    """Encode an explicit VR element header."""
    endian = ">" if big_endian else "<"
    out = struct.pack(endian + "HH", tag >> 16, tag & 0xFFFF)
    out += vr.encode("ascii")
    long_vrs = {"OB", "OD", "OF", "OL", "OV", "OW", "SQ", "UC", "UN", "UR", "UT"}
    length_field = 0xFFFFFFFF if undefined else value_len
    if vr in long_vrs:
        out += b"\x00\x00" + struct.pack(endian + "I", length_field)
    else:
        out += struct.pack(endian + "H", length_field & 0xFFFF)
    return out


def fffe_header(tag: int, length: int, *, big_endian: bool = True) -> bytes:
    endian = ">" if big_endian else "<"
    return struct.pack(endian + "HHI", tag >> 16, tag & 0xFFFF, length)


ITEM = 0xFFFEE000
ITEM_DELIM = 0xFFFEE00D
SEQ_DELIM = 0xFFFEE0DD


def uid_element(tag: int, uid: str, *, big_endian: bool = True) -> bytes:
    raw = uid.encode("ascii")
    if len(raw) % 2:
        raw += b"\x00"
    return ev_header(tag, "UI", len(raw), big_endian=big_endian) + raw


def us_element(tag: int, value: int, *, big_endian: bool = True) -> bytes:
    return ev_header(tag, "US", 2, big_endian=big_endian) + struct.pack(
        ">H" if big_endian else "<H", value
    )


def cs_element(tag: int, value: str, *, big_endian: bool = True) -> bytes:
    raw = value.encode("ascii")
    if len(raw) % 2:
        raw += b" "
    return ev_header(tag, "CS", len(raw), big_endian=big_endian) + raw


def is_element(tag: int, value: int, *, big_endian: bool = True) -> bytes:
    raw = str(value).encode("ascii")
    if len(raw) % 2:
        raw += b" "
    return ev_header(tag, "IS", len(raw), big_endian=big_endian) + raw


def minimal_valid_be_dataset(*, sop_class: str, sop_instance: str,
                             rows: int = 4, columns: int = 4, frames: int = 1,
                             pixel_bytes: bytes | None = None,
                             extra: bytes = b"") -> bytes:
    """Build a structurally valid small Explicit VR Big Endian dataset."""
    n = rows * columns * frames
    if pixel_bytes is None:
        vals = pixel_pattern(n, 0)
        pixel_bytes = vals.astype(">u2").tobytes()
    out = b""
    out += uid_element(0x00080016, sop_class)
    out += uid_element(0x00080018, sop_instance)
    out += cs_element(0x00280004, "MONOCHROME2")
    out += us_element(0x00280002, 1)
    out += us_element(0x00280010, rows)
    out += us_element(0x00280011, columns)
    out += is_element(0x00280008, frames)
    out += us_element(0x00280100, 16)
    out += us_element(0x00280103, 0)
    out += extra
    out += ev_header(0x7FE00010, "OW", len(pixel_bytes)) + pixel_bytes
    return out
