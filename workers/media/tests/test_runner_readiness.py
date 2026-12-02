import json
import os
import socket
import struct
import subprocess
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[3] / "scripts/decoder"
sys.path.insert(0, str(SCRIPTS))
from probe_listener import probe_listener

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

    def check(self, root=None, uid=None):
        from runner_readiness import check_runner_readiness

        return check_runner_readiness(
            str(self.root if root is None else root), self.uid if uid is None else uid
        )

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
            self.assert_report(json.loads(result.stdout), "preflight_passed", [])
            for listener in listeners:
                listener.settimeout(1)
                with listener.accept()[0] as connection:
                    connection.settimeout(1)
                    self.assertEqual(connection.recv(1), b"")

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
            for name in SOCKET_NAMES:
                resources.enter_context(probe_listener(self.root / name))
            getsockopt = resources.enter_context(
                patch.object(socket.socket, "getsockopt", return_value=peer_credentials)
            )
            self.assert_report(self.check(), "unsupported", ["unexpected_peer_uid"])
            getsockopt.assert_called_once_with(socket.SOL_SOCKET, socket.SO_PEERCRED, len(peer_credentials))

    def test_invalid_cli_arguments_are_sanitized(self):
        for uid in ("00", "4294967295", "invalid-private-value"):
            with self.subTest(uid=uid):
                result = self.cli("--socket-root", str(self.root), "--runner-uid", uid)
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stderr, "")
                self.assertNotIn(str(self.root), result.stdout)
                self.assertNotIn("invalid-private-value", result.stdout)
                self.assert_report(json.loads(result.stdout), "unsupported", ["invalid_arguments"])
