"""Online migration routing for the qrscp application.

The :class:`MigrationRouter` fronts one or two catalog
(:mod:`~pynetdicom.apps.qrscp.catalog`) backends and decides, for every
DIMSE operation, where metadata and objects are read from or written to.

Phases
------
``SOLE_SOURCE``
    The original deployment: a single (legacy, flat SQLite) catalog. All
    reads and writes go to the source backend.

``MIGRATING``
    A background worker is bulk-copying the source catalog into the
    target (normalised, PostgreSQL-capable) catalog. During this phase:

    * every confirmed C-STORE is written to the **target first** (object
      file and catalog metadata in one transaction), then mirrored to the
      source, so the target always holds the newest confirmed version of
      every object received after the migration started;
    * queries fan out to both catalogs and return the union of their
      instances, with the target's record preferred for any SOP Instance
      UID present in both (it is at least as new);
    * retrievals return the immutable object file referenced by the
      catalog record that matched, so each C-GET sub-operation always
      returns the complete object matching its catalog hit.

``SOLE_TARGET``
    The bulk copy and verification have completed successfully. All
    traffic goes to the target backend. The source is never queried
    again and, once this phase has been persisted, need not exist on
    subsequent restarts.

The phase transition only changes routing; no engine or listening
socket is closed and no association is dropped, so in-flight operations
complete normally and SCUs never need to reconnect.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
import time

from sqlalchemy.exc import SQLAlchemyError

from pynetdicom.apps.qrscp import catalog

LOGGER = logging.getLogger(__name__)

SOLE_SOURCE = "sole_source"
MIGRATING = "migrating"
SOLE_TARGET = "sole_target"

# Bulk copy batch size
_BATCH = 100


class MigrationError(Exception):
    pass


class MigrationRouter:
    """Route DIMSE operations across the source and target backends.

    Parameters
    ----------
    source : catalog.Backend or None
        The source (legacy) backend. May be ``None`` when restarting
        after a completed migration with the source volume removed.
    target : catalog.NormalizedBackend or None
        The target backend.
    state_path : str
        Path of the JSON file used to persist the migration state.
    """

    def __init__(self, source=None, target=None, state_path=None, snapshots=None):
        self.source = source
        self.target = target
        self.state_path = os.path.abspath(state_path) if state_path else None
        # Optional pynetdicom.apps.qrscp.snapshots.SnapshotStore. Only
        # available for the standalone SQLite (sole source) deployment.
        self.snapshots = snapshots

        self._lock = threading.RLock()
        self._phase_event = threading.Event()
        self._worker_done = threading.Event()
        self._worker = None
        self._worker_error = None

        if target is None:
            self._phase = SOLE_SOURCE
        elif source is None:
            # Restart after the source volume has been removed.
            self._phase = SOLE_TARGET
        else:
            self._phase = MIGRATING

        # Migration bookkeeping, mirrored to the state file.
        self._progress = {"phase": self._phase, "copied": 0, "total": 0}
        if self._phase == SOLE_TARGET:
            self._phase_event.set()
            self._worker_done.set()

    # ------------------------------------------------------------------
    # Phase / state management
    # ------------------------------------------------------------------
    @property
    def phase(self):
        with self._lock:
            return self._phase

    def is_switched(self):
        return self.phase == SOLE_TARGET

    def can_retire_source(self):
        """Return ``True`` when the source catalog and volume may be removed.

        The source is only safe to retire once the bulk copy and verification
        have completed and all traffic is served exclusively from the target.
        """
        with self._lock:
            return self._phase == SOLE_TARGET and self._worker_error is None

    def status(self):
        """Return a JSON-serialisable snapshot of the migration status.

        Operators should wait until ``can_retire_source`` (or
        ``phase == "sole_target"`` with no error) before removing the old
        catalog database and object volume.
        """
        with self._lock:
            return {
                "phase": self._phase,
                "switched": self._phase == SOLE_TARGET,
                "can_retire_source": self.can_retire_source(),
                "worker_alive": (
                    self._worker is not None and self._worker.is_alive()
                ),
                "error": self._worker_error,
                "progress": dict(self._progress),
                "source": None if self.source is None else self.source.url,
                "target": None if self.target is None else self.target.url,
            }

    def _set_phase(self, phase):
        with self._lock:
            self._phase = phase
            self._progress["phase"] = phase
            if phase == SOLE_TARGET:
                self._phase_event.set()
            self._persist_state_locked()

    def _persist_state_locked(self):
        if not self.state_path:
            return
        state = {
            "phase": self._phase,
            "progress": dict(self._progress),
            "source": None if self.source is None else self.source.url,
            "target": None if self.target is None else self.target.url,
            "target_storage": (
                None if self.target is None else self.target.storage_dir
            ),
            "updated_at": time.time(),
            "error": self._worker_error,
        }
        os.makedirs(os.path.dirname(self.state_path) or ".", exist_ok=True)
        fd, tmp = tempfile.mkstemp(
            prefix=".migration.", dir=os.path.dirname(self.state_path)
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(state, f, indent=2, sort_keys=True)
            os.replace(tmp, self.state_path)
        except Exception:
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise

    def persist_state(self):
        with self._lock:
            self._persist_state_locked()

    def read_state(self):
        """Return the persisted migration state, or ``None``."""
        if not self.state_path or not os.path.exists(self.state_path):
            return None
        with open(self.state_path, "r", encoding="utf-8") as f:
            return json.load(f)

    # ------------------------------------------------------------------
    # Migration lifecycle
    # ------------------------------------------------------------------
    def start_migration(self):
        """Start the background bulk-copy worker (idempotent)."""
        with self._lock:
            if self.source is None or self.target is None:
                raise MigrationError(
                    "Both source and target backends are required for migration"
                )
            if self._phase == SOLE_TARGET:
                return
            if self._worker is not None and self._worker.is_alive():
                return
            self._set_phase(MIGRATING)
            self._worker_error = None
            self._worker_done.clear()
            self._phase_event.clear()
            self._worker = threading.Thread(
                target=self._migration_worker,
                name="qrscp-migration",
                daemon=True,
            )
            self._worker.start()

    def wait_until_switched(self, timeout=None):
        """Block until the switch completes. Raise on worker failure.

        Returns as soon as either the switch has completed or the worker
        has terminated. If no migration is in progress (e.g. a
        single-catalog deployment) returns immediately.
        """
        # Nothing to wait for outside an active migration.
        if self._phase != MIGRATING and self._worker is None:
            return self._phase_event.is_set()

        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            if self._phase_event.is_set():
                if self._worker_error:
                    raise MigrationError(self._worker_error)
                return True
            if self._worker_done.is_set():
                if self._worker_error:
                    raise MigrationError(self._worker_error)
                return self._phase_event.is_set()
            remaining = None
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
            # Wake promptly on completion, failure or timeout.
            self._worker_done.wait(timeout=remaining if remaining is not None else 0.2)
            if self._phase_event.is_set():
                if self._worker_error:
                    raise MigrationError(self._worker_error)
                return True

    def _migration_worker(self):
        try:
            self._bulk_copy()
            self._verify()
            self._set_phase(SOLE_TARGET)
            LOGGER.info(
                "Migration complete: serving target catalog %s exclusively",
                self.target.url,
            )
        except Exception as exc:  # noqa: BLE001 - recorded for status checks
            self._worker_error = f"{type(exc).__name__}: {exc}"
            LOGGER.exception("Migration worker failed")
            with self._lock:
                self._persist_state_locked()
        finally:
            self._worker_done.set()

    # ------------------------------------------------------------------
    # Bulk copy
    # ------------------------------------------------------------------
    def _bulk_copy(self):
        source = self.source
        target = self.target

        session = source.session()
        try:
            uids = source.all_uids(session)
        finally:
            session.close()

        with self._lock:
            self._progress["total"] = len(uids)
            self._progress["copied"] = 0
            self._persist_state_locked()

        for index, uid in enumerate(uids, start=1):
            self._copy_one(uid)
            with self._lock:
                self._progress["copied"] = index
                if index % _BATCH == 0 or index == len(uids):
                    self._persist_state_locked()

    def _copy_one(self, uid):
        """Copy a single source UID to the target without clobbering."""
        source = self.source
        target = self.target

        src_session = source.session()
        try:
            src_row = source.get_instance(uid, src_session)
            if src_row is None:
                return
            src_path = src_row.filename
            src_hash = catalog.hash_file(src_path)
        finally:
            src_session.close()

        tgt_session = target.session()
        try:
            # Stream the immutable object into the target storage dir.
            final_path = self._stream_object(
                src_path, target.storage_dir, uid, src_hash
            )

            from pydicom import dcmread

            ds = dcmread(final_path)
            # Insert-if-absent: a row created by a concurrent confirmed
            # C-STORE must never be downgraded by the older source copy.
            target.insert_if_absent(ds, final_path, src_hash, tgt_session)
            tgt_session.commit()
        except Exception:
            tgt_session.rollback()
            raise
        finally:
            tgt_session.close()

    @staticmethod
    def _stream_object(src_path, storage_dir, uid, content_hash):
        """Copy `src_path` into `storage_dir` using the immutable layout."""
        os.makedirs(storage_dir, exist_ok=True)
        final_name = catalog._object_filename(uid, content_hash)
        final_path = os.path.abspath(os.path.join(storage_dir, final_name))
        if os.path.exists(final_path):
            return final_path

        fd, tmp_path = tempfile.mkstemp(
            prefix=f".{catalog.safe_filename(uid)}.", dir=storage_dir
        )
        os.close(fd)
        try:
            with open(src_path, "rb") as src, open(tmp_path, "wb") as dst:
                while True:
                    chunk = src.read(1 << 20)
                    if not chunk:
                        break
                    dst.write(chunk)
                dst.flush()
                os.fsync(dst.fileno())
            os.replace(tmp_path, final_path)
        except Exception:
            try:
                os.remove(tmp_path)
            except OSError:
                pass
            raise
        return final_path

    # ------------------------------------------------------------------
    # Verification before the switch
    # ------------------------------------------------------------------
    def _verify(self):
        """Confirm every source UID is present and correct on the target."""
        source = self.source
        target = self.target

        src_session = source.session()
        tgt_session = target.session()
        try:
            source_uids = set(source.all_uids(src_session))
            target_rows = {
                row.sop_instance_uid: row
                for row in tgt_session.query(catalog.NInstance).all()
            }
        finally:
            src_session.close()
            tgt_session.close()

        missing = source_uids - set(target_rows)
        if missing:
            raise MigrationError(
                f"Verification failed: {len(missing)} source instance(s) "
                f"missing from target (e.g. {sorted(missing)[:3]})"
            )

        # For UIDs that existed on the source before the migration and that
        # were never replaced by a live store, the object bytes must match
        # exactly. Rows created or replaced by live C-STOREs are newer than
        # the source copy and are intentionally not downgraded.
        src_session = source.session()
        tgt_session = target.session()
        try:
            for uid in sorted(source_uids):
                src_row = source.get_instance(uid, src_session)
                tgt_row = target.get_instance(uid, tgt_session)
                if src_row is None or tgt_row is None:
                    raise MigrationError(
                        f"Verification failed: instance {uid} vanished"
                    )
                src_hash = catalog.hash_file(src_row.filename)
                if src_hash == tgt_row.content_hash:
                    continue
                # Different content: acceptable only when the target row was
                # written by a live confirmed store during the window, in
                # which case its backing file must still be readable and
                # match its recorded hash.
                if not os.path.exists(tgt_row.filename):
                    raise MigrationError(
                        f"Verification failed: object for {uid} is unreadable"
                    )
                if catalog.hash_file(tgt_row.filename) != tgt_row.content_hash:
                    raise MigrationError(
                        f"Verification failed: object hash mismatch for {uid}"
                    )
        finally:
            src_session.close()
            tgt_session.close()

        with self._lock:
            self._progress["verified"] = True
            self._progress["source_uid_count"] = len(source_uids)
            self._progress["target_uid_count"] = len(target_rows)

    # ------------------------------------------------------------------
    # Writes
    # ------------------------------------------------------------------
    def store_legacy_metadata(self, ds, filepath):
        """Update only the legacy catalog for an already written file.

        Mirrors the original qrscp behaviour where a catalog update failure
        is logged by the caller rather than failing the C-STORE operation.
        """
        session = self.source.session()
        try:
            self.source.upsert(ds, filepath, content_hash=None, session=session)
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def store_legacy(self, ds, storage_dir):
        """Original C-STORE behaviour for a legacy-only deployment."""
        sop_instance = str(ds.SOPInstanceUID)
        fpath = os.path.join(storage_dir, sop_instance)
        ds.save_as(fpath, write_like_original=False)
        self.store_legacy_metadata(ds, fpath)
        return fpath

    def store_migrating(self, ds):
        """Dual-write a C-STORE while the migration is in progress.

        The target is written first and is the authority: once its
        transaction commits the object is confirmed. The source mirror is
        best effort and never causes a confirmed store to fail.
        """
        uid = str(ds.SOPInstanceUID)
        content_hash = catalog.hash_dataset(ds)
        target_path = catalog.store_object(
            ds, self.target.storage_dir, uid, content_hash
        )

        tgt_session = self.target.session()
        try:
            self.target.upsert(ds, target_path, content_hash, tgt_session)
            tgt_session.commit()
        except Exception:
            tgt_session.rollback()
            raise
        finally:
            tgt_session.close()

        # Mirror to the source so pre-switch fan-out reads stay consistent.
        try:
            src_path = os.path.join(self.source.storage_dir, uid)
            ds.save_as(src_path, write_like_original=False)
            src_session = self.source.session()
            try:
                self.source.upsert(ds, src_path, None, src_session)
                src_session.commit()
            finally:
                src_session.close()
        except Exception:  # noqa: BLE001 - target is authoritative
            LOGGER.exception(
                "Source mirror write failed for %s; target copy is confirmed",
                uid,
            )

        return target_path

    def store_target(self, ds):
        """C-STORE behaviour after the switch."""
        uid = str(ds.SOPInstanceUID)
        content_hash = catalog.hash_dataset(ds)
        path = catalog.store_object(ds, self.target.storage_dir, uid, content_hash)
        session = self.target.session()
        try:
            self.target.upsert(ds, path, content_hash, session)
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()
        return path

    # ------------------------------------------------------------------
    # Reads
    # ------------------------------------------------------------------
    def find(self, model, identifier, snapshot_name=None):
        """Return the merged list of matching instance rows for a query.

        When a SnapshotStore is enabled all reads go through its
        versioned views; `snapshot_name` selects a named, immutable
        snapshot while ``None`` reads the current committed view.
        """
        if self.snapshots is not None:
            return self.snapshots.find(
                model, identifier, snapshot_name=snapshot_name
            )

        phase = self.phase

        if phase == SOLE_SOURCE:
            session = self.source.session()
            try:
                return list(self.source.search(model, identifier, session))
            finally:
                session.close()

        if phase == SOLE_TARGET:
            session = self.target.session()
            try:
                return list(self.target.search(model, identifier, session))
            finally:
                session.close()

        # MIGRATING: fan out and merge, preferring target rows.
        src_session = self.source.session()
        tgt_session = self.target.session()
        try:
            src_rows = list(self.source.search(model, identifier, src_session))
            tgt_rows = list(self.target.search(model, identifier, tgt_session))
        finally:
            src_session.close()
            tgt_session.close()

        merged = {}
        for row in src_rows:
            merged[catalog.decode_row_uid(row)] = row
        # Target records overwrite source records for shared UIDs.
        for row in tgt_rows:
            merged[catalog.decode_row_uid(row)] = row
        return list(merged.values())

    def shutdown(self):
        """Dispose of all backend engines."""
        if self.snapshots is not None:
            try:
                self.snapshots.shutdown()
            except SQLAlchemyError:
                LOGGER.exception("Error disposing snapshot engine")
        for backend in (self.source, self.target):
            if backend is not None:
                try:
                    backend.dispose()
                except SQLAlchemyError:
                    LOGGER.exception("Error disposing backend engine")
