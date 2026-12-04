"""CI smoke for trusted synthetic fixtures and one built decoder image."""

import argparse
import hashlib
import json
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from threading import Event

from boundary_probe import BOUNDARY_CHECKS, UNMOUNTED_SOURCE_NAME
from cancellation_probe import CANCELLATION_CHILD_PREFIX, CANCELLATION_READY
from probe_transport import MAX_RESPONSE_BYTES, MAX_SOURCE_BYTES, receive_exact
from resource_probe import RESOURCE_CHECKS

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "workers/media"))
from artifact_protocol import CHUNK_BYTES, MAX_ARTIFACT_BYTES, MAX_BUNDLE_BYTES, decode_object, read_bundle
from decoder_container import (
    _CONTAINER_ID,
    _OWNER_LABEL,
    IMAGE_ID,
    DecoderCancelled,
    _owned_container,
    _remove_owned_container,
    container_stream,
    docker,
)
from runner_executor import ANALYSIS_REQUEST, DecoderExecutor
from runner_readiness import check_runner_readiness
from runner_service import serve_runner

FIXTURE = ROOT / "packages/test-fixtures/nightdrift-original.mp4"
EXITED_PROCESS_STATES = (b"Z", b"X", b"x")


class SmokeError(ValueError):
    """A stable smoke-check failure that can be shown in CI."""


def require(condition: bool, failure: str) -> None:
    if not condition:
        raise SmokeError(failure)


@dataclass(frozen=True)
class HostProcess:
    state: bytes
    parent: int
    group: int
    session: int
    start_time: int


def host_process(pid: int) -> HostProcess | None:
    try:
        stat = Path(f"/proc/{pid}/stat").read_bytes()
    except (FileNotFoundError, ProcessLookupError):
        return None
    # The parenthesized command can contain spaces and closing parentheses.
    _, separator, remainder = stat.rpartition(b") ")
    fields = remainder.split()
    require(bool(separator) and len(fields) > 19, "host process stat is malformed")
    return HostProcess(fields[0], int(fields[1]), int(fields[2]), int(fields[3]), int(fields[19]))


def find_host_descendant(container_id: str, child_token: bytes) -> tuple[int, int]:
    result = docker("container", "top", container_id, "-eo", "pid")
    rows = result.stdout.split()
    require(result.returncode == 0 and rows[:1] == ["PID"], "owned container process lookup failed")
    require(all(re.fullmatch(r"[1-9][0-9]*", pid) for pid in rows[1:]), "invalid container PID listing")
    pids = {int(pid) for pid in rows[1:]}
    matches = []
    for pid in pids:
        before = host_process(pid)
        if before is None or before.session != pid or before.group != pid or before.parent not in pids:
            continue
        try:
            argv = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
        except (FileNotFoundError, ProcessLookupError):
            continue
        after = host_process(pid)
        if (
            argv[-2:] == [child_token, b""]
            and after is not None
            and (after.parent, after.group, after.session, after.start_time)
            == (before.parent, before.group, before.session, before.start_time)
            and after.state not in EXITED_PROCESS_STATES
        ):
            matches.append((pid, after.start_time))
    require(len(matches) == 1, "live cancellation descendant could not be identified")
    return matches[0]


def verify_descendant_gone(pid: int, start_time: int) -> None:
    deadline = time.monotonic() + 5
    while True:
        current = host_process(pid)
        # An exited task can remain visible as a zombie until its parent reaps it.
        if current is None or current.start_time != start_time or current.state in EXITED_PROCESS_STATES:
            return
        require(time.monotonic() < deadline, "cancellation descendant remains")
        time.sleep(0.05)


@contextmanager
def running_service(
    socket_root: Path,
    staging_root: Path,
    allowed_uid: int,
    probe: Callable[[Path, Callable[[], bool]], dict],
    analyze: Callable[[Path, Path, Callable[[], bool]], dict],
    render: Callable[[Path, Path, dict, Callable[[], bool]], dict],
) -> Iterator[None]:
    ready, stop = Event(), Event()
    with ThreadPoolExecutor(max_workers=1) as executor:
        worker = executor.submit(
            serve_runner,
            socket_root,
            staging_root,
            allowed_uid,
            execute_probe=probe,
            execute_analysis=analyze,
            execute_render=render,
            stop=stop,
            ready=ready,
        )
        try:
            require(ready.wait(10), "runner service did not become ready")
            yield
        finally:
            stop.set()
            worker.result(timeout=120)
    require(not any(socket_root.iterdir()), "runner endpoints remain after shutdown")
    require(not any(staging_root.iterdir()), "runner staging remains after shutdown")


def call_runner(socket_path: Path, script: str, args: list[str]) -> dict:
    result = subprocess.run(
        ["node", "--import", "tsx", script, str(socket_path), *args],
        cwd=ROOT,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=130,
        check=True,
    )
    require(0 < len(result.stdout) <= MAX_RESPONSE_BYTES, "invalid client receipt length")
    return decode_object(result.stdout)


def probe_over_service(endpoint: Path, source: Path) -> dict:
    return call_runner(endpoint, "scripts/decoder/probe-client-smoke.ts", [str(source)])


def check_private_artifact(path: Path) -> None:
    mode = path.lstat().st_mode
    require(stat.S_ISREG(mode) and stat.S_IMODE(mode) == 0o600, "imported artifact is not private")


def check_boundaries(image: str, source: Path, expected_hash: str) -> None:
    script = Path(__file__).with_name("boundary_probe.py").read_bytes()
    with container_stream(
        image,
        source,
        script,
        entrypoint="/usr/bin/python3",
        args=("-I", "-B", "-u", "-", expected_hash, str(source.parent), str(ROOT)),
    ) as run:
        stream = run.stdout
        for check in BOUNDARY_CHECKS:
            expected = f"{check}\n".encode("ascii")
            require(stream.readline(len(expected)) == expected, f"boundary check failed: {check}")
        require(stream.read(1) == b"", "unexpected boundary probe output")


def check_resources(image: str, source: Path) -> None:
    script = Path(__file__).with_name("resource_probe.py").read_bytes()
    for case in RESOURCE_CHECKS:
        with container_stream(
            image, source, script, entrypoint="/usr/bin/python3", args=("-I", "-B", "-u", "-", case)
        ) as run:
            stream = run.stdout
            expected = f"{case}\n".encode("ascii")
            require(stream.readline(len(expected)) == expected, f"resource check failed: {case}")
            require(stream.read(1) == b"", f"unexpected resource probe output: {case}")


def check_cancellation(image: str, source: Path) -> None:
    token = uuid.uuid4().hex
    script = Path(__file__).with_name("cancellation_probe.py").read_bytes()
    with container_stream(
        image,
        source,
        script,
        entrypoint="/usr/bin/python3",
        args=("-I", "-B", "-u", "-", token),
    ) as run:
        ready = f"{CANCELLATION_READY}\n".encode("ascii")
        require(run.stdout.readline(len(ready)) == ready, "cancellation descendant did not start")
        descendant = find_host_descendant(
            run.container_id, (CANCELLATION_CHILD_PREFIX + token).encode("ascii")
        )
        require(run.process.poll() is None, "cancellation container exited before stop")
        run.stop()
        verify_descendant_gone(*descendant)


def hash_file(path: Path) -> str:
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def host_probe(path: Path) -> tuple[int, int, int, bool, str]:
    output = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-protocol_whitelist",
            "file,pipe",
            "-show_entries",
            "format=duration:stream=codec_type,codec_name,width,height",
            "-of",
            "json",
            str(path),
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=15,
        check=True,
    )
    data = json.loads(output.stdout)
    videos = [stream for stream in data["streams"] if stream["codec_type"] == "video"]
    require(len(videos) == 1, "expected a single video stream")
    video = videos[0]
    seconds = data["format"].get("duration", 0)
    return (
        video["width"],
        video["height"],
        round(float(seconds) * 1000),
        any(stream["codec_type"] == "audio" for stream in data["streams"]),
        video["codec_name"],
    )


def check_decode(path: Path) -> None:
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-xerror",
            "-nostdin",
            "-threads",
            "2",
            "-protocol_whitelist",
            "file,pipe",
            "-i",
            str(path),
            "-f",
            "null",
            "-",
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=20,
        check=True,
    )


def fixture_render_plan() -> dict:
    return {
        "version": 1,
        "startMs": 800,
        "endMs": 2800,
        "layout": "crop",
        "profile": "standard",
        "crop": {"x": 0, "y": 0, "width": 1, "height": 1},
        "facecam": {"x": 0, "y": 0, "width": 1, "height": 1},
        "muteAudio": True,
        "captions": [{"startMs": 200, "endMs": 1500, "text": "Original test footage"}],
    }


def make_audio_budget_fixture(path: Path) -> None:
    seconds = 4200
    max_bytes = min(4 << 20, MAX_SOURCE_BYTES)
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-nostdin",
            "-f",
            "lavfi",
            "-i",
            "color=c=black:s=16x16:r=1",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=8000:cl=mono",
            "-t",
            str(seconds),
            "-threads",
            "1",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "8k",
            "-fs",
            str(max_bytes),
            str(path),
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=25,
        check=True,
    )
    require(0 < path.stat().st_size < max_bytes, "audio budget fixture exceeds its encoded size cap")
    require(
        host_probe(path) == (16, 16, seconds * 1000, True, "h264"),
        "audio budget fixture metadata did not match",
    )


def measure_decoder_workload(
    image: str,
    source: Path,
    destination: Path,
    request: bytes,
    operation: str,
    *,
    cancelled: Callable[[], bool] | None = None,
) -> tuple[dict, dict]:
    driver = Path(__file__).with_name("workload_probe.py").read_text(encoding="utf-8")
    started = time.monotonic_ns()
    with container_stream(
        image,
        source,
        request,
        entrypoint="/usr/bin/python3",
        args=("-I", "-B", "-u", "-c", driver),
        cancelled=cancelled,
    ) as run:
        sample = run.stdout.readline(1025)
        require(1 < len(sample) <= 1024 and sample.endswith(b"\n"), "invalid decoder workload sample")
        metrics = decode_object(sample)
        result = read_bundle(run.stdout, destination, operation)
    elapsed_ms = (time.monotonic_ns() - started + 999_999) // 1_000_000

    metric_names = {"scratchUsedBytes", "scratchCapacityBytes", "fileLimitBytes"}
    if operation == "analyze":
        metric_names.add("wavBytes")
    require(
        metrics.keys() == metric_names
        and all(type(value) is int and value > 0 for value in metrics.values()),
        "invalid decoder workload metrics",
    )
    require(
        metrics["fileLimitBytes"] == 64 << 20
        and metrics["scratchCapacityBytes"] == 192 << 20
        and metrics["scratchUsedBytes"] <= metrics["scratchCapacityBytes"],
        "unexpected decoder workload file or scratch profile",
    )
    artifact_bytes = {}
    for artifact in sorted(destination.iterdir()):
        check_private_artifact(artifact)
        artifact_bytes[artifact.name] = artifact.stat().st_size
    bundle_artifact_bytes = sum(artifact_bytes.values())
    require(
        all(0 < size <= MAX_ARTIFACT_BYTES for size in artifact_bytes.values())
        and 0 < bundle_artifact_bytes <= MAX_BUNDLE_BYTES,
        "decoder workload artifacts exceed the bundle limits",
    )
    require(0 < elapsed_ms < 75_000, "decoder workload lifecycle exceeded the decoder watchdog budget")
    return result, {
        "artifactBytes": artifact_bytes,
        "bundleArtifactBytes": bundle_artifact_bytes,
        "bundleArtifactLimitBytes": MAX_BUNDLE_BYTES,
        "ownedLifecycleMs": elapsed_ms,
        "attachWatchdogMs": 75_000,
        "scratchAtBundle": metrics,
    }


def check_proxy_workload(image: str, root: Path, original: Path) -> dict:
    source = root / "proxy-workload.mp4"
    fixture_cap = 32 << 20
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-nostdin",
            "-protocol_whitelist",
            "file,pipe",
            "-stream_loop",
            "2",
            "-i",
            str(original),
            "-t",
            "72",
            "-map",
            "0:v:0",
            "-map",
            "0:a:0",
            "-c",
            "copy",
            "-movflags",
            "+faststart",
            "-fs",
            str(fixture_cap),
            str(source),
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=20,
        check=True,
    )
    source_bytes = source.stat().st_size
    require(0 < source_bytes < min(fixture_cap, MAX_SOURCE_BYTES), "proxy workload exceeds fixture cap")
    source.chmod(0o444)
    digest = hash_file(source)
    width, height, duration, audio, codec = host_probe(source)
    require(
        (width, height, audio, codec) == (1280, 720, True, "h264") and abs(duration - 72000) <= 125,
        "unexpected proxy workload source metadata",
    )

    destination = root / "proxy-workload-artifacts"
    result, workload = measure_decoder_workload(image, source, destination, ANALYSIS_REQUEST, "analyze")
    metrics = workload["scratchAtBundle"]
    require(1_000_000 <= metrics["wavBytes"] <= metrics["fileLimitBytes"], "unexpected analysis WAV size")
    metadata = result["metadata"]
    fps = metadata["fps"]
    require(
        (
            metadata["width"],
            metadata["height"],
            metadata["durationMs"],
            metadata["hasAudio"],
            metadata["codec"],
        )
        == (width, height, duration, audio, codec)
        and type(fps) in (int, float)
        and 29.9 <= fps <= 30.1,
        "analyzed proxy workload source differs from the original",
    )
    proxy = destination / "proxy.mp4"
    proxy_width, proxy_height, proxy_duration, proxy_audio, proxy_codec = host_probe(proxy)
    require(
        (proxy_width, proxy_height, proxy_audio, proxy_codec) == (640, 360, True, "h264")
        and abs(proxy_duration - duration) <= 150,
        "proxy workload output has unexpected metadata",
    )
    check_decode(proxy)
    require(hash_file(source) == digest, "proxy workload source changed")
    return {
        "source": {
            "bytes": source_bytes,
            "width": width,
            "height": height,
            "durationMs": duration,
            "fps": fps,
        },
        **workload,
    }


def make_padded_mp4(source: Path, target: Path, size: int) -> str:
    box_size = size - source.stat().st_size
    require(8 <= box_size < 1 << 32, "invalid source-boundary fixture size")
    with source.open("rb") as original, target.open("xb") as padded:
        shutil.copyfileobj(original, padded, CHUNK_BYTES)
        # A sized ISO BMFF free box leaves the original samples and metadata intact.
        padded.write(box_size.to_bytes(4, "big") + b"free")
        padded.truncate(size)
    require(target.stat().st_size == size, "incorrect source-boundary fixture size")
    return hash_file(target)


def check_oversized_probe_header(endpoint: Path) -> None:
    payload = b'{"status":"invalid_request"}'
    expected = len(payload).to_bytes(4, "big") + payload
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(3)
        client.connect(str(endpoint))
        # Keep the write side open to verify that refusal precedes body reads.
        client.sendall((MAX_SOURCE_BYTES + 1).to_bytes(4, "big"))
        with client.makefile("rb") as response:
            require(response.read(len(expected) + 1) == expected, "runner accepted an oversized declaration")


def check_runner_socket_preflight(
    socket_root: Path, uid: int, *, probe_client_authorized: bool | None = None
) -> None:
    args = [
        sys.executable,
        "scripts/decoder/runner_readiness.py",
        "--socket-root",
        str(socket_root),
        "--runner-uid",
        str(uid),
    ]
    if probe_client_authorized is not None:
        args.append("--check-probe-client")
    result = subprocess.run(
        args,
        cwd=ROOT,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=10,
        check=False,
    )
    expected: dict[str, object] = {
        "schemaVersion": 1,
        "phase": "runner-socket-preflight",
        "verdict": "preflight_passed",
        "decoderIsolationQualified": False,
        "reasonCodes": [],
    }
    exit_code = 0
    if probe_client_authorized is True:
        expected["probeClientAuthorizationVerified"] = True
    elif probe_client_authorized is False:
        exit_code = 2
        expected.update(
            verdict="unsupported",
            reasonCodes=["probe_client_authorization_unverified"],
            endpoint="probe.sock",
        )
    require(
        result.returncode == exit_code and json.loads(result.stdout) == expected,
        "live private runner socket preflight returned unexpected results",
    )


def run_owned_identity_client(image: str, args: list[str]) -> subprocess.CompletedProcess[bytes]:
    token = uuid.uuid4().hex
    name = f"cliplane-decoder-client-{token}"
    container_id = None
    try:
        created = docker("container", "create", "--name", name, "--label", f"{_OWNER_LABEL}={token}", *args)
        candidate = created.stdout.strip()
        require(
            created.returncode == 0 and _CONTAINER_ID.fullmatch(candidate) is not None,
            "restricted client container create failed",
        )
        container_id = _owned_container(candidate, token, image)
        if container_id is None:
            raise SmokeError("restricted client container identity unavailable")
        return subprocess.run(
            ["docker", "container", "start", "--attach", container_id],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=125,
            check=False,
            start_new_session=True,
        )
    finally:
        target = container_id or _owned_container(name, token, image, allow_absent=True)
        if target is not None:
            _remove_owned_container(target, token, image)


def check_distinct_runner_client(image: str, source: Path) -> None:
    runner_uid, socket_gid = os.geteuid(), os.getegid()
    client_uid = 65534
    require(runner_uid not in (0, client_uid) and socket_gid != 0, "fixture needs a distinct non-root client")
    # Qualify only the standard Unix daemon used by this hosted job.
    expected_host = "unix:///var/run/docker.sock"
    context = docker("context", "inspect", "--format", "{{.Endpoints.docker.Host}}")
    require(
        context.returncode == 0
        and context.stdout.strip() == expected_host
        and os.environ.get("DOCKER_HOST", expected_host) in ("", expected_host),
        "client identity fixture requires the standard local Docker socket",
    )
    docker_socket = Path("/var/run/docker.sock").resolve(strict=True)
    require(docker_socket.is_socket(), "host Docker socket is absent")
    digest = hash_file(source)
    executor = DecoderExecutor(image)
    calls: list[str] = []

    def probe(staged: Path, cancelled: Callable[[], bool]) -> dict:
        calls.append(hash_file(staged))
        return executor.probe(staged, cancelled=cancelled)

    def unexpected_operation(*_args: object) -> dict:
        raise SmokeError("unexpected client identity fixture operation")

    with tempfile.TemporaryDirectory(prefix="cliplane-uid-", dir="/tmp") as temporary:
        root = Path(temporary).resolve()
        root.chmod(0o710)
        socket_root, staging_root = root / "sockets", root / "staging"
        socket_root.mkdir(mode=0o700)
        socket_root.chmod(0o2710)
        staging_root.mkdir(mode=0o700)
        client_root = root / "client"
        client_root.mkdir(mode=0o700)
        # Python needs to list the code directory to discover the sibling helper.
        client_root.chmod(0o750)
        fixture_source = client_root / "source.mp4"
        shutil.copyfile(source, fixture_source)
        fixture_source.chmod(0o440)
        for name in ("runner_identity_client.py", "probe_transport.py"):
            helper = client_root / name
            shutil.copyfile(ROOT / "scripts/decoder" / name, helper)
            helper.chmod(0o440)

        with running_service(
            socket_root, staging_root, client_uid, probe, unexpected_operation, unexpected_operation
        ):
            # The runner identity has filesystem access, but cannot pass its own peer UID gate.
            check_runner_socket_preflight(socket_root, runner_uid)
            check_runner_socket_preflight(socket_root, runner_uid, probe_client_authorized=False)
            require(not calls and not any(staging_root.iterdir()), "refused UID dispatched media work")

            result = run_owned_identity_client(
                image,
                [
                    "--pull=never",
                    "--network=none",
                    "--ipc=none",
                    "--read-only",
                    "--cap-drop=ALL",
                    "--security-opt=no-new-privileges",
                    "--memory=64m",
                    "--pids-limit=16",
                    f"--user={client_uid}:{socket_gid}",
                    "--mount",
                    f"type=bind,src={client_root},dst=/fixture,readonly",
                    "--mount",
                    f"type=bind,src={socket_root},dst=/sockets,readonly",
                    "--entrypoint",
                    "/usr/bin/env",
                    image,
                    "-i",
                    "/usr/bin/python3",
                    "-E",
                    "-S",
                    "-B",
                    "/fixture/runner_identity_client.py",
                    str(client_uid),
                    str(socket_gid),
                    str(runner_uid),
                    "/sockets/probe.sock",
                    str(staging_root),
                    str(docker_socket),
                    "/fixture/source.mp4",
                ],
            )
            if result.returncode != 0:
                detail = re.search(
                    rb"^Client fixture failed in (arguments|identity|filesystem|docker|probe): "
                    rb"[a-zA-Z ]{1,100}[.]$",
                    result.stderr.replace(b"\r", b""),
                    re.MULTILINE,
                )
                if detail:
                    raise SmokeError(detail[0].decode("ascii").rstrip())
                raise SmokeError("restricted client container exited without a fixture diagnostic")
            require(0 < len(result.stdout) <= MAX_RESPONSE_BYTES, "invalid restricted client receipt")
            reply = decode_object(result.stdout)
            require(
                reply.keys() == {"metadata", "uid", "dockerSocketsAbsent"}
                and reply["uid"] == client_uid
                and reply["dockerSocketsAbsent"] is True,
                "restricted client identity receipt did not verify socket isolation",
            )
            metadata = reply["metadata"]
            require(
                (metadata["width"], metadata["height"], metadata["durationMs"], metadata["hasAudio"])
                == (1280, 720, 24000, True)
                and metadata["codec"] == "h264",
                "restricted client returned unexpected probe metadata",
            )
            require(calls == [digest], "private runner did not dispatch exactly the admitted probe")
        require(hash_file(fixture_source) == digest, "restricted client fixture source changed")
    require(hash_file(source) == digest, "restricted client check changed its source")


def wait_for_runner_fixture(
    process: subprocess.Popen[bytes], condition: Callable[[], bool], failure: str
) -> None:
    deadline = time.monotonic() + 10
    while not condition():
        require(process.poll() is None and time.monotonic() < deadline, failure)
        time.sleep(0.02)


def check_runner_host(image: str, root: Path, source: Path) -> None:
    socket_root = root.resolve() / "host-sockets"
    staging_root = root.resolve() / "host-staging"
    socket_root.mkdir(mode=0o700)
    staging_root.mkdir(mode=0o700)
    uid = os.geteuid()
    digest = hash_file(source)
    process = subprocess.Popen(
        [
            sys.executable,
            "scripts/decoder/runner_host.py",
            "--image",
            image,
            "--socket-root",
            str(socket_root),
            "--staging-root",
            str(staging_root),
            "--allowed-uid",
            str(uid),
        ],
        cwd=ROOT,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    endpoint = socket_root / "probe.sock"
    try:
        wait_for_runner_fixture(
            process,
            lambda: (
                check_runner_readiness(str(socket_root), uid, check_probe_client=True).get(
                    "probeClientAuthorizationVerified"
                )
                is True
            ),
            "foreground private runner did not become ready",
        )
        size = source.stat().st_size
        require(0 < size <= MAX_SOURCE_BYTES, "foreground runner fixture exceeds source limit")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client, source.open("rb") as contents:
            client.settimeout(5)
            client.connect(str(endpoint))
            client.sendall(size.to_bytes(4, "big"))
            wait_for_runner_fixture(
                process,
                lambda: any(staging_root.glob("probe-*/source")),
                "foreground runner did not accept probe intake",
            )
            # Request stop after intake starts and before allowing decoding to begin.
            process.terminate()
            while chunk := contents.read(CHUNK_BYTES):
                client.sendall(chunk)
            client.shutdown(socket.SHUT_WR)
            deadline = time.monotonic() + 110
            size = int.from_bytes(receive_exact(client, 4, deadline), "big")
            require(0 < size <= MAX_RESPONSE_BYTES, "invalid foreground runner probe response length")
            reply = decode_object(receive_exact(client, size, deadline))
            require(reply.get("status") == "ok", "foreground runner did not drain the accepted probe")
            metadata = reply["metadata"]
            require(
                (metadata["width"], metadata["height"], metadata["durationMs"], metadata["hasAudio"])
                == (1280, 720, 24000, True),
                "foreground runner returned unexpected probe metadata",
            )
        require(process.wait(timeout=10) == 0, "foreground runner did not exit cleanly after SIGTERM")
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=120)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
    require(not any(socket_root.iterdir()), "foreground runner left sockets after drain")
    require(not any(staging_root.iterdir()), "foreground runner left staging after drain")
    require(hash_file(source) == digest, "foreground runner changed its source")


def check_runner_service(image: str, root: Path, source: Path, *, verify_upload_admission: bool) -> int:
    socket_root, staging_root = root / "sockets", root / "runner-staging"
    analysis_receiving_root, render_receiving_root = root / "analyze", root / "render"
    for directory in (socket_root, staging_root, analysis_receiving_root, render_receiving_root):
        directory.mkdir(mode=0o700)
    analyze_dir = analysis_receiving_root / "analysis-attempt"
    render_path = render_receiving_root / "render-attempt.mp4"

    original_hash = hash_file(source)
    invalid = root / "invalid-media"
    invalid.write_bytes(b"not a supported media container")
    over_audio_budget = root / "over-audio-budget.mp4"
    make_audio_budget_fixture(over_audio_budget)
    over_audio_budget_hash = hash_file(over_audio_budget)
    require(MAX_SOURCE_BYTES == 64 << 20, "unexpected private transport source limit")
    source_limit = root / "source-at-limit.mp4"
    source_over_limit = root / "source-over-limit.mp4"
    source_limit_hash = make_padded_mp4(source, source_limit, MAX_SOURCE_BYTES)
    source_over_limit_hash = make_padded_mp4(source, source_over_limit, MAX_SOURCE_BYTES + 1)
    decoder = DecoderExecutor(image)
    calls: list[tuple[str, str]] = []
    plan = fixture_render_plan()

    def probe(staged: Path, cancelled: Callable[[], bool]) -> dict:
        calls.append(("probe", hash_file(staged)))
        return decoder.probe(staged, cancelled=cancelled)

    def analyze(staged: Path, output_dir: Path, cancelled: Callable[[], bool]) -> dict:
        calls.append(("analyze", hash_file(staged)))
        return decoder.analyze(staged, output_dir, cancelled=cancelled)

    def render(staged: Path, output_dir: Path, received: dict, cancelled: Callable[[], bool]) -> dict:
        calls.append(("render", hash_file(staged)))
        require(received == {"version": 1, "operation": "render", "plan": plan}, "unexpected render plan")
        return decoder.render(staged, output_dir, received, cancelled=cancelled)

    uid = os.geteuid()
    with running_service(socket_root, staging_root, uid, probe, analyze, render):
        check_runner_socket_preflight(socket_root, uid)
        check_runner_socket_preflight(socket_root, uid, probe_client_authorized=True)
        require(not calls and not any(staging_root.iterdir()), "socket preflight started media work")
        reply = call_runner(
            socket_root,
            "scripts/decoder/isolated-media-executor-smoke.ts",
            [
                str(source),
                str(invalid),
                str(over_audio_budget),
                str(analyze_dir),
                str(render_path),
                json.dumps(plan, allow_nan=False),
            ],
        )
        endpoint = socket_root / "probe.sock"
        if verify_upload_admission:
            upload_store = root / "upload-store"
            upload_store.mkdir(mode=0o700)
            try:
                admission = call_runner(
                    socket_root,
                    "scripts/decoder/isolated-upload-admission-smoke.ts",
                    [str(source_limit), str(source_over_limit), str(upload_store)],
                )
            except subprocess.SubprocessError as error:
                raise SmokeError("authenticated upload admission fixture failed") from error
            require(
                admission
                == {
                    "status": "passed",
                    "metadata": reply["metadata"],
                    "acceptedBytes": MAX_SOURCE_BYTES,
                    "rejectedBytes": MAX_SOURCE_BYTES + 1,
                },
                "upload admission did not preserve source-boundary probe metadata",
            )
        else:
            require(
                probe_over_service(endpoint, source_limit) == {"status": "ok", "metadata": reply["metadata"]},
                "source at the transport limit did not preserve probe metadata",
            )
        require(
            probe_over_service(endpoint, source_over_limit) == {"status": "unavailable"},
            "client accepted an oversized source",
        )
        check_oversized_probe_header(endpoint)
        require(not any(staging_root.iterdir()), "source-boundary check left runner staging")

    with running_service(socket_root, staging_root, uid ^ 1, probe, analyze, render):
        check_runner_socket_preflight(socket_root, uid, probe_client_authorized=False)
        require(not any(staging_root.iterdir()), "client authorization check left runner staging")
        require(
            probe_over_service(socket_root / "probe.sock", source) == {"status": "unavailable"},
            "the client did not reject the unauthorized runner exchange",
        )
    require(
        calls
        == [
            ("probe", original_hash),
            ("probe", hash_file(invalid)),
            ("probe", over_audio_budget_hash),
            ("analyze", over_audio_budget_hash),
            ("analyze", original_hash),
            ("render", original_hash),
            ("probe", source_limit_hash),
        ],
        "runner did not dispatch exactly the authorized operations and source bytes",
    )
    require(
        reply.keys() == {"metadata", "analysis", "render"}
        and all(isinstance(receipt, dict) for receipt in reply.values()),
        "invalid isolated executor receipt",
    )
    metadata, analyzed, rendered = reply["metadata"], reply["analysis"], reply["render"]
    require(
        (metadata["width"], metadata["height"], metadata["durationMs"], metadata["codec"])
        == (1280, 720, 24000, "h264")
        and metadata["hasAudio"] is True,
        "container probe does not match the fixture",
    )
    require(analyzed["metadata"] == metadata, "analysis source metadata differs from probe")
    candidates = analyzed["candidates"]
    require(isinstance(candidates, list) and 1 <= len(candidates) <= 8, "invalid fixture candidates")
    thumbnails = ["poster.jpg", *(f"thumb-{index}.jpg" for index in range(len(candidates)))]
    directory_mode = analyze_dir.lstat().st_mode
    require(
        stat.S_ISDIR(directory_mode)
        and stat.S_IMODE(directory_mode) == 0o700
        and list(analysis_receiving_root.iterdir()) == [analyze_dir]
        and {path.name for path in analyze_dir.iterdir()} == {"proxy.mp4", *thumbnails}
        and list(render_receiving_root.iterdir()) == [render_path],
        "executor output differs from the private import contract",
    )
    for name in ["proxy.mp4", *thumbnails]:
        check_private_artifact(analyze_dir / name)
    check_private_artifact(render_path)
    proxy = analyze_dir / "proxy.mp4"
    width, height, duration, audio, codec = host_probe(proxy)
    require(
        (width, height, audio, codec) == (640, 360, True, "h264") and abs(duration - 24000) <= 125,
        "analysis proxy has unexpected metadata",
    )
    check_decode(proxy)
    for image_name in thumbnails:
        thumbnail = analyze_dir / image_name
        require(host_probe(thumbnail)[:2] == (640, 360), "analysis image has unexpected dimensions")
        check_decode(thumbnail)
    require(host_probe(render_path) == (720, 1280, 2000, False, "h264"), "render has unexpected metadata")
    require(
        (rendered["width"], rendered["height"], rendered["durationMs"], rendered["codec"])
        == (720, 1280, 2000, "h264")
        and rendered["hasAudio"] is False,
        "container render metadata differs from output",
    )
    check_decode(render_path)
    require(hash_file(source) == original_hash, "service source bytes changed")
    require(hash_file(over_audio_budget) == over_audio_budget_hash, "audio budget fixture bytes changed")
    require(
        hash_file(source_limit) == source_limit_hash
        and hash_file(source_over_limit) == source_over_limit_hash,
        "source-boundary fixture bytes changed",
    )
    return len(candidates) + 2


def disconnect_render_client(endpoint: Path, source: Path, request: dict, accepted: Event) -> None:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(10)
        client.connect(str(endpoint))
        encoded = json.dumps(request).encode("utf-8")
        client.sendall(len(encoded).to_bytes(4, "big") + encoded)
        with source.open("rb") as content:
            client.sendall(os.fstat(content.fileno()).st_size.to_bytes(4, "big"))
            while chunk := content.read(CHUNK_BYTES):
                client.sendall(chunk)
        client.shutdown(socket.SHUT_WR)
        require(accepted.wait(15), "render did not reach the post-intake witness")


def check_post_intake_cancellation(
    image: str, root: Path, source: Path, *, verify_job_lease: bool = False
) -> dict | None:
    socket_root, staging_root = root / "cancel-sockets", root / "cancel-staging"
    socket_root.mkdir(mode=0o700)
    staging_root.mkdir(mode=0o700)
    store_root = root / "job-store"
    ready_marker = root / "accepted-job"
    accepted, verified = Event(), Event()
    source_hash = hash_file(source)
    plan = fixture_render_plan()
    if verify_job_lease:
        plan.update(endMs=20800, muteAudio=False)
    request = {"version": 1, "operation": "render", "plan": plan}
    decoder = DecoderExecutor(image)
    render_calls = 0
    render_workload = None
    render_digest = None

    def probe(staged: Path, cancelled: Callable[[], bool]) -> dict:
        require(hash_file(staged) == source_hash, "reused service received different source bytes")
        return decoder.probe(staged, cancelled=cancelled)

    def render(staged: Path, output_dir: Path, received: dict, cancelled: Callable[[], bool]) -> dict:
        nonlocal render_calls, render_workload, render_digest
        render_calls += 1
        require(received == request and hash_file(staged) == source_hash, "invalid cancellation fixture")
        if render_calls > 1:
            require(verify_job_lease and render_calls == 2 and verified.is_set(), "unexpected render retry")
            encoded = json.dumps(received, allow_nan=False, separators=(",", ":")).encode("utf-8")
            result, render_workload = measure_decoder_workload(
                image, staged, output_dir, encoded, "render", cancelled=cancelled
            )
            render_digest = hash_file(output_dir / "render.mp4")
            return result
        token = uuid.uuid4().hex
        script = Path(__file__).with_name("cancellation_probe.py").read_bytes()
        descendant = None
        container_id = None
        try:
            with container_stream(
                image,
                staged,
                script,
                entrypoint="/usr/bin/python3",
                args=("-I", "-B", "-u", "-", token),
                cancelled=cancelled,
            ) as run:
                ready = f"{CANCELLATION_READY}\n".encode("ascii")
                require(run.stdout.readline(len(ready)) == ready, "accepted decoder descendant did not start")
                container_id = run.container_id
                descendant = find_host_descendant(
                    container_id, (CANCELLATION_CHILD_PREFIX + token).encode("ascii")
                )
                require(
                    run.process.poll() is None and not cancelled(), "half-closed client did not stay active"
                )
                output_dir.mkdir(mode=0o700)
                (output_dir / "render.mp4").write_bytes(b"tentative synthetic data")
                accepted.set()
                if verify_job_lease:
                    ready_marker.touch(mode=0o600, exist_ok=False)
                run.stdout.read(1)
                raise SmokeError("post-intake cancellation did not interrupt the output read")
        except DecoderCancelled:
            if descendant is None or container_id is None:
                raise SmokeError("decoder cancelled before the live witness") from None
            verify_descendant_gone(*descendant)
            inspected = docker("container", "inspect", container_id)
            require(
                inspected.returncode == 1
                and inspected.stdout.strip() in ("", "[]")
                and inspected.stderr.strip()
                in {
                    f"Error: No such container: {container_id}",
                    f"Error response from daemon: No such container: {container_id}",
                },
                "cancelled decoder container still exists",
            )
            verified.set()
            raise

    def analyze(staged: Path, output_dir: Path, cancelled: Callable[[], bool]) -> dict:
        return decoder.analyze(staged, output_dir, cancelled=cancelled)

    with running_service(socket_root, staging_root, os.geteuid(), probe, analyze, render):
        if verify_job_lease:
            store_root.mkdir(mode=0o700)
            receipt = call_runner(
                socket_root,
                "scripts/decoder/isolated-job-lease-smoke.ts",
                [
                    str(source),
                    str(store_root),
                    str(ready_marker),
                    json.dumps(plan, allow_nan=False),
                ],
            )
            require(verified.is_set() and render_calls == 2, "job lease cancellation and retry not verified")
            key = receipt.get("export")
            if receipt.keys() != {"export"} or not isinstance(key, str):
                raise SmokeError("invalid render publication")
            exported = store_root / key
            require(
                exported.resolve(strict=True).is_relative_to(store_root.resolve()),
                "render path escaped its fixture store",
            )
            check_private_artifact(exported)
            if render_workload is None or render_digest is None:
                raise SmokeError("missing render workload measurement")
            require(
                exported.stat().st_size == render_workload["artifactBytes"]["render.mp4"]
                and hash_file(exported) == render_digest,
                "published export differs from the measured artifact",
            )
            width, height, duration, audio, codec = host_probe(exported)
            require(
                (width, height, duration, audio, codec) == (720, 1280, 20000, True, "h264"),
                "invalid retried export",
            )
            check_decode(exported)
            render_workload["output"] = {
                "width": width,
                "height": height,
                "durationMs": duration,
                "hasAudio": audio,
                "codec": codec,
            }
        else:
            disconnect_render_client(socket_root / "render.sock", source, request, accepted)
            require(verified.wait(20), "disconnect did not promptly remove the accepted decoder")
            reply = probe_over_service(socket_root / "probe.sock", source)
            require(
                reply.get("status") == "ok" and reply["metadata"]["durationMs"] == 24000,
                "runner reuse failed",
            )
        require(not any(staging_root.iterdir()), "cancelled attempt staging remains")
    require(hash_file(source) == source_hash, "cancelled request changed the source")
    return render_workload


def run_smoke(
    image: str,
    *,
    verify_job_lease: bool = False,
    verify_distinct_client: bool = False,
    verify_upload_admission: bool = False,
) -> None:
    require(IMAGE_ID.fullmatch(image) is not None, "expected a full immutable Docker image ID")
    if verify_job_lease:
        require(bool(os.environ.get("TEST_DATABASE_URL")), "job lease smoke requires a disposable database")
    if verify_upload_admission:
        require(bool(os.environ.get("TEST_DATABASE_URL")), "upload admission requires a disposable database")
    subprocess.run(
        ["npm", "run", "--silent", "decoder:preflight", "--", "--image", image],
        cwd=ROOT,
        stdin=subprocess.DEVNULL,
        timeout=40,
        check=True,
    )
    initial_hash = hash_file(FIXTURE)
    source_shape = host_probe(FIXTURE)
    require(source_shape == (1280, 720, 24000, True, "h264"), "unexpected synthetic fixture metadata")
    with tempfile.TemporaryDirectory(prefix="cliplane-decoder-smoke-") as temporary:
        root = Path(temporary)
        # A writable-mode synthetic copy makes EROFS distinguish the mount from POSIX permissions.
        source = root / "original.mp4"
        require(not any(char in str(source) for char in ',\r\n"'), "unsupported fixture staging path")
        shutil.copyfile(FIXTURE, source)
        source.chmod(0o666)
        second_source = root / UNMOUNTED_SOURCE_NAME
        shutil.copyfile(FIXTURE, second_source)
        require(hash_file(second_source) == initial_hash, "unmounted fixture staging failed")
        check_boundaries(image, source, initial_hash)
        check_resources(image, source)
        check_cancellation(image, source)
        analyze_artifacts = check_runner_service(
            image, root, source, verify_upload_admission=verify_upload_admission
        )
        check_runner_host(image, root, source)
        if verify_distinct_client:
            check_distinct_runner_client(image, source)
        proxy_workload = check_proxy_workload(image, root, source)
        render_workload = check_post_intake_cancellation(
            image, root, source, verify_job_lease=verify_job_lease
        )
        require(hash_file(source) == initial_hash, "mounted synthetic source bytes changed")
    require(hash_file(FIXTURE) == initial_hash, "synthetic fixture bytes changed")
    print(
        json.dumps(
            {
                "phase": "decoder-image-smoke",
                "verdict": "passed",
                "decoderIsolationQualified": False,
                "boundaryChecks": BOUNDARY_CHECKS,
                "resourceChecks": list(RESOURCE_CHECKS),
                "cancellationVerified": True,
                "probeTransportVerified": True,
                "probeListenerClientVerified": True,
                "probeSourceBoundary": {
                    "acceptedBytes": MAX_SOURCE_BYTES,
                    "rejectedBytes": MAX_SOURCE_BYTES + 1,
                    "oversizedHeaderStatus": "invalid_request",
                },
                "isolatedUploadAdmissionVerified": verify_upload_admission,
                "analysisTransportVerified": True,
                "analysisClientVerified": True,
                "renderTransportVerified": True,
                "renderClientVerified": True,
                "runnerServiceVerified": True,
                "runnerHostDrainVerified": True,
                "runnerDistinctClientIdentityVerified": verify_distinct_client,
                "runnerSocketPreflightVerified": True,
                "probeClientAuthorizationVerified": True,
                "runnerExecutorVerified": True,
                "isolatedMediaExecutorVerified": True,
                "audioAnalysisBudgetVerified": True,
                "proxyWorkload": proxy_workload,
                "renderWorkload": render_workload,
                "postIntakeCancellationVerified": True,
                "isolatedJobLeaseVerified": verify_job_lease,
                "analyzeArtifacts": analyze_artifacts,
                "render": {"width": 720, "height": 1280, "durationMs": 2000, "hasAudio": False},
                "sourceUnchanged": True,
            }
        )
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", required=True, help="trusted, built decoder image SHA-256 ID")
    parser.add_argument("--job-lease", action="store_true", help="verify JobRunner with TEST_DATABASE_URL")
    parser.add_argument(
        "--distinct-client", action="store_true", help="verify a restricted hosted client UID"
    )
    parser.add_argument(
        "--upload-admission",
        action="store_true",
        help="verify authenticated API uploads with TEST_DATABASE_URL",
    )
    args = parser.parse_args()
    try:
        run_smoke(
            args.image,
            verify_job_lease=args.job_lease,
            verify_distinct_client=args.distinct_client,
            verify_upload_admission=args.upload_admission,
        )
    except SmokeError as error:
        print(f"Decoder smoke failed: {error}", file=sys.stderr)
        return 1
    except (ValueError, OSError, KeyError, TypeError, subprocess.SubprocessError):
        print("Decoder smoke failed: tool, media or bundle error", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
