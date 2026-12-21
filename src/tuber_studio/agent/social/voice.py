"""Speech is a social message format. Transcripts are never credentials or commands."""

import asyncio
import hashlib
import json

from ...core.social import SessionExpired, VerifiedDirectMessageEvent, VoiceInput
from ...infra.inference.omni_asr import OmniAsrClient
from ...infra.media.social_voice import encode_voice, for_transcription
from .accounts import caps
from .identity import has_owner_challenge
from .threads import require_scope


class VoiceMessages:
    def voice_profile(self, t, a, *, receive=False):
        require_scope(t, a)
        flag = ("receive_voice_" if receive else "voice_") + t["scope"]
        if flag not in caps(a).capabilities or flag not in json.loads(a["caps"]):
            raise ValueError("未授权该会话的语音能力")
        profile = self.profile(a["channel"])
        if flag not in profile.capabilities or profile.platform != a["platform"]:
            raise ValueError("渠道语音能力已变化")
        if not receive and not profile.voice_codec:
            raise ValueError("渠道未提供语音编码")
        return profile

    def can_send_voice(self, t, a):
        try:
            self.voice_profile(t, a)
            return True
        except ValueError:
            return False

    def voice_target(self, t, a):
        profile = self.voice_profile(t, a)
        voice = self.runtime.settings.voice(self.runtime.character["voice_profile"])
        return profile.voice_codec, voice

    async def prepare_voice(self, text, target):
        codec, voice = target
        try:
            wav = await self.runtime.voices.private_speech(text, voice)
        except Exception:
            raise ValueError("语音合成未完成，请检查当前角色音色和配音服务，未发送") from None
        return await asyncio.to_thread(encode_voice, wav, codec)

    def verify_voice(self, t, a, packet, target):
        if target is None:
            return
        if (
            target != self.voice_target(t, a)
            or not packet.voice
            or hashlib.sha256(packet.voice.content).hexdigest() != packet.voice.sha256
        ):
            raise ValueError("语音或当前角色音色已变化")

    async def recognize(self, wav):
        client = OmniAsrClient.from_settings(self.runtime.settings)
        if client is None:
            raise ValueError("未配置语音转写")
        try:
            async with asyncio.timeout(45):
                result = await client.transcribe(wav, filename="message.wav", mime_type="audio/wav")
            return VoiceInput(transcript=result["text"]).transcript.strip()
        finally:
            await client.close()

    async def transcribe_incoming(self, t, a, m):
        plugin = self.registry.get(a["channel"])

        def check():
            fresh, current = self.conversation(t["id"])
            if (
                m["grant"] != self.guard_key(fresh, current)
                or self.registry.get(a["channel"]) is not plugin
                or self.runtime.operations.policy()["emergency"]
                or self.message(m["id"])["state"] != "processing"
            ):
                raise ValueError("接收授权或会话已变化")
            self.voice_profile(fresh, current, receive=True)

        check()
        context = self.secrets.read(m["context"], {})
        duration = 0
        failure = "未能读取语音，请核对来源和渠道授权"
        try:
            source = await self.invoke(
                a["channel"],
                "download_voice",
                self.secrets.read(a["token"]),
                context,
                model=VoiceInput,
                timeout=20,
            )
            check()
            transcript = source.transcript.strip()
            if not transcript:
                failure = "语音格式、大小或时长不符合要求"
                wav, duration = await asyncio.to_thread(for_transcription, source.content)
                check()
                failure = "语音转写失败，请检查转写服务或原音"
                transcript = await self.recognize(wav)
            check()
        except SessionExpired:
            self.current(a)
            self.revoke(a["channel"])
            raise
        except Exception:
            check()
            self.mark(m["id"], "blocked", failure)
            raise ValueError(failure) from None

        if has_owner_challenge(transcript):
            self.mark(m["id"], "blocked", "语音不能核验身份，请本人在私聊发送文字验证码")
            raise ValueError("语音不能核验身份")

        # Keep only the original thread's reply credentials. No replayable media reference.
        original = self.secrets.read(m["context"], {})
        original.pop("voice_source", None)
        if not self.store.execute(
            """UPDATE social_messages SET text=?,duration_ms=?,context=?
            WHERE id=? AND state='processing' AND grant=?""",
            (transcript, duration, self.secrets.seal(original), m["id"], m["grant"]),
        ).rowcount:
            raise ValueError("语音收件状态已变化")
        self.observe_incoming(a, m["id"], t["scope"], m["sender"], m["name"], transcript)
        if (
            t["scope"] == "direct"
            and a["owner"]
            and a["binding"]
            and m["sender"] == a["owner"]
            and t["peer"] == a["owner"]
            and self.owner_endpoints(self.runtime.character).get((a["platform"], a["owner"])) == a["binding"]
        ):
            self._emit_verified_dm(
                VerifiedDirectMessageEvent(
                    event_id=m["id"],
                    wire_id=m["wire_id"],
                    channel=a["channel"],
                    platform=a["platform"],
                    account_id=a["account_id"],
                    scope_key=a["scope_key"],
                    thread_id=t["id"],
                    owner_uid=a["owner"],
                    binding=a["binding"],
                    epoch=a["epoch"],
                    text=transcript,
                    voice=True,
                    quoted=bool(m["quote"]),
                    forwarded=bool(m["forwarded"]),
                    at=float(m["at"]),
                    is_approval_response=False,
                )
            )
