"""Exercise the production social and single-use grant services with no platform traffic."""

import time

import pytest

from tests.support.fake_comment_assignment import Channel, bind_studio
from tuber_studio.agent.social.models import SocialAccess, Update
from tuber_studio.app import create_app
from tuber_studio.core.plugins import PluginMeta
from tuber_studio.core.social import Batch, Delivery, Inbound, Login, SocialAdapter, SocialProfile, Webhook


class Wire(SocialAdapter):
    meta = PluginMeta(id="wire", name="测试", domain="channel", capabilities=["social"])
    abilities = [
        "direct",
        "group",
        "mentions",
        "unmentioned",
        "quote",
        "mention_send",
        "proactive_direct",
        "readback",
    ]

    def __init__(self):
        self.calls = []
        self.events = []
        self.cursors = []
        self.change = None
        self.result = "verified"

    def social_profile(self):
        return SocialProfile(
            id="wire",
            name="测试",
            platform="wire",
            capabilities=self.abilities,
            description="本地",
            webhook=True,
        )

    async def login(self, fields, session):
        return Login(
            state="connected",
            account_id="bot",
            session={"token": "server-secret"},
            capabilities=self.abilities,
        )

    async def callback(self, session, headers, body):
        return Webhook(events=self.events, status=200) if body == b"ok" else Webhook(status=403)

    async def poll(self, session, cursor):
        assert session == {"token": "server-secret"}
        self.cursors.append(cursor)
        return Batch(events=self.events, cursor="cursor-secret")

    async def send(self, session, message, before_send):
        if self.change:
            self.change()
        before_send()
        self.calls.append(message)
        if self.result == "timeout":
            raise TimeoutError("server-secret")
        return Delivery(state=self.result, receipt="receipt" if self.result == "verified" else "")

    async def readback(self, session, message, receipt):
        assert message == self.calls[-1]
        return Delivery(state="verified", receipt="receipt")


def set_access(s, **kwargs):
    policy = s.policy()
    policy.channels["wire"] = SocialAccess(capabilities=kwargs.pop("capabilities", Wire.abilities), **kwargs)
    s.save_policy(Update(revision=s.revision(), policy=policy))


@pytest.fixture(name="studio")
def social_studio(settings):
    adapter = Channel()
    return create_app(settings, adapter=adapter), adapter


@pytest.fixture(name="ready")
async def social_ready(studio, monkeypatch):
    app, adapter = studio
    state = app.state
    state.store.set("browsing_policy", {"autonomous_window": {"enabled": False}})
    await state.runtime.open()
    bind_studio(state, adapter, monkeypatch)
    s = state.runtime.social
    wire = Wire()
    s.registry.register(wire)
    await s.login("wire", {})
    set_access(s)
    try:
        yield state, s, wire, adapter
    finally:
        await s.close()
        await state.browsing.close()
        await state.runtime.close()
        await adapter.close()
        state.store.close()


def direct(key="1", text="啊？"):
    return Inbound(
        id=key,
        scope="direct",
        peer="visitor",
        sender="visitor",
        text=text,
        at=time.time(),
        context={"token": "reply-secret"},
    )


def receive(s, event):
    s.ingest(s.connected("wire"), [event])
    thread = next(item for item in s.overview().conversations if item.peer == event.peer)
    row = s.store.one(
        "SELECT id FROM social_messages WHERE thread=? AND direction='in' AND wire_id=?",
        (thread.id, event.id),
    )
    return thread.id, row["id"]
