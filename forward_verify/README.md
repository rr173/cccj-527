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

## qrscp online migration E2E

`run_migration.py` verifies the qrscp online migration from the legacy
flat SQLite catalog to a normalised PostgreSQL catalog while the archive
keeps serving DICOM:

* a populated legacy SQLite source and an empty PostgreSQL target (which
  is first seeded with distinct-UID pre-existing instances);
* two acquisition clients on independent associations established
  **before** the switch, concurrently sending new instances and same-UID
  updates, plus an independent query association continuously validating
  Study Root IMAGE-level C-FIND and peer-level C-GET results against the
  confirmed stores (fields and pixel content);
* the migration/routing switch completes while writes are still in flight
  (the report prints how many confirmed stores landed before vs after the
  switch instant) with zero unexpected failures and no reconnects;
* after the switch the source catalog and volume are removed and the
  service is restarted against PostgreSQL only; the same data remains
  queryable/retrievable and new stores still succeed.

Only Explicit VR Little Endian, uncompressed Secondary Capture objects are
used. A PostgreSQL server is required; point the harness at it with
`QRSCP_PG_URL` (default `postgresql+psycopg2://qrscp@localhost:15432/qrscp_e2e`).

```bash
QRSCP_PG_URL=postgresql+psycopg2://user@host:5432/db python3 run_migration.py
```

The unit-level catalog/router tests (including the same scenarios against
both SQLite and PostgreSQL when `QRSCP_TEST_PG_URL` is set) live in
`pynetdicom/apps/tests/test_qrscp_migration.py`.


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

## qrscp named-snapshot E2E

`run_snapshots.py` verifies the optional named-snapshot feature added to the
standalone SQLite qrscp archive (`pynetdicom/apps/qrscp/snapshots.py`, enabled
with `--snapshots-enabled`). It drives the real qrscp process over DIMSE and
covers:

* named snapshot create/read/release while acquisition C-STOREs continue,
  including Study Root IMAGE-level C-FIND (catalog fields) and peer-level
  C-GET (full pixels) scoped to a snapshot through the private `QRSCPPY`
  Identifier element (0049,1010);
* immutability: later additions and same-UID replacements never enter an
  existing snapshot, repeated retrievals return identical versions, and the
  views survive a process restart;
* release semantics: new requests can no longer use a released snapshot while
  an already-started C-GET still completes, because persistent read leases pin
  the backing object files;
* the **4 x 16 MiB reclamation budget**: the same UID group is rewritten in
  four ~16 MiB batches using distinct hard-to-compress pixels; after releasing
  the early-batch snapshots, ending their reads and reclaiming, the archive's
  actual allocated disk blocks (including WAL/SHM) are within 8 MiB of an
  archive that only ever stored the last batch;
* forced-kill recovery under two concurrent uploads, two concurrent snapshot
  reads and concurrent reclamation: stale leases/temp files are cleaned on
  restart, confirmed writes and snapshots never roll back, and no
  half-written update appears in any view.

Only Explicit VR Little Endian, uncompressed Secondary Capture objects are
used. Run:

```bash
python3 run_snapshots.py
# optional: QRSCP_SNAP_DIR=/path/to/workdir python3 run_snapshots.py
```

The unit-level coverage (versioning, views, leases, reclamation, crash
recovery and the CLI administration subcommands) lives in
`pynetdicom/apps/tests/test_qrscp_snapshots.py`.
