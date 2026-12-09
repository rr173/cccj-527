#!/usr/bin/env python3
"""End-to-end verification for the qrscp online migration.

This harness reproduces the operational scenario described for the
migration feature:

* the qrscp archive starts with a populated legacy SQLite catalog and a
  filesystem volume of SOP Instances;
* a PostgreSQL container (external process here) hosts the empty target
  catalog, which is first seeded with a set of pre-existing instances
  whose SOP Instance UIDs do not collide with the source;
* two acquisition clients, each in its own process/thread and each using
  associations established *before* the switch, keep concurrently sending
  new instances and same-UID updates throughout the migration window;
* independent query associations run Study Root IMAGE-level C-FIND and
  peer-level C-GET, asserting that every confirmed store is subsequently
  visible and retrievable with identical fields and pixel content;
* the migration and routing reload complete while writes are still in
  flight, with zero unexpected failures and no association reconnects;
* after the switch the source catalog/volume are removed, the service is
  restarted against PostgreSQL only, and the same checks plus new stores
  still succeed.

Only Explicit VR Little Endian, uncompressed Secondary Capture objects
are used, matching the supported migration scope.

Run::

    python3 run_migration.py
    # optional: QRSCP_PG_URL=postgresql+psycopg2://user@host:port/db ...
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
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

DEFAULT_PG_URL = "postgresql+psycopg2://qrscp@localhost:15432/qrscp_e2e"
WORKDIR = os.environ.get("QRSCP_E2E_DIR", "/home/node/e2e/run_migration")
QRSCP_MODULE = "pynetdicom.apps.qrscp.qrscp"

# Shared study/series so local numbers are reused while SOP UIDs differ.
SHARED_PATIENT_ID = "PID-MIG-1"
SHARED_STUDY_UID = "1.2.826.0.1.3680043.9.5208.777.1"
SHARED_SERIES_UID = "1.2.826.0.1.3680043.9.5208.777.1.1"


def free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def wait_port(host: str, port: int, timeout: float = 30.0,
              process: subprocess.Popen | None = None) -> None:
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
# Deterministic Secondary Capture factory
# ---------------------------------------------------------------------------
def pixel_value(index: int, variant: int) -> int:
    hi = 0x20 + ((index + variant) & 0x0F)
    lo = 0x40 ^ (((index * 3 + variant * 5) & 0x7F))
    return ((hi << 8) | lo) & 0xFFFF


def make_sc_dataset(sop_uid: str, *, variant: int, rows: int = 8,
                    cols: int = 8, instance_number: int = 1) -> Dataset:
    """Build an uncompressed Explicit VR LE Secondary Capture dataset."""
    n = rows * cols
    arr = np.array([pixel_value(i, variant) for i in range(n)], dtype="<u2")

    file_meta = FileMetaDataset()
    file_meta.MediaStorageSOPClassUID = UID(SC_CLASS)
    file_meta.MediaStorageSOPInstanceUID = UID(sop_uid)
    file_meta.TransferSyntaxUID = LE_TS
    file_meta.ImplementationClassUID = UID("1.2.826.0.1.3680043.9.5208.99002")
    file_meta.ImplementationVersionName = "MIG-E2E"

    ds = Dataset()
    ds.file_meta = file_meta
    ds.SOPClassUID = UID(SC_CLASS)
    ds.SOPInstanceUID = UID(sop_uid)
    ds.PatientName = "MIGRATION^TEST"
    ds.PatientID = SHARED_PATIENT_ID
    ds.StudyInstanceUID = SHARED_STUDY_UID
    ds.SeriesInstanceUID = SHARED_SERIES_UID
    ds.StudyDate = "20261209"
    ds.StudyTime = "120000"
    ds.AccessionNumber = "ACC-MIG"
    ds.StudyID = "STUDY-MIG"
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
    # A distinguishing field so replacements are detectable.
    ds.ImageComments = f"variant={variant}"
    ds.PixelData = arr.tobytes()
    return ds


def signature(ds: Dataset) -> dict:
    """Comparable identity/content signature for a retrieved dataset."""
    return {
        "sop": str(ds.SOPInstanceUID),
        "instance_number": int(ds.InstanceNumber),
        "comments": str(ds.ImageComments),
        "pixel_sha256": hashlib.sha256(ds.PixelData).hexdigest(),
        "rows": int(ds.Rows),
        "cols": int(ds.Columns),
        "patient_id": str(ds.PatientID),
        "study": str(ds.StudyInstanceUID),
        "series": str(ds.SeriesInstanceUID),
    }


# ---------------------------------------------------------------------------
# Process management
# ---------------------------------------------------------------------------
def launch_qrscp(args: list[str], log_path: str) -> subprocess.Popen:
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
    proc._log_file = log_f  # type: ignore[attr-defined]
    return proc


def stop_process(proc: subprocess.Popen, timeout: float = 8.0) -> None:
    if proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, 15)
    except ProcessLookupError:
        return
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, 9)
        proc.wait(timeout=timeout)
    log_f = getattr(proc, "_log_file", None)
    if log_f is not None:
        log_f.close()


# ---------------------------------------------------------------------------
# DICOM client helpers
# ---------------------------------------------------------------------------
def storage_ae(calling_ae: str) -> AE:
    ae = AE(ae_title=calling_ae)
    ae.maximum_pdu_size = 16382
    ae.acse_timeout = 60
    ae.dimse_timeout = 60
    ae.network_timeout = 60
    ae.add_requested_context(SecondaryCaptureImageStorage, [LE_TS])
    return ae


def query_ae(calling_ae: str) -> AE:
    ae = AE(ae_title=calling_ae)
    ae.acse_timeout = 60
    ae.dimse_timeout = 60
    ae.network_timeout = 60
    ae.add_requested_context(StudyRootQueryRetrieveInformationModelFind)
    ae.add_requested_context(StudyRootQueryRetrieveInformationModelGet)
    # C-GET opens a reverse Storage sub-connection on the same association.
    ae.add_requested_context(SecondaryCaptureImageStorage, [LE_TS])
    return ae


def image_level_query() -> Dataset:
    q = Dataset()
    q.QueryRetrieveLevel = "IMAGE"
    q.PatientID = SHARED_PATIENT_ID
    q.StudyInstanceUID = SHARED_STUDY_UID
    q.SeriesInstanceUID = SHARED_SERIES_UID
    q.SOPInstanceUID = None
    return q


def c_find_uids(assoc) -> list[str]:
    responses = assoc.send_c_find(
        image_level_query(), StudyRootQueryRetrieveInformationModelFind
    )
    uids = []
    for status, ds in responses:
        if status and status.Status == 0xFF00 and ds is not None:
            uids.append(str(ds.SOPInstanceUID))
        elif status and status.Status not in (0xFF00, 0x0000):
            raise RuntimeError(f"C-FIND failure status 0x{status.Status:04X}")
    return uids


def get_association(ae: AE, host: str, port: int, aet: str):
    role = build_role(SecondaryCaptureImageStorage, scp_role=True)
    store_box: list[Dataset] = []

    def handle_store(event):
        store_box.append(event.dataset)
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
    return assoc, store_box


def c_get_uid(assoc, store_box: list[Dataset], sop_uid: str) -> Dataset:
    q = Dataset()
    q.QueryRetrieveLevel = "IMAGE"
    q.PatientID = SHARED_PATIENT_ID
    q.StudyInstanceUID = SHARED_STUDY_UID
    q.SeriesInstanceUID = SHARED_SERIES_UID
    q.SOPInstanceUID = sop_uid

    store_box.clear()
    responses = assoc.send_c_get(q, StudyRootQueryRetrieveInformationModelGet)
    final_status = None
    for status, _ds in responses:
        if status is not None and status.Status != 0xFF00:
            final_status = status.Status
    if final_status != 0x0000:
        raise RuntimeError(f"C-GET failed with status {final_status}")
    if len(store_box) != 1:
        raise RuntimeError(
            f"C-GET expected 1 object for {sop_uid}, got {len(store_box)}"
        )
    return store_box[0]


# ---------------------------------------------------------------------------
# Shared state
# ---------------------------------------------------------------------------
@dataclass
class SharedState:
    lock: threading.Lock = field(default_factory=threading.Lock)
    # uid -> latest confirmed signature
    confirmed: dict[str, dict] = field(default_factory=dict)
    # uid -> all confirmed signatures (every replacement version)
    history: dict[str, list[dict]] = field(default_factory=dict)
    unexpected_failures: list[str] = field(default_factory=list)
    stores_acked: int = 0
    stop: threading.Event = field(default_factory=threading.Event)
    # Monotonic timestamps of every confirmation, to prove writes straddle
    # the routing switch.
    ack_times: list[float] = field(default_factory=list)
    switch_time: float | None = None

    def record_ack(self, sig: dict):
        with self.lock:
            self.confirmed[sig["sop"]] = sig
            self.history.setdefault(sig["sop"], []).append(sig)
            self.stores_acked += 1
            self.ack_times.append(time.monotonic())


# ---------------------------------------------------------------------------
# Acquisition workload
# ---------------------------------------------------------------------------
def acquisition_worker(worker_id: int, host: str, port: int, aet: str,
                       state: SharedState, new_uid_pool: list[str],
                       update_uid: str, rounds: int) -> None:
    """One acquisition client: persistent store association + writes."""
    calling = f"ACQ-{worker_id}"
    ae = storage_ae(calling)
    # Association established BEFORE the switch and reused throughout.
    assoc = ae.associate(host, port, ae_title=aet)
    if not assoc.is_established:
        state.unexpected_failures.append(f"{calling}: association rejected")
        return

    try:
        for rnd in range(rounds):
            if state.stop.is_set():
                break

            # 1) A brand-new instance with a unique UID.
            new_uid = new_uid_pool[rnd]
            ds_new = make_sc_dataset(
                new_uid,
                variant=100 + worker_id * 10 + rnd,
                instance_number=(rnd + 1) * 10 + worker_id,
            )
            try:
                status = assoc.send_c_store(ds_new)
                if status is None or status.Status != 0x0000:
                    state.unexpected_failures.append(
                        f"{calling}: new store {new_uid} status "
                        f"{None if status is None else hex(status.Status)}"
                    )
                    continue
                state.record_ack(signature(ds_new))
            except Exception as exc:  # noqa: BLE001
                state.unexpected_failures.append(
                    f"{calling}: new store {new_uid} raised {exc!r}"
                )
                continue

            # 2) A same-UID replacement of the shared update instance.
            ds_upd = make_sc_dataset(
                update_uid,
                variant=200 + worker_id * 100 + rnd,
                instance_number=900 + rnd,
            )
            try:
                status = assoc.send_c_store(ds_upd)
                if status is None or status.Status != 0x0000:
                    state.unexpected_failures.append(
                        f"{calling}: update store {update_uid} status "
                        f"{None if status is None else hex(status.Status)}"
                    )
                    continue
                state.record_ack(signature(ds_upd))
            except Exception as exc:  # noqa: BLE001
                state.unexpected_failures.append(
                    f"{calling}: update store {update_uid} raised {exc!r}"
                )
    finally:
        if assoc.is_alive:
            assoc.release()
        ae.shutdown()


def query_worker(host: str, port: int, aet: str, state: SharedState,
                 phase_label: str, deadline: float) -> None:
    """Independent association continuously validating confirmed data."""
    ae = query_ae("QUERY-SCU")
    find_assoc = ae.associate(host, port, ae_title=aet)
    if not find_assoc.is_established:
        state.unexpected_failures.append(f"query({phase_label}): assoc rejected")
        return
    get_assoc, box = get_association(ae, host, port, aet)

    try:
        while time.monotonic() < deadline and not state.stop.is_set():
            # Snapshot the currently confirmed UIDs.
            with state.lock:
                confirmed_snapshot = dict(state.confirmed)
            if not confirmed_snapshot:
                time.sleep(0.02)
                continue

            # C-FIND must list every confirmed UID (eventually consistent;
            # retry briefly because a store may be confirmed between the
            # catalog read and the worker snapshot).
            try:
                found = set(c_find_uids(find_assoc))
            except Exception as exc:  # noqa: BLE001
                state.unexpected_failures.append(
                    f"query({phase_label}): C-FIND raised {exc!r}"
                )
                time.sleep(0.05)
                continue

            missing = set(confirmed_snapshot) - found
            if missing:
                # Allow a small grace window for in-flight visibility.
                time.sleep(0.1)
                try:
                    found = set(c_find_uids(find_assoc))
                except Exception as exc:  # noqa: BLE001
                    state.unexpected_failures.append(
                        f"query({phase_label}): C-FIND retry raised {exc!r}"
                    )
                    continue
                missing = set(confirmed_snapshot) - found
                if missing:
                    state.unexpected_failures.append(
                        f"query({phase_label}): confirmed UIDs missing from "
                        f"C-FIND: {sorted(missing)[:3]}"
                    )

            # C-GET a sample of confirmed UIDs and compare full content.
            # A read overlapping a same-UID update may legitimately return
            # either the pre- or post-update version, so the retrieved object
            # is accepted when it matches *any* confirmed version of the UID.
            # The stronger invariant is that the object is a complete,
            # confirmed object (its exact bytes were acknowledged) rather
            # than a torn or downgraded copy.
            for uid in list(confirmed_snapshot)[:: max(1, len(confirmed_snapshot) // 4 + 1)]:
                try:
                    got = c_get_uid(get_assoc, box, uid)
                except Exception as exc:  # noqa: BLE001
                    state.unexpected_failures.append(
                        f"query({phase_label}): C-GET {uid} raised {exc!r}"
                    )
                    continue
                got_sig = signature(got)
                with state.lock:
                    confirmed_versions = list(state.history.get(uid, []))
                if got_sig not in confirmed_versions:
                    state.unexpected_failures.append(
                        f"query({phase_label}): C-GET returned an unconfirmed "
                        f"object for {uid}\n  got={got_sig}\n  known="
                        f"{[v['comments'] for v in confirmed_versions]}"
                    )
            time.sleep(0.05)
    finally:
        for assoc in (find_assoc, get_assoc):
            if assoc.is_alive:
                assoc.release()
        ae.shutdown()


# ---------------------------------------------------------------------------
# Scenario orchestration
# ---------------------------------------------------------------------------
def reset_pg(pg_url: str) -> None:
    """Drop and recreate the public schema so the target starts empty."""
    import sqlalchemy

    engine = sqlalchemy.create_engine(pg_url)
    with engine.begin() as conn:
        conn.exec_driver_sql("DROP SCHEMA public CASCADE")
        conn.exec_driver_sql("CREATE SCHEMA public")
    engine.dispose()


def seed_source_via_legacy(host: str, port: int, aet: str,
                           state: SharedState) -> None:
    """Store the initial pre-migration archive contents."""
    ae = storage_ae("SEED-SCU")
    assoc = ae.associate(host, port, ae_title=aet)
    assert assoc.is_established, "could not associate to seed legacy archive"
    seed_uids = []
    try:
        for i in range(30):
            uid = f"1.2.826.0.1.3680043.9.5208.500.{i}"
            ds = make_sc_dataset(uid, variant=10 + i, instance_number=i + 1)
            status = assoc.send_c_store(ds)
            assert status is not None and status.Status == 0x0000
            state.record_ack(signature(ds))
            seed_uids.append(uid)
    finally:
        assoc.release()
        ae.shutdown()
    return seed_uids


def seed_target_preexisting(pg_url: str, target_store: str) -> list[str]:
    """Put a distinct-UID batch directly into the target catalog."""
    from pynetdicom.apps.qrscp import catalog

    backend = catalog.NormalizedBackend("target", pg_url, target_store)
    catalog.NBase.metadata.drop_all(backend.engine)
    backend.create_schema()
    session = backend.session()
    pre_uids = []
    try:
        for i in range(4):
            uid = f"1.2.826.0.1.3680043.9.5208.900.{i}"
            ds = make_sc_dataset(uid, variant=90 + i, instance_number=50 + i)
            h = catalog.hash_dataset(ds)
            path = catalog.store_object(ds, target_store, uid, h)
            backend.upsert(ds, path, h, session)
            pre_uids.append(uid)
        session.commit()
    finally:
        session.close()
        backend.dispose()
    return pre_uids


def main() -> int:
    pg_url = os.environ.get("QRSCP_PG_URL", DEFAULT_PG_URL)
    port = int(os.environ.get("QRSCP_PORT", "0")) or free_port()
    aet = "QRSCP"

    if os.path.exists(WORKDIR):
        shutil.rmtree(WORKDIR)
    source_store = os.path.join(WORKDIR, "source_store")
    target_store = os.path.join(WORKDIR, "target_store")
    os.makedirs(source_store)
    os.makedirs(target_store)
    source_db = os.path.join(WORKDIR, "source.sqlite")
    state_file = os.path.join(WORKDIR, "migration_state.json")
    log_dir = os.path.join(WORKDIR, "logs")
    os.makedirs(log_dir)

    print(f"[setup] workdir={WORKDIR} port={port} pg={pg_url}", flush=True)
    reset_pg(pg_url)

    state = SharedState()

    # ---- Phase 0: legacy archive, populate source ------------------------
    legacy_args = [
        "--database-location", source_db,
        "--instance-location", source_store,
        "--port", str(port), "--ae-title", aet,
        "--bind-address", "127.0.0.1", "-q",
    ]
    legacy = launch_qrscp(legacy_args, os.path.join(log_dir, "legacy.log"))
    wait_port("127.0.0.1", port, process=legacy)
    seed_uids = seed_source_via_legacy("127.0.0.1", port, aet, state)
    print(f"[seed] source instances: {len(seed_uids)}", flush=True)
    stop_process(legacy)

    # ---- Pre-existing target data with distinct SOP Instance UIDs --------
    pre_uids = seed_target_preexisting(pg_url, target_store)
    print(f"[seed] pre-existing target instances: {len(pre_uids)}", flush=True)

    # ---- Phase 1: start migration server ---------------------------------
    mig_args = [
        "--database-location", source_db,
        "--instance-location", source_store,
        "--target-database-url", pg_url,
        "--target-instance-location", target_store,
        "--migration-state", state_file,
        "--migrate",
        "--port", str(port), "--ae-title", aet,
        "--bind-address", "127.0.0.1", "-q",
    ]
    server = launch_qrscp(mig_args, os.path.join(log_dir, "migration.log"))
    wait_port("127.0.0.1", port, process=server)

    # Dedicated update UID reused by both acquisition clients.
    update_uid = "1.2.826.0.1.3680043.9.5208.600.0"
    # An initial version of the update instance exists in the source.
    initial_update = make_sc_dataset(update_uid, variant=1, instance_number=1)
    ae = storage_ae("SEED-SCU")
    # Re-seed through a quick legacy-independent direct source write is not
    # possible now; instead send it through the migrating server first.
    assoc = ae.associate("127.0.0.1", port, ae_title=aet)
    assert assoc.is_established
    status = assoc.send_c_store(initial_update)
    assert status is not None and status.Status == 0x0000
    state.record_ack(signature(initial_update))
    assoc.release()
    ae.shutdown()

    rounds = 12
    pools = [
        [f"1.2.826.0.1.3680043.9.5208.7{wid}.{r}" for r in range(rounds)]
        for wid in (1, 2)
    ]

    # Query worker runs across the whole migration window.
    query_deadline = time.monotonic() + 45
    qthread = threading.Thread(
        target=query_worker,
        args=("127.0.0.1", port, aet, state, "migrating", query_deadline),
        name="query-during-migration",
        daemon=True,
    )
    qthread.start()

    # Two acquisition clients on independent persistent associations.
    writers = [
        threading.Thread(
            target=acquisition_worker,
            args=(wid, "127.0.0.1", port, aet, state, pools[wid - 1],
                  update_uid, rounds),
            name=f"acq-{wid}",
            daemon=True,
        )
        for wid in (1, 2)
    ]
    for t in writers:
        t.start()
        time.sleep(0.05)  # stagger, but both write concurrently

    # Wait for the switch to complete while writes continue.
    switched = False
    switch_deadline = time.monotonic() + 40
    while time.monotonic() < switch_deadline:
        if os.path.exists(state_file):
            try:
                with open(state_file, "r", encoding="utf-8") as f:
                    mig_state = json.load(f)
                if mig_state.get("phase") == "sole_target":
                    switched = True
                    with state.lock:
                        if state.switch_time is None:
                            state.switch_time = time.monotonic()
                    break
                if mig_state.get("error"):
                    raise RuntimeError(
                        f"migration worker error: {mig_state['error']}"
                    )
            except json.JSONDecodeError:
                pass
        time.sleep(0.1)
    print(f"[switch] switched={switched} (writes still running)", flush=True)

    for t in writers:
        t.join(timeout=60)
    state.stop.set()
    qthread.join(timeout=20)

    if not switched:
        print("[FAIL] migration did not switch in time", flush=True)
        return 1

    # Prove the routing switch genuinely overlapped in-flight writes: the
    # acquisition associations (established before the switch) must have
    # confirmed stores both before and after the switch instant, with no
    # reconnect and no failures.
    with state.lock:
        switch_at = state.switch_time
        acks = sorted(state.ack_times)
        before = sum(1 for t in acks if t < switch_at)
        after = sum(1 for t in acks if t >= switch_at)
    print(
        f"[overlap] confirmed stores: {before} before switch, "
        f"{after} after switch (switch_at={switch_at is not None})",
        flush=True,
    )
    if before == 0 or after == 0:
        state.unexpected_failures.append(
            f"switch did not overlap writes (before={before}, after={after})"
        )

    # ---- Phase 2: post-switch validation on the same process -------------
    post_failures = validate_catalog(
        "127.0.0.1", port, aet, state, pre_uids, seed_uids, update_uid,
        label="post-switch",
    )

    stop_process(server)

    # ---- Phase 3: remove source volume, restart target-only --------------
    shutil.rmtree(source_store)
    os.remove(source_db)
    print("[restart] source catalog and volume removed", flush=True)

    restart_args = [
        "--target-database-url", pg_url,
        "--target-instance-location", target_store,
        "--migration-state", state_file,
        "--port", str(port), "--ae-title", aet,
        "--bind-address", "127.0.0.1", "-q",
    ]
    restarted = launch_qrscp(restart_args, os.path.join(log_dir, "restart.log"))
    wait_port("127.0.0.1", port, process=restarted)

    restart_failures = validate_catalog(
        "127.0.0.1", port, aet, state, pre_uids, seed_uids, update_uid,
        label="restart",
    )

    # New images must continue to be accepted after the source is gone.
    post_restart_uids = []
    ae = storage_ae("POST-RESTART-SCU")
    assoc = ae.associate("127.0.0.1", port, ae_title=aet)
    assert assoc.is_established
    try:
        for i in range(3):
            uid = f"1.2.826.0.1.3680043.9.5208.950.{i}"
            ds = make_sc_dataset(uid, variant=300 + i, instance_number=70 + i)
            status = assoc.send_c_store(ds)
            if status is None or status.Status != 0x0000:
                restart_failures.append(
                    f"restart: new store {uid} failed "
                    f"{None if status is None else hex(status.Status)}"
                )
                continue
            state.record_ack(signature(ds))
            post_restart_uids.append(uid)
    finally:
        assoc.release()
        ae.shutdown()

    if post_restart_uids:
        restart_failures.extend(
            validate_catalog(
                "127.0.0.1", port, aet, state, pre_uids, seed_uids,
                update_uid, label="restart-after-new",
            )
        )

    stop_process(restarted)

    # ---- Report ----------------------------------------------------------
    all_failures = list(state.unexpected_failures) + post_failures + restart_failures
    report = {
        "switched": switched,
        "stores_acked": state.stores_acked,
        "distinct_confirmed_uids": len(state.confirmed),
        "update_versions_recorded": len(state.history.get(update_uid, [])),
        "unexpected_failures": all_failures,
        "source_seed": seed_uids,
        "target_preexisting": pre_uids,
        "post_restart_new": post_restart_uids,
    }
    report_path = os.path.join(WORKDIR, "e2e_report.json")
    with open(report_path, "w", encoding="utf-8") as f:
        json.dump(report, f, indent=2, sort_keys=True)

    print(json.dumps(report, indent=2, sort_keys=True), flush=True)
    if all_failures:
        print(f"\n[FAIL] {len(all_failures)} unexpected failure(s)", flush=True)
        return 1
    print("\n[PASS] online migration E2E succeeded with zero unexpected "
          "failures", flush=True)
    return 0


def validate_catalog(host: str, port: int, aet: str, state: SharedState,
                     pre_uids: list[str], seed_uids: list[str],
                     update_uid: str, label: str) -> list[str]:
    """Assert C-FIND/C-GET contents match every confirmed store."""
    failures: list[str] = []
    short_label = "VP" if label.startswith("post") else "VR"
    ae = query_ae(f"VAL-{short_label}")
    find_assoc = ae.associate(host, port, ae_title=aet)
    if not find_assoc.is_established:
        return [f"{label}: validation association rejected"]
    get_assoc, box = get_association(ae, host, port, aet)

    try:
        found = set(c_find_uids(find_assoc))

        # All source, pre-existing target and confirmed UIDs are present.
        expected = set(state.confirmed) | set(pre_uids) | set(seed_uids)
        missing = expected - found
        extra = found - expected
        if missing:
            failures.append(f"{label}: missing C-FIND UIDs {sorted(missing)}")
        if extra:
            failures.append(f"{label}: unexpected C-FIND UIDs {sorted(extra)}")

        # Every confirmed instance retrieves with exact fields and pixels.
        for uid, expected_sig in state.confirmed.items():
            try:
                got = c_get_uid(get_assoc, box, uid)
            except Exception as exc:  # noqa: BLE001
                failures.append(f"{label}: C-GET {uid} raised {exc!r}")
                continue
            got_sig = signature(got)
            if got_sig != expected_sig:
                failures.append(
                    f"{label}: mismatch for {uid}\n expected={expected_sig}\n "
                    f"got={got_sig}"
                )

        # The latest update version must be the one currently served.
        latest = state.confirmed[update_uid]
        got = c_get_uid(get_assoc, box, update_uid)
        if signature(got) != latest:
            failures.append(
                f"{label}: update UID not serving latest confirmed version"
            )

        # Local numbers may collide; distinct SOP UIDs must remain distinct.
        if len(found) != len(expected):
            failures.append(
                f"{label}: distinct UID count collapsed "
                f"({len(found)} found vs {len(expected)} expected)"
            )
    finally:
        for assoc in (find_assoc, get_assoc):
            if assoc.is_alive:
                assoc.release()
        ae.shutdown()
    return failures


if __name__ == "__main__":
    sys.exit(main())
