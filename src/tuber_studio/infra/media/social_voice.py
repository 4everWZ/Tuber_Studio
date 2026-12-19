"""Short audio messages only. No media paths, network inputs or durable files."""

import hashlib
import io
import subprocess
import sys
import wave
from pathlib import Path

from ...core.social import MAX_SOCIAL_VOICE_BYTES, MAX_SOCIAL_VOICE_MS, SOCIAL_VOICE_SPEED, SocialVoice

_RATE = 24000
_MAX_PCM = MAX_SOCIAL_VOICE_MS * _RATE * 2 // 1000
_WORKER = Path(__file__).with_name("silk_worker.py")


def _convert(command, data):
    try:
        result = subprocess.run(
            command,
            input=data,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=True,
            timeout=12,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        raise ValueError("语音编解码失败，请检查音频和运行环境") from None
    if not result.stdout:
        raise ValueError("语音内容为空")
    return result.stdout


def _silk(operation, data):
    return _convert([sys.executable, "-I", str(_WORKER), operation, str(_MAX_PCM)], data)


def _validate_silk(data):
    raw = data.removeprefix(b"\x02")
    if not raw.startswith(b"#!SILK_V3"):
        raise ValueError("语音格式无效")
    cursor = 9
    frames = 0
    while cursor + 2 <= len(raw):
        size = int.from_bytes(raw[cursor : cursor + 2], "little")
        cursor += 2
        if size == 65535 and cursor == len(raw):
            break
        if not 0 < size <= 1250:
            raise ValueError("语音帧损坏")
        frames += 1
        cursor += size
    if cursor != len(raw) or not 0 < frames * 20 <= MAX_SOCIAL_VOICE_MS:
        raise ValueError("语音超长或不完整")


def _pcm(data, *, tempo=1.0):
    if data.removeprefix(b"\x02").startswith(b"#!SILK_V3"):
        _validate_silk(data)
        audio = _silk("decode", data)
    else:
        if data.startswith(b"RIFF") and data[8:12] == b"WAVE":
            fmt = "wav"
        elif data.startswith(b"OggS"):
            fmt = "ogg"
        elif data.startswith(b"#!AMR"):
            fmt = "amr"
        elif data.startswith(b"ID3") or (len(data) >= 2 and data[0] == 255 and data[1] & 224 == 224):
            fmt = "mp3"
        else:
            raise ValueError("暂不支持该语音格式")
        # Decode slightly past the limit so an overlong clip is rejected, never truncated and sent.
        audio = _convert(
            [
                "ffmpeg",
                "-v",
                "error",
                "-xerror",
                "-nostdin",
                "-protocol_whitelist",
                "pipe",
                "-f",
                fmt,
                "-i",
                "pipe:0",
                "-map",
                "0:a:0",
                "-t",
                str(MAX_SOCIAL_VOICE_MS / 1000 + 1),
                "-af",
                f"atempo={tempo}" if tempo != 1 else "anull",
                "-ac",
                "1",
                "-ar",
                str(_RATE),
                "-f",
                "s16le",
                "pipe:1",
            ],
            data,
        )
    if len(audio) > _MAX_PCM or len(audio) % 2:
        raise ValueError("语音超长或不完整")
    if not audio.strip(b"\0"):
        raise ValueError("语音没有声音")
    return audio


def _wav(pcm):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as writer:
        writer.setparams((1, 2, _RATE, 0, "NONE", "PCM"))
        writer.writeframes(pcm)
    return buf.getvalue()


def for_transcription(data: bytes) -> tuple[bytes, int]:
    if not 0 < len(data) <= MAX_SOCIAL_VOICE_BYTES:
        raise ValueError("语音文件为空或过大")
    audio = _pcm(data)
    return _wav(audio), max(1, round(len(audio) * 500 / _RATE))


def encode_voice(wav: bytes, codec: str) -> SocialVoice:
    if not wav.startswith(b"RIFF") or wav[8:12] != b"WAVE":
        raise ValueError("配音未返回 WAV")
    pcm = _pcm(wav, tempo=SOCIAL_VOICE_SPEED)
    if codec == "silk":
        frame = _RATE * 2 // 50
        pcm += bytes(-len(pcm) % frame)
        data = _silk("encode", pcm)
        _validate_silk(data)
    elif codec == "wav":
        data = _wav(pcm)
    elif codec == "mp3":
        data = _convert(
            [
                "ffmpeg",
                "-v",
                "error",
                "-nostdin",
                "-protocol_whitelist",
                "pipe",
                "-f",
                "wav",
                "-i",
                "pipe:0",
                "-f",
                "mp3",
                "pipe:1",
            ],
            _wav(pcm),
        )
    else:
        raise ValueError("未支持该渠道语音格式")
    return SocialVoice(
        codec=codec,
        content=data,
        duration_ms=max(1, round(len(pcm) * 500 / _RATE)),
        sha256=hashlib.sha256(data).hexdigest(),
    )
