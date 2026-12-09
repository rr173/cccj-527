"""Memory-bounded streaming Explicit VR byte-order conversion.

The forwarding gateway receives Explicit VR Big Endian datasets and must
hand an equivalent Explicit VR Little Endian dataset to the target archive
without ever loading a whole (potentially 64 MiB+) dataset into memory.

This module walks the encoded byte stream element by element.  It:

* validates the DICOM framing rules that the gateway is required to enforce
  (truncated values, elements crossing item/sequence boundaries, missing
  undefined-length delimiters, pixel byte counts, identity vs. the C-STORE
  command);
* rewrites every element header in Explicit VR Little Endian;
* swaps the byte order of every multi-byte numeric value (US/SS/OW,
  UL/SL/FL/AT/OF/OL, FD/OD/OV/SV/UV) while copying character and byte
  strings verbatim;
* preserves sequence/item structure, item order and the defined/undefined
  length form.

Only uncompressed Explicit VR datasets are supported (the ingress profile is
Explicit VR Big Endian).  ``UN`` and other transfer syntaxes are rejected
explicitly.

The parser uses fixed-size buffers and never retains pixel data or sequence
contents, so per-connection resident memory stays at a few hundred KiB even
for very large PixelData elements.
"""

from __future__ import annotations

import array
import os
import struct
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Callable

from pydicom.filewriter import write_file_meta_info
from pydicom.uid import ExplicitVRLittleEndian, UID

from pynetdicom.dsutils import create_file_meta


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

UNDEFINED_LENGTH = 0xFFFFFFFF

TAG_ITEM = 0xFFFEE000
TAG_ITEM_DELIM = 0xFFFEE00D
TAG_SEQ_DELIM = 0xFFFEE0DD

TAG_META_CLASS = 0x00020002
TAG_META_INSTANCE = 0x00020003
TAG_META_TS = 0x00020010

TAG_SOP_CLASS = 0x00080016
TAG_SOP_INSTANCE = 0x00080018
TAG_NUM_FRAMES = 0x00280008
TAG_SAMPLES_PER_PIXEL = 0x00280002
TAG_PHOTOMETRIC = 0x00280004
TAG_ROWS = 0x00280010
TAG_COLUMNS = 0x00280011
TAG_BITS_ALLOCATED = 0x00280100
TAG_BITS_STORED = 0x00280101
TAG_HIGH_BIT = 0x00280102
TAG_PIXEL_REPRESENTATION = 0x00280103
TAG_PIXEL_DATA = 0x7FE00010

# VRs whose value length field is a 32-bit unsigned integer preceded by two
# reserved bytes (DICOM PS3.5, Explicit VR encoding).
LONG_VRS = frozenset(
    {"OB", "OD", "OF", "OL", "OV", "OW", "SQ", "UC", "UN", "UR", "UT"}
)

# VR -> width (in bytes) of the repeating numeric unit whose endianness must
# be swapped when changing transfer syntax byte order.
#
# Note: AT (Attribute Tag) is a sequence of pairs of US values (group,
# element), so each 2-byte half is swapped independently -- width 2, not 4.
SWAP_WIDTH: dict[str, int] = {
    "US": 2,
    "SS": 2,
    "OW": 2,
    "AT": 2,
    "UL": 4,
    "SL": 4,
    "FL": 4,
    "OF": 4,
    "OL": 4,
    "FD": 8,
    "OD": 8,
    "OV": 8,
    "SV": 8,
    "UV": 8,
}

# Character/string VRs and raw byte VRs whose value octets are copied as-is.
COPY_VRS = frozenset(
    {
        "AE", "AS", "CS", "DA", "DS", "DT", "IS", "LO", "LT", "PN", "SH",
        "ST", "TM", "UC", "UI", "UR", "UT", "OB",
    }
)

KNOWN_VRS = LONG_VRS | frozenset(SWAP_WIDTH) | COPY_VRS

# Tags whose (small) values are needed for identity/profile validation.
_METADATA_TAGS = frozenset(
    {
        TAG_SOP_CLASS,
        TAG_SOP_INSTANCE,
        TAG_NUM_FRAMES,
        TAG_SAMPLES_PER_PIXEL,
        TAG_PHOTOMETRIC,
        TAG_ROWS,
        TAG_COLUMNS,
        TAG_BITS_ALLOCATED,
        TAG_BITS_STORED,
        TAG_HIGH_BIT,
        TAG_PIXEL_REPRESENTATION,
    }
)

# Streaming chunk size.  Must be a multiple of every swap unit width.
CHUNK_SIZE = 64 * 1024


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class ForwardingDatasetError(Exception):
    """Base class for all dataset verification/ conversion failures."""

    #: Short machine-readable reason code used by the service layer.
    code = "DATASET_ERROR"


class TruncatedDatasetError(ForwardingDatasetError):
    """The encoded stream ended before a declared element/container closed."""

    code = "TRUNCATED_DATASET"


class StructureError(ForwardingDatasetError):
    """Framing violates the DICOM item/sequence/element structure."""

    code = "STRUCTURE_ERROR"


class IdentityMismatchError(ForwardingDatasetError):
    """Dataset identity (SOP Class/Instance UID) differs from the C-STORE."""

    code = "IDENTITY_MISMATCH"


class PixelLengthError(ForwardingDatasetError):
    """PixelData byte count disagrees with rows/columns/frames/etc."""

    code = "PIXEL_LENGTH_MISMATCH"


class UnsupportedDatasetError(ForwardingDatasetError):
    """The dataset uses a VR/encoding outside the supported profile."""

    code = "UNSUPPORTED_DATASET"


# ---------------------------------------------------------------------------
# Result metadata
# ---------------------------------------------------------------------------


@dataclass
class ImageInfo:
    """Small validated metadata collected while streaming a dataset."""

    sop_class_uid: str | None = None
    sop_instance_uid: str | None = None
    photometric_interpretation: str | None = None
    samples_per_pixel: int | None = None
    rows: int | None = None
    columns: int | None = None
    bits_allocated: int | None = None
    bits_stored: int | None = None
    high_bit: int | None = None
    pixel_representation: int | None = None
    number_of_frames: int = 1
    pixel_data_length: int | None = None
    source_transfer_syntax: str | None = None


# ---------------------------------------------------------------------------
# Low-level helpers
# ---------------------------------------------------------------------------


def tag_name(tag: int) -> str:
    return f"({tag >> 16:04X},{tag & 0xFFFF:04X})"


def clean_uid(raw: bytes) -> str:
    """Decode a padded UI value (trailing NUL/space padding) to a plain UID."""
    return raw.rstrip(b"\x00 ").decode("ascii", errors="replace").strip()


def swap_units(data: bytes, width: int) -> bytes:
    """Swap the byte order of every fixed-width numeric unit in ``data``."""
    if width <= 1 or not data:
        return data
    if width == 2:
        arr = array.array("H")
    elif width == 4:
        arr = array.array("I")
    elif width == 8:
        arr = array.array("Q")
    else:  # pragma: no cover - guarded by SWAP_WIDTH
        raise ValueError(f"unsupported swap width {width}")
    if arr.itemsize != width:  # pragma: no cover - platform guard
        # Fallback for exotic platforms: reverse each unit with struct.
        fmt = {2: "H", 4: "I", 8: "Q"}[width]
        out = bytearray()
        for off in range(0, len(data), width):
            out += struct.pack("<" + fmt, struct.unpack(">" + fmt, data[off:off + width])[0])
        return bytes(out)
    arr.frombytes(data)
    arr.byteswap()
    return arr.tobytes()


class _Reader:
    """Position-tracking buffered reader with exact-read semantics."""

    __slots__ = ("fp", "pos", "size")

    def __init__(self, fp: BinaryIO) -> None:
        self.fp = fp
        self.pos = fp.tell()
        try:
            self.size: int | None = os.fstat(fp.fileno()).st_size
        except (OSError, AttributeError):
            self.size = None

    def read(self, n: int) -> bytes:
        if n <= 0:
            return b""
        data = self.fp.read(n)
        if not data:
            return b""
        self.pos += len(data)
        return data

    def read_exact(self, n: int, what: str = "data") -> bytes:
        """Read exactly ``n`` bytes or raise :class:`TruncatedDatasetError`."""
        start = self.pos
        parts: list[bytes] = []
        remaining = n
        while remaining > 0:
            chunk = self.fp.read(remaining)
            if not chunk:
                raise TruncatedDatasetError(
                    f"truncated {what} at byte offset {start}: declared {n} "
                    f"byte(s) but the encoded message ended after "
                    f"{self.pos - start} byte(s)"
                )
            parts.append(chunk)
            remaining -= len(chunk)
            self.pos += len(chunk)
        return b"".join(parts)

    def discard(self, n: int, what: str = "data") -> None:
        remaining = n
        while remaining > 0:
            chunk = self.read(min(CHUNK_SIZE, remaining))
            if not chunk:
                raise TruncatedDatasetError(
                    f"truncated {what} at byte offset {self.pos}: {remaining} "
                    f"byte(s) still expected before the end of the element"
                )
            remaining -= len(chunk)

    def seek(self, pos: int) -> None:
        self.fp.seek(pos)
        self.pos = pos

    def at_end(self) -> bool:
        return self.size is not None and self.pos >= self.size


# ---------------------------------------------------------------------------
# Converter
# ---------------------------------------------------------------------------


class _StreamingConverter:
    def __init__(
        self,
        src_fp: BinaryIO,
        dst_fp: BinaryIO,
        *,
        source_big_endian: bool,
        expected_sop_class_uid: str | None,
        expected_sop_instance_uid: str | None,
    ) -> None:
        self.r = _Reader(src_fp)
        self.dst = dst_fp
        self.src_be = bool(source_big_endian)
        self.expected_class = (
            expected_sop_class_uid.strip() if expected_sop_class_uid else None
        )
        self.expected_instance = (
            expected_sop_instance_uid.strip()
            if expected_sop_instance_uid
            else None
        )
        self.info = ImageInfo()
        # Identity UIDs harvested from the source File Meta (when present).
        self._meta_uids: dict[int, str] = {}

    # -- public driver -----------------------------------------------------

    def run(self) -> ImageInfo:
        self._consume_source_meta()
        self._write_destination_meta()

        # The main dataset uses the negotiated (explicit VR) transfer syntax.
        self._transform_dataset(end=None, in_undefined_item=False)

        if not self.r.at_end():
            trailing = self.r.size - self.r.pos if self.r.size is not None else -1
            raise StructureError(
                f"unexpected {trailing} trailing byte(s) after the top-level "
                f"dataset at offset {self.r.pos}"
            )

        self._validate_profile()
        self._validate_identity()
        return self.info

    # -- file meta ---------------------------------------------------------

    def _read_tag(self, big_endian: bool) -> tuple[int, int]:
        raw = self.r.read_exact(4, "element tag")
        if big_endian:
            group, element = struct.unpack(">HH", raw)
        else:
            group, element = struct.unpack("<HH", raw)
        return group, element

    def _read_u16(self, big_endian: bool, what: str = "length") -> int:
        raw = self.r.read_exact(2, what)
        return struct.unpack(">H" if big_endian else "<H", raw)[0]

    def _read_u32(self, big_endian: bool, what: str = "length") -> int:
        raw = self.r.read_exact(4, what)
        return struct.unpack(">I" if big_endian else "<I", raw)[0]

    def _read_vr_and_length(self, tag: int) -> tuple[str, int, int]:
        """Read VR + value length for an explicit VR element.

        Returns ``(vr, length, header_size)``.
        """
        vr_raw = self.r.read_exact(2, f"VR of {tag_name(tag)}")
        try:
            vr = vr_raw.decode("ascii")
        except UnicodeDecodeError as exc:
            raise StructureError(
                f"invalid VR bytes {vr_raw!r} for element {tag_name(tag)} "
                f"at offset {self.r.pos - 6}"
            ) from exc
        if len(vr) != 2 or not all("A" <= ch <= "Z" for ch in vr):
            raise StructureError(
                f"invalid VR {vr_raw!r} for element {tag_name(tag)}"
            )
        if vr in LONG_VRS:
            self.r.read_exact(2, f"reserved bytes after VR {vr}")
            length = self._read_u32(self.src_be, f"value length of {tag_name(tag)}")
            return vr, length, 12
        length = self._read_u16(self.src_be, f"value length of {tag_name(tag)}")
        return vr, length, 8

    def _consume_source_meta(self) -> None:
        """Skip (and harvest UIDs from) the source DICOM File Meta.

        The spooled ingress file is DICOM File Format: 128-byte preamble,
        ``DICM`` and group 0002 File Meta encoded Explicit VR Little Endian.
        A stream that does not start with ``DICM`` is treated as a raw
        dataset and rewound.
        """
        preamble = self.r.read_exact(128, "DICOM preamble")
        magic = self.r.read_exact(4, "DICM prefix")
        if magic != b"DICM":
            # Raw dataset (no File Meta); the first 132 bytes were dataset
            # bytes, so rewind and let the main parser consume them.
            self.r.seek(0)
            return
        if preamble != b"\x00" * 128:
            # Non-zero preamble is legal (other applications may write a
            # comment there); nothing to do.
            pass

        meta_be = False  # File Meta is always Explicit VR Little Endian
        while True:
            if self.r.at_end():
                raise TruncatedDatasetError(
                    "missing File Meta Information elements after the DICM prefix"
                )
            header_start = self.r.pos
            group, element = self._read_tag(meta_be)
            tag = (group << 16) | element
            if group != 0x0002:
                # Main dataset starts here; re-read the tag in the dataset's
                # own byte order.
                self.r.seek(header_start)
                return

            vr_raw = self.r.read_exact(2, f"meta VR of {tag_name(tag)}")
            vr = vr_raw.decode("ascii", errors="replace")
            if vr in LONG_VRS:
                self.r.read_exact(2, f"meta reserved bytes for {tag_name(tag)}")
                length = self._read_u32(meta_be, f"meta length of {tag_name(tag)}")
            else:
                length = self._read_u16(meta_be, f"meta length of {tag_name(tag)}")

            if tag in (TAG_META_CLASS, TAG_META_INSTANCE, TAG_META_TS) and length <= 256:
                raw = self.r.read_exact(length, f"meta value of {tag_name(tag)}")
                value = clean_uid(raw)
                self._meta_uids[tag] = value
                if tag == TAG_META_TS:
                    self.info.source_transfer_syntax = value
            else:
                self.r.discard(length, f"meta value of {tag_name(tag)}")

    def _write_destination_meta(self) -> None:
        class_uid = (
            self.expected_class
            or self._meta_uids.get(TAG_META_CLASS)
            or ""
        )
        instance_uid = (
            self.expected_instance
            or self._meta_uids.get(TAG_META_INSTANCE)
            or ""
        )
        if not class_uid or not instance_uid:
            raise IdentityMismatchError(
                "cannot build output File Meta: SOP Class/Instance UID unknown "
                "(neither C-STORE command nor source File Meta provided them)"
            )
        file_meta = create_file_meta(
            sop_class_uid=UID(class_uid),
            sop_instance_uid=UID(instance_uid),
            transfer_syntax=ExplicitVRLittleEndian,
        )
        self.dst.write(b"\x00" * 128)
        self.dst.write(b"DICM")
        write_file_meta_info(self.dst, file_meta)
        self.dst.flush()

    # -- header output -----------------------------------------------------

    def _write_element_header(self, tag: int, vr: str, length: int) -> None:
        # Output is always Explicit VR Little Endian.
        self.dst.write(struct.pack("<HH", tag >> 16, tag & 0xFFFF))
        self.dst.write(vr.encode("ascii"))
        if vr in LONG_VRS:
            self.dst.write(b"\x00\x00")
            self.dst.write(struct.pack("<I", length))
        else:
            if length > 0xFFFF:
                raise StructureError(
                    f"short-form VR {vr} for {tag_name(tag)} has length {length} "
                    f"exceeding 65535"
                )
            self.dst.write(struct.pack("<H", length))

    def _write_fffe_header(self, tag: int, length: int) -> None:
        self.dst.write(struct.pack("<HHI", tag >> 16, tag & 0xFFFF, length))

    def _read_fffe_header(self) -> tuple[int, int]:
        """Read an Item/Delimitation header (tag + 32-bit length, no VR)."""
        raw = self.r.read_exact(8, "Item/Delimitation header")
        if self.src_be:
            group, element, length = struct.unpack(">HHI", raw)
        else:
            group, element, length = struct.unpack("<HHI", raw)
        return (group << 16) | element, length

    # -- dataset recursion -------------------------------------------------

    def _transform_dataset(
        self, end: int | None, *, in_undefined_item: bool = False
    ) -> None:
        """Transform one dataset level.

        Parameters
        ----------
        end
            Absolute offset at which this dataset level's content ends for a
            defined-length item.  ``None`` for the top-level dataset and for
            undefined-length item content terminated by an Item Delimitation
            Item (which is consumed and written by this method).
        in_undefined_item
            When ``True`` and ``end is None``, reaching EOF without an Item
            Delimitation Item is a structural error (missing end marker).
        """
        r = self.r
        while True:
            if end is not None:
                if r.pos >= end:
                    return
                if end - r.pos < 8:
                    raise TruncatedDatasetError(
                        f"dataset inside a defined-length item is truncated: "
                        f"{end - r.pos} byte(s) remain before the item boundary "
                        f"at offset {end}"
                    )
            elif r.at_end():
                if in_undefined_item:
                    raise StructureError(
                        "undefined-length Item (FFFE,E000) reached end of "
                        "dataset without its Item Delimitation Item "
                        "(FFFE,E00D); missing undefined-length end marker"
                    )
                return

            header_start = r.pos
            group, element = self._read_tag(self.src_be)
            tag = (group << 16) | element

            # Item / delimiter tags use the 8-byte tag+length framing with
            # no VR field.
            if group == 0xFFFE:
                length = self._read_u32(
                    self.src_be, f"length of delimiter tag {tag_name(tag)}"
                )
                if tag == TAG_ITEM_DELIM:
                    if end is not None:
                        raise StructureError(
                            "Item Delimitation Item encountered inside a "
                            "defined-length item"
                        )
                    if length != 0:
                        raise StructureError(
                            f"Item Delimitation Item {tag_name(tag)} has "
                            f"non-zero length {length}"
                        )
                    self._write_fffe_header(TAG_ITEM_DELIM, 0)
                    return
                if tag == TAG_SEQ_DELIM:
                    raise StructureError(
                        "Sequence Delimitation Item encountered outside a "
                        "sequence value"
                    )
                if tag == TAG_ITEM:
                    raise StructureError(
                        "Item start tag (FFFE,E000) encountered outside a "
                        "sequence value"
                    )
                raise StructureError(
                    f"unexpected delimiter tag {tag_name(tag)} at offset "
                    f"{header_start}"
                )

            vr, length, _header_size = self._read_vr_and_length(tag)

            if vr == "UN":
                raise UnsupportedDatasetError(
                    f"VR UN (Unknown) at {tag_name(tag)} is not supported by "
                    f"the forwarding mode"
                )
            if vr not in KNOWN_VRS:
                raise UnsupportedDatasetError(
                    f"unsupported Explicit VR {vr!r} at {tag_name(tag)}"
                )
            if length == UNDEFINED_LENGTH and vr != "SQ":
                raise UnsupportedDatasetError(
                    f"undefined length on non-sequence element {tag_name(tag)} "
                    f"({vr}) is not supported: the gateway only accepts native "
                    f"uncompressed values with defined length (undefined length "
                    f"is reserved for sequences or encapsulated data)"
                )

            value_start = r.pos
            value_end = value_start + length
            if end is not None and value_end > end:
                raise StructureError(
                    f"element {tag_name(tag)} ({vr}) at byte offset "
                    f"{header_start} declares a value length of {length} but "
                    f"its owning item/sequence only has {end - value_start} "
                    f"byte(s) left (element would end at {value_end}, "
                    f"container boundary at {end}); element crosses its "
                    f"owning item boundary"
                )

            # Emit the converted header.  Total encoded sizes are invariant
            # under the endian conversion (same header layouts and value
            # widths), so the declared length carries over unchanged.
            self._write_element_header(tag, vr, length)

            if vr == "SQ":
                self._transform_sequence(length)
            elif tag in _METADATA_TAGS:
                self._transform_metadata_element(tag, vr, length)
            elif tag == TAG_PIXEL_DATA:
                if vr != "OW":
                    raise UnsupportedDatasetError(
                        f"PixelData (7FE0,0010) uses VR {vr}; only native "
                        f"uncompressed OW pixel data is supported"
                    )
                self.info.pixel_data_length = length
                self._copy_value(length, 2, tag)
            else:
                width = SWAP_WIDTH.get(vr, 1)
                self._copy_value(length, width, tag)

            if end is not None and r.pos > end:
                raise StructureError(
                    f"element {tag_name(tag)} overran its container boundary"
                )

    def _transform_sequence(self, length: int) -> None:
        """Transform the value of an SQ element (items + delimiters)."""
        if length == UNDEFINED_LENGTH:
            while True:
                if self.r.at_end():
                    raise StructureError(
                        "undefined-length Sequence (SQ) reached end of dataset "
                        "without its Sequence Delimitation Item (FFFE,E0DD); "
                        "missing undefined-length end marker"
                    )
                tag, item_len = self._read_fffe_header()
                if tag == TAG_SEQ_DELIM:
                    if item_len != 0:
                        raise StructureError(
                            "Sequence Delimitation Item has non-zero length "
                            f"{item_len}"
                        )
                    self._write_fffe_header(TAG_SEQ_DELIM, 0)
                    return
                if tag != TAG_ITEM:
                    raise StructureError(
                        f"expected Item or Sequence Delimitation in "
                        f"undefined-length sequence but found "
                        f"{tag_name(tag)} at offset {self.r.pos - 8}"
                    )
                self._transform_item(item_len, outer_end=None)
            return

        seq_end = self.r.pos + length
        while self.r.pos < seq_end:
            if seq_end - self.r.pos < 8:
                raise TruncatedDatasetError(
                    "truncated Item header in defined-length sequence: "
                    f"{seq_end - self.r.pos} byte(s) remain before the "
                    f"sequence boundary at {seq_end}"
                )
            tag, item_len = self._read_fffe_header()
            if tag == TAG_SEQ_DELIM:
                raise StructureError(
                    "Sequence Delimitation Item present inside a "
                    "defined-length sequence"
                )
            if tag != TAG_ITEM:
                raise StructureError(
                    f"expected Item in defined-length sequence but found "
                    f"{tag_name(tag)}"
                )
            self._transform_item(item_len, outer_end=seq_end)
        if self.r.pos != seq_end:
            raise StructureError(
                f"defined-length sequence ends at {seq_end} but parser is at "
                f"offset {self.r.pos}"
            )

    def _transform_item(self, item_len: int, outer_end: int | None) -> None:
        if item_len == UNDEFINED_LENGTH:
            # Preserve undefined item length; the item content ends with an
            # Item Delimitation Item consumed by _transform_dataset.
            self._write_fffe_header(TAG_ITEM, UNDEFINED_LENGTH)
            self._transform_dataset(end=None, in_undefined_item=True)
            return

        item_end = self.r.pos + item_len
        if outer_end is not None and item_end > outer_end:
            raise StructureError(
                f"Item (FFFE,E000) declares length {item_len} at offset "
                f"{self.r.pos - 8} and extends beyond its owning sequence "
                f"boundary ({item_end} > {outer_end})"
            )
        self._write_fffe_header(TAG_ITEM, item_len)
        self._transform_dataset(end=item_end)
        if self.r.pos != item_end:
            raise StructureError(
                f"defined-length item ends at {item_end} but parser is at "
                f"offset {self.r.pos}"
            )

    # -- value transformation ----------------------------------------------

    def _copy_value(self, length: int, width: int, tag: int) -> None:
        """Copy ``length`` value octets, swapping units of ``width`` bytes."""
        r = self.r
        carry = b""
        remaining = length
        while remaining > 0:
            chunk = r.read(min(CHUNK_SIZE, remaining))
            if not chunk:
                raise TruncatedDatasetError(
                    f"value of {tag_name(tag)} is truncated: {remaining} "
                    f"byte(s) of its declared {length} byte(s) are missing"
                )
            remaining -= len(chunk)
            data = carry + chunk
            if remaining == 0:
                if width > 1 and len(data) % width != 0:
                    raise StructureError(
                        f"value of {tag_name(tag)} has length {length} which "
                        f"is not a multiple of the {width}-byte numeric unit"
                    )
                self.dst.write(swap_units(data, width) if width > 1 else data)
                carry = b""
            else:
                cut = (len(data) // width) * width if width > 1 else len(data)
                head = data[:cut]
                carry = data[cut:]
                if head:
                    self.dst.write(swap_units(head, width) if width > 1 else head)

    def _transform_metadata_element(self, tag: int, vr: str, length: int) -> None:
        """Read a small identity/profile element, convert and record it."""
        raw = self.r.read_exact(length, f"value of {tag_name(tag)}")
        width = SWAP_WIDTH.get(vr, 1)
        converted = swap_units(raw, width) if width > 1 else raw
        self.dst.write(converted)

        src_be = self.src_be
        if tag == TAG_SOP_CLASS:
            self.info.sop_class_uid = clean_uid(raw)
        elif tag == TAG_SOP_INSTANCE:
            self.info.sop_instance_uid = clean_uid(raw)
        elif tag == TAG_PHOTOMETRIC:
            self.info.photometric_interpretation = clean_uid(raw)  # CS text
        elif tag == TAG_NUM_FRAMES:
            text = raw.rstrip(b"\x00 ").decode("ascii", errors="replace").strip()
            try:
                self.info.number_of_frames = int(text)
            except ValueError as exc:
                raise StructureError(
                    f"NumberOfFrames (0028,0008) value {text!r} is not an "
                    f"integer"
                ) from exc
            if self.info.number_of_frames < 1:
                raise PixelLengthError(
                    f"NumberOfFrames must be >= 1, got {self.info.number_of_frames}"
                )
        elif tag in (TAG_ROWS, TAG_COLUMNS, TAG_SAMPLES_PER_PIXEL,
                     TAG_BITS_ALLOCATED, TAG_BITS_STORED, TAG_HIGH_BIT,
                     TAG_PIXEL_REPRESENTATION):
            if vr not in ("US", "SS"):
                raise UnsupportedDatasetError(
                    f"{tag_name(tag)} has VR {vr}; expected US/SS"
                )
            if length != 2:
                raise StructureError(
                    f"{tag_name(tag)} ({vr}) must have a 2-byte value, "
                    f"got length {length}"
                )
            value = struct.unpack(">H" if src_be else "<H", raw)[0]
            if tag == TAG_ROWS:
                self.info.rows = value
            elif tag == TAG_COLUMNS:
                self.info.columns = value
            elif tag == TAG_SAMPLES_PER_PIXEL:
                self.info.samples_per_pixel = value
            elif tag == TAG_BITS_ALLOCATED:
                self.info.bits_allocated = value
            elif tag == TAG_BITS_STORED:
                self.info.bits_stored = value
            elif tag == TAG_HIGH_BIT:
                self.info.high_bit = value
            elif tag == TAG_PIXEL_REPRESENTATION:
                self.info.pixel_representation = value

    # -- semantic validation ----------------------------------------------

    def _validate_identity(self) -> None:
        if not self.info.sop_class_uid:
            raise IdentityMismatchError(
                "dataset is missing required SOP Class UID (0008,0016)"
            )
        if not self.info.sop_instance_uid:
            raise IdentityMismatchError(
                "dataset is missing required SOP Instance UID (0008,0018)"
            )
        if self.expected_class and self.info.sop_class_uid != self.expected_class:
            raise IdentityMismatchError(
                f"SOP Class UID mismatch: C-STORE command says "
                f"{self.expected_class!r} but dataset (0008,0016) says "
                f"{self.info.sop_class_uid!r}"
            )
        if (
            self.expected_instance
            and self.info.sop_instance_uid != self.expected_instance
        ):
            raise IdentityMismatchError(
                f"SOP Instance UID mismatch: C-STORE command says "
                f"{self.expected_instance!r} but dataset (0008,0018) says "
                f"{self.info.sop_instance_uid!r}"
            )

    def _validate_profile(self) -> None:
        info = self.info
        missing: list[str] = []
        if info.rows is None:
            missing.append("Rows (0028,0010)")
        if info.columns is None:
            missing.append("Columns (0028,0011)")
        if info.samples_per_pixel is None:
            missing.append("SamplesPerPixel (0028,0002)")
        if info.bits_allocated is None:
            missing.append("BitsAllocated (0028,0100)")
        if info.pixel_data_length is None:
            missing.append("PixelData (7FE0,0010)")
        if missing:
            raise StructureError(
                "unsupported Secondary Capture image: missing required "
                f"attribute(s): {', '.join(missing)}"
            )

        if info.photometric_interpretation not in (None, "MONOCHROME2"):
            raise UnsupportedDatasetError(
                f"only MONOCHROME2 is supported, got PhotometricInterpretation="
                f"{info.photometric_interpretation!r}"
            )
        if info.samples_per_pixel != 1:
            raise UnsupportedDatasetError(
                f"only SamplesPerPixel=1 is supported, got "
                f"{info.samples_per_pixel}"
            )
        if info.bits_allocated != 16:
            raise UnsupportedDatasetError(
                f"only 16-bit pixels are supported, got BitsAllocated="
                f"{info.bits_allocated}"
            )
        if info.pixel_representation not in (None, 0):
            raise UnsupportedDatasetError(
                f"only unsigned pixels (PixelRepresentation=0) are supported, "
                f"got {info.pixel_representation}"
            )

        frame_bytes = (
            info.rows
            * info.columns
            * info.samples_per_pixel
            * (info.bits_allocated // 8)
        )
        expected = frame_bytes * info.number_of_frames
        actual = info.pixel_data_length
        if actual != expected:
            raise PixelLengthError(
                f"PixelData byte count {actual} does not match "
                f"Rows={info.rows} * Columns={info.columns} * "
                f"SamplesPerPixel={info.samples_per_pixel} * "
                f"BitsAllocated/8={info.bits_allocated // 8} * "
                f"NumberOfFrames={info.number_of_frames} => expected {expected}"
            )


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def convert_dicom_file(
    src_path: str | os.PathLike[str],
    dst_path: str | os.PathLike[str],
    *,
    source_big_endian: bool = True,
    expected_sop_class_uid: str | None = None,
    expected_sop_instance_uid: str | None = None,
    progress: Callable[[int], None] | None = None,
) -> ImageInfo:
    """Stream-convert a DICOM File Format dataset to Explicit VR Little Endian.

    The source is expected to be a DICOM File Format file as spooled by
    pynetdicom's chunked C-STORE reception (128-byte preamble + ``DICM`` +
    File Meta + dataset).  A raw encoded dataset without File Meta is also
    accepted.

    On any validation/framing failure :class:`ForwardingDatasetError` is
    raised; ``dst_path`` may contain a partial conversion and the caller is
    responsible for removing it.
    """
    src = Path(src_path)
    dst = Path(dst_path)
    with open(src, "rb") as src_fp, open(dst, "wb") as dst_fp:
        converter = _StreamingConverter(
            src_fp,
            dst_fp,
            source_big_endian=source_big_endian,
            expected_sop_class_uid=expected_sop_class_uid,
            expected_sop_instance_uid=expected_sop_instance_uid,
        )
        info = converter.run()
        dst_fp.flush()
        os.fsync(dst_fp.fileno()) if False else None  # fsync unnecessary
        if progress is not None:  # pragma: no cover - hook for callers
            progress(info.pixel_data_length or 0)
        return info
