"""PCM WAV budget for the isolated decoder's analysis."""

ANALYSIS_PCM_SAMPLE_RATE = 8000
# Matches the isolated runner's RLIMIT_FSIZE. The kernel enforces the actual cap.
PCM_FILE_LIMIT_BYTES = 64 << 20


def require_analysis_audio_budget(metadata: dict, pcm_file_limit_bytes: int) -> None:
    # Round up samples and reserve 4 KiB for the WAV header. PCM is mono s16le.
    samples = (metadata["durationMs"] * ANALYSIS_PCM_SAMPLE_RATE + 999) // 1000
    if metadata["hasAudio"] and samples * 2 + 4096 > pcm_file_limit_bytes:
        raise ValueError("Projected analysis WAV exceeds the isolated file budget")
