"""Command line entry point for the C-STORE forwarding gateway.

Example
-------
Forward Explicit VR Big Endian Secondary Capture images received on port
11112 to an Explicit VR Little Endian archive on port 11113::

    python -m pynetdicom.apps.forwardscp \
        --listen-host 0.0.0.0 --listen-port 11112 --ae-title FWD_SCP \
        --target-host 127.0.0.1 --target-port 11113 --target-ae ARCHIVE \
        -v

The same configuration may be supplied with the common aliases::

    forwardscp 11112 --target 127.0.0.1:11113 --target-ae ARCHIVE

or positionally::

    forwardscp 11112 127.0.0.1 11113
"""

from __future__ import annotations

import argparse
import logging
import os
import signal
import sys
from typing import Sequence

from pynetdicom.apps.forwardscp.forwarder import (
    ForwardingGateway,
    GatewayConfig,
    TargetConfig,
)

__version__ = "1.0.0"

LOG_FORMAT = "%(asctime)s %(levelname)-7s %(name)s: %(message)s"


def _setup_logging(log_type: str | None, log_level: str | None) -> None:
    level = logging.INFO
    if log_level:
        level = getattr(logging, log_level.upper(), logging.INFO)
    elif log_type == "d":
        level = logging.DEBUG
    elif log_type == "v":
        level = logging.INFO
    elif log_type == "q":
        level = logging.ERROR

    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter(LOG_FORMAT))

    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(level)

    # Keep chatty pynetdicom internals at WARNING unless debug was requested.
    pynet_logger = logging.getLogger("pynetdicom")
    pynet_logger.setLevel(logging.DEBUG if level <= logging.DEBUG else logging.WARNING)

    # Our gateway logs stay visible at INFO even when pynetdicom is quiet.
    logging.getLogger("pynetdicom.apps.forwardscp").setLevel(
        logging.DEBUG if level <= logging.DEBUG else logging.INFO
    )


def build_argparser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="forwardscp",
        description=(
            "Optional C-STORE forwarding mode: accept Explicit VR Big Endian "
            "Secondary Capture images from legacy acquisition devices, "
            "verify and stream-convert each complete object to Explicit VR "
            "Little Endian, and forward it to the configured target archive. "
            "The acquisition device is answered success only after the "
            "archive confirms."
        ),
        usage="forwardscp [options] [listen_port] [target_host] [target_port]",
        allow_abbrev=False,
    )

    parser.add_argument(
        "listen_port_pos",
        nargs="?",
        type=int,
        metavar="listen_port",
        help="TCP port to listen on for acquisition devices "
             "(alternative to --listen-port/--port).",
    )
    parser.add_argument(
        "target_host_pos",
        nargs="?",
        metavar="target_host",
        help="Target archive host/IP (positional alternative to --target-host).",
    )
    parser.add_argument(
        "target_port_pos",
        nargs="?",
        type=int,
        metavar="target_port",
        help="Target archive TCP port (positional alternative to --target-port).",
    )

    net = parser.add_argument_group("Ingress (acquisition device side)")
    net.add_argument(
        "--listen-host", "--bind", "--bind-address", "--host",
        dest="listen_host",
        default=os.environ.get("FWD_LISTEN_HOST", "0.0.0.0"),
        help="interface address to bind the ingress listener to "
             "(default: 0.0.0.0).",
    )
    net.add_argument(
        "--listen-port", "-p", "--port",
        dest="listen_port",
        type=int,
        default=None,
        help="TCP port to listen on for acquisition devices.",
    )
    net.add_argument(
        "--ae-title", "-aet", "--scp-ae", "--called-ae-title",
        dest="ae_title",
        default=os.environ.get("FWD_AE_TITLE", "FWD_SCP"),
        help="our ingress AE Title advertised to acquisition devices "
             "(default: FWD_SCP).",
    )
    net.add_argument(
        "--max-pdu",
        type=int,
        default=16382,
        help="maximum receive PDU length in bytes (default: 16382).",
    )
    net.add_argument(
        "--acse-timeout", type=float, default=30.0,
        help="ACSE timeout seconds (default: 30).",
    )
    net.add_argument(
        "--dimse-timeout", type=float, default=120.0,
        help="DIMSE timeout seconds for the ingress (default: 120).",
    )
    net.add_argument(
        "--network-timeout", type=float, default=30.0,
        help="network timeout seconds (default: 30).",
    )
    net.add_argument(
        "--temp-dir",
        default=os.environ.get("FWD_TEMP_DIR"),
        help="directory for streaming conversion temp files "
             "(default: system temp).",
    )

    target = parser.add_argument_group("Target archive (forwarding side)")
    target.add_argument(
        "--target-host", "--target", "--archive-host", "--dest-host",
        "--upstream-host",
        dest="target_host",
        default=os.environ.get("FWD_TARGET_HOST"),
        help="target archive host/IP address (or host:port with --target).",
    )
    target.add_argument(
        "--target-port", "--archive-port", "--dest-port", "--upstream-port",
        dest="target_port",
        type=int,
        default=None,
        help="target archive TCP port.",
    )
    target.add_argument(
        "--target-ae", "--archive-ae", "--called-ae",
        dest="target_ae",
        default=os.environ.get("FWD_TARGET_AE", "ARCHIVE"),
        help="target archive Called AE Title (default: ARCHIVE).",
    )
    target.add_argument(
        "--scu-ae", "--calling-ae",
        dest="scu_ae",
        default=os.environ.get("FWD_SCU_AE", "FWD_SCU"),
        help="our Calling AE Title when connecting to the archive "
             "(default: FWD_SCU).",
    )
    target.add_argument(
        "--target-max-pdu",
        type=int,
        default=16382,
        help="maximum PDU length offered to the archive (default: 16382).",
    )
    target.add_argument(
        "--target-dimse-timeout",
        type=float,
        default=120.0,
        help="timeout waiting for the archive C-STORE confirmation "
             "(default: 120).",
    )

    out = parser.add_argument_group("Logging")
    output = out.add_mutually_exclusive_group()
    output.add_argument(
        "-q", "--quiet", action="store_const", dest="log_type", const="q",
        help="quiet mode (errors only).",
    )
    output.add_argument(
        "-v", "--verbose", action="store_const", dest="log_type", const="v",
        help="verbose mode (processing details, default).",
    )
    output.add_argument(
        "-d", "--debug", action="store_const", dest="log_type", const="d",
        help="debug mode (full details).",
    )
    out.add_argument(
        "--log-level",
        choices=["critical", "error", "warning", "info", "debug"],
        default=None,
        help="explicit logging level.",
    )
    out.add_argument(
        "--version", action="store_true", help="print version and exit.",
    )

    return parser


def _resolve_target(args: argparse.Namespace, parser: argparse.ArgumentParser):
    """Resolve target host/port from flags, ``host:port`` or positionals."""
    host = args.target_host
    port = args.target_port

    # ``--target 127.0.0.1:11113`` convenience form.
    if host and ":" in host and not host.startswith("["):
        maybe_host, _, maybe_port = host.rpartition(":")
        if maybe_port.isdigit():
            host = maybe_host
            if port is None:
                port = int(maybe_port)
    elif host and host.startswith("[") and "]:" in host:
        # IPv6 literal like [::1]:11113
        maybe_host, _, rest = host[1:].partition("]")
        if rest.startswith(":") and rest[1:].isdigit():
            host = maybe_host
            if port is None:
                port = int(rest[1:])

    if not host and args.target_host_pos:
        host = args.target_host_pos
    if port is None and args.target_port_pos is not None:
        port = args.target_port_pos
    if port is None and os.environ.get("FWD_TARGET_PORT"):
        port = int(os.environ["FWD_TARGET_PORT"])

    if not host:
        parser.error("a target archive host is required "
                     "(--target-host/--target or positional target_host)")
    if port is None:
        parser.error("a target archive port is required "
                     "(--target-port or positional target_port)")
    if not (0 < port < 65536):
        parser.error(f"invalid target port: {port}")
    return host, port


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_argparser()
    args = parser.parse_args(argv)

    if args.version:
        print(f"forwardscp {__version__} (pynetdicom forwarding mode)")
        return 0

    listen_port = args.listen_port or args.listen_port_pos
    if listen_port is None and os.environ.get("FWD_LISTEN_PORT"):
        listen_port = int(os.environ["FWD_LISTEN_PORT"])
    if listen_port is None:
        parser.error("a listen port is required (positional or --listen-port/--port)")
    if not (0 < listen_port < 65536):
        parser.error(f"invalid listen port: {listen_port}")

    target_host, target_port = _resolve_target(args, parser)

    _setup_logging(args.log_type, args.log_level)
    logger = logging.getLogger("pynetdicom.apps.forwardscp.cli")
    logger.info("forwardscp %s starting", __version__)

    target_cfg = TargetConfig(
        host=target_host,
        port=target_port,
        ae_title=args.target_ae,
        scu_ae_title=args.scu_ae,
        acse_timeout=args.acse_timeout,
        dimse_timeout=args.target_dimse_timeout,
        network_timeout=args.network_timeout,
        max_pdu=args.target_max_pdu,
    )
    gateway_cfg = GatewayConfig(
        listen_host=args.listen_host,
        listen_port=listen_port,
        ae_title=args.ae_title,
        target=target_cfg,
        temp_dir=args.temp_dir,
        acse_timeout=args.acse_timeout,
        dimse_timeout=args.dimse_timeout,
        network_timeout=args.network_timeout,
        max_pdu=args.max_pdu,
    )
    gateway = ForwardingGateway(gateway_cfg)

    # Treat SIGTERM like Ctrl-C so the blocking accept loop shuts down
    # cleanly (pynetdicom's start_server handles KeyboardInterrupt).
    def _handle_sigterm(signum, frame):  # noqa: ANN001
        raise KeyboardInterrupt

    try:
        signal.signal(signal.SIGTERM, _handle_sigterm)
    except (ValueError, OSError):  # pragma: no cover - non-main thread
        pass

    try:
        gateway.start(block=True)
    except KeyboardInterrupt:
        logger.info("shutting down forwarding gateway")
        gateway.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
