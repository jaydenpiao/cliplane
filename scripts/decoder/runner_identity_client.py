"""Check the isolated client identity in the hosted private runner fixture."""

import errno
import json
import os
import socket
import stat
import struct
import sys
import time
from pathlib import Path

from probe_transport import CHUNK_BYTES, MAX_RESPONSE_BYTES, MAX_SOURCE_BYTES, PROBE_FIELDS, receive_exact

_PEER_CREDENTIALS = struct.Struct("=iII")
_MAX_ID = (1 << 32) - 2


class _CheckFailed(ValueError):
    """A stable fixture diagnostic without configuration details."""


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise _CheckFailed(message)


def _check_identity(uid: int, gid: int, runner_uid: int) -> None:
    _require(
        all(0 < identity <= _MAX_ID for identity in (uid, gid, runner_uid)) and uid != runner_uid,
        "invalid distinct client identity",
    )
    _require(os.getresuid() == (uid, uid, uid), "unexpected client UID")
    _require(os.getresgid() == (gid, gid, gid) and not os.getgroups(), "unexpected client groups")
    status = dict(line.split(":", 1) for line in Path("/proc/self/status").read_text().splitlines())
    capabilities = ("CapInh", "CapPrm", "CapEff", "CapBnd", "CapAmb")
    _require(
        status["NoNewPrivs"].strip() == "1" and all(int(status[key], 16) == 0 for key in capabilities),
        "client can acquire or holds capabilities",
    )


def _check_filesystem(probe: Path, staging: Path, source: Path, runner_uid: int, gid: int) -> None:
    staged = staging.lstat()
    endpoint = probe.lstat()
    _require(stat.S_ISDIR(staged.st_mode) and staged.st_uid == runner_uid, "unexpected staging root")
    _require(
        not os.access(staging, os.W_OK) and not os.access(staging, os.X_OK),
        "client can access runner staging",
    )
    _require(
        probe.name == "probe.sock"
        and stat.S_ISSOCK(endpoint.st_mode)
        and stat.S_IMODE(endpoint.st_mode) == 0o660
        and (endpoint.st_uid, endpoint.st_gid) == (runner_uid, gid),
        "unexpected private probe endpoint",
    )
    _require(
        not os.access(probe.parent, os.W_OK) and not os.access(source, os.W_OK),
        "client can modify the socket root or fixture source",
    )


def _check_docker_socket_denied(path: Path) -> None:
    _require(stat.S_ISSOCK(path.lstat().st_mode), "expected an existing Docker socket")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(2)
        try:
            # Check access without submitting any Docker request.
            client.connect(str(path))
        except OSError as error:
            _require(error.errno in (errno.EACCES, errno.EPERM), "Docker socket denial was not verified")
            return
    raise _CheckFailed("client connected to the Docker socket")


def _run_probe(endpoint: Path, source: Path, runner_uid: int) -> dict[str, object]:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(2)
        client.connect(str(endpoint))
        credentials = client.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, _PEER_CREDENTIALS.size)
        _, peer_uid, _ = _PEER_CREDENTIALS.unpack(credentials)
        _require(peer_uid == runner_uid, "unexpected probe server UID")

        with source.open("rb") as contents:
            entry = os.fstat(contents.fileno())
            _require(
                stat.S_ISREG(entry.st_mode) and 0 < entry.st_size <= MAX_SOURCE_BYTES, "invalid probe fixture"
            )
            deadline = time.monotonic() + 8
            client.settimeout(8)
            client.sendall(entry.st_size.to_bytes(4, "big"))
            remaining = entry.st_size
            while remaining:
                chunk = contents.read(min(remaining, CHUNK_BYTES))
                available = deadline - time.monotonic()
                _require(bool(chunk) and available > 0, "incomplete or late probe fixture")
                client.settimeout(available)
                client.sendall(chunk)
                remaining -= len(chunk)
            _require(not contents.read(1), "probe fixture grew during the request")

        client.shutdown(socket.SHUT_WR)
        deadline = time.monotonic() + 110
        length = int.from_bytes(receive_exact(client, 4, deadline), "big")
        _require(0 < length <= MAX_RESPONSE_BYTES, "invalid probe response length")
        reply = json.loads(receive_exact(client, length, deadline))
        available = deadline - time.monotonic()
        _require(available > 0, "probe response was late")
        client.settimeout(available)
        _require(not client.recv(1) and time.monotonic() < deadline, "expected probe response EOF")

    _require(isinstance(reply, dict) and reply.get("status") == "ok", "private runner refused the probe")
    metadata = reply.get("metadata")
    if not isinstance(metadata, dict) or metadata.keys() != PROBE_FIELDS:
        raise _CheckFailed("invalid probe metadata")
    return metadata


def main(argv: list[str]) -> int:
    phase = "arguments"
    try:
        _require(sys.platform == "linux" and len(argv) == 7, "invalid client fixture arguments")
        uid, gid, runner_uid = (int(value) for value in argv[:3])
        probe, staging, docker, source = (Path(value) for value in argv[3:])
        _require(
            all(path.is_absolute() for path in (probe, staging, docker, source)), "expected absolute paths"
        )
        phase = "identity"
        _check_identity(uid, gid, runner_uid)
        phase = "filesystem"
        _check_filesystem(probe, staging, source, runner_uid, gid)
        phase = "docker"
        _check_docker_socket_denied(docker)
        phase = "probe"
        metadata = _run_probe(probe, source, runner_uid)
    except _CheckFailed as error:
        print(f"Client fixture failed in {phase}: {error}.", file=sys.stderr)
        return 2
    except (OSError, ValueError, KeyError, OverflowError, struct.error):
        print(f"Client fixture failed in {phase}: system or protocol check failed.", file=sys.stderr)
        return 2
    print(json.dumps({"metadata": metadata, "uid": uid, "dockerSocketDenied": True}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
