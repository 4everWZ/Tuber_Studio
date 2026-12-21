"""Bilibili comment delivery against isolated HTTP responses, never a live account."""

import json
from types import SimpleNamespace
from urllib.parse import parse_qs

import httpx
import pytest

from tuber_studio.core.channel_plugins import (
    VIDEO_COMMENT_CHANNEL,
    ChannelPluginRegistry,
    ChannelReader,
    ChannelWriter,
)
from tuber_studio.infra.platforms.bilibili.browser_comments import BilibiliBrowserCommentPublisher
from tuber_studio.infra.platforms.bilibili.browsing import BrowsingAdapter
from tuber_studio.infra.platforms.bilibili.channel_plugin import register_builtin_channel_plugins

TEXT = "🌊 @珊瑚 一起看这条。"
MENTION = {"uid": "75", "name": "珊瑚", "start": 2, "end": 5}
TARGET = {
    "resource_type": "video", "type": 1, "oid": "12", "bvid": "BV1d8pU6xEZX",
    "root": "0", "parent": "0", "mentions": [MENTION],
}


def registry_for(adapter):
    registry = ChannelPluginRegistry()
    register_builtin_channel_plugins(registry, adapter_provider=lambda: adapter)
    return registry


@pytest.mark.parametrize("changed", ["", "uid", "video", "floor", "author", "resource"])
async def test_scoped_profile_and_discussion_reads_only_use_the_bound_gate(changed):
    gated, calls = [], []

    async def public_profile(uid):
        calls.append("public_profile")
        return {"uid": "76" if changed == "uid" else uid, "name": "珊瑚", "avatar_url": "not needed"}

    async def video_metadata(resource_id):
        calls.append("video_metadata")
        return {"bvid": "BV1d8pU6xEZ0" if changed == "video" else resource_id, "aid": 12, "title": "盐水实验"}

    async def read_video_thread(target):
        calls.append("read_video_thread")
        assert target["root"] == target["parent"] == "41" and target["oid"] == "12"
        return {
            "target": target | ({"oid": "13"} if changed == "resource" else {}),
            "source": {"comment_id": "42" if changed == "floor" else "41", "text": "鸡蛋会浮起来吗？",
                       "author_uid": "0" if changed == "author" else "33", "author_name": "阿鱼"},
            "items": [{"comment_id": "999", "text": "unrelated"}],
        }

    async def gate(method, *args):
        gated.append(method.__name__)
        return await method(*args)

    adapter = SimpleNamespace(
        public_profile=public_profile, video_metadata=video_metadata, read_video_thread=read_video_thread,
    )
    registry = ChannelPluginRegistry()
    register_builtin_channel_plugins(registry, adapter_provider=lambda: adapter, read_provider=lambda: gate)
    channel = VIDEO_COMMENT_CHANNEL
    assert isinstance(registry.get(channel), ChannelReader)
    assert registry.delivery_capabilities(channel).public_identity and registry.delivery_capabilities(channel).public_source
    if changed:
        with pytest.raises(ValueError, match="公开来源"):
            if changed == "uid":
                await registry.public_identity(channel, "75")
            else:
                await registry.public_source(channel, TARGET["bvid"], item_id="41")
        assert next(h for h in registry.list_health() if h.plugin_id == channel).status == "degraded"
        if changed == "video":
            assert calls == ["video_metadata"]
    else:
        person = await registry.public_identity(channel, "75")
        assert person.model_dump() == {"uid": "75", "name": "珊瑚"}
        video = await registry.public_source(channel, TARGET["bvid"])
        assert video.item_id is None and calls == ["public_profile", "video_metadata"]
        result = await registry.public_source(channel, TARGET["bvid"], item_id="41")
        assert result.platform_id == "12" and result.author_uid == "33" and result.item_id == "41"
        assert result.text == "鸡蛋会浮起来吗？" and "unrelated" not in repr(result)
    assert gated == calls and calls


@pytest.mark.parametrize(("root", "parent"), [("0", "0"), ("41", "42")])
async def test_real_adapter_submission_and_readback_preserve_comment_identity_and_mention(root, parent):
    adapter = BrowsingAdapter({"sessdata": "fixture", "csrf": "fixture"})
    await adapter.client.aclose()
    registry = registry_for(adapter)
    channel = VIDEO_COMMENT_CHANNEL
    assert isinstance(registry.get(channel), ChannelWriter)
    caps = registry.delivery_capabilities(channel)
    assert caps.readback and caps.structured_mentions and set(caps.actions) == {"top_level", "reply_public"}
    assert caps.inbound_mentions and caps.threaded_replies
    target = TARGET | {"root": root, "parent": parent}
    calls = []
    row = {
        "rpid": "503", "oid": 12, "type": 1, "root": root, "parent": parent,
        "member": {"mid": "900"}, "content": {"message": TEXT, "members": [{"mid": "75", "uname": "珊瑚"}]},
    }

    def respond(request):
        path = request.url.path
        if path.endswith("/nav"):
            data = {"wbi_img": {"img_url": "https://i0.hdslb.com/bfs/wbi/" + "a" * 32 + ".png",
                                "sub_url": "https://i0.hdslb.com/bfs/wbi/" + "b" * 32 + ".png"}}
        elif path == "/x/v2/reply/add":
            assert calls == ["authorized"]
            fields = parse_qs(request.content.decode())
            assert fields["oid"] == ["12"] and fields["root"] == [root] and fields["parent"] == [parent]
            assert fields["message"] == [TEXT]
            assert json.loads(fields["at_name_to_mid"][0]) == {"珊瑚": 75}
            calls.append("sent")
            data = {"rpid_str": "503"}
        else:
            assert path == ("/x/v2/reply" if root == "0" else "/x/v2/reply/reply")
            assert request.method == "GET" and request.url.params["oid"] == "12"
            data = {"replies": [row]}
        return httpx.Response(200, json={"code": 0, "data": data})

    adapter.client = httpx.AsyncClient(base_url="https://api.bilibili.com", transport=httpx.MockTransport(respond))
    async with adapter.client:
        result = await registry.submit(channel, target, TEXT, before_send=lambda: calls.append("authorized"))
        assert result.status == "accepted" and result.receipt["rpid"] == "503"

        async def check():
            return await registry.reconcile(channel, target, author_uid="900", text=TEXT, started_at=1, receipt=result.receipt)

        read = await check()
        assert read.status == "verified" and read.receipt["mention_uids"] == ["75"]
        row["invisible"] = True
        hidden = await check()
        assert hidden.status == "verified" and hidden.receipt["mention_uids"] == ["75"]
        assert hidden.verification["status"] == "not_visible"
        del row["invisible"]
        for key, value in [
            ("member", {"mid": "901"}), ("parent", "79"), ("rpid", "54"),
            ("content", {"message": TEXT, "members": []}),
            ("content", {"message": TEXT, "members": [{"mid": "74", "uname": "珊瑚"}]}),
            ("content", {"message": TEXT, "members": [{"mid": "75", "uname": "浮冰"}]}),
            ("content", {"message": TEXT + "！", "members": [{"mid": "75", "uname": "珊瑚"}]}),
        ]:
            previous = row.copy()
            row[key] = value
            assert (await check()).status == "uncertain"
            row.clear()
            row.update(previous)
        assert calls == ["authorized", "sent"]


@pytest.mark.parametrize("override", [
    {"mentions": []}, {"mentions": [MENTION | {"uid": "0"}]}, {"mentions": [MENTION | {"start": True}]},
    {"mentions": [MENTION | {"end": 8}]}, {"mentions": [MENTION | {"name": "同名"}]},
    {"parent": "8"}, {"resource_type": "dynamic"}, {"bvid": ""}, {"pending_mentions": [{}]},
    {"action": "reply_public"}, {"uploaded_picture": {}},
])
async def test_invalid_comment_destination_or_mention_is_rejected_before_transport(override):
    registry = registry_for(None)
    result = await registry.submit(
        VIDEO_COMMENT_CHANNEL, TARGET | override, TEXT, before_send=lambda: pytest.fail("unexpected authorization")
    )
    assert result.status == "rejected" and result.reason == "invalid_comment_binding"


async def test_browser_mention_is_unsupported_even_when_visible_text_looks_correct():
    adapter = SimpleNamespace(
        resolve_comment_transport=lambda **kw: "browser_ui", publish_top_level=lambda *_: pytest.fail("unexpected write"),
        reconcile_publication=lambda *_: None,
    )
    registry = registry_for(adapter)
    result = await registry.submit(
        VIDEO_COMMENT_CHANNEL, TARGET, TEXT, before_send=lambda: pytest.fail("unexpected authorization")
    )
    assert result.status == "unsupported" and result.reason == "mentions_unavailable"
    with pytest.raises(ValueError, match="未发送"):
        await BilibiliBrowserCommentPublisher.publish_comment(object(), TARGET, TEXT)


async def test_unknown_picture_comment_requires_unique_original_on_a_covered_interval_and_both_views():
    picture = {"img_src": "https://i0.hdslb.com/bfs/new_dyn/post.png", "img_width": 960, "img_height": 512,
               "img_size": 123.4}
    target = TARGET | {"uploaded_picture": picture, "submitted_until": 104.2}
    shown = picture | {"img_src": "//i2.hdslb.com/bfs/new_dyn/post.png@320w.webp"}
    content = {"message": TEXT, "pictures": [shown], "members": [{"mid": "75", "uname": "珊瑚"}]}
    row = {
        "rpid": 503, "oid": 12, "type": 1, "root": 0, "parent": 0, "ctime": 100,
        "member": {"mid": "900"}, "content": content,
    }
    pages, probes, views = [], [], []
    adapter = BrowsingAdapter({"sessdata": "fixture", "csrf": "fixture"})
    await adapter.client.aclose()
    adapter._read_spacing = 0

    def respond(request):
        assert request.method == "GET" and request.url.path == "/x/v2/reply"
        assert request.url.params["oid"] == "12" and request.url.params["sort"] == "0"
        page = int(request.url.params["pn"])
        probes.append(page)
        return httpx.Response(200, json={"code": 0, "data": pages[page - 1]})

    async def verify(destination, receipt):
        views.append(receipt["rpid"])
        return {"status": "public_visible", "auth_visible": True, "anon_visible": len(views) == 1}

    adapter.verify_publication = verify
    registry = registry_for(adapter)
    adapter.client = httpx.AsyncClient(base_url="https://api.bilibili.com", transport=httpx.MockTransport(respond))

    async def check():
        return await registry.reconcile(VIDEO_COMMENT_CHANNEL, target, author_uid="900", text=TEXT, started_at=100.8)

    async with adapter.client:
        pages.extend([
            {"replies": [row | {"rpid": 501, "ctime": 105}], "page": {"num": 1, "size": 1, "count": 2}},
            {"replies": [row], "page": {"num": 2, "size": 1, "count": 2}},
        ])
        result = await check()
        assert result.status == "verified" and result.receipt["rpid"] == "503"
        assert result.receipt["attachment_verified"] and probes == [1, 2]
        assert "post.png" not in repr(result)
        assert (await check()).reason == "comment_not_visible"
        pages[0]["replies"][0]["ctime"] = 100
        assert (await check()).reason == "ambiguous"
        pages[1]["page"]["count"] = 3
        assert (await check()).reason == "incomplete_comment_window"
        for override in [
            {"member": {"mid": 901}}, {"mid": 901}, {"oid": 13}, {"type": 17}, {"parent": 2},
            {"root": 2}, {"ctime": 99}, {"ctime": 105}, {"invisible": 1},
            {"content": content | {"message": TEXT + " "}},
            {"content": content | {"members": [{"mid": "76", "uname": "珊瑚"}]}},
            {"content": content | {"members": [{"mid": "75", "uname": "珊瑚2"}]}},
            {"content": content | {"members": [{"mid": "75"}]}},
            {"content": content | {"pictures": []}},
            {"content": content | {"pictures": [shown, shown]}},
            {"content": content | {"pictures": [shown | {"img_height": 511}]}},
            *({"content": content | {"pictures": [shown | {"img_src": url}]}} for url in (
                "https://i0.hdslb.com/bfs/new_dyn/different.png",
                "https://i0.hdslb.com.example.org/bfs/new_dyn/post.png",
                "https://i0.hdslb.com/bfs/new_dyn/post.png@x/other.png",
                "https://i0.hdslb.com/bfs/new_dyn/post.png?query=1",
            )),
        ]:
            pages[:] = [{"replies": [row | override]}]
            unresolved = await check()
            assert unresolved.status == "uncertain" and not unresolved.receipt, override
        assert views == ["503", "503"]
    await adapter.close()


def test_public_share_target_is_opt_in_primary_only_and_plugin_isolated(monkeypatch):
    registry = ChannelPluginRegistry()
    register_builtin_channel_plugins(registry, adapter_provider=lambda: None, read_provider=lambda: None)
    channel = VIDEO_COMMENT_CHANNEL
    role = {"bilibili_owner": {"uid": "75", "name": "珊瑚", "alt_uids": ["95"]}}
    assert registry.public_share_target(channel, role).model_dump() == {"uid": "75", "name": "珊瑚"}
    assert registry.public_share_target(channel, {"bilibili_owner": {"name": "珊瑚", "alt_uids": ["95"]}}) is None
    assert registry.public_share_target("unregistered", role) is None
    assert registry_for(None).public_share_target(channel, role) is None
    plugin = registry.get(channel)

    def broken(card):
        card.clear()
        raise RuntimeError("unavailable")

    monkeypatch.setattr(plugin, "public_share_target", broken)
    assert registry.public_share_target(channel, role) is None
    assert role["bilibili_owner"]["uid"] == "75"
    assert registry.private_actors(role) == (("bilibili", "75"), ("bilibili", "95"))


async def test_native_share_plugin_can_address_owner_without_comment_markup_or_private_chat():
    from tuber_studio.core.channel_plugins import ChannelCapabilities, ChannelIdentity, ChannelResult
    from tuber_studio.core.plugins import PluginMeta

    calls = []

    class NativeChannel:
        meta = PluginMeta(
            id="native_gallery", name="Gallery", domain="channel",
            capabilities=["public_share_target", *ChannelCapabilities(
                actions=("share",), public_identity=True, readback=True,
            ).tags()],
        )

        def public_share_target(self, character):
            return ChannelIdentity(uid=character["gallery_id"], name="青")

        async def public_identity(self, uid):
            return ChannelIdentity(uid=uid, name="青")

        async def preflight(self, target, text):
            assert target == {"action": "share", "resource_id": "42", "recipient": "gallery-person"}
            return ChannelResult(status="ready")

        async def submit(self, target, text, *, before_send):
            before_send()
            calls.append((target["recipient"], text))
            return ChannelResult(status="accepted", receipt={"id": "ack"})

        async def reconcile(self, target, *, author_uid, text, started_at, receipt):
            assert receipt == {"id": "ack"}
            return ChannelResult(status="verified", receipt=receipt, verification={"resource": target["resource_id"]})

    registry = ChannelPluginRegistry()
    plugin = NativeChannel()
    channel = plugin.meta.id
    registry.register(plugin)
    role = {"gallery_id": "gallery-person"}
    person = registry.public_share_target(channel, role)
    assert person == await registry.public_identity(channel, "gallery-person")
    assert not registry.private_actors(role)
    target = {"action": "share", "resource_id": "42", "recipient": person.uid}
    assert (await registry.preflight(channel, target | {"mentions": [MENTION]}, "")).status == "unsupported"
    response = await registry.submit(channel, target, "", before_send=lambda: calls.append("allowed"))
    assert calls == ["allowed", ("gallery-person", "")]
    readback = await registry.reconcile(channel, target, author_uid="me", text="", started_at=1, receipt=response.receipt)
    assert readback.status == "verified" and readback.verification == {"resource": "42"}
