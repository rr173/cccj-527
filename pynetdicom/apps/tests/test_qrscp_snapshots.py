"""Unit tests for the optional qrscp named-snapshot feature.

The snapshot store is a SQLite-only, single-catalog feature, so these tests
exercise :class:`~pynetdicom.apps.qrscp.snapshots.SnapshotStore` directly
(versioning, snapshot views, read leases, reclamation and crash recovery).
The end-to-end DIMSE behaviour, including the private snapshot element in
C-FIND/C-GET identifiers, is covered by ``forward_verify/run_snapshots.py``.
"""

import os

import importlib.util

import pytest

HAVE_SQLALCHEMY = importlib.util.find_spec("sqlalchemy") is not None

import numpy as np
from pydicom.dataset import Dataset, FileMetaDataset
from pydicom.uid import (
    ExplicitVRLittleEndian,
    SecondaryCaptureImageStorage,
    UID,
)

from pynetdicom.sop_class import (
    StudyRootQueryRetrieveInformationModelFind,
    StudyRootQueryRetrieveInformationModelGet,
)

if HAVE_SQLALCHEMY:
    from pynetdicom.apps.qrscp import db
    from pynetdicom.apps.qrscp.snapshots import (
        SnapshotExists,
        SnapshotStore,
        SnapshotUnavailable,
        SnapObject,
        SnapRead,
        SnapSnapshot,
        extract_snapshot_name,
        SNAPSHOT_CREATOR_TAG,
        SNAPSHOT_NAME_TAG,
    )


STUDY_UID = "1.2.826.0.1.3680043.9.5208.800.1"
SERIES_UID = "1.2.826.0.1.3680043.9.5208.800.1.1"
PATIENT_ID = "PID-SNAP"


def _make_dataset(uid, variant, *, rows=8, cols=8, instance_number=None):
    """Build an uncompressed Explicit VR LE Secondary Capture dataset."""
    n = rows * cols
    rng = np.random.default_rng(variant)
    arr = rng.integers(0, 65535, n, dtype="<u2")

    file_meta = FileMetaDataset()
    file_meta.MediaStorageSOPClassUID = UID(str(SecondaryCaptureImageStorage))
    file_meta.MediaStorageSOPInstanceUID = UID(uid)
    file_meta.TransferSyntaxUID = ExplicitVRLittleEndian
    file_meta.ImplementationClassUID = UID("1.2.826.0.1.3680043.9.5208.8002")
    file_meta.ImplementationVersionName = "SNAP-TEST"

    ds = Dataset()
    ds.file_meta = file_meta
    ds.SOPClassUID = SecondaryCaptureImageStorage
    ds.SOPInstanceUID = UID(uid)
    ds.PatientName = "SNAPSHOT^TEST"
    ds.PatientID = PATIENT_ID
    ds.StudyInstanceUID = STUDY_UID
    ds.SeriesInstanceUID = SERIES_UID
    ds.StudyDate = "20261209"
    ds.StudyTime = "120000"
    ds.AccessionNumber = "ACC-SNAP"
    ds.StudyID = "STUDY-SNAP"
    ds.Modality = "SC"
    ds.SeriesNumber = 1
    ds.InstanceNumber = variant if instance_number is None else instance_number
    ds.Rows = rows
    ds.Columns = cols
    ds.SamplesPerPixel = 1
    ds.BitsAllocated = 16
    ds.BitsStored = 16
    ds.HighBit = 15
    ds.PixelRepresentation = 0
    ds.PhotometricInterpretation = "MONOCHROME2"
    ds.ImageComments = f"variant={variant}"
    ds.PixelData = arr.tobytes()
    return ds


def _image_query(uid=None):
    q = Dataset()
    q.QueryRetrieveLevel = "IMAGE"
    q.StudyInstanceUID = STUDY_UID
    q.SeriesInstanceUID = SERIES_UID
    q.SOPInstanceUID = uid
    return q


def _instance_numbers(rows):
    return sorted(int(r.instance_number) for r in rows)


@pytest.mark.skipif(not HAVE_SQLALCHEMY, reason="Requires sqlalchemy")
class SnapshotBase:
    @pytest.fixture
    def store(self, tmp_path):
        storage = tmp_path / "instances"
        storage.mkdir()
        db_url = f"sqlite:///{tmp_path / 'qr.sqlite'}"
        db.create(db_url)
        s = SnapshotStore(db_url, str(storage))
        s.initialize()
        yield s
        s.shutdown()


class TestSnapshotStore(SnapshotBase):
    def test_versioning_and_current_view(self, store):
        uid = "1.2.826.0.1.3680043.9.5208.801.1"
        for variant in (1, 2, 3):
            store.store(_make_dataset(uid, variant))

        rows = store.find(
            StudyRootQueryRetrieveInformationModelFind, _image_query()
        )
        assert _instance_numbers(rows) == [3]
        session = store.session()
        try:
            assert session.query(SnapObject).count() == 3
            seqs = [
                row[0]
                for row in session.query(SnapObject.commit_seq).order_by(
                    SnapObject.commit_seq
                )
            ]
            assert seqs == [1, 2, 3]
        finally:
            session.close()

    def test_snapshot_freezes_version_at_creation(self, store):
        uid = "1.2.826.0.1.3680043.9.5208.801.2"
        store.store(_make_dataset(uid, 1))
        store.create_snapshot("s1")
        store.store(_make_dataset(uid, 2))
        store.create_snapshot("s2")
        store.store(_make_dataset(uid, 3))

        assert _instance_numbers(
            store.find(
                StudyRootQueryRetrieveInformationModelFind, _image_query()
            )
        ) == [3]
        assert _instance_numbers(
            store.find(
                StudyRootQueryRetrieveInformationModelFind,
                _image_query(),
                snapshot_name="s1",
            )
        ) == [1]
        assert _instance_numbers(
            store.find(
                StudyRootQueryRetrieveInformationModelFind,
                _image_query(),
                snapshot_name="s2",
            )
        ) == [2]

    def test_snapshot_excludes_later_additions(self, store):
        uid_a = "1.2.826.0.1.3680043.9.5208.801.3"
        store.store(_make_dataset(uid_a, 1))
        store.create_snapshot("early")

        uid_b = "1.2.826.0.1.3680043.9.5208.801.4"
        store.store(_make_dataset(uid_b, 2))

        snap_rows = store.find(
            StudyRootQueryRetrieveInformationModelFind,
            _image_query(),
            snapshot_name="early",
        )
        assert sorted(r.sop_instance_uid for r in snap_rows) == [uid_a]

        current = store.find(
            StudyRootQueryRetrieveInformationModelFind, _image_query()
        )
        assert sorted(r.sop_instance_uid for r in current) == [uid_a, uid_b]

    def test_repeated_reads_are_stable_across_restart(self, store, tmp_path):
        uid = "1.2.826.0.1.3680043.9.5208.801.5"
        store.store(_make_dataset(uid, 1))
        store.create_snapshot("fixed")
        store.store(_make_dataset(uid, 2))

        def read_fixed():
            rows = store.find(
                StudyRootQueryRetrieveInformationModelFind,
                _image_query(),
                snapshot_name="fixed",
            )
            return _instance_numbers(rows)

        assert read_fixed() == [1]
        store.shutdown()

        reopened = SnapshotStore(
            f"sqlite:///{tmp_path / 'qr.sqlite'}",
            str(tmp_path / "instances"),
        )
        reopened.initialize()
        try:
            rows = reopened.find(
                StudyRootQueryRetrieveInformationModelFind,
                _image_query(),
                snapshot_name="fixed",
            )
            assert _instance_numbers(rows) == [1]
        finally:
            reopened.shutdown()

    def test_create_duplicate_rejected(self, store):
        uid = "1.2.826.0.1.3680043.9.5208.801.6"
        store.store(_make_dataset(uid, 1))
        store.create_snapshot("dup")
        with pytest.raises(SnapshotExists):
            store.create_snapshot("dup")

    def test_released_snapshot_rejected_but_name_reusable(self, store):
        uid = "1.2.826.0.1.3680043.9.5208.801.7"
        store.store(_make_dataset(uid, 1))
        store.create_snapshot("gone")
        store.release_snapshot("gone")

        with pytest.raises(SnapshotUnavailable):
            store.find(
                StudyRootQueryRetrieveInformationModelFind,
                _image_query(),
                snapshot_name="gone",
            )
        with pytest.raises(SnapshotUnavailable):
            store.release_snapshot("gone")

        # A released name may be reused for a fresh snapshot.
        store.store(_make_dataset(uid, 2))
        store.create_snapshot("gone")
        rows = store.find(
            StudyRootQueryRetrieveInformationModelFind,
            _image_query(),
            snapshot_name="gone",
        )
        assert _instance_numbers(rows) == [2]

    def test_unknown_snapshot_rejected(self, store):
        with pytest.raises(SnapshotUnavailable):
            store.find(
                StudyRootQueryRetrieveInformationModelFind,
                _image_query(),
                snapshot_name="nope",
            )

    def test_invalid_snapshot_name(self, store):
        for bad in ("", "   ", "a/b", "a\\b", "x" * 129, None):
            with pytest.raises(Exception):
                store.create_snapshot(bad)

    def test_list_snapshots(self, store):
        uid = "1.2.826.0.1.3680043.9.5208.801.8"
        store.store(_make_dataset(uid, 1))
        store.create_snapshot("alpha")
        store.create_snapshot("beta")
        names = [item["name"] for item in store.list_snapshots()]
        assert names == ["alpha", "beta"]
        assert all(item["released"] is False for item in store.list_snapshots())

    def test_read_lease_pins_objects_through_release_and_reclaim(self, store):
        uid = "1.2.826.0.1.3680043.9.5208.801.9"
        store.store(_make_dataset(uid, 1))
        store.create_snapshot("held")
        store.store(_make_dataset(uid, 2))

        # The C-GET begins while the snapshot is still live, opening a lease
        # that pins the v1 object.
        read_id, matches = store.open_read(
            StudyRootQueryRetrieveInformationModelGet,
            _image_query(uid),
            snapshot_name="held",
        )
        assert len(matches) == 1
        pinned_path = matches[0].filename
        assert os.path.exists(pinned_path)

        # Releasing the snapshot blocks new requests but must not break the
        # in-flight read.
        store.release_snapshot("held")
        with pytest.raises(SnapshotUnavailable):
            store.open_read(
                StudyRootQueryRetrieveInformationModelGet,
                _image_query(uid),
                snapshot_name="held",
            )

        # Reclaim must not touch the leased file even though the snapshot
        # has been released.
        result = store.reclaim()
        assert result["objects_reclaimed"] == 0
        assert os.path.exists(pinned_path)

        store.close_read(read_id)
        result = store.reclaim()
        assert result["objects_reclaimed"] >= 1
        assert not os.path.exists(pinned_path)

    def test_open_read_rejects_released_snapshot(self, store):
        uid = "1.2.826.0.1.3680043.9.5208.801.10"
        store.store(_make_dataset(uid, 1))
        store.create_snapshot("temp")
        store.release_snapshot("temp")
        with pytest.raises(SnapshotUnavailable):
            store.open_read(
                StudyRootQueryRetrieveInformationModelGet,
                _image_query(uid),
                snapshot_name="temp",
            )

    def test_reclaim_keeps_live_snapshot_history(self, store):
        uid = "1.2.826.0.1.3680043.9.5208.801.11"
        store.store(_make_dataset(uid, 1))
        store.create_snapshot("keep")
        store.store(_make_dataset(uid, 2))
        store.store(_make_dataset(uid, 3))

        # v1 and v3 remain needed (snapshot + current); only v2 is orphaned.
        result = store.reclaim()
        assert result["objects_reclaimed"] == 1

        assert _instance_numbers(
            store.find(
                StudyRootQueryRetrieveInformationModelFind,
                _image_query(),
                snapshot_name="keep",
            )
        ) == [1]
        assert _instance_numbers(
            store.find(
                StudyRootQueryRetrieveInformationModelFind, _image_query()
            )
        ) == [3]

    def test_reclaim_removes_all_after_release(self, store):
        uid = "1.2.826.0.1.3680043.9.5208.801.12"
        for variant in (1, 2):
            store.store(_make_dataset(uid, variant))
        store.create_snapshot("ephemeral")
        store.store(_make_dataset(uid, 3))
        store.release_snapshot("ephemeral")

        result = store.reclaim()
        # v1, v2 no longer needed; v3 is the current view.
        assert result["objects_reclaimed"] == 2
        session = store.session()
        try:
            remaining = session.query(SnapObject).all()
            assert len(remaining) == 1
            assert int(remaining[0].instance_number) == 3
        finally:
            session.close()

    def test_stale_leases_cleared_on_restart(self, store, tmp_path):
        uid = "1.2.826.0.1.3680043.9.5208.801.13"
        store.store(_make_dataset(uid, 1))
        store.open_read(
            StudyRootQueryRetrieveInformationModelGet, _image_query(uid)
        )
        store.shutdown()

        reopened = SnapshotStore(
            f"sqlite:///{tmp_path / 'qr.sqlite'}",
            str(tmp_path / "instances"),
        )
        reopened.initialize(recovery=True)
        try:
            session = reopened.session()
            try:
                assert session.query(SnapRead).count() == 0
            finally:
                session.close()
        finally:
            reopened.shutdown()

    def test_non_recovery_init_preserves_live_leases(self, store, tmp_path):
        """Administration-style initialisation must not clear in-flight leases."""
        uid = "1.2.826.0.1.3680043.9.5208.801.14"
        store.store(_make_dataset(uid, 1))
        read_id, _ = store.open_read(
            StudyRootQueryRetrieveInformationModelGet, _image_query(uid)
        )

        # A second handle (e.g. an admin command while the server runs) uses
        # the default, non-recovery initialisation and leaves the lease alone.
        admin = SnapshotStore(
            f"sqlite:///{tmp_path / 'qr.sqlite'}",
            str(tmp_path / "instances"),
        )
        admin.initialize()
        try:
            session = admin.session()
            try:
                assert session.query(SnapRead).count() == 1
            finally:
                session.close()
        finally:
            admin.shutdown()
        store.close_read(read_id)

    def test_stale_temp_files_removed_on_restart(self, store, tmp_path):
        objects_dir = tmp_path / "instances" / "objects"
        stale = objects_dir / ".snap-tmp-leftover"
        stale.write_bytes(b"partial")

        store.shutdown()
        reopened = SnapshotStore(
            f"sqlite:///{tmp_path / 'qr.sqlite'}",
            str(tmp_path / "instances"),
        )
        reopened.initialize(recovery=True)
        try:
            assert not stale.exists()
        finally:
            reopened.shutdown()

    def test_non_recovery_init_keeps_unknown_files(self, store, tmp_path):
        """Non-recovery init must not delete object files another process may
        be about to reference."""
        objects_dir = tmp_path / "instances" / "objects"
        unknown = objects_dir / "unknown-object-file"
        unknown.write_bytes(b"maybe-in-flight")

        admin = SnapshotStore(
            f"sqlite:///{tmp_path / 'qr.sqlite'}",
            str(tmp_path / "instances"),
        )
        admin.initialize()
        try:
            assert unknown.exists()
        finally:
            admin.shutdown()

        # Startup recovery does remove it once no writer is active.
        store.shutdown()
        recovered = SnapshotStore(
            f"sqlite:///{tmp_path / 'qr.sqlite'}",
            str(tmp_path / "instances"),
        )
        recovered.initialize(recovery=True)
        try:
            assert not unknown.exists()
        finally:
            recovered.shutdown()


class TestLegacyAdoption(SnapshotBase):
    def test_existing_archive_adopted_without_migration(self, store, tmp_path):
        """An archive populated through the legacy path is adopted lazily."""
        uid = "1.2.826.0.1.3680043.9.5208.802.1"
        ds = _make_dataset(uid, 7)
        legacy_path = os.path.join(str(tmp_path / "instances"), uid)
        ds.save_as(legacy_path, write_like_original=False)

        session = store.session()
        try:
            db.add_instance(ds, session, legacy_path)
        finally:
            session.close()

        # Enabling snapshots and creating one adopts the existing row.
        store.create_snapshot("baseline")

        rows = store.find(
            StudyRootQueryRetrieveInformationModelFind,
            _image_query(uid),
            snapshot_name="baseline",
        )
        assert _instance_numbers(rows) == [7]

        # The adopted object is now served from the immutable store.
        assert rows[0].filename.startswith(
            os.path.join(str(tmp_path / "instances"), "objects")
        )

        # A replacement creates a new version; the baseline still resolves
        # to the adopted original after restart.
        store.store(_make_dataset(uid, 8))
        store.shutdown()
        reopened = SnapshotStore(
            f"sqlite:///{tmp_path / 'qr.sqlite'}",
            str(tmp_path / "instances"),
        )
        reopened.initialize()
        try:
            rows = reopened.find(
                StudyRootQueryRetrieveInformationModelFind,
                _image_query(uid),
                snapshot_name="baseline",
            )
            assert _instance_numbers(rows) == [7]
            current = reopened.find(
                StudyRootQueryRetrieveInformationModelFind, _image_query(uid)
            )
            assert _instance_numbers(current) == [8]
        finally:
            reopened.shutdown()


class TestSnapshotIdentifierElement:
    def test_extract_removes_private_elements(self):
        q = _image_query()
        q.add_new(SNAPSHOT_CREATOR_TAG, "LO", "QRSCPPY")
        q.add_new(SNAPSHOT_NAME_TAG, "LO", "snap-x")
        assert extract_snapshot_name(q) == "snap-x"
        assert SNAPSHOT_NAME_TAG not in q
        assert SNAPSHOT_CREATOR_TAG not in q
        # Standard keys remain untouched.
        assert "SOPInstanceUID" in q
        assert "QueryRetrieveLevel" in q

    def test_extract_returns_none_without_element(self):
        q = _image_query()
        assert extract_snapshot_name(q) is None

    def test_extract_blank_treated_as_none(self):
        q = _image_query()
        q.add_new(SNAPSHOT_CREATOR_TAG, "LO", "QRSCPPY")
        q.add_new(SNAPSHOT_NAME_TAG, "LO", "   ")
        assert extract_snapshot_name(q) is None
        assert SNAPSHOT_NAME_TAG not in q

    def test_extract_decodes_un_vr_bytes(self):
        # Over the wire the private element is decoded as VR UN with raw
        # bytes when no private dictionary is registered.
        q = _image_query()
        q.add_new(SNAPSHOT_CREATOR_TAG, "LO", "QRSCPPY")
        q.add_new(SNAPSHOT_NAME_TAG, "UN", b"snap-bytes")
        assert extract_snapshot_name(q) == "snap-bytes"
        assert SNAPSHOT_NAME_TAG not in q
        assert SNAPSHOT_CREATOR_TAG not in q


class TestCrashConsistency(SnapshotBase):
    def test_uncommitted_store_invisible_after_rollback(self, store):
        uid = "1.2.826.0.1.3680043.9.5208.803.1"
        store.store(_make_dataset(uid, 1))
        before = store.find(
            StudyRootQueryRetrieveInformationModelFind, _image_query()
        )
        assert len(before) == 1

        # Simulate a torn update: a session that inserts a version but never
        # commits. No view may expose it.
        session = store.session()
        try:
            session.add(
                SnapObject(
                    commit_seq=999,
                    sop_instance_uid=uid,
                    filename="/nonexistent/torn",
                    content_hash="z" * 64,
                    **{},
                )
            )
            session.flush()
            session.rollback()
        finally:
            session.close()

        rows = store.find(
            StudyRootQueryRetrieveInformationModelFind, _image_query()
        )
        assert len(rows) == 1
        assert int(rows[0].instance_number) == 1

    def test_snapshot_rows_survive_reopen(self, store, tmp_path):
        uid = "1.2.826.0.1.3680043.9.5208.803.2"
        store.store(_make_dataset(uid, 1))
        store.create_snapshot("durable")
        store.shutdown()

        reopened = SnapshotStore(
            f"sqlite:///{tmp_path / 'qr.sqlite'}",
            str(tmp_path / "instances"),
        )
        reopened.initialize()
        try:
            session = reopened.session()
            try:
                snap = session.get(SnapSnapshot, "durable")
                assert snap is not None and snap.released is False
            finally:
                session.close()
        finally:
            reopened.shutdown()

    def test_concurrent_same_uid_stores_preserve_every_version(self, store):
        """Two concurrent replacement streams never lose a commit sequence."""
        import threading

        uid = "1.2.826.0.1.3680043.9.5208.803.3"
        store.store(_make_dataset(uid, 0))
        per_thread = 12
        errors = []

        def writer(base):
            try:
                for i in range(per_thread):
                    store.store(_make_dataset(uid, base + i))
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [
            threading.Thread(target=writer, args=(1000,)),
            threading.Thread(target=writer, args=(2000,)),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert not errors
        session = store.session()
        try:
            rows = (
                session.query(SnapObject)
                .filter(SnapObject.sop_instance_uid == uid)
                .order_by(SnapObject.commit_seq)
                .all()
            )
            # One baseline + every concurrent version, unique and contiguous.
            seqs = [r.commit_seq for r in rows]
            assert len(rows) == 1 + 2 * per_thread
            assert len(set(seqs)) == len(seqs)
            assert seqs == list(range(1, len(seqs) + 1))
        finally:
            session.close()

    def test_concurrent_reads_during_stores_are_consistent(self, store):
        """A snapshot keeps returning its frozen version under concurrent writes."""
        import threading

        uid = "1.2.826.0.1.3680043.9.5208.803.4"
        store.store(_make_dataset(uid, 1))
        store.create_snapshot("stable")

        stop = threading.Event()
        errors = []

        def reader():
            try:
                while not stop.is_set():
                    rows = store.find(
                        StudyRootQueryRetrieveInformationModelFind,
                        _image_query(uid),
                        snapshot_name="stable",
                    )
                    if _instance_numbers(rows) != [1]:
                        errors.append("snapshot view drifted")
                        return
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        readers = [threading.Thread(target=reader) for _ in range(2)]
        for t in readers:
            t.start()

        for i in range(2, 12):
            store.store(_make_dataset(uid, i))

        stop.set()
        for t in readers:
            t.join()
        assert not errors

    def test_sequence_bootstrap_on_legacy_database(self, store, tmp_path):
        """A database without the sequence table resumes allocation correctly."""
        import sqlite3

        uid = "1.2.826.0.1.3680043.9.5208.803.5"
        for variant in (1, 2, 3):
            store.store(_make_dataset(uid, variant))
        store.shutdown()

        db_file = tmp_path / "qr.sqlite"
        con = sqlite3.connect(str(db_file))
        con.execute("DROP TABLE snap_sequence")
        con.commit()
        con.close()

        reopened = SnapshotStore(
            f"sqlite:///{db_file}", str(tmp_path / "instances")
        )
        reopened.initialize()
        try:
            reopened.store(_make_dataset(uid, 4))
            session = reopened.session()
            try:
                seqs = [
                    row[0]
                    for row in session.query(SnapObject.commit_seq).order_by(
                        SnapObject.commit_seq
                    )
                ]
                assert seqs == [1, 2, 3, 4]
            finally:
                session.close()
        finally:
            reopened.shutdown()

    def test_cross_process_reclaim_respects_live_lease(self, store, tmp_path):
        """A second process's reclaim cannot unlink a file pinned by a lease."""
        uid = "1.2.826.0.1.3680043.9.5208.803.6"
        store.store(_make_dataset(uid, 1))
        store.create_snapshot("early")
        store.store(_make_dataset(uid, 2))

        # The "server" handle opens an in-flight read of the old version
        # while the snapshot is still live.
        read_id, matches = store.open_read(
            StudyRootQueryRetrieveInformationModelGet,
            _image_query(uid),
            snapshot_name="early",
        )
        pinned = matches[0].filename
        assert os.path.exists(pinned)

        # The snapshot is released after the lease has pinned its objects.
        store.release_snapshot("early")

        # A separate SnapshotStore models an admin process running reclaim.
        admin = SnapshotStore(
            f"sqlite:///{tmp_path / 'qr.sqlite'}",
            str(tmp_path / "instances"),
        )
        admin.initialize()  # default: no recovery, lease preserved
        try:
            result = admin.reclaim()
            assert result["objects_reclaimed"] == 0
            assert os.path.exists(pinned)
        finally:
            admin.shutdown()

        store.close_read(read_id)
        admin = SnapshotStore(
            f"sqlite:///{tmp_path / 'qr.sqlite'}",
            str(tmp_path / "instances"),
        )
        admin.initialize()
        try:
            result = admin.reclaim()
            assert result["objects_reclaimed"] >= 1
            assert not os.path.exists(pinned)
        finally:
            admin.shutdown()


class TestSnapshotCli(SnapshotBase):
    """The qrscp CLI snapshot administration subcommands."""

    def _args(self, tmp_path, *extra):
        return [
            "--snapshots-enabled",
            "--database-location",
            str(tmp_path / "qr.sqlite"),
            "--instance-location",
            str(tmp_path / "instances"),
            *extra,
        ]

    def test_create_list_release_reclaim(self, store, tmp_path, capsys):
        from pynetdicom.apps.qrscp.qrscp import main

        uid = "1.2.826.0.1.3680043.9.5208.804.1"
        store.store(_make_dataset(uid, 1))
        store.shutdown()

        # Create a snapshot.
        assert main(self._args(tmp_path, "--snapshot-create", "cli1")) == 0
        out = capsys.readouterr().out
        assert '"name": "cli1"' in out

        # List includes it.
        assert main(self._args(tmp_path, "--snapshot-list")) == 0
        assert "cli1" in capsys.readouterr().out

        # A duplicate name is a failure exit code.
        assert main(self._args(tmp_path, "--snapshot-create", "cli1")) == 1

        # Releasing then re-creating succeeds.
        assert main(self._args(tmp_path, "--snapshot-release", "cli1")) == 0
        assert main(self._args(tmp_path, "--snapshot-create", "cli1")) == 0

        # Reclaim runs and reports a JSON payload.
        assert main(self._args(tmp_path, "--snapshot-reclaim")) == 0
        assert "objects_reclaimed" in capsys.readouterr().out

        # Releasing an unknown snapshot fails.
        assert main(self._args(tmp_path, "--snapshot-release", "nope")) == 1

    def test_rejects_target_url(self, store, tmp_path):
        from pynetdicom.apps.qrscp.qrscp import main

        rc = main(
            self._args(
                tmp_path,
                "--target-database-url",
                "sqlite:///unused.sqlite",
                "--snapshot-list",
            )
        )
        assert rc == 2
