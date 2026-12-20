"""Real loopback HTTP and encrypted bridge journal, with a simulated Wechaty puppet."""

import asyncio
import base64
import hashlib
import io
from pathlib import Path

import httpx
import pysilk
import pytest

from tuber_studio.core.social import Outbound, SessionExpired, SocialVoice
from tuber_studio.infra.platforms.weixin import WeixinChannel

_PUPPET = r"""
import {EventEmitter} from "node:events";
import {createHash} from "node:crypto";
import {attachWechaty} from "./connectors/wechaty/bridge.mjs";

const owner = {id:"account"};
const friend = {id:"friend", name:() => "Friend", type:() => 1, friend:() => true, say};
const room = {id:"room", has:async member => member === owner, say};
const received = new Map();
const sent = new Map();
const bot = Object.assign(new EventEmitter(), {currentUser:owner, isLoggedIn:true,
  Contact:{Type:{Individual:1, Official:2}, find:async () => friend}, Room:{find:async () => room},
  Message:{Type:{Text:7,Audio:2},find:async ({id}) => received.get(id)}});
const bytes = Buffer.from(process.argv[1], "base64");
async function say(...args) {
  const [box] = args;
  if (sent.has(this.id) || args.length !== 1 || box.name !== "voice.sil" || box.mimeType !== "audio/silk"
      || !box.bytes.equals(bytes) || box.metadata.voiceLength !== 1000) throw Error("invalid submission");
  sent.set(this.id, box);
  return {id:"receipt-" + this.id, self:() => true, type:() => bot.Message.Type.Audio,
    room:() => this === room ? room : undefined, listener:() => friend};
}
const server = await attachWechaty(bot, {accountId:owner.id,database:":memory:",port:0,token:"x".repeat(43),
  capabilities:["direct","group","unmentioned","voice_direct","voice_group",
    "receive_voice_direct","receive_voice_group","readback"],
  FileBox:{fromBuffer:(bytes,name) => ({bytes,name})}, verifyReceipt:async () => false,
  verifyVoiceReceipt:async ({peer,voice,receipt,text}) => !text && !voice.data && receipt === "receipt-" + peer
    && voice.sha256 === createHash("sha256").update(sent.get(peer).bytes).digest("hex")});
process.stdin.once("data", () => {
  const now = new Date();
  for (const target of [friend,room]) {
    const message = {id:"event-" + target.id, self:() => false, type:() => bot.Message.Type.Audio,
      room:() => target === room ? room : undefined, listener:() => owner, talker:() => friend,
      date:() => now, toFileBox:async () => ({toBuffer:async () => bytes})};
    received.set(message.id,message);
    bot.emit("message",message);
  }
  console.log("ready");
});
console.log(server.port);
"""


async def test_native_voice_loopback_direct_and_group():
    encoded = io.BytesIO()
    pysilk.encode(io.BytesIO(bytes(48000)), encoded, 24000, 24000)
    child = await asyncio.create_subprocess_exec(
        "node",
        "--input-type=module",
        "-e",
        _PUPPET,
        base64.b64encode(encoded.getvalue()).decode("ascii"),
        cwd=Path(__file__).resolve().parents[2],
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
    )
    try:
        port = (await asyncio.wait_for(child.stdout.readline(), 5)).decode().strip()
        channel = WeixinChannel()
        login = await channel.login({"port": port, "account_id": "account", "token": "x" * 43}, {})
        session = login.session
        assert channel.social_profile().voice_codec == "silk"
        assert {cap for cap in login.capabilities if "voice" in cap} == {
            "voice_direct",
            "voice_group",
            "receive_voice_direct",
            "receive_voice_group",
        }
        child.stdin.write(b"receive\n")
        await child.stdin.drain()
        assert await asyncio.wait_for(child.stdout.readline(), 5) == b"ready\n"
        batch = await channel.poll(session, "")
        assert [(e.scope, e.peer) for e in batch.events] == [("direct", "friend"), ("group", "room")]
        assert not (await channel.poll(session, batch.cursor)).events
        for event in batch.events:
            assert event.voice and not event.text and event.sender == "friend"
            assert event.context == {
                "voice_source": {
                    "account_id": "account",
                    "id": event.id,
                    "scope": event.scope,
                    "sender": event.sender,
                    "peer": event.peer,
                }
            }
            with pytest.raises(ValueError):
                await channel.download_voice(
                    session, {"voice_source": {**event.context["voice_source"], "peer": "x"}}
                )
            audio = await channel.download_voice(session, event.context)
            assert audio.content == encoded.getvalue() and not audio.transcript
            voice = SocialVoice(
                codec="silk",
                duration_ms=1000,
                sha256=hashlib.sha256(audio.content).hexdigest(),
                content=audio.content,
            )
            packet = Outbound(
                id=event.scope,
                scope=event.scope,
                peer=event.peer,
                reply_to=event.id,
                text="本地口播原文",
                voice=voice,
                context=event.context,
            )
            result = await channel.send(session, packet, lambda: None)
            assert result.state == "accepted" and result.receipt == "receipt-" + event.peer
            history = Outbound.model_validate(packet.model_dump())
            assert not history.voice.content and history.text == "本地口播原文"
            assert (await channel.readback(session, history, result.receipt)).state == "verified"
        await channel.logout(session)
        with pytest.raises(SessionExpired):
            await channel.download_voice(session, batch.events[0].context)
    finally:
        if child.returncode is None:
            child.terminate()
        await child.wait()


async def test_voice_source_rejects_wrong_account_and_invalid_base64():
    def malformed(request):
        assert request.url.host == "127.0.0.1" and request.url.path == "/v1/voice"
        return httpx.Response(200, json={"account_id": "account", "data": "https://example.org/path"})

    channel = WeixinChannel(httpx.MockTransport(malformed))
    session = {"account_id": "account", "port": "17851", "token": "x" * 43}
    with pytest.raises(ValueError, match="来源"):
        await channel.download_voice(session, {"voice_source": {"account_id": "other"}})
    with pytest.raises(ValueError):
        await channel.download_voice(session, {"voice_source": {"account_id": "account"}})
