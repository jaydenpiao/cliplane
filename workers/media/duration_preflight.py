"""Check an explicit source duration against the isolated analysis WAV budget."""

import json
import re
import sys

from analysis_audio_budget import PCM_FILE_LIMIT_BYTES, require_analysis_audio_budget

MAX_SAFE_INTEGER = (1 << 53) - 1


def parse_duration_ms(argv: list[str]) -> int | None:
    if len(argv) != 2 or argv[0] != "--max-duration-ms" or not re.fullmatch(r"[1-9][0-9]{0,15}", argv[1]):
        return None
    duration_ms = int(argv[1])
    return duration_ms if duration_ms <= MAX_SAFE_INTEGER else None


def main(argv: list[str]) -> int:
    duration_ms = parse_duration_ms(argv)
    reason_codes = []
    if duration_ms is None:
        reason_codes.append("invalid_arguments")
    else:
        try:
            require_analysis_audio_budget({"durationMs": duration_ms, "hasAudio": True}, PCM_FILE_LIMIT_BYTES)
        except ValueError:
            reason_codes.append("duration_exceeds_audio_budget")

    report: dict[str, object] = {
        "schemaVersion": 1,
        "phase": "duration-profile-preflight",
        "verdict": "unsupported" if reason_codes else "preflight_passed",
        "decoderIsolationQualified": False,
        "pcmFileLimitBytes": PCM_FILE_LIMIT_BYTES,
        "reasonCodes": reason_codes,
    }
    if duration_ms is not None:
        report["requestedMaxDurationMs"] = duration_ms
    print(json.dumps(report))
    return 2 if reason_codes else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
