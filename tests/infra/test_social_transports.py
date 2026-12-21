"""Offline wire fixtures only. No account, token lookup or public network."""

import asyncio
import base64
import hashlib
import json
from pathlib import Path

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from tuber_studio.core.channel_plugins import ChannelPluginRegistry
from tuber_studio.core.social import Outbound, SessionExpired, SocialActionButton, SocialImage, SocialVoice
from tuber_studio.infra.platforms.qq import QQChannel, QQOneBotChannel, register_builtin_qq_channels, webhook
from tuber_studio.infra.platforms.telegram import TelegramChannel, register_builtin_telegram_channels
from tuber_studio.infra.platforms.weixin import (
    WeixinChannel,
    WeixinILinkChannel,
    register_builtin_weixin_channels,
)

_QQ = {"app_id": "123", "secret": "test" * 4}
_STAMP = "1725442341"
_WX = {"base": "https://ilinkai.weixin.qq.com", "bot_id": "bot", "user_id": "scanner", "token": "test"}


def _image(mime, data):
    return SocialImage(meme_id="fixture", mime=mime, content=data, sha256=hashlib.sha256(data).hexdigest())


@pytest.mark.parametrize(("scope", "kind"), [("direct", "users"), ("group", "groups")])
async def test_qq_image_one_upload_and_one_guarded_message(scope, kind):
    image = _image("image/png", b"image")
    calls = []
    phases = []

    def handle(request):
        assert request.url.host == "api.bot.qq.com"
        if request.url.path.startswith("/app/"):
            return httpx.Response(200, json={"access_token": "test"})
        assert request.headers["authorization"] == "QQBot test"
        data = json.loads(request.content)
        calls.append(request.url.path)
        if request.url.path == f"/v2/{kind}/peer/files":
            assert phases == [True]
            assert not data["srv_send_msg"] and data["file_type"] == 1
            assert base64.b64decode(data["file_data"]) == image.content and data["file_name"].endswith(".png")
            return httpx.Response(200, json={"file_info": "staged"})
        assert request.url.path == f"/v2/{kind}/peer/messages"
        assert phases == [True, False]
        assert data == {"msg_type": 7, "media": {"file_info": "staged"}, "msg_id": "wire", "msg_seq": 1}
        return httpx.Response(200, json={"id": "out", "timestamp": "2026-07-21T10:00:00+08:00"})

    channel = QQChannel(httpx.MockTransport(handle))
    message = Outbound(
        id="once",
        scope=scope,
        peer="peer",
        reply_to="wire",
        image=image,
        text="",
        context={"msg_id": "wire", "peer": "peer", "group": scope == "group"},
    )
    for changes in ({"text": "caption"}, {"image": _image("image/gif", b"gif")}, {"peer": "other"}):
        assert (await channel.send(_QQ, message.model_copy(update=changes), pytest.fail)).state == "rejected"
    assert calls == []
    result = await channel.send(_QQ, message, lambda upload=False: phases.append(upload))
    assert result.state == "verified" and len(calls) == 2


@pytest.mark.parametrize("mode", ["ok", "missing", "redirect", "revoked"])
async def test_ilink_encrypted_upload_and_guarded_image_reply(mode):
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    image = _image("image/gif", (Path(__file__).parents[2] / "assets/whale/cheerful.gif").read_bytes())
    message = Outbound(
        id="once",
        scope="direct",
        peer="scanner",
        reply_to="original",
        text="",
        image=image,
        context={"message_id": "original", "user_id": "scanner", "bot_id": "bot", "context_token": "bound"},
    )
    stages = []
    metadata = {}
    sent = []

    def handle(request):
        if request.url.host == "novac2c.cdn.weixin.qq.com":
            assert "authorization" not in request.headers and stages == [True, True]
            assert request.url.params["filekey"] == metadata["filekey"]
            assert request.url.params["encrypted_query_param"] == "token+/"
            assert len(request.content) == metadata["filesize"]
            decryptor = Cipher(algorithms.AES(bytes.fromhex(metadata["aeskey"])), modes.ECB()).decryptor()
            padded = decryptor.update(request.content) + decryptor.finalize()
            assert padded[: -padded[-1]] == image.content
            return httpx.Response(200, headers={} if mode == "missing" else {"x-encrypted-param": "download"})
        assert (
            request.url.host == "ilinkai.weixin.qq.com" and request.headers["authorization"] == "Bearer test"
        )
        if request.url.path.endswith("/getuploadurl"):
            metadata.update(json.loads(request.content))
            assert stages == [True] and metadata["media_type"] == 1 and metadata["to_user_id"] == "scanner"
            if mode == "redirect":
                return httpx.Response(200, json={"upload_full_url": "https://example.org/c2c/upload"})
            return httpx.Response(200, json={"upload_param": "token+/"})
        assert request.url.path.endswith("/sendmessage") and stages == [True, True, False]
        sent.append(json.loads(request.content)["msg"])
        return httpx.Response(200, json={"ret": 0})

    channel = WeixinILinkChannel(httpx.MockTransport(handle))

    def gate(upload=False):
        if mode == "revoked" and not upload:
            raise ValueError("withdrawn")
        stages.append(upload)

    if mode in ("redirect", "revoked"):
        with pytest.raises(ValueError):
            await channel.send(_WX, message, gate)
    else:
        delivery = await channel.send(_WX, message, gate)
        assert delivery.state == ("uncertain" if mode == "ok" else "rejected")
    if mode == "ok":
        (msg,) = sent
        (item,) = msg["item_list"]
        assert msg["context_token"] == "bound" and item["type"] == 2 and "text_item" not in item
        media = item["image_item"]["media"]
        assert item["image_item"]["mid_size"] == metadata["filesize"]
        assert base64.b64decode(media["aes_key"]).decode() == metadata["aeskey"]
        assert media["encrypt_query_param"] == "download"
    else:
        assert not sent


def test_registered_profiles_separate_bound_bot_from_personal_account():
    registry = ChannelPluginRegistry()
    register_builtin_qq_channels(registry)
    register_builtin_weixin_channels(registry)
    assert registry.get("weixin_ilink").social_profile().capabilities == [
        "direct",
        "image_direct",
        "gif_direct",
        "receive_voice_direct",
    ]
    assert "group" in registry.get("weixin").social_profile().capabilities
    for channel in ("qq", "weixin", "weixin_ilink"):
        assert "social" in registry.get_meta(channel).capabilities
        profile = registry.resolve_visual_profile(channel)
        assert profile.max_attachments == 1 and profile.supports_image_only
        assert not profile.supports_image_with_text and not profile.supports_like
        assert not profile.supports_native_emoji
        assert ("image/gif" in profile.allowed_mimes) == (channel != "qq")
        assert registry.get(channel).social_profile().platform == channel


def _signed(payload):
    raw = json.dumps(payload, ensure_ascii=False).encode()
    signature = Ed25519PrivateKey.from_private_bytes(_QQ["secret"].encode() * 2).sign(_STAMP.encode() + raw)
    return {
        "X-Bot-Appid": _QQ["app_id"],
        "X-Signature-Timestamp": _STAMP,
        "X-Signature-Ed25519": signature.hex(),
    }, raw


def _qq_payload():
    return {
        "op": 0,
        "t": "GROUP_MESSAGE_CREATE",
        "d": {
            "id": "ROBOT1.0_wire",
            "group_openid": "room",
            "author": {"id": "alias", "member_openid": "member", "member_nickname": "小红"},
            "content": "@Aqua",
            "timestamp": "2026-07-21T10:00:00+08:00",
            "message_type": 103,
            "message_scene": {"ext": ["msg_idx=idx==", "ref_msg_idx=other==", "auth_token=ignored"]},
            "msg_elements": [{"message_type": 103, "content": "quoted"}],
            "mentions": [{"is_you": False}],
        },
    }


async def test_qq_signed_dispatch_replay_tampering_and_addressing(monkeypatch):
    monkeypatch.setattr(webhook.time, "time", lambda: int(_STAMP))
    channel = QQChannel()
    payload = _qq_payload()
    headers, raw = _signed(payload)
    response = await channel.callback(_QQ, headers, raw)
    assert response.body == {"op": 12, "d": 0}
    (event,) = response.events
    assert (event.id, event.sender, event.peer) == ("idx==", "member", "room")
    assert event.quote == "other==" and event.text == "@Aqua" and not event.mentioned
    assert "ignored" not in str(event.context)
    assert (await channel.callback(_QQ, headers, raw)).events == [event]
    assert (await channel.callback(_QQ, headers, raw + b" ")).status == 403
    assert (await channel.callback(_QQ, {"X-Bot-Appid": "123"}, raw)).status == 403
    assert (await channel.callback(_QQ, {**headers, "X-Bot-Appid": "456"}, raw)).status == 403
    payload["d"]["mentions"][0]["is_you"] = True
    assert (await channel.callback(_QQ, *_signed(payload))).events[0].mentioned
    payload["t"] = "GROUP_AT_MESSAGE_CREATE"
    del payload["d"]["mentions"]
    assert (await channel.callback(_QQ, *_signed(payload))).events[0].mentioned
    monkeypatch.setattr(webhook.time, "time", lambda: int(_STAMP) + 301)
    assert (await channel.callback(_QQ, headers, raw)).status == 403


async def test_qq_handshake_cannot_sign_dispatch_and_private_forward_not_command(monkeypatch):
    monkeypatch.setattr(webhook.time, "time", lambda: int(_STAMP))
    channel = QQChannel()
    body = {"op": 13, "d": {"event_ts": _STAMP, "plain_token": "token"}}
    headers = {"X-Bot-Appid": _QQ["app_id"]}
    result = await channel.callback(_QQ, headers, json.dumps(body).encode())
    key = Ed25519PrivateKey.from_private_bytes(_QQ["secret"].encode() * 2)
    key.public_key().verify(bytes.fromhex(result.body["signature"]), (_STAMP + "token").encode())
    body["d"]["plain_token"] = '{"op":0}'
    assert (await channel.callback(_QQ, headers, json.dumps(body).encode())).status == 403
    payload = _qq_payload()
    payload["t"] = "C2C_MESSAGE_CREATE"
    payload["d"].update(author={"user_openid": "user"}, message_type=102, message_scene={})
    (event,) = (await channel.callback(_QQ, *_signed(payload))).events
    assert event.scope == "direct" and event.peer == event.sender == "user" and event.forwarded
    assert event.source_kind == "unknown"
    payload["d"].update(author={"user_openid": "service", "bot": True}, message_type=0)
    (notice,) = (await channel.callback(_QQ, *_signed(payload))).events
    assert notice.source_kind == "service" and not notice.voice
    payload.update(
        t="GROUP_DEL_ROBOT",
        id="evt",
        d={"group_openid": "room", "op_member_openid": "member", "timestamp": int(_STAMP)},
    )
    (left,) = (await channel.callback(_QQ, *_signed(payload))).events
    assert left.kind == "left" and left.peer == "room"


async def test_qq_login_reply_and_proactive_transport(monkeypatch):
    monkeypatch.setattr(webhook.time, "time", lambda: int(_STAMP))
    writes = []

    def handle(request):
        assert request.url.host == "api.bot.qq.com"
        if request.url.path == "/app/getAppAccessToken":
            assert json.loads(request.content) == {"appId": "123", "clientSecret": _QQ["secret"]}
            return httpx.Response(200, json={"access_token": "access", "expires_in": 7200})
        assert request.headers["Authorization"] == "QQBot access"
        if request.url.path == "/users/@me":
            return httpx.Response(200, json={"id": "real", "username": "Aqua", "bot": True})
        assert writes[-1] == "authorized"
        writes.append((request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={"id": "receipt", "timestamp": "2026-07-21T10:00:00+08:00"})

    channel = QQChannel(httpx.MockTransport(handle))
    login = await channel.login(_QQ, {})
    assert login.account_id == "real" and login.state == "connected"
    (event,) = (await channel.callback(login.session, *_signed(_qq_payload()))).events
    reply = Outbound(
        id="r", scope="group", peer="room", text="hi", quote=True, reply_to=event.id, context=event.context
    )
    assert (
        await channel.send(login.session, reply.model_copy(update={"peer": "other"}), pytest.fail)
    ).state == "rejected"
    assert (
        await channel.send(login.session, reply.model_copy(update={"text": "<@all>"}), pytest.fail)
    ).state == "rejected"
    result = await channel.send(login.session, reply, lambda: writes.append("authorized"))
    assert result.state == "verified" and result.receipt == "receipt"
    assert writes[-1] == (
        "/v2/groups/room/messages",
        {
            "msg_type": 0,
            "content": "hi",
            "msg_id": "ROBOT1.0_wire",
            "msg_seq": 1,
            "message_reference": {"message_id": "idx=="},
        },
    )
    proactive = Outbound(id="a", scope="direct", peer="user", text="hi")
    await channel.send(login.session, proactive, lambda: writes.append("authorized"))
    assert writes[-1] == ("/v2/users/user/messages", {"msg_type": 0, "content": "hi"})


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        ({"code": 40034105}, "rejected"),
        ({"code": 40054005}, "uncertain"),
        ({}, "uncertain"),
        ({"timestamp": "2026-07-21T10:00:00+08:00"}, "uncertain"),
        (None, "uncertain"),
    ],
)
async def test_qq_single_attempt_on_indeterminate_or_failed_write(response, expected):
    attempts = []

    def handle(request):
        if request.url.path.startswith("/app/"):
            return httpx.Response(200, json={"access_token": "test"})
        attempts.append(1)
        if response is None:
            raise httpx.ReadTimeout("timeout")
        return httpx.Response(200, json=response)

    channel = QQChannel(httpx.MockTransport(handle))
    result = await channel.send(_QQ, Outbound(id="a", scope="group", peer="g", text="hi"), lambda: None)
    assert attempts == [1] and result.state == expected


async def test_ilink_self_bind_redirect_pin_and_token_isolation(caplog):
    caplog.set_level("INFO")
    responses = iter(
        [
            {"qrcode": "private-ticket", "qrcode_img_content": "qr-payload"},
            {"status": "scaned_but_redirect", "redirect_host": "ilinkai2.weixin.qq.com"},
            {"status": "confirmed_but_need_verifycode"},
            {"status": "scaned"},
            {
                "status": "confirmed",
                "ilink_user_id": "scanner",
                "ilink_bot_id": "bot",
                "bot_token": "test",
                "baseurl": _WX["base"],
            },
        ]
    )
    calls = []

    def handle(request):
        calls.append(request)
        assert "authorization" not in request.headers
        assert request.headers["iLink-App-Id"] == "bot"
        if len(calls) == 1:
            assert request.method == "POST" and request.url.params["bot_type"] == "3"
            assert request.url.path == "/ilink/bot/get_bot_qrcode"
            assert json.loads(request.content) == {"local_token_list": []}
            assert base64.b64decode(request.headers["X-WECHAT-UIN"]).isdigit()
        else:
            assert request.method == "GET" and request.url.params["qrcode"] == "private-ticket"
            assert request.url.path == "/ilink/bot/get_qrcode_status"
            assert "X-WECHAT-UIN" not in request.headers
            assert request.url.params.get("verify_code") == ("123456" if len(calls) == 4 else None)
        return httpx.Response(200, json=next(responses))

    channel = WeixinILinkChannel(httpx.MockTransport(handle))
    qr = await channel.login({}, {})
    assert qr.qr_url == "qr-payload" and qr.state == "pending"
    redirected = await channel.login({}, qr.session)
    needs_pin = await channel.login({}, redirected.session)
    assert calls[-1].url.host == "ilinkai2.weixin.qq.com"
    assert (await channel.login({}, needs_pin.session)).state == "pending"
    scanned = await channel.login({"verify_code": "123456"}, needs_pin.session)
    assert "123456" not in str(scanned.session)
    login = await channel.login({}, scanned.session)
    assert login.state == "connected" and login.account_id == "bot" and login.session == _WX
    assert "123456" not in caplog.text and "private-ticket" not in caplog.text


async def test_ilink_refuses_untrusted_origin_and_expired_session():
    pending = {"base": _WX["base"], "ticket": "ticket", "attempt": 1}
    results = iter(
        [
            {"status": "scaned_but_redirect", "redirect_host": "ilinkai.weixin.qq.com.example.org"},
            {"status": "expired"},
            {"qrcode": "fresh", "qrcode_img_content": "fresh-payload"},
            {"ret": 0, "errcode": -14},
        ]
    )

    def handle(request):
        assert request.url.host == "ilinkai.weixin.qq.com"
        return httpx.Response(200, json=next(results))

    channel = WeixinILinkChannel(httpx.MockTransport(handle))
    with pytest.raises(ValueError):
        await channel.login({}, pending)
    login = await channel.login({}, pending)
    assert login.state == "pending" and login.session["ticket"] == "fresh"
    with pytest.raises(SessionExpired):
        await channel.poll(_WX, "position")


async def test_ilink_direct_cursor_reply_restrictions_and_missing_receipt():
    writes = []
    event = {
        "message_id": 1234,
        "message_type": 1,
        "message_state": 2,
        "from_user_id": "scanner",
        "to_user_id": "bot",
        "create_time_ms": 1234567890000,
        "context_token": "bound",
        "item_list": [{"type": 1, "text_item": {"text": "hello"}}],
    }
    msgs = [
        event,
        {**event, "group_id": "group"},
        {**event, "from_user_id": "stranger"},
        {**event, "to_user_id": "other"},
        {**event, "message_type": 2},
        {**event, "message_id": 1235, "item_list": [{**event["item_list"][0], "ref_msg": {}}]},
    ]

    def handle(request):
        assert request.headers["Authorization"] == "Bearer test"
        data = json.loads(request.content)
        assert data["base_info"]["channel_version"].startswith("3.")
        if request.url.path == "/ilink/bot/getupdates":
            assert data["get_updates_buf"] == "position"
            return httpx.Response(200, json={"ret": 0, "msgs": msgs, "get_updates_buf": "next"})
        if request.url.path == "/ilink/bot/sendmessage":
            assert writes == ["authorized"]
            writes.append(data["msg"])
            return httpx.Response(200, json={"ret": 0})
        assert request.url.path == "/ilink/bot/msg/notifystop"
        writes.append("stopped")
        return httpx.Response(200, json={"ret": 0})

    channel = WeixinILinkChannel(httpx.MockTransport(handle))
    result = await channel.poll(_WX, "position")
    assert result.cursor == "next"
    received, quoted = result.events
    assert quoted.forwarded and not received.forwarded
    assert received.text == "hello" and received.id == "1234" and received.at == 1234567890
    message = Outbound(
        id="msg", scope="direct", peer="scanner", text="hi", reply_to=received.id, context=received.context
    )
    for changes in ({"reply_to": ""}, {"scope": "group"}, {"peer": "stranger"}, {"context": {}}):
        assert (await channel.send(_WX, message.model_copy(update=changes), pytest.fail)).state == "rejected"
    swapped = {**_WX, "bot_id": "swapped"}
    assert (await channel.send(swapped, message, pytest.fail)).state == "rejected"
    result = await channel.send(_WX, message, lambda: writes.append("authorized"))
    assert result.state == "uncertain" and not result.receipt
    assert writes[-1] == {
        "client_id": "msg",
        "message_type": 2,
        "message_state": 2,
        "context_token": "bound",
        "from_user_id": "",
        "to_user_id": "scanner",
        "item_list": [{"type": 1, "text_item": {"text": "hi"}}],
    }
    await channel.logout(_WX)
    assert writes[-1] == "stopped"


async def test_personal_weixin_loopback_contract():
    """Real HTTP between the Python adapter and the connector. Only Wechaty itself is simulated."""
    fixture = """
        import {EventEmitter} from 'node:events';
        import {attachWechaty} from './connectors/wechaty/bridge.mjs';
        const owner = {id:'aqua'};
        const friend = {id:'friend', name:() => 'name', type:() => 1, friend:() => true, say:async text => ({
            id:'receipt', self:() => true, room:() => undefined, listener:() => friend,
        })};
        const bot = Object.assign(new EventEmitter(), {currentUser:owner, isLoggedIn:true,
            Contact:{Type:{Individual:1, Official:2}, find:async () => friend}, Message:{Type:{Text:7}}});
        const server = await attachWechaty(bot,{accountId:'aqua', database:':memory:', port:0,
            token:'x'.repeat(43), capabilities:['direct','readback','gif_direct'],
            FileBox:{fromBuffer:(buffer,name) => ({buffer,name})},
            verifyImageReceipt:async proof => proof.image.mime === "image/gif" && !proof.image.data,
            verifyReceipt:async proof =>
                proof.receipt === 'receipt' && proof.peer === friend.id && proof.text === 'hi'});
        process.stdin.once('data', () => {
            bot.emit('message', {id:'wire',type:() => 7,self:() => false,room:() => undefined,
                talker:() => friend,listener:() => owner,date:() => new Date(),text:() => 'hello'});
            console.log('sent');
        });
        console.log(server.port);
    """
    child = await asyncio.create_subprocess_exec(
        "node",
        "--input-type=module",
        "-e",
        fixture,
        cwd=Path(__file__).resolve().parents[2],
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
    )
    try:
        port = (await asyncio.wait_for(child.stdout.readline(), 5)).decode().strip()
        fields = {"port": port, "account_id": "aqua", "token": "x" * 43}
        channel = WeixinChannel()
        with pytest.raises(SessionExpired):
            await channel.login({**fields, "account_id": "other"}, {})
        login = await channel.login(fields, {})
        assert login.account_id == "aqua" and login.capabilities == ["direct", "gif_direct", "readback"]
        child.stdin.write(b"receive\n")
        await child.stdin.drain()
        assert await asyncio.wait_for(child.stdout.readline(), 5) == b"sent\n"
        batch = await channel.poll(login.session, "")
        (event,) = batch.events
        assert event.id == "wire" and event.text == "hello"
        assert not (await channel.poll(login.session, batch.cursor)).events
        reply = Outbound(id="attempt", scope="direct", peer=event.peer, reply_to=event.id, text="hi")

        def denied():
            raise ValueError("local rejection")

        with pytest.raises(ValueError, match="local rejection"):
            await channel.send(login.session, reply, denied)
        result = await channel.send(login.session, reply, lambda: None)
        assert result.state == "accepted" and result.receipt == "receipt"
        assert (await channel.readback(login.session, reply, result.receipt)).state == "verified"
        image = _image("image/gif", (Path(__file__).parents[2] / "assets/whale/cheerful.gif").read_bytes())
        media = reply.model_copy(update={"text": "", "image": image, "id": "image"})
        result = await channel.send(login.session, media, lambda: None)
        assert result.state == "accepted"
        history = Outbound.model_validate(media.model_dump())
        assert not history.image.content
        assert (await channel.readback(login.session, history, result.receipt)).state == "verified"
        await channel.logout(login.session)
        with pytest.raises(SessionExpired):
            await channel.poll(login.session, batch.cursor)
    finally:
        if child.returncode is None:
            child.terminate()
        await child.wait()


async def test_personal_weixin_rejects_redirects_and_user_supplied_urls():
    calls = []

    def redirect(request):
        assert request.url.host == "127.0.0.1"
        calls.append(request.url)
        return httpx.Response(307, headers={"location": "https://example.org"}, json={})

    channel = WeixinChannel(httpx.MockTransport(redirect))
    fields = {"account_id": "aqua", "token": "x" * 43}
    for port in ("127.0.0.1:8000", "8000@example.org", "443", "65536", "8000/path"):
        with pytest.raises(ValueError):
            await channel.login({**fields, "port": port}, {})
    assert calls == []
    with pytest.raises(ValueError):
        await channel.login({**fields, "port": "17851"}, {})
    assert len(calls) == 1


async def test_bridge_refused_lookup_does_not_unlock_an_unknown_submission():
    def refused(request):
        assert request.url.path == "/v1/readback"
        return httpx.Response(200, json={"account_id": "aqua", "state": "rejected"})

    channel = WeixinChannel(httpx.MockTransport(refused))
    session = {"account_id": "aqua", "port": "17851", "token": "x" * 43}
    packet = Outbound(id="attempt", scope="direct", peer="friend", text="", image=_image("image/gif", b""))
    assert (await channel.readback(session, packet, "")).state == "uncertain"


@pytest.mark.parametrize("failure", ["ticket", "unsolicited", "invalid_qr", "expired"])
async def test_managed_wechaty_fences_invalid_or_expired_pairing(monkeypatch, failure):
    from tuber_studio.infra.platforms.social_http import SocialHTTP, TransportError

    channel = WeixinChannel(socket="/test/control.sock")
    assert channel.social_profile().fields == []
    assert {f.key for f in WeixinChannel().social_profile().fields} == {"port", "account_id", "token"}

    def host(request):
        assert request.url.path == "/pair"
        data = {"ticket": "other" if failure == "ticket" else "test"}
        if failure == "unsolicited":
            data.update(account_id="fixture", token="x" * 43)
        if failure == "invalid_qr":
            data.update(qr="https://example.com/l/unsafe")
        return httpx.Response(410 if failure == "expired" else 200, json=data)

    monkeypatch.setattr(channel.managed, "client", lambda: SocialHTTP(httpx.MockTransport(host)))
    with pytest.raises(ValueError):
        await channel.login({"port": "8080"}, {})
    with pytest.raises(TransportError if failure == "invalid_qr" else SessionExpired):
        await channel.login({}, {"managed": True, "ticket": "test"})


def test_builtin_channel_registrations_keep_qq_onebot_telegram_and_weixin_isolated():
    registry = ChannelPluginRegistry()
    register_builtin_qq_channels(registry)
    register_builtin_telegram_channels(registry)
    register_builtin_weixin_channels(registry)
    for channel_id in ("qq", "qq_onebot", "telegram", "weixin", "weixin_ilink"):
        plugin = registry.get(channel_id)
        assert plugin is not None
        profile = plugin.social_profile()
        assert profile.id == channel_id and profile.platform == channel_id
        assert "call" not in profile.capabilities
        capabilities = registry.delivery_capabilities(channel_id)
        assert capabilities.inbound_mentions == ("mentions" in profile.capabilities)
        assert capabilities.structured_mentions == ("mention_send" in profile.capabilities)
        assert capabilities.threaded_replies == ("quote" in profile.capabilities)
        registry.set_enabled(channel_id, False)
        disabled = registry.delivery_capabilities(channel_id)
        assert not any((disabled.inbound_mentions, disabled.structured_mentions, disabled.threaded_replies))
        registry.set_enabled(channel_id, True)
    assert "inline_buttons" in registry.get("telegram").social_profile().capabilities
    for non_button in ("qq", "qq_onebot", "weixin", "weixin_ilink"):
        assert "inline_buttons" not in registry.get(non_button).social_profile().capabilities
    # iLink remains strictly reply-only for direct bound-user chat.
    ilink_caps = set(registry.get("weixin_ilink").social_profile().capabilities)
    assert ilink_caps == {"direct", "image_direct", "gif_direct", "receive_voice_direct"}


async def test_telegram_login_poll_webhook_buttons_and_media_send():
    token = "123456:ABCDEF_valid_bot_token_123456"
    secret = "tg-webhook-secret-99"
    sent_requests = []

    def handle(request):
        assert request.url.host == "api.telegram.org"
        method = request.url.path.rsplit("/", 1)[-1]
        sent_requests.append((method, request.content))
        if method == "getMe":
            return httpx.Response(200, json={"ok": True, "result": {"id": 99001, "is_bot": True, "username": "aqua_bot", "first_name": "Aqua"}})
        if method == "getUpdates":
            return httpx.Response(200, json={
                "ok": True,
                "result": [
                    {
                        "update_id": 100,
                        "message": {
                            "message_id": 11,
                            "date": 1725442341,
                            "chat": {"id": 5001, "type": "private"},
                            "from": {"id": 5001, "is_bot": False, "first_name": "Owner"},
                            "text": "你好",
                        },
                    },
                    {
                        "update_id": 101,
                        "message": {
                            "message_id": 12,
                            "date": 1725442342,
                            "chat": {"id": -10077, "type": "supergroup"},
                            "from": {"id": 5002, "is_bot": False, "first_name": "Friend"},
                            "text": "@aqua_bot 来看看",
                            "entities": [{"type": "mention", "offset": 0, "length": 9}],
                            "forward_date": 1725442000,
                            "reply_to_message": {"message_id": 9},
                        },
                    },
                    {
                        "update_id": 102,
                        "callback_query": {
                            "id": "cbq-1",
                            "from": {"id": 5001, "is_bot": False, "first_name": "Owner"},
                            "message": {"message_id": 15, "date": 1725442343, "chat": {"id": 5001, "type": "private"}},
                            "data": "apv:abcdef123456:1234567890ab",
                        },
                    },
                ],
            })
        if method in {"sendMessage", "sendPhoto", "sendAnimation", "sendAudio"}:
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 777}})
        if method == "answerCallbackQuery":
            return httpx.Response(200, json={"ok": True, "result": True})
        return httpx.Response(404, json={"ok": False})

    channel = TelegramChannel(httpx.MockTransport(handle))
    with pytest.raises(ValueError):
        await channel.login({"bot_token": "not-a-token"}, {})
    login = await channel.login({"bot_token": token, "webhook_secret": secret}, {})
    assert login.state == "connected" and login.account_id == "99001"
    session = login.session

    batch = await channel.poll(session, "")
    assert batch.cursor == "103" and len(batch.events) == 3
    dm, grp, cb = batch.events
    assert dm.scope == "direct" and dm.sender == "5001" and dm.conversational
    assert grp.scope == "group" and grp.mentioned and grp.forwarded and grp.quote == "9"
    assert cb.kind == "callback" and not cb.conversational and cb.callback_data == "apv:abcdef123456:1234567890ab"

    raw_cb = json.dumps({
        "update_id": 104,
        "callback_query": {
            "id": "cbq-2",
            "from": {"id": 5001, "is_bot": False, "first_name": "Owner"},
            "message": {"message_id": 15, "date": 1725442344, "chat": {"id": 5001, "type": "private"}},
            "data": "cnl:abcdef123456:1234567890ab",
        },
    }).encode()
    assert (await channel.callback(session, {}, raw_cb)).status == 403
    assert (await channel.callback(session, {"X-Telegram-Bot-Api-Secret-Token": "wrong"}, raw_cb)).status == 403
    ok_hook = await channel.callback(session, {"X-Telegram-Bot-Api-Secret-Token": secret}, raw_cb)
    assert ok_hook.status == 200 and len(ok_hook.events) == 1 and ok_hook.events[0].kind == "callback"

    # Send message with inline buttons + quote
    stages = []
    btn_msg = Outbound(
        id="m1",
        scope="direct",
        peer="5001",
        text="请确认操作",
        reply_to="11",
        quote=True,
        buttons=[[SocialActionButton(label="确认执行", callback_data="apv:abcdef123456:1234567890ab")]],
    )
    delivery = await channel.send(session, btn_msg, lambda upload=False: stages.append(upload))
    assert delivery.state == "verified" and delivery.receipt == "777" and stages == [False]
    last_body = json.loads(sent_requests[-1][1])
    assert last_body["reply_parameters"] == {"message_id": 11}
    assert last_body["reply_markup"]["inline_keyboard"][0][0]["callback_data"] == "apv:abcdef123456:1234567890ab"

    # Send GIF & MP3 voice
    gif_delivery = await channel.send(session, Outbound(id="m2", scope="direct", peer="5001", text="", image=_image("image/gif", b"GIF89a")), lambda upload=False: None)
    assert gif_delivery.state == "verified" and sent_requests[-1][0] == "sendAnimation"
    voice_bytes = b"ID3\x03\x00" + b"\x00" * 32
    voice = SocialVoice(codec="mp3", duration_ms=1500, sha256=hashlib.sha256(voice_bytes).hexdigest(), content=voice_bytes)
    voice_delivery = await channel.send(session, Outbound(id="m3", scope="direct", peer="5001", text="语音口播", voice=voice), lambda upload=False: None)
    assert voice_delivery.state == "verified" and sent_requests[-1][0] == "sendAudio"
    await channel.answer_callback(session, "cbq-1", "已确认")
    assert sent_requests[-1][0] == "answerCallbackQuery"


async def test_telegram_native_mentions_verify_uid_and_utf16_entity_boundaries():
    sent = []
    uid = "5002"
    result_uid = uid
    source = {"message_id": 12, "date": 1725442342, "chat": {"id": -10077, "type": "supergroup"},
              "from": {"id": int(uid), "first_name": "鲸🐳"}, "text": "🐳 @aqua_bot 来看看",
              "entities": [{"type": "mention", "offset": 3, "length": 9}]}

    def handle(request):
        if request.url.path.endswith("getUpdates"):
            return httpx.Response(200, json={"ok": True, "result": [{"update_id": 101, "message": source}]})
        assert request.url.path.endswith("sendMessage")
        body = json.loads(request.content)
        sent.append(body)
        entity, = body["entities"]
        assert entity == {"type": "text_link", "offset": 0, "length": 4, "url": f"tg://user?id={uid}"}
        assert body["text"] == "@鲸🐳 收到" and body["reply_parameters"] == {"message_id": 12}
        return httpx.Response(200, json={"ok": True, "result": {
            "message_id": 888, "chat": {"id": -10077}, "text": body["text"], "reply_to_message": {"message_id": 12},
            "entities": [{"type": "text_mention", "offset": 0, "length": 4, "user": {"id": int(result_uid)}}],
        }})

    channel = TelegramChannel(httpx.MockTransport(handle))
    session = {"bot_id": "99001", "username": "aqua_bot", "bot_token": "test"}
    event, = (await channel.poll(session, "")).events
    assert event.mentioned and event.sender == uid
    for entities in ([], [{"type": "text_mention", "offset": 3, "length": 9, "user": {"id": 99002}}]):
        source["entities"] = entities
        other, = (await channel.poll(session, "")).events
        assert not other.mentioned
    source["entities"] = [{"type": "text_mention", "offset": 3, "length": 9, "user": {"id": 99001}}]
    native, = (await channel.poll(session, "")).events
    assert native.mentioned
    message = Outbound(id="reply", scope="group", peer=event.peer, text="收到", reply_to=event.id,
                       quote=True, mention=uid, context=event.context)
    guards = []
    assert (await channel.send(session, message, lambda **kwargs: guards.append(1))).state == "verified"
    result_uid = "5003"
    ambiguous = await channel.send(session, message, lambda **kwargs: guards.append(1))
    assert ambiguous.state == "uncertain" and ambiguous.receipt == "888"
    wrong = message.model_copy(update={"mention": "5004"})
    assert (await channel.send(session, wrong, pytest.fail)).state == "rejected"
    assert len(sent) == len(guards) == 2


async def test_qq_onebot_isolated_from_open_platform_and_verifies_hmac_and_capabilities():
    import hmac

    secret = "onebot-hmac-secret"
    sent = []
    readback = {"message_id": 888, "sender": {"user_id": 10001}, "message_type": "group", "group_id": 90001,
                "message": [{"type": "reply", "data": {"id": "55"}}, {"type": "at", "data": {"qq": "20002"}},
                            {"type": "text", "data": {"text": "收到"}}]}

    def handle(request):
        assert request.url.host == "127.0.0.1" and request.url.port == 5700
        assert request.headers["authorization"] == "Bearer ob-token"
        action = request.url.path.lstrip("/")
        data = json.loads(request.content)
        sent.append((action, data))
        if action == "get_login_info":
            return httpx.Response(200, json={"status": "ok", "data": {"user_id": 10001, "nickname": "OneBotAqua"}})
        if action in {"send_private_msg", "send_group_msg"}:
            return httpx.Response(200, json={"status": "ok", "data": {"message_id": 888}})
        if action == "get_msg":
            return httpx.Response(200, json={"status": "ok", "data": readback})
        return httpx.Response(404, json={"status": "failed"})

    channel = QQOneBotChannel(httpx.MockTransport(handle))
    login = await channel.login({"port": "5700", "access_token": "ob-token", "webhook_secret": secret}, {})
    assert login.state == "connected" and login.account_id == "10001"
    session = login.session

    payload = json.dumps({
        "post_type": "message",
        "message_type": "group",
        "sub_type": "normal",
        "group_id": 90001,
        "user_id": 20002,
        "message_id": 55,
        "time": 1725442341,
        "sender": {"nickname": "群友"},
        "message": "[CQ:reply,id=40][CQ:at,qq=10001] 你好啊",
    }).encode()
    sig = "sha1=" + hmac.new(secret.encode(), payload, hashlib.sha1).hexdigest()
    assert (await channel.callback(session, {"X-Self-ID": "10001", "X-Signature": "sha1=bad"}, payload)).status == 403
    assert (await channel.callback(session, {"X-Self-ID": "99999", "X-Signature": sig}, payload)).status == 403
    hook = await channel.callback(session, {"X-Self-ID": "10001", "X-Signature": sig}, payload)
    assert hook.status == 200 and len(hook.events) == 1
    ev = hook.events[0]
    assert ev.scope == "group" and ev.mentioned and ev.quote == "40" and ev.text == "你好啊"

    # Forwarded private message is flagged forwarded=True
    fwd = json.dumps({
        "post_type": "message",
        "message_type": "private",
        "sub_type": "friend",
        "user_id": 20002,
        "message_id": 56,
        "time": 1725442342,
        "message": [{"type": "forward", "data": {"id": "fwd-1"}}, {"type": "text", "data": {"text": "CONFIRM-ABCD1234"}}],
    }).encode()
    fwd_sig = "sha1=" + hmac.new(secret.encode(), fwd, hashlib.sha1).hexdigest()
    fwd_ev = (await channel.callback(session, {"X-Self-ID": "10001", "X-Signature": fwd_sig}, fwd)).events[0]
    assert fwd_ev.forwarded is True

    # Rejects inline buttons (not supported on OneBot)
    btn_msg = Outbound(
        id="b1",
        scope="direct",
        peer="20002",
        text="确认",
        buttons=[[SocialActionButton(label="ok", callback_data="apv:1:2")]],
    )
    assert (await channel.send(session, btn_msg, pytest.fail)).state == "rejected"

    # Sends group reply with quote + mention and verifies readback
    msg = Outbound(id="g1", scope="group", peer="90001", text="收到", reply_to="55", quote=True, mention="20002")
    delivery = await channel.send(session, msg, lambda upload=False: None)
    assert delivery.state == "accepted" and delivery.receipt == "888"
    assert sent[-1][0] == "send_group_msg"
    assert [seg["type"] for seg in sent[-1][1]["message"]] == ["reply", "at", "text"]
    assert (await channel.readback(session, msg, "888")).state == "verified"
    readback["message"][1]["data"]["qq"] = "20003"
    assert (await channel.readback(session, msg, "888")).state == "uncertain"
    readback["message"][1]["data"]["qq"] = "20002"
    readback["group_id"] = 90002
    assert (await channel.readback(session, msg, "888")).state == "uncertain"


@pytest.mark.parametrize("wecom_payload", [
    {"account_id": "corp-1", "session": "s", "account_type": "wecom", "capabilities": ["direct"]},
    {"account_id": "corp-1", "session": "s", "puppet": "wechaty-puppet-wxwork", "capabilities": ["direct"]},
    {"account_id": "corp-1", "session": "s", "is_enterprise": True, "capabilities": ["direct"]},
    {"account_id": "corp-1", "session": "s", "capabilities": ["direct", "wecom_group"]},
])
async def test_personal_weixin_rejects_wecom_enterprise_capabilities(wecom_payload):
    def handle(request):
        return httpx.Response(200, json=wecom_payload)

    channel = WeixinChannel(httpx.MockTransport(handle))
    with pytest.raises(ValueError, match="企业微信"):
        await channel.login({"account_id": "corp-1", "port": "17851", "token": "x" * 43}, {})


async def test_ilink_strictly_blocks_proactive_group_quote_mention_buttons_and_voice_send():
    channel = WeixinILinkChannel(httpx.MockTransport(lambda req: pytest.fail("iLink should reject before HTTP")))
    # Proactive (no reply_to)
    assert (await channel.send(_WX, Outbound(id="1", scope="direct", peer="scanner", text="hi"), pytest.fail)).state == "rejected"
    # Group message
    assert (await channel.send(_WX, Outbound(id="2", scope="group", peer="room", text="hi", reply_to="1", context={"message_id": "1", "user_id": "room", "bot_id": "bot", "context_token": "tok"}), pytest.fail)).state == "rejected"
    # Quote
    assert (await channel.send(_WX, Outbound(id="3", scope="direct", peer="scanner", text="hi", reply_to="1", quote=True, context={"message_id": "1", "user_id": "scanner", "bot_id": "bot", "context_token": "tok"}), pytest.fail)).state == "rejected"
    # Buttons
    assert (await channel.send(_WX, Outbound(id="4", scope="direct", peer="scanner", text="hi", reply_to="1", buttons=[[SocialActionButton(label="ok", callback_data="apv:1:2")]], context={"message_id": "1", "user_id": "scanner", "bot_id": "bot", "context_token": "tok"}), pytest.fail)).state == "rejected"
