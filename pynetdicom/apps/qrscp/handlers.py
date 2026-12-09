"""Event handlers for qrscp.py

The handlers are storage-backend agnostic: all routing decisions are made
by the supplied :class:`~pynetdicom.apps.qrscp.router.MigrationRouter`,
which may front the original SQLite catalog, the new PostgreSQL-capable
catalog, or both during an online migration. When the optional named
snapshot feature is enabled on a standalone SQLite archive, snapshot-aware
versioned reads and writes go through the router's SnapshotStore.
"""

import os

from pydicom import dcmread

from pynetdicom.apps.qrscp.catalog import InvalidIdentifier
from pynetdicom.apps.qrscp.router import SOLE_SOURCE, MIGRATING
from pynetdicom.apps.qrscp.snapshots import (
    SnapshotUnavailable,
    extract_snapshot_name,
)


def handle_echo(event, cli_config, logger):
    """Handler for evt.EVT_C_ECHO.

    Parameters
    ----------
    event : events.Event
        The corresponding event.
    cli_config : dict
        A :class:`dict` containing configuration settings passed via CLI.
    logger : logging.Logger
        The application's logger.

    Returns
    -------
    int
        The status of the C-ECHO operation, always ``0x0000`` (Success).
    """
    requestor = event.assoc.requestor
    timestamp = event.timestamp.strftime("%Y-%m-%d %H:%M:%S")
    addr, port = requestor.address, requestor.port
    logger.info(f"Received C-ECHO request from {addr}:{port} at {timestamp}")

    return 0x0000


def handle_find(event, router, cli_config, logger):
    """Handler for evt.EVT_C_FIND.

    Parameters
    ----------
    event : pynetdicom.events.Event
        The C-FIND request :class:`~pynetdicom.events.Event`.
    router : pynetdicom.apps.qrscp.router.MigrationRouter
        The catalog router.
    cli_config : dict
        A :class:`dict` containing configuration settings passed via CLI.
    logger : logging.Logger
        The application's logger.

    Yields
    ------
    int or pydicom.dataset.Dataset, pydicom.dataset.Dataset or None
        The C-FIND response's *Status* and if the *Status* is pending then
        the dataset to be sent, otherwise ``None``.
    """
    requestor = event.assoc.requestor
    timestamp = event.timestamp.strftime("%Y-%m-%d %H:%M:%S")
    addr, port = requestor.address, requestor.port
    logger.info(f"Received C-FIND request from {addr}:{port} at {timestamp}")

    model = event.request.AffectedSOPClassUID

    if model.keyword in (
        "UnifiedProcedureStepPull",
        "ModalityWorklistInformationModelFind",
    ):
        yield 0x0000, None
        return

    snapshot_name = extract_snapshot_name(event.identifier)
    try:
        matches = router.find(
            model, event.identifier, snapshot_name=snapshot_name
        )
    except SnapshotUnavailable as exc:
        logger.error("C-FIND references an unavailable snapshot")
        logger.error(str(exc))
        yield 0xA900, None
        return
    except InvalidIdentifier as exc:
        logger.error("Invalid C-FIND Identifier received")
        logger.error(str(exc))
        yield 0xA900, None
        return
    except Exception as exc:  # noqa: BLE001
        logger.error("Exception occurred while querying the catalogs")
        logger.exception(exc)
        yield 0xC320, None
        return

    # Yield results
    for match in matches:
        if event.is_cancelled:
            yield 0xFE00, None
            return

        try:
            response = match.as_identifier(event.identifier, model)
            response.RetrieveAETitle = event.assoc.ae.ae_title
        except Exception as exc:  # noqa: BLE001
            logger.error("Error creating response Identifier")
            logger.exception(exc)
            yield 0xC322, None
            return

        yield 0xFF00, response


def handle_get(event, router, cli_config, logger):
    """Handler for evt.EVT_C_GET.

    Parameters
    ----------
    event : pynetdicom.events.Event
        The C-GET request :class:`~pynetdicom.events.Event`.
    router : pynetdicom.apps.qrscp.router.MigrationRouter
        The catalog router.
    cli_config : dict
        A :class:`dict` containing configuration settings passed via CLI.
    logger : logging.Logger
        The application's logger.

    Yields
    ------
    int
        The number of sub-operations required to complete the request.
    int or pydicom.dataset.Dataset, pydicom.dataset.Dataset or None
        The C-GET response's *Status* and if the *Status* is pending then
        the dataset to be sent, otherwise ``None``.
    """
    requestor = event.assoc.requestor
    timestamp = event.timestamp.strftime("%Y-%m-%d %H:%M:%S")
    addr, port = requestor.address, requestor.port
    logger.info(f"Received C-GET request from {addr}:{port} at {timestamp}")

    model = event.request.AffectedSOPClassUID

    snapshot_name = extract_snapshot_name(event.identifier)
    store = getattr(router, "snapshots", None)
    read_id = None
    # A C-GET handler's first yield is interpreted by pynetdicom as the
    # sub-operation count (an int); it cannot carry a failure status. When a
    # request cannot be resolved we therefore yield a zero count, which the
    # service class answers with a successful, zero-sub-operation response
    # (the same observable behaviour as an empty match set).
    zero_match = False
    try:
        if store is not None:
            # Open the read lease before yielding anything: every backing
            # object file is pinned until this generator finishes, so
            # releasing the snapshot (or reclaiming space) concurrently
            # cannot break an in-flight C-GET.
            try:
                read_id, matches = store.open_read(
                    model, event.identifier, snapshot_name=snapshot_name
                )
            except SnapshotUnavailable as exc:
                logger.error("C-GET references an unavailable snapshot")
                logger.error(str(exc))
                zero_match = True
                matches = []
            except InvalidIdentifier as exc:
                logger.error("Invalid C-GET Identifier received")
                logger.error(str(exc))
                zero_match = True
                matches = []
            except Exception as exc:  # noqa: BLE001
                logger.error("Exception occurred while opening the read lease")
                logger.exception(exc)
                zero_match = True
                matches = []
        else:
            try:
                matches = router.find(
                    model, event.identifier, snapshot_name=snapshot_name
                )
            except SnapshotUnavailable as exc:
                logger.error("C-GET references an unavailable snapshot")
                logger.error(str(exc))
                zero_match = True
                matches = []
            except InvalidIdentifier as exc:
                logger.error("Invalid C-GET Identifier received")
                logger.error(str(exc))
                zero_match = True
                matches = []
            except Exception as exc:  # noqa: BLE001
                logger.error("Exception occurred while querying the catalogs")
                logger.exception(exc)
                zero_match = True
                matches = []

        if zero_match:
            yield 0
            return

        # Yield number of sub-operations
        yield len(matches)

        # Yield results - each match references the immutable object file
        # that corresponded to its catalog record at query time, so every
        # sub-operation returns the complete object matching that record.
        for match in matches:
            if event.is_cancelled:
                yield 0xFE00, None
                return

            try:
                ds = dcmread(match.filename)
            except Exception as exc:  # noqa: BLE001
                logger.error(f"Error reading file: {match.filename}")
                logger.exception(exc)
                yield 0xC421, None
                continue

            yield 0xFF00, ds
    finally:
        # Runs on normal exhaustion, cancellation and generator close
        # (e.g. the peer aborts mid-transfer). A killed process leaves the
        # lease row behind, but startup recovery discards stale leases.
        if store is not None and read_id is not None:
            try:
                store.close_read(read_id)
            except Exception:  # noqa: BLE001
                logger.exception("Failed closing C-GET read lease")


def handle_move(event, destinations, router, cli_config, logger):
    """Handler for evt.EVT_C_MOVE.

    Parameters
    ----------
    event : pynetdicom.events.Event
        The C-MOVE request :class:`~pynetdicom.events.Event`.
    destinations : dict
        A :class:`dict` containing know move destinations as
        ``{b'AE_TITLE: (addr, port)}``
    router : pynetdicom.apps.qrscp.router.MigrationRouter
        The catalog router.
    cli_config : dict
        A :class:`dict` containing configuration settings passed via CLI.
    logger : logging.Logger
        The application's logger.

    Yields
    ------
    (str, int) or (None, None)
        The (IP address, port) of the *Move Destination* (if known).
    int
        The number of sub-operations required to complete the request.
    int or pydicom.dataset.Dataset, pydicom.dataset.Dataset or None
        The C-MOVE response's *Status* and if the *Status* is pending then
        the dataset to be sent, otherwise ``None``.
    """
    requestor = event.assoc.requestor
    timestamp = event.timestamp.strftime("%Y-%m-%d %H:%M:%S")
    addr, port = requestor.address, requestor.port
    logger.info(
        f"Received C-MOVE request from {addr}:{port} at {timestamp} "
        f"with move destination {event.move_destination}"
    )

    # Unknown `Move Destination`
    try:
        addr, port = destinations[event.move_destination]
    except KeyError:
        logger.info("No matching move destination in the configuration")
        yield None, None
        return

    model = event.request.AffectedSOPClassUID
    try:
        matches = router.find(model, event.identifier)
    except InvalidIdentifier as exc:
        logger.error("Invalid C-MOVE Identifier received")
        logger.error(str(exc))
        yield 0xA900, None
        return
    except Exception as exc:  # noqa: BLE001
        logger.error("Exception occurred while querying the catalogs")
        logger.exception(exc)
        yield 0xC520, None
        return

    # Yield `Move Destination` IP and port, plus required contexts
    contexts = list({row.context for row in matches})
    yield addr, port, {"contexts": contexts[:128]}

    # Yield number of sub-operations
    yield len(matches)

    # Yield results
    for match in matches:
        if event.is_cancelled:
            yield 0xFE00, None
            return

        try:
            ds = dcmread(match.filename)
        except Exception as exc:  # noqa: BLE001
            logger.error(f"Error reading file: {match.filename}")
            logger.exception(exc)
            yield 0xC521, None
            continue

        yield 0xFF00, ds


def handle_store(event, router, cli_config, logger):
    """Handler for evt.EVT_C_STORE.

    Parameters
    ----------
    event : pynetdicom.events.Event
        The C-STORE request :class:`~pynetdicom.events.Event`.
    router : pynetdicom.apps.qrscp.router.MigrationRouter
        The catalog router.
    cli_config : dict
        A :class:`dict` containing configuration settings passed via CLI.
    logger : logging.Logger
        The application's logger.

    Returns
    -------
    int
        The C-STORE response's *Status*.
    """
    requestor = event.assoc.requestor
    timestamp = event.timestamp.strftime("%Y-%m-%d %H:%M:%S")
    addr, port = requestor.address, requestor.port
    logger.info(f"Received C-STORE request from {addr}:{port} at {timestamp}")

    try:
        ds = event.dataset
        # Remove any Group 0x0002 elements that may have been included
        ds = ds[0x00030000:]
        sop_instance = str(ds.SOPInstanceUID)
    except Exception as exc:  # noqa: BLE001
        logger.error("Unable to decode the dataset")
        logger.exception(exc)
        # Unable to decode dataset
        return 0xC210

    # Add the file meta information elements
    ds.file_meta = event.file_meta

    logger.info(f"SOP Instance UID '{sop_instance}'")
    phase = router.phase

    if phase == SOLE_SOURCE:
        if router.snapshots is not None:
            # Versioned, snapshot-enabled archive: the object file is made
            # durable first and the new version commits in one database
            # transaction, so a success response always means a retrievable
            # committed version.
            try:
                router.snapshots.store(ds)
            except Exception as exc:  # noqa: BLE001
                logger.error("Failed persisting versioned instance")
                logger.exception(exc)
                # Failed - Out of Resources
                return 0xA700
            logger.info("Instance committed as a new archived version")
            return 0x0000

        # Preserve the original legacy behaviour: the object is written to
        # the storage directory first and a catalog failure does not change
        # the successful C-STORE response.
        storage_dir = router.source.storage_dir
        fpath = os.path.join(storage_dir, sop_instance)
        if os.path.exists(fpath):
            logger.warning(
                "Instance already exists in storage directory, overwriting"
            )
        try:
            ds.save_as(fpath, write_like_original=False)
        except Exception as exc:  # noqa: BLE001
            logger.error("Failed writing instance to storage directory")
            logger.exception(exc)
            # Failed - Out of Resources
            return 0xA700

        logger.info("Instance written to storage directory")
        try:
            router.store_legacy_metadata(ds, fpath)
        except Exception as exc:  # noqa: BLE001
            logger.error("Unable to add instance to the database")
            logger.exception(exc)
        return 0x0000

    if phase == MIGRATING:
        try:
            router.store_migrating(ds)
        except Exception as exc:  # noqa: BLE001
            logger.error("Failed to persist instance during migration")
            logger.exception(exc)
            # Failed - Out of Resources: the object was not confirmed
            return 0xA700

        logger.info("Instance confirmed on target and mirrored to source")
        return 0x0000

    # SOLE_TARGET
    try:
        router.store_target(ds)
    except Exception as exc:  # noqa: BLE001
        logger.error("Failed writing instance to target storage")
        logger.exception(exc)
        return 0xA700

    logger.info("Instance written to target storage and catalog")
    return 0x0000
