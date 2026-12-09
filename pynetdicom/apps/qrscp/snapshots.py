"""Optional named snapshots for the standalone SQLite qrscp archive.

A *snapshot* is a named, immutable view of the archive captured at one point
in time: for every SOP Instance UID it returns the newest object version
that had been committed when the snapshot was created. Replacements and
new instances committed afterwards never enter an existing snapshot, and
repeated retrievals of the same snapshot always return the same versions,
including across process restarts.

Design
------
The feature is an optional add-on to the original (single-catalog SQLite)
deployment and does not change the legacy schema or behaviour when
disabled. When enabled, four extra tables are created inside the same
SQLite database file:

``snap_object``
    One row per committed object *version*. Every version points at an
    immutable, content-hashed file under the ``objects`` directory, so a
    row always identifies one exact byte sequence. Rows are never updated;
    a same-UID C-STORE replacement inserts a new row with a monotonically
    increasing ``commit_seq``.

``snap_snapshot``
    One row per named snapshot. ``seq_window`` is the largest
    ``commit_seq`` that had committed when the snapshot was created. A
    snapshot view is, per SOP Instance UID, the row with the largest
    ``commit_seq`` not exceeding that window.

``snap_read`` / ``snap_read_item``
    Persistent read leases. A C-GET opens a lease pinning every object
    file it is about to return and closes it once the sub-operations have
    finished. Releasing a snapshot therefore never breaks a C-GET that has
    already started, and a forced process kill simply leaves stale leases
    behind which are discarded on the next startup.

Only Explicit VR Little Endian, uncompressed Secondary Capture objects
are in scope; the module itself is transfer-syntax agnostic and stores
whatever the SCP confirms.

Crash consistency relies on two rules:

* object files are fully written, fsynced and atomically renamed into
  ``objects`` *before* the metadata transaction that references them
  commits, so every committed row points at a complete file; and
* every metadata change (store, snapshot create/release, lease update,
  reclaim) is a single SQLite transaction, so a forced kill can only leave
  a whole uncommitted update behind, never a half-applied one.
"""

from __future__ import annotations

import errno
import os
import tempfile
import threading
import time

try:
    from sqlalchemy import (
        Boolean,
        Column,
        Float,
        ForeignKey,
        Integer,
        String,
        Text,
        create_engine,
        func,
    )
    from sqlalchemy.orm import declarative_base, sessionmaker
except ImportError as exc:  # pragma: no cover
    raise SystemExit("qrscp snapshots require the sqlalchemy package") from exc

from pydicom.dataset import Dataset

from pynetdicom.apps.qrscp import catalog, db
from pynetdicom.apps.qrscp.db import (
    _ATTRIBUTES,
    _check_identifier,
    _STUDY_ROOT,
    _PATIENT_ROOT,
    _TRANSLATION,
)

# Private element carrying the snapshot name inside a C-FIND/C-GET
# Identifier. (0049,0010) is the private creator "QRSCPPY" and (0049,1010)
# is the LO element reserved for the snapshot name.
SNAPSHOT_CREATOR_TAG = 0x00490010
SNAPSHOT_NAME_TAG = 0x00491010
SNAPSHOT_CREATOR = "QRSCPPY"

# Prefix used for object files that are still being written. Reclaim never
# touches files carrying this prefix and startup deletes stale ones.
_TMP_PREFIX = ".snap-tmp-"

SnapBase = declarative_base()


class SnapshotError(Exception):
    """Base class for snapshot management errors."""


class SnapshotUnavailable(SnapshotError):
    """Raised when a requested snapshot does not exist or was released."""


class SnapshotExists(SnapshotError):
    """Raised when creating a snapshot whose name is already in use."""


class SnapObject(SnapBase):
    """One committed version of one SOP Instance."""

    __tablename__ = "snap_object"

    object_id = Column(Integer, primary_key=True, autoincrement=True)
    # Monotonic commit sequence; the version ordering key.
    commit_seq = Column(Integer, nullable=False, unique=True, index=True)
    sop_instance_uid = Column(String(64), nullable=False, index=True)
    # Absolute path of the immutable backing file.
    filename = Column(Text, nullable=False)
    content_hash = Column(String(64), nullable=False)
    transfer_syntax_uid = Column(String(64))
    sop_class_uid = Column(String(64))

    # Catalogued query attributes, mirrored from the legacy flat table.
    patient_id = Column(String(64), index=True)
    patient_name = Column(String(400))
    study_instance_uid = Column(String(64), index=True)
    study_date = Column(String(8))
    study_time = Column(String(14))
    accession_number = Column(String(16))
    study_id = Column(String(16))
    series_instance_uid = Column(String(64), index=True)
    modality = Column(String(16))
    series_number = Column(Integer)
    instance_number = Column(Integer)


class SnapSnapshot(SnapBase):
    """A named archive snapshot."""

    __tablename__ = "snap_snapshot"

    name = Column(String(128), primary_key=True)
    # Largest commit_seq visible to this snapshot.
    seq_window = Column(Integer, nullable=False)
    created_at = Column(Float, nullable=False)
    released = Column(Boolean, nullable=False, default=False, index=True)
    released_at = Column(Float)


class SnapRead(SnapBase):
    """A read lease covering one C-GET operation."""

    __tablename__ = "snap_read"

    read_id = Column(Integer, primary_key=True, autoincrement=True)
    created_at = Column(Float, nullable=False)


class SnapSequence(SnapBase):
    """Persistent monotonic counter backing ``commit_seq``.

    Allocating the next sequence with an atomic ``UPDATE ... SET value =
    value + 1`` inside the write transaction serialises commit-sequence
    assignment across separate connections and processes, so two writers
    can never observe the same next value.
    """

    __tablename__ = "snap_sequence"

    name = Column(String(32), primary_key=True)
    value = Column(Integer, nullable=False, default=0)


class SnapReadItem(SnapBase):
    """An object file pinned by a read lease."""

    __tablename__ = "snap_read_item"

    read_id = Column(
        Integer,
        ForeignKey("snap_read.read_id", ondelete="CASCADE"),
        primary_key=True,
    )
    object_id = Column(
        Integer,
        ForeignKey("snap_object.object_id", ondelete="CASCADE"),
        primary_key=True,
    )


class SnapshotInstance:
    """Flat, read-only adapter making a :class:`SnapObject` look like a
    legacy :class:`~pynetdicom.apps.qrscp.db.Instance` row for the shared
    identifier response code.

    All scalar values are copied eagerly at construction, so the adapter
    stays usable (including ``filename`` for C-GET) after the originating
    SQLAlchemy session has been closed and the underlying ORM object
    detached.
    """

    _FIELDS = (
        "object_id",
        "commit_seq",
        "sop_instance_uid",
        "filename",
        "content_hash",
        "transfer_syntax_uid",
        "sop_class_uid",
        "patient_id",
        "patient_name",
        "study_instance_uid",
        "study_date",
        "study_time",
        "accession_number",
        "study_id",
        "series_instance_uid",
        "modality",
        "series_number",
        "instance_number",
    )

    def __init__(self, row: SnapObject):
        for name in self._FIELDS:
            setattr(self, name, getattr(row, name))

    @property
    def context(self):
        from pynetdicom import build_context

        if None in (self.sop_class_uid, self.transfer_syntax_uid):
            raise ValueError(
                "Cannot determine which presentation context is required for "
                "the SOP Instance"
            )
        return build_context(self.sop_class_uid, self.transfer_syntax_uid)

    def as_identifier(self, identifier, model):
        """Return an Identifier dataset matching the elements from a query."""
        ds = Dataset()
        ds.QueryRetrieveLevel = identifier.QueryRetrieveLevel

        if model in _PATIENT_ROOT:
            attr = db._PATIENT_ROOT_ATTRIBUTES
        else:
            attr = db._STUDY_ROOT_ATTRIBUTES

        all_keywords = []
        for level, keywords in attr.items():
            all_keywords.extend(keywords)
            if level == identifier.QueryRetrieveLevel:
                break

        for kw in [kw for kw in all_keywords if kw in identifier]:
            name = _TRANSLATION.get(kw)
            if name is None:
                continue
            setattr(ds, kw, getattr(self, name, None))

        return ds


# ---------------------------------------------------------------------------
# Identifier helpers
# ---------------------------------------------------------------------------
def extract_snapshot_name(identifier):
    """Return the snapshot name embedded in `identifier`, or ``None``.

    The snapshot name travels in private element (0049,1010), reserved by
    the private creator "QRSCPPY" in (0049,0010). Any present private
    snapshot elements are removed from `identifier` so the standard QR
    matching code only sees standard attributes.
    """
    name = None
    if SNAPSHOT_NAME_TAG in identifier:
        value = identifier[SNAPSHOT_NAME_TAG].value
        if value is not None:
            # Without a private dictionary the element arrives as VR UN,
            # in which case pydicom hands back raw bytes rather than str.
            if isinstance(value, bytes):
                value = value.decode("ascii", "ignore")
            name = str(value).strip() or None
        # Tag-based removal: private elements have no resolvable keyword and
        # ``delattr`` would raise AttributeError on them.
        del identifier[SNAPSHOT_NAME_TAG]
    if SNAPSHOT_CREATOR_TAG in identifier:
        del identifier[SNAPSHOT_CREATOR_TAG]
    return name


# ---------------------------------------------------------------------------
# Filesystem helpers
# ---------------------------------------------------------------------------
def _fsync_dir(path):
    """Best-effort fsync of a directory so a rename survives a power loss."""
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _write_object(ds, storage_dir, sop_instance_uid, content_hash):
    """Write `ds` to a new immutable object file and return its path.

    The bytes go to a temporary name in the target directory, are fsynced
    and then atomically renamed, so concurrent readers and the reclaimer
    can never observe a partial final file.
    """
    os.makedirs(storage_dir, exist_ok=True)
    final_name = catalog._object_filename(sop_instance_uid, content_hash)
    final_path = os.path.abspath(os.path.join(storage_dir, final_name))
    if os.path.exists(final_path):
        return final_path

    fd, tmp_path = tempfile.mkstemp(
        prefix=f"{_TMP_PREFIX}{catalog.safe_filename(sop_instance_uid)}.",
        dir=storage_dir,
    )
    os.close(fd)
    try:
        ds.save_as(tmp_path, write_like_original=False)
        with open(tmp_path, "rb+") as f:
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, final_path)
        _fsync_dir(storage_dir)
    except Exception:
        try:
            os.remove(tmp_path)
        except OSError:
            pass
        raise
    return final_path


def _link_or_copy(src_path, dst_path):
    """Make `dst_path` reference the bytes of `src_path`.

    Prefers a hard link (no extra disk blocks, both files live on the same
    managed volume) and falls back to a byte copy when hard links are not
    supported by the filesystem.
    """
    if os.path.exists(dst_path):
        return dst_path
    try:
        os.link(src_path, dst_path)
    except OSError as exc:
        if exc.errno not in (errno.EPERM, errno.EOPNOTSUPP, errno.EXDEV, errno.EMLINK):
            raise
        with open(src_path, "rb") as src, open(dst_path, "wb") as dst:
            while True:
                chunk = src.read(1 << 20)
                if not chunk:
                    break
                dst.write(chunk)
            dst.flush()
            os.fsync(dst.fileno())
    _fsync_dir(os.path.dirname(dst_path))
    return dst_path


class SnapshotStore:
    """Snapshot-aware versioned archive on top of a SQLite catalog.

    Parameters
    ----------
    db_path : str
        SQLAlchemy URL of the existing qrscp SQLite database, e.g.
        ``sqlite:////var/lib/qrscp/instances.sqlite``.
    storage_dir : str
        The legacy instance storage directory. Versioned object files are
        kept under ``<storage_dir>/objects``.
    """

    def __init__(self, db_path, storage_dir):
        self.db_path = db_path
        self.storage_dir = os.path.abspath(storage_dir)
        self.objects_dir = os.path.abspath(os.path.join(self.storage_dir, "objects"))
        # Serialises in-process writers; SQLite itself serialises writers
        # across processes via its write lock.
        self._write_lock = threading.RLock()
        self.engine = create_engine(
            db_path,
            connect_args={"timeout": 30, "check_same_thread": False},
        )
        self._session_factory = sessionmaker(bind=self.engine)

    def session(self):
        return self._session_factory()

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    def initialize(self, recovery=False):
        """Create the snapshot schema and optionally perform startup recovery.

        Idempotent and safe against a brand-new database or one already in
        use. With ``recovery=False`` (the default, used by the administration
        subcommands that may run while the server is live) this only ensures
        the schema and sequence counter exist and never touches read leases
        or object files.

        With ``recovery=True`` (used once when the archive server starts) it
        additionally discards read leases left behind by a force-killed
        process and removes partial temp files and orphaned object files.
        These destructive steps are safe at startup because no writer or
        reader is active yet, and must not run concurrently with the server.
        """
        os.makedirs(self.objects_dir, exist_ok=True)
        self._apply_pragmas()
        SnapBase.metadata.create_all(self.engine)

        session = self.session()
        try:
            if recovery:
                # No lease can outlive the process that created it; the
                # server is the only process that creates leases and it is
                # just (re)starting, so every row present is stale.
                session.query(SnapReadItem).delete()
                session.query(SnapRead).delete()
            self._bootstrap_sequence(session)
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

        if recovery:
            self._recover_object_files()
            self._sweep_legacy_orphans()

    def _recover_object_files(self):
        """Remove partial temp files and orphaned object files at startup.

        Final object files are only created by atomic rename, so any file
        carrying the temp prefix is a torn write. Object files without a
        catalog row (e.g. left by a kill between rename and commit) are also
        orphaned. This runs only while no server is active.
        """
        session = self.session()
        try:
            known = {
                os.path.basename(row[0])
                for row in session.query(SnapObject.filename).all()
            }
        finally:
            session.close()

        for name in os.listdir(self.objects_dir):
            full = os.path.join(self.objects_dir, name)
            if name.startswith(_TMP_PREFIX) or name not in known:
                try:
                    os.remove(full)
                except OSError:
                    pass

    @staticmethod
    def _bootstrap_sequence(session):
        """Initialise the commit-sequence counter, reconciling existing rows.

        On a database that already contains ``snap_object`` rows (e.g. one
        created before the sequence table existed), the counter is seeded at
        the largest allocated sequence so allocation continues monotonically.
        """
        existing_max = session.query(
            func.coalesce(func.max(SnapObject.commit_seq), 0)
        ).scalar()
        row = session.get(SnapSequence, "commit_seq")
        if row is None:
            session.add(
                SnapSequence(name="commit_seq", value=int(existing_max or 0))
            )
        elif (row.value or 0) < (existing_max or 0):
            row.value = int(existing_max)

    def _allocate_commit_seq(self, session):
        """Atomically reserve and return the next commit sequence.

        The UPDATE takes a write lock and increments the counter in place,
        so concurrent connections/processes always receive distinct values
        even if they began their transactions simultaneously.
        """
        from sqlalchemy import text

        session.execute(
            text(
                "UPDATE snap_sequence SET value = value + 1 "
                "WHERE name = 'commit_seq'"
            )
        )
        value = session.execute(
            text("SELECT value FROM snap_sequence WHERE name = 'commit_seq'")
        ).scalar_one()
        return int(value)

    def _sweep_legacy_orphans(self):
        """Remove legacy in-place files no catalog row references.

        A forced kill between a commit that repointed a legacy row and the
        post-commit unlink leaves the old in-place file behind. Such a file
        is safe to delete because every current legacy row points at a
        referenced object path instead. Only regular files directly in the
        storage root are considered; the ``objects`` directory is managed
        separately.
        """
        session = self.session()
        try:
            referenced = {
                os.path.basename(row[0]) if not os.path.isabs(row[0])
                else os.path.basename(row[0])
                for row in session.query(db.Instance.filename).all()
            }
        finally:
            session.close()

        try:
            names = os.listdir(self.storage_dir)
        except OSError:
            return
        for name in names:
            full = os.path.join(self.storage_dir, name)
            if not os.path.isfile(full):
                continue
            if name.startswith(_TMP_PREFIX) or name in referenced:
                continue
            _quiet_unlink(full)

    def _apply_pragmas(self):
        from sqlalchemy import text

        with self.engine.begin() as conn:
            # WAL allows concurrent readers while one writer commits, and
            # gives atomic commit/rollback across a forced kill.
            conn.execute(text("PRAGMA journal_mode=WAL"))
            conn.execute(text("PRAGMA busy_timeout=30000"))
            conn.execute(text("PRAGMA synchronous=FULL"))
            # Keep foreign-key enforcement off: the legacy flat schema
            # declares FKs against non-unique columns and only works with
            # SQLite's default. The snapshot tables manage their own
            # referential integrity inside their transactions.

    def shutdown(self):
        self.engine.dispose()

    def drop_all(self):
        """Remove every snapshot table (used by ``qrscp --clean``)."""
        SnapBase.metadata.drop_all(self.engine)

    # ------------------------------------------------------------------
    # Legacy adoption
    # ------------------------------------------------------------------
    def _adopt_legacy_row(self, session, uid):
        """Import the current legacy row for `uid` as a snap_object version.

        The legacy backing file is hard-linked (or copied) into ``objects``
        and the legacy row repointed at it, so existing archives can enable
        snapshots without a migration step. Must run inside a transaction.

        Returns ``(row, old_path)`` where ``row`` is the created
        :class:`SnapObject` (or ``None`` when the UID has no legacy row or
        was already adopted) and ``old_path`` is the legacy in-place file
        that becomes redundant only *after* the surrounding transaction
        commits (the caller unlinks it post-commit; nothing is deleted
        inside the transaction, so a rollback or a forced kill can never
        leave a catalog row pointing at a missing file).
        """
        legacy = (
            session.query(db.Instance)
            .filter(db.Instance.sop_instance_uid == uid)
            .one_or_none()
        )
        if legacy is None:
            return None, None

        existing = (
            session.query(SnapObject)
            .filter(SnapObject.sop_instance_uid == uid)
            .count()
        )
        if existing:
            return None, None

        src_path = legacy.filename
        content_hash = catalog.hash_file(src_path)
        dst_name = catalog._object_filename(uid, content_hash)
        dst_path = os.path.abspath(os.path.join(self.objects_dir, dst_name))
        if not os.path.exists(dst_path):
            _link_or_copy(src_path, dst_path)

        values = self._row_values_from_legacy(legacy, dst_path, content_hash)
        values["commit_seq"] = self._allocate_commit_seq(session)
        row = SnapObject(**values)
        session.add(row)
        session.flush()

        old_path = None
        if os.path.abspath(src_path) != dst_path and os.path.exists(src_path):
            # Repointing happens inside the transaction; the redundant
            # in-place copy is removed by the caller only after commit.
            legacy.filename = dst_path
            old_path = src_path
        return row, old_path

    def _adopt_all_legacy(self, session):
        """Adopt every legacy row not already versioned.

        Returns the list of legacy in-place paths that may be unlinked once
        the caller's transaction has committed.
        """
        uids = [row[0] for row in session.query(db.Instance.sop_instance_uid).all()]
        unlinks = []
        for uid in uids:
            _row, old_path = self._adopt_legacy_row(session, uid)
            if old_path:
                unlinks.append(old_path)
        return unlinks

    @staticmethod
    def _row_values_from_legacy(legacy, path, content_hash):
        return {
            "commit_seq": None,  # filled by the caller's seq allocation
            "sop_instance_uid": legacy.sop_instance_uid,
            "filename": path,
            "content_hash": content_hash,
            "transfer_syntax_uid": legacy.transfer_syntax_uid,
            "sop_class_uid": legacy.sop_class_uid,
            "patient_id": legacy.patient_id,
            "patient_name": legacy.patient_name,
            "study_instance_uid": legacy.study_instance_uid,
            "study_date": legacy.study_date,
            "study_time": legacy.study_time,
            "accession_number": legacy.accession_number,
            "study_id": legacy.study_id,
            "series_instance_uid": legacy.series_instance_uid,
            "modality": legacy.modality,
            "series_number": _as_int(legacy.series_number),
            "instance_number": _as_int(legacy.instance_number),
        }

    # ------------------------------------------------------------------
    # Writes
    # ------------------------------------------------------------------
    def store(self, ds):
        """Persist a confirmed C-STORE as a new committed version.

        The object bytes are written and made durable first; the metadata
        insert and legacy catalog update then commit in one SQLite
        transaction. Returns the absolute path of the stored object.
        """
        uid = str(ds.SOPInstanceUID)
        content_hash = catalog.hash_dataset(ds)
        path = _write_object(ds, self.objects_dir, uid, content_hash)

        with self._write_lock:
            session = self.session()
            pending_unlinks = []
            try:
                # An unversioned legacy file for this UID becomes the
                # previous version, so snapshots can reach back to it.
                _row, old_path = self._adopt_legacy_row(session, uid)
                if old_path:
                    pending_unlinks.append(old_path)

                next_seq = self._allocate_commit_seq(session)
                row = SnapObject(
                    commit_seq=next_seq,
                    sop_instance_uid=uid,
                    filename=path,
                    content_hash=content_hash,
                    transfer_syntax_uid=catalog._transfer_syntax(ds),
                    sop_class_uid=catalog._sop_class(ds),
                    **_dataset_snapshot_values(ds),
                )
                session.add(row)
                session.flush()

                # Keep the legacy current-version table in sync so the
                # existing migration/tooling paths keep working unchanged.
                # db.add_instance commits the whole transaction atomically.
                db.add_instance(ds, session, path)
            except Exception:
                session.rollback()
                raise
            finally:
                session.close()

            # Remove redundant legacy in-place copies only after the
            # metadata commit; a kill before this point leaves an orphaned
            # file, never a dangling catalog path, and the next startup
            # sweep removes it.
            for old_path in pending_unlinks:
                _quiet_unlink(old_path)

            # Close the cross-process reclamation race: a separate reclaim
            # process could have unlinked this content-hashed file while our
            # metadata transaction was still open (the row did not exist yet
            # so it could not be protected). Now that the committed row
            # references it, guarantee the bytes are present by rewriting the
            # identical, content-addressed file.
            if not os.path.exists(path):
                _write_object(ds, self.objects_dir, uid, content_hash)
        return path

    # ------------------------------------------------------------------
    # Snapshot management
    # ------------------------------------------------------------------
    def create_snapshot(self, name):
        """Create a named snapshot of the current committed archive state.

        Raises :class:`SnapshotExists` if `name` is already used by a live
        snapshot. Returns a description dict.
        """
        name = _validate_name(name)
        with self._write_lock:
            session = self.session()
            try:
                existing = session.get(SnapSnapshot, name)
                if existing is not None and not existing.released:
                    raise SnapshotExists(f"snapshot {name!r} already exists")

                # Everything currently in the legacy catalog belongs to the
                # captured state.
                pending_unlinks = self._adopt_all_legacy(session)

                window = session.query(
                    func.coalesce(func.max(SnapObject.commit_seq), 0)
                ).scalar()
                if existing is not None:
                    # Reusing a previously released name: replace the row.
                    session.delete(existing)
                    session.flush()
                snapshot = SnapSnapshot(
                    name=name,
                    seq_window=window,
                    created_at=time.time(),
                    released=False,
                )
                session.add(snapshot)
                session.commit()
                description = self._describe(session, snapshot)
            except Exception:
                session.rollback()
                raise
            finally:
                session.close()

            # Unlink the now-redundant legacy in-place copies post-commit.
            for old_path in pending_unlinks:
                _quiet_unlink(old_path)
            return description

    def release_snapshot(self, name):
        """Mark a snapshot released; new requests can no longer use it.

        Already-open read leases (in-flight C-GETs) keep their object files
        pinned until the reads close. Releasing an unknown or already
        released snapshot raises :class:`SnapshotUnavailable`.
        """
        name = _validate_name(name)
        with self._write_lock:
            session = self.session()
            try:
                snapshot = session.get(SnapSnapshot, name)
                if snapshot is None or snapshot.released:
                    raise SnapshotUnavailable(
                        f"snapshot {name!r} does not exist or was released"
                    )
                snapshot.released = True
                snapshot.released_at = time.time()
                session.commit()
                return self._describe(session, snapshot)
            except Exception:
                session.rollback()
                raise
            finally:
                session.close()

    def list_snapshots(self):
        session = self.session()
        try:
            return [
                self._describe(session, row)
                for row in session.query(SnapSnapshot).order_by(SnapSnapshot.name).all()
            ]
        finally:
            session.close()

    def _get_live(self, session, name):
        snapshot = session.get(SnapSnapshot, _validate_name(name))
        if snapshot is None or snapshot.released:
            raise SnapshotUnavailable(
                f"snapshot {name!r} does not exist or was released"
            )
        return snapshot

    @staticmethod
    def _describe(session, snapshot):
        return {
            "name": snapshot.name,
            "seq_window": snapshot.seq_window,
            "created_at": snapshot.created_at,
            "released": bool(snapshot.released),
            "released_at": snapshot.released_at,
        }

    # ------------------------------------------------------------------
    # Queries
    # ------------------------------------------------------------------
    def _view_subquery(self, session, window=None):
        """Return a subquery of (sop uid, max visible commit_seq)."""
        grouped = (
            session.query(
                SnapObject.sop_instance_uid.label("uid"),
                func.max(SnapObject.commit_seq).label("max_seq"),
            )
        )
        if window is not None:
            grouped = grouped.filter(SnapObject.commit_seq <= window)
        return grouped.group_by(SnapObject.sop_instance_uid).subquery()

    def _view_query(self, session, window=None):
        sub = self._view_subquery(session, window)
        return (
            session.query(SnapObject)
            .join(
                sub,
                (SnapObject.sop_instance_uid == sub.c.uid)
                & (SnapObject.commit_seq == sub.c.max_seq),
            )
        )

    def find(self, model, identifier, snapshot_name=None):
        """Run a C-FIND/C-GET identifier query against a stable view.

        Parameters
        ----------
        model : pynetdicom.uid.UID
            The Query/Retrieve Information Model.
        identifier : pydicom.dataset.Dataset
            The request Identifier. Any private snapshot elements are
            ignored here; pass `snapshot_name` explicitly.
        snapshot_name : str or None
            Snapshot to read, or ``None`` for the current committed view.
        """
        if model not in _STUDY_ROOT and model not in _PATIENT_ROOT:
            raise ValueError(f"Unknown information model {getattr(model, 'name', model)}")

        session = self.session()
        try:
            window = None
            if snapshot_name is not None:
                snapshot = self._get_live(session, snapshot_name)
                window = snapshot.seq_window

            rows = self._search(session, model, identifier, window)
            return [SnapshotInstance(row) for row in rows]
        finally:
            session.close()

    def _search(self, session, model, identifier, window):
        """Apply identifier matching within a snapshot version window.

        The standard validation/key-stripping rules are reused, but the
        filters are collected first and applied once to a freshly built
        windowed query. SQLAlchemy 2.x ``filter()`` may return a new query
        when JOINs are present, so chaining onto the window query would
        otherwise silently drop the version-window JOIN.
        """
        from pynetdicom.apps.qrscp.catalog import (
            _apply_identifier,
            _model_attributes,
        )
        from pynetdicom.sop_class import (
            PatientRootQueryRetrieveInformationModelGet,
            PatientRootQueryRetrieveInformationModelMove,
            StudyRootQueryRetrieveInformationModelGet,
            StudyRootQueryRetrieveInformationModelMove,
        )

        if model not in _STUDY_ROOT and model not in _PATIENT_ROOT:
            raise ValueError(
                f"Unknown information model {getattr(model, 'name', model)}"
            )

        for elem in list(identifier):
            kw = elem.keyword
            if kw != "QueryRetrieveLevel" and kw not in _ATTRIBUTES:
                del identifier[elem.tag]

        if model in (
            PatientRootQueryRetrieveInformationModelGet,
            PatientRootQueryRetrieveInformationModelMove,
            StudyRootQueryRetrieveInformationModelGet,
            StudyRootQueryRetrieveInformationModelMove,
        ):
            for kw, value in _ATTRIBUTES.items():
                if value[1] == "R" and kw in identifier:
                    del identifier[kw]

        _check_identifier(identifier, model)
        attr = _model_attributes(model)

        # Collect one filter dataset per hierarchy level, up to and
        # including the requested Query/Retrieve level.
        level_filters = []
        for level, keywords in attr.items():
            present = [kw for kw in keywords if kw in identifier]
            if present:
                level_ds = Dataset()
                for kw in present:
                    setattr(level_ds, kw, getattr(identifier, kw))
                level_filters.append(level_ds)
            if level == identifier.QueryRetrieveLevel:
                break

        query = self._view_query(session, window)
        for level_ds in level_filters:
            query = _apply_identifier(query, level_ds, session, SnapObject)
        return query.all()

    # ------------------------------------------------------------------
    # Read leases (in-flight C-GET protection)
    # ------------------------------------------------------------------
    def open_read(self, model, identifier, snapshot_name=None):
        """Open a read lease for a C-GET and return ``(read_id, matches)``.

        Every object file backing the matched rows is pinned for the life
        of the lease, so snapshot release and space reclamation cannot
        remove bytes that are still being returned.
        """
        with self._write_lock:
            session = self.session()
            try:
                window = None
                if snapshot_name is not None:
                    snapshot = self._get_live(session, snapshot_name)
                    window = snapshot.seq_window

                rows = self._search(session, model, identifier, window)
                read = SnapRead(created_at=time.time())
                session.add(read)
                session.flush()
                for row in rows:
                    session.add(
                        SnapReadItem(read_id=read.read_id, object_id=row.object_id)
                    )
                session.commit()
                matches = [SnapshotInstance(row) for row in rows]
                return read.read_id, matches
            except Exception:
                session.rollback()
                raise
            finally:
                session.close()

    def close_read(self, read_id):
        """Release a read lease. Idempotent."""
        if read_id is None:
            return
        session = self.session()
        try:
            session.query(SnapReadItem).filter(
                SnapReadItem.read_id == read_id
            ).delete()
            session.query(SnapRead).filter(SnapRead.read_id == read_id).delete()
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    # ------------------------------------------------------------------
    # Space reclamation
    # ------------------------------------------------------------------
    def reclaim(self):
        """Actually delete object versions nobody needs any more.

        A backing file is protected when it is part of (a) the current
        archive view, (b) any snapshot that is still live, or (c) an
        in-flight read lease. Everything else is removed. The metadata
        deletions commit in one ``BEGIN IMMEDIATE`` transaction and the
        files are unlinked only afterwards, which together with the
        write-before-commit object protocol makes the operation safe
        against concurrent C-STOREs and forced kills.

        Returns a description dict with the number of objects and bytes
        reclaimed.
        """
        with self._write_lock:
            session = self.session()
            try:
                protected = set()

                # (a) current view
                for row in self._view_query(session).all():
                    protected.add(row.object_id)

                # (b) every live snapshot view
                live = (
                    session.query(SnapSnapshot)
                    .filter(SnapSnapshot.released.is_(False))
                    .all()
                )
                for snapshot in live:
                    for row in self._view_query(
                        session, snapshot.seq_window
                    ).all():
                        protected.add(row.object_id)

                # (c) in-flight read leases
                for row in session.query(SnapReadItem.object_id).all():
                    protected.add(row[0])

                # Freeze the candidate set as plain values before any
                # delete so we never touch an expired/deleted ORM object.
                candidates = (
                    session.query(SnapObject.object_id, SnapObject.filename)
                    .filter(~SnapObject.object_id.in_(protected))
                    .all()
                )
                candidate_ids = [row[0] for row in candidates]
                id_to_path = {row[0]: row[1] for row in candidates}
                reclaimed_bytes = sum(
                    _file_size(path) for path in id_to_path.values()
                )

                orphan_paths = []
                if candidate_ids:
                    # Take the database write lock up front so a concurrent
                    # store transaction cannot commit between our
                    # protection-set computation and the row deletes. A
                    # fresh connection runs the IMMEDIATE write transaction
                    # independently of this read session's identity map.
                    writer = self.session()
                    try:
                        with writer.begin():
                            writer.execute(_immediate())
                            still_orphan = {
                                row[0]
                                for row in writer.query(SnapObject.object_id)
                                .filter(
                                    SnapObject.object_id.in_(candidate_ids)
                                )
                                .all()
                            }
                            writer.query(SnapObject).filter(
                                SnapObject.object_id.in_(still_orphan)
                            ).delete(synchronize_session=False)
                        orphan_paths = [
                            id_to_path[oid]
                            for oid in candidate_ids
                            if oid in still_orphan
                        ]
                    finally:
                        writer.close()
            finally:
                session.close()

            # Unlink only after the metadata commit: an uncommitted store
            # never has a row here, and if we are killed between commit and
            # unlink the next startup sweep removes the now-unknown file.
            # Unknown-file sweeping is intentionally NOT done here: a
            # separate server process may have just renamed a new object into
            # objects/ before its metadata row commits, and reclaim must not
            # remove such a file. Startup recovery handles stale unknown
            # files once no writer is active.
            for path in orphan_paths:
                try:
                    os.remove(path)
                except FileNotFoundError:
                    pass

            return {
                "objects_reclaimed": len(orphan_paths),
                "bytes_reclaimed": reclaimed_bytes,
            }


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------
def _immediate():
    from sqlalchemy import text

    return text("BEGIN IMMEDIATE")


def _validate_name(name):
    if name is None:
        raise SnapshotError("snapshot name is required")
    name = str(name).strip()
    if not name or len(name) > 128:
        raise SnapshotError("snapshot name must be 1-128 characters")
    if name != name.strip() or any(c in name for c in "/\\\x00"):
        raise SnapshotError(f"invalid snapshot name {name!r}")
    return name


def _as_int(value):
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _file_size(path):
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def _quiet_unlink(path):
    """Remove a file, tolerating it already being gone."""
    try:
        os.remove(path)
    except FileNotFoundError:
        pass
    except OSError:
        pass


def _dataset_snapshot_values(ds):
    """Extract the snap_object query columns from a dataset."""

    def get(keyword):
        if keyword not in ds:
            return None
        return ds[keyword].value

    return {
        "patient_id": get("PatientID"),
        "patient_name": (
            str(get("PatientName")) if get("PatientName") is not None else None
        ),
        "study_instance_uid": get("StudyInstanceUID"),
        "study_date": get("StudyDate"),
        "study_time": get("StudyTime"),
        "accession_number": get("AccessionNumber"),
        "study_id": get("StudyID"),
        "series_instance_uid": get("SeriesInstanceUID"),
        "modality": get("Modality"),
        "series_number": _as_int(get("SeriesNumber")),
        "instance_number": _as_int(get("InstanceNumber")),
    }
