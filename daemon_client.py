#!/usr/bin/env python

"""
Python client for daemond's Unix-domain-socket IPC bus (PiDaemon
Daemon/include/daemon/proto.h) and the net_ipc control-message protocol
used to talk to the "network" bridge process (PiDaemon
Network/include/net_ipc.h).

Both wire formats are native-byte-order, native-struct-layout local IPC (see
the "This is NOT the over-the-wire SPICEnet frame" note in net_ipc.h) - they
are never meant to cross the RS-422 link or leave the machine, so this module
mirrors them with ctypes.Structure (not Big/LittleEndianStructure) so the
field padding matches whatever the C compiler that built daemond/network
produced, rather than packing tightly. Struct sizes were cross-checked
against a real build of PiDaemon's headers.

"network" is the only process that packs actual ICD Section 5 wire bytes
(counters, CCSDS headers, CRC); this module only builds the semantic values
it hands to "network" over NET_IPC_CTRL_SEND_* - same division of labor as
Daemon/src/payload_app.c.
"""

import ctypes
import os
import select
import socket
import time

__author__ = "Shreyas Bhatkande"

# ---- daemon/proto.h ----

DAEMON_NAME_MAX = 32
DAEMON_SOCKET_PATH_DEFAULT = "/run/piobc/daemond.sock"

DMSG_REGISTER = 1
DMSG_REGISTER_OK = 2
DMSG_STATE_GET = 3
DMSG_STATE_VALUE = 4
DMSG_STATE_SET = 5
DMSG_SEND = 6
DMSG_DELIVER = 7
DMSG_ERROR = 8
DMSG_PING = 9
DMSG_PONG = 10

DAEMON_ERR_BAD_MESSAGE = 1
DAEMON_ERR_NOT_REGISTERED = 2
DAEMON_ERR_NAME_TAKEN = 3
DAEMON_ERR_UNKNOWN_DEST = 4


def daemon_socket_path() -> str:
    """Mirrors daemon_socket_path() in Daemon/src/config.c."""
    return os.environ.get("PIOBC_SOCKET_PATH", DAEMON_SOCKET_PATH_DEFAULT)


class DaemonHdr(ctypes.Structure):
    _fields_ = [("length", ctypes.c_uint32), ("type", ctypes.c_uint16)]


class DaemonRegisterBody(ctypes.Structure):
    _fields_ = [("name", ctypes.c_char * DAEMON_NAME_MAX)]


class DaemonSendBody(ctypes.Structure):
    _fields_ = [("dest", ctypes.c_char * DAEMON_NAME_MAX)]


class DaemonErrorBody(ctypes.Structure):
    _fields_ = [("code", ctypes.c_uint32)]


# ---- net_ipc.h ----

NET_IPC_NETWORK_NAME = "network"

NET_IPC_CTRL_BULK_UPLOAD = 0xF000
NET_IPC_CTRL_SEND_TELEMETRY = 0xF001
NET_IPC_CTRL_SEND_ADCS_REQUEST = 0xF003
NET_IPC_CTRL_SEND_FT_DATA = 0xF006

NET_IPC_BULK_UPLOAD_PATH_MAX = 256
NET_IPC_MAX_FT_ENTRIES_PER_CALL = 16

# ADCS Pointing Request types, ICD Section 5.6.
ADCS_REQ_TARGET_ORIENTATION = 0x01
ADCS_REQ_TARGET_SPIN_RATE = 0x02
ADCS_REQ_REQUEST_DCE = 0xA0
ADCS_REQ_RELINQUISH_DCE = 0xA1
ADCS_REQ_RENEW_DCE = 0xA2

# ICD Section 5.3 Payload State values, carried in telemetry's op_state.
PAYLOAD_STATE_IDLE = 0x00
PAYLOAD_STATE_RUNNING = 0x01
PAYLOAD_STATE_PROCESSING = 0x02
PAYLOAD_STATE_FAULT = 0xFF


class NetIpcHdr(ctypes.Structure):
    _fields_ = [("apid", ctypes.c_uint16), ("len", ctypes.c_uint16)]


class NetIpcTelemetry(ctypes.Structure):
    """ICD Section 5.3 -> APID 0x011."""
    _fields_ = [
        ("met_ms", ctypes.c_uint64),
        ("op_state", ctypes.c_uint8),
        ("active_experiment_id", ctypes.c_uint8),
        ("cpu_temp_c", ctypes.c_float),
        ("storage_mb_remaining", ctypes.c_uint32),
    ]


class NetIpcAdcsRequest(ctypes.Structure):
    """ICD Section 5.6 -> APID 0x021. "network" always sends the full fixed
    35-byte wire message and assigns the Request Counter itself."""
    _fields_ = [
        ("request_type", ctypes.c_uint8),
        ("target_quat", ctypes.c_float * 4),
        ("target_rates", ctypes.c_float * 3),
        ("duration_ms", ctypes.c_uint32),
    ]


class NetIpcFtEntry(ctypes.Structure):
    """ICD Section 5.8.2 entry."""
    _fields_ = [
        ("mission_time", ctypes.c_uint64),
        ("force_vector", ctypes.c_float * 3),
        ("torque_vector", ctypes.c_float * 3),
    ]


class NetIpcFtData(ctypes.Structure):
    """-> APID 0x031 (chunked by "network" per ICD Section 5.8)."""
    _fields_ = [
        ("num_entries", ctypes.c_uint32),
        ("entries", NetIpcFtEntry * NET_IPC_MAX_FT_ENTRIES_PER_CALL),
    ]


class NetIpcBulkUpload(ctypes.Structure):
    """Asks "network" to read `file_path` off disk and ship it as a bulk
    Image/Video Data Transfer (APID 0x032, ICD Section 5.8.3)."""
    _fields_ = [
        ("transfer_id", ctypes.c_uint32),
        ("file_path", ctypes.c_char * NET_IPC_BULK_UPLOAD_PATH_MAX),
    ]


class DaemonError(Exception):
    """Raised for failures in the connect/register handshake, which the
    caller cannot proceed without. Ongoing DMSG_SEND traffic is
    fire-and-forget by protocol design (see daemon/client.h) and does not
    raise this - see DaemonClient.send_to."""


class DaemonClient:
    """Thin mirror of Daemon/src/client.c's daemon_client_t. Only the
    subset actually used by payload application scripts: register, fire
    off DMSG_SEND traffic to a named peer (typically "network"), and
    opportunistically notice DMSG_ERROR replies to past sends."""

    def __init__(self, name: str):
        self._name = name.encode()[: DAEMON_NAME_MAX - 1]
        self._sock = None

    def connect(self, attempts: int = 10, retry_delay: float = 0.3) -> None:
        """Blocks until registered or `attempts` are exhausted, matching
        the retry loop every daemon client process in PiDaemon uses around
        daemon_client_connect()."""
        last_err = None
        for _ in range(attempts):
            try:
                self._connect_once()
                return
            except OSError as exc:
                last_err = exc
                self.close()
                time.sleep(retry_delay)
        raise ConnectionError(
            f"could not connect to daemon at {daemon_socket_path()}"
        ) from last_err

    def _connect_once(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.connect(daemon_socket_path())
        self._sock = sock

        body = DaemonRegisterBody(name=self._name)
        self._write_frame(DMSG_REGISTER, bytes(body))

        msg_type, payload = self._read_frame()
        if msg_type == DMSG_ERROR:
            code = (
                DaemonErrorBody.from_buffer_copy(payload).code
                if len(payload) >= ctypes.sizeof(DaemonErrorBody)
                else -1
            )
            self.close()
            raise DaemonError(f"registration rejected (code {code})")
        if msg_type != DMSG_REGISTER_OK:
            self.close()
            raise DaemonError(f"unexpected reply to DMSG_REGISTER (type {msg_type})")

    def _write_frame(self, msg_type: int, payload: bytes) -> None:
        hdr = bytes(DaemonHdr(length=len(payload), type=msg_type))
        self._sock.sendall(hdr + payload)

    def _read_frame(self):
        hdr = DaemonHdr.from_buffer_copy(self._recv_exact(ctypes.sizeof(DaemonHdr)))
        payload = self._recv_exact(hdr.length) if hdr.length else b""
        return hdr.type, payload

    def _recv_exact(self, n: int) -> bytes:
        chunks = []
        remaining = n
        while remaining > 0:
            chunk = self._sock.recv(remaining)
            if not chunk:
                raise ConnectionError("daemon closed the connection")
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)

    def send_to(self, dest: str, payload: bytes) -> None:
        """Fire-and-forget DMSG_SEND, matching daemon_client_send(): this
        only queues the request with the daemon. A bad destination (e.g.
        "network" not registered yet) is reported asynchronously as a
        DMSG_ERROR on a later read, so _poll_for_error gives that a chance
        to surface without blocking this call on a reply that may never
        come as a direct response."""
        body = DaemonSendBody(dest=dest.encode()[: DAEMON_NAME_MAX - 1])
        self._write_frame(DMSG_SEND, bytes(body) + payload)
        return self._poll_for_error()

    def _poll_for_error(self):
        """Non-blocking peek for a queued DMSG_ERROR reply to a past send.
        Returns the daemon_err_t code, or None if nothing is waiting."""
        if not self._sock or not select.select([self._sock], [], [], 0)[0]:
            return None
        msg_type, payload = self._read_frame()
        if msg_type == DMSG_ERROR and len(payload) >= ctypes.sizeof(DaemonErrorBody):
            return DaemonErrorBody.from_buffer_copy(payload).code
        return None

    def close(self) -> None:
        if self._sock is not None:
            self._sock.close()
            self._sock = None


def send_control(client: DaemonClient, ctrl_apid: int, struct_bytes: bytes):
    """Wraps one net_ipc_hdr_t + struct around `struct_bytes` and hands it
    to "network" to build/send the real ICD frame. Returns the daemon_err_t
    code if a previous send's error was noticed, else None."""
    hdr = bytes(NetIpcHdr(apid=ctrl_apid, len=len(struct_bytes)))
    return client.send_to(NET_IPC_NETWORK_NAME, hdr + struct_bytes)


def send_telemetry(
    client: DaemonClient,
    met_ms: int,
    op_state: int,
    active_experiment_id: int,
    cpu_temp_c: float,
    storage_mb_remaining: int,
):
    """ICD Section 5.3 -> APID 0x011."""
    t = NetIpcTelemetry(
        met_ms=met_ms,
        op_state=op_state,
        active_experiment_id=active_experiment_id,
        cpu_temp_c=cpu_temp_c,
        storage_mb_remaining=storage_mb_remaining,
    )
    return send_control(client, NET_IPC_CTRL_SEND_TELEMETRY, bytes(t))


def send_adcs_request(
    client: DaemonClient,
    request_type: int,
    target_quat=(0.0, 0.0, 0.0, 1.0),
    target_rates=(0.0, 0.0, 0.0),
    duration_ms: int = 0,
):
    """ICD Section 5.6 -> APID 0x021. target_quat/target_rates/duration_ms
    are ignored by the receiver (but still transmitted, per the ICD) for
    request types 0xA0/0xA1/0xA2."""
    req = NetIpcAdcsRequest(request_type=request_type, duration_ms=duration_ms)
    req.target_quat[:] = target_quat
    req.target_rates[:] = target_rates
    return send_control(client, NET_IPC_CTRL_SEND_ADCS_REQUEST, bytes(req))


def send_ft_data(client: DaemonClient, entries):
    """ICD Section 5.8.2 -> APID 0x031 (bulk, chunked by "network").

    Args:
        entries: iterable of (mission_time_ms, (fx, fy, fz), (tx, ty, tz)).
    """
    entries = list(entries)
    for start in range(0, max(len(entries), 1), NET_IPC_MAX_FT_ENTRIES_PER_CALL):
        batch = entries[start : start + NET_IPC_MAX_FT_ENTRIES_PER_CALL]
        if not batch:
            break
        data = NetIpcFtData(num_entries=len(batch))
        for i, (mission_time, force, torque) in enumerate(batch):
            data.entries[i].mission_time = mission_time
            data.entries[i].force_vector[:] = force
            data.entries[i].torque_vector[:] = torque
        send_control(client, NET_IPC_CTRL_SEND_FT_DATA, bytes(data))


def request_bulk_upload(client: DaemonClient, transfer_id: int, file_path: str):
    """Asks "network" to ship `file_path` as a bulk Image/Video Data
    Transfer (APID 0x032), same control message video_uploader.c uses."""
    path_bytes = file_path.encode()
    if len(path_bytes) >= NET_IPC_BULK_UPLOAD_PATH_MAX:
        raise ValueError(
            f"path too long for bulk upload (max {NET_IPC_BULK_UPLOAD_PATH_MAX - 1} "
            f"bytes): {file_path}"
        )
    req = NetIpcBulkUpload(transfer_id=transfer_id, file_path=path_bytes)
    return send_control(client, NET_IPC_CTRL_BULK_UPLOAD, bytes(req))
