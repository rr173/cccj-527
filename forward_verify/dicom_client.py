#!/usr/bin/env python3
"""Client-side DICOM helpers for the forwardscp verification harness."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
from io import BytesIO
from typing import Any

from pydicom.uid import ExplicitVRBigEndian, ExplicitVRLittleEndian

from pynetdicom import AE
from pynetdicom.dimse_primitives import C_STORE

# Transfer syntax UIDs (pydicom UID instances).
BE_UID = ExplicitVRBigEndian
LE_UID = ExplicitVRLittleEndian


def free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def wait_port(host: str, port: int, timeout: float = 30.0,
              process: subprocess.Popen | None = None) -> None:
    deadline = time.monotonic() + timeout
    last: Exception | None = None
    while time.monotonic() < deadline:
        if process is not None and process.poll() is not None:
            raise RuntimeError(f"subprocess exited early with code {process.returncode}")
        try:
            with socket.create_connection((host, port), timeout=1.0):
                return
        except OSError as exc:
            last = exc
            time.sleep(0.05)
    raise TimeoutError(f"timed out waiting for {host}:{port}: {last}")


def python_env() -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = "/workspace" + (
        os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
    )
    env["PYTHONUNBUFFERED"] = "1"
    return env


def launch_python(module_or_script: list[str], args: list[str], log_path: str,
                  cwd: str | None = None) -> subprocess.Popen:
    """Launch ``python3 <module_or_script...> <args>`` with logs to file."""
    log_f = open(log_path, "ab", buffering=0)
    cmd = [sys.executable, *module_or_script, *args]
    proc = subprocess.Popen(
        cmd,
        stdout=log_f,
        stderr=subprocess.STDOUT,
        cwd=cwd,
        env=python_env(),
        start_new_session=True,  # own process group for clean kill
    )
    proc._log_file = log_f  # type: ignore[attr-defined]
    return proc


def stop_process(proc: subprocess.Popen, timeout: float = 5.0) -> None:
    if proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, 15)  # SIGTERM the whole group
    except ProcessLookupError:
        return
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, 9)
        except ProcessLookupError:
            pass
        proc.wait(timeout=timeout)
    log_f = getattr(proc, "_log_file", None)
    if log_f is not None:
        try:
            log_f.close()
        except OSError:
            pass


def connect_scu(host: str, port: int, *, called_ae: str = "FWD_SCP",
                calling_ae: str = "ACQ-TEST",
                transfer_syntax=BE_UID,
                dimse_timeout: float = 120.0) -> tuple[AE, Any]:
    ae = AE(ae_title=calling_ae)
    ae.maximum_pdu_size = 16382
    ae.dimse_timeout = dimse_timeout
    ae.acse_timeout = 30
    ae.network_timeout = 30
    from pydicom.uid import SecondaryCaptureImageStorage
    ae.add_requested_context(SecondaryCaptureImageStorage, [transfer_syntax])
    assoc = ae.associate(host, port, ae_title=called_ae, max_pdu=16382)
    if not assoc.is_established:
        raise RuntimeError(
            f"association to {host}:{port} ({called_ae}) not established: "
            f"rejected={getattr(assoc, 'rejected', None)}"
        )
    return ae, assoc


def send_dataset(assoc: Any, ds: Any, msg_id: int = 1) -> Any:
    return assoc.send_c_store(ds, msg_id=msg_id)


def raw_c_store(assoc: Any, class_uid: str, instance_uid: str,
                dataset_bytes: bytes, msg_id: int) -> Any:
    """Send an arbitrary raw encoded dataset as one C-STORE-RQ on ``assoc``.

    Uses the same reactor-pause handshake as ``Association.send_c_store`` so
    the association reactor thread does not consume the response.
    Returns the C_STORE_RSP primitive.
    """
    cx_id = sorted(assoc._accepted_cx.values(), key=lambda c: c.context_id)[0].context_id
    req = C_STORE()
    req.MessageID = msg_id
    req.AffectedSOPClassUID = class_uid
    req.AffectedSOPInstanceUID = instance_uid
    req.Priority = 2
    req.DataSet = BytesIO(dataset_bytes)

    checkpoint = assoc._reactor_checkpoint
    checkpoint.clear()
    while not assoc._is_paused:
        time.sleep(0.001)
    try:
        assoc.dimse.send_msg(req, int(cx_id))
        _cx, rsp = assoc.dimse.get_msg(block=True)
    finally:
        checkpoint.set()
    return rsp
