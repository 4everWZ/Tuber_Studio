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


BROWSER_SOURCE = """
Object.defineProperty(navigator.mediaDevices, "getDisplayMedia", {value: async () => {
    const canvas = document.createElement("canvas");
    canvas.width = 480; canvas.height = 270;
    const ctx = canvas.getContext("2d");
    let frames = 0;
    window.testFrame = 0;
    function draw() {
        ctx.fillStyle = "#255897"; ctx.fillRect(0, 0, 480, 270);
        ctx.fillStyle = "#fff"; ctx.fillRect(frames % 440, 80, 36, 55);
        window.testFrame = ++frames;
        requestAnimationFrame(draw);
    }
    draw();
    const stream = canvas.captureStream(25);
    const track = stream.getVideoTracks()[0];
    const settings = track.getSettings.bind(track);
    track.getSettings = () => ({ ...settings(), displaySurface:"browser" });
    const audio = new AudioContext();
    await audio.resume();
    const sink = audio.createMediaStreamDestination();
    const source = audio.createOscillator();
    source.connect(sink); source.start();
    stream.addTrack(sink.stream.getAudioTracks()[0]);
    window.fixture = {canvas, audio, source};
    window.testStart = performance.now();
    return stream;
}});
"""
