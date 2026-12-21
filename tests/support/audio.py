"""Small valid audio fixtures shared by API and browser acceptance tests."""

import io
import wave


def make_wav_bytes(duration_ms: int = 800, sample_rate: int = 16000) -> bytes:
    buf = io.BytesIO()
    nframes = int(sample_rate * (duration_ms / 1000.0))
    with wave.open(buf, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(sample_rate)
        wav.writeframes(b"\x01\x00" * nframes)
    return buf.getvalue()
