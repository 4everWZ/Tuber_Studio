"""iLink image upload and native voice receive. CDN requests never carry the bot credential."""

import asyncio
import base64
import hashlib
import hmac
import json
import re
import secrets
from urllib.parse import parse_qsl, quote, urlsplit

import httpx
from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from tuber_studio.core.social import MAX_SOCIAL_VOICE_BYTES, VoiceInput

from ..social_http import TransportError, download_media, required

_CDN = "novac2c.cdn.weixin.qq.com"
_MAX_VOICE_CIPHER = MAX_SOCIAL_VOICE_BYTES + 16


def _upload_url(data, filekey):
    if data.get("upload_full_url"):
        url = required(data, "upload_full_url")
        parts = urlsplit(url)
        if parts.scheme != "https" or parts.netloc != _CDN or parts.path != "/c2c/upload" or parts.fragment:
            raise ValueError("微信上传地址未核实")
        return url
    param = quote(required(data, "upload_param"), safe="")
    return f"https://{_CDN}/c2c/upload?encrypted_query_param={param}&filekey={filekey}"


async def _upload(transport, url, ciphertext, check):
    request = httpx.Request(
        "POST", url, content=ciphertext, headers={"Content-Type": "application/octet-stream"}
    )
    async with transport or httpx.AsyncHTTPTransport(trust_env=False) as client:
        check()
        async with asyncio.timeout(10):
            response = await client.handle_async_request(request)
            try:
                param = response.headers.get("x-encrypted-param", "").strip()
                if response.status_code != 200 or not param:
                    raise TransportError("微信图片上传未确认")
                return param
            finally:
                await response.aclose()


async def stage_image(channel, session, message, before_send):
    def check():
        before_send(upload=True)

    content = message.image.content
    key = secrets.token_bytes(16)
    filekey = secrets.token_hex(16)
    # Match the wire format required by the official iLink client, with one key per file.
    padder = padding.PKCS7(128).padder()
    cipher = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
    ciphertext = cipher.update(padder.update(content) + padder.finalize()) + cipher.finalize()
    data = await channel._post(
        session,
        "getuploadurl",
        {
            "filekey": filekey,
            "media_type": 1,
            "to_user_id": message.peer,
            "rawsize": len(content),
            "rawfilemd5": hashlib.md5(content, usedforsecurity=False).hexdigest(),
            "filesize": len(ciphertext),
            "no_need_thumb": True,
            "aeskey": key.hex(),
        },
        before_send=check,
    )
    if data.get("ret") or data.get("errcode"):
        raise TransportError("微信未授权图片上传")
    param = await _upload(channel.http.transport, _upload_url(data, filekey), ciphertext, check)
    return {
        "type": 2,
        "image_item": {
            "media": {
                "encrypt_query_param": param,
                "aes_key": base64.b64encode(key.hex().encode("ascii")).decode("ascii"),
                "encrypt_type": 1,
            },
            "mid_size": len(ciphertext),
        },
    }


def _voice_url(media: dict) -> str:
    full_url = media.get("full_url")
    param = media.get("encrypt_query_param")
    if full_url:
        if not isinstance(full_url, str) or len(full_url) > 8192:
            return ""
        if "\\" in full_url or any(ord(char) <= 32 for char in full_url):
            return ""
        try:
            parts = urlsplit(full_url)
            if (
                parts.scheme != "https"
                or parts.netloc != _CDN
                or parts.path != "/c2c/download"
                or parts.fragment
            ):
                return ""
            query = parse_qsl(parts.query, strict_parsing=True)
            if len(query) != 1 or query[0][0] != "encrypted_query_param":
                return ""
            param = query[0][1]
        except ValueError:
            return ""
    if not isinstance(param, str) or not 0 < len(param) <= 4096 or any(ord(char) <= 32 for char in param):
        return ""
    return f"https://{_CDN}/c2c/download?encrypted_query_param={quote(param, safe='')}"


def _voice_key(value: str) -> bytes:
    # The official CDN accepts base64(raw 16 bytes) or base64(hex bytes).
    try:
        if not isinstance(value, str) or len(value) > 64:
            raise ValueError
        raw = base64.b64decode(value, validate=True)
        if len(raw) == 16:
            return raw
        if re.fullmatch(rb"[a-fA-F0-9]{32}", raw):
            return bytes.fromhex(raw.decode("ascii"))
    except (TypeError, ValueError):
        pass
    raise ValueError("微信语音密钥无效")


def voice_source(item: dict) -> dict:
    text = item.get("text")
    if isinstance(text, str) and text.strip() and len(text) <= 20000:
        return {"transcript": text.strip()}
    media = item.get("media") or {}
    if not isinstance(media, dict):
        return {}
    url = _voice_url(media)
    try:
        key = _voice_key(media.get("aes_key"))
    except ValueError:
        return {}
    if not url:
        return {}
    return {"url": url, "aes_key": base64.b64encode(key).decode("ascii")}


def voice_proof(session: dict, context: dict) -> str:
    source = {key: value for key, value in context["voice_source"].items() if key != "proof"}
    fields = [context["bot_id"], context["user_id"], context["message_id"], context["context_token"], source]
    body = json.dumps(fields, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode()
    return hmac.new(
        required(session, "token").encode(), b"ilink-voice-v1\0" + body, hashlib.sha256
    ).hexdigest()


async def download_voice(transport, session: dict, context: dict) -> VoiceInput:
    try:
        source = context["voice_source"]
        if (
            context["bot_id"] != session["bot_id"]
            or context["user_id"] != session["user_id"]
            or not hmac.compare_digest(required(source, "proof"), voice_proof(session, context))
        ):
            raise ValueError
    except (KeyError, TypeError, AttributeError, ValueError):
        raise ValueError("微信语音来源无法核实") from None
    if transcript := source.get("transcript"):
        return VoiceInput(transcript=transcript)
    url = _voice_url({"full_url": source.get("url")})
    if not url:
        raise ValueError("微信未提供可用语音来源")
    key = _voice_key(source.get("aes_key"))
    ciphertext = await download_media(transport, url, limit=_MAX_VOICE_CIPHER)
    if len(ciphertext) % 16:
        raise ValueError("微信语音密文格式不符合要求")
    decryptor = Cipher(algorithms.AES(key), modes.ECB()).decryptor()
    unpadder = padding.PKCS7(128).unpadder()
    try:
        content = unpadder.update(decryptor.update(ciphertext) + decryptor.finalize()) + unpadder.finalize()
    except ValueError:
        raise ValueError("微信语音解密失败") from None
    if not content or len(content) > MAX_SOCIAL_VOICE_BYTES:
        raise ValueError("微信语音格式或大小不符合要求")
    return VoiceInput(content=content)
