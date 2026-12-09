"""Event handlers for qrscp.py

The handlers are storage-backend agnostic: all routing decisions are made
by the supplied :class:`~pynetdicom.apps.qrscp.router.MigrationRouter`,
which may front the original SQLite catalog, the new PostgreSQL-capable
catalog, or both during an online migration.
"""

import os

from pydicom import dcmread

from pynetdicom.apps.qrscp.catalog import InvalidIdentifier
from pynetdicom.apps.qrscp.router import SOLE_SOURCE, MIGRATING, SOLE_TARGET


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

    try:
        matches = router.find(model, event.identifier)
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

    try:
        matches = router.find(model, event.identifier)
    except InvalidIdentifier as exc:
        logger.error("Invalid C-GET Identifier received")
        logger.error(str(exc))
        yield 0xA900, None
        return
    except Exception as exc:  # noqa: BLE001
        logger.error("Exception occurred while querying the catalogs")
        logger.exception(exc)
        yield 0xC420, None
        return

    # Yield number of sub-operations
    yield len(matches)

    # Yield results - each match references the immutable object file that
    # corresponded to its catalog record at query time, so every sub-operation
    # returns the complete object matching that record.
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
