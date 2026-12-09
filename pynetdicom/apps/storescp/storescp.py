#!/usr/bin/env python
"""A Storage SCP application.

Used for receiving DICOM SOP Instances transferred from an SCU.
"""

import argparse
import signal
import sys
import threading

from pydicom.uid import (
    ExplicitVRBigEndian,
    ExplicitVRLittleEndian,
    ImplicitVRLittleEndian,
)

from pynetdicom import (
    AE,
    AllStoragePresentationContexts,
    VerificationPresentationContexts,
    evt,
)
from pynetdicom._globals import ALL_TRANSFER_SYNTAXES, DEFAULT_MAX_LENGTH
from pynetdicom.apps.common import handle_store, setup_logging
from pynetdicom.apps.storescp.tlsreload import (
    TLSConfigError,
    TLSConfigManager,
    handle_assoc_requested,
    make_store_handler,
)

__version__ = "0.6.0"


def _setup_argparser(args=None):
    """Setup the command line arguments"""
    # Description
    parser = argparse.ArgumentParser(
        prog="storescp",
        description=(
            "The storescp application implements a Service Class "
            "Provider (SCP) for the Storage and Verification SOP Classes. It "
            "listens for a DICOM C-STORE message from a Service Class User "
            "(SCU) and stores the resulting DICOM dataset."
        ),
        usage="storescp [options] port",
    )

    # Parameters
    req_opts = parser.add_argument_group("Parameters")
    req_opts.add_argument("port", help="TCP/IP port number to listen on", type=int)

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

    # Network Options
    net_opts = parser.add_argument_group("Network Options")
    net_opts.add_argument(
        "-aet",
        "--ae-title",
        metavar="[a]etitle",
        help="set my AE title (default: STORESCP)",
        type=str,
        default="STORESCP",
    )
    net_opts.add_argument(
        "-ta",
        "--acse-timeout",
        metavar="[s]econds",
        help="timeout for ACSE messages (default: 30 s)",
        type=float,
        default=30,
    )
    net_opts.add_argument(
        "-td",
        "--dimse-timeout",
        metavar="[s]econds",
        help="timeout for DIMSE messages (default: 30 s)",
        type=float,
        default=30,
    )
    net_opts.add_argument(
        "-tn",
        "--network-timeout",
        metavar="[s]econds",
        help="timeout for the network (default: 30 s)",
        type=float,
        default=30,
    )
    net_opts.add_argument(
        "-pdu",
        "--max-pdu",
        metavar="[n]umber of bytes",
        help=(
            f"set max receive pdu to n bytes (0 for unlimited, "
            f"default: {DEFAULT_MAX_LENGTH})"
        ),
        type=int,
        default=DEFAULT_MAX_LENGTH,
    )
    net_opts.add_argument(
        "-ba",
        "--bind-address",
        metavar="[a]ddress",
        help=(
            "The address of the network interface to "
            "listen on. If unset, listen on all interfaces."
        ),
        default="",
    )

    # Transfer Syntaxes
    ts_opts = parser.add_argument_group("Preferred Transfer Syntaxes")
    ts = ts_opts.add_mutually_exclusive_group()
    ts.add_argument(
        "-x=",
        "--prefer-uncompr",
        help="prefer explicit VR local byte order",
        action="store_true",
    )
    ts.add_argument(
        "-xe",
        "--prefer-little",
        help="prefer explicit VR little endian TS",
        action="store_true",
    )
    ts.add_argument(
        "-xb",
        "--prefer-big",
        help="prefer explicit VR big endian TS",
        action="store_true",
    )
    ts.add_argument(
        "-xi",
        "--implicit",
        help="accept implicit VR little endian TS only",
        action="store_true",
    )

    # Output Options
    out_opts = parser.add_argument_group("Output Options")
    out_opts.add_argument(
        "-od",
        "--output-directory",
        metavar="[d]irectory",
        help="write received objects to directory d",
        type=str,
    )
    out_opts.add_argument(
        "--ignore", help="receive data but don't store it", action="store_true"
    )

    # Miscellaneous Options
    misc_opts = parser.add_argument_group("Miscellaneous Options")
    misc_opts.add_argument(
        "--no-echo", help="don't act as a verification SCP", action="store_true"
    )

    # TLS Options
    tls_opts = parser.add_argument_group("TLS Options")
    tls_opts.add_argument(
        "--tls-cert",
        metavar="[f]ile",
        help=(
            "use mutual TLS with the PEM encoded server certificate in "
            "file f; requires --tls-key and --device-certs"
        ),
        type=str,
    )
    tls_opts.add_argument(
        "--tls-key",
        metavar="[f]ile",
        help="PEM encoded private key matching the --tls-cert certificate",
        type=str,
    )
    tls_opts.add_argument(
        "--device-certs",
        metavar="[f]ile",
        help=(
            "PEM encoded bundle of the permitted device certificates; "
            "devices are identified by their TLS client certificate. "
            "Send SIGHUP to reload --tls-cert, --tls-key and "
            "--device-certs while running"
        ),
        type=str,
    )

    args = parser.parse_args(args)

    tls_paths = [args.tls_cert, args.tls_key, args.device_certs]
    if any(tls_paths) and not all(tls_paths):
        parser.error("--tls-cert, --tls-key and --device-certs must be used together")

    return args


def main(args=None):
    """Run the application."""
    args = _setup_argparser(args)

    if args.version:
        print(f"storescp.py v{__version__}")
        sys.exit()

    APP_LOGGER = setup_logging(args, "storescp")
    APP_LOGGER.debug(f"storescp.py v{__version__}")
    APP_LOGGER.debug("")

    # Set Transfer Syntax options
    transfer_syntax = ALL_TRANSFER_SYNTAXES[:]

    if args.prefer_uncompr:
        transfer_syntax.remove(ImplicitVRLittleEndian)
        transfer_syntax.append(ImplicitVRLittleEndian)
    elif args.prefer_little:
        transfer_syntax.remove(ExplicitVRLittleEndian)
        transfer_syntax.insert(0, ExplicitVRLittleEndian)
    elif args.prefer_big:
        transfer_syntax.remove(ExplicitVRBigEndian)
        transfer_syntax.insert(0, ExplicitVRBigEndian)
    elif args.implicit:
        transfer_syntax = [ImplicitVRLittleEndian]

    # Set up mutual TLS (if requested): devices are admitted by their TLS
    #   client certificate, not by their Calling AE Title
    tls_manager = None
    if all([args.tls_cert, args.tls_key, args.device_certs]):
        try:
            tls_manager = TLSConfigManager.from_files(
                args.tls_cert, args.tls_key, args.device_certs
            )
        except TLSConfigError as exc:
            APP_LOGGER.error(f"Invalid TLS configuration: {exc}")
            sys.exit(1)

        APP_LOGGER.info(
            "Mutual TLS enabled: "
            f"{len(tls_manager.allowlist)} permitted device certificate(s)"
        )

    if tls_manager is not None:
        # Gate association requests and every C-STORE on the *current*
        #   permitted device list
        handlers = [
            (evt.EVT_REQUESTED, handle_assoc_requested, [tls_manager, APP_LOGGER]),
            (
                evt.EVT_C_STORE,
                make_store_handler(
                    tls_manager,
                    lambda event: handle_store(event, args, APP_LOGGER),
                    APP_LOGGER,
                ),
            ),
        ]
    else:
        handlers = [(evt.EVT_C_STORE, handle_store, [args, APP_LOGGER])]

    # Create application entity
    ae = AE(ae_title=args.ae_title)

    # Add presentation contexts with specified transfer syntaxes
    for context in AllStoragePresentationContexts:
        ae.add_supported_context(context.abstract_syntax, transfer_syntax)

    if not args.no_echo:
        for context in VerificationPresentationContexts:
            ae.add_supported_context(context.abstract_syntax, transfer_syntax)

    ae.maximum_pdu_size = args.max_pdu

    # Set timeouts
    ae.network_timeout = args.network_timeout
    ae.acse_timeout = args.acse_timeout
    ae.dimse_timeout = args.dimse_timeout

    if tls_manager is None:
        ae.start_server((args.bind_address, args.port), evt_handlers=handlers)
        return

    # With TLS the server must be reachable for runtime configuration
    #   updates, so run it non-blocking and keep the main thread free for
    #   signal handling
    server = ae.start_server(
        (args.bind_address, args.port),
        block=False,
        ssl_context=tls_manager.ssl_context,
        evt_handlers=handlers,
    )
    tls_manager.register_server(server)

    # The signal handler only records the request; the actual reload runs
    #   in the normal flow of the main thread
    reload_requested = threading.Event()
    if hasattr(signal, "SIGHUP"):

        def _request_reload(signum, frame):
            reload_requested.set()

        signal.signal(signal.SIGHUP, _request_reload)

    def _reload_tls_configuration():
        try:
            material = tls_manager.update(
                args.tls_cert, args.tls_key, args.device_certs
            )
        except TLSConfigError as exc:
            APP_LOGGER.error(f"TLS configuration update rejected: {exc}")
            APP_LOGGER.error(
                "The previous server certificate and device permissions "
                "remain in effect"
            )
        else:
            APP_LOGGER.info(
                "TLS configuration updated: server certificate "
                f"{material.server_certificate[:16]}..., "
                f"{len(material.allowlist)} permitted device "
                "certificate(s)"
            )

    try:
        while True:
            reload_requested.wait(3600)
            if reload_requested.is_set():
                reload_requested.clear()
                _reload_tls_configuration()
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()


if __name__ == "__main__":
    main()
