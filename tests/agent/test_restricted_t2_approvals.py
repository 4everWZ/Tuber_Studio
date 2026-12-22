"""End-to-end tests for the dedicated restricted T2 two-step confirmation lane (Studio + Telegram + QQ)."""

from __future__ import annotations

import asyncio
import re
import time

import httpx
import pytest

from tests.support.fake_comment_assignment import owner_message
from tests.support.social_channels import Wire, direct, receive, set_access
from tests.support.social_channels import social_ready as social_ready
from tests.support.social_channels import social_studio as social_studio
from tuber_studio.agent.control.engine import ControlConflictError
from tuber_studio.agent.social.models import SocialAccess, Update
from tuber_studio.core.control_plane import ControlBatch, ControlOp
from tuber_studio.core.plugins import PluginMeta
from tuber_studio.core.social import Delivery, Inbound, Login, SocialAdapter, SocialProfile


class _SimTelegram(SocialAdapter):
    meta = PluginMeta(id="tg_t2", name="Telegram T2 模拟", domain="channel", capabilities=["social"])
    caps_list = ["direct", "group", "proactive_direct", "inline_buttons", "quote", "receive_voice_direct"]

    def __init__(self):
        self.sent = []
        self.acked = []

    def social_profile(self):
        return SocialProfile(
            id=self.meta.id,
            name=self.meta.name,
            platform=self.meta.id,
            description="Telegram 高危测试模拟",
            capabilities=self.caps_list,
            webhook=True,
        )

    async def login(self, fields, session):
        return Login(state="connected", session={"ok": True}, account_id="tg-bot", capabilities=self.caps_list)

    async def send(self, session, message, before_send):
        before_send()
        self.sent.append(message)
        return Delivery(state="verified", receipt=f"tg-{len(self.sent)}")

    async def answer_callback(self, session, callback_query_id, text=""):
        self.acked.append((callback_query_id, text))


async def test_owner_mention_permission_chat_confirmation_changes_only_that_switch(ready):
    state, *_ = ready
    controls = state.runtime.control_service
    before = state.browsing.base_policy()
    key = "owner_mention_auto_publish"
    for verb, value in (("开启", True), ("关闭", False)):
        turn = await state.operator_chat.send(owner_message(f"/高危{verb} browsing.{key}"))
        card = turn["card"]["data"]
        assert card["before"] is not value and card["after"] is value
        assert state.browsing.base_policy()[key] is not value
        token = await controls.t2.issue_studio_challenge(card["approval_id"])
        done = await controls.t2.confirm(
            card["approval_id"], preview_version=card["preview_version"],
            expected_value=value, confirm_token=token.second_confirm_token,
        )
        assert done.status == "applied"
        assert state.browsing.base_policy() == before | {key: value}


async def test_generic_t2_remains_blocked_while_restricted_t2_enforces_allowlist_and_studio_two_step(ready):
    state, s, _, _ = ready
    controls = state.runtime.control_service

    # 1. Generic control plane engine STILL blocks T2 switches into blocked_t2_ops!
    generic_batch = ControlBatch(
        scope="persistent",
        ops=[ControlOp(domain="operations", target="browsing.top_level_auto_publish", value=True)],
    )
    generic_preview = controls.preview(generic_batch)
    assert not generic_preview.executable_ops and len(generic_preview.blocked_t2_ops) == 1
    assert not state.browsing.base_policy()["top_level_auto_publish"]

    # 2. Dedicated T2 lane strictly rejects ordinary T0/T1, self-auth changes, login/credentials/binding/cleanup!
    for domain, target, val in (
        ("operations", "automation.start", True),
        ("operations", "browsing.daily_watch_limit", True),
        ("system", "system.social.approval_confirmations", True),
        ("operations", "system.social.owner_commands", True),
        ("operations", "system.social.mode", True),
        ("operations", "system.bilibili_login", True),
        ("operations", "system.provider_credentials", True),
        ("operations", "system.owner_binding", True),
        ("operations", "system.database_cleanup", True),
    ):
        with pytest.raises(ValueError):
            await controls.t2.stage(domain=domain, target=target, value=val)

    # 3. Studio Chat deterministic owner command stages capsule preview without mutating domain state!
    turn = await state.operator_chat.send(owner_message("/高危开启 browsing.top_level_auto_publish"))
    assert turn["card"]["type"] == "control_t2_confirmation"
    card_data = turn["card"]["data"]
    assert card_data["status"] == "pending"
    assert card_data["target"] == "browsing.top_level_auto_publish"
    assert card_data["before"] is False and card_data["after"] is True
    assert card_data["risk_tier"] == "T2" and card_data["scope"] == "persistent"
    assert not card_data["second_confirm_token"]  # One-time challenge token is never persisted in chat transcript
    assert not state.browsing.base_policy()["top_level_auto_publish"]

    # Ordinary T1 confirm endpoint cannot execute a T2 approval!
    with pytest.raises(LookupError):
        await controls.confirm(card_data["approval_id"], [])

    # Step 2: Mint fresh one-time Studio challenge token
    challenged1 = await controls.t2.issue_studio_challenge(card_data["approval_id"])
    assert challenged1.second_confirm_token

    # Wrong second-confirm token rejected!
    with pytest.raises(PermissionError):
        await controls.t2.confirm(
            card_data["approval_id"],
            preview_version=card_data["preview_version"],
            expected_value=True,
            confirm_token="WRONG-TOKEN",
        )
    assert not state.browsing.base_policy()["top_level_auto_publish"]

    # Mutating target value at confirm time is rejected & marks approval stale!
    with pytest.raises(ControlConflictError):
        await controls.t2.confirm(
            card_data["approval_id"],
            preview_version=card_data["preview_version"],
            expected_value=False,
            confirm_token=challenged1.second_confirm_token,
        )
    assert controls.t2.get(card_data["approval_id"]).status == "stale"

    # Mutating domain policy AFTER preview is rejected & marks approval stale!
    staged_drift = await controls.t2.stage(target="messages.auto_send", value=True, origin_source="studio_api")
    await state.browsing.messages.configure(state.browsing.messages.base_policy() | {"enabled": True})
    with pytest.raises(ControlConflictError):
        await controls.t2.confirm(
            staged_drift.approval_id,
            preview_version=staged_drift.preview_version,
            expected_value=True,
            confirm_token=staged_drift.second_confirm_token,
        )
    assert controls.t2.get(staged_drift.approval_id).status == "stale"
    assert not state.browsing.messages.base_policy()["auto_send"]

    # Clean Studio two-step confirm succeeds once, records T2 audit, and rejects replay!
    turn2 = await state.operator_chat.send(owner_message("/高危开启 browsing.top_level_auto_publish"))
    d2 = turn2["card"]["data"]
    challenged2 = await controls.t2.issue_studio_challenge(d2["approval_id"])
    done = await controls.t2.confirm(
        d2["approval_id"],
        preview_version=d2["preview_version"],
        expected_value=True,
        confirm_token=challenged2.second_confirm_token,
    )
    assert done.status == "applied" and done.audit_batch_id
    assert state.browsing.base_policy()["top_level_auto_publish"] is True
    audit = controls.audit.get_batch(done.audit_batch_id)
    assert audit["max_risk_tier"] == "T2" and audit["scope"] == "persistent" and audit["status"] == "applied"
    # Replay rejected!
    with pytest.raises(ControlConflictError):
        await controls.t2.confirm(
            d2["approval_id"],
            preview_version=d2["preview_version"],
            expected_value=True,
            confirm_token=challenged2.second_confirm_token,
        )
    # Studio Chat history projects live applied receipt!
    latest_turn = state.operator_chat.history(10, None)["turns"][-1]
    assert latest_turn["card"]["data"]["status"] == "applied"


async def test_external_t2_channel_gating_buttons_codes_concurrency_drift_expiry_and_rebind(ready):
    state, s, wire, _ = ready
    controls = state.runtime.control_service

    tg = _SimTelegram()
    s.registry.register(tg)
    await s.login("tg_t2", {})
    pol = s.policy()
    pol.channels["tg_t2"] = SocialAccess(capabilities=tg.caps_list)
    s.save_policy(Update(revision=s.revision(), policy=pol))

    # Verify owner on both wire (QQ/reply-code style) and tg_t2 (Telegram buttons).
    wire_thread, _ = receive(s, direct("w0", "hi"))
    s.ingest(s.connected("wire"), [direct("w-proof", s.challenge(wire_thread).code)])
    s.ingest(s.connected("tg_t2"), [Inbound(id="t0", scope="direct", peer="tg-owner", sender="tg-owner", text="hi", at=time.time())])
    tg_thread = next(c.id for c in s.overview().conversations if c.channel == "tg_t2")
    s.ingest(s.connected("tg_t2"), [Inbound(id="t-proof", scope="direct", peer="tg-owner", sender="tg-owner", text=s.challenge(tg_thread).code, at=time.time())])

    # 1. Default (approval_confirmations=False) even WITH owner_commands=True CANNOT stage or dispatch T2!
    set_access(s, owner_commands=True, approval_confirmations=False)
    _, denied_mid = receive(s, direct("deny-t2", "/高危开启 messages.auto_send"))
    await s.process(denied_mid)
    assert not controls.t2.list() and not state.browsing.messages.base_policy()["auto_send"]
    assert "未授予所需权限" in wire.calls[-1].text

    studio_staged = await controls.t2.stage(target="messages.auto_send", value=True, origin_source="studio_api")
    with pytest.raises(ValueError, match="high_risk_confirmation"):
        await s.dispatch_t2_approval(studio_staged.approval_id, channel="wire")
    await controls.t2.cancel(studio_staged.approval_id)

    # 2. Explicitly enable BOTH owner_commands & approval_confirmations on tg_t2 and wire!
    pol = s.policy()
    pol.channels["wire"] = SocialAccess(capabilities=Wire.abilities, owner_commands=True, approval_confirmations=True)
    pol.channels["tg_t2"] = SocialAccess(capabilities=tg.caps_list, owner_commands=True, approval_confirmations=True)
    s.save_policy(Update(revision=s.revision(), policy=pol))

    # Forbidden self-auth / login commands from authorized DM are rejected!
    for forbidden in ("/高危开启 system.social.approval_confirmations", "/t2 system.bilibili_login=true", "/高危开启 automation.start"):
        _, fmid = receive(s, direct(f"forb-{hash(forbidden)}", forbidden))
        await s.process(fmid)
    assert not any(item.status == "pending" for item in controls.t2.list())

    # Enable direct messages first so domain validation allows toggling messages.auto_send.
    await state.browsing.messages.configure(state.browsing.messages.base_policy() | {"enabled": True})

    # 3. Telegram owner DM creates T2 preview -> receives t2a/t2c inline buttons (never executes immediately!)
    s.ingest(s.connected("tg_t2"), [Inbound(id="tg-req-1", scope="direct", peer="tg-owner", sender="tg-owner", text="/高危开启 messages.auto_send", at=time.time())])
    tg_mid = s.store.one("SELECT id FROM social_messages WHERE thread=? AND wire_id='tg-req-1'", (tg_thread,))["id"]
    await s.process(tg_mid)
    assert not state.browsing.messages.base_policy()["auto_send"]
    assert len(tg.sent) == 1 and tg.sent[0].buttons
    t2_btn = tg.sent[0].buttons[0][0].callback_data
    assert t2_btn.startswith("t2a:")
    assert "T2" in tg.sent[0].text and "messages.auto_send" in tg.sent[0].text

    # Anti-bypass: group callback, wrong T1 prefix, voice, forwarded/quoted cannot approve!
    ok_grp, _ = await s.handle_approval_callback(
        s.connected("tg_t2"),
        Inbound(id="cb-grp", kind="callback", scope="group", peer="room", sender="tg-owner", callback_data=t2_btn, callback_query_id="q-g", at=time.time()),
    )
    assert not ok_grp and not state.browsing.messages.base_policy()["auto_send"]
    ok_t1_prefix, _ = await s.handle_approval_callback(
        s.connected("tg_t2"),
        Inbound(id="cb-t1", kind="callback", scope="direct", peer="tg-owner", sender="tg-owner", callback_data="apv:" + t2_btn[4:], callback_query_id="q-t1", at=time.time()),
    )
    assert not ok_t1_prefix and not state.browsing.messages.base_policy()["auto_send"]

    # Concurrent double-click on Telegram T2 button executes EXACTLY ONCE!
    cb_a = Inbound(id="cb-a", kind="callback", scope="direct", peer="tg-owner", sender="tg-owner", callback_data=t2_btn, callback_query_id="q-a", at=time.time())
    cb_b = Inbound(id="cb-b", kind="callback", scope="direct", peer="tg-owner", sender="tg-owner", callback_data=t2_btn, callback_query_id="q-b", at=time.time())
    results = await asyncio.gather(
        s.handle_approval_callback(s.connected("tg_t2"), cb_a),
        s.handle_approval_callback(s.connected("tg_t2"), cb_b),
    )
    assert sorted(r[0] for r in results) == [False, True], f"unexpected results: {results}"
    assert state.browsing.messages.base_policy()["auto_send"] is True
    assert len(state.store.all("SELECT * FROM control_audit WHERE max_risk_tier='T2'")) == 1

    # 4. QQ/wire reply-code flow: stage via DM -> forwarded/quoted/group/voice rejected -> direct owner code confirms!
    assert state.browsing.dynamics.base_policy()["auto_publish"] is True
    _, q_mid = receive(s, direct("qq-req-1", "/高危关闭 dynamics.auto_publish"))
    await s.process(q_mid)
    assert state.browsing.dynamics.base_policy()["auto_publish"] is True
    code_match = re.search(r"T2CONFIRM-[A-F0-9]+", wire.calls[-1].text)
    assert code_match is not None
    t2_code = code_match.group(0)

    for bad in (
        direct("fwd-t2", t2_code).model_copy(update={"forwarded": True}),
        direct("quote-t2", t2_code).model_copy(update={"quote": "q1"}),
        Inbound(id="grp-t2", scope="group", peer="room", sender="visitor", mentioned=True, text=t2_code, at=time.time()),
        Inbound(id="voice-t2", scope="direct", peer="visitor", sender="visitor", voice=True, text="", at=time.time()),
    ):
        _, bad_mid = receive(s, bad)
        await s.process(bad_mid)
    assert state.browsing.dynamics.base_policy()["auto_publish"] is True

    _, ok_mid = receive(s, direct("ok-t2", t2_code))
    await s.process(ok_mid)
    assert state.browsing.dynamics.base_policy()["auto_publish"] is False

    # Replay same T2 code is rejected!
    _, dup_mid = receive(s, direct("dup-t2", t2_code))
    await s.process(dup_mid)
    assert len(state.store.all("SELECT * FROM control_audit WHERE max_risk_tier='T2'")) == 2

    # 5. Expired T2 button rejected!
    exp_stage = await controls.t2.stage(target="browsing.reply_auto_publish", value=True, ttl_seconds=60, origin_source="studio_api")
    exp_disp = await s.dispatch_t2_approval(exp_stage.approval_id, channel="tg_t2", ttl_seconds=60)
    exp_btn = tg.sent[-1].buttons[0][0].callback_data
    state.store.execute("UPDATE social_approval_grants SET expires_at=? WHERE id=?", (time.time() - 5, exp_disp.grant_id))
    ok_exp, msg_exp = await s.handle_approval_callback(
        s.connected("tg_t2"),
        Inbound(id="cb-exp-t2", kind="callback", scope="direct", peer="tg-owner", sender="tg-owner", callback_data=exp_btn, callback_query_id="q-e", at=time.time()),
    )
    assert not ok_exp and "过期" in msg_exp
    assert not state.browsing.base_policy()["reply_auto_publish"]

    # 6. Owner unbind / rebind invalidates pending T2 button!
    rebind_stage = await controls.t2.stage(target="browsing.comment_like_auto_publish", value=True, origin_source="studio_api")
    await s.dispatch_t2_approval(rebind_stage.approval_id, channel="tg_t2")
    rebind_btn = tg.sent[-1].buttons[0][0].callback_data
    s.unbind("tg_t2")
    s.ingest(s.connected("tg_t2"), [Inbound(id="t-reproof", scope="direct", peer="tg-owner", sender="tg-owner", text=s.challenge(tg_thread).code, at=time.time())])
    pol = s.policy()
    pol.channels["tg_t2"] = SocialAccess(capabilities=tg.caps_list, owner_commands=True, approval_confirmations=True)
    s.save_policy(Update(revision=s.revision(), policy=pol))
    ok_rebind, _ = await s.handle_approval_callback(
        s.connected("tg_t2"),
        Inbound(id="cb-rebind-t2", kind="callback", scope="direct", peer="tg-owner", sender="tg-owner", callback_data=rebind_btn, callback_query_id="q-r", at=time.time()),
    )
    assert not ok_rebind and not state.browsing.base_policy()["comment_like_auto_publish"]


async def test_restricted_t2_http_endpoints_end_to_end(studio, settings, monkeypatch):
    from tests.support.fake_comment_assignment import bind_studio

    app, _ = studio
    state = app.state
    await state.runtime.open()
    bind_studio(state, state.browsing.adapter, monkeypatch)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://127.0.0.1",
            headers={"Authorization": "Bearer " + settings.admin_token},
        ) as api:
            listing = (await api.get("/api/v1/control/t2-approvals")).raise_for_status().json()
            targets = {item["target"] for item in listing["allowed_targets"]}
            assert {"browsing.top_level_auto_publish", "messages.auto_send", "dynamics.auto_publish"} <= targets

            # Forbidden target returns 400
            bad = await api.post(
                "/api/v1/control/t2-approvals",
                json={"domain": "operations", "target": "system.social.approval_confirmations", "value": True},
            )
            assert bad.status_code == 400

            # Stage -> challenge -> confirm -> verify persisted + replay 409
            created = (
                await api.post(
                    "/api/v1/control/t2-approvals",
                    json={"domain": "operations", "target": "browsing.video_like_auto_publish", "value": True, "ttl_seconds": 120},
                )
            ).raise_for_status().json()
            assert created["status"] == "pending" and created["second_confirm_token"]
            aid = created["approval_id"]
            challenged = (await api.post(f"/api/v1/control/t2-approvals/{aid}/challenge")).raise_for_status().json()
            confirmed = (
                await api.post(
                    f"/api/v1/control/t2-approvals/{aid}/confirm",
                    json={
                        "preview_version": challenged["preview_version"],
                        "expected_value": True,
                        "confirm_token": challenged["second_confirm_token"],
                    },
                )
            ).raise_for_status().json()
            assert confirmed["status"] == "applied" and state.browsing.base_policy()["video_like_auto_publish"] is True
            replay = await api.post(
                f"/api/v1/control/t2-approvals/{aid}/confirm",
                json={
                    "preview_version": challenged["preview_version"],
                    "expected_value": True,
                    "confirm_token": challenged["second_confirm_token"],
                },
            )
            assert replay.status_code == 409
    finally:
        await state.runtime.social.close()
        await state.browsing.close()
        await state.runtime.close()
        state.store.close()
