"""Optional delivery actions never turn visual fallback into a second write."""

import asyncio

import pytest

from tuber_studio.core.channel_plugins import (
    BUILTIN_VISUAL_CHANNEL_PROFILES,
    ChannelCapabilities,
    ChannelPluginRegistry,
    ChannelResult,
)
from tuber_studio.core.errors import PlatformRejected
from tuber_studio.core.plugins import PluginMeta


class VisualOnly:
    meta = PluginMeta(id="visual", domain="channel", name="仅展示")

    def visual_profile(self):
        return BUILTIN_VISUAL_CHANNEL_PROFILES["owner_chat"].model_copy(update={"channel_id": self.meta.id})


class Writer(VisualOnly):
    def __init__(self, name, behavior):
        caps = ChannelCapabilities(actions=("reply",), readback=True)
        self.meta = PluginMeta(id=name, domain="channel", name=name, capabilities=caps.tags())
        self.behavior = behavior
        self.calls = []

    async def preflight(self, target, text):
        if self.behavior == "preflight_failure":
            raise RuntimeError("confidential")
        if self.behavior == "preflight_mutation":
            target["user"]["uid"] = "changed"
        return ChannelResult(status="ready")

    async def submit(self, target, text, *, before_send):
        self.calls.append("submit")
        self.authorize_later = before_send
        if self.behavior == "mutate":
            target["uid"] = "changed"
        before_send()
        if self.behavior == "duplicate":
            before_send()
        if self.behavior == "timeout":
            await asyncio.Event().wait()
        if self.behavior == "failure":
            raise RuntimeError("confidential")
        if self.behavior == "rejected":
            raise PlatformRejected(12016, "confidential")
        return ChannelResult(status="accepted", receipt={"id": "1"})

    async def reconcile(self, target, **kwargs):
        self.calls.append("read")
        raise ValueError("confidential")


async def test_public_reads_require_opt_in_and_isolate_timeout_or_wrong_scope():
    class Reader(VisualOnly):
        meta = PluginMeta(id="reader", domain="channel", name="只读", capabilities=[
            "public_identity", "public_source",
        ])

        async def public_source(self, resource_id, *, item_id):
            return {"resource_id": resource_id, "platform_id": "2", "title": "示例", "item_id": "unrequested"}

        async def public_identity(self, uid):
            if uid == "7":
                await asyncio.Event().wait()
            if uid == "8":
                raise RuntimeError("confidential")
            return {"uid": uid, "name": "公开昵称"}

    registry = ChannelPluginRegistry()
    registry.register(VisualOnly())
    registry.register(Reader())
    for cid in ("visual", "missing"):
        with pytest.raises(ValueError, match="没有启用"):
            await registry.public_identity(cid, "9")
    for uid in ("7", "8"):
        with pytest.raises(ValueError, match="公开来源"):
            await registry.public_identity("reader", uid, timeout_seconds=0.05)
        assert [h.status for h in registry.list_health()] == ["ready", "degraded"]
        assert "confidential" not in repr(registry.list_health())
    with pytest.raises(ValueError, match="公开来源"):
        await registry.public_source("reader", "video", item_id="1")
    assert (await registry.public_identity("reader", "9")).name == "公开昵称"
    assert registry.list_health()[1].status == "ready"
    assert not registry.delivery_capabilities("reader").actions


@pytest.mark.parametrize("behavior", ["failure", "duplicate", "timeout"])
async def test_writer_isolation_after_authorization_is_uncertain_and_never_falls_back(behavior):
    registry = ChannelPluginRegistry()
    failed, healthy = Writer("failed", behavior), Writer("healthy", "pass")
    registry.register(failed)
    registry.register(healthy)
    calls = []
    result = await registry.submit(
        "failed", {}, "test", before_send=lambda: calls.append("allowed"), timeout_seconds=0.05,
    )
    assert result.status == "uncertain" and not result.receipt
    assert calls == ["allowed"] and failed.calls == ["submit"] and not healthy.calls
    with pytest.raises(ValueError):
        failed.authorize_later()
    read = await registry.reconcile("failed", {}, author_uid="7", text="test", started_at=1)
    assert read.status == "uncertain" and failed.calls == ["submit", "read"]
    assert registry.list_health()[0].status == "degraded"
    assert "confidential" not in repr(registry.list_health()) + repr(result) + repr(read)
    assert (await registry.submit("healthy", {}, "test", before_send=lambda: None)).status == "accepted"
    assert registry.list_health()[1].status == "ready"


async def test_visual_only_disabled_and_unbound_mention_cases_never_reach_a_write():
    registry = ChannelPluginRegistry()
    writer = Writer("writer", "pass")
    registry.register(VisualOnly())
    registry.register(writer)
    assert registry.resolve_visual_profile("visual").channel_id == "visual"
    assert not registry.delivery_capabilities("visual").actions
    for channel, target in (
        ("visual", {}), ("missing", {}), ("writer", {"mentions": [{"uid": "7"}]}),
        ("writer", {"action": "top_level"}),
    ):
        result = await registry.submit(channel, target, "test", before_send=lambda: pytest.fail("unexpected write"))
        assert result.status == "unsupported"
    registry.set_enabled("writer", False)
    result = await registry.submit("writer", {}, "test", before_send=lambda: pytest.fail("unexpected write"))
    assert result.status == "unsupported" and not writer.calls


async def test_authorization_failure_and_platform_rejection_are_not_retried_or_logged_as_plugin_fault():
    registry = ChannelPluginRegistry()
    writer = Writer("writer", "rejected")
    registry.register(writer)

    def deny():
        raise ValueError("quota changed")

    with pytest.raises(ValueError, match="quota changed"):
        await registry.submit("writer", {}, "test", before_send=deny)
    result = await registry.submit("writer", {}, "test", before_send=lambda: None)
    assert result.status == "rejected" and result.rejection_code == 12016
    assert "confidential" not in repr(result)
    assert registry.list_health()[0].status == "ready"


@pytest.mark.parametrize("behavior", ["mutate", "preflight_failure", "preflight_mutation"])
async def test_plugin_cannot_change_bound_target_or_consume_authority_when_preflight_fails(behavior):
    registry = ChannelPluginRegistry()
    writer = Writer("writer", behavior)
    registry.register(writer)
    target = {"uid": "7", "user": {"uid": "7"}}
    result = await registry.submit("writer", target, "test", before_send=lambda: pytest.fail("unexpected write"))
    assert result.status == "rejected" and target == {"uid": "7", "user": {"uid": "7"}}
    if behavior.startswith("preflight"):
        assert not writer.calls
    assert registry.list_health()[0].status == "degraded"
    assert "confidential" not in repr(registry.list_health())
