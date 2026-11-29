"""Measure the analysis scratch at bundle emission in the owned smoke container."""

import json
import os
import resource
import sys
from pathlib import Path
from typing import BinaryIO

sys.path.insert(0, "/decoder")
import decoder

write_bundle = decoder.write_bundle


def write_measured_bundle(stream: BinaryIO, operation: str, result: dict, output_dir: Path) -> None:
    if operation != "analyze":
        raise ValueError("expected the analysis workload")
    scratch = os.statvfs(decoder.WORK)
    measurements = {
        "wavBytes": (output_dir / "analysis.wav").stat().st_size,
        "scratchUsedBytes": (scratch.f_blocks - scratch.f_bfree) * scratch.f_frsize,
        "scratchCapacityBytes": scratch.f_blocks * scratch.f_frsize,
        "fileLimitBytes": resource.getrlimit(resource.RLIMIT_FSIZE)[0],
    }
    if any(value <= 0 for value in measurements.values()):
        raise ValueError("invalid analysis workload measurement")
    report = (json.dumps(measurements, separators=(",", ":")) + "\n").encode("utf-8")
    if stream.write(report) != len(report):
        raise ValueError("incomplete analysis workload report")
    write_bundle(stream, operation, result, output_dir)


if __name__ == "__main__":
    decoder.write_bundle = write_measured_bundle
    sys.exit(decoder.main())
