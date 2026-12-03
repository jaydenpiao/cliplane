"""Check the private runner sockets from the intended Linux client."""

import json
import os
import socket
import stat
import struct
import sys
import time
from contextlib import ExitStack
from pathlib import Path

_ENDPOINTS = ("probe.sock", "analyze.sock", "render.sock")
_UNIX_PATH_MAX_BYTES = 107
_MAX_UID = (1 << 32) - 2
_PEER_CREDENTIALS = struct.Struct("=iII")
_CONNECT_TIMEOUT_SECONDS = 1.0
_PROBE_TIMEOUT_SECONDS = 1.0
_INVALID_PROBE_PAYLOAD = b'{"status":"invalid_request"}'
_INVALID_PROBE_FRAME = len(_INVALID_PROBE_PAYLOAD).to_bytes(4, "big") + _INVALID_PROBE_PAYLOAD


def _report(reason: str | None = None, endpoint: str | None = None) -> dict[str, object]:
    report: dict[str, object] = {
        "schemaVersion": 1,
        "phase": "runner-socket-preflight",
        "verdict": "preflight_passed" if reason is None else "unsupported",
        "decoderIsolationQualified": False,
        "reasonCodes": [] if reason is None else [reason],
    }
    if endpoint is not None:
        report["endpoint"] = endpoint
    return report


def _private_directory(entry: os.stat_result, runner_uid: int) -> bool:
    return (
        stat.S_ISDIR(entry.st_mode)
        and entry.st_uid == runner_uid
        and not entry.st_mode & (stat.S_IWGRP | stat.S_IRWXO)
    )


def _private_socket(entry: os.stat_result, runner_uid: int) -> bool:
    return (
        stat.S_ISSOCK(entry.st_mode) and entry.st_uid == runner_uid and stat.S_IMODE(entry.st_mode) == 0o660
    )


def _probe_client_authorized(connection: socket.socket) -> bool:
    deadline = time.monotonic() + _PROBE_TIMEOUT_SECONDS
    try:
        connection.settimeout(_PROBE_TIMEOUT_SECONDS)
        connection.sendall(bytes(4))  # A zero-length source declaration cannot stage media.
        connection.shutdown(socket.SHUT_WR)
        matched = 0
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            connection.settimeout(remaining)
            # Read only the fixed expected frame and one byte to distinguish EOF.
            chunk = connection.recv(len(_INVALID_PROBE_FRAME) + 1 - matched)
            if time.monotonic() >= deadline:
                return False
            if not chunk:
                return matched == len(_INVALID_PROBE_FRAME)
            if chunk != _INVALID_PROBE_FRAME[matched : matched + len(chunk)]:
                return False
            matched += len(chunk)
    except OSError:
        return False


def _check_peer(endpoint: int, runner_uid: int, *, check_probe_client: bool) -> str | None:
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(_CONNECT_TIMEOUT_SECONDS)
            # Connect to the checked inode even if its directory entry is renamed.
            connection.connect(f"/proc/self/fd/{endpoint}")
            credentials = connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, _PEER_CREDENTIALS.size)
            _, peer_uid, _ = _PEER_CREDENTIALS.unpack(credentials)
            if peer_uid != runner_uid:
                return "unexpected_peer_uid"
            if check_probe_client and not _probe_client_authorized(connection):
                return "probe_client_authorization_unverified"
    except (OSError, struct.error):
        return "socket_unavailable"
    return None


def _check_endpoint(
    root: Path, parent: int, name: str, runner_uid: int, *, check_probe_client: bool
) -> str | None:
    with ExitStack() as resources:
        try:
            # The regular client connects using the full path.
            if len(os.fsencode(root / name)) > _UNIX_PATH_MAX_BYTES:
                return "invalid_socket_endpoint"
            endpoint = os.open(name, os.O_PATH | os.O_NOFOLLOW, dir_fd=parent)
            resources.callback(os.close, endpoint)
            checked = os.fstat(endpoint)
            if not _private_socket(checked, runner_uid):
                return "invalid_socket_endpoint"
            failure = _check_peer(endpoint, runner_uid, check_probe_client=check_probe_client)
            if failure is not None:
                return failure
            current = os.stat(name, dir_fd=parent, follow_symlinks=False)
            if not os.path.samestat(checked, current) or not _private_socket(current, runner_uid):
                return "invalid_socket_endpoint"
        except (OSError, UnicodeError):
            return "invalid_socket_endpoint"
    return None


def check_runner_readiness(
    socket_root: str, runner_uid: int, *, check_probe_client: bool = False
) -> dict[str, object]:
    """Check endpoint metadata and peer UID, optionally confirming probe handler access."""
    if type(runner_uid) is not int or not 0 <= runner_uid <= _MAX_UID:
        return _report("invalid_arguments")
    if sys.platform != "linux":
        return _report("unsupported_platform")
    root = Path(socket_root)
    with ExitStack() as resources:
        try:
            if not root.is_absolute() or str(root.resolve(strict=True)) != socket_root:
                return _report("invalid_socket_root")
            parent = os.open(root, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW)
            resources.callback(os.close, parent)
            checked = os.fstat(parent)
            if not _private_directory(checked, runner_uid):
                return _report("invalid_socket_root")
            for name in _ENDPOINTS:
                failure = _check_endpoint(
                    root,
                    parent,
                    name,
                    runner_uid,
                    check_probe_client=check_probe_client and name == "probe.sock",
                )
                if failure is not None:
                    return _report(failure, name)
            current = root.stat(follow_symlinks=False)
            if (
                not os.path.samestat(checked, current)
                or not _private_directory(current, runner_uid)
                or str(root.resolve(strict=True)) != socket_root
            ):
                return _report("invalid_socket_root")
        except (OSError, ValueError, RuntimeError):
            return _report("invalid_socket_root")
    report = _report()
    if check_probe_client:
        report["probeClientAuthorizationVerified"] = True
    return report


def _parse_uid(value: str) -> int | None:
    if len(value) > 10 or not value.isascii() or not value.isdecimal():
        return None
    uid = int(value)
    return uid if str(uid) == value and uid <= _MAX_UID else None


def main(argv: list[str]) -> int:
    if argv in (["--help"], ["-h"]):
        print(
            "Usage: python scripts/decoder/runner_readiness.py --socket-root <absolute path> "
            "--runner-uid <decimal UID> [--check-probe-client]\n"
            "Run as the intended Linux client. The optional flag verifies probe handler access without media."
        )
        return 0
    runner_uid = None
    check_probe_client = len(argv) == 5 and argv[4] == "--check-probe-client"
    if (len(argv) == 4 or check_probe_client) and argv[0] == "--socket-root" and argv[2] == "--runner-uid":
        runner_uid = _parse_uid(argv[3])
    report = (
        check_runner_readiness(argv[1], runner_uid, check_probe_client=check_probe_client)
        if runner_uid is not None
        else _report("invalid_arguments")
    )
    print(json.dumps(report))
    return 0 if report["verdict"] == "preflight_passed" else 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
