"""Catalog backends for the qrscp application.

This module contains the storage backend abstraction used by the online
migration feature. Two backend implementations are provided:

* :class:`LegacyBackend` - the original flat, single-table-per-level schema
  used by the SQLite database created by :mod:`pynetdicom.apps.qrscp.db`.
  The schema is kept unchanged so existing deployments and tests continue
  to work.
* :class:`NormalizedBackend` - a properly normalised schema with real
  foreign keys which can be hosted by either SQLite or PostgreSQL.

Both backends expose the same interface, so the DIMSE handlers and the
migration coordinator are independent of the underlying database engine.

The catalog only stores *metadata*. The SOP Instance objects themselves
are stored on the filesystem using content-hashed, immutable filenames so
that a catalog record always identifies one exact version of an object.
"""

from __future__ import annotations

import hashlib
import os
import tempfile

try:
    from sqlalchemy import (
        BigInteger,
        Column,
        ForeignKey,
        Integer,
        String,
        create_engine,
    )
    from sqlalchemy.dialects.postgresql import insert as pg_insert
    from sqlalchemy.dialects.sqlite import insert as sqlite_insert
    from sqlalchemy.orm import declarative_base, sessionmaker
except ImportError as exc:  # pragma: no cover
    raise SystemExit("qrscp requires the sqlalchemy package") from exc

from sqlalchemy.orm import relationship

from pydicom.dataset import Dataset

from pynetdicom.apps.qrscp import db
from pynetdicom.apps.qrscp.db import (
    InvalidIdentifier,
    _ATTRIBUTES,
    _check_identifier,
    _PATIENT_ROOT,
    _PATIENT_ROOT_ATTRIBUTES,
    _STUDY_ROOT,
    _STUDY_ROOT_ATTRIBUTES,
    _TRANSLATION,
)
from pynetdicom.sop_class import (
    PatientRootQueryRetrieveInformationModelGet,
    PatientRootQueryRetrieveInformationModelMove,
    StudyRootQueryRetrieveInformationModelGet,
    StudyRootQueryRetrieveInformationModelMove,
)


# ---------------------------------------------------------------------------
# Normalised schema (PostgreSQL and SQLite compatible)
# ---------------------------------------------------------------------------
NBase = declarative_base()


class NPatient(NBase):
    __tablename__ = "qr_patient"

    # (0010,0020) Patient ID | VR LO, VM 1, U
    patient_id = Column(String(64), primary_key=True)
    # (0010,0010) Patient's Name | VR PN, VM 1, R
    patient_name = Column(String(400))


class NStudy(NBase):
    __tablename__ = "qr_study"

    # (0020,000D) Study Instance UID | VR UI, VM 1, U
    study_instance_uid = Column(String(64), primary_key=True)
    # (0008,0020) Study Date | VR DA, VM 1, R
    study_date = Column(String(8))
    # (0008,0030) Study Time | VR TM, VM 1, R
    study_time = Column(String(14))
    # (0008,0050) Accession Number | VR SH, VM 1, R
    accession_number = Column(String(16))
    # (0020,0010) Study ID | VR SH, VM 1, R
    study_id = Column(String(16))
    patient_id = Column(
        String(64), ForeignKey("qr_patient.patient_id"), nullable=False, index=True
    )

    patient = relationship("NPatient", lazy="joined", viewonly=True)


class NSeries(NBase):
    __tablename__ = "qr_series"

    # (0020,000E) Series Instance UID | VR UI, VM 1, U
    series_instance_uid = Column(String(64), primary_key=True)
    # (0008,0060) Modality | VR CS, VM 1, R
    modality = Column(String(16))
    # (0020,0011) Series Number | VR IS, VM 1, R
    series_number = Column(Integer)
    study_instance_uid = Column(
        String(64),
        ForeignKey("qr_study.study_instance_uid"),
        nullable=False,
        index=True,
    )

    study = relationship("NStudy", lazy="joined", viewonly=True)


class NImage(NBase):
    __tablename__ = "qr_image"

    # (0008,0018) SOP Instance UID | VR UI, VM 1, U
    sop_instance_uid = Column(String(64), primary_key=True)
    # (0020,0013) Instance Number | VR IS, VM 1, R
    instance_number = Column(Integer)
    series_instance_uid = Column(
        String(64),
        ForeignKey("qr_series.series_instance_uid"),
        nullable=False,
        index=True,
    )

    series = relationship("NSeries", lazy="joined", viewonly=True)


class NInstance(NBase):
    __tablename__ = "qr_instance"

    # (0008,0018) SOP Instance UID | VR UI, VM 1, U
    sop_instance_uid = Column(
        String(64), ForeignKey("qr_image.sop_instance_uid"), primary_key=True
    )
    # Absolute path to the stored, immutable SOP Instance file
    filename = Column(String, nullable=False)
    # SHA-256 of the stored file bytes
    content_hash = Column(String(64), nullable=False)
    # Transfer Syntax UID of the SOP Instance
    transfer_syntax_uid = Column(String(64))
    sop_class_uid = Column(String(64))
    # Monotonic per-instance version, incremented for every replacement
    version = Column(BigInteger, nullable=False, default=1)

    image = relationship("NImage", lazy="joined", viewonly=True)

    # Flat, read-only accessors mirroring db.Instance so callers can treat
    # rows from either backend identically. Stored sentinel unique keys are
    # decoded back to ``None``. The SOP Instance UID column itself is decoded
    # by :func:`decode_row_uid` at the point rows are consumed.
    @property
    def instance_number(self):
        return None if self.image is None else self.image.instance_number

    @property
    def series_instance_uid(self):
        if self.image is None:
            return None
        return _decode_key(self.image.series_instance_uid)

    @property
    def modality(self):
        return None if self.image is None or self.image.series is None else self.image.series.modality

    @property
    def series_number(self):
        return None if self.image is None or self.image.series is None else self.image.series.series_number

    @property
    def study_instance_uid(self):
        if self.image is None or self.image.series is None:
            return None
        return _decode_key(self.image.series.study_instance_uid)

    @property
    def study_date(self):
        if self.image is None or self.image.series is None or self.image.series.study is None:
            return None
        return self.image.series.study.study_date

    @property
    def study_time(self):
        if self.image is None or self.image.series is None or self.image.series.study is None:
            return None
        return self.image.series.study.study_time

    @property
    def accession_number(self):
        if self.image is None or self.image.series is None or self.image.series.study is None:
            return None
        return self.image.series.study.accession_number

    @property
    def study_id(self):
        if self.image is None or self.image.series is None or self.image.series.study is None:
            return None
        return self.image.series.study.study_id

    @property
    def patient_id(self):
        if (
            self.image is None
            or self.image.series is None
            or self.image.series.study is None
        ):
            return None
        return _decode_key(self.image.series.study.patient_id)

    @property
    def patient_name(self):
        if (
            self.image is None
            or self.image.series is None
            or self.image.series.study is None
            or self.image.series.study.patient is None
        ):
            return None
        return self.image.series.study.patient.patient_name

    def as_identifier(self, identifier, model):
        """Return an Identifier dataset matching the elements from a query."""
        return identifier_from_row(self, identifier, model)

    @property
    def context(self):
        """Return a presentation context for the Instance."""
        from pynetdicom import build_context

        if None in (self.sop_class_uid, self.transfer_syntax_uid):
            raise ValueError(
                "Cannot determine which presentation context is required for "
                "the SOP Instance"
            )
        return build_context(self.sop_class_uid, self.transfer_syntax_uid)


# Attribute names present on both Instance implementations, used by the
# unified search and identifier response code.
_INSTANCE_ATTRS = [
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
    "sop_instance_uid",
    "instance_number",
    "filename",
    "transfer_syntax_uid",
    "sop_class_uid",
    "content_hash",
    "version",
]


# ---------------------------------------------------------------------------
# Unified C-FIND / C-GET / C-MOVE query building
# ---------------------------------------------------------------------------
def _joined_query(session, instance_cls, base_query=None):
    """Return a query over `instance_cls` joined to every parent level.

    The query exposes every supported attribute as a flat, filterable set
    regardless of whether the underlying schema is flat (legacy) or
    normalised (new). `base_query` optionally supplies an already filtered
    query (e.g. a snapshot version window) over the same instance class.
    """
    if base_query is not None:
        return base_query

    if base_query is not None:
        return base_query

    if instance_cls is db.Instance:
        return session.query(db.Instance)

    if instance_cls.__name__ == "SnapObject":
        return session.query(instance_cls)

    return (
        session.query(NInstance)
        .join(NImage, NInstance.sop_instance_uid == NImage.sop_instance_uid)
        .join(NSeries, NImage.series_instance_uid == NSeries.series_instance_uid)
        .join(NStudy, NSeries.study_instance_uid == NStudy.study_instance_uid)
        .join(NPatient, NStudy.patient_id == NPatient.patient_id)
    )


def _attr_column(instance_cls, name):
    """Return the ORM column for attribute `name` on `instance_cls`."""
    if instance_cls is db.Instance:
        return getattr(db.Instance, name)

    # The snapshot version table stores every supported attribute in one
    # flat row, verbatim (no sentinel encoding).
    if instance_cls.__name__ == "SnapObject":
        return getattr(instance_cls, name)

    # Map a flat attribute name onto the normalised table that owns it.
    if name in ("patient_id", "patient_name"):
        table = NPatient
    elif name in (
        "study_instance_uid",
        "study_date",
        "study_time",
        "accession_number",
        "study_id",
    ):
        table = NStudy
    elif name in ("series_instance_uid", "modality", "series_number"):
        table = NSeries
    elif name in ("sop_instance_uid", "instance_number"):
        table = NImage
    else:
        table = NInstance
    return getattr(table, name)


def _encode_filter_value(instance_cls, name, value):
    """Encode a filter value for the normalised schema's sentinel keys."""
    if instance_cls is db.Instance or value is None:
        return value
    # The snapshot table stores unique keys verbatim.
    if instance_cls.__name__ == "SnapObject":
        return value
    # Only the nullable hierarchy unique keys use the sentinel. The SOP
    # Instance UID is mandatory and stored verbatim.
    if name in (
        "patient_id",
        "study_instance_uid",
        "series_instance_uid",
    ):
        return _encode_key(value)
    return value


def _filter_single_value(query, instance_cls, elem):
    value = str(elem.value) if elem.VR == "PN" else elem.value
    name = _TRANSLATION[elem.keyword]
    column = _attr_column(instance_cls, name)
    value = _encode_filter_value(instance_cls, name, value)
    return query.filter(column == value)


def _filter_uid_list(query, instance_cls, elem):
    if not elem.value:
        return query
    name = _TRANSLATION[elem.keyword]
    column = _attr_column(instance_cls, name)
    if elem.VM == 1:
        value = _encode_filter_value(instance_cls, name, elem.value)
        return query.filter(column == value)
    values = [_encode_filter_value(instance_cls, name, v) for v in elem.value]
    return query.filter(column.in_(values))


def _filter_wildcard(query, instance_cls, elem):
    value = str(elem.value) if elem.VR == "PN" else elem.value
    if value is None or value == "":
        value = "*"
    value = value.replace("*", "%").replace("?", "_")
    column = _attr_column(instance_cls, _TRANSLATION[elem.keyword])
    return query.filter(column.like(value))


def _filter_range(query, instance_cls, elem):
    start, end = elem.value.split("-")
    column = _attr_column(instance_cls, _TRANSLATION[elem.keyword])
    if start and end:
        return query.filter(column >= start, column <= end)
    if start and not end:
        return query.filter(column >= start)
    if not start and end:
        return query.filter(column <= end)
    raise ValueError("Invalid attribute value for range matching")


def _apply_identifier(query, identifier, session, instance_cls):
    """Extend `query` with the filters required by `identifier`."""
    text_vr = ["AE", "CS", "LO", "LT", "PN", "SH", "ST", "UC", "UR", "UT"]
    for elem in [e for e in identifier if e.keyword in _ATTRIBUTES]:
        vr = elem.VR
        val = elem.value
        if vr == "PN" and val:
            val = str(val)

        # Part 4, C.2.2.2.1 Single Value Matching
        if vr != "SQ" and val is not None:
            if vr in text_vr and ("*" in val or "?" in val):
                pass
            elif vr in ["DA", "TM", "DT"] and "-" in val:
                pass
            else:
                query = _filter_single_value(query, instance_cls, elem)
                continue

        # Part 4, C.2.2.2.3 Universal Matching
        if val is None:
            continue

        # Part 4, C.2.2.2.2 List of UID Matching
        if vr == "UI":
            query = _filter_uid_list(query, instance_cls, elem)
            continue

        # Part 4, C.2.2.2.4 Wild Card Matching
        if vr in text_vr and ("*" in val or "?" in val):
            query = _filter_wildcard(query, instance_cls, elem)
            continue

        # Part 4, C.2.2.2.5 Range Matching
        if vr in ["DT", "TM", "DA"] and "-" in val:
            query = _filter_range(query, instance_cls, elem)
            continue

    return query


def _model_attributes(model):
    if model in _PATIENT_ROOT:
        return _PATIENT_ROOT_ATTRIBUTES
    return _STUDY_ROOT_ATTRIBUTES


def decode_row_uid(row):
    """Return the logical SOP Instance UID for a catalog row."""
    raw = row.sop_instance_uid
    return _decode_key(raw) if isinstance(row, NInstance) else raw


def search_catalog(model, identifier, session, instance_cls, base_query=None):
    """Search a catalog backend using a Query/Retrieve *Identifier*.

    Parameters
    ----------
    model : pynetdicom.uid.UID
        The Query/Retrieve Information Model.
    identifier : pydicom.dataset.Dataset
        The Query/Retrieve request's *Identifier* dataset.
    session : sqlalchemy.orm.session.Session
        The session to use.
    instance_cls : class
        Either :class:`db.Instance` (legacy) or :class:`NInstance`.
    base_query : sqlalchemy.orm.query.Query, optional
        An existing query over `instance_cls` to extend, for example a
        snapshot version-window subquery.

    Returns
    -------
    list
        The matching instance rows.
    """
    if model not in _STUDY_ROOT and model not in _PATIENT_ROOT:
        raise ValueError(f"Unknown information model '{model.name}'")

    # Remove all optional keys, leaving only unique/required keys
    for elem in list(identifier):
        kw = elem.keyword
        if kw != "QueryRetrieveLevel" and kw not in _ATTRIBUTES:
            # Tag-based removal: unknown/private elements have no resolvable
            # keyword and ``delattr`` would raise AttributeError on them.
            del identifier[elem.tag]

    if model in (
        PatientRootQueryRetrieveInformationModelGet,
        PatientRootQueryRetrieveInformationModelMove,
        StudyRootQueryRetrieveInformationModelGet,
        StudyRootQueryRetrieveInformationModelMove,
    ):
        # Part 4, C.2.2.1.2: remove required keys from C-GET/C-MOVE
        for kw, value in _ATTRIBUTES.items():
            if value[1] == "R" and kw in identifier:
                del identifier[kw]

    # Raises InvalidIdentifier if the Identifier is invalid
    _check_identifier(identifier, model)
    attr = _model_attributes(model)

    query = _joined_query(session, instance_cls, base_query)
    for level, keywords in attr.items():
        keywords = [kw for kw in keywords if kw in identifier]
        ds = Dataset()
        for kw in keywords:
            setattr(ds, kw, getattr(identifier, kw))
        query = _apply_identifier(query, ds, session, instance_cls)
        if level == identifier.QueryRetrieveLevel:
            break

    return query.all()


def identifier_from_row(row, identifier, model):
    """Build a C-FIND response *Identifier* from an instance row.

    Works for both the legacy and normalised row types.
    """
    ds = Dataset()
    ds.QueryRetrieveLevel = identifier.QueryRetrieveLevel

    attr = _model_attributes(model)
    all_keywords = []
    for level, keywords in attr.items():
        all_keywords.extend(keywords)
        if level == identifier.QueryRetrieveLevel:
            break

    for kw in [kw for kw in all_keywords if kw in identifier]:
        name = _TRANSLATION.get(kw)
        if name is None:
            continue
        setattr(ds, kw, getattr(row, name, None))

    return ds


# ---------------------------------------------------------------------------
# Filesystem helpers - immutable, content-hashed object storage
# ---------------------------------------------------------------------------
def _object_filename(sop_instance_uid, content_hash):
    """Return the on-disk filename used for an object version."""
    safe_uid = str(sop_instance_uid).replace("/", "_").replace(os.sep, "_")
    return f"{safe_uid}.{content_hash}"


def store_object(ds, storage_dir, sop_instance_uid, content_hash):
    """Persist `ds` immutably under `storage_dir`.

    The file is written to a temporary name in the same directory and
    atomically renamed, so a concurrent reader never observes a partial
    file. Returns the absolute path of the stored object.
    """
    os.makedirs(storage_dir, exist_ok=True)
    final_name = _object_filename(sop_instance_uid, content_hash)
    final_path = os.path.abspath(os.path.join(storage_dir, final_name))
    if os.path.exists(final_path):
        return final_path

    fd, tmp_path = tempfile.mkstemp(
        prefix=f".{safe_filename(sop_instance_uid)}.", dir=storage_dir
    )
    os.close(fd)
    try:
        ds.save_as(tmp_path, write_like_original=False)
        os.replace(tmp_path, final_path)
    except Exception:
        try:
            os.remove(tmp_path)
        except OSError:
            pass
        raise

    return final_path


def safe_filename(uid):
    """Return a filesystem-safe version of a UID."""
    return str(uid).replace("/", "_").replace(os.sep, "_")


def hash_file(path, bufsize=1 << 20):
    """Return the SHA-256 hex digest of the file at `path`."""
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(bufsize)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def hash_dataset(ds, bufsize=1 << 20):
    """Return the SHA-256 hex digest of the encoded `ds` bytes.

    The dataset is encoded exactly as it would be written to disk.
    """
    buffer = tempfile.SpooledTemporaryFile(max_size=bufsize * 4)
    ds.save_as(buffer, write_like_original=False)
    buffer.seek(0)
    digest = hashlib.sha256()
    while True:
        chunk = buffer.read(bufsize)
        if not chunk:
            break
        digest.update(chunk)
    buffer.close()
    return digest.hexdigest()


# ---------------------------------------------------------------------------
# Metadata extraction
# ---------------------------------------------------------------------------
# The DICOM standard requires unique keys to be non-zero length, but real
# archives contain objects that omit them (the legacy SQLite schema happily
# stored NULLs). The normalised schema needs real primary/foreign keys, so
# missing unique keys are mapped to a reserved sentinel on write and mapped
# back to ``None`` on read. The sentinel uses 0x01 control bytes, which are
# legal in PostgreSQL text but cannot appear in a DICOM LO/UI value.
_NULL_KEY = "\x01qrscp-null-key\x01"


def _encode_key(value):
    """Map a possibly-missing unique key to a non-null stored value."""
    if value is None or value == "":
        return _NULL_KEY
    return str(value)


def _decode_key(value):
    """Inverse of :func:`_encode_key`."""
    if value == _NULL_KEY:
        return None
    return value


def _dataset_values(ds):
    """Extract the catalogued attributes from a dataset as a plain dict."""

    def get(keyword):
        if keyword not in ds:
            return None
        return ds[keyword].value

    return {
        "patient_id": get("PatientID"),
        "patient_name": str(get("PatientName")) if get("PatientName") is not None else None,
        "study_instance_uid": get("StudyInstanceUID"),
        "study_date": get("StudyDate"),
        "study_time": get("StudyTime"),
        "accession_number": get("AccessionNumber"),
        "study_id": get("StudyID"),
        "series_instance_uid": get("SeriesInstanceUID"),
        "modality": get("Modality"),
        "series_number": get("SeriesNumber"),
        "sop_instance_uid": get("SOPInstanceUID"),
        "instance_number": get("InstanceNumber"),
    }


def _transfer_syntax(ds):
    try:
        tsyntax = ds.file_meta.TransferSyntaxUID
        if tsyntax:
            return str(tsyntax)
    except (AttributeError, AssertionError):
        pass
    return None


def _sop_class(ds):
    try:
        uid = ds.SOPClassUID
        if uid:
            return str(uid)
    except (AttributeError, AssertionError):
        pass
    return None


# ---------------------------------------------------------------------------
# Backends
# ---------------------------------------------------------------------------
class Backend:
    """Abstract catalog backend.

    Attributes
    ----------
    name : str
        A short, unique label for the backend (e.g. ``"source"``).
    url : str
        The SQLAlchemy engine URL.
    storage_dir : str
        The directory used for this backend's object files.
    legacy : bool
        ``True`` for the original flat SQLite schema, ``False`` for the
        normalised schema.
    """

    legacy = False

    def __init__(self, name, url, storage_dir):
        self.name = name
        self.url = url
        self.storage_dir = os.path.abspath(storage_dir)
        self.engine = create_engine(url)
        self._session_factory = sessionmaker(bind=self.engine)

    @property
    def instance_cls(self):
        raise NotImplementedError

    def create_schema(self):
        raise NotImplementedError

    def session(self):
        """Return a new ORM session."""
        return self._session_factory()

    def dispose(self):
        self.engine.dispose()

    def search(self, model, identifier, session):
        return search_catalog(model, identifier, session, self.instance_cls)

    def get_instance(self, sop_instance_uid, session):
        key = str(sop_instance_uid)
        return (
            session.query(self.instance_cls)
            .filter(self.instance_cls.sop_instance_uid == key)
            .one_or_none()
        )

    def all_uids(self, session):
        """Return every SOP Instance UID in the catalog."""
        return [
            row[0]
            for row in session.query(self.instance_cls.sop_instance_uid).all()
        ]

    def upsert(self, ds, filepath, content_hash, session):
        """Insert or replace the metadata for `ds`.

        Must be run inside a transaction. Returns the resulting instance
        row's SOP Instance UID.
        """
        raise NotImplementedError


class LegacyBackend(Backend):
    """The original flat SQLite catalog."""

    legacy = True

    @property
    def instance_cls(self):
        return db.Instance

    def create_schema(self):
        db.Base.metadata.create_all(self.engine)

    def upsert(self, ds, filepath, content_hash, session):
        # Preserve the original behaviour exactly for legacy catalogs
        db.add_instance(ds, session, os.path.abspath(filepath))
        return str(ds.SOPInstanceUID)


class NormalizedBackend(Backend):
    """The normalised catalog, usable with PostgreSQL or SQLite."""

    legacy = False

    @property
    def instance_cls(self):
        return NInstance

    def create_schema(self):
        NBase.metadata.create_all(self.engine)

    def _upsert_table(self, session, table, values, conflict_update=None):
        """Atomic insert-or-update for the engine's dialect.

        Parameters
        ----------
        session : sqlalchemy.orm.session.Session
        table : NBase subclass
            The target table.
        values : dict
            The full row values.
        conflict_update : dict or None
            When the primary key already exists, these columns are updated.
            ``None`` means an existing row is left untouched.
        """
        dialect = session.get_bind().dialect.name
        if dialect == "postgresql":
            stmt = pg_insert(table).values(**values)
        else:
            stmt = sqlite_insert(table).values(**values)

        if conflict_update:
            pks = [c.name for c in table.__table__.primary_key.columns]
            stmt = stmt.on_conflict_do_update(
                index_elements=pks, set_=conflict_update
            )
        else:
            pks = [c.name for c in table.__table__.primary_key.columns]
            stmt = stmt.on_conflict_do_nothing(index_elements=pks)
        session.execute(stmt)

    def upsert(self, ds, filepath, content_hash, session):
        """Insert or replace the metadata for `ds` atomically.

        All statements run inside the caller's transaction and use
        ``ON CONFLICT`` semantics so concurrent C-STOREs for the same
        patient/study/series/instance cannot race on parent rows.
        """
        values = _dataset_values(ds)
        uid = values["sop_instance_uid"]
        if uid is None:
            raise ValueError("SOPInstanceUID is required")

        # Merge the hierarchy top-down. Optional attributes are only
        # overwritten when the incoming object supplies a value. Patient,
        # study and series unique keys may be missing on real-world objects
        # and are encoded with a sentinel so the normalised constraints stay
        # satisfied. The SOP Instance UID is mandatory per the DICOM standard.
        patient_key = _encode_key(values["patient_id"])
        study_key = _encode_key(values["study_instance_uid"])
        series_key = _encode_key(values["series_instance_uid"])
        instance_key = str(uid)
        if not instance_key:
            raise ValueError("SOPInstanceUID is required")

        self._upsert_table(
            session,
            NPatient,
            {
                "patient_id": patient_key,
                "patient_name": values["patient_name"],
            },
            conflict_update=(
                {"patient_name": values["patient_name"]}
                if values["patient_name"] is not None
                else None
            ),
        )

        study_update = {
            key: values[key]
            for key in (
                "study_date",
                "study_time",
                "accession_number",
                "study_id",
            )
            if values[key] is not None
        }
        self._upsert_table(
            session,
            NStudy,
            {
                "study_instance_uid": study_key,
                "study_date": values["study_date"],
                "study_time": values["study_time"],
                "accession_number": values["accession_number"],
                "study_id": values["study_id"],
                "patient_id": patient_key,
            },
            conflict_update=study_update or None,
        )

        series_update = {}
        if values["modality"] is not None:
            series_update["modality"] = values["modality"]
        if values["series_number"] is not None:
            series_update["series_number"] = values["series_number"]
        self._upsert_table(
            session,
            NSeries,
            {
                "series_instance_uid": series_key,
                "modality": values["modality"],
                "series_number": values["series_number"],
                "study_instance_uid": study_key,
            },
            conflict_update=series_update or None,
        )

        if values["instance_number"] is not None:
            image_update = {"instance_number": values["instance_number"]}
        else:
            image_update = None
        self._upsert_table(
            session,
            NImage,
            {
                "sop_instance_uid": instance_key,
                "instance_number": values["instance_number"],
                "series_instance_uid": series_key,
            },
            conflict_update=image_update,
        )

        # The instance row: replacements atomically bump the version and
        # point at the new immutable object file. The version is computed
        # by the database so concurrent stores for the same UID cannot lose
        # an increment.
        dialect = session.get_bind().dialect.name
        if dialect == "postgresql":
            stmt = pg_insert(NInstance).values(
                sop_instance_uid=instance_key,
                filename=os.path.abspath(filepath),
                content_hash=content_hash,
                transfer_syntax_uid=_transfer_syntax(ds),
                sop_class_uid=_sop_class(ds),
                version=1,
            )
            stmt = stmt.on_conflict_do_update(
                index_elements=["sop_instance_uid"],
                set_={
                    "filename": os.path.abspath(filepath),
                    "content_hash": content_hash,
                    "transfer_syntax_uid": _transfer_syntax(ds),
                    "sop_class_uid": _sop_class(ds),
                    "version": NInstance.version + 1,
                },
            )
        else:
            # SQLite serialises writers, so the SELECT-then-upsert inside one
            # transaction cannot interleave with another writer.
            existing = session.get(NInstance, instance_key)
            next_version = 1 if existing is None else (existing.version or 0) + 1
            stmt = sqlite_insert(NInstance).values(
                sop_instance_uid=instance_key,
                filename=os.path.abspath(filepath),
                content_hash=content_hash,
                transfer_syntax_uid=_transfer_syntax(ds),
                sop_class_uid=_sop_class(ds),
                version=next_version,
            )
            stmt = stmt.on_conflict_do_update(
                index_elements=["sop_instance_uid"],
                set_={
                    "filename": os.path.abspath(filepath),
                    "content_hash": content_hash,
                    "transfer_syntax_uid": _transfer_syntax(ds),
                    "sop_class_uid": _sop_class(ds),
                    "version": next_version,
                },
            )
        session.execute(stmt)
        session.expire_all()
        return uid

    def insert_if_absent(self, ds, filepath, content_hash, session):
        """Insert metadata for `ds` only when the SOP Instance is new.

        Used by the migration bulk copy. Every statement uses
        ``ON CONFLICT DO NOTHING`` semantics, so a row created by a
        concurrent confirmed C-STORE is never downgraded or overwritten by
        an older copy from the source catalog. Returns ``True`` when a new
        instance row was inserted, ``False`` when the UID already existed.
        """
        values = _dataset_values(ds)
        uid = values["sop_instance_uid"]
        if uid is None:
            raise ValueError("SOPInstanceUID is required")

        patient_key = _encode_key(values["patient_id"])
        study_key = _encode_key(values["study_instance_uid"])
        series_key = _encode_key(values["series_instance_uid"])
        instance_key = str(uid)

        # Hierarchy rows: leave any existing row untouched.
        self._upsert_table(
            session,
            NPatient,
            {"patient_id": patient_key, "patient_name": values["patient_name"]},
        )
        self._upsert_table(
            session,
            NStudy,
            {
                "study_instance_uid": study_key,
                "study_date": values["study_date"],
                "study_time": values["study_time"],
                "accession_number": values["accession_number"],
                "study_id": values["study_id"],
                "patient_id": patient_key,
            },
        )
        self._upsert_table(
            session,
            NSeries,
            {
                "series_instance_uid": series_key,
                "modality": values["modality"],
                "series_number": values["series_number"],
                "study_instance_uid": study_key,
            },
        )
        self._upsert_table(
            session,
            NImage,
            {
                "sop_instance_uid": instance_key,
                "instance_number": values["instance_number"],
                "series_instance_uid": series_key,
            },
        )

        # The decisive guard: only insert the instance when the UID is new.
        dialect = session.get_bind().dialect.name
        if dialect == "postgresql":
            stmt = pg_insert(NInstance).values(
                sop_instance_uid=instance_key,
                filename=os.path.abspath(filepath),
                content_hash=content_hash,
                transfer_syntax_uid=_transfer_syntax(ds),
                sop_class_uid=_sop_class(ds),
                version=1,
            )
        else:
            stmt = sqlite_insert(NInstance).values(
                sop_instance_uid=instance_key,
                filename=os.path.abspath(filepath),
                content_hash=content_hash,
                transfer_syntax_uid=_transfer_syntax(ds),
                sop_class_uid=_sop_class(ds),
                version=1,
            )
        result = session.execute(
            stmt.on_conflict_do_nothing(index_elements=["sop_instance_uid"])
        )
        inserted = result.rowcount if result.rowcount is not None else 0
        session.expire_all()
        return bool(inserted)

    def next_version(self, uid, session):
        instance = session.get(NInstance, uid)
        return 1 if instance is None else (instance.version or 0) + 1

    def migration_state_get(self, key, session):
        """Return a migration state value, or ``None`` if not present."""
        row = session.get(MigrationState, key)
        return None if row is None else row.value

    def migration_state_set(self, key, value, session):
        row = session.get(MigrationState, key)
        if row is None:
            session.add(MigrationState(key=key, value=str(value)))
        else:
            row.value = str(value)


class MigrationState(NBase):
    """Key/value table used to make the bulk copy resumable."""

    __tablename__ = "qr_migration_state"

    key = Column(String(64), primary_key=True)
    value = Column(String(512))
