"""Run the Studio's social workspace in Edge against isolated channel adapters."""

import asyncio
import math
import os
import struct
import time

from playwright.sync_api import expect, sync_playwright

from tests.support.agenda_browser import run_browser_studio
from tests.support.fake_comment_assignment import Channel, bind_studio
from tuber_studio.agent.social.models import Decision
from tuber_studio.core.plugins import PluginMeta
from tuber_studio.core.social import (
    Batch,
    Delivery,
    Inbound,
    Login,
    LoginField,
    SocialAdapter,
    SocialProfile,
    VoiceInput,
)
from tuber_studio.infra.media.social_voice import _wav, for_transcription


class FixtureSocial(SocialAdapter):
    image_mimes = ("image/gif",)
    capabilities = [
        "direct",
        "group",
        "mentions",
        "quote",
        "mention_send",
        "readback",
        "proactive_direct",
        "gif_direct",
        "voice_direct",
        "receive_voice_direct",
    ]

    def __init__(self, channel, name, platform, account):
        self.meta = PluginMeta(id=channel, domain="channel", name=name, capabilities=["social"])
        self.platform = platform
        self.account = account
        self.events = []
        self.sent = []
        self.logouts = 0

    def social_profile(self):
        return SocialProfile(
            id=self.meta.id,
            name=self.meta.name,
            platform=self.platform,
            description="独立测试渠道，消息仅发送到本地回执夹具。",
            fields=[LoginField(key="test_key", label="测试连接口令", secret=True)],
            capabilities=self.capabilities,
            webhook=True,
            voice_codec="silk",
        )

    async def login(self, fields, session):
        if fields.get("test_key") != "isolated-proof":
            raise ValueError("wrong test key")
        return Login(
            state="connected",
            session={"fixture": True},
            account_id=self.account,
            name=f"测试账号 {self.account}",
            capabilities=self.capabilities,
        )

    async def poll(self, session, cursor):
        batch = self.events[:]
        self.events.clear()
        return Batch(events=batch, cursor=str(time.time()))

    async def download_voice(self, session, context):
        return VoiceInput(transcript="能听见我吗？")

    async def send(self, session, message, before_send):
        before_send()
        self.sent.append(message)
        return Delivery(state="accepted", receipt=f"offline-{len(self.sent)}")

    async def readback(self, session, message, receipt):
        return Delivery(state="verified", receipt=receipt)

    async def logout(self, session):
        self.logouts += 1

    def push(
        self,
        event_id,
        peer,
        text,
        *,
        name,
        scope="direct",
        sender=None,
        mentioned=False,
        quote="",
        forwarded=False,
        voice=False,
    ):
        self.events.append(
            Inbound(
                id=event_id,
                scope=scope,
                peer=peer,
                sender=sender or peer,
                name=name,
                text=text,
                mentioned=mentioned,
                quote=quote,
                forwarded=forwarded,
                voice=voice,
                at=time.time(),
            )
        )


def exercise(origin, token, first, other):
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="msedge", args=["--disable-background-networking"])
        try:
            context = browser.new_context(viewport={"width": 1440, "height": 1000})
            context.route(
                "**/*",
                lambda route: (
                    route.continue_() if route.request.url.startswith(origin + "/") else route.abort()
                ),
            )
            page = context.new_page()
            page.set_default_timeout(10000)
            page.goto(origin)
            page.locator("#token").fill(token)
            page.locator("#login-form button").click()
            page.locator("#operator-chat-input").wait_for()
            page.get_by_role("link", name="渠道活动", exact=True).click()
            page.get_by_role("link", name="社交会话", exact=True).click()
            workspace = page.get_by_role("region", name="社交会话", exact=True)

            page.get_by_role("link", name="连接与权限", exact=True).click()
            workspace.get_by_role("button", name=first.meta.name, exact=False).click()
            connection = workspace.get_by_role("region", name="渠道连接")
            connection.get_by_label("测试连接口令").fill("isolated-proof")
            connection.get_by_role("button", name="连接账号", exact=True).click()
            expect(connection).to_contain_text("已连接")
            permissions = workspace.get_by_role("region", name="渠道权限")
            for label in (
                "收发私聊",
                "收发群聊",
                "接收提及",
                "引用消息",
                "发送提及",
                "发送回执核对",
                "主动私聊",
                "私聊 GIF",
                "私聊接收语音",
                "私聊发送语音",
            ):
                permissions.get_by_role("checkbox", name=label, exact=True).check()
            permissions.get_by_role("button", name="保存权限", exact=True).click()
            expect(workspace).to_contain_text("权限已保存")
            first.push("first", "owner-test", "这是我的私聊", name="测试人物甲")
            first.push("friend", "friend-test", "同一个联系人的首个账号", name="测试人物丙")
            first.push(
                "group",
                "group-test",
                "群里有哪些计划？",
                name="测试群成员",
                scope="group",
                sender="member-test",
                mentioned=True,
            )
            connection.get_by_role("button", name="同步会话", exact=True).click()

            page.get_by_role("link", name="消息", exact=True).click()
            inbox = workspace.get_by_label("会话列表")
            inbox.get_by_role("button", name="测试人物甲", exact=False).click()
            thread = workspace.get_by_label("会话消息")
            inspector = workspace.get_by_label("会话上下文")
            expect(thread).to_contain_text("这是我的私聊")
            thread.get_by_role("button", name="生成草稿", exact=True).click()
            expect(thread).to_contain_text("待审核草稿")
            thread.get_by_role("button", name="编辑草稿", exact=True).click()
            expect(thread.get_by_label("回复正文")).to_have_value("我看到了这条测试消息。")
            thread.get_by_label("回复正文").fill("已看到这条消息，稍后再聊。")
            thread.get_by_label("引用原消息").check()
            thread.get_by_role("button", name="发送消息", exact=True).click()
            expect(thread).to_contain_text("已受理")
            expect(thread).not_to_contain_text("确认送达")
            thread.get_by_role("button", name="核对回执", exact=True).click()
            expect(thread).to_contain_text("确认送达")
            inspector.get_by_role("button", name="静音会话", exact=True).click()
            expect(thread.get_by_role("button", name="发送消息", exact=True)).to_be_disabled()
            inspector.get_by_role("button", name="取消静音", exact=True).click()
            expect(inspector.get_by_role("button", name="静音会话", exact=True)).to_be_visible()

            inspector.get_by_role("button", name="生成号主验证码", exact=True).click()
            challenge = inspector.locator("strong").last
            expect(challenge).to_be_visible()
            code = challenge.inner_text()
            first.push("challenge", "owner-test", code, name="测试人物甲")
            inspector.get_by_role("button", name="检查验证状态").click()
            expect(inspector).to_contain_text("已验证号主")
            expect(thread.get_by_role("button", name="授权此条记忆", exact=True)).to_have_count(0)
            # The owner relationship is visible on return from the account settings.
            page.get_by_role("link", name="连接与权限", exact=True).click()
            expect(permissions).to_contain_text("已验证 · owner-test")
            permissions.get_by_role(
                "checkbox", name="允许号主私聊委派并回传结果（单次授权，独立于普通自动回复）"
            ).check()
            permissions.get_by_role("button", name="保存权限", exact=True).click()
            expect(workspace).to_contain_text("权限已保存")
            page.get_by_role("link", name="消息", exact=True).click()
            inspector.get_by_role("link", name="世界状态与记忆授权").click()
            world = page.get_by_role("region", name="世界状态", exact=True)
            grant = world.get_by_role(
                "checkbox", name="测试纪念册放在书房 · fixture_a owner-test", exact=True
            )
            expect(grant).to_be_visible()
            grant.check()
            world.get_by_role("button", name="保存授权", exact=True).click()
            expect(world).to_contain_text("授权已保存")
            page.reload()
            expect(grant).to_be_checked()
            grant.uncheck()
            world.get_by_role("button", name="保存授权", exact=True).click()
            expect(world).to_contain_text("全部授权已撤回")
            page.get_by_role("link", name="渠道活动", exact=True).click()
            page.get_by_role("link", name="社交会话", exact=True).click()
            page.get_by_role("link", name="连接与权限", exact=True).click()

            # The sibling channel has a distinct identity and isolated thread list.
            workspace.get_by_role("button", name=other.meta.name, exact=False).click()
            connection.get_by_label("测试连接口令").fill("isolated-proof")
            connection.get_by_role("button", name="连接账号", exact=True).click()
            expect(connection).to_contain_text("已连接")
            permissions.get_by_role("checkbox", name="收发私聊", exact=True).check()
            permissions.get_by_role("button", name="保存权限", exact=True).click()
            expect(workspace).to_contain_text("权限已保存")
            other.push("same-id", "person-other", "另一个渠道的来信", name="测试人物乙")
            connection.get_by_role("button", name="同步会话", exact=True).click()
            page.get_by_role("link", name="消息", exact=True).click()
            expect(inbox).to_contain_text("测试人物乙")
            expect(inbox).not_to_contain_text("测试人物甲")
            inspector.get_by_label("关联人物会话").select_option(label="测试人物丙 · friend-test")
            inspector.get_by_role("button", name="确认关联人物", exact=True).click()
            expect(inspector).to_contain_text("人物标识")
            person_id = inspector.get_by_text("人物标识 ·", exact=False).inner_text()
            workspace.get_by_role("button", name=first.meta.name, exact=False).click()
            expect(inbox).not_to_contain_text("测试人物乙")
            inbox.get_by_role("button", name="测试人物丙", exact=False).click()
            expect(inspector).to_contain_text(person_id)
            first.push("private-memory", "friend-test", "我喜欢收集纪念邮票。", name="测试人物丙")
            first.push(
                "quoted-memory",
                "friend-test",
                "朋友说过另一句话。",
                name="测试人物丙",
                quote="private-memory",
            )
            first.push(
                "forwarded-memory", "friend-test", "朋友转发的另一句话。", name="测试人物丙", forwarded=True
            )
            inbox.get_by_role("button", name="同步", exact=True).click()
            original = thread.get_by_role("article").filter(has_text="我喜欢收集纪念邮票。")
            quoted = thread.get_by_role("article").filter(has_text="朋友说过另一句话。")
            forwarded = thread.get_by_role("article").filter(has_text="朋友转发的另一句话。")
            expect(original).to_contain_text("person-other")
            expect(quoted.get_by_role("button", name="授权此条记忆", exact=True)).to_have_count(0)
            expect(forwarded.get_by_role("button", name="授权此条记忆", exact=True)).to_have_count(0)
            original.get_by_role("button", name="授权此条记忆", exact=True).click()
            expect(original.get_by_role("button", name="撤回此条记忆授权", exact=True)).to_be_visible()
            workspace.get_by_role("button", name=other.meta.name, exact=False).click()
            expect(thread).not_to_contain_text("我喜欢收集纪念邮票。")
            workspace.get_by_role("button", name=first.meta.name, exact=False).click()
            inbox.get_by_role("button", name="测试人物丙", exact=False).click()
            expect(original.get_by_role("button", name="撤回此条记忆授权", exact=True)).to_be_visible()
            original.get_by_role("button", name="撤回此条记忆授权", exact=True).click()
            expect(original.get_by_role("button", name="授权此条记忆", exact=True)).to_be_visible()
            inspector.get_by_role("button", name="解除人物关联", exact=True).click()
            expect(inspector).not_to_contain_text(person_id)
            expect(original.get_by_role("button", name="授权此条记忆", exact=True)).to_have_count(0)
            inbox.get_by_label("会话类型").select_option("group")
            expect(thread).to_contain_text("群里有哪些计划？")
            expect(thread.get_by_role("button", name="授权此条记忆", exact=True)).to_have_count(0)
            # The owner's new authorization invalidates prior reply sources.
            first.push(
                "group-fresh",
                "group-test",
                "下次分享什么时候？",
                name="测试群成员",
                scope="group",
                sender="member-test",
                mentioned=True,
            )
            inbox.get_by_role("button", name="同步", exact=True).click()
            expect(thread).to_contain_text("下次分享什么时候？")
            thread.get_by_role("article").filter(has_text="下次分享什么时候？").get_by_role(
                "button", name="回复", exact=True
            ).click()
            thread.get_by_label("回复正文").fill("周五分享计划。")
            thread.get_by_label("提及发言者").check()
            thread.get_by_role("button", name="发送消息", exact=True).click()
            expect(thread).to_contain_text("已受理")
            if capture := os.environ.get("SOCIAL_CAPTURE"):
                workspace.screenshot(path=capture)
            # Exercise viewport adaptation while retaining a real group transcript.
            page.set_viewport_size({"width": 1000, "height": 920})
            expect(thread).to_contain_text("周五分享计划。")
            expect(inspector).to_be_visible()
            inbox.get_by_role("button", name="新的会话", exact=True).click()
            inbox.get_by_label("平台会话标识").fill("proactive-test")
            inbox.get_by_role("button", name="打开会话", exact=True).click()
            expect(thread).to_contain_text("proactive-test")
            thread.get_by_label("回复正文").fill("暂不打扰")
            thread.get_by_role("button", name="让她判断是否主动联系").click()
            expect(thread).to_contain_text("自然结束")
            expect(thread.get_by_label("回复正文")).to_have_value("")
            thread.get_by_label("回复正文").fill("想确认下周安排")
            thread.get_by_role("button", name="让她判断是否主动联系").click()
            expect(thread).to_contain_text("待审核草稿")
            thread.get_by_role("button", name="编辑草稿", exact=True).click()
            expect(thread.get_by_label("回复正文")).to_have_value("我看到了这条测试消息。")
            thread.get_by_role("button", name="发送消息", exact=True).click()
            expect(thread).to_contain_text("已受理")
            page.reload()
            workspace.get_by_role("button", name=first.meta.name, exact=False).click()
            inbox.get_by_label("会话类型").select_option("direct")
            inbox.get_by_role("button", name="测试人物甲", exact=False).click()
            expect(inspector).to_contain_text("已验证号主")
            thread.get_by_text("选择表情", exact=False).first.click()
            thread.get_by_role("button", name="开心 GIF").click()
            expect(thread.get_by_role("img", name="开心")).to_be_visible()
            thread.get_by_label("回复正文").fill("这条不该拆成两次提交")
            expect(thread.get_by_role("button", name="发送消息", exact=True)).to_be_disabled()
            thread.get_by_label("回复正文").fill("")
            thread.get_by_role("button", name="发送消息", exact=True).click()
            expect(thread.get_by_role("img", name="消息表情")).to_be_visible()
            page.wait_for_function(
                """[...document.querySelectorAll('img[alt="消息表情"]')].some(el => el.naturalWidth > 0)"""
            )
            first.push("audio", "owner-test", "", voice=True, name="测试人物甲")
            inbox.get_by_role("button", name="同步", exact=True).click()
            expect(thread).to_contain_text("语音条")
            thread.get_by_role("button", name="刷新消息", exact=True).click()
            expect(thread).to_contain_text("能听见我吗？")
            expect(thread).to_contain_text("语音转写")
            thread.get_by_role("article").filter(has_text="能听见我吗？").get_by_role(
                "button", name="回复", exact=True
            ).click()
            thread.get_by_role("checkbox", name="发送语音条").check()
            thread.get_by_label("语音口播稿").fill("听得很清楚。")
            thread.get_by_role("button", name="发送语音", exact=True).click()
            expect(thread).to_contain_text("无法确认对方是否播放")
            expect(thread).to_contain_text("听得很清楚。")
            expect(thread.get_by_role("checkbox", name="发送语音条")).not_to_be_checked()
            page.get_by_role("link", name="互动判断").click()
            history = page.get_by_role("region", name="互动判断记录")
            expect(history).to_contain_text("自然收尾")
            expect(history).not_to_contain_text("测试纪念册")
            page.go_back()
            expect(inspector).to_contain_text("已验证号主")
            inspector.get_by_role("button", name="撤回号主绑定", exact=True).click()
            expect(inspector.get_by_role("button", name="生成号主验证码")).to_be_visible()
            page.get_by_role("link", name="连接与权限", exact=True).click()
            connection.get_by_role("button", name="断开连接", exact=True).click()
            expect(connection).to_contain_text("未连接")
            expect(permissions.get_by_role("checkbox", name="收发私聊", exact=False)).not_to_be_checked()
        finally:
            browser.close()


def test_social_browser(settings, monkeypatch):
    bilibili = Channel()
    first = FixtureSocial("fixture_social_a", "测试社交甲", "fixture_a", "local-a")
    other = FixtureSocial("fixture_social_b", "测试社交乙", "fixture_b", "local-b")

    async def prepare(runtime):
        runtime.unified_memory.add_memory("测试纪念册放在书房", character_id=runtime.character["id"])

        # The Windows selector loop running Edge sockets cannot launch the inspector.
        await asyncio.to_thread(
            asyncio.run,
            runtime.pets.catalog.register(
                runtime.character,
                (runtime.settings.root / "assets/whale/cheerful.gif").read_bytes(),
                title="开心",
                emotions=["cheerful"],
                source={"kind": "user_upload", "author": "fixture"},
                license={"name": "fixture"},
            ),
        )

        async def decide(payload):
            if payload.get("outreach") == "暂不打扰":
                return Decision(action="silence", reason="本地回放：暂不需要讲话")
            return Decision(action="reply", text="我看到了这条测试消息。", reason="本地回放")

        async def private_speech(text, voice):
            assert text == "听得很清楚。"
            return _wav(b"".join(struct.pack("<h", int(4000 * math.sin(i / 10))) for i in range(24000)))

        monkeypatch.setattr(runtime.voices, "private_speech", private_speech)
        monkeypatch.setattr(runtime.social, "decide", decide)
        registry = runtime.plugins.get_registry("channel")
        registry.register(first)
        registry.register(other)

    def verify(runtime):
        assert len(first.sent) == 5
        assert first.sent[4].voice and first.sent[4].reply_to == "audio"
        assert for_transcription(first.sent[4].voice.content)[1] == first.sent[4].voice.duration_ms
        assert first.sent[3].image and not first.sent[3].text
        assert first.sent[0].quote
        assert first.sent[1].mention == "member-test"
        assert first.sent[2].text == "我看到了这条测试消息。" and not first.sent[2].reply_to
        assert not other.sent and not bilibili.sent
        assert first.logouts == 1

    run_browser_studio(
        settings,
        monkeypatch,
        bilibili,
        exercise,
        first,
        other,
        bind=bind_studio,
        prepare=prepare,
        verify=verify,
    )


def _exercise_bidirectional_permissions(origin, token, channel_plugin):
    from uuid import uuid4

    import httpx

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="msedge", args=["--disable-background-networking"])
        try:
            context = browser.new_context(viewport={"width": 1440, "height": 1000})
            context.route(
                "**/*",
                lambda route: (
                    route.continue_() if route.request.url.startswith(origin + "/") else route.abort()
                ),
            )
            page = context.new_page()
            page.set_default_timeout(10000)
            page.goto(origin)
            page.locator("#token").fill(token)
            page.locator("#login-form button").click()
            page.locator("#operator-chat-input").wait_for()
            page.get_by_role("link", name="渠道活动", exact=True).click()
            page.get_by_role("link", name="社交会话", exact=True).click()
            workspace = page.get_by_role("region", name="社交会话", exact=True)

            # Connect channel & enable direct + proactive_direct + gif_direct
            page.get_by_role("link", name="连接与权限", exact=True).click()
            workspace.get_by_role("button", name=channel_plugin.meta.name, exact=False).click()
            connection = workspace.get_by_role("region", name="渠道连接")
            connection.get_by_label("测试连接口令").fill("isolated-proof")
            connection.get_by_role("button", name="连接账号", exact=True).click()
            expect(connection).to_contain_text("已连接")

            permissions = workspace.get_by_role("region", name="渠道权限")
            for label in ("收发私聊", "主动私聊", "私聊 GIF"):
                permissions.get_by_role("checkbox", name=label, exact=True).check()
            permissions.get_by_role("button", name="保存权限", exact=True).click()
            expect(workspace).to_contain_text("权限已保存")

            # Verify owner identity via DM challenge
            channel_plugin.push("dm-1", "owner-browser", "你好", name="号主甲")
            connection.get_by_role("button", name="同步会话", exact=True).click()
            page.get_by_role("link", name="消息", exact=True).click()
            workspace.get_by_label("会话列表").get_by_role("button", name="号主甲", exact=False).click()
            inspector = workspace.get_by_label("会话上下文")
            inspector.get_by_role("button", name="生成号主验证码", exact=True).click()
            code = inspector.locator("strong").last.inner_text()
            channel_plugin.push("dm-proof", "owner-browser", code, name="号主甲")
            inspector.get_by_role("button", name="检查验证状态").click()
            expect(inspector).to_contain_text("已验证号主")

            # UI write: enable separated permissions + preferred channel + studio calls -> reload -> read back!
            page.get_by_role("link", name="连接与权限", exact=True).click()
            expect(permissions).to_contain_text("已验证 · owner-browser")
            permissions.get_by_role("checkbox", name="允许号主私聊委派", exact=False).check()
            permissions.get_by_role("checkbox", name="外部高危确认", exact=False).check()
            permissions.get_by_role("checkbox", name="允许主动联系发送图片与语音媒体", exact=False).check()
            permissions.get_by_role("checkbox", name="允许向已验证号主发送渠道来电通知", exact=False).check()
            permissions.get_by_label("首选联系渠道").select_option(channel_plugin.meta.id)
            permissions.get_by_role("checkbox", name="允许工坊主动来电", exact=False).check()
            permissions.get_by_role("button", name="保存权限", exact=True).click()
            expect(workspace).to_contain_text("权限已保存")

            page.reload()
            workspace = page.get_by_role("region", name="社交会话", exact=True)
            workspace.get_by_role("button", name=channel_plugin.meta.name, exact=False).click()
            permissions = workspace.get_by_role("region", name="渠道权限")
            expect(permissions.get_by_role("checkbox", name="外部高危确认", exact=False)).to_be_checked()
            expect(permissions.get_by_role("checkbox", name="允许工坊主动来电", exact=False)).to_be_checked()
            expect(permissions.get_by_label("首选联系渠道")).to_have_value(channel_plugin.meta.id)

            # Reverse flow (API -> UI): add temporary override + stage T1 preview via API, refresh UI & read back!
            api = httpx.Client(base_url=origin, headers={"Authorization": f"Bearer {token}"})
            try:
                auth_view = api.get("/api/v1/operations/social/owner-authorization").raise_for_status().json()
                assert auth_view["preferred_contact_channel"] == channel_plugin.meta.id
                assert auth_view["studio_incoming_calls"] is True
                api.post(
                    "/api/v1/operations/social/overrides",
                    json={"channel": channel_plugin.meta.id, "overrides": {"incoming_calls": False}, "duration_minutes": 45, "reason": "API临时覆盖"},
                ).raise_for_status()
                req_id = str(uuid4())
                api.post(
                    f"/api/v1/control/previews/{req_id}",
                    json={"scope": "session", "ops": [{"domain": "operations", "target": "automation.start", "value": True}]},
                ).raise_for_status()
            finally:
                api.close()

            workspace.get_by_role("button", name="刷新", exact=True).click()
            overrides_panel = workspace.get_by_role("region", name="临时授权覆盖")
            expect(overrides_panel).to_contain_text("API临时覆盖")
            overrides_panel.get_by_role("button", name="撤销", exact=True).click()
            expect(overrides_panel).to_contain_text("当前无生效中的临时授权覆盖")

            approvals_panel = workspace.get_by_role("region", name="统一控制审批")
            approvals_panel.get_by_role("button", name="刷新审批", exact=True).click()
            expect(approvals_panel).to_contain_text("待确认")
            approvals_panel.get_by_role("button", name="派发外部确认", exact=True).click()
            expect(approvals_panel).to_contain_text("已派发到")
            approvals_panel.get_by_role("button", name="取消", exact=True).click()
            expect(approvals_panel).to_contain_text("已取消")

            # Revoke owner binding -> reload -> verify revoked state persists!
            permissions.get_by_role("button", name="撤回号主绑定", exact=True).click()
            expect(permissions).to_contain_text("在号主的私聊会话中发起身份验证")
            page.reload()
            workspace = page.get_by_role("region", name="社交会话", exact=True)
            workspace.get_by_role("button", name=channel_plugin.meta.name, exact=False).click()
            permissions = workspace.get_by_role("region", name="渠道权限")
            expect(permissions.get_by_role("checkbox", name="外部高危确认", exact=False)).not_to_be_checked()
            expect(permissions.get_by_label("首选联系渠道")).to_have_value("")
        finally:
            browser.close()


def test_social_permissions_bidirectional_refresh_and_revoke_browser(settings, monkeypatch):
    bilibili = Channel()
    ch = FixtureSocial("fixture_bidir", "双向权限渠道", "fixture_bidir", "local-bidir")

    async def prepare(runtime):
        runtime.plugins.get_registry("channel").register(ch)

    def verify(runtime):
        assert len(ch.sent) == 1
        assert "CONFIRM-" in ch.sent[0].text
        assert not runtime.social.owner_endpoints(runtime.character)

    run_browser_studio(
        settings,
        monkeypatch,
        bilibili,
        _exercise_bidirectional_permissions,
        ch,
        bind=bind_studio,
        prepare=prepare,
        verify=verify,
    )
