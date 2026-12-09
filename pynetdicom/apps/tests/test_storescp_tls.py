"""Tests for storescp's runtime-reloadable mutual TLS support.

Covers updating the server certificate, private key and permitted device
certificate list while the SCP keeps listening on the same address:

* new connections see the new server certificate after a successful update;
* devices removed from the permitted list cannot establish new (writable)
  associations and cannot submit new C-STORE requests over associations
  established before the update;
* C-STORE requests that entered archive processing before an update run to
  completion;
* devices that remain permitted are unaffected by updates, on both
  existing and new associations;
* an update whose server certificate and private key don't match is
  rejected as a whole, leaving the previous certificate and permissions
  in effect.
"""

import datetime
import hashlib
import logging
import os
import signal
import socket
import ssl
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pytest

pytest.importorskip("cryptography")

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from pydicom.dataset import Dataset, FileMetaDataset
from pydicom.uid import (
    ExplicitVRLittleEndian,
    ExplicitVRBigEndian,
    ImplicitVRLittleEndian,
    generate_uid,
)

from pynetdicom import AE, evt
from pynetdicom.sop_class import SecondaryCaptureImageStorage, Verification
from pynetdicom.apps.storescp.tlsreload import (
    STATUS_NOT_AUTHORISED,
    TLSConfigError,
    TLSConfigManager,
    build_tls_material,
    handle_assoc_requested,
    load_device_certificates,
    make_store_handler,
    peer_certificate_der,
)
from pynetdicom.tests.encoded_pdu_items import a_associate_rq

APP_AE_TITLE = "TLS_STORESCP"
CALLING_AET = "DEVICE"  # shared by every device in the tests, on purpose
UNCOMPRESSED = [
    ImplicitVRLittleEndian,
    ExplicitVRLittleEndian,
    ExplicitVRBigEndian,
]

LOGGER = logging.getLogger("test.storescp.tls")


# ---------------------------------------------------------------------------
# PKI helpers
# ---------------------------------------------------------------------------


def _generate_self_signed(common_name):
    """Return a (cert, key) pair for a self-signed certificate."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name(
        [
            x509.NameAttribute(NameOID.COMMON_NAME, common_name),
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, "pynetdicom tests"),
        ]
    )
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=30))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    return cert, key


class CertPair:
    """A self-signed certificate and its private key."""

    def __init__(self, common_name):
        self.cert, self.key = _generate_self_signed(common_name)
        self.cert_pem = self.cert.public_bytes(serialization.Encoding.PEM)
        self.key_pem = self.key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
        self.der = self.cert.public_bytes(serialization.Encoding.DER)
        self.fingerprint = hashlib.sha256(self.der).hexdigest()

    def write(self, dirpath, stem):
        """Write ``<stem>.crt`` and ``<stem>.key`` under *dirpath*."""
        cert_path = Path(dirpath) / f"{stem}.crt"
        key_path = Path(dirpath) / f"{stem}.key"
        cert_path.write_bytes(self.cert_pem)
        key_path.write_bytes(self.key_pem)
        return str(cert_path), str(key_path)


@pytest.fixture(scope="session")
def pki(tmp_path_factory):
    """Two server identities and three device identities, generated once."""
    base = tmp_path_factory.mktemp("pki")
    pairs = {
        name: CertPair(cn)
        for name, cn in [
            ("server_a", "storescp-server-a"),
            ("server_b", "storescp-server-b"),
            ("dev1", "device-one"),
            ("dev2", "device-two"),
            ("dev3", "device-three"),
        ]
    }
    paths = {name: pair.write(base, name) for name, pair in pairs.items()}
    return SimpleNamespace(pairs=pairs, paths=paths, dir=str(base))


def write_server_config(dirpath, pki, server, devices):
    """Write ``server.crt``/``server.key``/``devices.pem`` into *dirpath*.

    Returns the three paths; the files may later be overwritten in place to
    exercise runtime updates.
    """
    cert_path, key_path = pki.pairs[server].write(dirpath, "server")
    devices_path = Path(dirpath) / "devices.pem"
    devices_path.write_bytes(b"".join(pki.pairs[d].cert_pem for d in devices))
    return cert_path, key_path, str(devices_path)


def client_context(pki, trust, device=None):
    """A client SSLContext trusting the *trust* server certs, optionally
    presenting the *device* certificate."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.load_verify_locations(
        cadata=b"".join(pki.pairs[name].cert_pem for name in trust).decode("ascii")
    )
    if device is not None:
        cert_path, key_path = pki.paths[device]
        ctx.load_cert_chain(certfile=cert_path, keyfile=key_path)

    return ctx


# ---------------------------------------------------------------------------
# DICOM helpers
# ---------------------------------------------------------------------------


def sc_dataset(instance_uid=None):
    """A minimal uncompressed Secondary Capture dataset."""
    ds = Dataset()
    ds.SOPClassUID = SecondaryCaptureImageStorage
    ds.SOPInstanceUID = instance_uid or generate_uid()
    ds.PatientName = "TLS^RELOAD"
    ds.PatientID = "TLS-1"
    ds.Modality = "OT"
    ds.ConversionType = "WSD"
    ds.Rows = 4
    ds.Columns = 4
    ds.BitsAllocated = 16
    ds.BitsStored = 16
    ds.HighBit = 15
    ds.PixelRepresentation = 0
    ds.SamplesPerPixel = 1
    ds.PhotometricInterpretation = "MONOCHROME2"
    ds.PixelData = bytes(32)
    ds.file_meta = FileMetaDataset()
    ds.file_meta.MediaStorageSOPClassUID = ds.SOPClassUID
    ds.file_meta.MediaStorageSOPInstanceUID = ds.SOPInstanceUID
    ds.file_meta.TransferSyntaxUID = ExplicitVRLittleEndian
    return ds


def make_scu():
    ae = AE(ae_title=CALLING_AET)
    ae.add_requested_context(SecondaryCaptureImageStorage, ExplicitVRLittleEndian)
    ae.acse_timeout = 15
    ae.dimse_timeout = 15
    ae.network_timeout = 15
    return ae


def associate(port, client_ctx, ae=None):
    ae = ae or make_scu()
    return ae.associate(
        "127.0.0.1", port, ae_title=APP_AE_TITLE, tls_args=(client_ctx, None)
    )


def recv_exactly(sock, length):
    data = b""
    while len(data) < length:
        chunk = sock.recv(length - len(data))
        if not chunk:
            raise ConnectionError("connection closed by the peer")
        data += chunk
    return data


def read_pdu_type(sock):
    """Read one PDU from *sock* and return its PDU type byte."""
    header = recv_exactly(sock, 6)
    pdu_length = int.from_bytes(header[2:6], "big")
    recv_exactly(sock, pdu_length)
    return header[0]


def wait_for(predicate, timeout=10.0, interval=0.05):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


class RunningSCP:
    """An in-process SCP equivalent to the storescp app with TLS enabled."""

    def __init__(self, manager, store):
        self.manager = manager
        self.ae = AE(ae_title=APP_AE_TITLE)
        self.ae.add_supported_context(SecondaryCaptureImageStorage, UNCOMPRESSED)
        self.ae.add_supported_context(Verification)
        self.ae.acse_timeout = 15
        self.ae.dimse_timeout = 15
        self.ae.network_timeout = 30
        handlers = [
            (evt.EVT_REQUESTED, handle_assoc_requested, [manager, LOGGER]),
            (evt.EVT_C_STORE, make_store_handler(manager, store, LOGGER)),
        ]
        self.server = self.ae.start_server(
            ("127.0.0.1", 0),
            block=False,
            ssl_context=manager.ssl_context,
            evt_handlers=handlers,
        )
        manager.register_server(self.server)
        self.address = self.server.server_address

    @property
    def port(self):
        return self.address[1]

    def stop(self):
        self.server.shutdown()
        self.ae.shutdown()


@pytest.fixture
def scp_factory():
    """Create RunningSCP instances and clean them up after the test."""
    scps = []

    def create(manager, store):
        scp = RunningSCP(manager, store)
        scps.append(scp)
        return scp

    yield create

    for scp in scps:
        scp.stop()


def recording_store(received):
    """An archive-processing stand-in that records admitted instances."""

    def store(event):
        received.append(str(event.dataset.SOPInstanceUID))
        return 0x0000

    return store


# ---------------------------------------------------------------------------
# Unit tests: material validation and the manager
# ---------------------------------------------------------------------------


class TestTLSMaterial:
    def test_build_ok(self, pki, tmp_path):
        cert, key, devices = write_server_config(
            tmp_path, pki, "server_a", ["dev1", "dev2"]
        )
        material = build_tls_material(cert, key, devices)
        assert material.allowlist == frozenset(
            {pki.pairs["dev1"].fingerprint, pki.pairs["dev2"].fingerprint}
        )
        assert material.server_certificate == pki.pairs["server_a"].fingerprint
        assert material.context.verify_mode == ssl.CERT_REQUIRED

    def test_cert_key_mismatch_rejected(self, pki, tmp_path):
        cert, key, devices = write_server_config(tmp_path, pki, "server_a", ["dev1"])
        # Private key belongs to a different certificate
        Path(key).write_bytes(pki.pairs["server_b"].key_pem)
        with pytest.raises(TLSConfigError, match="(?i)mismatch|key"):
            build_tls_material(cert, key, devices)

    def test_missing_files_rejected(self, pki, tmp_path):
        cert, key, devices = write_server_config(tmp_path, pki, "server_a", ["dev1"])
        missing = str(tmp_path / "missing.pem")
        for args in [
            (missing, key, devices),
            (cert, missing, devices),
            (cert, key, missing),
        ]:
            with pytest.raises(TLSConfigError):
                build_tls_material(*args)

    def test_empty_device_bundle_rejected(self, pki, tmp_path):
        cert, key, devices = write_server_config(tmp_path, pki, "server_a", ["dev1"])
        Path(devices).write_bytes(b"# no certificates here\n")
        with pytest.raises(TLSConfigError, match="(?i)no pem"):
            build_tls_material(cert, key, devices)

    def test_garbage_device_bundle_rejected(self, pki, tmp_path):
        cert, key, devices = write_server_config(tmp_path, pki, "server_a", ["dev1"])
        # Valid base64 inside the PEM armour, but not an X.509 certificate
        Path(devices).write_bytes(
            b"-----BEGIN CERTIFICATE-----\naGVsbG8gd29ybGQ=\n"
            b"-----END CERTIFICATE-----\n"
        )
        with pytest.raises(TLSConfigError):
            build_tls_material(cert, key, devices)

    def test_load_device_certificates_bundle(self, pki, tmp_path):
        _, _, devices = write_server_config(
            tmp_path, pki, "server_a", ["dev1", "dev2", "dev3"]
        )
        pem, fingerprints = load_device_certificates(devices)
        assert "BEGIN CERTIFICATE" in pem
        assert fingerprints == frozenset(
            pki.pairs[name].fingerprint for name in ("dev1", "dev2", "dev3")
        )


class TestTLSConfigManager:
    def test_update_success_swaps_atomically(self, pki, tmp_path):
        cert, key, devices = write_server_config(tmp_path, pki, "server_a", ["dev1"])
        manager = TLSConfigManager.from_files(cert, key, devices)
        before = manager.material

        # Rewrite the files: new server identity, dev2 instead of dev1
        cert, key, devices = write_server_config(tmp_path, pki, "server_b", ["dev2"])
        material = manager.update(cert, key, devices)

        assert manager.material is material is not before
        assert manager.allowlist == frozenset({pki.pairs["dev2"].fingerprint})
        assert manager.is_allowed(pki.pairs["dev2"].der)
        assert not manager.is_allowed(pki.pairs["dev1"].der)
        assert not manager.is_allowed(None)
        assert not manager.is_allowed(b"")

    def test_failed_update_keeps_previous_configuration(self, pki, tmp_path):
        cert, key, devices = write_server_config(
            tmp_path, pki, "server_a", ["dev1", "dev2"]
        )
        manager = TLSConfigManager.from_files(cert, key, devices)
        before = manager.material

        # Mismatched certificate/key: the whole update must be rejected
        cert, key, devices = write_server_config(tmp_path, pki, "server_b", ["dev2"])
        Path(key).write_bytes(pki.pairs["server_a"].key_pem)
        with pytest.raises(TLSConfigError):
            manager.update(cert, key, devices)

        assert manager.material is before
        assert manager.is_allowed(pki.pairs["dev1"].der)
        assert manager.is_allowed(pki.pairs["dev2"].der)
        assert not manager.is_allowed(pki.pairs["dev3"].der)


# ---------------------------------------------------------------------------
# Unit tests: the event handlers
# ---------------------------------------------------------------------------


def fake_assoc(der):
    """A minimal stand-in for an acceptor Association."""
    tls_socket = mock.create_autospec(ssl.SSLSocket, instance=True)
    tls_socket.getpeercert.return_value = der
    return SimpleNamespace(
        dul=SimpleNamespace(socket=SimpleNamespace(socket=tls_socket)),
        acse=SimpleNamespace(send_reject=mock.Mock()),
        requestor=SimpleNamespace(address="127.0.0.1", port=12345),
    )


class TestHandlers:
    @pytest.fixture()
    def manager(self, pki, tmp_path):
        cert, key, devices = write_server_config(tmp_path, pki, "server_a", ["dev1"])
        return TLSConfigManager.from_files(cert, key, devices)

    def test_requested_allowed(self, manager, pki):
        event = SimpleNamespace(assoc=fake_assoc(pki.pairs["dev1"].der))
        handle_assoc_requested(event, manager, LOGGER)
        event.assoc.acse.send_reject.assert_not_called()

    def test_requested_rejected(self, manager, pki):
        event = SimpleNamespace(assoc=fake_assoc(pki.pairs["dev2"].der))
        handle_assoc_requested(event, manager, LOGGER)
        event.assoc.acse.send_reject.assert_called_once_with(0x01, 0x01, 0x01)

    def test_requested_rejected_without_certificate(self, manager):
        event = SimpleNamespace(assoc=fake_assoc(None))
        handle_assoc_requested(event, manager, LOGGER)
        event.assoc.acse.send_reject.assert_called_once()

    def test_store_gate(self, manager, pki):
        calls = []
        handler = make_store_handler(
            manager, lambda event: calls.append(event) or 0x0000, LOGGER
        )

        allowed = SimpleNamespace(assoc=fake_assoc(pki.pairs["dev1"].der))
        assert handler(allowed) == 0x0000
        assert calls == [allowed]

        denied = SimpleNamespace(assoc=fake_assoc(pki.pairs["dev2"].der))
        assert handler(denied) == STATUS_NOT_AUTHORISED
        assert calls == [allowed]  # archive processing not entered

    def test_peer_certificate_der_requires_tls(self):
        assoc = SimpleNamespace(
            dul=SimpleNamespace(socket=SimpleNamespace(socket=object()))
        )
        assert peer_certificate_der(assoc) is None
        assoc = SimpleNamespace(dul=SimpleNamespace(socket=None))
        assert peer_certificate_der(assoc) is None


# ---------------------------------------------------------------------------
# In-process end-to-end tests over real TLS connections
# ---------------------------------------------------------------------------


class TestMutualTLS:
    def test_client_certificate_required(self, pki, tmp_path, scp_factory):
        cert, key, devices = write_server_config(tmp_path, pki, "server_a", ["dev1"])
        manager = TLSConfigManager.from_files(cert, key, devices)
        received = []
        scp = scp_factory(manager, recording_store(received))

        # No client certificate at all
        ctx = client_context(pki, trust=["server_a"])
        assoc = associate(scp.port, ctx)
        assert not assoc.is_established

        # Client certificate not in the permitted list (and not trusted)
        ctx = client_context(pki, trust=["server_a"], device="dev3")
        assoc = associate(scp.port, ctx)
        assert not assoc.is_established

        assert received == []

    def test_devices_share_calling_ae_title(self, pki, tmp_path, scp_factory):
        """Two devices using the same Calling AE Title are told apart by
        their client certificates only."""
        cert, key, devices = write_server_config(
            tmp_path, pki, "server_a", ["dev1", "dev2"]
        )
        manager = TLSConfigManager.from_files(cert, key, devices)
        received = []
        scp = scp_factory(manager, recording_store(received))

        for device in ("dev1", "dev2"):
            ctx = client_context(pki, trust=["server_a"], device=device)
            assoc = associate(scp.port, ctx)  # both use CALLING_AET
            assert assoc.is_established
            assert assoc.requestor.ae_title == CALLING_AET
            uid = generate_uid()
            status = assoc.send_c_store(sc_dataset(uid))
            assert status.Status == 0x0000
            assoc.release()
            assert uid in received

        assert len(received) == 2


class TestRuntimeUpdate:
    def test_new_connections_see_new_certificate(self, pki, tmp_path, scp_factory):
        cert, key, devices = write_server_config(tmp_path, pki, "server_a", ["dev1"])
        manager = TLSConfigManager.from_files(cert, key, devices)
        received = []
        scp = scp_factory(manager, recording_store(received))

        cert, key, devices = write_server_config(tmp_path, pki, "server_b", ["dev1"])
        manager.update(cert, key, devices)

        # A client trusting only the new certificate connects and sees it
        ctx = client_context(pki, trust=["server_b"], device="dev1")
        assoc = associate(scp.port, ctx)
        assert assoc.is_established
        peer_der = assoc.dul.socket.socket.getpeercert(binary_form=True)
        assert hashlib.sha256(peer_der).hexdigest() == pki.pairs["server_b"].fingerprint
        assoc.release()

        # A client trusting only the old certificate can no longer connect
        ctx = client_context(pki, trust=["server_a"], device="dev1")
        assoc = associate(scp.port, ctx)
        assert not assoc.is_established

    def test_service_identity_unchanged_by_update(self, pki, tmp_path, scp_factory):
        cert, key, devices = write_server_config(tmp_path, pki, "server_a", ["dev1"])
        manager = TLSConfigManager.from_files(cert, key, devices)
        scp = scp_factory(manager, recording_store([]))
        address_before = scp.server.server_address

        cert, key, devices = write_server_config(tmp_path, pki, "server_b", ["dev1"])
        manager.update(cert, key, devices)

        ctx = client_context(pki, trust=["server_b"], device="dev1")
        assoc = associate(scp.port, ctx)
        assert assoc.is_established
        assert assoc.acceptor.ae_title == APP_AE_TITLE
        assoc.release()
        assert scp.server.server_address == address_before

    def test_removed_device_cut_off_everywhere(self, pki, tmp_path, scp_factory):
        """After dev2 is removed it cannot store over its existing
        association, cannot associate again, and its stores never reach
        the archive processing."""
        cert, key, devices = write_server_config(
            tmp_path, pki, "server_a", ["dev1", "dev2"]
        )
        manager = TLSConfigManager.from_files(cert, key, devices)
        received = []
        scp = scp_factory(manager, recording_store(received))

        # dev2 establishes an association and stores while still permitted
        ctx2 = client_context(pki, trust=["server_a", "server_b"], device="dev2")
        assoc2 = associate(scp.port, ctx2)
        assert assoc2.is_established
        uid = generate_uid()
        assert assoc2.send_c_store(sc_dataset(uid)).Status == 0x0000
        assert uid in received

        # Update: new server certificate, dev2 removed from the list
        cert, key, devices = write_server_config(tmp_path, pki, "server_b", ["dev1"])
        manager.update(cert, key, devices)

        # Existing association: still open, but new C-STOREs are refused
        #   and never enter the archive processing
        assert assoc2.is_established
        uid = generate_uid()
        status = assoc2.send_c_store(sc_dataset(uid))
        assert status.Status == STATUS_NOT_AUTHORISED
        assert uid not in received
        assert assoc2.is_established
        assoc2.release()

        # New association: the TLS handshake itself now fails
        assoc2_new = associate(scp.port, ctx2)
        assert not assoc2_new.is_established

        assert len(received) == 1

    def test_association_request_on_pre_update_tls_connection(
        self, pki, tmp_path, scp_factory
    ):
        """A device whose TLS connection was established before the update
        still cannot get a (writable) association afterwards."""
        cert, key, devices = write_server_config(
            tmp_path, pki, "server_a", ["dev1", "dev2"]
        )
        manager = TLSConfigManager.from_files(cert, key, devices)
        scp = scp_factory(manager, recording_store([]))

        # dev2 opens a TLS connection while still permitted, but doesn't
        #   request an association yet
        ctx2 = client_context(pki, trust=["server_a", "server_b"], device="dev2")
        raw2 = socket.create_connection(("127.0.0.1", scp.port), timeout=10)
        tls2 = ctx2.wrap_socket(raw2, server_hostname="localhost")
        tls2.settimeout(10)

        # dev1 does the same as a control
        ctx1 = client_context(pki, trust=["server_a", "server_b"], device="dev1")
        raw1 = socket.create_connection(("127.0.0.1", scp.port), timeout=10)
        tls1 = ctx1.wrap_socket(raw1, server_hostname="localhost")
        tls1.settimeout(10)

        # The update completes while both TLS connections are idle
        cert, key, devices = write_server_config(tmp_path, pki, "server_b", ["dev1"])
        manager.update(cert, key, devices)

        # dev2's association request over the pre-existing TLS connection
        #   is rejected (A-ASSOCIATE-RJ, PDU type 0x03)
        tls2.sendall(a_associate_rq)
        assert read_pdu_type(tls2) == 0x03

        # dev1's request over its pre-existing TLS connection is accepted
        #   (A-ASSOCIATE-AC, PDU type 0x02)
        tls1.sendall(a_associate_rq)
        assert read_pdu_type(tls1) == 0x02

        tls1.close()
        tls2.close()

    def test_permitted_device_unaffected_across_update(
        self, pki, tmp_path, scp_factory
    ):
        """A device that stays on the list keeps its existing association
        and can also open new ones; every store succeeds."""
        cert, key, devices = write_server_config(
            tmp_path, pki, "server_a", ["dev1", "dev2"]
        )
        manager = TLSConfigManager.from_files(cert, key, devices)
        received = []
        scp = scp_factory(manager, recording_store(received))

        ctx = client_context(pki, trust=["server_a", "server_b"], device="dev1")
        assoc = associate(scp.port, ctx)
        assert assoc.is_established

        uid1 = generate_uid()
        assert assoc.send_c_store(sc_dataset(uid1)).Status == 0x0000

        # Update: new server certificate, dev2 removed, dev1 kept
        cert, key, devices = write_server_config(tmp_path, pki, "server_b", ["dev1"])
        manager.update(cert, key, devices)

        # The existing association and connection remain usable
        assert assoc.is_established
        uid2 = generate_uid()
        assert assoc.send_c_store(sc_dataset(uid2)).Status == 0x0000

        # ... and new associations work too (client trusts both certs)
        assoc_new = associate(scp.port, ctx)
        assert assoc_new.is_established
        uid3 = generate_uid()
        assert assoc_new.send_c_store(sc_dataset(uid3)).Status == 0x0000

        assoc.release()
        assoc_new.release()
        assert received == [uid1, uid2, uid3]

    def test_in_flight_store_completes_across_update(self, pki, tmp_path, scp_factory):
        """A C-STORE that entered archive processing before the update
        completes, even if the update removes the sending device."""
        cert, key, devices = write_server_config(tmp_path, pki, "server_a", ["dev1"])
        manager = TLSConfigManager.from_files(cert, key, devices)

        entered = threading.Event()
        finish = threading.Event()
        received = []

        def slow_store(event):
            entered.set()
            assert finish.wait(10)
            received.append(str(event.dataset.SOPInstanceUID))
            return 0x0000

        scp = scp_factory(manager, slow_store)

        ctx = client_context(pki, trust=["server_a", "server_b"], device="dev1")
        assoc = associate(scp.port, ctx)
        assert assoc.is_established

        uid = generate_uid()
        result = {}

        def send():
            result["status"] = assoc.send_c_store(sc_dataset(uid))

        thread = threading.Thread(target=send)
        thread.start()
        # The store is now inside the archive processing
        assert entered.wait(10)

        # The update (which removes dev1!) completes while it is in flight
        cert, key, devices = write_server_config(tmp_path, pki, "server_b", ["dev2"])
        manager.update(cert, key, devices)

        finish.set()
        thread.join(10)
        assert result["status"].Status == 0x0000
        assert received == [uid]

        # The next store from the removed device never enters processing
        status = assoc.send_c_store(sc_dataset())
        assert status.Status == STATUS_NOT_AUTHORISED
        assert received == [uid]
        assoc.release()

    def test_updates_under_concurrent_traffic(self, pki, tmp_path, scp_factory):
        """Alternating certificate updates never disturb permitted devices:
        stores succeed on a long-lived association and on freshly opened
        ones throughout."""
        cert, key, devices = write_server_config(
            tmp_path, pki, "server_a", ["dev1", "dev2"]
        )
        manager = TLSConfigManager.from_files(cert, key, devices)
        received = []
        lock = threading.Lock()

        def store(event):
            with lock:
                received.append(str(event.dataset.SOPInstanceUID))
            return 0x0000

        scp = scp_factory(manager, store)

        stop = threading.Event()
        errors = []

        def persistent_worker():
            # dev1 keeps one association open and stores continuously
            try:
                ctx = client_context(pki, trust=["server_a", "server_b"], device="dev1")
                assoc = associate(scp.port, ctx)
                if not assoc.is_established:
                    errors.append("persistent association not established")
                    return
                while not stop.is_set():
                    status = assoc.send_c_store(sc_dataset())
                    if not assoc.is_established:
                        errors.append("persistent association lost")
                        return
                    if status is None or status.Status != 0x0000:
                        errors.append(f"persistent store failed: {status}")
                        return
                assoc.release()
            except Exception as exc:  # noqa: BLE001
                errors.append(f"persistent worker: {exc!r}")

        def reconnecting_worker():
            # dev2 opens a fresh association per store
            try:
                ae = make_scu()
                while not stop.is_set():
                    ctx = client_context(
                        pki, trust=["server_a", "server_b"], device="dev2"
                    )
                    assoc = associate(scp.port, ctx, ae=ae)
                    if not assoc.is_established:
                        errors.append("new association failed during update")
                        return
                    status = assoc.send_c_store(sc_dataset())
                    ok = status is not None and status.Status == 0x0000
                    assoc.release()
                    if not ok:
                        errors.append(f"store on new association failed: {status}")
                        return
            except Exception as exc:  # noqa: BLE001
                errors.append(f"reconnecting worker: {exc!r}")

        threads = [
            threading.Thread(target=persistent_worker),
            threading.Thread(target=reconnecting_worker),
            threading.Thread(target=reconnecting_worker),
        ]
        for thread in threads:
            thread.start()

        # Hammer the configuration while traffic is flowing
        for ii in range(10):
            server = "server_b" if ii % 2 else "server_a"
            cert, key, devices = write_server_config(
                tmp_path, pki, server, ["dev1", "dev2"]
            )
            manager.update(cert, key, devices)
            time.sleep(0.05)

        time.sleep(0.5)
        stop.set()
        for thread in threads:
            thread.join(30)

        assert errors == []
        assert len(received) > 0
        # The last update wins and the service identity is unchanged
        assert manager.material.server_certificate == pki.pairs["server_b"].fingerprint
        assert scp.ae.ae_title == APP_AE_TITLE


# ---------------------------------------------------------------------------
# End-to-end tests through the actual storescp application (subprocess),
# driven by SIGHUP, proving in-process runtime updates
# ---------------------------------------------------------------------------


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class LogWatcher:
    """Collect a subprocess' stderr lines and wait for messages."""

    def __init__(self, stream):
        self._lines = []
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._drain, args=(stream,), daemon=True)
        self._thread.start()

    def _drain(self, stream):
        try:
            for raw in iter(stream.readline, b""):
                with self._lock:
                    self._lines.append(raw.decode("utf-8", errors="replace"))
        except Exception:  # noqa: BLE001
            pass

    def lines(self):
        with self._lock:
            return list(self._lines)

    def wait_for(self, text, timeout=20):
        if not wait_for(
            lambda: any(text in line for line in self.lines()), timeout=timeout
        ):
            raise AssertionError(
                f"Timed out waiting for {text!r}; app logged:\n" + "".join(self.lines())
            )


@pytest.mark.skipif(not hasattr(signal, "SIGHUP"), reason="needs SIGHUP")
class TestStorescpAppTLS:
    @pytest.fixture()
    def app(self, pki, tmp_path):
        """Start the storescp app with mutual TLS; yield (proc, watcher,
        port, paths, out_dir); terminate it afterwards."""
        procs = []

        def start():
            port = free_port()
            out_dir = tmp_path / "archive"
            out_dir.mkdir()
            cert, key, devices = write_server_config(
                tmp_path, pki, "server_a", ["dev1", "dev2"]
            )
            cmd = [
                sys.executable,
                "-m",
                "pynetdicom",
                "storescp",
                str(port),
                "--tls-cert",
                cert,
                "--tls-key",
                key,
                "--device-certs",
                devices,
                "-od",
                str(out_dir),
                "-v",
            ]
            proc = subprocess.Popen(
                cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE
            )
            procs.append(proc)
            watcher = LogWatcher(proc.stderr)
            paths = SimpleNamespace(cert=cert, key=key, devices=devices)
            return proc, watcher, port, paths, out_dir

        yield start

        for proc in procs:
            proc.kill()
            proc.wait(timeout=10)

    def wait_ready(self, pki, port, device="dev1", timeout=20):
        """Wait until the app completes mutual-TLS handshakes."""
        ctx = client_context(pki, trust=["server_a", "server_b"], device=device)

        def probe():
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=2) as raw:
                    with ctx.wrap_socket(raw, server_hostname="localhost"):
                        return True
            except OSError:
                return False

        assert wait_for(probe, timeout=timeout), "app did not start listening"

    def stored_files(self, out_dir):
        return sorted(p.name for p in Path(out_dir).iterdir())

    def test_sighup_reloads_tls_configuration(self, pki, tmp_path, app):
        proc, watcher, port, paths, out_dir = app()
        self.wait_ready(pki, port)
        pid = proc.pid

        # Both devices store successfully, sharing one Calling AE Title
        ae = make_scu()
        ctx1 = client_context(pki, trust=["server_a", "server_b"], device="dev1")
        ctx2 = client_context(pki, trust=["server_a", "server_b"], device="dev2")

        assoc1 = associate(port, ctx1, ae=ae)
        assert assoc1.is_established
        uid1 = generate_uid()
        assert assoc1.send_c_store(sc_dataset(uid1)).Status == 0x0000

        assoc2 = associate(port, ctx2, ae=ae)
        assert assoc2.is_established
        uid2 = generate_uid()
        assert assoc2.send_c_store(sc_dataset(uid2)).Status == 0x0000
        assert self.stored_files(out_dir) == sorted([f"SC.{uid1}", f"SC.{uid2}"])

        # --- Runtime update: new server cert/key, dev2 decommissioned ---
        cert, key, devices = write_server_config(tmp_path, pki, "server_b", ["dev1"])
        os.kill(pid, signal.SIGHUP)
        watcher.wait_for("TLS configuration updated")
        assert proc.poll() is None and proc.pid == pid  # same process

        # New connections see the new certificate
        ctx1_new = client_context(pki, trust=["server_b"], device="dev1")
        assoc1_new = associate(port, ctx1_new, ae=ae)
        assert assoc1_new.is_established
        peer_der = assoc1_new.dul.socket.socket.getpeercert(binary_form=True)
        assert hashlib.sha256(peer_der).hexdigest() == pki.pairs["server_b"].fingerprint

        # The old certificate is gone from the listener
        ctx_old = client_context(pki, trust=["server_a"], device="dev1")
        assert not associate(port, ctx_old, ae=ae).is_established

        # dev1's pre-update association still works
        uid3 = generate_uid()
        assert assoc1.send_c_store(sc_dataset(uid3)).Status == 0x0000

        # dev2 can no longer store over its pre-update association, and
        #   the refused object never reaches the archive
        uid4 = generate_uid()
        status = assoc2.send_c_store(sc_dataset(uid4))
        assert status.Status == STATUS_NOT_AUTHORISED
        assert f"SC.{uid4}" not in self.stored_files(out_dir)

        # ... nor establish a new association (TLS handshake fails)
        assert not associate(port, ctx2, ae=ae).is_established

        # dev1 can also open new associations
        uid5 = generate_uid()
        assert assoc1_new.send_c_store(sc_dataset(uid5)).Status == 0x0000
        assoc1_new.release()

        # --- Bad update (cert/key mismatch) is rejected as a whole ---
        Path(paths.key).write_bytes(pki.pairs["server_a"].key_pem)
        os.kill(pid, signal.SIGHUP)
        watcher.wait_for("TLS configuration update rejected")
        watcher.wait_for("remain in effect")
        assert proc.poll() is None and proc.pid == pid

        # The previous configuration (server B cert, dev1 only) still holds
        uid6 = generate_uid()
        assert assoc1.send_c_store(sc_dataset(uid6)).Status == 0x0000
        assoc_still_b = associate(port, ctx1_new, ae=ae)
        assert assoc_still_b.is_established
        peer_der = assoc_still_b.dul.socket.socket.getpeercert(binary_form=True)
        assert hashlib.sha256(peer_der).hexdigest() == pki.pairs["server_b"].fingerprint
        assoc_still_b.release()
        assert not associate(port, ctx2, ae=ae).is_established

        assoc1.release()
        assert self.stored_files(out_dir) == sorted(
            [
                f"SC.{uid1}",
                f"SC.{uid2}",
                f"SC.{uid3}",
                f"SC.{uid5}",
                f"SC.{uid6}",
            ]
        )

        proc.terminate()
        proc.wait(timeout=10)

    def test_invalid_initial_tls_configuration_exits(self, pki, tmp_path):
        cert, key, devices = write_server_config(tmp_path, pki, "server_a", ["dev1"])
        # Mismatched private key
        Path(key).write_bytes(pki.pairs["server_b"].key_pem)
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "pynetdicom",
                "storescp",
                str(free_port()),
                "--tls-cert",
                cert,
                "--tls-key",
                key,
                "--device-certs",
                devices,
            ],
            capture_output=True,
            timeout=30,
        )
        assert proc.returncode == 1
        assert b"Invalid TLS configuration" in proc.stderr

    def test_tls_options_must_be_given_together(self):
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "pynetdicom",
                "storescp",
                str(free_port()),
                "--tls-cert",
                "server.crt",
            ],
            capture_output=True,
            timeout=30,
        )
        assert proc.returncode == 2
        assert b"must be used together" in proc.stderr
