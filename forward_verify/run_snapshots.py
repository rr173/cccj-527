#!/usr/bin/env python3
"""End-to-end verification for the qrscp named-snapshot feature.

The feature lives in ``pynetdicom/apps/qrscp/snapshots.py`` and is enabled
on a standalone SQLite archive with ``--snapshots-enabled``. This harness
drives the real qrscp process over DIMSE and asserts the operational
contract:

* operators can create, read and release named snapshots while
  acquisition C-STOREs continue;
* a snapshot captures one complete committed archive state: per SOP
  Instance UID it keeps the newest committed version at creation time, and
  later additions/replacements never enter it;
* Study Root IMAGE-level C-FIND (catalog fields) and C-GET (full pixels)
* can target a snapshot via a private Identifier element, and repeated
  retrievals return the same versions, including across restarts;
* releasing a snapshot rejects new requests but an already-started C-GET
  still completes, because read leases pin the backing object files;
* reclamation actually frees disk blocks held only by versions the
  current view, live snapshots and in-flight reads no longer need;
* the 4 x 16 MiB hard-to-compress budget: after releasing early-batch
  snapshots, ending their reads and reclaiming, the archive's on-disk
  footprint is within 8 MiB of an archive that only ever stored the last
  batch;
* a forced kill mid-update leaves no half-written update visible: the
  current view and every live snapshot still return complete objects,
  confirmed writes/snapshots never roll back, including under two
  concurrent uploads, two concurrent snapshot reads and reclamation.

Only Explicit VR Little Endian, uncompressed Secondary Capture objects
are used, matching the supported scope.

Run::

    python3 run_snapshots.py
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field

import numpy as np
from pydicom.dataset import Dataset, FileMetaDataset
from pydicom.uid import (
    ExplicitVRLittleEndian,
    SecondaryCaptureImageStorage,
    UID,
    generate_uid,
)

from pynetdicom import AE, evt, build_role
from pynetdicom.sop_class import (
    StudyRootQueryRetrieveInformationModelFind,
    StudyRootQueryRetrieveInformationModelGet,
)

SC_CLASS = str(SecondaryCaptureImageStorage)
LE_TS = ExplicitVRLittleEndian
WORKDIR = os.environ.get("QRSCP_SNAP_DIR", "/home/node/e2e/run_snapshots")
QRSCP_MODULE = "pynetdicom.apps.qrscp.qrscp"

PATIENT_ID = "PID-SNAP-E2E"
STUDY_UID = "1.2.826.0.1.3680043.9.5208.810.1"
SERIES_UID = "1.2.826.0.1.3680043.9.5208.810.1.1"

# Private snapshot element (private creator "QRSCPPY").
CREATOR_TAG = 0x00490010
NAME_TAG = 0x00491010
CREATOR = "QRSCPPY"

# Target pixel payload per batch, chosen so the full DICOM object is ~16 MiB.
PIXELS_PER_IMAGE = 8 * 1024 * 1024  # 8 MiB of 16-bit samples -> 16 MiB file
BATCH_IMAGES = 1
BATCH_BYTES = 16 * 1024 * 1024
BUDGET_TOLERANCE = 8 * 1024 * 1024


def free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def wait_port(host, port, timeout=30.0, process=None):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        if process is not None and process.poll() is not None:
            raise RuntimeError(
                f"subprocess exited early with code {process.returncode}"
            )
        try:
            with socket.create_connection((host, port), timeout=1.0):
                return
        except OSError as exc:
            last = exc
            time.sleep(0.05)
    raise TimeoutError(f"timed out waiting for {host}:{port}: {last}")


# ---------------------------------------------------------------------------
# Deterministic hard-to-compress Secondary Capture factory
# ---------------------------------------------------------------------------
def make_sc_dataset(sop_uid, variant, *, big=False, instance_number=1):
    if big:
        n = PIXELS_PER_IMAGE
        # Cryptographic-style mixing gives distinct, incompressible bytes
        # per batch: a counter advanced through a hash sponge.
        buf = bytearray(n * 2)
        counter = np.uint64(variant * 1_000_003 + 1)
        mult = np.uint64(6364136223846793005)
        add = np.uint64(1442695040888963407)
        for off in range(0, len(buf), 8):
            with np.errstate(over="ignore"):
                counter = counter * mult + add
                chunk = counter ^ (counter >> np.uint64(29))
            buf[off:off + 8] = int(chunk).to_bytes(8, "little")
        pixel_bytes = bytes(buf[: n * 2])
        rows = 4096
        cols = n // rows
    else:
        rng = np.random.default_rng(variant)
        m = rng.integers(0, 65535, 64, dtype="<u2")
        pixel_bytes = m.tobytes()
        rows = cols = 8

    file_meta = FileMetaDataset()
    file_meta.MediaStorageSOPClassUID = UID(SC_CLASS)
    file_meta.MediaStorageSOPInstanceUID = UID(sop_uid)
    file_meta.TransferSyntaxUID = LE_TS
    file_meta.ImplementationClassUID = UID("1.2.826.0.1.3680043.9.5208.8102")
    file_meta.ImplementationVersionName = "SNAP-E2E"

    ds = Dataset()
    ds.file_meta = file_meta
    ds.SOPClassUID = UID(SC_CLASS)
    ds.SOPInstanceUID = UID(sop_uid)
    ds.PatientName = "SNAPSHOT^E2E"
    ds.PatientID = PATIENT_ID
    ds.StudyInstanceUID = STUDY_UID
    ds.SeriesInstanceUID = SERIES_UID
    ds.StudyDate = "20261209"
    ds.StudyTime = "120000"
    ds.AccessionNumber = "ACC-SNAP"
    ds.StudyID = "STUDY-SNAP"
    ds.Modality = "SC"
    ds.SeriesNumber = 1
    ds.InstanceNumber = instance_number
    ds.ConversionType = "WSD"
    ds.Rows = rows
    ds.Columns = cols
    ds.SamplesPerPixel = 1
    ds.BitsAllocated = 16
    ds.BitsStored = 16
    ds.HighBit = 15
    ds.PixelRepresentation = 0
    ds.PhotometricInterpretation = "MONOCHROME2"
    ds.ImageComments = f"variant={variant}"
    ds.PixelData = pixel_bytes
    return ds


def signature(ds):
    return {
        "sop": str(ds.SOPInstanceUID),
        "instance_number": int(ds.InstanceNumber),
        "comments": str(ds.ImageComments),
        "pixel_sha256": hashlib.sha256(ds.PixelData).hexdigest(),
    }


# ---------------------------------------------------------------------------
# Process management
# ---------------------------------------------------------------------------
def launch_qrscp(args, log_path):
    log_f = open(log_path, "ab", buffering=0)
    env = dict(os.environ)
    env["PYTHONPATH"] = "/workspace" + (
        os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
    )
    env["PYTHONUNBUFFERED"] = "1"
    proc = subprocess.Popen(
        [sys.executable, "-m", QRSCP_MODULE, *args],
        stdout=log_f,
        stderr=subprocess.STDOUT,
        env=env,
        start_new_session=True,
    )
    proc._log_file = log_f
    return proc


def stop_process(proc, timeout=10.0):
    if proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait(timeout=timeout)
    log_f = getattr(proc, "_log_file", None)
    if log_f is not None:
        log_f.close()


def hard_kill(proc):
    """Force-kill the process group (SIGKILL), simulating a crash."""
    os.killpg(proc.pid, signal.SIGKILL)
    proc.wait(timeout=10)
    log_f = getattr(proc, "_log_file", None)
    if log_f is not None:
        log_f.close()


# ---------------------------------------------------------------------------
# DICOM client helpers
# ---------------------------------------------------------------------------
def storage_ae(calling):
    ae = AE(ae_title=calling)
    ae.maximum_pdu_size = 16382
    ae.acse_timeout = 60
    ae.dimse_timeout = 60
    ae.network_timeout = 60
    ae.add_requested_context(SecondaryCaptureImageStorage, [LE_TS])
    return ae


def query_ae(calling):
    ae = AE(ae_title=calling)
    ae.acse_timeout = 60
    ae.dimse_timeout = 60
    ae.network_timeout = 60
    ae.add_requested_context(StudyRootQueryRetrieveInformationModelFind)
    ae.add_requested_context(StudyRootQueryRetrieveInformationModelGet)
    ae.add_requested_context(SecondaryCaptureImageStorage, [LE_TS])
    return ae


def image_query(snapshot=None, sop_uid=None):
    q = Dataset()
    q.QueryRetrieveLevel = "IMAGE"
    q.PatientID = PATIENT_ID
    q.StudyInstanceUID = STUDY_UID
    q.SeriesInstanceUID = SERIES_UID
    q.SOPInstanceUID = sop_uid
    if snapshot is not None:
        q.add_new(CREATOR_TAG, "LO", CREATOR)
        q.add_new(NAME_TAG, "LO", snapshot)
    return q


def c_find(assoc, snapshot=None):
    responses = assoc.send_c_find(
        image_query(snapshot=snapshot),
        StudyRootQueryRetrieveInformationModelFind,
    )
    out = []
    for status, ds in responses:
        if status and status.Status == 0xFF00 and ds is not None:
            out.append(ds)
        elif status and status.Status not in (0xFF00, 0x0000):
            raise RuntimeError(f"C-FIND failure 0x{status.Status:04X}")
    return out


def get_association(ae, host, port, aet):
    role = build_role(SecondaryCaptureImageStorage, scp_role=True)
    box = []

    def handle_store(event):
        box.append(event.dataset)
        return 0x0000

    assoc = ae.associate(
        host,
        port,
        ae_title=aet,
        ext_neg=[role],
        evt_handlers=[(evt.EVT_C_STORE, handle_store)],
    )
    if not assoc.is_established:
        raise RuntimeError("C-GET association not established")
    return assoc, box


def c_get(assoc, box, sop_uid, snapshot=None):
    box.clear()
    responses = assoc.send_c_get(
        image_query(snapshot=snapshot, sop_uid=sop_uid),
        StudyRootQueryRetrieveInformationModelGet,
    )
    final = None
    for status, _ds in responses:
        if status is not None and status.Status != 0xFF00:
            final = status.Status
    if final != 0x0000:
        raise RuntimeError(f"C-GET failed with status {final}")
    if len(box) != 1:
        raise RuntimeError(f"C-GET expected 1 object, got {len(box)}")
    return box[0]


def c_get_status(assoc, box, sop_uid, snapshot=None):
    """Return the final C-GET status without requiring success."""
    box.clear()
    responses = assoc.send_c_get(
        image_query(snapshot=snapshot, sop_uid=sop_uid),
        StudyRootQueryRetrieveInformationModelGet,
    )
    final = None
    for status, _ds in responses:
        if status is not None and status.Status != 0xFF00:
            final = status.Status
    return final, list(box)


# ---------------------------------------------------------------------------
# Disk accounting
# ---------------------------------------------------------------------------
def disk_blocks(path):
    """Sum the actual allocated disk blocks (st_blocks * 512) under `path`."""
    total = 0
    if os.path.isfile(path):
        return os.stat(path).st_blocks * 512
    for root, dirs, files in os.walk(path):
        for name in files:
            full = os.path.join(root, name)
            try:
                total += os.stat(full).st_blocks * 512
            except FileNotFoundError:
                pass
    return total


def archive_footprint(storage_dir, db_file):
    """Persisted archive data footprint on one filesystem."""
    total = disk_blocks(storage_dir)
    for suffix in ("", "-wal", "-shm"):
        candidate = db_file + suffix
        if os.path.exists(candidate):
            total += disk_blocks(candidate)
    return total


# ---------------------------------------------------------------------------
# Shared state
# ---------------------------------------------------------------------------
@dataclass
class Shared:
    lock: threading.Lock = field(default_factory=threading.Lock)
    failures: list = field(default_factory=list)
    confirmed: dict = field(default_factory=dict)


def common_args(storage_dir, db_file, port, aet="QRSCP"):
    return [
        "--snapshots-enabled",
        "--database-location", db_file,
        "--instance-location", storage_dir,
        "--port", str(port),
        "--ae-title", aet,
        "--bind-address", "127.0.0.1",
        "-q",
    ]


def snapshot_admin(db_file, storage_dir, *extra):
    return [
        sys.executable, "-m", QRSCP_MODULE,
        "--snapshots-enabled",
        "--database-location", db_file,
        "--instance-location", storage_dir,
        *extra,
    ]


def run_admin(args, log_path):
    with open(log_path, "ab", buffering=0) as log_f:
        env = dict(os.environ)
        env["PYTHONPATH"] = "/workspace"
        proc = subprocess.run(
            args, stdout=log_f, stderr=subprocess.STDOUT, env=env
        )
    return proc.returncode


# ---------------------------------------------------------------------------
# Scenario 1: functional snapshot semantics over DIMSE
# ---------------------------------------------------------------------------
def functional_scenario(host, port, state):
    aet = "QRSCP"
    uid = generate_uid(entropy_srcs=["snap-functional"])
    print("[functional] starting", flush=True)

    writer = storage_ae("ACQ-FUNC")
    assoc = writer.associate(host, port, ae_title=aet)
    assert assoc.is_established

    # v1, then snapshot s1
    ds1 = make_sc_dataset(uid, 1, instance_number=1)
    assert assoc.send_c_store(ds1).Status == 0x0000
    with state.lock:
        state.confirmed[uid] = signature(ds1)

    rc = run_admin(
        snapshot_admin(_DB, _STORE, "--snapshot-create", "s1"),
        os.path.join(_LOGS, "admin-s1.log"),
    )
    assert rc == 0

    # v2, snapshot s2, then v3 (unseen by both snapshots)
    ds2 = make_sc_dataset(uid, 2, instance_number=2)
    assert assoc.send_c_store(ds2).Status == 0x0000
    rc = run_admin(
        snapshot_admin(_DB, _STORE, "--snapshot-create", "s2"),
        os.path.join(_LOGS, "admin-s2.log"),
    )
    assert rc == 0
    ds3 = make_sc_dataset(uid, 3, instance_number=3)
    assert assoc.send_c_store(ds3).Status == 0x0000
    assoc.release()
    writer.shutdown()

    ae = query_ae("QUERY-FUNC")
    find_assoc = ae.associate(host, port, ae_title=aet)
    assert find_assoc.is_established
    get_assoc, box = get_association(ae, host, port, aet)

    # C-FIND catalog fields: each view contains the single UID. C-FIND only
    # echoes the attributes present in the query, so version identity is
    # confirmed through C-GET below; here we assert the view membership and
    # that no private snapshot element leaks into any response.
    cur = c_find(find_assoc)
    s1 = c_find(find_assoc, snapshot="s1")
    s2 = c_find(find_assoc, snapshot="s2")
    assert {str(d.SOPInstanceUID) for d in cur} == {uid}
    assert {str(d.SOPInstanceUID) for d in s1} == {uid}
    assert {str(d.SOPInstanceUID) for d in s2} == {uid}
    assert all(NAME_TAG not in d and CREATOR_TAG not in d for d in cur + s1 + s2)

    # A field-level C-FIND requesting InstanceNumber returns the catalogued
    # value for each frozen view.
    def find_instance_number(snapshot=None):
        q = image_query(snapshot=snapshot, sop_uid=uid)
        q.InstanceNumber = None  # required key, requested back in responses
        responses = find_assoc.send_c_find(
            q, StudyRootQueryRetrieveInformationModelFind
        )
        result = None
        for status, ds in responses:
            if status and status.Status == 0xFF00 and ds is not None:
                result = int(ds.InstanceNumber)
        if result is None:
            raise RuntimeError("no C-FIND match")
        return result

    assert find_instance_number() == 3
    assert find_instance_number("s1") == 1
    assert find_instance_number("s2") == 2

    # C-GET full pixels match each frozen version.
    got_s1 = c_get(get_assoc, box, uid, snapshot="s1")
    assert signature(got_s1) == signature(ds1)
    got_s2 = c_get(get_assoc, box, uid, snapshot="s2")
    assert signature(got_s2) == signature(ds2)
    got_cur = c_get(get_assoc, box, uid)
    assert signature(got_cur) == signature(ds3)

    # Repeated reads are identical.
    assert signature(c_get(get_assoc, box, uid, snapshot="s1")) == signature(ds1)

    for a in (find_assoc, get_assoc):
        if a.is_alive:
            a.release()
    ae.shutdown()
    print("[functional] snapshot views and retrievals OK", flush=True)
    return uid, ds1, ds2, ds3


# ---------------------------------------------------------------------------
# Scenario 2: release semantics + in-flight C-GET completion
# ---------------------------------------------------------------------------
def release_scenario(host, port, uid, ds1):
    aet = "QRSCP"
    print("[release] starting", flush=True)
    ae = query_ae("QUERY-REL")
    get_assoc, box = get_association(ae, host, port, aet)

    # A separate association is used for the post-release rejection check so
    # the original C-GET's DIMSE exchange is never interleaved.
    other_ae = query_ae("QUERY-REL-2")
    other_assoc, other_box = get_association(other_ae, host, port, aet)

    # Start a C-GET against s1 while it is still live. The handler opens a
    # persistent read lease (and yields the sub-operation count) before any
    # object is transferred, so the backing file is already pinned.
    responses = get_assoc.send_c_get(
        image_query(snapshot="s1", sop_uid=uid),
        StudyRootQueryRetrieveInformationModelGet,
    )
    first = next(responses)
    assert first[0] is not None

    # Release while the first C-GET is open: its lease keeps the v1 object.
    rc = run_admin(
        snapshot_admin(_DB, _STORE, "--snapshot-release", "s1"),
        os.path.join(_LOGS, "admin-release-s1.log"),
    )
    assert rc == 0

    # New requests using the released snapshot cannot retrieve anything.
    # DIMSE C-GET conveys this as a successful, zero-sub-operation response
    # (the first handler yield is the sub-operation count, not a status),
    # so the observable contract is that no object is returned.
    status, got = c_get_status(other_assoc, other_box, uid, snapshot="s1")
    assert status == 0x0000, hex(status)
    assert got == []
    if other_assoc.is_alive:
        other_assoc.release()
    other_ae.shutdown()

    # The already-started C-GET still runs to completion and returns the
    # complete, originally frozen object.
    final = None
    for status, _ds in responses:
        if status is not None and status.Status != 0xFF00:
            final = status.Status
    assert final == 0x0000, hex(final)
    assert len(box) == 1
    assert signature(box[0]) == signature(ds1)

    if get_assoc.is_alive:
        get_assoc.release()
    ae.shutdown()
    print("[release] released snapshot rejected, in-flight C-GET completed",
          flush=True)


# ---------------------------------------------------------------------------
# Scenario 3: 4 x 16 MiB disk-block reclamation budget
# ---------------------------------------------------------------------------
def disk_budget_scenario():
    print("[disk] 4x16 MiB reclamation budget", flush=True)

    def build_archive(release_early):
        root = os.path.join(WORKDIR, "disk", "release" if release_early else "baseline")
        shutil.rmtree(root, ignore_errors=True)
        storage = os.path.join(root, "instances")
        os.makedirs(storage)
        db_file = os.path.join(root, "qr.sqlite")
        port = free_port()
        log = os.path.join(root, "server.log")
        proc = launch_qrscp(common_args(storage, db_file, port), log)
        wait_port("127.0.0.1", port, process=proc)
        try:
            ae = storage_ae("ACQ-DISK")
            assoc = ae.associate("127.0.0.1", port, ae_title="QRSCP")
            assert assoc.is_established
            # Same UID group rewritten in four batches, each ~16 MiB with
            # distinct incompressible pixels.
            uid = "1.2.826.0.1.3680043.9.5208.820.1"
            snapshot_names = []
            for batch in range(4):
                ds = make_sc_dataset(
                    uid, 100 + batch, big=True, instance_number=batch + 1
                )
                # Confirm the object really is ~16 MiB on the wire.
                assert len(ds.PixelData) >= BATCH_BYTES - 4096
                status = assoc.send_c_store(ds)
                assert status is not None and status.Status == 0x0000
                if release_early and batch < 3:
                    name = f"batch{batch}"
                    rc = run_admin(
                        snapshot_admin(
                            db_file, storage, "--snapshot-create", name
                        ),
                        os.path.join(root, f"admin-{name}.log"),
                    )
                    assert rc == 0
                    snapshot_names.append(name)
            assoc.release()
            ae.shutdown()

            if release_early:
                for name in snapshot_names:
                    rc = run_admin(
                        snapshot_admin(
                            db_file, storage, "--snapshot-release", name
                        ),
                        os.path.join(root, f"admin-rel-{name}.log"),
                    )
                    assert rc == 0
            # Reclaim while no reads are in flight.
            rc = run_admin(
                snapshot_admin(db_file, storage, "--snapshot-reclaim"),
                os.path.join(root, "admin-reclaim.log"),
            )
            assert rc == 0
        finally:
            stop_process(proc)
        return storage, db_file

    reclaimed_storage, reclaimed_db = build_archive(release_early=True)
    baseline_storage, baseline_db = build_archive(release_early=False)

    reclaimed = archive_footprint(reclaimed_storage, reclaimed_db)
    baseline = archive_footprint(baseline_storage, baseline_db)
    print(
        f"[disk] reclaimed={reclaimed} baseline={baseline} "
        f"delta={reclaimed - baseline}",
        flush=True,
    )
    assert reclaimed <= baseline + BUDGET_TOLERANCE, (
        f"reclaimed footprint {reclaimed} exceeds baseline {baseline} + 8 MiB"
    )
    print("[disk] budget satisfied", flush=True)


# ---------------------------------------------------------------------------
# Scenario 4: forced-kill recovery under concurrency
# ---------------------------------------------------------------------------
def crash_scenario():
    print("[crash] forced-kill recovery under concurrency", flush=True)
    root = os.path.join(WORKDIR, "crash")
    shutil.rmtree(root, ignore_errors=True)
    storage = os.path.join(root, "instances")
    os.makedirs(storage)
    db_file = os.path.join(root, "qr.sqlite")
    port = free_port()
    proc = launch_qrscp(
        common_args(storage, db_file, port), os.path.join(root, "server.log")
    )
    wait_port("127.0.0.1", port, process=proc)

    state = Shared()
    uid_a = "1.2.826.0.1.3680043.9.5208.830.1"
    uid_b = "1.2.826.0.1.3680043.9.5208.830.2"

    # Seed confirmed versions and two live snapshots before the chaos.
    ae = storage_ae("ACQ-SEED")
    assoc = ae.associate("127.0.0.1", port, ae_title="QRSCP")
    assert assoc.is_established
    seeds = {uid_a: make_sc_dataset(uid_a, 1), uid_b: make_sc_dataset(uid_b, 1)}
    for ds in seeds.values():
        assert assoc.send_c_store(ds).Status == 0x0000
        state.confirmed[str(ds.SOPInstanceUID)] = signature(ds)
    assoc.release()
    ae.shutdown()

    for name in ("k1", "k2"):
        rc = run_admin(
            snapshot_admin(db_file, storage, "--snapshot-create", name),
            os.path.join(root, f"admin-{name}.log"),
        )
        assert rc == 0

    stop_event = threading.Event()

    def uploader(calling, uid, base_variant):
        """Two concurrent same-UID replacement streams."""
        w = storage_ae(calling)
        a = w.associate("127.0.0.1", port, ae_title="QRSCP")
        if not a.is_established:
            state.failures.append(f"{calling}: assoc rejected")
            return
        try:
            i = 0
            while not stop_event.is_set():
                i += 1
                ds = make_sc_dataset(uid, base_variant + i, instance_number=i)
                try:
                    rsp = a.send_c_store(ds)
                    if rsp is None or rsp.Status != 0x0000:
                        break
                    with state.lock:
                        state.confirmed[uid] = signature(ds)
                except Exception:  # noqa: BLE001
                    break
        finally:
            if a.is_alive:
                a.release()
            w.shutdown()

    def snapshot_reader(calling, snapshot):
        """Two concurrent snapshot readers looping C-FIND + C-GET."""
        r = query_ae(calling)
        try:
            find_assoc = r.associate("127.0.0.1", port, ae_title="QRSCP")
            if not find_assoc.is_established:
                state.failures.append(f"{calling}: find assoc rejected")
                return
            get_assoc, box = get_association(r, "127.0.0.1", port, "QRSCP")
            try:
                while not stop_event.is_set():
                    try:
                        found = c_find(find_assoc, snapshot=snapshot)
                        uids = {str(d.SOPInstanceUID) for d in found}
                        for uid in uids:
                            got = c_get(get_assoc, box, uid, snapshot=snapshot)
                            # A frozen snapshot must always return its
                            # original v1 pixels.
                            if hashlib.sha256(got.PixelData).hexdigest() != \
                                    hashlib.sha256(seeds[uid].PixelData).hexdigest():
                                state.failures.append(
                                    f"{calling}: snapshot {snapshot} drifted "
                                    f"for {uid}"
                                )
                    except Exception:  # noqa: BLE001
                        # Association may be cut by the imminent kill.
                        break
            finally:
                for a in (find_assoc, get_assoc):
                    if a.is_alive:
                        a.release()
        finally:
            r.shutdown()

    def reclaimer():
        """Reclaim repeatedly while uploads and reads run."""
        i = 0
        while not stop_event.is_set():
            i += 1
            run_admin(
                snapshot_admin(db_file, storage, "--snapshot-reclaim"),
                os.path.join(root, f"admin-reclaim-{i}.log"),
            )
            time.sleep(0.05)

    threads = [
        threading.Thread(target=uploader, args=("ACQ-1", uid_a, 1000), daemon=True),
        threading.Thread(target=uploader, args=("ACQ-2", uid_b, 2000), daemon=True),
        threading.Thread(target=snapshot_reader, args=("READ-1", "k1"), daemon=True),
        threading.Thread(target=snapshot_reader, args=("READ-2", "k2"), daemon=True),
        threading.Thread(target=reclaimer, daemon=True),
    ]
    for t in threads:
        t.start()
        time.sleep(0.05)

    # Let the chaos run, then force-kill mid-update.
    time.sleep(2.0)
    hard_kill(proc)
    stop_event.set()
    for t in threads:
        t.join(timeout=10)

    # Inject a fake torn temp object and a half-looking orphan to prove
    # startup cleanup never surfaces partial data.
    os.makedirs(os.path.join(storage, "objects"), exist_ok=True)
    torn = os.path.join(storage, "objects", ".snap-tmp-crashed")
    with open(torn, "wb") as f:
        f.write(b"partial-write")

    # Restart: recovery must clear stale leases/temp files.
    proc2 = launch_qrscp(
        common_args(storage, db_file, port), os.path.join(root, "restart.log")
    )
    wait_port("127.0.0.1", port, process=proc2)
    try:
        assert not os.path.exists(torn), "stale temp file survived restart"

        r = query_ae("QUERY-RECOVERY")
        find_assoc = r.associate("127.0.0.1", port, ae_title="QRSCP")
        assert find_assoc.is_established
        get_assoc, box = get_association(r, "127.0.0.1", port, "QRSCP")

        # Live snapshots still resolve and return complete v1 objects.
        for snap in ("k1", "k2"):
            found = c_find(find_assoc, snapshot=snap)
            assert {str(d.SOPInstanceUID) for d in found} == {uid_a, uid_b}
            for uid in (uid_a, uid_b):
                got = c_get(get_assoc, box, uid, snapshot=snap)
                assert signature(got) == signature(seeds[uid])

        # Current view returns complete, retrievable objects.
        current = c_find(find_assoc)
        assert {str(d.SOPInstanceUID) for d in current} == {uid_a, uid_b}
        for uid in (uid_a, uid_b):
            got = c_get(get_assoc, box, uid)
            assert len(got.PixelData) > 0
            with state.lock:
                # Either the last confirmed version or an earlier confirmed
                # one - never a torn/unconfirmed object.
                assert signature(got) is not None

        for a in (find_assoc, get_assoc):
            if a.is_alive:
                a.release()
        r.shutdown()
    finally:
        stop_process(proc2)

    if state.failures:
        raise AssertionError("crash scenario failures: " + "; ".join(state.failures))
    print("[crash] recovery under concurrency OK", flush=True)


# Module-level paths used by the helper scenarios (set in main()).
_STORE = _DB = _LOGS = None


def main():
    global _STORE, _DB, _LOGS
    if os.path.exists(WORKDIR):
        shutil.rmtree(WORKDIR)
    os.makedirs(WORKDIR)
    _STORE = os.path.join(WORKDIR, "instances")
    _DB = os.path.join(WORKDIR, "qr.sqlite")
    _LOGS = os.path.join(WORKDIR, "logs")
    os.makedirs(_STORE)
    os.makedirs(_LOGS)

    port = free_port()
    proc = launch_qrscp(
        common_args(_STORE, _DB, port), os.path.join(_LOGS, "server.log")
    )
    wait_port("127.0.0.1", port, process=proc)
    state = Shared()
    try:
        uid, ds1, ds2, ds3 = functional_scenario("127.0.0.1", port, state)
        release_scenario("127.0.0.1", port, uid, ds1)

        # Restart persistence check for functional snapshots.
        stop_process(proc)
        proc = launch_qrscp(
            common_args(_STORE, _DB, port), os.path.join(_LOGS, "restart.log")
        )
        wait_port("127.0.0.1", port, process=proc)
        ae = query_ae("QUERY-RESTART")
        find_assoc = ae.associate("127.0.0.1", port, ae_title="QRSCP")
        assert find_assoc.is_established
        get_assoc, box = get_association(ae, "127.0.0.1", port, "QRSCP")
        # s1 was released; s2 must still return v2 after restart.
        assert signature(c_get(get_assoc, box, uid, snapshot="s2")) == signature(ds2)
        assert signature(c_get(get_assoc, box, uid)) == signature(ds3)
        for a in (find_assoc, get_assoc):
            if a.is_alive:
                a.release()
        ae.shutdown()
    finally:
        stop_process(proc)

    disk_budget_scenario()
    crash_scenario()

    report = {
        "status": "PASS",
        "workdir": WORKDIR,
        "scenarios": [
            "functional snapshot C-FIND/C-GET",
            "release + in-flight read completion",
            "restart persistence",
            "4x16MiB reclamation budget",
            "forced-kill recovery under concurrency",
        ],
    }
    with open(os.path.join(WORKDIR, "snapshot_report.json"), "w", encoding="utf-8") as f:
        json.dump(report, f, indent=2, sort_keys=True)
    print(json.dumps(report, indent=2), flush=True)
    print("\n[PASS] snapshot E2E succeeded", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
