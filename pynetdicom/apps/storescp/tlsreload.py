"""Runtime-reloadable mutual TLS support for the storescp application.

When enabled, devices are identified by their TLS client certificate rather
than by their Calling AE Title (which multiple devices may share):

* the client certificate must verify against the set of permitted device
  certificates during the TLS handshake, and
* the certificate's SHA-256 fingerprint must be present in the *current*
  allowlist both when an association is requested and when each C-STORE
  request is handled.

The active configuration (server certificate, private key and permitted
device certificates) can be replaced while the server keeps listening on
the same address using :meth:`TLSConfigManager.update`. The new material
is validated completely and then applied atomically; if validation fails
(for example because the new server certificate and private key don't
match) the whole update is rejected and the previous configuration —
server certificate and device permissions — remains in effect.
"""

from __future__ import annotations

import hashlib
import logging
import re
import ssl
import threading
import time
from typing import TYPE_CHECKING, NamedTuple

if TYPE_CHECKING:  # pragma: no cover
    from collections.abc import Callable
    from typing import Any

    from pynetdicom.association import Association
    from pynetdicom.events import Event
    from pynetdicom.transport import AssociationServer


# C-STORE failure status "Refused: Not Authorised" (PS3.7 Annex C,
# PS3.4 Annex B.2.3); answered to devices that are not (or no longer)
# permitted to send
STATUS_NOT_AUTHORISED = 0x0124

# A-ASSOCIATE-RJ (result, source, diagnostic): permanent rejection by the
# DICOM UL service-user, no reason given
ASSOCIATE_REJECT_RSD = (0x01, 0x01, 0x01)

_PEM_CERT_BLOCK = re.compile(
    rb"-----BEGIN CERTIFICATE-----[^-]+-----END CERTIFICATE-----"
)

# Disable session tickets so every new TLS connection performs a full
# handshake and client certificates are always verified against the
# *current* trust store
_OP_NO_TICKET = getattr(ssl, "OP_NO_TICKET", 0)


class TLSConfigError(Exception):
    """Raised when TLS configuration material fails validation."""


def certificate_fingerprint(der: bytes) -> str:
    """Return the SHA-256 fingerprint of a DER encoded X.509 certificate."""
    return hashlib.sha256(der).hexdigest()


def _pem_blocks(data: bytes, path: str) -> list[bytes]:
    """Return the PEM certificate blocks found in *data*."""
    blocks = _PEM_CERT_BLOCK.findall(data)
    if not blocks:
        raise TLSConfigError(f"No PEM encoded certificates found in '{path}'")

    return blocks


def _pem_certificates(data: bytes, path: str) -> list[bytes]:
    """Return the DER encodings of every PEM certificate in *data*."""
    ders = []
    for block in _pem_blocks(data, path):
        try:
            ders.append(ssl.PEM_cert_to_DER_cert(block.decode("ascii")))
        except (UnicodeDecodeError, ValueError) as exc:
            raise TLSConfigError(f"Invalid PEM certificate in '{path}': {exc}") from exc

    return ders


def _read_file(path: str, description: str) -> bytes:
    try:
        with open(path, "rb") as fp:
            return fp.read()
    except OSError as exc:
        raise TLSConfigError(
            f"Unable to read the {description} '{path}': {exc}"
        ) from exc


def load_device_certificates(path: str) -> tuple[str, frozenset[str]]:
    """Load a PEM bundle of permitted device certificates from *path*.

    Returns
    -------
    tuple[str, frozenset[str]]
        The PEM text, suitable for
        :meth:`ssl.SSLContext.load_verify_locations`, and the SHA-256
        fingerprint of every certificate in the bundle.

    Raises
    ------
    TLSConfigError
        If the file cannot be read or contains no decodable certificates.
    """
    data = _read_file(path, "device certificates file")
    blocks = _pem_blocks(data, path)
    fingerprints = frozenset(
        certificate_fingerprint(der) for der in _pem_certificates(data, path)
    )
    # Rebuild the bundle from the validated blocks so any surrounding
    #   junk (BOM, comments, ...) is dropped
    pem_bundle = "\n".join(block.decode("ascii") for block in blocks)

    return pem_bundle, fingerprints


class TLSMaterial(NamedTuple):
    """A validated, internally consistent TLS configuration."""

    context: ssl.SSLContext
    """The server-side SSLContext to wrap newly accepted connections with."""
    allowlist: frozenset[str]
    """SHA-256 fingerprints of the permitted device certificates."""
    server_certificate: str
    """SHA-256 fingerprint of the server certificate."""


def build_tls_material(
    certfile: str, keyfile: str, device_certs_file: str
) -> TLSMaterial:
    """Build and fully validate a new :class:`TLSMaterial`.

    Nothing is applied by this function: it either returns a complete,
    validated configuration or raises.

    Raises
    ------
    TLSConfigError
        If any file is missing or invalid, if the device certificate
        bundle contains no certificates, or if the server certificate
        and private key don't match.
    """
    pem_bundle, allowlist = load_device_certificates(device_certs_file)
    server_fingerprint = certificate_fingerprint(
        _pem_certificates(_read_file(certfile, "server certificate file"), certfile)[0]
    )

    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    # Require and verify client certificates
    context.verify_mode = ssl.CERT_REQUIRED
    context.options |= _OP_NO_TICKET
    try:
        # Raises ssl.SSLError if the private key doesn't match the
        # certificate ([X509: KEY_VALUES_MISMATCH])
        context.load_cert_chain(certfile=certfile, keyfile=keyfile)
        # Trust exactly the permitted device certificates
        context.load_verify_locations(cadata=pem_bundle)
    except (OSError, ssl.SSLError) as exc:
        raise TLSConfigError(
            "Invalid server certificate, private key or device " f"certificates: {exc}"
        ) from exc

    return TLSMaterial(context, allowlist, server_fingerprint)


class TLSConfigManager:
    """Owns the active TLS configuration of a running server.

    Reads (by the server's accept loop and by the event handlers) are
    lock-free; :meth:`update` validates the new material and then swaps it
    in atomically, so an in-progress update never disturbs established
    associations or connections that are being accepted.
    """

    def __init__(self, material: TLSMaterial) -> None:
        self._lock = threading.Lock()
        self._material = material
        self._servers: list[AssociationServer] = []

    @classmethod
    def from_files(
        cls, certfile: str, keyfile: str, device_certs_file: str
    ) -> TLSConfigManager:
        """Create a manager, validating the initial configuration.

        Raises
        ------
        TLSConfigError
            If the initial configuration is invalid.
        """
        return cls(build_tls_material(certfile, keyfile, device_certs_file))

    @property
    def material(self) -> TLSMaterial:
        """The currently active TLS configuration."""
        return self._material

    @property
    def ssl_context(self) -> ssl.SSLContext:
        """The SSLContext to use for newly accepted connections."""
        return self._material.context

    @property
    def allowlist(self) -> frozenset[str]:
        """SHA-256 fingerprints of the currently permitted devices."""
        return self._material.allowlist

    def register_server(self, server: AssociationServer) -> None:
        """Make *server*'s newly accepted connections follow this manager."""
        with self._lock:
            if server not in self._servers:
                self._servers.append(server)
            server.ssl_context = self._material.context

    def update(
        self, certfile: str, keyfile: str, device_certs_file: str
    ) -> TLSMaterial:
        """Atomically replace the active configuration.

        The new server certificate, private key and permitted device
        certificates are fully validated before anything is applied. On
        success, new connections use the new server certificate and the
        new allowlist governs association requests and C-STORE requests;
        established associations and in-progress stores are undisturbed.

        Returns
        -------
        TLSMaterial
            The configuration that is now active.

        Raises
        ------
        TLSConfigError
            If the new material is invalid; the previous configuration —
            server certificate and device permissions — remains in effect
            unchanged.
        """
        with self._lock:
            material = build_tls_material(certfile, keyfile, device_certs_file)
            # Swap the allowlist and the context for new connections
            #   together; established TLS connections keep their already
            #   negotiated sessions
            self._material = material
            for server in self._servers:
                server.ssl_context = material.context

            return material

    def is_allowed(self, der_certificate: bytes | None) -> bool:
        """Return ``True`` if *der_certificate* belongs to a device that is
        permitted to send under the *current* configuration.
        """
        if not der_certificate:
            return False

        return certificate_fingerprint(der_certificate) in self._material.allowlist


def peer_certificate_der(assoc: Association) -> bytes | None:
    """Return the TLS-verified peer certificate of *assoc* as DER bytes.

    Returns ``None`` if the association's connection isn't TLS or the peer
    presented no certificate.
    """
    sock = getattr(assoc.dul, "socket", None)
    tls_socket = getattr(sock, "socket", None)
    if not isinstance(tls_socket, ssl.SSLSocket):
        return None

    try:
        return tls_socket.getpeercert(binary_form=True)
    except (OSError, ValueError, ssl.SSLError):
        return None


def _device_label(der: bytes | None) -> str:
    """Return a short human-readable identifier for a peer certificate."""
    if not der:
        return "no usable client certificate"

    return f"client certificate {certificate_fingerprint(der)[:16]}..."


def handle_assoc_requested(
    event: Event, manager: TLSConfigManager, logger: logging.Logger
) -> None:
    """Reject association requests from devices not in the current allowlist.

    Bound to ``evt.EVT_REQUESTED``. The check uses the allowlist current at
    request time, so a device removed by a completed update cannot establish
    a writable association even over a TLS connection opened before the
    update.
    """
    der = peer_certificate_der(event.assoc)
    if manager.is_allowed(der):
        return

    try:
        remote = f"{event.assoc.requestor.address}:{event.assoc.requestor.port}"
    except ValueError:
        remote = "unknown address"
    logger.warning(
        f"Rejecting association request from {remote}: device with "
        f"{_device_label(der)} is not in the permitted device list"
    )
    # A-ASSOCIATE-RJ: the association is never established, so nothing can
    #   be written over it
    event.assoc.acse.send_reject(*ASSOCIATE_REJECT_RSD)
    # Give the DUL a moment to flush the A-ASSOCIATE-RJ before the
    #   association reactor shuts the connection down
    time.sleep(0.1)


def make_store_handler(
    manager: TLSConfigManager,
    store: Callable[[Event], Any],
    logger: logging.Logger,
) -> Callable[[Event], Any]:
    """Create an ``evt.EVT_C_STORE`` handler that gates *store* on the
    current allowlist.

    The check runs against the allowlist in effect at the moment each
    C-STORE request is handled: stores from devices removed by a completed
    update are refused with status ``0x0124`` (Refused: Not Authorised) and
    never enter *store* (the archive processing), even on associations
    established before the update. Stores that already entered *store*
    before an update run to completion.
    """

    def handle_store(event: Event) -> Any:
        der = peer_certificate_der(event.assoc)
        if not manager.is_allowed(der):
            logger.warning(
                f"Refusing C-STORE request: device with {_device_label(der)} "
                "is not in the permitted device list"
            )
            return STATUS_NOT_AUTHORISED

        return store(event)

    return handle_store
