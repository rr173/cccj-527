"""Optional C-STORE forwarding mode for the pynetdicom gateway.

The gateway terminates the legacy acquisition device's association
(Explicit VR Big Endian Secondary Capture images), streams each complete
object through the validating byte-order converter in
:mod:`pynetdicom.apps.forwardscp.streaming`, and forwards the result to a
configured target archive as Explicit VR Little Endian.

The acquisition device only receives a success C-STORE response after the
target archive has confirmed the forwarded request.  Any verification
failure, archive rejection or pre-confirmation disconnect results in a
non-success response on the original connection, while the original
association stays usable for subsequent objects.

Memory design
-------------
Reception uses pynetdicom's chunked dataset spooling
(``STORE_RECV_CHUNKED_DATASET``): the raw encoded dataset is written to a
temporary file as P-DATA fragments arrive instead of being decoded into a
:class:`pydicom.dataset.Dataset`.  Conversion is a bounded-buffer streaming
transform to a second temporary file, which is then sent with chunked
dataset transmission (``STORE_SEND_CHUNKED_DATASET``).  Only a few hundred
KiB of buffers are resident per concurrent upload.
"""

from __future__ import annotations

import atexit
import logging
import os
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydicom.dataset import Dataset
from pydicom.uid import (
    ExplicitVRBigEndian,
    ExplicitVRLittleEndian,
    ImplicitVRLittleEndian,
    SecondaryCaptureImageStorage,
)

from pynetdicom import AE, evt, _config
from pynetdicom.apps.forwardscp.streaming import (
    ForwardingDatasetError,
    IdentityMismatchError,
    PixelLengthError,
    StructureError,
    TruncatedDatasetError,
    UnsupportedDatasetError,
    convert_dicom_file,
)

LOGGER = logging.getLogger("pynetdicom.apps.forwardscp")

# DIMSE C-STORE status codes.
STATUS_SUCCESS = 0x0000
STATUS_CANNOT_UNDERSTAND = 0xC000
STATUS_DATASET_DOES_NOT_MATCH_SOP_CLASS = 0xA900
STATUS_SOP_CLASS_NOT_SUPPORTED = 0x0122
STATUS_OUT_OF_RESOURCES = 0xA700

#: Maximum length of the DIMSE Error Comment element (VR LO, 64 chars).
MAX_ERROR_COMMENT = 64

#: Maximum number of not-yet-sent P-DATA primitives allowed in an outbound
#: association's DUL outgoing queue before the producer blocks.  Each
#: primitive carries at most ~max_pdu bytes (~16 KiB by default), so this
#: caps queued fragment memory at a few hundred KiB per upload instead of
#: buffering the whole (tens of MiB) message in pynetdicom's unbounded
#: ``to_provider_queue``.
MAX_QUEUED_PDUS = 6


def install_send_backpressure(assoc: Any, max_queued: int = MAX_QUEUED_PDUS) -> None:
    """Bound the outbound DUL queue for ``assoc`` with producer backpressure.

    pynetdicom's ``DIMSEServiceProvider.send_msg`` enqueues every encoded
    P-DATA fragment via ``DULServiceProvider.send_pdu`` into an unbounded
    queue that the DUL reactor drains one PDU per loop.  When sending a
    large file-backed dataset through the chunked path the producer can
    enqueue the entire message before the socket sender catches up, which
    would resident-buffer the whole pixel dataset in the gateway process.

    This wraps the association's ``send_pdu`` so the calling (handler)
    thread blocks while the queue is deeper than ``max_queued``; the DUL
    reactor thread keeps draining and sending, giving end-to-end flow
    control all the way back to the streaming file reader.
    """
    dul = assoc.dul
    queue = dul.to_provider_queue
    original_send_pdu = dul.send_pdu

    def bounded_send_pdu(primitive: Any) -> None:
        while queue.qsize() >= max_queued:
            if not assoc.is_established:
                raise ConnectionError(
                    "outbound association closed while applying send backpressure"
                )
            time.sleep(0.002)
        original_send_pdu(primitive)

    # Instance attribute shadows the bound class method; callers invoke it
    # with a single ``primitive`` argument.
    dul.send_pdu = bounded_send_pdu


@dataclass(frozen=True)
class TargetConfig:
    """Configuration of the upstream target archive."""

    host: str
    port: int
    #: Called AE Title of the target archive.
    ae_title: str = "ARCHIVE"
    #: Calling AE Title used by the gateway's SCU associations.
    scu_ae_title: str = "FWD_SCU"
    acse_timeout: float = 30.0
    dimse_timeout: float = 120.0
    network_timeout: float = 30.0
    max_pdu: int = 16382


@dataclass(frozen=True)
class GatewayConfig:
    """Configuration of the forwarding ingress."""

    listen_host: str = "0.0.0.0"
    listen_port: int = 11112
    #: Our SCP AE Title advertised to the acquisition devices.
    ae_title: str = "FWD_SCP"
    target: TargetConfig | None = None
    #: Directory for the per-object conversion temp files (None -> system temp).
    temp_dir: str | None = None
    acse_timeout: float = 30.0
    dimse_timeout: float = 120.0
    network_timeout: float = 30.0
    max_pdu: int = 16382
    #: Source transfer syntax accepted from the legacy acquisition device.
    source_transfer_syntax: str = str(ExplicitVRBigEndian)


def failure_status(code: int, reason: str) -> Dataset:
    """Build a C-STORE handler return value carrying ``code`` and a comment."""
    ds = Dataset()
    ds.Status = code
    comment = reason if len(reason) <= MAX_ERROR_COMMENT else reason[: MAX_ERROR_COMMENT - 1] + "~"
    ds.ErrorComment = comment
    return ds


class ForwardingGateway:
    """The C-STORE byte-order forwarding service.

    Parameters
    ----------
    config
        Gateway and target configuration.
    """

    def __init__(self, config: GatewayConfig) -> None:
        if config.target is None:
            raise ValueError("GatewayConfig.target must be configured")
        self.config = config
        self._ae: AE | None = None
        self._server: Any = None
        self._temp_lock = threading.Lock()
        # Track temp files so an unexpected shutdown can clean them best-effort.
        self._temp_files: set[str] = set()
        atexit.register(self._cleanup_all_temp)
        # Streaming spooling is required for the memory-bounded path and is
        # read dynamically by pynetdicom at message decode/send time.
        _config.STORE_RECV_CHUNKED_DATASET = True
        _config.STORE_SEND_CHUNKED_DATASET = True

    # -- lifecycle ---------------------------------------------------------

    def start(self, block: bool = True) -> Any | None:
        """Start the ingress SCP.

        With ``block=True`` (default) runs the accept loop forever in the
        calling thread.  With ``block=False`` starts the threaded server in a
        background thread and returns the
        :class:`~pynetdicom.transport.ThreadedAssociationServer`.
        """
        # Enable streaming spooling for both receive and send paths.  These
        # are read dynamically by pynetdicom, so setting them here is enough.
        _config.STORE_RECV_CHUNKED_DATASET = True
        _config.STORE_SEND_CHUNKED_DATASET = True

        cfg = self.config
        ae = AE(ae_title=cfg.ae_title)
        ae.maximum_pdu_size = cfg.max_pdu
        ae.acse_timeout = cfg.acse_timeout
        ae.dimse_timeout = cfg.dimse_timeout
        ae.network_timeout = cfg.network_timeout

        # The legacy instrument offers Explicit VR Big Endian for the
        # Secondary Capture Image Storage SOP Class.
        ae.add_supported_context(
            SecondaryCaptureImageStorage,
            [ExplicitVRBigEndian],
        )
        # C-ECHO is offered on the uncompressed transfer syntaxes so that
        # operators/testers can liveness-check the ingress.
        from pynetdicom import VerificationPresentationContexts

        for cx in VerificationPresentationContexts:
            ae.add_supported_context(
                cx.abstract_syntax,
                [
                    ImplicitVRLittleEndian,
                    ExplicitVRLittleEndian,
                    ExplicitVRBigEndian,
                ],
            )

        handler = make_store_handler(self)
        echo_handler = make_echo_handler()
        evt_handlers = [
            (evt.EVT_C_STORE, handler),
            (evt.EVT_C_ECHO, echo_handler),
        ]
        self._ae = ae

        if block:
            LOGGER.info(
                "C-STORE forwarding gateway listening on %s:%s as %s; "
                "forwarding Explicit VR Big Endian Secondary Capture to "
                "%s:%s (%s) as Explicit VR Little Endian",
                cfg.listen_host,
                cfg.listen_port,
                cfg.ae_title,
                cfg.target.host,
                cfg.target.port,
                cfg.target.ae_title,
            )
            ae.start_server(
                (cfg.listen_host, cfg.listen_port),
                evt_handlers=evt_handlers,
            )
            return None

        self._server = ae.start_server(
            (cfg.listen_host, cfg.listen_port),
            block=False,
            evt_handlers=evt_handlers,
        )
        LOGGER.info(
            "C-STORE forwarding gateway started on %s:%s (non-blocking)",
            cfg.listen_host,
            cfg.listen_port,
        )
        return self._server

    def shutdown(self) -> None:
        """Stop a non-blocking server and remove leftover temp files."""
        server = self._server
        if server is not None:
            try:
                server.shutdown()
            except Exception:  # pragma: no cover - best effort
                LOGGER.exception("error while shutting down forwarding server")
            self._server = None
        self._cleanup_all_temp()

    # -- temp file bookkeeping --------------------------------------------

    def new_temp_path(self, suffix: str = ".dcm") -> str:
        fd, path = tempfile.mkstemp(
            prefix="fwd-le-", suffix=suffix, dir=self.config.temp_dir
        )
        os.close(fd)
        with self._temp_lock:
            self._temp_files.add(path)
        return path

    def discard_temp(self, path: str | None) -> None:
        if not path:
            return
        with self._temp_lock:
            self._temp_files.discard(path)
        try:
            os.unlink(path)
        except OSError:
            pass

    def _cleanup_all_temp(self) -> None:
        with self._temp_lock:
            paths = list(self._temp_files)
            self._temp_files.clear()
        for path in paths:
            try:
                os.unlink(path)
            except OSError:
                pass

    # -- core per-request processing --------------------------------------

    def handle_store(self, event: evt.Event) -> Dataset | int:
        """EVT_C_STORE handler: verify, convert, forward, relay result."""
        cfg = self.config
        target = cfg.target
        assert target is not None

        request = event.request
        cmd_class = str(getattr(request, "AffectedSOPClassUID", "") or "")
        cmd_instance = str(getattr(request, "AffectedSOPInstanceUID", "") or "")

        context = getattr(event, "context", None)
        src_ts = getattr(context, "transfer_syntax", None)
        src_endian_be = True
        if src_ts is not None:
            # UID objects expose is_little_endian/is_implicit_VR.
            src_endian_be = not bool(getattr(src_ts, "is_little_endian", False))
            if getattr(src_ts, "is_implicit_VR", False):
                LOGGER.error(
                    "C-STORE request used Implicit VR (%s); this mode only "
                    "accepts Explicit VR Big Endian",
                    src_ts,
                )
                return failure_status(
                    STATUS_CANNOT_UNDERSTAND, "implicit VR not supported"
                )
            if not src_endian_be:
                # The ingress context is BE-only, so this cannot normally
                # happen; keep the converter correct if contexts are widened.
                LOGGER.info("received Explicit VR Little Endian dataset")

        src_path = str(event.dataset_path)
        dst_path = self.new_temp_path()

        # 1) Fully parse + validate + convert BEFORE any outbound request.
        #    A bad object therefore never produces a C-STORE request toward
        #    the archive.
        try:
            info = convert_dicom_file(
                src_path,
                dst_path,
                source_big_endian=src_endian_be,
                expected_sop_class_uid=cmd_class or None,
                expected_sop_instance_uid=cmd_instance or None,
            )
        except IdentityMismatchError as exc:
            LOGGER.error(
                "Rejecting C-STORE (MessageID=%s, SOP=%s): identity mismatch: %s",
                getattr(request, "MessageID", "?"),
                cmd_instance,
                exc,
            )
            return failure_status(
                STATUS_DATASET_DOES_NOT_MATCH_SOP_CLASS,
                f"{exc.code}: {exc}",
            )
        except ForwardingDatasetError as exc:
            LOGGER.error(
                "Rejecting C-STORE (MessageID=%s, SOPClass=%s, Instance=%s): "
                "dataset verification failed [%s]: %s",
                getattr(request, "MessageID", "?"),
                cmd_class,
                cmd_instance,
                exc.code,
                exc,
            )
            return failure_status(STATUS_CANNOT_UNDERSTAND, f"{exc.code}: {exc}")
        except Exception as exc:  # defensive: never crash the association loop
            LOGGER.exception(
                "Unexpected failure while verifying/converting C-STORE "
                "(Instance=%s): %s",
                cmd_instance,
                exc,
            )
            return failure_status(
                STATUS_CANNOT_UNDERSTAND, f"INTERNAL_ERROR: {type(exc).__name__}: {exc}"
            )

        LOGGER.info(
            "Verified and converted %s (%s) frames=%s pixels=%d bytes "
            "(rows=%s cols=%s bits=%s photo=%s); forwarding to archive %s:%s",
            info.sop_class_uid,
            info.sop_instance_uid,
            info.number_of_frames,
            info.pixel_data_length or 0,
            info.rows,
            info.columns,
            info.bits_allocated,
            info.photometric_interpretation,
            target.host,
            target.port,
        )

        # 2) Forward the converted Explicit VR Little Endian file to the
        #    configured archive over a fresh association.  Each upload gets
        #    its own association so concurrent acquisitions overlap.
        scu = AE(ae_title=target.scu_ae_title)
        scu.maximum_pdu_size = target.max_pdu
        scu.acse_timeout = target.acse_timeout
        scu.dimse_timeout = target.dimse_timeout
        scu.network_timeout = target.network_timeout
        scu.add_requested_context(
            SecondaryCaptureImageStorage,
            [ExplicitVRLittleEndian],
        )

        assoc = None
        try:
            try:
                assoc = scu.associate(
                    target.host,
                    target.port,
                    ae_title=target.ae_title,
                    max_pdu=target.max_pdu,
                )
            except Exception as exc:
                LOGGER.error(
                    "Failed to connect to target archive %s:%s (%s): %s",
                    target.host,
                    target.port,
                    target.ae_title,
                    exc,
                )
                return failure_status(
                    STATUS_OUT_OF_RESOURCES,
                    f"archive connection failed: {type(exc).__name__}",
                )

            if not assoc.is_established:
                LOGGER.error(
                    "Target archive %s:%s (%s) rejected the association "
                    "(rejected=%s); object %s not forwarded",
                    target.host,
                    target.port,
                    target.ae_title,
                    getattr(assoc, "rejected", None),
                    info.sop_instance_uid,
                )
                return failure_status(
                    STATUS_SOP_CLASS_NOT_SUPPORTED,
                    "archive rejected association",
                )

            # Cap the DUL outgoing queue so the large converted dataset is
            # streamed with backpressure instead of being fully buffered.
            install_send_backpressure(assoc)

            try:
                rsp_status = assoc.send_c_store(Path(dst_path), msg_id=1)
            except Exception as exc:
                LOGGER.exception(
                    "Error sending converted C-STORE to archive for %s: %s",
                    info.sop_instance_uid,
                    exc,
                )
                return failure_status(
                    STATUS_CANNOT_UNDERSTAND,
                    f"forward send failed: {type(exc).__name__}",
                )

            if rsp_status is None or "Status" not in rsp_status:
                LOGGER.error(
                    "Archive did not return a C-STORE confirmation for %s "
                    "(timeout/abort/disconnect before confirmation)",
                    info.sop_instance_uid,
                )
                return failure_status(
                    STATUS_CANNOT_UNDERSTAND, "archive no confirmation"
                )

            archive_code = int(rsp_status.Status)
            archive_comment = getattr(rsp_status, "ErrorComment", None)
            if archive_code == STATUS_SUCCESS:
                LOGGER.info(
                    "Archive confirmed C-STORE success for %s (status 0x%04X); "
                    "relaying success to acquisition device",
                    info.sop_instance_uid,
                    archive_code,
                )
                return STATUS_SUCCESS

            LOGGER.error(
                "Archive rejected C-STORE for %s with status 0x%04X%s; "
                "relaying non-success to acquisition device",
                info.sop_instance_uid,
                archive_code,
                f" comment={archive_comment!r}" if archive_comment else "",
            )
            # Relay the archive's own failure/warning code (always != 0x0000
            # here) so the acquisition sees a non-success response.
            return failure_status(
                archive_code if archive_code in _VALID_CODES else STATUS_CANNOT_UNDERSTAND,
                f"archive status 0x{archive_code:04X}"
                + (f": {archive_comment}" if archive_comment else ""),
            )
        finally:
            # Single cleanup point for the outbound association and the
            # converted temp file.  Branch returns above still run this.
            if assoc is not None:
                if assoc.is_established:
                    self._safe_release(assoc)
                else:
                    self._safe_abort(assoc)
            self.discard_temp(dst_path)

    @staticmethod
    def _safe_release(assoc: Any) -> None:
        try:
            if assoc.is_established:
                assoc.release()
        except Exception:  # pragma: no cover - best effort cleanup
            try:
                assoc.abort()
            except Exception:
                pass

    @staticmethod
    def _safe_abort(assoc: Any) -> None:
        try:
            assoc.abort()
        except Exception:  # pragma: no cover - best effort cleanup
            pass


# Status codes pynetdicom considers valid for C-STORE responses; any nonzero
# code is a non-success for the acquisition regardless.
_VALID_CODES = frozenset(
    {
        0x0000,
        0x0117,
        0x0122,
        0x0124,
        0x0210,
        0x0211,
        0x0212,
        0xA700,
        0xA701,
        0xA702,
        0xA900,
        0xB000,
        0xB006,
        0xB007,
        0xC000,
        0xC001,
        0xC002,
        0xC211,
    }
)


def make_store_handler(gateway: ForwardingGateway):
    """Return an ``evt.EVT_C_STORE`` handler bound to ``gateway``."""

    def handle_store(event: evt.Event) -> Dataset | int:
        return gateway.handle_store(event)

    handle_store.__name__ = "forwarding_handle_c_store"
    return handle_store


def make_echo_handler():
    """Return a simple ``evt.EVT_C_ECHO`` handler that always succeeds."""

    def handle_echo(event: evt.Event) -> int:
        LOGGER.debug("C-ECHO from %s", getattr(event.assoc, "remote", {}))
        return STATUS_SUCCESS

    handle_echo.__name__ = "forwarding_handle_echo"
    return handle_echo


# Module-level convenience for users who already run their own AE:
#
#   from pynetdicom.apps.forwardscp.forwarder import (
#       GatewayConfig, TargetConfig, ForwardingGateway)
#   gw = ForwardingGateway(GatewayConfig(target=TargetConfig(...)))
#   gw.start()  # blocking
#
# Or bind :func:`forward_c_store_event` directly to an existing AE.


def forward_c_store_event(event: evt.Event, config: GatewayConfig) -> Dataset | int:
    """Handle an EVT_C_STORE event using a standalone :class:`ForwardingGateway`.

    This creates a transient gateway (no server) whose only job is the
    verify/convert/forward step; useful when embedding the mode into an
    existing pynetdicom ``AE``.
    """
    gateway = ForwardingGateway(config)
    return gateway.handle_store(event)
