import json
import subprocess
import sys
import unittest
from pathlib import Path

MEDIA = Path(__file__).resolve().parents[1]


class DurationPreflightTests(unittest.TestCase):
    def run_preflight(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-B", str(MEDIA / "duration_preflight.py"), *args],
            env={"PATH": "", "MEDIA_TIMEOUT_SECONDS": "not-a-timeout"},
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )

    def test_exact_audio_budget_boundary_passes(self):
        result = self.run_preflight("--max-duration-ms", "4194048")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertEqual(
            json.loads(result.stdout),
            {
                "schemaVersion": 1,
                "phase": "duration-profile-preflight",
                "verdict": "preflight_passed",
                "decoderIsolationQualified": False,
                "pcmFileLimitBytes": 67108864,
                "reasonCodes": [],
                "requestedMaxDurationMs": 4194048,
            },
        )

    def test_larger_durations_exceed_the_wav_budget(self):
        for duration_ms in (4194049, 43200000, 9007199254740991):
            with self.subTest(duration_ms=duration_ms):
                result = self.run_preflight("--max-duration-ms", str(duration_ms))
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertEqual(result.stderr, "")
                self.assertEqual(
                    json.loads(result.stdout),
                    {
                        "schemaVersion": 1,
                        "phase": "duration-profile-preflight",
                        "verdict": "unsupported",
                        "decoderIsolationQualified": False,
                        "pcmFileLimitBytes": 67108864,
                        "reasonCodes": ["duration_exceeds_audio_budget"],
                        "requestedMaxDurationMs": duration_ms,
                    },
                )

    def test_malformed_arguments_are_refused_without_echoing_input(self):
        malformed_values = (
            "-1",
            "+1",
            "0",
            "01",
            "1.0",
            "1e3",
            "1_000",
            " 1",
            "1\n",
            "１",
            "9007199254740992",
            "private-input.mp4",
            "9" * 4500,
        )
        malformed_args = [
            (),
            ("--max-duration-ms",),
            ("--max-duration-ms", "1", "unexpected-argument"),
            ("--max-upload-bytes", "1"),
        ]
        malformed_args.extend(("--max-duration-ms", value) for value in malformed_values)
        for args in malformed_args:
            with self.subTest(args=tuple(arg[:30] for arg in args)):
                result = self.run_preflight(*args)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertEqual(result.stderr, "")
                self.assertEqual(
                    json.loads(result.stdout),
                    {
                        "schemaVersion": 1,
                        "phase": "duration-profile-preflight",
                        "verdict": "unsupported",
                        "decoderIsolationQualified": False,
                        "pcmFileLimitBytes": 67108864,
                        "reasonCodes": ["invalid_arguments"],
                    },
                )
