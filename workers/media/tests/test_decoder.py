import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

MEDIA = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(MEDIA))

import decoder
import pipeline
from artifact_protocol import BundleError, read_bundle


def ffprobe_result(args: list[str], duration: str, *, has_audio: bool) -> subprocess.CompletedProcess:
    streams = [
        {
            "index": 0,
            "codec_type": "video",
            "codec_name": "h264",
            "width": 16,
            "height": 16,
            "avg_frame_rate": "1/1",
        }
    ]
    if has_audio:
        streams.append({"index": 1, "codec_type": "audio", "codec_name": "aac"})
    return subprocess.CompletedProcess(
        args, 0, json.dumps({"streams": streams, "format": {"duration": duration}}), ""
    )


class DecoderTests(unittest.TestCase):
    def test_request_contract(self):
        request = b'{"version":1,"operation":"probe"}'
        self.assertEqual(decoder.read_request(io.BytesIO(request)), {"operation": "probe", "version": 1})
        plan = b'{"version":1,"operation":"render","plan":{"layout":"original"}}'
        self.assertEqual(decoder.read_request(io.BytesIO(plan))["plan"], {"layout": "original"})

        for invalid in (
            b'{"version":true,"operation":"probe"}',
            b'{"version":1.0,"operation":"probe"}',
            b'{"version":2,"operation":"probe"}',
            b'{"version":1,"operation":[]}',
            b'{"version":1,"operation":"unknown"}',
            b'{"version":1,"operation":"probe","source":"elsewhere"}',
            b'{"version":1,"operation":"analyze","outputDir":"elsewhere"}',
            b'{"version":1,"operation":"probe","plan":{}}',
            b'{"version":1,"operation":"render"}',
            b'{"version":1,"operation":"render","plan":[]}',
            request + b"{}",
        ):
            with self.subTest(request=invalid), self.assertRaises(BundleError):
                decoder.read_request(io.BytesIO(invalid))

    def test_request_byte_limit_includes_trailing_whitespace(self):
        request = b'{"version":1,"operation":"probe"}'
        at_limit = request.ljust(1024 * 1024, b" ")
        self.assertEqual(decoder.read_request(io.BytesIO(at_limit))["operation"], "probe")
        stream = io.BytesIO(at_limit + b"  ")
        with self.assertRaises(BundleError):
            decoder.read_request(stream)
        self.assertEqual(stream.tell(), 1024 * 1024 + 1)

    def test_probe_of_original_fixture_returns_bundle_and_removes_scratch(self):
        fixture = MEDIA.parents[1] / "packages" / "test-fixtures" / "nightdrift-original.mp4"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            scratch = root / "work"
            scratch.mkdir()
            output = io.BytesIO()
            with patch.object(decoder, "SOURCE", fixture), patch.object(decoder, "WORK", scratch):
                status = decoder.run_job(io.BytesIO(b'{"version":1,"operation":"probe"}'), output)
            self.assertEqual(status, 0)
            self.assertEqual(list(scratch.iterdir()), [])
            output.seek(0)
            result = read_bundle(output, root / "received", "probe")
            self.assertEqual((result["width"], result["height"], result["durationMs"]), (1280, 720, 24000))
            self.assertTrue(result["hasAudio"])

    def test_cli_failure_outputs_only_a_generic_diagnostic(self):
        result = subprocess.run(
            [sys.executable, "-B", str(MEDIA / "decoder.py")],
            input=b'{"version":1,"operation":"probe","source":"private-recording.mp4"}',
            capture_output=True,
            check=False,
            timeout=5,
        )
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, b"")
        self.assertEqual(result.stderr, b"decoder_failed\n")

    def test_cli_reserves_input_rejection_for_probe_of_unsupported_media(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            invalid = root / "source"
            invalid.write_bytes(b"not a supported media container")
            scratch = root / "work"
            scratch.mkdir()
            for operation, source, status, stderr in (
                ("probe", invalid, 65, b""),
                ("analyze", invalid, 1, b"decoder_failed\n"),
                ("probe", root / "missing", 1, b"decoder_failed\n"),
            ):
                with self.subTest(operation=operation, source=source.name):
                    result = subprocess.run(
                        [
                            sys.executable,
                            "-B",
                            "-c",
                            (
                                "import sys\n"
                                "from pathlib import Path\n"
                                "import decoder\n"
                                "decoder.SOURCE = Path(sys.argv.pop(1))\n"
                                "decoder.WORK = Path(sys.argv.pop(1))\n"
                                "sys.exit(decoder.main())\n"
                            ),
                            str(source),
                            str(scratch),
                        ],
                        cwd=MEDIA,
                        input=json.dumps({"version": 1, "operation": operation}).encode("utf-8"),
                        capture_output=True,
                        check=False,
                        timeout=5,
                    )
                    self.assertEqual(result.returncode, status)
                    self.assertEqual(result.stdout, b"")
                    self.assertEqual(result.stderr, stderr)
                    self.assertEqual(list(scratch.iterdir()), [])

    def test_isolated_probe_accepts_exact_audio_boundary_and_skips_budget_without_audio(self):
        # Mono s16le at 8 kHz uses 16 bytes per ms. 4,194,048 ms leaves 4 KiB for WAV overhead.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source"
            source.touch()
            for duration, has_audio, duration_ms in (("4194.048", True, 4194048), ("4200", False, 4200000)):
                with (
                    self.subTest(duration=duration, has_audio=has_audio),
                    patch.object(decoder, "SOURCE", source),
                    patch.object(decoder, "WORK", root),
                    patch.object(
                        pipeline, "run", return_value=ffprobe_result([], duration, has_audio=has_audio)
                    ),
                ):
                    output = io.BytesIO()
                    status = decoder.run_job(io.BytesIO(b'{"version":1,"operation":"probe"}'), output)
                    self.assertEqual(status, 0)
                    self.assertEqual(list(root.iterdir()), [source])
                    output.seek(0)
                    result = read_bundle(output, root / "received", "probe")
                    self.assertEqual(result["durationMs"], duration_ms)
                    self.assertIs(result["hasAudio"], has_audio)
                    (root / "received").rmdir()

    def test_isolated_decoder_reports_audio_over_budget_as_unavailable_before_ffmpeg(self):
        def run_probe_only(args: list[str], **_kwargs):
            commands.append(args[0])
            if args[0] != "ffprobe":
                raise AssertionError("Isolated analysis started FFmpeg for over-budget audio")
            return ffprobe_result(args, "4194.049", has_audio=True)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source"
            source.touch()
            for operation in ("probe", "analyze"):
                commands: list[str] = []
                stdin = io.BytesIO(json.dumps({"version": 1, "operation": operation}).encode())
                stdout = io.BytesIO()
                stderr = io.StringIO()
                with (
                    self.subTest(operation=operation),
                    patch.object(decoder, "SOURCE", source),
                    patch.object(decoder, "WORK", root),
                    patch.object(pipeline, "run", side_effect=run_probe_only),
                    patch.object(sys, "argv", ["decoder.py"]),
                    patch.object(sys, "stdin", SimpleNamespace(buffer=stdin)),
                    patch.object(sys, "stdout", SimpleNamespace(buffer=stdout)),
                    redirect_stderr(stderr),
                ):
                    self.assertEqual(decoder.main(), 1)
                    self.assertEqual(stdout.getvalue(), b"")
                    self.assertEqual(stderr.getvalue(), "decoder_failed\n")
                    self.assertEqual(commands, ["ffprobe"])
                    self.assertEqual(list(root.iterdir()), [source])

    def test_native_probe_and_analysis_keep_their_audio_duration_range(self):
        class StartedProxy(Exception):
            pass

        def run_until_proxy(args: list[str], **_kwargs):
            if args[0] == "ffmpeg":
                raise StartedProxy
            return ffprobe_result(args, "4200", has_audio=True)

        with tempfile.TemporaryDirectory() as tmp, patch.object(pipeline, "run", side_effect=run_until_proxy):
            root = Path(tmp)
            source = root / "source"
            source.touch()
            self.assertEqual(pipeline.probe(source)["durationMs"], 4200000)
            with self.assertRaises(StartedProxy):
                pipeline.analyze(source, root / "analysis")
