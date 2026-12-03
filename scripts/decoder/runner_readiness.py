"""Check the private runner sockets from the intended Linux client."""

import json
import os
import socket
import stat
import struct
import sys
from contextlib import ExitStack
from pathlib import Path

_ENDPOINTS = ("probe.sock", "analyze.sock", "render.sock")
_UNIX_PATH_MAX_BYTES = 107
_MAX_UID = (1 << 32) - 2
_PEER_CREDENTIALS = struct.Struct("=iII")
_CONNECT_TIMEOUT_SECONDS = 1.0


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


def _check_peer(endpoint: int, runner_uid: int) -> str | None:
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(_CONNECT_TIMEOUT_SECONDS)
            # Connect to the checked inode even if its directory entry is renamed.
            connection.connect(f"/proc/self/fd/{endpoint}")
            credentials = connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, _PEER_CREDENTIALS.size)
            _, peer_uid, _ = _PEER_CREDENTIALS.unpack(credentials)
    except (OSError, struct.error):
        return "socket_unavailable"
    return None if peer_uid == runner_uid else "unexpected_peer_uid"


def _check_endpoint(root: Path, parent: int, name: str, runner_uid: int) -> str | None:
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
            failure = _check_peer(endpoint, runner_uid)
            if failure is not None:
                return failure
            current = os.stat(name, dir_fd=parent, follow_symlinks=False)
            if not os.path.samestat(checked, current) or not _private_socket(current, runner_uid):
                return "invalid_socket_endpoint"
        except (OSError, UnicodeError):
            return "invalid_socket_endpoint"
    return None


def check_runner_readiness(socket_root: str, runner_uid: int) -> dict[str, object]:
    """Check endpoint metadata and peer UID with bounded connects that send no bytes."""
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
                failure = _check_endpoint(root, parent, name, runner_uid)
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
    return _report()


def _parse_uid(value: str) -> int | None:
    if len(value) > 10 or not value.isascii() or not value.isdecimal():
        return None
    uid = int(value)
    return uid if str(uid) == value and uid <= _MAX_UID else None


def main(argv: list[str]) -> int:
    if argv in (["--help"], ["-h"]):
        print(
            "Usage: python scripts/decoder/runner_readiness.py --socket-root <absolute path> "
            "--runner-uid <decimal UID>\n"
            "Run as the intended Linux client. A passing result covers socket metadata and reachability."
        )
        return 0
    runner_uid = None
    if len(argv) == 4 and argv[0] == "--socket-root" and argv[2] == "--runner-uid":
        runner_uid = _parse_uid(argv[3])
    report = (
        check_runner_readiness(argv[1], runner_uid)
        if runner_uid is not None
        else _report("invalid_arguments")
    )
    print(json.dumps(report))
    return 0 if report["verdict"] == "preflight_passed" else 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
