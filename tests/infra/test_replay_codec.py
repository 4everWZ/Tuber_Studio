"""Real media assertions. No platform, microphone, camera, or inference access."""

import asyncio
import shutil
import subprocess
from array import array
from pathlib import Path

import pytest

from tests.support.replay_media import media, streamed
from tuber_studio.infra.media.replay_codec import ReplayCodec

pytestmark = pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="录播验收需要 FFmpeg 与 ffprobe"
)


def sound(path: Path) -> array:
    return array("h", media("-i", path, "-map", "0:a", "-ac", "1", "-ar", "8000", "-f", "s16le", "-"))


def first_tone_ms(samples: array) -> float:
    return next(index for index, sample in enumerate(samples) if abs(sample) >= 1000) / 8


async def test_live_webm_without_duration_retains_real_audio_onset(tmp_path):
    source = streamed(tmp_path / "实录.webm", delay_ms=240)
    metadata = subprocess.check_output(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "compact",
            source,
        ]
    )
    assert b"duration=N/A" in metadata
    codec = ReplayCodec()
    original = await codec.probe(source)
    assert (original.video_codec, original.audio_codec) == ("vp8", "opus")
    assert original.duration_ms == pytest.approx(2000, abs=30)
    output = tmp_path / "回放.mp4"
    result = await codec.compress(source, output)
    assert (result.video_codec, result.audio_codec) == ("h264", "aac")
    assert result.duration_ms == pytest.approx(original.duration_ms, abs=25)
    assert result.size_bytes == output.stat().st_size <= codec.estimate_bytes(original.duration_ms)
    assert first_tone_ms(sound(output)) == pytest.approx(240, abs=20)
    assert source.exists()


async def test_excerpt_keeps_original_picture_and_audio_on_one_clock_across_segments(tmp_path):
    codec = ReplayCodec()
    red, blue = tmp_path / "red.mp4", tmp_path / "blue.mp4"
    media(
        "-f",
        "lavfi",
        "-i",
        "color=red:s=320x180:r=25:d=2",
        "-f",
        "lavfi",
        "-i",
        "anullsrc=r=48000:cl=stereo:d=2",
        "-c:v",
        "libx264",
        "-c:a",
        "aac",
        red,
    )
    await codec.compress(streamed(tmp_path / "small.webm", delay_ms=240), blue)
    output = tmp_path / "选段.mp4"
    result = await codec.extract([(red, 1400, 2000), (blue, 0, 700)], output)
    assert result.duration_ms == pytest.approx(1300, abs=25)
    assert (result.width, result.height) == (320, 180)
    colors = media("-i", output, "-vf", "fps=100,scale=1:1,format=rgb24", "-f", "rawvideo", "-")
    assert colors[0] > 200 and colors[2] < 15
    first_blue = next(i for i, value in enumerate(colors[2::3]) if value > 200)
    samples = sound(output)
    assert first_blue * 10 == pytest.approx(600, abs=20)
    assert first_tone_ms(samples) == pytest.approx(600 + 240, abs=25)
    # Decode a region after the cut. Count positive crossings of the original 880 Hz tone.
    tone = samples[8000:9600]
    crossings = sum(a <= 0 < b for a, b in zip(tone, tone[1:]))
    assert crossings == pytest.approx(176, abs=3)
    red.unlink()
    blue.unlink()
    recut = tmp_path / "再次剪辑.mp4"
    assert (await codec.extract([(output, 700, 1150)], recut)).duration_ms == pytest.approx(450, abs=25)
    assert first_tone_ms(sound(recut)) == pytest.approx(140, abs=25)


async def test_invalid_parts_do_not_create_partial_output_or_overwrite_recordings(tmp_path):
    codec = ReplayCodec()
    source = streamed(tmp_path / "source.webm")
    target = tmp_path / "clip.mp4"
    invalid = tmp_path / "broken.webm"
    invalid.write_bytes(source.read_bytes()[:128])
    with pytest.raises(ValueError):
        await codec.compress(invalid, target)
    playlist = tmp_path / "playlist.mp4"
    playlist.write_text("#EXTM3U\nhttps://example.invalid/video.mp4\n")
    with pytest.raises(ValueError, match="文件头"):
        await codec.probe(playlist)
    silent = tmp_path / "silent.mp4"
    media("-f", "lavfi", "-i", "color=black:s=128x72:d=1", "-c:v", "libx264", silent)
    with pytest.raises(ValueError, match="原声"):
        await codec.compress(silent, target)
    for parts in (
        [],
        [(source, -1, 10)],
        [(source, 20, 10)],
        [(source, 0, 5000)],
        [(source, 0, 400), (tmp_path / "lost.mp4", 0, 50)],
    ):
        with pytest.raises(ValueError):
            await codec.extract(parts, target)
    assert not target.exists()
    target.write_bytes(b"owned")
    with pytest.raises(ValueError, match="覆盖"):
        await codec.compress(source, target)
    assert target.read_bytes() == b"owned"
    assert not list(tmp_path.glob("*.part"))


async def test_cut_inside_held_picture_keeps_the_last_presented_frame(tmp_path):
    source = tmp_path / "held.mp4"
    media(
        "-f",
        "lavfi",
        "-i",
        "color=red:s=160x90:r=25:d=0.04",
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=500:duration=2",
        "-c:v",
        "libx264",
        "-c:a",
        "aac",
        source,
    )
    output = tmp_path / "cut.mp4"
    result = await ReplayCodec().extract([(source, 800, 1800)], output)
    assert result.duration_ms == 1000
    frame = media("-i", output, "-vf", "scale=1:1,format=rgb24", "-frames:v", "1", "-f", "rawvideo", "-")
    assert frame[0] > 200 and frame[2] < 15
    assert first_tone_ms(sound(output)) < 5


async def test_cancel_reaps_only_its_encoder_and_staging_file(tmp_path, monkeypatch):
    codec = ReplayCodec()
    source = streamed(tmp_path / "source.webm")
    output = tmp_path / "recording.mp4"
    unrelated = tmp_path / ".replay-unrelated.part"
    unrelated.write_bytes(b"preserve")
    children = []
    encoding = asyncio.Event()
    popen = subprocess.Popen

    def spawn(argv, **kwargs):
        if Path(argv[0]).stem != "ffmpeg":
            return popen(argv, **kwargs)
        child = popen([argv[0], "-re", *argv[1:]], **kwargs)
        children.append(child)
        encoding.set()
        return child

    monkeypatch.setattr(subprocess, "Popen", spawn)
    job = asyncio.create_task(codec.compress(source, output))
    await asyncio.wait_for(encoding.wait(), timeout=5)
    job.cancel()
    with pytest.raises(asyncio.CancelledError):
        await job
    assert children[0].returncode is not None
    assert set(tmp_path.iterdir()) == {source, unrelated}
