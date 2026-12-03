"""Run the fixed private decoder service in the foreground on Linux."""

import argparse
import signal
import subprocess
import sys
from contextlib import ExitStack
from pathlib import Path
from threading import Event
from types import FrameType
from typing import NoReturn

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "workers/media"))
from decoder_container import docker, validate_source_mount_path
from runner_executor import DecoderExecutor
from runner_service import MAX_PEER_UID, serve_runner, validate_runner_roots


class _HostArguments(argparse.ArgumentParser):
    def error(self, _message: str) -> NoReturn:
        self.print_usage(sys.stderr)
        self.exit(2, "Invalid private runner arguments.\n")


class _StopRequest:
    def __init__(self) -> None:
        self._requested = False

    def is_set(self) -> bool:
        return self._requested

    def request(self, _number: int, _frame: FrameType | None) -> None:
        # Python runs the handler on the serving thread. Never acquire a lock here.
        self._requested = True


def _canonical_root(raw: str) -> Path:
    root = Path(raw)
    if not root.is_absolute() or str(root.resolve(strict=True)) != raw:
        raise ValueError("expected an existing canonical absolute directory")
    return root


def main(argv: list[str] | None = None) -> int:
    parser = _HostArguments(description=__doc__, allow_abbrev=False)
    parser.add_argument("--image", required=True, help="full immutable local decoder image ID")
    parser.add_argument("--socket-root", required=True, help="existing private socket directory")
    parser.add_argument("--staging-root", required=True, help="existing runner-only staging directory")
    parser.add_argument("--allowed-uid", required=True, type=int, help="numeric UID of the intended client")
    args = parser.parse_args(argv)
    if sys.platform != "linux" or not 0 <= args.allowed_uid <= MAX_PEER_UID:
        parser.error("invalid runner configuration")

    stop = _StopRequest()
    try:
        with ExitStack() as handlers:
            for number in (signal.SIGINT, signal.SIGTERM):
                previous = signal.signal(number, stop.request)
                handlers.callback(signal.signal, number, previous)

            executor = DecoderExecutor(args.image)
            socket_root = _canonical_root(args.socket_root)
            staging_root = _canonical_root(args.staging_root)
            validate_source_mount_path(staging_root)
            validate_runner_roots(socket_root, staging_root)
            if stop.is_set():
                return 0

            image = docker("image", "inspect", "--format", "{{.Id}}", executor.image)
            if image.returncode != 0 or image.stdout.strip() != executor.image:
                raise ValueError("local decoder image unavailable")

            serve_runner(
                socket_root,
                staging_root,
                args.allowed_uid,
                execute_probe=lambda source, cancelled: executor.probe(source, cancelled=cancelled),
                execute_analysis=lambda source, output, cancelled: executor.analyze(
                    source, output, cancelled=cancelled
                ),
                execute_render=lambda source, output, request, cancelled: executor.render(
                    source, output, request, cancelled=cancelled
                ),
                stop=stop,
                ready=Event(),
            )
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        print("Private runner could not start or serve.", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
