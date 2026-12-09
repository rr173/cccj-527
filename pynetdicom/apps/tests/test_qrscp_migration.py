"""Unit tests for the qrscp online migration catalog and router.

The catalog tests run against both SQLite and, when a PostgreSQL server is
reachable via the ``QRSCP_TEST_PG_URL`` environment variable, PostgreSQL.
The end-to-end DIMSE migration scenario lives in
``forward_verify/run_migration.py``.
"""

import os
import threading
import time
from pathlib import Path

import pytest

try:
    import sqlalchemy
    from sqlalchemy import create_engine
    from sqlalchemy.exc import OperationalError
    from sqlalchemy.orm import sessionmaker

    HAVE_SQLALCHEMY = True
except ImportError:
    HAVE_SQLALCHEMY = False

from pydicom import dcmread
from pydicom.dataset import Dataset
from pydicom.uid import ExplicitVRLittleEndian, SecondaryCaptureImageStorage

from pynetdicom.sop_class import (
    PatientRootQueryRetrieveInformationModelFind,
    StudyRootQueryRetrieveInformationModelFind,
    StudyRootQueryRetrieveInformationModelGet,
)

if HAVE_SQLALCHEMY:
    from pynetdicom.apps.qrscp import catalog, db
    from pynetdicom.apps.qrscp.router import (
        MigrationRouter,
        MigrationError,
        SOLE_SOURCE,
        MIGRATING,
        SOLE_TARGET,
    )


TEST_DIR = Path(__file__).parent
DATA_DIR = TEST_DIR.parent.parent / "tests" / "dicom_files"

PG_URL = os.environ.get("QRSCP_TEST_PG_URL", "")


def _pg_available():
    if not PG_URL:
        return False
    try:
        engine = create_engine(PG_URL)
        with engine.connect() as conn:
            conn.exec_driver_sql("SELECT 1")
        engine.dispose()
        return True
    except Exception:
        return False


HAVE_PG = HAVE_SQLALCHEMY and _pg_available()

# Every backend URL used by the tests. PostgreSQL (if available) and SQLite.
BACKEND_URLS = ["sqlite:///{path}/target.sqlite"]
if HAVE_PG:
    BACKEND_URLS.append(PG_URL)


@pytest.fixture
def workspace(tmp_path):
    src_db = tmp_path / "source.sqlite"
    src_store = tmp_path / "source_store"
    tgt_store = tmp_path / "target_store"
    state = tmp_path / "migration_state.json"
    src_store.mkdir()
    tgt_store.mkdir()
    return {
        "root": tmp_path,
        "src_url": f"sqlite:///{src_db}",
        "src_store": src_store,
        "tgt_store": tgt_store,
        "state": state,
    }


def _load_files(backend, session, storage=None):
    """Load every bundled DICOM file into a backend, returning (uids, ds)."""
    uids = []
    datasets = {}
    for path in sorted(DATA_DIR.glob("*.dcm")):
        ds = dcmread(path)
        uid = str(ds.SOPInstanceUID)
        if storage is not None:
            h = catalog.hash_dataset(ds)
            fpath = catalog.store_object(ds, str(storage), uid, h)
            backend.upsert(ds, fpath, h, session)
        else:
            backend.upsert(ds, path, "x" * 64, session)
        if uid not in uids:
            uids.append(uid)
        datasets[uid] = ds
    session.commit()
    return uids, datasets


def _with_file_meta(ds, uid=None):
    """Return `ds` with valid file meta for explicit VR little endian."""
    from pydicom.dataset import FileMetaDataset
    from pydicom.uid import UID

    meta = FileMetaDataset()
    meta.MediaStorageSOPClassUID = UID(str(ds.SOPClassUID))
    meta.MediaStorageSOPInstanceUID = UID(str(uid or ds.SOPInstanceUID))
    meta.TransferSyntaxUID = ExplicitVRLittleEndian
    meta.ImplementationClassUID = UID("1.2.826.0.1.3680043.9.5208.1")
    meta.ImplementationVersionName = "QRSCP-TEST"
    ds.file_meta = meta
    return ds


def _image_query():
    q = Dataset()
    q.QueryRetrieveLevel = "IMAGE"
    q.PatientID = None
    q.StudyInstanceUID = None
    q.SeriesInstanceUID = None
    q.SOPInstanceUID = None
    return q


# ---------------------------------------------------------------------------
# Normalized catalog
# ---------------------------------------------------------------------------
@pytest.mark.skipif(not HAVE_SQLALCHEMY, reason="Requires sqlalchemy")
class TestNormalizedCatalog:
    @pytest.fixture
    def backend_factory(self):
        created = []
        sessions = []

        def make(workspace, url):
            if "{path}" in url:
                url = url.format(path=workspace["root"])
            backend = catalog.NormalizedBackend(
                "target", url, str(workspace["tgt_store"])
            )
            catalog.NBase.metadata.drop_all(backend.engine)
            backend.create_schema()
            created.append(backend)

            # Track every session so teardown can guarantee release even
            # when a test fails before reaching its own close().
            original_factory = backend._session_factory

            def tracking_factory():
                sess = original_factory()
                sessions.append(sess)
                return sess

            backend._session_factory = tracking_factory
            return backend, url

        yield make

        # Always roll back/close sessions and release connections so an open
        # transaction from a failed assertion cannot lock the next test's
        # schema drop (PostgreSQL).
        for sess in sessions:
            try:
                sess.rollback()
                sess.close()
            except Exception:
                pass
        for backend in created:
            try:
                backend.engine.dispose()
            except Exception:
                pass

    @pytest.mark.parametrize("url", BACKEND_URLS)
    def test_add_and_search(self, workspace, backend_factory, url):
        backend, _ = backend_factory(workspace, url)
        session = backend.session()
        uids, _ = _load_files(backend, session, workspace["tgt_store"])

        # Unique SOP Instance UIDs only (one file shares a UID)
        rows = backend.search(
            StudyRootQueryRetrieveInformationModelFind, _image_query(), session
        )
        assert len(rows) == len(uids)
        for row in rows:
            # Flat accessors work across the normalised relationships.
            # PatientID may legitimately be absent (one bundled object has
            # none); it must decode back to None rather than the sentinel.
            assert row.patient_id is None or isinstance(row.patient_id, str)
            assert row.study_instance_uid is not None
            assert row.series_instance_uid is not None
            assert row.sop_instance_uid is not None
            assert "\x01" not in (row.sop_instance_uid or "")
        session.close()

    @pytest.mark.parametrize("url", BACKEND_URLS)
    def test_replacement_increments_version(self, workspace, backend_factory, url):
        backend, _ = backend_factory(workspace, url)
        session = backend.session()
        ds = dcmread(DATA_DIR / "CTImageStorage.dcm")
        uid = str(ds.SOPInstanceUID)
        h = catalog.hash_dataset(ds)
        path = catalog.store_object(ds, str(workspace["tgt_store"]), uid, h)
        backend.upsert(ds, path, h, session)
        session.commit()
        assert backend.get_instance(uid, session).version == 1

        ds.InstanceNumber = 42
        h2 = catalog.hash_dataset(ds)
        path2 = catalog.store_object(ds, str(workspace["tgt_store"]), uid, h2)
        backend.upsert(ds, path2, h2, session)
        session.commit()

        row = backend.get_instance(uid, session)
        assert row.version == 2
        assert row.instance_number == 42
        assert row.content_hash == h2
        # Both immutable object versions remain on disk
        assert os.path.exists(path)
        assert os.path.exists(path2)
        session.close()

    @pytest.mark.parametrize("url", BACKEND_URLS)
    def test_duplicate_local_numbers_distinct_uids(self, workspace, backend_factory, url):
        """Same local numbers but different UIDs must both be retained."""
        backend, _ = backend_factory(workspace, url)
        session = backend.session()

        base = dcmread(DATA_DIR / "CTImageStorage.dcm")
        uids = []
        for index in range(3):
            ds = base[:]
            uid = f"1.2.3.100.{index}"
            ds.SOPInstanceUID = uid
            _with_file_meta(ds, uid)
            # Identical patient/study/series local numbers
            h = catalog.hash_dataset(ds)
            path = catalog.store_object(ds, str(workspace["tgt_store"]), uid, h)
            backend.upsert(ds, path, h, session)
            uids.append(uid)
        session.commit()

        rows = backend.search(
            StudyRootQueryRetrieveInformationModelFind, _image_query(), session
        )
        found = {r.sop_instance_uid for r in rows}
        assert set(uids).issubset(found)
        assert len(found) >= 3
        session.close()

    @pytest.mark.parametrize("url", BACKEND_URLS)
    def test_wildcard_and_range(self, workspace, backend_factory, url):
        backend, _ = backend_factory(workspace, url)
        session = backend.session()
        _load_files(backend, session, workspace["tgt_store"])

        q = _image_query()
        q.PatientName = "CompressedSamples*"
        rows = backend.search(StudyRootQueryRetrieveInformationModelFind, q, session)
        assert len(rows) == 3

        q2 = Dataset()
        q2.QueryRetrieveLevel = "STUDY"
        q2.PatientID = None
        q2.StudyInstanceUID = None
        q2.StudyDate = "20000101-20200101"
        rows = backend.search(StudyRootQueryRetrieveInformationModelFind, q2, session)
        assert len(rows) == 4
        session.close()

    @pytest.mark.parametrize("url", BACKEND_URLS)
    def test_identifier_response(self, workspace, backend_factory, url):
        backend, _ = backend_factory(workspace, url)
        session = backend.session()
        _load_files(backend, session, workspace["tgt_store"])
        rows = backend.search(
            StudyRootQueryRetrieveInformationModelFind, _image_query(), session
        )
        row = rows[0]
        ident = row.as_identifier(_image_query(), StudyRootQueryRetrieveInformationModelFind)
        assert ident.SOPInstanceUID == row.sop_instance_uid
        assert ident.PatientID == row.patient_id
        session.close()

    @pytest.mark.parametrize("url", BACKEND_URLS)
    def test_insert_if_absent_never_downgrades(self, workspace, backend_factory, url):
        """The bulk-copy guard must not overwrite a newer confirmed row."""
        backend, _ = backend_factory(workspace, url)
        session = backend.session()

        ds_new = dcmread(DATA_DIR / "CTImageStorage.dcm")
        uid = str(ds_new.SOPInstanceUID)
        ds_new.InstanceNumber = 1234
        h_new = catalog.hash_dataset(ds_new)
        path_new = catalog.store_object(
            ds_new, str(workspace["tgt_store"]), uid, h_new
        )
        # A confirmed live store already created the row (version 1).
        backend.upsert(ds_new, path_new, h_new, session)
        session.commit()

        # An older source copy of the same UID arrives via the bulk copy.
        ds_old = dcmread(DATA_DIR / "CTImageStorage.dcm")
        ds_old.InstanceNumber = 1  # older content
        h_old = catalog.hash_dataset(ds_old)
        path_old = catalog.store_object(
            ds_old, str(workspace["tgt_store"]), uid, h_old
        )
        inserted = backend.insert_if_absent(ds_old, path_old, h_old, session)
        session.commit()

        assert inserted is False
        row = backend.get_instance(uid, session)
        # The newer confirmed version is untouched.
        assert row.instance_number == 1234
        assert row.content_hash == h_new
        assert row.filename == os.path.abspath(path_new)
        assert row.version == 1

        # A genuinely new UID is still inserted.
        other = dcmread(DATA_DIR / "RTImageStorage.dcm")
        other_uid = str(other.SOPInstanceUID)
        h_other = catalog.hash_dataset(other)
        path_other = catalog.store_object(
            other, str(workspace["tgt_store"]), other_uid, h_other
        )
        inserted = backend.insert_if_absent(other, path_other, h_other, session)
        session.commit()
        assert inserted is True
        assert backend.get_instance(other_uid, session) is not None
        session.close()


# ---------------------------------------------------------------------------
# Router / migration
# ---------------------------------------------------------------------------
@pytest.mark.skipif(not HAVE_SQLALCHEMY, reason="Requires sqlalchemy")
class TestRouter:
    @pytest.fixture
    def backends(self):
        created = []
        sessions = []

        def track(backend):
            created.append(backend)
            original_factory = backend._session_factory

            def tracking_factory():
                sess = original_factory()
                sessions.append(sess)
                return sess

            backend._session_factory = tracking_factory
            return backend

        yield track

        for sess in sessions:
            try:
                sess.rollback()
                sess.close()
            except Exception:
                pass
        for backend in created:
            try:
                backend.dispose()
            except Exception:
                pass

    def _make_source(self, workspace, backends):
        source = catalog.LegacyBackend(
            "source", workspace["src_url"], str(workspace["src_store"])
        )
        source.create_schema()
        return backends(source)

    def _make_target(self, workspace, url, backends):
        if "{path}" in url:
            url = url.format(path=workspace["root"])
        target = catalog.NormalizedBackend(
            "target", url, str(workspace["tgt_store"])
        )
        catalog.NBase.metadata.drop_all(target.engine)
        target.create_schema()
        return backends(target), url

    @pytest.mark.parametrize("url", BACKEND_URLS)
    def test_sole_source_legacy_behaviour(self, workspace, backends, url):
        source = self._make_source(workspace, backends)
        router = MigrationRouter(source=source, target=None,
                                 state_path=str(workspace["state"]))
        assert router.phase == SOLE_SOURCE

        ds = dcmread(DATA_DIR / "CTImageStorage.dcm")
        ds.file_meta = ds.file_meta
        router.store_legacy(ds, str(workspace["src_store"]))

        rows = router.find(
            StudyRootQueryRetrieveInformationModelFind, _image_query()
        )
        assert len(rows) == 1
        assert rows[0].sop_instance_uid == str(ds.SOPInstanceUID)
        router.shutdown()

    @pytest.mark.parametrize("url", BACKEND_URLS)
    def test_full_migration(self, workspace, backends, url):
        source = self._make_source(workspace, backends)
        target, target_url = self._make_target(workspace, url, backends)

        # Pre-populate the source (legacy) catalog.
        ssession = source.session()
        uids, _ = _load_files(source, ssession, workspace["src_store"])
        ssession.close()

        router = MigrationRouter(
            source=source, target=target, state_path=str(workspace["state"])
        )
        assert router.phase == MIGRATING
        router.start_migration()
        assert router.wait_until_switched(timeout=60)
        assert router.phase == SOLE_TARGET

        state = router.read_state()
        assert state["phase"] == SOLE_TARGET
        assert state["progress"]["copied"] == len(uids)

        # Every source UID is queryable on the target afterwards
        rows = router.find(
            StudyRootQueryRetrieveInformationModelFind, _image_query()
        )
        assert {r.sop_instance_uid for r in rows} == set(uids)
        router.shutdown()

    @pytest.mark.parametrize("url", BACKEND_URLS)
    def test_preexisting_target_data_preserved(self, workspace, backends, url):
        source = self._make_source(workspace, backends)
        target, target_url = self._make_target(workspace, url, backends)

        ssession = source.session()
        src_uids, _ = _load_files(source, ssession, workspace["src_store"])
        ssession.close()

        # Target already holds an instance with a distinct UID
        tsession = target.session()
        pre = dcmread(DATA_DIR / "CTImageStorage.dcm")
        pre_uid = "1.2.3.999.888"
        pre.SOPInstanceUID = pre_uid
        _with_file_meta(pre, pre_uid)
        h = catalog.hash_dataset(pre)
        path = catalog.store_object(pre, str(workspace["tgt_store"]), pre_uid, h)
        target.upsert(pre, path, h, tsession)
        tsession.commit()
        tsession.close()

        router = MigrationRouter(
            source=source, target=target, state_path=str(workspace["state"])
        )
        router.start_migration()
        assert router.wait_until_switched(timeout=60)

        rows = router.find(
            StudyRootQueryRetrieveInformationModelFind, _image_query()
        )
        found = {r.sop_instance_uid for r in rows}
        assert pre_uid in found
        assert set(src_uids).issubset(found)
        router.shutdown()

    @pytest.mark.parametrize("url", BACKEND_URLS)
    def test_dual_write_during_migration(self, workspace, backends, url):
        source = self._make_source(workspace, backends)
        target, target_url = self._make_target(workspace, url, backends)
        router = MigrationRouter(
            source=source, target=target, state_path=str(workspace["state"])
        )

        ds = dcmread(DATA_DIR / "CTImageStorage.dcm")
        ds.file_meta.TransferSyntaxUID = ExplicitVRLittleEndian
        uid = str(ds.SOPInstanceUID)
        router.store_migrating(ds)

        # The object is confirmed on the target and mirrored to the source
        trow = target.get_instance(uid, target.session())
        assert trow is not None
        assert trow.version == 1
        srow = source.get_instance(uid, source.session())
        assert srow is not None

        # Fan-out read during MIGRATING prefers the target record
        matches = router.find(
            StudyRootQueryRetrieveInformationModelFind, _image_query()
        )
        assert any(r.sop_instance_uid == uid for r in matches)
        router.shutdown()

    @pytest.mark.parametrize("url", BACKEND_URLS)
    def test_live_update_wins_over_bulk_copy(self, workspace, backends, url):
        source = self._make_source(workspace, backends)
        target, target_url = self._make_target(workspace, url, backends)

        # Source holds version 1
        ssession = source.session()
        ds_v1 = dcmread(DATA_DIR / "CTImageStorage.dcm")
        uid = str(ds_v1.SOPInstanceUID)
        ds_v1.save_as(workspace["src_store"] / uid, write_like_original=False)
        source.upsert(ds_v1, str(workspace["src_store"] / uid), None, ssession)
        ssession.commit()
        ssession.close()

        router = MigrationRouter(
            source=source, target=target, state_path=str(workspace["state"])
        )
        # Simulate a confirmed live update landing before the bulk copy
        # reaches this UID.
        ds_v2 = dcmread(DATA_DIR / "CTImageStorage.dcm")
        ds_v2.InstanceNumber = 777
        _with_file_meta(ds_v2)
        router.store_migrating(ds_v2)

        router.start_migration()
        assert router.wait_until_switched(timeout=60)

        row = target.get_instance(uid, target.session())
        assert row.instance_number == 777
        assert row.version == 1  # created by the live store, never downgraded
        router.shutdown()

    @pytest.mark.parametrize("url", BACKEND_URLS)
    def test_concurrent_updates_last_commit_wins(self, workspace, backends, url):
        source = self._make_source(workspace, backends)
        target, target_url = self._make_target(workspace, url, backends)
        router = MigrationRouter(
            source=source, target=target, state_path=str(workspace["state"])
        )

        base = dcmread(DATA_DIR / "CTImageStorage.dcm")
        uid = str(base.SOPInstanceUID)
        errors = []

        def writer(value):
            try:
                ds = base[:]
                ds.InstanceNumber = value
                _with_file_meta(ds)
                router.store_migrating(ds)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [
            threading.Thread(target=writer, args=(100 + i,)) for i in range(8)
        ]
        for t in threads:
            t.start()
            time.sleep(0.002)
        for t in threads:
            t.join()

        assert not errors
        row = target.get_instance(uid, target.session())
        assert row is not None
        # Exactly one surviving row with a single coherent version
        assert row.instance_number in {100 + i for i in range(8)}
        assert catalog.hash_file(row.filename) == row.content_hash
        router.shutdown()

    @pytest.mark.parametrize("url", BACKEND_URLS)
    def test_restart_after_switch_runs_without_source(self, workspace, backends, url):
        source = self._make_source(workspace, backends)
        target, target_url = self._make_target(workspace, url, backends)
        router = MigrationRouter(
            source=source, target=target, state_path=str(workspace["state"])
        )
        ds = dcmread(DATA_DIR / "CTImageStorage.dcm")
        router.store_migrating(ds)
        router._set_phase(SOLE_TARGET)
        router.shutdown()

        # Simulate the source volume being removed entirely.
        state = workspace["state"]
        rebuilt_target = catalog.NormalizedBackend(
            "target", target_url, str(workspace["tgt_store"])
        )
        backends(rebuilt_target)
        restarted = MigrationRouter(
            source=None, target=rebuilt_target, state_path=str(state)
        )
        assert restarted.phase == SOLE_TARGET
        rows = restarted.find(
            StudyRootQueryRetrieveInformationModelFind, _image_query()
        )
        assert len(rows) == 1

        # New images continue to be accepted after restart.
        another = dcmread(DATA_DIR / "RTImageStorage.dcm")
        restarted.store_target(another)
        rows = restarted.find(
            StudyRootQueryRetrieveInformationModelFind, _image_query()
        )
        assert len(rows) == 2
        restarted.shutdown()

    @pytest.mark.parametrize("url", BACKEND_URLS)
    def test_verification_detects_missing_object(self, workspace, backends, url):
        source = self._make_source(workspace, backends)
        target, target_url = self._make_target(workspace, url, backends)

        ssession = source.session()
        uids, _ = _load_files(source, ssession, workspace["src_store"])
        ssession.close()

        router = MigrationRouter(
            source=source, target=target, state_path=str(workspace["state"])
        )

        # Sabotage a source object file so the bulk copy fails.
        any_uid = uids[0]
        src_row = source.get_instance(any_uid, source.session())
        src_path = src_row.filename
        source.session().close()
        os.remove(src_path)

        router.start_migration()
        # A failed bulk copy surfaces promptly from the wait rather than
        # blocking for the full timeout.
        with pytest.raises(MigrationError):
            router.wait_until_switched(timeout=60)
        assert router._worker_error is not None
        assert router.phase != SOLE_TARGET
        router.shutdown()


@pytest.mark.skipif(not HAVE_PG, reason="Requires a PostgreSQL test server")
def test_pg_backend_is_postgresql():
    engine = create_engine(PG_URL)
    assert engine.dialect.name == "postgresql"
    engine.dispose()
