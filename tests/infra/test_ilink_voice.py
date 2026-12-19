"""Native Weixin iLink voice receive via authenticated poll / encrypted CDN."""

import base64
import hashlib
import io
import wave

import httpx
import pytest
from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from tuber_studio.core.social import MAX_SOCIAL_VOICE_BYTES, Outbound, SocialVoice
from tuber_studio.infra.platforms.weixin import WeixinILinkChannel

_SESSION = {"base": "https://ilinkai.weixin.qq.com", "bot_id": "bot", "user_id": "peer", "token": "bot-token"}
_KEY = b"a" * 16
_PARAM = "signed+query/?="
_URL = "https://novac2c.cdn.weixin.qq.com/c2c/download?encrypted_query_param=signed%2Bquery%2F%3F%3D"


def _message(voice, **overrides):
    return {
        "from_user_id": "peer",
        "to_user_id": "bot",
        "create_time_ms": 1767225600000,
        "message_id": 123,
        "message_type": 1,
        "message_state": 2,
        "context_token": "reply-context",
        "item_list": [{"type": 3, "voice_item": voice}],
        **overrides,
    }


def _poll_response(*msgs):
    return httpx.Response(200, json={"ret": 0, "msgs": list(msgs), "get_updates_buf": "next"})


def _wav():
    data = io.BytesIO()
    with wave.open(data, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(16000)
        wav.writeframes(b"\x00\x00" * 16000)
    return data.getvalue()


def _encrypt(content):
    padder = padding.PKCS7(128).padder()
    encryptor = Cipher(algorithms.AES(_KEY), modes.ECB()).encryptor()
    return encryptor.update(padder.update(content) + padder.finalize()) + encryptor.finalize()


def _media(**overrides):
    return {
        "encrypt_query_param": _PARAM,
        "aes_key": base64.b64encode(_KEY.hex().encode()).decode(),
        **overrides,
    }


async def test_ilink_only_bound_native_voice_and_platform_transcript(monkeypatch):
    voice = {"text": "你好 Aqua", "media": _media(full_url=_URL)}
    calls = []

    def handle(request):
        calls.append(request.url.path)
        assert request.url.path == "/ilink/bot/getupdates"
        assert request.headers["authorization"] == "Bearer bot-token"
        return _poll_response(
            _message(voice),
            _message(voice, from_user_id="stranger"),
            _message(voice, to_user_id="different"),
            _message(voice, group_id="room"),
            _message(voice, message_type=2),
            _message(voice, message_state=1),
            _message(voice, item_list=[{"type": 4, "file_item": {"file_name": "audio.wav"}}]),
        )

    channel = WeixinILinkChannel(httpx.MockTransport(handle))
    profile = channel.social_profile()
    assert "receive_voice_direct" in profile.capabilities and not profile.voice_codec
    assert not {"voice_direct", "voice_group", "receive_voice_group"} & set(profile.capabilities)
    result = await channel.poll(_SESSION, "")
    (event,) = result.events
    assert result.cursor == "next" and event.voice and not event.forwarded and not event.text
    assert "aes_key" not in event.context["voice_source"] and "url" not in event.context["voice_source"]
    assert (await channel.download_voice(_SESSION, event.context)).transcript == "你好 Aqua"
    for altered in (
        {"user_id": "stranger"},
        {"bot_id": "different"},
        {"message_id": "456"},
        {"context_token": "other-token"},
        {"voice_source": {**event.context["voice_source"], "transcript": "tampered"}},
    ):
        with pytest.raises(ValueError, match="来源无法核实"):
            await channel.download_voice(_SESSION, {**event.context, **altered})
    with pytest.raises(ValueError, match="来源无法核实"):
        await channel.download_voice({**_SESSION, "token": "changed"}, event.context)
    assert calls == ["/ilink/bot/getupdates"]


@pytest.mark.parametrize("key_format", ["raw", "hex"])
@pytest.mark.parametrize("full_url", [False, True])
async def test_ilink_voice_decrypts_only_after_poll(key_format, full_url):
    data = _wav()
    key = _KEY if key_format == "raw" else _KEY.hex().encode()
    media = _media(aes_key=base64.b64encode(key).decode())
    if full_url:
        # The official client gives the full URL precedence over the legacy param.
        media = {"full_url": _URL, "aes_key": media["aes_key"], "encrypt_query_param": "older-param"}
    calls = []

    def handle(request):
        calls.append(request.url.path)
        if request.url.path == "/ilink/bot/getupdates":
            return _poll_response(_message({"media": media, "encode_type": 6}))
        assert str(request.url) == _URL and request.method == "GET"
        assert "authorization" not in request.headers and "X-WECHAT-UIN" not in request.headers
        assert request.headers["accept-encoding"] == "identity"
        return httpx.Response(200, content=_encrypt(data))

    channel = WeixinILinkChannel(httpx.MockTransport(handle))
    (event,) = (await channel.poll(_SESSION, "")).events
    assert event.voice and not event.text and calls == ["/ilink/bot/getupdates"]
    assert (await channel.download_voice(_SESSION, event.context)).content == data
    assert calls == ["/ilink/bot/getupdates", "/c2c/download"]


@pytest.mark.parametrize(
    "overrides",
    [
        {"full_url": "https://example.org/c2c/download?encrypted_query_param=x"},
        {"full_url": "https://novac2c.cdn.weixin.qq.com@127.0.0.1/c2c/download?encrypted_query_param=x"},
        {"full_url": "http://novac2c.cdn.weixin.qq.com/c2c/download?encrypted_query_param=x"},
        {"full_url": "https://novac2c.cdn.weixin.qq.com/c2c/upload?encrypted_query_param=x"},
        {"full_url": _URL + "&encrypted_query_param=x"},
        {"full_url": _URL + "#fragment"},
        {"aes_key": "not valid base64"},
        {"aes_key": base64.b64encode(b"x" * 15).decode()},
    ],
)
async def test_ilink_voice_never_fetches_invalid_media(overrides):
    def handle(request):
        assert request.url.path == "/ilink/bot/getupdates"
        return _poll_response(_message({"media": _media(**overrides)}))

    channel = WeixinILinkChannel(httpx.MockTransport(handle))
    (event,) = (await channel.poll(_SESSION, "")).events
    assert event.voice and not event.text
    assert set(event.context["voice_source"]) == {"proof"}
    with pytest.raises(ValueError, match="未提供可用语音来源"):
        await channel.download_voice(_SESSION, event.context)


@pytest.mark.parametrize("mode", ["redirect", "oversize", "stream-overflow", "bad-cipher", "bad-padding"])
async def test_ilink_voice_download_rejects_unsafe_response(mode):
    calls = []

    class Overflow(httpx.AsyncByteStream):
        async def __aiter__(self):
            for _ in range(6):
                yield b"a" * (MAX_SOCIAL_VOICE_BYTES // 5)

    def handle(request):
        calls.append(request.url.path)
        if request.url.path == "/ilink/bot/getupdates":
            return _poll_response(_message({"media": _media()}))
        assert str(request.url) == _URL
        if mode == "redirect":
            return httpx.Response(301, headers={"location": "https://example.org/"})
        if mode == "oversize":
            return httpx.Response(200, headers={"content-length": str(MAX_SOCIAL_VOICE_BYTES + 17)})
        if mode == "stream-overflow":
            return httpx.Response(200, stream=Overflow())
        if mode == "bad-cipher":
            return httpx.Response(200, content=b"invalid")
        return httpx.Response(
            200, content=Cipher(algorithms.AES(_KEY), modes.ECB()).encryptor().update(b"\x00" * 16)
        )

    channel = WeixinILinkChannel(httpx.MockTransport(handle))
    (event,) = (await channel.poll(_SESSION, "")).events
    with pytest.raises(ValueError):
        await channel.download_voice(_SESSION, event.context)
    assert calls == ["/ilink/bot/getupdates", "/c2c/download"]


async def test_ilink_never_sends_unverified_voice_format():
    channel = WeixinILinkChannel(httpx.MockTransport(lambda _: pytest.fail("unsupported send")))
    data = _wav()
    message = Outbound(
        id="send",
        scope="direct",
        peer="peer",
        text="你好",
        reply_to="123",
        context={"message_id": "123", "context_token": "reply-context", "user_id": "peer", "bot_id": "bot"},
        voice=SocialVoice(
            codec="wav", duration_ms=1000, sha256=hashlib.sha256(data).hexdigest(), content=data
        ),
    )
    assert (await channel.send(_SESSION, message, pytest.fail)).state == "rejected"
