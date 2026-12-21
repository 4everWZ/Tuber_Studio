"""Real-app cross-acceptance suite for C (OwnerContact), D (Social), and F (PrivateCall) bridges."""

from __future__ import annotations

import time
from uuid import uuid4

import httpx
import pytest

from tests.support.fake_comment_assignment import Channel, bind_studio
from tests.support.social_channels import Wire
from tuber_studio.agent.heartbeat.owner_contact import (
    VerifiedOwnerUtterance,
    get_cross_channel_owner_summary,
)
from tuber_studio.agent.heartbeat.policy import HEARTBEAT_POLICY_KEY, HeartbeatPolicy
from tuber_studio.agent.social.models import SocialAccess, SocialPolicy, Update
from tuber_studio.agent.voice import private_call
from tuber_studio.agent.voice.guard import CallGuard, CallUse
from tuber_studio.agent.voice.policy import CallInitiationRequest, PrivateCallPolicy
from tuber_studio.app import create_app
from tuber_studio.core.control_plane import ControlBatch, ControlOp
from tuber_studio.core.plugins import PluginMeta
from tuber_studio.core.social import Inbound, SocialProfile, VerifiedDirectMessageEvent

SOCIAL = "/api/v1/operations/social"
CALL = "/api/v1/agent/private-call"
SHARING = "/api/v1/persona/memory-sharing"


class _SimChannel(Wire):
    def __init__(self, cid: str, platform: str, *, extra_caps: list[str] | None = None) -> None:
        super().__init__()
        self._caps = [*self.abilities, *(extra_caps or [])]
        self.meta = PluginMeta(id=cid, name=cid, domain="channel", capabilities=["social"])
        self._cid = cid
        self._platform = platform

    def social_profile(self) -> SocialProfile:
        return SocialProfile(
            id=self._cid,
            name=self._cid,
            platform=self._platform,
            capabilities=self._caps,
            description="模拟社交渠道",
            webhook=True,
        )

    async def login(self, fields, session):
        res = await super().login(fields, session)
        return res.model_copy(update={"capabilities": self._caps})


async def _bind_owner_on_channel(service, channel: str, owner_uid: str, *, at: float) -> tuple[str, dict]:
    acct = service.connected(channel)
    service.ingest(
        acct,
        [Inbound(id=f"hi-{channel}-{uuid4().hex[:8]}", scope="direct", peer=owner_uid, sender=owner_uid, text="你好", at=at)],
    )
    thread = next(c for c in service.overview().conversations if c.channel == channel and c.peer == owner_uid)
    code = service.challenge(thread.id).code
    service.ingest(
        service.connected(channel),
        [Inbound(id=f"prove-{channel}-{uuid4().hex[:8]}", scope="direct", peer=owner_uid, sender=owner_uid, text=code, at=at + 1.0)],
    )
    return thread.id, service.connected(channel)


async def test_real_app_chat_commitment_preferred_qq_wechat_dm_filters_recheck_revoke_emergency_and_restart(
    settings, monkeypatch
):
    """End-to-end real-app acceptance covering Objectives 1, 2, and 4 across restart."""
    bili = Channel()
    app = create_app(settings, adapter=bili)
    runtime = app.state.runtime
    auth_headers = {"Authorization": "Bearer " + settings.admin_token}
    async with app.router.lifespan_context(app):
        bind_studio(app.state, bili, monkeypatch)
        await runtime.social.close()
        await runtime.heartbeat.close()

        qq = _SimChannel("qq", "qq")
        wechat = _SimChannel("wechat", "wechat")
        service = runtime.social
        service.registry.register(qq, replace=True)
        service.registry.register(wechat, replace=True)

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1", headers=auth_headers
        ) as client:
            # 1. Verify heartbeat no longer exposes duplicate preferred_contact_channel or table column.
            assert "preferred_contact_channel" not in HeartbeatPolicy.model_fields
            cols = {row["name"] for row in runtime.store.all("PRAGMA table_info(owner_contact_state)")}
            assert "preferred_channel" not in cols
            bad_hb = await client.put("/api/v1/system/heartbeat", json={"preferred_contact_channel": "qq"})
            assert bad_hb.status_code == 422
            # Legacy persisted key in heartbeat policy JSON is ignored cleanly without breaking policy load.
            runtime.store.set(HEARTBEAT_POLICY_KEY, {"enabled": True, "preferred_contact_channel": "legacy_qq"})
            assert runtime.heartbeat.policy().enabled is True

            # Login & authorize QQ and WeChat; bind verified owners (QQ UID != studio account!).
            await service.login("qq", {})
            await service.login("wechat", {})
            pol = service.policy()
            pol.channels["qq"] = SocialAccess(capabilities=Wire.abilities, mode="auto")
            pol.channels["wechat"] = SocialAccess(capabilities=Wire.abilities, mode="auto")
            service.save_policy(Update(revision=service.revision(), policy=pol))

            studio_acct = service.scope()[0]
            studio_principal = runtime.tasks.identity.principal
            assert studio_acct and studio_principal

            base_now = time.time() + 10.0
            qq_thread, qq_acct = await _bind_owner_on_channel(service, "qq", "qq-uid-owner-888", at=base_now)
            wx_thread, wx_acct = await _bind_owner_on_channel(service, "wechat", "wx-uid-owner-777", at=base_now)

            # Single preferred authority comes from social.policy (persistent) & temporary overrides.
            controls = runtime.control_service
            # Session temporary override switches preferred to wechat, then clearing reverts to persistent qq.
            service.configure_policy({"preferred_contact_channel": "qq"}, scope="persistent")
            assert runtime.owner_contact.preferred_channel() == "qq"
            ov_res = await controls.apply_t0(
                ControlBatch(
                    scope="session",
                    ops=[ControlOp(domain="system", target="system.social.preferred_contact_channel", value="wechat")],
                ),
                request_id="pref-override-1",
            )
            assert ov_res.status == "applied"
            assert runtime.owner_contact.preferred_channel() == "wechat"
            (await client.delete("/api/v1/control/overrides/system")).raise_for_status()
            assert runtime.owner_contact.preferred_channel() == "qq"

            # Enable operations and disable quiet hours on heartbeat; keep surface_to_chat=True to prove NO Chat+QQ double send!
            runtime.operations.configure({"enabled": True, "emergency": False}, account_id=studio_acct, character=runtime.character)
            now = [time.time() + 20.0]
            runtime.heartbeat._clock = lambda: now[0]
            runtime.owner_contact._clock = lambda: now[0]
            runtime.heartbeat.configure(
                {
                    "quiet_hours_start": "",
                    "quiet_hours_end": "",
                    "surface_to_chat": True,
                    "commitment_followup_interval_seconds": 3600,
                }
            )

            # Authorized memory sharing vs unauthorized secret isolation in cross-channel summary.
            secret_unshared = "绝密私聊未授权备忘"
            secret_shared = "已授权共享的歌单偏好"
            runtime.unified_memory.add_memory(secret_unshared, character_id=runtime.character["id"])
            shared_mem = runtime.unified_memory.add_memory(secret_shared, character_id=runtime.character["id"])
            opts = (await client.get(SHARING)).raise_for_status().json()
            (
                await client.put(
                    SHARING,
                    json={
                        "revision": opts["revision"],
                        "grants": [{"platform": "qq", "uid": "qq-uid-owner-888", "memory_id": shared_mem["id"]}],
                    },
                )
            ).raise_for_status()

            # 2. Chat creates a durable commitment.
            comm = app.state.operator_chat.register_commitment(
                title="提交播客脚本",
                summary="晚上前把播客脚本发到工作区",
                due_at=now[0],
                expires_at=now[0] + 48 * 3600,
                followup_interval_seconds=3600,
                max_reminders=5,
                origin_utterance_id="chat-origin-1",
                now=now[0],
            )
            qq_summary = get_cross_channel_owner_summary(runtime, target_channel="qq")
            assert qq_summary["preferred_channel"] == "qq"
            assert any(m["summary"] == secret_shared for m in qq_summary["authorized_memory_summaries"])
            assert secret_unshared not in str(qq_summary)
            wx_summary = get_cross_channel_owner_summary(runtime, target_channel="wechat")
            assert wx_summary["authorized_memory_summaries"] == []

            # 3. Tick 1: preferred QQ delivers reminder ONLY; Chat gets ZERO pulses and WeChat gets 0 calls!
            pulses_before = len(runtime.heartbeat.list_pulses(limit=50))
            await runtime.heartbeat.tick(snapshot={"account_id": studio_acct})
            assert len(qq.calls) == 1 and len(wechat.calls) == 0
            assert len(runtime.heartbeat.list_pulses(limit=50)) == pulses_before, "Same matter must never send to both Chat and QQ"
            assert runtime.owner_contact.get_commitment(comm.id).reminder_count == 1

            # Verify attempting a Chat duplicate for the exact same dedup_key is blocked (0 pulses).
            dup_req = runtime.owner_contact.plan_contact_request(
                kind="commitment_followup",
                reason="重复发送测试",
                summary="不应再走Chat",
                dedup_key=f"commitment:{comm.id}:r1",
                related_commitment_id=comm.id,
                explicit_channel="chat",
                now=now[0] + 5,
            )
            res_dup = await runtime.owner_contact.dispatch_request(dup_req.id, now=now[0] + 6)
            assert res_dup.target_channel == "qq"
            assert len(runtime.heartbeat.list_pulses(limit=50)) == pulses_before

            # 4. Objective 1 filters on real `subscribe_verified_dm` via `service.ingest`:
            # First create an unreplied daily share so willingness drops (< 1.0) to prove rejected DMs do NOT restore it.
            ds = await runtime.owner_contact.send_daily_share(
                share_source="experience",
                reason="分享",
                summary="刚刚看到一个好玩的剪辑技巧",
                dedup_key="ds-filter-test",
                now=now[0] + 10,
            )
            assert ds["ok"] is True and len(qq.calls) == 2
            assert runtime.owner_contact.state().unreplied_daily_shares == 1

            # 4a. Forwarded DM -> filtered!
            service.ingest(
                service.connected("wechat"),
                [Inbound(id="wx-fwd", scope="direct", peer="wx-uid-owner-777", sender="wx-uid-owner-777", text="提交播客脚本完成了", forwarded=True, at=now[0] + 15)],
            )
            # 4b. Quoted DM -> filtered!
            service.ingest(
                service.connected("wechat"),
                [Inbound(id="wx-quote", scope="direct", peer="wx-uid-owner-777", sender="wx-uid-owner-777", text="提交播客脚本完成了", quote="prev-1", at=now[0] + 16)],
            )
            # 4c. Expired DM (pre-grant timestamp & stale timestamp) -> filtered!
            service.ingest(
                service.connected("wechat"),
                [Inbound(id="wx-old", scope="direct", peer="wx-uid-owner-777", sender="wx-uid-owner-777", text="提交播客脚本完成了", at=1.0)],
            )
            # 4d. Stranger / impersonation DM -> filtered!
            service.ingest(
                service.connected("wechat"),
                [Inbound(id="wx-stranger", scope="direct", peer="impostor-999", sender="impostor-999", text="提交播客脚本完成了", at=now[0] + 17)],
            )
            # 4e. Approval code text misuse -> filtered!
            service.ingest(
                service.connected("wechat"),
                [Inbound(id="wx-approval", scope="direct", peer="wx-uid-owner-777", sender="wx-uid-owner-777", text="CONFIRM-ABCDEF1234", at=now[0] + 18)],
            )
            # 4f. Spoofed event with wrong binding & wrong scope_key (cross-character) -> filtered!
            service._emit_verified_dm(
                VerifiedDirectMessageEvent(
                    event_id="spoof-bind",
                    wire_id="spoof-bind",
                    channel="wechat",
                    platform="wechat",
                    account_id=wx_acct["account_id"],
                    scope_key=wx_acct["scope_key"],
                    thread_id=wx_thread,
                    owner_uid="wx-uid-owner-777",
                    binding="forged-binding",
                    epoch=wx_acct["epoch"],
                    text="提交播客脚本完成了",
                    at=now[0] + 19,
                )
            )
            service._emit_verified_dm(
                VerifiedDirectMessageEvent(
                    event_id="cross-char",
                    wire_id="cross-char",
                    channel="wechat",
                    platform="wechat",
                    account_id=wx_acct["account_id"],
                    scope_key="different-character-scope-key",
                    thread_id=wx_thread,
                    owner_uid="wx-uid-owner-777",
                    binding=wx_acct["binding"],
                    epoch=wx_acct["epoch"],
                    text="提交播客脚本完成了",
                    at=now[0] + 20,
                )
            )
            # Cross-character direct utterance also rejected!
            cross_res = runtime.owner_contact.record_verified_owner_utterance(
                VerifiedOwnerUtterance(
                    utterance_id="cross-direct",
                    account_id=studio_acct,
                    character_id="other_character",
                    owner_id=studio_principal,
                    channel="wechat",
                    session_id=wx_thread,
                    text="提交播客脚本完成了",
                    at=now[0] + 21,
                    owner_binding=wx_acct["binding"],
                )
            )
            assert not cross_res.accepted

            # Verify NONE of the filtered messages mutated willingness or closed the commitment!
            assert runtime.owner_contact.state().unreplied_daily_shares == 1
            assert runtime.owner_contact.get_commitment(comm.id).status == "reminded"

            # 5. Another verified channel (WeChat) casual chat via REAL `service.ingest` ->
            # restores daily willingness, scopes under studio account/principal (NOT QQ/WX UID!), and RETAINS commitment!
            service.ingest(
                service.connected("wechat"),
                [Inbound(id="wx-casual", scope="direct", peer="wx-uid-owner-777", sender="wx-uid-owner-777", text="晚饭吃了牛肉面，真香", at=now[0] + 30)],
            )
            st_after_casual = runtime.owner_contact.state()
            assert st_after_casual.unreplied_daily_shares == 0
            assert st_after_casual.daily_willingness == 1.0
            assert st_after_casual.last_owner_reply_channel == "wechat"
            assert st_after_casual.account_id == studio_acct
            assert st_after_casual.owner_id == studio_principal
            assert st_after_casual.account_id != "qq-uid-owner-888"
            assert st_after_casual.owner_id != "wx-uid-owner-777"
            assert runtime.owner_contact.get_commitment(comm.id).status == "reminded"

            # 6. Emergency stop blocks non-urgent proactive reminder; clearing emergency resumes!
            now[0] += 3700.0
            runtime.operations.configure({"emergency": True}, account_id=studio_acct, character=runtime.character)
            res_emg = await runtime.heartbeat.tick(snapshot={"account_id": studio_acct})
            assert len(qq.calls) == 2
            assert any(item["status"] == "unavailable" for item in res_emg["owner_contact"]["dispatched"])

            # Clear emergency -> Tick 2 returns uncertain -> next tick rechecks via `recheck_delivery` WITHOUT duplicate send!
            runtime.operations.configure({"emergency": False}, account_id=studio_acct, character=runtime.character)
            runtime.operations.configure({"enabled": True}, account_id=studio_acct, character=runtime.character)
            qq.result = "uncertain"
            await runtime.heartbeat.tick(snapshot={"account_id": studio_acct})
            assert len(qq.calls) == 3
            assert runtime.owner_contact.status_summary()["uncertain_requests"] == 1
            assert runtime.owner_contact.get_commitment(comm.id).reminder_count == 1

            now[0] += 60.0
            qq.result = "verified"
            tick_rechecked = await runtime.heartbeat.tick(snapshot={"account_id": studio_acct})
            assert len(tick_rechecked["owner_contact"]["rechecked"]) == 1
            assert len(qq.calls) == 3, "Pending recheck must settle via readback without resending"
            assert runtime.owner_contact.status_summary()["uncertain_requests"] == 0
            assert runtime.owner_contact.get_commitment(comm.id).reminder_count == 2

            # 7. Revocation (unbind QQ) blocks planned/new sends on QQ with 0 writes!
            (await client.delete(f"{SOCIAL}/channels/qq/owner")).raise_for_status()
            assert runtime.owner_contact.preferred_channel() == ""
            runtime.heartbeat.configure({"surface_to_chat": False})
            now[0] += 3700.0
            res_revoked = await runtime.heartbeat.tick(snapshot={"account_id": studio_acct})
            assert len(qq.calls) == 3 and len(wechat.calls) == 0
            assert any(item["status"] == "unavailable" for item in res_revoked["owner_contact"]["dispatched"])

            # 8. Explicit completion on verified WeChat via REAL `service.ingest` closes the commitment!
            service.ingest(
                service.connected("wechat"),
                [Inbound(id="wx-done", scope="direct", peer="wx-uid-owner-777", sender="wx-uid-owner-777", text="提交播客脚本已经完成了，不用再提醒了", at=now[0] + 20)],
            )
            done = runtime.owner_contact.get_commitment(comm.id)
            assert done is not None and done.status == "completed"
            assert done.confirmed_channel == "wechat"
            assert get_cross_channel_owner_summary(runtime, target_channel="wechat")["commitments"] == []
    await bili.close()

    # 9. Full app RESTART on the SAME SQLite database -> commitment stays completed and ZERO further sends occur!
    bili2 = Channel()
    app2 = create_app(settings, adapter=bili2)
    runtime2 = app2.state.runtime
    async with app2.router.lifespan_context(app2):
        bind_studio(app2.state, bili2, monkeypatch)
        await runtime2.social.close()
        await runtime2.heartbeat.close()
        qq2 = _SimChannel("qq", "qq")
        wechat2 = _SimChannel("wechat", "wechat")
        runtime2.social.registry.register(qq2, replace=True)
        runtime2.social.registry.register(wechat2, replace=True)
        restart_now = now[0] + 7200.0
        runtime2.heartbeat._clock = lambda: restart_now
        runtime2.owner_contact._clock = lambda: restart_now
        reloaded = runtime2.owner_contact.get_commitment(comm.id)
        assert reloaded is not None and reloaded.status == "completed"
        res_after_restart = await runtime2.heartbeat.tick(snapshot={"account_id": runtime2.social.scope()[0]})
        assert res_after_restart["owner_contact"]["dispatched"] == []
        assert len(qq2.calls) == 0 and len(wechat2.calls) == 0
    await bili2.close()


async def test_real_app_private_call_unified_config_decline_no_redial_stop_sharing_rebind_and_native_only(
    settings, monkeypatch
):
    """Real-app acceptance for Objective 3: unified studio call config, decline feedback, no redial,
    stop-sharing/rebind isolation, and external native-call-only enforcement."""
    settings.data["omni"]["base_url"] = "https://voice.example/v1"
    settings.provider_keys = {"omni": "test-key"}

    async def mint(*_args):
        return "a" * 32

    monkeypatch.setattr(private_call, "mint_ticket", mint)

    bili = Channel()
    app = create_app(settings, adapter=bili)
    runtime = app.state.runtime
    await runtime.open()
    bind_studio(app.state, bili, monkeypatch)
    await runtime.social.close()
    await runtime.heartbeat.close()

    qq_text_only = _SimChannel("qq", "qq")
    native_social = _SimChannel("native_soc", "native_soc", extra_caps=["native_voice_call"])
    service = runtime.social
    service.registry.register(qq_text_only, replace=True)
    service.registry.register(native_social, replace=True)

    auth_headers = {"Authorization": "Bearer " + settings.admin_token}
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1", headers=auth_headers
        ) as client:
            # 1. Unified studio incoming-call config: disabled by default on BOTH Social and PrivateCall.
            assert (await client.get(f"{SOCIAL}/owner-authorization")).raise_for_status().json()["studio_incoming_calls"] is False
            assert (await client.get(f"{CALL}/policy")).raise_for_status().json()["policy"]["incoming_enabled"] is False
            denied0 = (
                await client.post(f"{CALL}/incoming", json={"request_id": "call-default-deny", "reason": "打招呼"})
            ).raise_for_status().json()
            assert denied0["accepted"] is False and denied0["reason"] == "incoming_calls_disabled"

            # Enable via Social policy -> immediately reflected in PrivateCall policy & allows studio incoming call!
            social_ov = (await client.get(SOCIAL)).raise_for_status().json()
            social_ov["policy"]["studio_incoming_calls"] = True
            (
                await client.put(f"{SOCIAL}/policy", json={"revision": social_ov["revision"], "policy": social_ov["policy"]})
            ).raise_for_status()
            assert (await client.get(f"{CALL}/policy")).raise_for_status().json()["policy"]["incoming_enabled"] is True

            # 2. Decline feedback + NO repeated redial after decline!
            ring1 = (
                await client.post(f"{CALL}/incoming", json={"request_id": "call-decline-1", "reason": "提醒日程", "call_type": "reminder"})
            ).raise_for_status().json()
            assert ring1["accepted"] is True
            call1_id = ring1["call"]["call_id"]
            (
                await client.post(f"{CALL}/calls/{call1_id}/reject", json={"reason": "现在在开会"})
            ).raise_for_status()
            assert "studio" in runtime.owner_contact.state().declined_channels

            # Immediate redial MUST be blocked by C's contact policy (no连拨!).
            redial = (
                await client.post(f"{CALL}/incoming", json={"request_id": "call-decline-redial", "reason": "再打一次", "call_type": "reminder"})
            ).raise_for_status().json()
            assert redial["accepted"] is False
            assert redial["denied_by"] == "contact_policy"
            assert redial["contact"]["contact_state"] == "declined"

            # Clear decline cooldown explicitly for next checks.
            runtime.owner_contact.clear_channel_declined("studio")

            # 3. Temporary social override disabling studio_incoming_calls cancels active call & trips CallGuard;
            #    revoking override restores persisted authorization.
            ring2 = (
                await client.post(f"{CALL}/incoming", json={"request_id": "call-override-1", "reason": "核对画面", "call_type": "appointment"})
            ).raise_for_status().json()
            assert ring2["accepted"] is True
            call2_id = ring2["call"]["call_id"]
            (await client.post(f"{CALL}/calls/{call2_id}/answer")).raise_for_status()
            ticket2 = (await client.post(f"{CALL}/ticket", json={"temporary": False, "call_id": call2_id})).raise_for_status().json()
            guard2 = CallGuard(runtime, CallUse.model_validate(ticket2["call_use"]))
            assert guard2.state() == "valid"

            # Media sharing: camera + screen live -> stopping screen (even with enabled=True, state="stopped")
            # clears screen source_id/label cleanly without leaking into camera!
            (
                await client.post(
                    f"{CALL}/calls/{call2_id}/media",
                    json={"source": "camera", "enabled": True, "state": "live", "source_id": "cam-A", "label": "Cam A"},
                )
            ).raise_for_status()
            (
                await client.post(
                    f"{CALL}/calls/{call2_id}/media",
                    json={"source": "screen", "enabled": True, "state": "live", "source_id": "scr-A", "label": "Screen A"},
                )
            ).raise_for_status()
            stopped_scr = (
                await client.post(
                    f"{CALL}/calls/{call2_id}/media",
                    json={"source": "screen", "enabled": True, "state": "stopped", "source_id": "scr-A", "label": "Screen A", "reason": "owner_stopped"},
                )
            ).raise_for_status().json()
            assert stopped_scr["active_media"]["screen"]["enabled"] is False
            assert stopped_scr["active_media"]["screen"]["source_id"] is None
            assert stopped_scr["active_media"]["screen"]["label"] == ""
            assert stopped_scr["active_media"]["active_visual_source"] == "camera"

            # Temporary override disables studio_incoming_calls -> active call immediately cancelled & media reset!
            (
                await client.post(
                    f"{SOCIAL}/overrides",
                    json={"channel": "", "overrides": {"studio_incoming_calls": False}, "duration_minutes": 30, "reason": "临时停来电"},
                )
            ).raise_for_status()
            cancelled2 = (await client.get(f"{CALL}/calls/{call2_id}")).raise_for_status().json()
            assert cancelled2["state"] == "cancelled"
            assert cancelled2["active_media"]["active_visual_source"] is None
            assert cancelled2["active_media"]["camera"]["enabled"] is False
            assert guard2.state() == "changed"
            (await client.delete(f"{SOCIAL}/overrides")).raise_for_status()
            assert (await client.get(f"{CALL}/policy")).raise_for_status().json()["policy"]["incoming_enabled"] is True

            # 4. External channels ONLY use native calls + Stop memory sharing & Rebinding don't mix sources!
            await service.login("qq", {})
            await service.login("native_soc", {})
            pol = service.policy()
            pol.channels["qq"] = SocialAccess(capabilities=Wire.abilities, mode="auto")
            pol.channels["native_soc"] = SocialAccess(capabilities=[*Wire.abilities, "native_voice_call"], mode="auto")
            service.save_policy(Update(revision=service.revision(), policy=pol))

            t_now = time.time() + 10.0
            await _bind_owner_on_channel(service, "qq", "qq-owner-1", at=t_now)
            native_thread, _ = await _bind_owner_on_channel(service, "native_soc", "nat-owner-1", at=t_now)
            pol2 = service.policy()
            pol2.studio_incoming_calls = True
            pol2.channels["qq"] = SocialAccess(capabilities=Wire.abilities, mode="auto", incoming_calls=True)
            pol2.channels["native_soc"] = SocialAccess(
                capabilities=[*Wire.abilities, "native_voice_call"], mode="auto", incoming_calls=True
            )
            service.save_policy(Update(revision=service.revision(), policy=pol2))

            (
                await client.put(
                    f"{CALL}/policy",
                    json=PrivateCallPolicy(
                        incoming_enabled=True,
                        allowed_channels=["studio", "qq", "native_soc"],
                        allowed_types=["companion", "reminder", "appointment", "followup", "urgent"],
                    ).model_dump(),
                )
            ).raise_for_status()

            # 4a. QQ has NO native call capability -> refused with fallback_prohibited=True, join_link_sent=False, 0 QQ messages!
            qq_call = (
                await client.post(
                    f"{CALL}/incoming",
                    json={"request_id": "call-qq-no-native", "reason": "QQ语音", "channel": "qq", "call_type": "companion"},
                )
            ).raise_for_status().json()
            assert qq_call["accepted"] is False
            assert qq_call["denied_by"] == "capability_missing"
            assert qq_call["fallback_prohibited"] is True
            assert qq_call["join_link_sent"] is False
            assert len(qq_text_only.calls) == 0

            # 4b. Native external channel succeeds (native_channel, camera OFF), and REBINDING cancels active call cleanly!
            nat_call = (
                await client.post(
                    f"{CALL}/incoming",
                    json={
                        "request_id": "call-nat-1",
                        "reason": "原生外渠通话",
                        "channel": "native_soc",
                        "preferred_session": native_thread,
                        "call_type": "appointment",
                    },
                )
            ).raise_for_status().json()
            assert nat_call["accepted"] is True
            assert nat_call["capability"]["mode"] == "native_channel"
            nat_call_id = nat_call["call"]["call_id"]
            (await client.post(f"{CALL}/calls/{nat_call_id}/answer")).raise_for_status()

            # Unbind & rebind native_soc -> old active call is immediately cancelled (no cross-source leak)!
            (await client.delete(f"{SOCIAL}/channels/native_soc/owner")).raise_for_status()
            nat_cancelled = (await client.get(f"{CALL}/calls/{nat_call_id}")).raise_for_status().json()
            assert nat_cancelled["state"] == "cancelled"

            # Rebind to a NEW owner UID on native_soc -> old declined record on old binding does NOT block new binding!
            runtime.owner_contact.mark_channel_declined("native_soc", reason="旧绑定拒接", binding="stale-binding-v1", now=t_now + 5)
            new_thread, _ = await _bind_owner_on_channel(service, "native_soc", "nat-owner-2", at=t_now + 10)
            pol3 = service.policy()
            pol3.channels["native_soc"] = SocialAccess(
                capabilities=[*Wire.abilities, "native_voice_call"], mode="auto", incoming_calls=True
            )
            service.save_policy(Update(revision=service.revision(), policy=pol3))

            # Old session_id cannot initiate a call for the rebound owner!
            stale_sess = (
                await client.post(
                    f"{CALL}/incoming",
                    json={
                        "request_id": "call-nat-stale-sess",
                        "reason": "旧会话串源测试",
                        "channel": "native_soc",
                        "preferred_session": native_thread,
                        "call_type": "appointment",
                    },
                )
            ).raise_for_status().json()
            assert stale_sess["accepted"] is False and stale_sess["denied_by"] == "authorization_policy"

            # 4c. Stopping memory sharing immediately invalidates active incoming call & CallGuard!
            mem = runtime.unified_memory.add_memory("只给已授权来电的私密记忆", character_id=runtime.character["id"])
            opts = (await client.get(SHARING)).raise_for_status().json()
            (
                await client.put(
                    SHARING,
                    json={"revision": opts["revision"], "grants": [{"platform": "qq", "uid": "qq-owner-1", "memory_id": mem["id"]}]},
                )
            ).raise_for_status()
            ring3 = (
                await client.post(f"{CALL}/incoming", json={"request_id": "call-share-1", "reason": "共享复核", "call_type": "appointment"})
            ).raise_for_status().json()
            assert ring3["accepted"] is True
            call3_id = ring3["call"]["call_id"]
            (await client.post(f"{CALL}/calls/{call3_id}/answer")).raise_for_status()
            ticket3 = (await client.post(f"{CALL}/ticket", json={"temporary": False, "call_id": call3_id})).raise_for_status().json()
            guard3 = CallGuard(runtime, CallUse.model_validate(ticket3["call_use"]))
            assert guard3.state() == "valid"

            opts2 = (await client.get(SHARING)).raise_for_status().json()
            (await client.put(SHARING, json={"revision": opts2["revision"], "grants": []})).raise_for_status()
            cancelled3 = (await client.get(f"{CALL}/calls/{call3_id}")).raise_for_status().json()
            assert cancelled3["state"] == "cancelled"
            assert guard3.state() == "changed"

            # 5. Disabling incoming_enabled via PrivateCall policy syncs back to Social policy!
            (
                await client.put(
                    f"{CALL}/policy",
                    json=PrivateCallPolicy(incoming_enabled=False).model_dump(),
                )
            ).raise_for_status()
            assert (await client.get(f"{SOCIAL}/owner-authorization")).raise_for_status().json()["studio_incoming_calls"] is False

            # 6. OwnerContactService dispatching a `call` request honors unified studio auth & refuses non-native external channel!
            req_studio_denied = runtime.owner_contact.plan_contact_request(
                kind="commitment_followup",
                reason="通过OwnerContact发起工坊来电",
                summary="来电提醒",
                dedup_key="contact-call-denied-1",
                explicit_channel="studio",
                required_media=["call"],
            )
            assert req_studio_denied.status == "unavailable"
            req_qq_call = runtime.owner_contact.plan_contact_request(
                kind="commitment_followup",
                reason="通过OwnerContact尝试QQ来电",
                summary="不得走链接兜底",
                dedup_key="contact-call-qq-1",
                explicit_channel="qq",
                required_media=["call"],
            )
            assert req_qq_call.status == "unavailable"
            assert len(qq_text_only.calls) == 0
    finally:
        await app.state.browsing.close()
        await runtime.close()
        await bili.close()
        runtime.store.close()
