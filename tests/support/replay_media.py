"""Small real recordings for isolated replay tests."""

import subprocess
from pathlib import Path


def media(*args: str | Path) -> bytes:
    return subprocess.check_output(["ffmpeg", "-nostdin", "-v", "error", *args])


def streamed(path: Path, *, delay_ms: int = 0) -> Path:
    # Like MediaRecorder, live WebM has no finalized SeekHead or duration.
    media(
        "-f",
        "lavfi",
        "-i",
        "color=blue:s=160x90:r=25:d=2",
        "-itsoffset",
        str(delay_ms / 1000),
        "-f",
        "lavfi",
        "-i",
        f"sine=frequency=880:duration={2 - delay_ms / 1000}",
        "-c:v",
        "libvpx",
        "-deadline",
        "realtime",
        "-c:a",
        "libopus",
        "-live",
        "1",
        path,
    )
    return path
