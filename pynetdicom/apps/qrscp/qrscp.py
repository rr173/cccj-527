#!/usr/bin/env python
"""A Verification, Storage and Query/Retrieve SCP application.

In addition to the original single-catalog (SQLite) deployment, qrscp
supports an *online migration* to a second, normalised catalog that may be
hosted by PostgreSQL. See :mod:`pynetdicom.apps.qrscp.router` for the
routing and consistency guarantees.
"""

import argparse
from configparser import ConfigParser
import json
import os
import sys

import pydicom.config
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from pynetdicom import (
    AE,
    _config,
    evt,
    _handlers,
    AllStoragePresentationContexts,
    ALL_TRANSFER_SYNTAXES,
    UnifiedProcedurePresentationContexts,
)
from pynetdicom.apps.common import setup_logging
from pynetdicom.sop_class import (
    Verification,
    ModalityWorklistInformationFind,
    PatientRootQueryRetrieveInformationModelFind,
    PatientRootQueryRetrieveInformationModelMove,
    PatientRootQueryRetrieveInformationModelGet,
    StudyRootQueryRetrieveInformationModelFind,
    StudyRootQueryRetrieveInformationModelMove,
    StudyRootQueryRetrieveInformationModelGet,
)
from pynetdicom.utils import set_ae

from pynetdicom.apps.qrscp.handlers import (
    handle_echo,
    handle_find,
    handle_get,
    handle_move,
    handle_store,
)
from pynetdicom.apps.qrscp import catalog, db
from pynetdicom.apps.qrscp.router import MigrationRouter, SOLE_TARGET
from pynetdicom.apps.qrscp import snapshots as snapshot_mod

# Use `None` for empty values
pydicom.config.use_none_as_empty_text_VR_value = True
# Don't log identifiers
_config.LOG_RESPONSE_IDENTIFIERS = False


# Override the standard logging handlers
def _dont_log(event):
    pass


_handlers._send_c_find_rsp = _dont_log
_handlers._send_c_get_rsp = _dont_log
_handlers._send_c_move_rsp = _dont_log
_handlers._send_c_store_rq = _dont_log
_handlers._recv_c_store_rsp = _dont_log


__version__ = "1.2.0"


def _log_config(config, logger):
    """Log the configuration settings.

    Parameters
    ----------
    logger : logging.Logger
        The application's logger.
    """
    logger.debug("Configuration settings")
    app = config["DEFAULT"]
    aet, port, pdu = app["ae_title"], app["port"], app["max_pdu"]
    logger.debug(f"  AE title: {aet}, Port: {port}, Max. PDU: {pdu}")
    logger.debug("  Timeouts:")
    acse, dimse = app["acse_timeout"], app["dimse_timeout"]
    network = app["network_timeout"]
    logger.debug(f"    ACSE: {acse}, DIMSE: {dimse}, Network: {network}")
    logger.debug(f"  Storage directory: {app['instance_location']}")
    logger.debug(f"  Database location: {app['database_location']}")
    if app.get("target_database_url"):
        logger.debug(f"  Target database: {app['target_database_url']}")
        logger.debug(
            f"  Target storage directory: {app['target_instance_location']}"
        )

    if config.sections():
        logger.debug("  Move destinations: ")
    else:
        logger.debug("  Move destinations: none")

    for ae_title in config.sections():
        addr = config[ae_title]["address"]
        port = config[ae_title]["port"]
        logger.debug(f"    {ae_title}: ({addr}, {port})")

    logger.debug("")


def _setup_argparser(args=None):
    """Setup the command line arguments"""
    # Description
    parser = argparse.ArgumentParser(
        prog="qrscp",
        description=(
            "The qrscp application implements a Service Class Provider (SCP) "
            "for the Verification, Storage and Query/Retrieve (QR) Service "
            "Classes."
        ),
        usage="qrscp [options]",
    )

    # General Options
    gen_opts = parser.add_argument_group("General Options")
    gen_opts.add_argument(
        "--version", help="print version information and exit", action="store_true"
    )
    output = gen_opts.add_mutually_exclusive_group()
    output.add_argument(
        "-q",
        "--quiet",
        help="quiet mode, print no warnings and errors",
        action="store_const",
        dest="log_type",
        const="q",
    )
    output.add_argument(
        "-v",
        "--verbose",
        help="verbose mode, print processing details",
        action="store_const",
        dest="log_type",
        const="v",
    )
    output.add_argument(
        "-d",
        "--debug",
        help="debug mode, print debug information",
        action="store_const",
        dest="log_type",
        const="d",
    )
    gen_opts.add_argument(
        "-ll",
        "--log-level",
        metavar="[l]",
        help=("use level l for the logger (critical, error, warn, info, debug)"),
        type=str,
        choices=["critical", "error", "warn", "info", "debug"],
    )
    fdir = os.path.abspath(os.path.dirname(__file__))
    fpath = os.path.join(fdir, "default.ini")
    gen_opts.add_argument(
        "-c",
        "--config",
        metavar="[f]ilename",
        help="use configuration file f",
        default=fpath,
    )

    net_opts = parser.add_argument_group("Networking Options")
    net_opts.add_argument(
        "--port",
        help="override the configured TCP/IP listen port number",
    )
    net_opts.add_argument(
        "-aet",
        "--ae-title",
        metavar="[a]etitle",
        help="override the configured AE title",
    )
    net_opts.add_argument(
        "-ta",
        "--acse-timeout",
        metavar="[s]econds",
        help="override the configured timeout for ACSE messages",
    )
    net_opts.add_argument(
        "-td",
        "--dimse-timeout",
        metavar="[s]econds",
        help="override the configured timeout for DIMSE messages",
    )
    net_opts.add_argument(
        "-tn",
        "--network-timeout",
        metavar="[s]econds",
        help="override the configured timeout for the network",
    )
    net_opts.add_argument(
        "-pdu",
        "--max-pdu",
        metavar="[n]umber of bytes",
        help="override the configured max receive pdu to n bytes",
    )
    net_opts.add_argument(
        "-ba",
        "--bind-address",
        metavar="[a]ddress",
        help="override the configured address of the network interface to listen on",
    )

    db_opts = parser.add_argument_group("Database Options")
    db_opts.add_argument(
        "--database-location",
        metavar="[f]ile",
        help="override the location of the source database using file f",
        type=str,
    )
    db_opts.add_argument(
        "--instance-location",
        metavar="[d]irectory",
        help=("override the configured source instance storage location to directory d"),
        type=str,
    )
    db_opts.add_argument(
        "--clean",
        help=(
            "remove all entries from the source database and delete the "
            "corresponding stored instances"
        ),
        action="store_true",
    )

    mig_opts = parser.add_argument_group("Online Migration Options")
    mig_opts.add_argument(
        "--migrate",
        help=(
            "start (or resume) an online migration from the source catalog to "
            "the target catalog. The service keeps serving DICOM throughout "
            "and switches to the target automatically once complete."
        ),
        action="store_true",
    )
    mig_opts.add_argument(
        "--target-database-url",
        metavar="[u]rl",
        help=(
            "SQLAlchemy URL of the target catalog, e.g. "
            "postgresql+psycopg2://user:pass@host:5432/dbname"
        ),
        type=str,
    )
    mig_opts.add_argument(
        "--target-instance-location",
        metavar="[d]irectory",
        help="directory used to store target-side SOP Instance objects",
        type=str,
    )
    mig_opts.add_argument(
        "--migration-state",
        metavar="[f]ile",
        help="JSON file used to persist the migration phase and progress",
        type=str,
    )
    mig_opts.add_argument(
        "--migration-status",
        help=(
            "print the persisted migration status and exit without starting "
            "the server"
        ),
        action="store_true",
    )
    mig_opts.add_argument(
        "--migration-wait",
        metavar="[s]econds",
        help=(
            "block at startup until the migration has switched, or up to s "
            "seconds (default: wait indefinitely)"
        ),
        nargs="?",
        const="-1",
        type=float,
    )

    snap_opts = parser.add_argument_group("Snapshot Options")
    snap_opts.add_argument(
        "--snapshots-enabled",
        help=(
            "enable the optional named snapshot/versioning feature for the "
            "standalone SQLite archive"
        ),
        action="store_true",
    )
    snap_opts.add_argument(
        "--snapshot-create",
        metavar="[n]ame",
        help=(
            "create a named snapshot of the current committed archive state "
            "and exit without starting the server"
        ),
        type=str,
    )
    snap_opts.add_argument(
        "--snapshot-release",
        metavar="[n]ame",
        help="release a named snapshot and exit without starting the server",
        type=str,
    )
    snap_opts.add_argument(
        "--snapshot-list",
        help="list the snapshots and exit without starting the server",
        action="store_true",
    )
    snap_opts.add_argument(
        "--snapshot-reclaim",
        help=(
            "reclaim disk space held by object versions no longer needed by "
            "the current archive, live snapshots or in-flight reads, then "
            "exit without starting the server"
        ),
        action="store_true",
    )

    return parser.parse_args(args)


def clean(db_path, instance_path, logger):
    """Remove all entries from the source database and delete the
    corresponding stored instances.

    Parameters
    ----------
    db_path : str
        The database path to use with create_engine().
    instance_path : str
        The instance storage path.
    logger : logging.Logger
        The application logger.

    Returns
    -------
    bool
        ``True`` if the storage directory and database were both cleaned
        successfully, ``False`` otherwise.
    """
    engine = create_engine(db_path)
    with engine.connect() as conn:  # noqa: F841
        Session = sessionmaker(bind=engine)
        session = Session()
        query_success = True
        try:
            fpaths = [ii.filename for ii in session.query(db.Instance).all()]
        except Exception as exc:
            logger.error("Exception raised while querying the database")
            logger.exception(exc)
            session.rollback()
            query_success = False
        finally:
            session.close()

        if not query_success:
            return False

        storage_cleaned = True
        for fpath in fpaths:
            # Legacy rows store paths relative to the database file, while
            # snapshot-enabled rows store absolute object paths.
            target = (
                fpath
                if os.path.isabs(fpath)
                else os.path.join(instance_path, fpath)
            )
            try:
                os.remove(target)
            except Exception as exc:
                logger.error(f"Unable to delete the instance at '{target}'")
                logger.exception(exc)
                storage_cleaned = False

        # When the snapshot feature has been used, the versioned object
        # store lives under <instance_path>/objects and its tables in the
        # same database file.
        objects_dir = os.path.join(instance_path, "objects")
        if os.path.isdir(objects_dir):
            try:
                for name in os.listdir(objects_dir):
                    try:
                        os.remove(os.path.join(objects_dir, name))
                    except OSError as exc:
                        logger.error(
                            f"Unable to delete object file '{name}'"
                        )
                        logger.exception(exc)
                        storage_cleaned = False
            except OSError as exc:
                logger.error("Unable to list the object storage directory")
                logger.exception(exc)
                storage_cleaned = False

        database_cleaned = False
        try:
            db.clear(session)
            database_cleaned = True
            logger.info("Database cleaned successfully")
        except Exception as exc:
            logger.error("Failed to clean the database")
            logger.exception(exc)
            session.rollback()
        finally:
            session.close()

        if database_cleaned:
            try:
                snapshot_mod.SnapBase.metadata.drop_all(engine)
            except Exception as exc:  # noqa: BLE001
                logger.error("Failed to drop snapshot tables")
                logger.exception(exc)
                database_cleaned = False

        return database_cleaned and storage_cleaned


def _build_router(config, args, instance_dir, db_path, logger):
    """Construct the :class:`MigrationRouter` for this run.

    Returns
    -------
    MigrationRouter
    """
    app = config["DEFAULT"]
    target_url = (args.target_database_url or app.get("target_database_url") or "").strip()
    target_dir_cfg = (
        args.target_instance_location
        or app.get("target_instance_location")
        or "instances_target"
    )
    target_dir = os.path.abspath(
        target_dir_cfg
        if os.path.isabs(target_dir_cfg)
        else os.path.join(os.path.dirname(instance_dir), target_dir_cfg)
    )
    state_cfg = (
        args.migration_state
        or app.get("migration_state_location")
        or "migration_state.json"
    )
    state_path = os.path.abspath(
        state_cfg
        if os.path.isabs(state_cfg)
        else os.path.join(os.path.dirname(instance_dir), state_cfg)
    )

    snapshots_enabled = app.getboolean("snapshots_enabled", fallback=False)
    if snapshots_enabled and target_url:
        raise ValueError(
            "Named snapshots require the standalone SQLite archive; disable "
            "the target database URL to use snapshots"
        )

    source = catalog.LegacyBackend("source", db_path, instance_dir)
    source.create_schema()

    if not target_url:
        # Original, single-catalog deployment.
        snapshot_store = None
        if snapshots_enabled:
            # Server startup: run one-time recovery of stale leases/files.
            snapshot_store = _build_snapshot_store(
                db_path, instance_dir, recovery=True
            )
        return MigrationRouter(
            source=source,
            target=None,
            state_path=state_path,
            snapshots=snapshot_store,
        )

    target = catalog.NormalizedBackend("target", target_url, target_dir)
    target.create_schema()

    router = MigrationRouter(
        source=source, target=target, state_path=state_path
    )
    state = router.read_state()
    if state and state.get("phase") == SOLE_TARGET:
        # A previous run completed the migration. Keep serving the target
        # exclusively; the source catalog/volume may already be gone, so it
        # is not required for correct operation.
        logger.info("Completed migration state found; serving target catalog only")
        router = MigrationRouter(
            source=None, target=target, state_path=state_path
        )
        router._set_phase(SOLE_TARGET)
    elif args.migrate or (state and state.get("phase") == "migrating"):
        logger.info("Starting online migration to target catalog")
        router.start_migration()
    else:
        # Target configured but no migration requested: run the dual-catalog
        # routing without starting the bulk copy worker (e.g. for checks).
        logger.info(
            "Target catalog configured; use --migrate to begin the bulk copy"
        )

    return router


def _build_snapshot_store(db_path, instance_dir, recovery=False):
    """Construct and initialise the snapshot-enabled versioned archive.

    `recovery=True` is used when the archive server starts and performs
    one-time cleanup of stale leases and partial files. Administration
    subcommands use the default ``False`` so they never disturb leases or
    object files while the server may be running.
    """
    store = snapshot_mod.SnapshotStore(db_path, instance_dir)
    store.initialize(recovery=recovery)
    return store


def _run_snapshot_admin(args, db_path, instance_dir, logger):
    """Execute a snapshot management CLI command and return an exit code."""
    if args.target_database_url:
        logger.error("Snapshots are only supported on the standalone SQLite archive")
        return 2

    store = _build_snapshot_store(db_path, instance_dir)
    try:
        if args.snapshot_create:
            try:
                result = store.create_snapshot(args.snapshot_create)
            except snapshot_mod.SnapshotExists as exc:
                logger.error(str(exc))
                return 1
            print(json.dumps(result, indent=2, sort_keys=True))
            return 0

        if args.snapshot_release:
            try:
                result = store.release_snapshot(args.snapshot_release)
            except snapshot_mod.SnapshotUnavailable as exc:
                logger.error(str(exc))
                return 1
            print(json.dumps(result, indent=2, sort_keys=True))
            return 0

        if args.snapshot_list:
            print(json.dumps(store.list_snapshots(), indent=2, sort_keys=True))
            return 0

        if args.snapshot_reclaim:
            result = store.reclaim()
            print(json.dumps(result, indent=2, sort_keys=True))
            return 0
    finally:
        store.shutdown()

    return None


def main(args=None):
    """Run the application."""
    args = _setup_argparser(args)

    if args.version:
        print(f"qrscp.py v{__version__}")
        sys.exit()

    APP_LOGGER = setup_logging(args, "qrscp")
    APP_LOGGER.debug(f"qrscp.py v{__version__}")
    APP_LOGGER.debug("")

    APP_LOGGER.debug("Using configuration from:")
    APP_LOGGER.debug(f"  {args.config}")
    APP_LOGGER.debug("")
    config = ConfigParser()
    config.read(args.config)

    if args.ae_title:
        config["DEFAULT"]["ae_title"] = args.ae_title
    if args.port:
        config["DEFAULT"]["port"] = args.port
    if args.max_pdu:
        config["DEFAULT"]["max_pdu"] = args.max_pdu
    if args.acse_timeout:
        config["DEFAULT"]["acse_timeout"] = args.acse_timeout
    if args.dimse_timeout:
        config["DEFAULT"]["dimse_timeout"] = args.dimse_timeout
    if args.network_timeout:
        config["DEFAULT"]["network_timeout"] = args.network_timeout
    if args.bind_address:
        config["DEFAULT"]["bind_address"] = args.bind_address
    if args.database_location:
        config["DEFAULT"]["database_location"] = args.database_location
    if args.instance_location:
        config["DEFAULT"]["instance_location"] = args.instance_location
    if args.target_database_url:
        config["DEFAULT"]["target_database_url"] = args.target_database_url
    if args.target_instance_location:
        config["DEFAULT"]["target_instance_location"] = args.target_instance_location
    if args.migration_state:
        config["DEFAULT"]["migration_state_location"] = args.migration_state
    if args.snapshots_enabled:
        config["DEFAULT"]["snapshots_enabled"] = "True"

    # Log configuration settings
    _log_config(config, APP_LOGGER)
    app_config = config["DEFAULT"]

    dests = {}
    for ae_title in config.sections():
        dest = config[ae_title]
        # Convert to bytes and validate the AE title
        ae_title = set_ae(ae_title, "ae_title", False, False)
        dests[ae_title] = (dest["address"], dest.getint("port"))

    # Use default or specified configuration file
    current_dir = os.path.abspath(os.path.dirname(__file__))
    instance_dir = os.path.abspath(
        app_config["instance_location"]
        if os.path.isabs(app_config["instance_location"])
        else os.path.join(current_dir, app_config["instance_location"])
    )
    db_location = app_config["database_location"]
    if "://" not in db_location:
        db_location = os.path.join(current_dir, db_location)
        db_path = f"sqlite:///{db_location}"
    else:
        db_path = db_location
    db.create(db_path)

    # Standalone snapshot administration: operate on the archive and exit.
    admin_requested = any(
        (
            args.snapshot_create,
            args.snapshot_release,
            args.snapshot_list,
            args.snapshot_reclaim,
        )
    )
    if admin_requested:
        os.makedirs(instance_dir, exist_ok=True)
        return _run_snapshot_admin(args, db_path, instance_dir, APP_LOGGER)

    # Standalone status check: do not start the server.
    if args.migration_status:
        state_path = args.migration_state or os.path.join(
            os.path.dirname(instance_dir),
            app_config.get("migration_state_location", "migration_state.json"),
        )
        if os.path.exists(state_path):
            with open(state_path, "r", encoding="utf-8") as f:
                print(json.dumps(json.load(f), indent=2, sort_keys=True))
        else:
            print("No migration state file found; no migration has run.")
        sys.exit()

    # Clean up the database and storage directory
    if args.clean:
        response = input(
            "This will delete all instances from both the storage directory "
            "and the database. Are you sure you wish to continue? [yes/no]: "
        )
        if response != "yes":
            sys.exit()

        if clean(db_path, instance_dir, APP_LOGGER):
            sys.exit()
        else:
            sys.exit(1)

    # Try to create the instance storage directory
    os.makedirs(instance_dir, exist_ok=True)

    router = _build_router(config, args, instance_dir, db_path, APP_LOGGER)

    if args.migration_wait is not None:
        timeout = None if args.migration_wait < 0 else args.migration_wait
        try:
            switched = router.wait_until_switched(timeout=timeout)
        except Exception as exc:  # noqa: BLE001
            APP_LOGGER.error("Migration failed: %s", exc)
            sys.exit(1)
        if not switched:
            APP_LOGGER.warning(
                "Migration wait timed out after %s seconds; continuing to serve",
                timeout,
            )

    ae = AE(app_config["ae_title"])
    ae.maximum_pdu_size = app_config.getint("max_pdu")
    ae.acse_timeout = app_config.getfloat("acse_timeout")
    ae.dimse_timeout = app_config.getfloat("dimse_timeout")
    ae.network_timeout = app_config.getfloat("network_timeout")

    ## Add supported presentation contexts
    # Verification SCP
    ae.add_supported_context(Verification, ALL_TRANSFER_SYNTAXES)

    # Storage SCP - support all transfer syntaxes
    for cx in AllStoragePresentationContexts:
        ae.add_supported_context(
            cx.abstract_syntax, ALL_TRANSFER_SYNTAXES, scp_role=True, scu_role=False
        )

    # Query/Retrieve SCP
    ae.add_supported_context(PatientRootQueryRetrieveInformationModelFind)
    ae.add_supported_context(PatientRootQueryRetrieveInformationModelMove)
    ae.add_supported_context(PatientRootQueryRetrieveInformationModelGet)
    ae.add_supported_context(StudyRootQueryRetrieveInformationModelFind)
    ae.add_supported_context(StudyRootQueryRetrieveInformationModelMove)
    ae.add_supported_context(StudyRootQueryRetrieveInformationModelGet)

    # Unified Procedure Step SCP
    for cx in UnifiedProcedurePresentationContexts:
        ae.add_supported_context(
            cx.abstract_syntax, ALL_TRANSFER_SYNTAXES, scp_role=True, scu_role=False
        )

    # Modality Worklist SCP
    ae.add_supported_context(ModalityWorklistInformationFind)

    # Set our handler bindings
    handlers = [
        (evt.EVT_C_ECHO, handle_echo, [args, APP_LOGGER]),
        (evt.EVT_C_FIND, handle_find, [router, args, APP_LOGGER]),
        (evt.EVT_C_GET, handle_get, [router, args, APP_LOGGER]),
        (evt.EVT_C_MOVE, handle_move, [dests, router, args, APP_LOGGER]),
        (evt.EVT_C_STORE, handle_store, [router, args, APP_LOGGER]),
    ]

    APP_LOGGER.info(
        "qrscp listening on %s:%s (routing phase: %s)",
        app_config["bind_address"] or "all interfaces",
        app_config.getint("port"),
        router.phase,
    )

    try:
        # Listen for incoming association requests
        ae.start_server(
            (app_config["bind_address"], app_config.getint("port")),
            evt_handlers=handlers,
        )
    finally:
        router.shutdown()


if __name__ == "__main__":
    _rc = main()
    # Administration subcommands return an exit code; the long-running
    # server returns None.
    if _rc is not None:
        sys.exit(_rc)
