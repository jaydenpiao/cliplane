import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
SCRIPTS = ROOT / "scripts/decoder"
IMAGE = "sha256:" + "a" * 64
SOCKET_NAMES = ("probe.sock", "analyze.sock", "render.sock")


@unittest.skipUnless(sys.platform == "linux", "The private runner uses Linux Unix sockets")
class RunnerHostTests(unittest.TestCase):
    def setUp(self):
        # The test harness can put TMPDIR on a non-executable tmpfs.
        temporary = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.sockets = self.root / "sockets"
        self.staging = self.root / "staging"
        for root in (self.sockets, self.staging):
            root.mkdir(mode=0o700)

        binaries = self.root / "bin"
        binaries.mkdir()
        self.inspect_log = self.root / "docker.jsonl"
        docker = binaries / "docker"
        docker.write_text(
            f"#!{Path(sys.executable).resolve()}\n"
            "import json, os, sys\n"
            "with open(os.environ['INSPECT_LOG'], 'a') as log:\n"
            "    print(json.dumps([sys.argv[1:], os.getsid(0) == os.getpid(), "
            "os.listdir(os.environ['SOCKET_ROOT'])]), file=log)\n"
            "if sys.argv[1:5] != ['image', 'inspect', '--format', '{{.Id}}']:\n"
            "    sys.exit(1)\n"
            "image = os.environ.get('LOCAL_IMAGE')\n"
            "if image is None:\n"
            "    print(os.environ['INSPECT_LOG'], file=sys.stderr)\n"
            "    sys.exit(1)\n"
            "print(image)\n"
        )
        docker.chmod(0o700)
        self.env = dict(
            os.environ,
            PATH=str(binaries),
            LOCAL_IMAGE=IMAGE,
            INSPECT_LOG=str(self.inspect_log),
            SOCKET_ROOT=str(self.sockets),
            PYTHONDONTWRITEBYTECODE="1",
        )

    def command(self, **overrides):
        options = {
            "--image": IMAGE,
            "--socket-root": str(self.sockets),
            "--staging-root": str(self.staging),
            "--allowed-uid": str(os.geteuid()),
        }
        options.update({f"--{name.replace('_', '-')}": value for name, value in overrides.items()})
        return [
            sys.executable,
            str(SCRIPTS / "runner_host.py"),
            *(argument for option in options.items() for argument in option),
        ]

    @contextmanager
    def running(self, **overrides):
        with subprocess.Popen(
            self.command(**overrides),
            env=self.env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        ) as process:
            try:
                deadline = time.monotonic() + 5
                while not all((self.sockets / name).is_socket() for name in SOCKET_NAMES):
                    if process.poll() is not None:
                        _, error = process.communicate(timeout=1)
                        self.fail(
                            f"runner exited before opening its listeners ({process.returncode}): {error}"
                        )
                    if time.monotonic() >= deadline:
                        self.fail("runner failed to open its listeners")
                    time.sleep(0.02)
                yield process
            finally:
                if process.poll() is None:
                    process.kill()
                    process.communicate(timeout=3)

    def readiness(self):
        result = subprocess.run(
            [
                sys.executable,
                str(SCRIPTS / "runner_readiness.py"),
                "--socket-root",
                str(self.sockets),
                "--runner-uid",
                str(os.geteuid()),
                "--check-probe-client",
            ],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        return result.returncode, json.loads(result.stdout)

    def assert_no_socket_or_staging(self):
        self.assertEqual(list(self.sockets.iterdir()), [])
        self.assertEqual(list(self.staging.iterdir()), [])

    def test_foreground_runner_checks_local_image_and_stops_on_signals(self):
        for stop_signal in (signal.SIGTERM, signal.SIGINT):
            with self.subTest(stop_signal=stop_signal), self.running() as process:
                status, report = self.readiness()
                self.assertEqual(status, 0, report)
                self.assertIs(report["probeClientAuthorizationVerified"], True)
                process.send_signal(stop_signal)
                process.communicate(timeout=3)
                self.assertEqual(process.returncode, 0)
                self.assert_no_socket_or_staging()
        calls = [json.loads(line) for line in self.inspect_log.read_text().splitlines()]
        self.assertEqual(calls, [[["image", "inspect", "--format", "{{.Id}}", IMAGE], True, []]] * 2)

    def test_configured_uid_is_enforced_before_probe_dispatch(self):
        with self.running(allowed_uid=str(os.geteuid() ^ 1)) as process:
            status, report = self.readiness()
            self.assertEqual(status, 2)
            self.assertEqual(report["reasonCodes"], ["probe_client_authorization_unverified"])
            process.terminate()
            process.communicate(timeout=3)
            self.assertEqual(process.returncode, 0)
        self.assert_no_socket_or_staging()

    def test_startup_failure_does_not_bind_or_emit_configuration(self):
        unsafe_staging = self.root / "bad,stage"
        unsafe_staging.mkdir(mode=0o700)
        for case, env, overrides, extra in (
            ("image tag", self.env, {"image": "private-runtime-tag"}, []),
            (
                "image missing",
                {key: value for key, value in self.env.items() if key != "LOCAL_IMAGE"},
                {},
                [],
            ),
            ("wrong local image", self.env | {"LOCAL_IMAGE": "sha256:" + "b" * 64}, {}, []),
            ("missing socket root", self.env, {"socket_root": str(self.root / "missing")}, []),
            ("unsafe staging root", self.env, {"staging_root": str(unsafe_staging)}, []),
            ("invalid uid", self.env, {"allowed_uid": "4294967295"}, []),
            ("unknown flag", self.env, {}, ["--private-runtime-tag"]),
        ):
            with self.subTest(case=case):
                result = subprocess.run(
                    [*self.command(**overrides), *extra],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=False,
                )
                self.assertEqual(result.returncode, 2)
                self.assertNotIn(str(self.root), result.stdout + result.stderr)
                self.assertNotIn("private-runtime-tag", result.stdout + result.stderr)
                self.assert_no_socket_or_staging()

        calls = [json.loads(line) for line in self.inspect_log.read_text().splitlines()]
        self.assertEqual(calls, [[["image", "inspect", "--format", "{{.Id}}", IMAGE], True, []]] * 2)
