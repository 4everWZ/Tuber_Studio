"""iLink's image-only upload protocol. CDN requests never carry the bot credential."""

import asyncio
import base64
import hashlib
import secrets
from urllib.parse import quote, urlsplit

import httpx
from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from ..social_http import TransportError, required

_CDN = "novac2c.cdn.weixin.qq.com"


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
