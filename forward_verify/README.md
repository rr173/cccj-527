# forwardscp verification harness

This directory contains the end-to-end verification suite for the optional
C-STORE forwarding mode added to `pynetdicom.apps.forwardscp`.  The feature
itself lives in `../pynetdicom/apps/forwardscp/`; nothing here is imported by
the package.

## What the feature does

`forwardscp` is a memory-bounded C-STORE relay:

* the legacy acquisition device connects with **Explicit VR Big Endian**
  Secondary Capture Image Storage (`1.2.840.10008.5.1.4.1.1.7`);
* pynetdicom spools each complete received dataset to a temporary file
  (`STORE_RECV_CHUNKED_DATASET=True`) instead of decoding it into memory;
* `streaming.py` parses the Explicit VR dataset element by element, strictly
  validates framing/identity/pixel counts, and writes an **Explicit VR Little
  Endian** copy while byte-swapping every multi-byte numeric value;
* the converted file is streamed to the configured archive over a fresh
  association per upload (`STORE_SEND_CHUNKED_DATASET=True`) with bounded DUL
  queue backpressure;
* the acquisition device gets `0x0000` only after the archive returns
  `0x0000`; every verification failure, archive rejection or pre-confirmation
  disconnect yields a non-success C-STORE-RSP on the original connection,
  which remains usable for the next object.

## Run the checks

Dependencies (already installed in the task container for the `node` user):

```bash
python3 -m pip install --user --break-system-packages "pydicom>=3,<4" psutil numpy
python3 -m pip install --user --break-system-packages -e /workspace
```

Converter/parser unit checks (87 assertions, no network):

```bash
python3 test_converter_unit.py
```

Full functional E2E (starts a strict LE-only verifying archive and the
forwarder as subprocesses; rich VR/sequence image, seven malformed objects
with same-connection recovery, a concurrent second connection, archive
rejection/abort/unreachable cases):

```bash
python3 run_functional.py
```

The memory/concurrency gate (two concurrent 64 MiB images; RSS delta of the
forwarder process tree measured from after negotiation until both answers;
limit 32 MiB; archive verifies every sample):

```bash
python3 run_rss.py
```

Alias / C-ECHO / multi-transfer-syntax negotiation smoke:

```bash
python3 smoke_aliases.py
```

Logs, receipts and JSON gate results are written under `runs/`.

## Manual launch

```bash
python3 -m pynetdicom.apps.forwardscp \
  --listen-port 11112 --ae-title FWD_SCP \
  --target-host 127.0.0.1 --target-port 11113 --target-ae ARCHIVE -v
# also accepts: forwardscp 11112 --target 127.0.0.1:11113
# or:          forwardscp 11112 127.0.0.1 11113
```

Library use:

```python
from pynetdicom.apps.forwardscp import ForwardingGateway, GatewayConfig, TargetConfig

gw = ForwardingGateway(GatewayConfig(
    listen_port=11112,
    target=TargetConfig(host="127.0.0.1", port=11113, ae_title="ARCHIVE"),
))
gw.start()  # blocking
```
