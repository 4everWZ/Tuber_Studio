"""PCM frame alignment shared by narration and original production tracks."""

import asyncio
import io
import subprocess
import wave


def _read_wav_pcm(wav_bytes: bytes) -> tuple[tuple[int, int, int], bytes, float]:
    with wave.open(io.BytesIO(wav_bytes), "rb") as r:
        p, pcm = r.getparams(), r.readframes(r.getnframes())
        if p.nframes <= 0 or len(pcm) != p.nframes * p.nchannels * p.sampwidth:
            raise ValueError("合成音频帧长度无效或被截断")
        return (p.nchannels, p.sampwidth, p.framerate), pcm, p.nframes / float(p.framerate)


def _concat_wav_pcm(spec: tuple[int, int, int], chunks: list[bytes]) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setparams((spec[0], spec[1], spec[2], 0, "NONE", "not compressed"))
        for pcm in chunks:
            w.writeframes(pcm)
    return buf.getvalue()


def _silence_pcm_for_frames(spec: tuple[int, int, int], frames: int, fps: int) -> bytes:
    return (
        b""
        if (frames <= 0 or fps <= 0)
        else b"\x00" * (max(0, int(round((frames / float(fps)) * spec[2]))) * spec[0] * spec[1])
    )


def _pad_pcm_to_frames(spec: tuple[int, int, int], pcm: bytes, target_frames: int, fps: int) -> bytes:
    if target_frames <= 0 or fps <= 0:
        return pcm
    target_bytes = int(round((target_frames / float(fps)) * spec[2])) * spec[0] * spec[1]
    return pcm + b"\x00" * (target_bytes - len(pcm)) if len(pcm) < target_bytes else pcm


ORIGINAL_SPEC = (2, 2, 48000)


async def narration_tempo(wav: bytes, speed: float) -> bytes:
    """Apply pitch-preserving tempo to synthesized narration before frame alignment."""
    if speed == 1.0:
        return wav
    spec, _, _ = _read_wav_pcm(wav)
    try:
        result = await asyncio.to_thread(
            subprocess.run,
            [
                "ffmpeg", "-nostdin", "-v", "error", "-xerror", "-f", "wav", "-i", "pipe:0",
                "-af", f"atempo={speed}", "-f", "s16le", "pipe:1",
            ],
            input=wav,
            capture_output=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except OSError as exc:
        raise ValueError("讲述配音变速需要可用的 FFmpeg") from exc
    if result.returncode or not result.stdout:
        raise ValueError("讲述配音变速失败")
    return _concat_wav_pcm((spec[0], 2, spec[2]), [result.stdout])


async def stereo_pcm(*, path=None, wav=None):
    """Use the replay codec's stereo format for both voices and cuts in a mixed project."""
    source = (
        ["-protocol_whitelist", "file", "-f", "mov", "-i", str(path)]
        if path
        else ["-f", "wav", "-i", "pipe:0"]
    )
    result = await asyncio.to_thread(
        subprocess.run,
        [
            "ffmpeg",
            "-nostdin",
            "-v",
            "error",
            "-xerror",
            *source,
            "-map",
            "0:a:0",
            "-ac",
            "2",
            "-ar",
            "48000",
            "-f",
            "s16le",
            "pipe:1",
        ],
        input=wav,
        capture_output=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if result.returncode or not result.stdout:
        raise ValueError("原声或讲述音轨解码失败")
    return result.stdout
