"""Native QQ voice attachments from authenticated dispatches only."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from urllib.parse import urlsplit

from tuber_studio.core.social import MAX_SOCIAL_VOICE_BYTES, VoiceInput

from ..social_http import download_media, required

# The direct binary upload endpoint limits the
# request to 5M; allow room for base64 encoding under that bound.
VOICE_UPLOAD_BYTES = 3_500_000
_CDN_HOSTS = frozenset({"qqbot.ugcimg.cn", "multimedia.nt.qq.com.cn"})


def _cdn_url(value) -> str:
    if not isinstance(value, str) or len(value) > 8192:
        return ""
    if value.startswith("//"):
        value = "https:" + value
    if "\\" in value or any(ord(char) <= 32 for char in value):
        return ""
    try:
        parsed = urlsplit(value)
        if parsed.scheme != "https" or parsed.netloc not in _CDN_HOSTS or parsed.fragment:
            return ""
        if parsed.netloc == "multimedia.nt.qq.com.cn" and parsed.path == "/download":
            return value
        if parsed.netloc == "qqbot.ugcimg.cn" and re.fullmatch(
            r"/uservoice/[A-Za-z0-9_/-]+\.wav", parsed.path
        ):
            return value
    except ValueError:
        pass
    return ""


def voice_source(attachment: dict) -> dict:
    """Select only the fields documented on MessageAttachment for native voice."""
    transcript = attachment.get("asr_refer_text")
    return {
        "transcript": transcript.strip() if isinstance(transcript, str) and len(transcript) <= 20000 else "",
        "url": _cdn_url(attachment.get("voice_wav_url")) or _cdn_url(attachment.get("url")),
    }


def proof(session: dict, context: dict) -> str:
    """Bind download metadata to the verified QQ message and bot credentials."""
    source = {k: v for k, v in context["voice_source"].items() if k != "proof"}
    message = [
        required(session, "app_id"),
        context["peer"],
        context["group"],
        context["msg_id"],
        context["msg_idx"],
        source,
    ]
    encoded = json.dumps(message, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    return hmac.new(
        required(session, "secret").encode(), b"qq-voice-v1\0" + encoded, hashlib.sha256
    ).hexdigest()


def is_wav(content: bytes) -> bool:
    return content.startswith(b"RIFF") and content[8:12] == b"WAVE"


def is_silk(content: bytes) -> bool:
    return content.startswith((b"#!SILK_V3", b"\x02#!SILK_V3"))


def _is_audio(content: bytes) -> bool:
    return (
        is_wav(content)
        or is_silk(content)
        or content.startswith(
            (
                b"#!AMR",
                b"OggS",
                b"ID3",
                b"\xff\xfb",
                b"\xff\xf3",
                b"\xff\xf2",
            )
        )
    )


async def download_voice(transport, session: dict, context: dict) -> VoiceInput:
    try:
        source = context["voice_source"]
        if not hmac.compare_digest(required(source, "proof"), proof(session, context)):
            raise ValueError
    except (KeyError, TypeError, AttributeError, ValueError):
        raise ValueError("QQ 语音来源无法核实") from None
    if transcript := source.get("transcript"):
        return VoiceInput(transcript=transcript)
    url = _cdn_url(source.get("url"))
    if not url:
        raise ValueError("QQ 未提供可用语音来源")
    content = await download_media(transport, url, limit=MAX_SOCIAL_VOICE_BYTES)
    if not _is_audio(content):
        raise ValueError("QQ 返回的语音格式不符合要求")
    return VoiceInput(content=content)
