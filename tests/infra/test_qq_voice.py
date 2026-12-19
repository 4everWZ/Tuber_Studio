"""QQ native voice transport fixtures. No token or actual platform request."""

import base64
import hashlib
import io
import json
import wave

import httpx
import pysilk
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from tuber_studio.core.social import MAX_SOCIAL_VOICE_BYTES, Outbound, SocialVoice
from tuber_studio.infra.platforms.qq import QQChannel, webhook

_SESSION = {"app_id": "test", "secret": "fixture-secret"}
_STAMP = "1725442341"
_WAV_URL = "https://qqbot.ugcimg.cn/uservoice/example.wav"


def _wav():
    output = io.BytesIO()
    with wave.open(output, "wb") as file:
        file.setnchannels(1)
        file.setsampwidth(2)
        file.setframerate(16000)
        file.writeframes(b"\x00\x00" * 16000)
    return output.getvalue()


def _dispatch(attachment, *, group=False, kind=None, message_type=0, text=""):
    payload = {
        "op": 0,
        "t": kind or ("GROUP_AT_MESSAGE_CREATE" if group else "C2C_MESSAGE_CREATE"),
        "d": {
            "id": "wire",
            "group_openid": "room",
            "author": {"member_openid": "member"} if group else {"user_openid": "peer"},
            "content": text,
            "timestamp": "2026-07-21T10:00:00+08:00",
            "message_type": message_type,
            "attachments": [attachment],
        },
    }
    body = json.dumps(payload, ensure_ascii=False).encode()
    seed = (_SESSION["secret"].encode() * 32)[:32]
    signature = Ed25519PrivateKey.from_private_bytes(seed).sign(_STAMP.encode() + body).hex()
    return {
        "X-Bot-Appid": _SESSION["app_id"],
        "X-Signature-Timestamp": _STAMP,
        "X-Signature-Ed25519": signature,
    }, body


@pytest.mark.parametrize("group", [False, True])
async def test_qq_signed_native_transcript_is_deferred_and_session_bound(monkeypatch, group):
    monkeypatch.setattr(webhook.time, "time", lambda: int(_STAMP))
    channel = QQChannel(httpx.MockTransport(lambda _: pytest.fail("transcript should not download audio")))
    headers, body = _dispatch(
        {"content_type": "voice", "voice_wav_url": _WAV_URL, "asr_refer_text": "你好 Aqua"}, group=group
    )
    (event,) = (await channel.callback(_SESSION, headers, body)).events
    assert event.voice and not event.forwarded and not event.text
    assert (event.peer, event.sender, event.mentioned) == (
        ("room", "member", True) if group else ("peer", "peer", False)
    )
    assert (await channel.callback(_SESSION, headers, body + b" ")).status == 403
    assert (await channel.download_voice(_SESSION, event.context)).transcript == "你好 Aqua"
    for change in (
        {"peer": "other"},
        {"group": not group},
        {"voice_source": {**event.context["voice_source"], "transcript": "伪造"}},
    ):
        with pytest.raises(ValueError, match="来源无法核实"):
            await channel.download_voice(_SESSION, {**event.context, **change})
    with pytest.raises(ValueError, match="来源无法核实"):
        await channel.download_voice({**_SESSION, "app_id": "different"}, event.context)


@pytest.mark.parametrize("content_type,message_type", [("file", 0), ("audio/wav", 0), ("voice", 102)])
async def test_qq_attachment_or_forwarded_bundle_is_not_native_voice(monkeypatch, content_type, message_type):
    monkeypatch.setattr(webhook.time, "time", lambda: int(_STAMP))
    channel = QQChannel()
    (event,) = (
        await channel.callback(
            _SESSION,
            *_dispatch(
                {"content_type": content_type, "filename": "file.wav", "voice_wav_url": _WAV_URL},
                message_type=message_type,
            ),
        )
    ).events
    assert not event.voice and event.forwarded and "voice_source" not in event.context


@pytest.mark.parametrize(
    "url",
    [
        "https://example.org/audio.wav",
        "http://qqbot.ugcimg.cn/uservoice/example.wav",
        "https://qqbot.ugcimg.cn.evil.example/uservoice/example.wav",
        "https://qqbot.ugcimg.cn@127.0.0.1/uservoice/example.wav",
        "https://qqbot.ugcimg.cn:8443/uservoice/example.wav",
        "https://qqbot.ugcimg.cn/uservoice/../../example.wav",
        "https://multimedia.nt.qq.com.cn/other-path",
        "https://qqbot.ugcimg.cn/uservoice/example.wav#fragment",
    ],
)
async def test_qq_invalid_source_never_downloads_even_after_signed_event(monkeypatch, url):
    monkeypatch.setattr(webhook.time, "time", lambda: int(_STAMP))
    channel = QQChannel(httpx.MockTransport(lambda _: pytest.fail("unsafe download")))
    (event,) = (
        await channel.callback(_SESSION, *_dispatch({"content_type": "voice", "voice_wav_url": url}))
    ).events
    assert event.voice and not event.text
    assert url not in str(event.context)
    with pytest.raises(ValueError, match="未提供可用语音来源"):
        await channel.download_voice(_SESSION, event.context)


@pytest.mark.parametrize("mode", ["ok", "redirect", "oversize", "wrong-format", "stream-overflow"])
async def test_qq_voice_download_is_bounded_and_no_redirect(monkeypatch, mode):
    monkeypatch.setattr(webhook.time, "time", lambda: int(_STAMP))
    data = _wav()
    calls = []

    class Overflow(httpx.AsyncByteStream):
        async def __aiter__(self):
            for _ in range(6):
                yield b"a" * (MAX_SOCIAL_VOICE_BYTES // 5)

    def handle(request):
        calls.append(str(request.url))
        assert request.method == "GET" and str(request.url) == _WAV_URL
        assert "authorization" not in request.headers
        if mode == "redirect":
            return httpx.Response(302, headers={"location": "https://example.org/"})
        if mode == "oversize":
            return httpx.Response(200, headers={"content-length": str(MAX_SOCIAL_VOICE_BYTES + 1)})
        if mode == "wrong-format":
            return httpx.Response(200, content=b"<html>error</html>")
        if mode == "stream-overflow":
            return httpx.Response(200, stream=Overflow())
        return httpx.Response(200, content=data)

    channel = QQChannel(httpx.MockTransport(handle))
    (event,) = (
        await channel.callback(
            _SESSION,
            *_dispatch(
                {
                    "content_type": "voice",
                    "voice_wav_url": _WAV_URL,
                    "url": "https://multimedia.nt.qq.com.cn/download?fileid=example",
                }
            ),
        )
    ).events
    assert not calls
    if mode == "ok":
        assert (await channel.download_voice(_SESSION, event.context)).content == data
    else:
        with pytest.raises(ValueError):
            await channel.download_voice(_SESSION, event.context)
    assert calls == [_WAV_URL]


async def test_qq_voice_uses_original_platform_audio_when_wav_absent(monkeypatch):
    monkeypatch.setattr(webhook.time, "time", lambda: int(_STAMP))
    raw = b"#!AMR\n" + b"\x00" * 64

    def handle(request):
        assert str(request.url) == "https://multimedia.nt.qq.com.cn/download?fileid=example"
        return httpx.Response(200, content=raw)

    channel = QQChannel(httpx.MockTransport(handle))
    (event,) = (
        await channel.callback(
            _SESSION,
            *_dispatch(
                {
                    "content_type": "voice",
                    "url": "//multimedia.nt.qq.com.cn/download?fileid=example",
                },
                group=True,
                kind="GROUP_MESSAGE_CREATE",
            ),
        )
    ).events
    assert event.voice and not event.mentioned
    assert (await channel.download_voice(_SESSION, event.context)).content == raw


@pytest.mark.parametrize("scope,endpoint", [("direct", "users"), ("group", "groups")])
@pytest.mark.parametrize("mode", ["sent", "upload-refused", "upload-timeout", "submit-timeout", "revoked"])
async def test_qq_voice_only_stages_native_media_then_submits_once(scope, endpoint, mode):
    output = io.BytesIO()
    pysilk.encode(io.BytesIO(b"\x00\x00" * 16000), output, 16000, 24000)
    data = output.getvalue()
    voice = SocialVoice(codec="silk", content=data, duration_ms=1000, sha256=hashlib.sha256(data).hexdigest())
    message = Outbound(
        id="out",
        scope=scope,
        peer="peer",
        text="你好",
        voice=voice,
        reply_to="wire",
        context={"msg_id": "wire", "peer": "peer", "group": scope == "group"},
    )
    phases = []
    writes = []

    def guard(upload=False):
        phases.append(upload)
        if not upload and mode == "revoked":
            raise ValueError("revoked")

    def handle(request):
        assert request.url.host == "api.bot.qq.com"
        if request.url.path == "/app/getAppAccessToken":
            return httpx.Response(200, json={"access_token": "bot-token"})
        body = json.loads(request.content)
        writes.append(request.url.path)
        if request.url.path == f"/v2/{endpoint}/peer/files":
            assert phases == [True] and body["file_type"] == 3 and not body["srv_send_msg"]
            assert body["file_name"] == "voice.silk" and base64.b64decode(body["file_data"]) == data
            if mode == "upload-refused":
                return httpx.Response(400, json={"code": 850019})
            if mode == "upload-timeout":
                raise httpx.ReadTimeout("simulated timeout")
            return httpx.Response(200, json={"file_info": "staged"})
        assert phases == [True, False] and request.url.path == f"/v2/{endpoint}/peer/messages"
        assert body == {"msg_type": 7, "msg_id": "wire", "msg_seq": 1, "media": {"file_info": "staged"}}
        if mode == "submit-timeout":
            raise httpx.ReadTimeout("simulated timeout")
        return httpx.Response(200, json={"id": "receipt", "timestamp": "2026-07-21T10:00:00+08:00"})

    channel = QQChannel(httpx.MockTransport(handle))
    assert channel.social_profile().voice_codec == "silk"
    assert f"voice_{scope}" in channel.social_profile().capabilities
    assert f"receive_voice_{scope}" in channel.social_profile().capabilities
    if mode == "revoked":
        with pytest.raises(ValueError, match="revoked"):
            await channel.send(_SESSION, message, guard)
    else:
        result = await channel.send(_SESSION, message, guard)
        expected = {
            "sent": "verified",
            "upload-refused": "rejected",
            "upload-timeout": "rejected",
            "submit-timeout": "uncertain",
        }
        assert result.state == expected[mode]
        assert result.receipt == ("receipt" if mode == "sent" else "")
    assert len(writes) == (2 if mode in {"sent", "submit-timeout"} else 1)
