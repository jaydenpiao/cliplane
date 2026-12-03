import json
import os
import socket
import struct
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from pathlib import Path
from threading import Event
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
SCRIPTS = ROOT / "scripts/decoder"
sys.path.insert(0, str(ROOT / "workers/media"))
sys.path.insert(0, str(SCRIPTS))
from probe_listener import probe_listener
from runner_service import serve_runner

SOCKET_NAMES = ("probe.sock", "analyze.sock", "render.sock")


@unittest.skipUnless(sys.platform == "linux", "Runner readiness uses Linux peer credentials")
class RunnerReadinessTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve() / "sockets"
        self.root.mkdir(mode=0o700)
        self.root.chmod(0o710)
        self.uid = os.geteuid()

    def cli(self, *args):
        return subprocess.run(
            [sys.executable, str(SCRIPTS / "runner_readiness.py"), *args],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )

    def check(self, root=None, uid=None, **options):
        from runner_readiness import check_runner_readiness

        return check_runner_readiness(
            str(self.root if root is None else root), self.uid if uid is None else uid, **options
        )

    def assert_authorization_unverified(self, report):
        self.assert_report(report, "unsupported", ["probe_client_authorization_unverified"])
        self.assertEqual(report["endpoint"], "probe.sock")
        self.assertNotIn("probeClientAuthorizationVerified", report)

    @contextmanager
    def runner(self, allowed_uid):
        staging = self.root.with_name("staging")
        staging.mkdir(mode=0o700)
        stop = Event()
        ready = Event()
        decoder_calls = []

        def unexpected_decode(*args):
            decoder_calls.append(args)
            raise AssertionError("the preflight dispatched a decoder")

        with ThreadPoolExecutor(max_workers=1) as executor:
            task = executor.submit(
                serve_runner,
                self.root,
                staging,
                allowed_uid,
                execute_probe=unexpected_decode,
                execute_analysis=unexpected_decode,
                execute_render=unexpected_decode,
                stop=stop,
                ready=ready,
            )
            try:
                self.assertTrue(ready.wait(timeout=2), "runner did not become ready")
                yield
            finally:
                stop.set()
                task.result(timeout=2)
        self.assertEqual(decoder_calls, [])
        self.assertEqual(list(staging.iterdir()), [])

    def assert_report(self, report, verdict, reasons):
        self.assertEqual(report["schemaVersion"], 1)
        self.assertEqual(report["phase"], "runner-socket-preflight")
        self.assertEqual(report["verdict"], verdict)
        self.assertIs(report["decoderIsolationQualified"], False)
        self.assertEqual(report["reasonCodes"], reasons)

    def test_cli_connects_to_all_fixed_listeners_without_sending_bytes(self):
        with ExitStack() as resources:
            listeners = [resources.enter_context(probe_listener(self.root / name)) for name in SOCKET_NAMES]
            result = self.cli("--socket-root", str(self.root), "--runner-uid", str(self.uid))
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stderr, "")
            report = json.loads(result.stdout)
            self.assert_report(report, "preflight_passed", [])
            self.assertNotIn("probeClientAuthorizationVerified", report)
            for listener in listeners:
                listener.settimeout(1)
                with listener.accept()[0] as connection:
                    connection.settimeout(1)
                    self.assertEqual(connection.recv(1), b"")

    def test_cli_verifies_the_authorized_client_without_staging_media(self):
        with self.runner(allowed_uid=self.uid):
            result = self.cli(
                "--socket-root", str(self.root), "--runner-uid", str(self.uid), "--check-probe-client"
            )
            self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
            self.assertEqual(result.stderr, "")
            report = json.loads(result.stdout)
            self.assert_report(report, "preflight_passed", [])
            self.assertIs(report["probeClientAuthorizationVerified"], True)

    def test_cli_reports_unverified_when_runner_refuses_the_real_client_uid(self):
        with self.runner(allowed_uid=self.uid ^ 1):
            result = self.cli(
                "--socket-root", str(self.root), "--runner-uid", str(self.uid), "--check-probe-client"
            )
            self.assertEqual(result.returncode, 2)
            self.assertEqual(result.stderr, "")
            self.assertNotIn(str(self.root), result.stdout)
            self.assert_authorization_unverified(json.loads(result.stdout))

    def test_opt_in_requires_the_exact_framed_response_and_eof(self):
        payload = b'{"status":"invalid_request"}'
        frame = len(payload).to_bytes(4, "big") + payload

        def reply(listener, data, release):
            listener.settimeout(2)
            with listener.accept()[0] as peer:
                peer.settimeout(2)
                with peer.makefile("rb") as stream:
                    self.assertEqual(stream.read(5), b"\x00\x00\x00\x00")
                peer.sendall(data)
                if release is not None:
                    release.wait(timeout=2.5)

        for case, response in (
            ("exact", frame),
            ("absent", b""),
            ("truncated", frame[:-1]),
            ("wrong status", frame.replace(b"invalid_request", b"unexpected_val!")),
            ("extra byte", frame + b"x"),
            ("missing EOF", frame),
        ):
            with self.subTest(case=case), ExitStack() as resources:
                for name in SOCKET_NAMES:
                    listener = resources.enter_context(probe_listener(self.root / name))
                    if name == "probe.sock":
                        probe = listener
                release = Event() if case == "missing EOF" else None
                executor = resources.enter_context(ThreadPoolExecutor(max_workers=1))
                task = executor.submit(reply, probe, response, release)
                try:
                    report = self.check(check_probe_client=True)
                finally:
                    if release is not None:
                        release.set()
                task.result(timeout=3)
                if case == "exact":
                    self.assert_report(report, "preflight_passed", [])
                    self.assertIs(report["probeClientAuthorizationVerified"], True)
                else:
                    self.assert_authorization_unverified(report)

    def test_rejects_noncanonical_socket_root(self):
        alias = self.root.with_name("alias")
        alias.symlink_to(self.root, target_is_directory=True)
        for root in (alias, f"{alias}/../sockets", "relative", f"{self.root}/"):
            with self.subTest(root=root):
                self.assert_report(self.check(root=root), "unsupported", ["invalid_socket_root"])

    def test_rejects_wrong_root_owner_or_unrestricted_root(self):
        self.assert_report(self.check(uid=self.uid ^ 1), "unsupported", ["invalid_socket_root"])
        for mode in (0o720, 0o701):
            with self.subTest(mode=oct(mode)):
                self.root.chmod(mode)
                self.assert_report(self.check(), "unsupported", ["invalid_socket_root"])

    def test_rejects_broad_socket_permissions(self):
        endpoint = self.root / "probe.sock"
        with probe_listener(endpoint):
            endpoint.chmod(0o666)
            self.assert_report(self.check(), "unsupported", ["invalid_socket_endpoint"])

    def test_rejects_regular_or_linked_endpoint_without_changing_it(self):
        endpoint = self.root / "probe.sock"
        endpoint.write_bytes(b"original")
        endpoint.chmod(0o660)
        self.assert_report(self.check(), "unsupported", ["invalid_socket_endpoint"])
        self.assertEqual(endpoint.read_bytes(), b"original")
        endpoint.unlink()
        target = self.root / "target.sock"
        with probe_listener(target):
            endpoint.symlink_to(target)
            self.assert_report(self.check(), "unsupported", ["invalid_socket_endpoint"])
            self.assertEqual(endpoint.readlink(), target)

    def test_rejects_socket_with_no_live_listener(self):
        endpoint = self.root / "probe.sock"
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(str(endpoint))
            endpoint.chmod(0o660)
        with probe_listener(self.root / "analyze.sock"), probe_listener(self.root / "render.sock"):
            self.assert_report(self.check(), "unsupported", ["socket_unavailable"])
        self.assertTrue(endpoint.is_socket())

    def test_rejects_a_live_peer_uid_that_differs_from_the_file_owner(self):
        peer_credentials = struct.pack("=iII", os.getpid(), self.uid ^ 1, os.getegid())
        with ExitStack() as resources:
            probe, *_ = [resources.enter_context(probe_listener(self.root / name)) for name in SOCKET_NAMES]
            probe.settimeout(1)
            for options in ({}, {"check_probe_client": True}):
                with (
                    self.subTest(options=options),
                    patch.object(socket.socket, "getsockopt", return_value=peer_credentials) as getsockopt,
                ):
                    self.assert_report(self.check(**options), "unsupported", ["unexpected_peer_uid"])
                    getsockopt.assert_called_once_with(
                        socket.SOL_SOCKET, socket.SO_PEERCRED, len(peer_credentials)
                    )
                    with probe.accept()[0] as connection:
                        connection.settimeout(1)
                        self.assertEqual(connection.recv(1), b"")

    def test_invalid_cli_arguments_are_sanitized(self):
        for uid in ("00", "4294967295", "invalid-private-value"):
            with self.subTest(uid=uid):
                result = self.cli("--socket-root", str(self.root), "--runner-uid", uid)
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stderr, "")
                self.assertNotIn(str(self.root), result.stdout)
                self.assertNotIn("invalid-private-value", result.stdout)
                self.assert_report(json.loads(result.stdout), "unsupported", ["invalid_arguments"])
