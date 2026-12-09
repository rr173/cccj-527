"""Optional C-STORE forwarding mode with Explicit VR Big Endian -> LE conversion.

This subpackage adds a memory-bounded C-STORE relay entry point to
pynetdicom.  The legacy acquisition device connects using its original
Explicit VR Big Endian encoding; the gateway fully verifies each complete
Secondary Capture object, streams a byte-order-converted Explicit VR Little
Endian copy to the configured target archive, and only then returns success
to the acquisition device.

Command line::

    python -m pynetdicom.apps.forwardscp --listen-port 11112 \\
        --target-host 127.0.0.1 --target-port 11113 --target-ae ARCHIVE

Library use::

    from pynetdicom.apps.forwardscp import ForwardingGateway, GatewayConfig, TargetConfig

    gw = ForwardingGateway(GatewayConfig(
        listen_port=11112,
        target=TargetConfig(host="127.0.0.1", port=11113),
    ))
    gw.start()  # blocking
"""

from pynetdicom.apps.forwardscp.forwarder import (
    ForwardingGateway,
    GatewayConfig,
    TargetConfig,
    forward_c_store_event,
    make_echo_handler,
    make_store_handler,
)
from pynetdicom.apps.forwardscp.streaming import (
    ForwardingDatasetError,
    IdentityMismatchError,
    ImageInfo,
    PixelLengthError,
    StructureError,
    TruncatedDatasetError,
    UnsupportedDatasetError,
    convert_dicom_file,
)

__all__ = [
    "ForwardingGateway",
    "GatewayConfig",
    "TargetConfig",
    "forward_c_store_event",
    "make_store_handler",
    "make_echo_handler",
    "convert_dicom_file",
    "ImageInfo",
    "ForwardingDatasetError",
    "TruncatedDatasetError",
    "StructureError",
    "IdentityMismatchError",
    "PixelLengthError",
    "UnsupportedDatasetError",
]
