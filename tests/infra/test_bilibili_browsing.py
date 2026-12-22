"""Evidence, account scope and one-shot platform boundaries, without real writes."""

import json
from urllib.parse import parse_qs

import httpx
import pytest
import pytest_asyncio

from tuber_studio.infra.platforms.bilibili.browsing import BrowsingAdapter, PlatformReadError
from tuber_studio.infra.platforms.bilibili.client import PublishUncertain

BV = "BV1d8pU6xEZX"


def result(data, code=0):
    return httpx.Response(200, json={"code": code, "data": data})


def nav():
    return result(
        {
            "mid": 9,
            "wbi_img": {
                "img_url": "https://i0.hdslb.com/bfs/wbi/7cd084941338484aae1ad9425b84077c.png",
                "sub_url": "https://i0.hdslb.com/bfs/wbi/4932caff0ff746eab6f01bf08b70ac45.png",
            },
        }
    )


def metadata():
    return {
        "bvid": BV,
        "aid": 123,
        "title": "真实完整标题",
        "desc": "完整视频简介，不是搜索摘要",
        "owner": {"mid": 77, "name": "作者"},
        "duration": 120,
        "pages": [
            {"cid": 456, "part": "第一P", "duration": 60},
            {"cid": 457, "part": "第二P", "duration": 60},
        ],
    }


def video():
    return {
        "bvid": BV,
        "aid": 123,
        "title": "<em class=keyword>水下</em>故事",
        "duration": 120,
        "owner": {"mid": 77, "name": "作者"},
    }


def comment(identity=100, author=9, parent=0, text="鱼鱼自己的评论"):
    return {
        "rpid": identity,
        "root": 0 if identity == 100 else 100,
        "parent": parent,
        "member": {"mid": author, "uname": "同名用户"},
        "content": {"message": text},
        "ctime": 1,
    }


def event(kind="reply", resource="video"):
    return {
        "event_id": "1001",
        "kind": kind,
        "account_id": "9",
        "sender_uid": "7",
        "sender_name": "同名用户",
        "resource_type": resource,
        "oid": "123",
        "root": "100",
        "parent": "101",
        "comment_id": "101",
        "timestamp": 200,
        "source_text": "你好鱼鱼",
    }


@pytest_asyncio.fixture
async def adapter_factory():
    adapters = []

    async def create(handler, credentials=True):
        adapter = BrowsingAdapter(
            {"sessdata": "secret-session", "csrf": "secret-csrf"} if credentials else {}
        )
        original = adapter.client
        adapter.client = httpx.AsyncClient(
            base_url=original.base_url,
            headers=original.headers,
            cookies=original.cookies,
            transport=httpx.MockTransport(handler),
            follow_redirects=False,
        )
        await original.aclose()
        adapter._read_spacing = 0
        adapters.append(adapter)
        return adapter

    yield create
    for adapter in adapters:
        await adapter.close()


async def test_own_upload_comments_are_read_newest_and_owner_is_rechecked(adapter_factory):
    owner = 9
    top_level = comment(identity=100, author=7, text="你好鱼鱼")

    def handler(request):
        path = request.url.path
        if path == "/x/web-interface/nav":
            return nav()
        if path == "/x/space/wbi/arc/search":
            assert request.url.params["mid"] == "9" and request.url.params["order"] == "pubdate"
            return result({"list": {"vlist": [{"bvid": BV, "aid": 123}]}})
        if path == "/x/web-interface/view":
            return result(metadata() | {"owner": {"mid": owner}})
        if path == "/x/v2/reply":
            assert request.url.params["sort"] == "0"
            return result({"replies": [top_level], "page": {"count": 1}})
        assert path == "/x/v2/reply/reply"
        return result({"root": top_level, "replies": []})

    adapter = await adapter_factory(handler)
    assert await adapter.own_uploads("9") == [{"bvid": BV, "aid": "123"}]
    assert (await adapter.fetch(BV, newest=True))["items"][0]["comment_id"] == "100"
    source = event(kind="own_comment") | {"comment_id": "100", "parent": "100"}
    assert (await adapter.read_public_thread(source))["source"]["author_uid"] == "7"
    owner = 77
    with pytest.raises(PlatformReadError, match="不属于当前账号"):
        await adapter.read_public_thread(source)


async def test_empty_search_never_falls_back_and_anonymous_recommend_never_claims_login(adapter_factory):
    requests = []
    adapter = await adapter_factory(lambda request: requests.append(request), credentials=False)
    with pytest.raises(ValueError, match="非空关键词"):
        await adapter.discover("search")
    with pytest.raises(PlatformReadError) as denied:
        await adapter.discover("recommend")
    assert denied.value.kind == "permission"
    assert requests == []


@pytest.mark.parametrize(
    "source,path,key",
    [
        ("recommend", "/x/web-interface/wbi/index/top/feed/rcmd", "item"),
        ("search", "/x/web-interface/wbi/search/type", "result"),
        ("popular", "/x/web-interface/popular", "list"),
    ],
)
async def test_discovery_preserves_source_and_real_page(adapter_factory, source, path, key):
    requests = []

    def handle(request):
        requests.append(request)
        if request.url.path == "/x/web-interface/nav":
            return nav()
        assert request.url.path == path
        assert (
            request.url.params.get(
                "fresh_idx" if source == "recommend" else "page" if source == "search" else "pn"
            )
            == "2"
        )
        return result({key: [video()]})

    adapter = await adapter_factory(handle)
    output = await adapter.discover(source, "水下" if source == "search" else "", page=2)
    assert output["items"][0]["title"] == "水下故事"
    assert output["items"][0]["owner_uid"] == "77"
    assert output["source"] == source and output["page"] == 2
    assert not any(request.method != "GET" for request in requests)


@pytest.mark.parametrize("card_type", ["ketang", "video"])
async def test_search_ignores_course_cards_but_rejects_invalid_video_ids(adapter_factory, card_type):
    def handle(request):
        if request.url.path == "/x/web-interface/nav":
            return nav()
        assert request.url.path == "/x/web-interface/wbi/search/type"
        return result(
            {
                "result": [
                    {"type": card_type, "bvid": "", "aid": 438856364},
                    video() | {"type": "video"},
                ]
            }
        )

    adapter = await adapter_factory(handle)
    if card_type == "ketang":
        output = await adapter.discover("search", "大肥鱼", page=3)
        assert [item["bvid"] for item in output["items"]] == [BV]
        assert output["has_more"] and output["page"] == 3
    else:
        with pytest.raises(PlatformReadError, match="视频标识无效"):
            await adapter.discover("search", "大肥鱼", page=3)


async def test_metadata_reads_full_description_real_tags_and_all_part_identifiers(adapter_factory):
    def handle(request):
        if request.url.path == "/x/web-interface/view":
            return result(metadata())
        assert request.url.path == "/x/web-interface/view/detail/tag"
        return result([{"tag_name": "科普"}])

    adapter = await adapter_factory(handle)
    output = await adapter.video_metadata(BV)
    assert output["description_complete"] and output["description"] == metadata()["desc"]
    assert output["tags"] == ["科普"] and not output["tags_missing"]
    assert [row["cid"] for row in output["parts"]] == ["456", "457"]


def subtitle_handler(request):
    if request.url.path == "/x/web-interface/nav":
        return nav()
    if request.url.path == "/x/web-interface/view":
        return result(metadata())
    if request.url.path == "/x/player/wbi/v2":
        return result(
            {
                "cid": 456,
                "subtitle": {
                    "subtitles": [
                        {
                            "id": 1,
                            "lan": "zh",
                            "type": 1,
                            "subtitle_url": "https://aisubtitle.hdslb.com/ai.json",
                        },
                        {"id": 2, "lan": "zh", "type": 0, "subtitle_url": "https://i0.hdslb.com/manual.json"},
                    ]
                },
            }
        )
    assert request.url == "https://i0.hdslb.com/manual.json"
    assert "cookie" not in request.headers and "authorization" not in request.headers
    return httpx.Response(200, json={"body": [{"from": 1.2, "to": 2.7, "content": "章鱼有三个心脏"}]})


async def test_subtitle_prefers_manual_same_language_has_times_and_strips_api_cookies(adapter_factory):
    adapter = await adapter_factory(subtitle_handler)
    calls = []

    async def gate():
        calls.append(1)

    adapter.request_gate = gate
    output = await adapter.subtitles(BV, "456", ["zh"])
    assert not output["is_ai"] and output["track_id"] == "2"
    assert output["segments"] == [{"id": "456:2:0", "start": 1.2, "end": 2.7, "text": "章鱼有三个心脏"}]
    assert output["coverage"]["complete"] and len(calls) == 4


async def test_wrong_cid_stops_before_requesting_player_or_cdn(adapter_factory):
    requests = []

    def handle(request):
        requests.append(request)
        assert request.url.path == "/x/web-interface/view"
        return result(metadata())

    adapter = await adapter_factory(handle)
    with pytest.raises(PlatformReadError) as caught:
        await adapter.subtitles(BV, "999")
    assert caught.value.kind == "invalid" and len(requests) == 1


@pytest.mark.parametrize(
    "player,kind",
    [
        ({"need_login_subtitle": True, "subtitle": {"subtitles": []}}, "permission"),
        ({"subtitle": {"subtitles": []}}, "no_subtitles"),
        ({"subtitle": "bad"}, "invalid"),
        ({"cid": 999, "subtitle": {"subtitles": []}}, "invalid"),
    ],
)
async def test_absent_subtitle_and_login_requirement_are_not_conflated(adapter_factory, player, kind):
    def handle(request):
        if request.url.path == "/x/web-interface/nav":
            return nav()
        if request.url.path == "/x/web-interface/view":
            return result(metadata())
        return result(player)

    adapter = await adapter_factory(handle)
    with pytest.raises(PlatformReadError) as caught:
        await adapter.subtitles(BV, "456")
    assert caught.value.kind == kind


@pytest.mark.parametrize(
    "body,kind",
    [
        ([], "empty"),
        ([{"from": 0, "to": 1, "content": "字幕by小鱼"}], "empty"),
        ([{"from": 0, "to": 1, "content": "   "}], "empty"),
        ([{"from": 5, "to": 1, "content": "正文"}], "invalid"),
    ],
)
async def test_invalid_and_credit_only_subtitles_do_not_become_content(adapter_factory, body, kind):
    adapter = await adapter_factory(lambda request: httpx.Response(200, json={"body": body}))
    track = {
        "url": "https://i0.hdslb.com/sub.json",
        "bvid": BV,
        "cid": "456",
        "track_id": "1",
        "language": "zh",
        "is_ai": False,
    }
    with pytest.raises(PlatformReadError) as caught:
        await adapter.fetch_subtitle(track)
    assert caught.value.kind == kind


@pytest.mark.parametrize(
    "url",
    [
        "http://i0.hdslb.com/a",
        "https://127.0.0.1/a",
        "https://i0.hdslb.com.evil.invalid/a",
        "https://user@i0.hdslb.com/a",
        "https://i0.hdslb.com:444/a",
    ],
)
async def test_subtitle_url_validation_before_any_network(adapter_factory, url):
    adapter = await adapter_factory(lambda request: pytest.fail("untrusted URL requested"))
    with pytest.raises(PlatformReadError):
        await adapter.fetch_subtitle({"url": url})


@pytest.mark.parametrize(
    "failure,kind",
    [
        ("redirect", "invalid"),
        ("too_large", "too_large"),
        ("forbidden", "permission"),
        ("timeout", "network"),
    ],
)
async def test_subtitle_download_failures_are_not_no_subtitle(adapter_factory, failure, kind):
    requests = []

    def handle(request):
        requests.append(request)
        if failure == "redirect":
            return httpx.Response(302, headers={"Location": "https://127.0.0.1/secret"})
        if failure == "too_large":
            return httpx.Response(200, content=b"x" * (2 * 1024 * 1024 + 1))
        if failure == "forbidden":
            return httpx.Response(403)
        raise httpx.ReadTimeout("private URL and secret-session must not leak")

    adapter = await adapter_factory(handle)
    with pytest.raises(PlatformReadError) as caught:
        await adapter.fetch_subtitle({"url": "https://i0.hdslb.com/sub.json"})
    assert caught.value.kind == kind and len(requests) == 1
    assert "secret-session" not in str(caught.value)


@pytest.mark.parametrize("stage", ["api", "subtitle"])
@pytest.mark.parametrize(
    "status,kind",
    [
        (302, "network"),
        (401, "permission"),
        (403, "permission"),
        (412, "restricted"),
        (429, "restricted"),
        (503, "network"),
    ],
)
async def test_read_http_status_is_visible_without_request_secrets(adapter_factory, stage, status, kind):
    seen = []

    def handle(request):
        seen.append(request)
        return httpx.Response(
            status,
            headers={"location": "https://private.invalid/?secret-query", "set-cookie": "secret-cookie"},
            text="secret-response-body",
        )

    adapter = await adapter_factory(handle)
    with pytest.raises(PlatformReadError) as caught:
        if stage == "api":
            await adapter._get("/x/web-interface/view", {"bvid": BV, "token": "secret-query"})
        else:
            await adapter.fetch_subtitle({"url": "https://i0.hdslb.com/sub.json?token=secret-query"})
    expected = "invalid" if stage == "subtitle" and status == 302 else kind
    assert caught.value.kind == expected and f"HTTP {status}" in str(caught.value)
    assert len(seen) == 1
    assert all(word not in str(caught.value) for word in ("secret", "https://", "hdslb.com", "bilibili.com"))


@pytest.mark.parametrize("stage", ["api", "subtitle"])
@pytest.mark.parametrize(
    "error_type", [httpx.ReadTimeout, httpx.ConnectTimeout, httpx.ConnectError, httpx.ReadError]
)
async def test_read_transport_type_is_visible_without_exception_details(adapter_factory, stage, error_type):
    seen = []

    def handle(request):
        seen.append(request)
        raise error_type(
            "https://private.invalid/?secret-query Cookie=secret-session Authorization=secret-header",
            request=request,
        )

    adapter = await adapter_factory(handle)
    with pytest.raises(PlatformReadError) as caught:
        if stage == "api":
            await adapter._get("/x/web-interface/view", {"bvid": BV, "token": "secret-query"})
        else:
            await adapter.fetch_subtitle({"url": "https://i0.hdslb.com/sub.json?token=secret-query"})
    assert caught.value.kind == "network" and error_type.__name__ in str(caught.value)
    assert len(seen) == 1 and "secret" not in str(caught.value) and "https://" not in str(caught.value)


@pytest.mark.parametrize("code,kind", [(-101, "permission"), (-412, "restricted"), (-404, "not_found")])
async def test_platform_read_errors_remain_distinct(adapter_factory, code, kind):
    adapter = await adapter_factory(lambda request: result({}, code))
    with pytest.raises(PlatformReadError) as caught:
        await adapter.discover("popular")
    assert caught.value.kind == kind


async def test_signer_login_expiry_preserves_permission_category(adapter_factory):
    adapter = await adapter_factory(lambda request: result({}, -101))
    with pytest.raises(PlatformReadError) as caught:
        await adapter.discover("search", "真实关键词")
    assert caught.value.kind == "permission"


@pytest.mark.parametrize("kind", [1, 11, 12, 17])
async def test_notification_pages_account_scope_ids_and_same_second_events(adapter_factory, kind):
    paths = []

    def handle(request):
        paths.append(request.url.path)
        if request.url.path == "/x/web-interface/nav":
            return nav()
        assert request.url.path == "/x/msgfeed/at"
        assert request.url.params["id"] == "1000" and request.url.params["at_time"] == "200"
        return result(
            {
                "cursor": {"is_end": True, "id": 1001, "time": 200},
                "items": [
                    {
                        "id": 1001,
                        "user": {"mid": 7, "nickname": "用户"},
                        "at_time": 200,
                        "item": {
                            "business_id": kind,
                            "subject_id": 123,
                            "root_id": 100,
                            "source_id": 101,
                            "target_id": 100,
                            "source_content": "你好鱼鱼",
                            "uri": "https://www.bilibili.com/opus/900",
                        },
                    }
                ],
            }
        )

    adapter = await adapter_factory(handle)
    page = await adapter.notifications("mention", {"id": "1000", "time": 200})
    assert page["account_id"] == "9" and page["items"][0]["comment_id"] == "101"
    incoming = page["items"][0]
    assert incoming["resource_type"] == {1: "video", 12: "article"}.get(kind, "dynamic")
    if kind == 12:
        assert incoming["type"] == 12 and incoming["reply_supported"]
    if kind in (11, 17):
        assert incoming["type"] == kind and incoming["dynamic_id"] == "900"
    assert page["cursor"] == {"id": "1001", "time": 200, "is_end": True}
    assert not page["has_more"] and not any("read" in path for path in paths)
    with pytest.raises(ValueError):
        await adapter.notifications("follow")


async def test_video_discussion_refresh_reads_one_thread_without_notification_or_scroll_side_effects(
    adapter_factory,
):
    requests = []

    def handle(request):
        requests.append(request)
        assert request.method == "GET" and request.url.path == "/x/v2/reply/reply"
        assert dict(request.url.params) == {"oid": "123", "type": "1", "root": "100", "pn": "1", "ps": "20"}
        return result({"root": comment(author=88), "replies": [comment(101, 7, 100, "新的讨论内容")]})

    adapter = await adapter_factory(handle)
    target = {"oid": "123", "bvid": BV, "type": 1, "root": "100", "parent": "101"}
    thread = await adapter.read_video_thread(target)
    assert thread["source"] == {
        "comment_id": "101",
        "author_uid": "7",
        "author_name": "同名用户",
        "text": "新的讨论内容",
    }
    assert [item["comment_id"] for item in thread["items"]] == ["100", "101"]
    assert thread["target"] == target
    assert await adapter.read_video_reply(target) == {"author_uid": "7", "text": "新的讨论内容"}
    assert len(requests) == 2


async def test_thread_resumes_older_pages_and_still_reads_latest_page(adapter_factory):
    pages, checkpoint = [], {}
    failed = True

    def handle(request):
        nonlocal failed
        page = int(request.url.params["pn"])
        pages.append(page)
        if page == 3 and failed:
            failed = False
            return httpx.Response(503)
        replies = [comment(page * 100 + i, 7, 100, "楼内讨论") for i in range(1, 21 if page < 3 else 2)]
        return result({"root": comment(author=88), "replies": replies, "page": {"count": 41, "size": 20}})

    adapter = await adapter_factory(handle)
    target = {"oid": "123", "bvid": BV, "type": 1, "root": "100", "parent": "301"}
    with pytest.raises(ValueError):
        await adapter.read_video_thread(target, checkpoint=checkpoint.update)
    assert checkpoint["next_page"] == 3 and pages == [1, 2, 3]
    read = await adapter.read_video_thread(target, resume=checkpoint)
    assert pages == [1, 2, 3, 1, 3] and read["coverage"]["complete"]
    assert read["source"]["comment_id"] == "301" and len(read["items"]) == 42


async def test_real_reply_source_must_match_actor_and_own_original_comment(adapter_factory):
    def handle(request):
        if request.url.path == "/x/web-interface/nav":
            return nav()
        if request.url.path == "/x/v2/reply/reply":
            return result({"root": comment(), "replies": [comment(101, 7, 100, "你好鱼鱼")]})
        assert request.url.path == "/x/web-interface/view"
        return result(metadata())

    adapter = await adapter_factory(handle)
    thread = await adapter.read_public_thread(event())
    assert thread["target"]["parent"] == "101" and thread["target"]["bvid"] == BV
    assert thread["source"]["author_uid"] == "7" and not thread["coverage"]["complete"]
    with pytest.raises(PlatformReadError):
        await adapter.read_public_thread(event() | {"account_id": "8"})
    with pytest.raises(PlatformReadError):
        await adapter.read_public_thread(event() | {"sender_uid": "8"})


async def test_article_invitation_reads_verified_body_and_original_floor(adapter_factory):
    from tuber_studio.infra.platforms.bilibili.browser_comments import BilibiliBrowserCommentPublisher

    source = comment(101, 7, 100, "@小鱼")
    source["content"]["members"] = [{"mid": 9, "uname": "小鱼"}]

    def handle(request):
        assert request.method == "GET"
        if request.url.path == "/x/web-interface/nav":
            return nav()
        if request.url.path == "/x/v2/reply/reply":
            assert request.url.params["type"] == "12"
            return result({"root": comment(author=99), "replies": [source]})
        assert request.url.path == "/x/article/view" and request.url.params["id"] == "123"
        return result({"id": 123, "content": "<p>原作正文</p>", "title": "标题"})

    adapter = await adapter_factory(handle)
    thread = await adapter.read_public_thread(event("mention", "article") | {"type": 12, "source_text": "@小鱼"})
    assert thread["public_text"] == "原作正文" and thread["items"][0]["comment_id"] == "100"
    assert BilibiliBrowserCommentPublisher._build_url(thread["target"])[0].endswith("/read/cv123#reply101")


@pytest.mark.parametrize("mentioned_uid", ["9", "8", None])
async def test_mention_notification_requires_native_current_account_uid_and_real_floor(adapter_factory, mentioned_uid):
    source = comment(101, 7, 100, "@同名用户 你好")
    if mentioned_uid:
        source["content"]["members"] = [{"mid": mentioned_uid, "uname": "同名用户"}]

    def handle(request):
        if request.url.path == "/x/web-interface/nav":
            return nav()
        if request.url.path == "/x/v2/reply/reply":
            return result({"root": comment(author=99), "replies": [source]})
        assert request.url.path == "/x/web-interface/view"
        return result(metadata())

    adapter = await adapter_factory(handle)
    notice = event("mention") | {"source_text": source["content"]["message"]}
    if mentioned_uid != "9":
        with pytest.raises(PlatformReadError, match="真实提及"):
            await adapter.read_public_thread(notice)
        return
    thread = await adapter.read_public_thread(notice)
    assert thread["target"]["root"] == "100" and thread["target"]["parent"] == "101"
    assert thread["source"]["author_uid"] == "7"
    assert thread["items"][1]["mentions"] == [{"uid": "9", "name": "同名用户"}]
    source["oid"] = 999
    with pytest.raises(PlatformReadError, match="原始楼关系无效"):
        await adapter.read_public_thread(notice)


async def test_reply_to_someone_else_is_not_treated_as_reply_to_bot(adapter_factory):
    def handle(request):
        if request.url.path == "/x/web-interface/nav":
            return nav()
        return result({"root": comment(author=44), "replies": [comment(101, 7, 100, "你好鱼鱼")]})

    adapter = await adapter_factory(handle)
    with pytest.raises(PlatformReadError) as caught:
        await adapter.read_public_thread(event())
    assert caught.value.kind == "permission"


async def test_reply_to_unread_descendant_does_not_fall_back_to_own_root(adapter_factory):
    def handle(request):
        if request.url.path == "/x/web-interface/nav":
            return nav()
        return result({"root": comment(), "replies": [comment(101, 7, 999, "你好鱼鱼")]})

    adapter = await adapter_factory(handle)
    with pytest.raises(PlatformReadError) as caught:
        await adapter.read_public_thread(event())
    assert caught.value.kind == "permission"


@pytest.mark.parametrize("kind", ["reply", "own_comment"])
async def test_own_dynamic_root_requires_matching_resource_actor_and_target(adapter_factory, kind):
    dynamic = {
        "id_str": "900", "type": "DYNAMIC_TYPE_DRAW",
        "basic": {"comment_id_str": "123", "comment_type": 11},
        "modules": {"module_author": {"mid": 9}, "module_dynamic": {"desc": {"text": "我的图文"}}},
    }

    def handle(request):
        assert request.method == "GET"
        if request.url.path == "/x/web-interface/nav":
            return nav()
        if request.url.path == "/x/v2/reply/reply":
            return result({"root": comment(100, 7, 0, "你好鱼鱼"), "replies": []})
        return result({"item": dynamic})

    adapter = await adapter_factory(handle)
    source = event(kind, "dynamic") | {"dynamic_id": "900", "type": 11, "comment_id": "100", "parent": "100"}
    thread = await adapter.read_public_thread(source)
    assert thread["source"]["author_uid"] == "7" and thread["public_text"] == "我的图文"
    assert thread["dynamic_source"] is None
    for patch in ({"parent": "101"}, {"sender_uid": "8"}, {"root": "99"}, {"oid": "900"}, {"type": 17}):
        with pytest.raises(PlatformReadError):
            await adapter.read_public_thread(source | patch)
    dynamic["modules"]["module_author"]["mid"] = 8
    with pytest.raises(PlatformReadError):
        await adapter.read_public_thread(source)


@pytest.mark.parametrize("kind,dynamic_kind", [(17, "DYNAMIC_TYPE_WORD"), (11, "DYNAMIC_TYPE_DRAW")])
async def test_text_dynamic_uses_real_original_not_video_fallback(adapter_factory, kind, dynamic_kind):
    def handle(request):
        if request.url.path == "/x/web-interface/nav":
            return nav()
        if request.url.path == "/x/v2/reply/reply":
            assert request.url.params["type"] == str(kind)
            return result({"root": comment(), "replies": [comment(101, 7, 100, "你好鱼鱼")]})
        assert request.url.path == "/x/polymer/web-dynamic/v1/detail"
        return result(
            {
                "item": {
                    "id_str": "123",
                    "type": dynamic_kind,
                    "basic": {"comment_type": kind, "comment_id_str": "123"},
                    "modules": {"module_dynamic": {
                        "desc": {"text": "公开原动态正文"},
                        "major": {"draw": {"items": [{"src": "https://i0.hdslb.com/bfs/new_dyn/test.gif"}]}},
                    }},
                }
            }
        )

    adapter = await adapter_factory(handle)
    output = await adapter.read_public_thread(event(resource="dynamic"))
    assert output["public_text"] == "公开原动态正文" and output["target"]["bvid"] is None
    assert output["target"]["type"] == kind
    assert output["_work_images"] == [{"kind": "image", "url": "https://i0.hdslb.com/bfs/new_dyn/test.gif"}]


@pytest.mark.parametrize("top_level,kind", [(True, 1), (False, 1), (False, 11), (False, 17)])
async def test_write_top_level_and_reply_have_different_roots_and_valid_receipt(adapter_factory, top_level, kind):
    sent = []
    checkpoints = []

    def handle(request):
        if request.url.path == "/x/web-interface/nav":
            return nav()
        assert checkpoints == ["checked"]
        sent.append(parse_qs(request.content.decode()))
        return result({"rpid": 555})

    adapter = await adapter_factory(handle)
    target = {"resource_type": "video" if kind == 1 else "dynamic", "oid": "123", "type": kind}
    if not top_level:
        target |= {"root": "100", "parent": "101"}
    method = adapter.publish_top_level if top_level else adapter.publish_resource_reply
    text = "具体内容留言" if top_level else "@同名用户 本鱼也想问！（哈哈）"
    output = await method(target, text, before_send=lambda: checkpoints.append("checked"))
    assert output["rpid"] == "555" and len(sent) == 1
    assert output["type"] == kind and sent[0]["type"] == [str(kind)]
    assert sent[0]["root"] == ["0" if top_level else "100"]
    assert sent[0]["parent"] == ["0" if top_level else "101"]
    assert sent[0]["message"] == [text]


async def test_comment_like_sends_only_verified_target_and_action(adapter_factory):
    posts = []
    checked = []

    def handle(request):
        if request.url.path == "/x/web-interface/nav":
            return nav()
        assert checked == [True]
        assert request.method == "POST" and request.url.path == "/x/v2/reply/action"
        posts.append(parse_qs(request.content.decode()))
        return result(None)

    adapter = await adapter_factory(handle)
    receipt = await adapter.like_comment(
        {"resource_type": "dynamic", "oid": "123", "root": "100", "parent": "101"},
        before_send=lambda: checked.append(True),
    )
    assert receipt == {"platform": "bilibili", "code": 0, "action": "comment_like",
                       "oid": "123", "type": 17, "rpid": "101"}
    payload, = posts
    assert {key: value for key, value in payload.items() if key not in {"csrf", "csrf_token"}} == {
        "oid": ["123"], "type": ["17"], "rpid": ["101"], "action": ["1"],
    }
    assert payload["csrf"] == payload["csrf_token"]


async def test_final_authorization_prevents_post_after_preparing_signature(adapter_factory):
    seen = []

    def handle(request):
        seen.append(request.method)
        assert request.method == "GET"
        return nav()

    def stopped():
        raise ValueError("紧急停止")

    adapter = await adapter_factory(handle)
    with pytest.raises(ValueError, match="紧急停止"):
        await adapter.publish_top_level({"resource_type": "video", "oid": "123"}, "留言", stopped)
    assert seen == ["GET"]


async def test_missing_write_receipt_is_uncertain_never_a_read_retry(adapter_factory):
    writes = []

    def handle(request):
        if request.method == "GET":
            return nav()
        writes.append(request)
        return result({})

    adapter = await adapter_factory(handle)
    with pytest.raises(PublishUncertain):
        await adapter.publish_top_level({"resource_type": "video", "oid": "123"}, "留言")
    assert len(writes) == 1


@pytest.mark.parametrize(
    "auth_rows,anon_rows,status",
    [
        ([], [], "not_found"),
        ([{"rpid": 555, "ctime": 1000}], [{"rpid": 555, "ctime": 1000}], "public_visible"),
        ([{"rpid": 555, "ctime": 1000}], [], "self_only"),
        ([{"rpid": 555, "ctime": 1000, "invisible": 1}], [{"rpid": 555, "ctime": 1000, "invisible": 1}], "shadow_deleted"),
    ],
)
async def test_publication_acceptance_is_independent_from_first_page_visibility(
    adapter_factory, auth_rows, anon_rows, status
):
    seen = []

    def handle(request):
        seen.append((request.url.path, dict(request.url.params), request.headers.get("cookie")))
        if request.url.path == "/x/web-interface/nav":
            return nav() if request.headers.get("cookie") else result(
                {
                    "wbi_img": {
                        "img_url": "https://i0.hdslb.com/bfs/wbi/7cd084941338484aae1ad9425b84077c.png",
                        "sub_url": "https://i0.hdslb.com/bfs/wbi/4932caff0ff746eab6f01bf08b70ac45.png",
                    }
                },
                code=-101,
            )
        if request.url.path == "/x/v2/reply/wbi/main":
            assert request.url.params["seek_rpid"] == "555"
            return result({"replies": []})
        assert request.url.params.get("sort") == "0"
        if request.headers.get("cookie"):
            return result({"replies": auth_rows})
        assert "w_rid" in request.url.params and "wts" in request.url.params
        return result({"replies": anon_rows})

    adapter = await adapter_factory(handle)
    output = await adapter.verify_publication({"resource_type": "video", "oid": "123"}, {"rpid": "555"})
    assert output["status"] == status
    assert "secret" not in json.dumps(output)
    assert any(path == "/x/v2/reply" and cookie is None for path, _, cookie in seen)


async def test_verify_publication_sub_reply_checks_last_page_and_overflow_not_deleted(adapter_factory):
    pages_seen = []

    def handle(request):
        if request.url.path == "/x/web-interface/nav":
            if request.headers.get("cookie"):
                return nav()
            return result(
                {
                    "wbi_img": {
                        "img_url": "https://i0.hdslb.com/bfs/wbi/7cd084941338484aae1ad9425b84077c.png",
                        "sub_url": "https://i0.hdslb.com/bfs/wbi/4932caff0ff746eab6f01bf08b70ac45.png",
                    }
                },
                code=-101,
            )
        if request.url.path == "/x/v2/reply/reply":
            pn = int(request.url.params["pn"])
            pages_seen.append((pn, bool(request.headers.get("cookie"))))
            if pn == 1:
                return result({"replies": [{"rpid": 100 + i} for i in range(20)], "page": {"count": 45, "size": 20}})
            assert pn == 3
            return result({"replies": [{"rpid": 555, "ctime": 2000}], "page": {"count": 45, "size": 20}})
        # High-traffic top-level overflow: 20 newer comments pushed published_at=1000 off page 1
        return result({"replies": [{"rpid": 900 + i, "ctime": 1500 + i} for i in range(20)]})

    adapter = await adapter_factory(handle)
    sub = await adapter.verify_publication(
        {"resource_type": "video", "oid": "123", "root": "100", "parent": "100"}, {"rpid": "555"}
    )
    assert sub["status"] == "public_visible"
    assert (3, True) in pages_seen and (3, False) in pages_seen
    middle = await adapter.verify_publication(
        {"resource_type": "video", "oid": "123", "root": "100", "parent": "100"}, {"rpid": "500"}
    )
    assert middle["status"] == "not_found"
    assert not middle["coverage"]["auth_covered"] and not middle["coverage"]["anon_covered"]

    overflow = await adapter.verify_publication(
        {"resource_type": "video", "oid": "123"}, {"rpid": "555", "published_at": 1000}
    )
    assert overflow["status"] == "not_found"


async def test_dynamic_top_level_visibility_uses_the_same_seek_as_the_public_page(adapter_factory):
    views = []

    def handle(request):
        if request.url.path == "/x/web-interface/nav":
            if request.headers.get("cookie"):
                return nav()
            return result(
                {"wbi_img": {
                    "img_url": "https://i0.hdslb.com/bfs/wbi/7cd084941338484aae1ad9425b84077c.png",
                    "sub_url": "https://i0.hdslb.com/bfs/wbi/4932caff0ff746eab6f01bf08b70ac45.png",
                }},
                code=-101,
            )
        assert request.url.path == "/x/v2/reply/wbi/main"
        assert request.url.params["type"] == "11"
        assert request.url.params["seek_rpid"] == "555"
        assert "w_rid" in request.url.params
        views.append(bool(request.headers.get("cookie")))
        return result({"replies": [{"rpid": 555, "ctime": 2000}], "cursor": {"is_end": False}})

    adapter = await adapter_factory(handle)
    verified = await adapter.verify_publication(
        {"resource_type": "dynamic", "oid": "123", "type": 11}, {"rpid": "555"}
    )
    assert verified["status"] == "public_visible"
    assert verified["coverage"]["scope"] == "dynamic_seek"
    assert views == [True, False]


async def test_exact_browser_seek_finds_nested_reply_missing_in_anonymous_listing(adapter_factory):
    def handle(request):
        if request.url.path == "/x/web-interface/nav":
            return nav()
        nested = {"rpid_str": "555", "root_str": "42", "parent_str": "43", "ctime": 2000}
        if request.url.path == "/x/v2/reply/reply":
            return result({"replies": [nested] if request.headers.get("cookie") else []})
        assert request.url.path == "/x/v2/reply/wbi/main"
        assert not request.headers.get("cookie")
        assert request.url.params["seek_rpid"] == "555"
        assert "w_rid" in request.url.params
        return result({"replies": [{"rpid": 42, "replies": [nested]}]})

    adapter = await adapter_factory(handle)
    report = await adapter.verify_publication(
        {"resource_type": "video", "oid": "123", "root": "42", "parent": "43"}, {"rpid": "555"},
    )
    assert report["status"] == "public_visible"
    assert report["coverage"]["anon_seek_found"] is True


@pytest.mark.parametrize(
    "anonymous_root,anonymous_parent,expected",
    [
        ({"rpid": 42}, {"rpid": 43}, "self_only"),
        ({"rpid": 42}, None, "not_found"),
        (None, {"rpid": 43}, "not_found"),
        ({"rpid": 42, "invisible": 1}, {"rpid": 43}, "not_found"),
        ({"rpid": 42}, {"rpid": 43, "invisible": 1}, "not_found"),
    ],
)
async def test_missing_reply_requires_public_original_thread_and_parent(
    adapter_factory, anonymous_root, anonymous_parent, expected
):
    def handle(request):
        if request.url.path == "/x/web-interface/nav":
            return nav()
        if request.url.path == "/x/v2/reply/wbi/main":
            assert request.url.params["seek_rpid"] == "555"
            return result({"replies": []})
        assert request.url.path == "/x/v2/reply/reply"
        if request.headers.get("cookie"):
            return result({"root": {"rpid": 42}, "replies": [{"rpid": 43}, {"rpid": 555}]})
        return result({"root": anonymous_root, "replies": [anonymous_parent] if anonymous_parent else []})

    adapter = await adapter_factory(handle)
    report = await adapter.verify_publication(
        {"resource_type": "video", "oid": "123", "root": "42", "parent": "43"}, {"rpid": "555"},
    )
    assert report["status"] == expected
    assert report["auth_visible"] is True and report["anon_found"] is False
    coverage = report["coverage"]
    assert coverage["anon_covered"] is True
    assert coverage["anon_root_visible"] is bool(anonymous_root and not anonymous_root.get("invisible"))
    assert coverage["anon_parent_visible"] is bool(anonymous_parent and not anonymous_parent.get("invisible"))
    assert bool(report.get("reason")) is (expected == "not_found")


async def test_verify_publication_preserves_risk_error_code_and_publish_captures_hints(adapter_factory):
    def handle(request):
        if request.url.path == "/x/web-interface/nav":
            return nav()
        if request.method == "POST" and request.url.path == "/x/v2/reply/add":
            return result({"rpid": 555, "success_action": 0, "need_captcha": False, "reply": {"invisible": False}})
        if not request.headers.get("cookie"):
            return httpx.Response(200, json={"code": -352, "message": "风控校验失败"})
        return result({"replies": [{"rpid": 555, "ctime": 1000}]})

    adapter = await adapter_factory(handle)
    receipt = await adapter.publish_top_level({"resource_type": "video", "oid": "123"}, "一条测试评论")
    assert receipt["rpid"] == "555"
    assert receipt["success_action"] == 0
    assert receipt["need_captcha"] is False
    assert receipt["reply_invisible"] is False

    checked = await adapter.verify_publication({"resource_type": "video", "oid": "123"}, receipt)
    assert checked["status"] == "check_failed"
    assert checked["error_code"] == -352
    assert checked["auth_visible"] is True
    assert checked["anon_visible"] is None

@pytest.mark.parametrize("failure", ["请求超时", "传输异常", "HTTP 502", "响应不是有效 JSON"])
async def test_comment_transport_failure_is_sanitized_and_never_retried(adapter_factory, failure):
    calls = []

    def handle(request):
        if request.url.path.endswith("/nav"):
            return nav()
        assert request.url.path == "/x/v2/reply/add"
        calls.append(request.method)
        if failure == "请求超时":
            raise httpx.ReadTimeout("secret-session")
        if failure == "传输异常":
            raise httpx.RemoteProtocolError("secret-csrf")
        return httpx.Response(502 if failure == "HTTP 502" else 200, text="secret-session")

    adapter = await adapter_factory(handle)
    with pytest.raises(PublishUncertain) as raised:
        await adapter.publish_top_level({"resource_type": "video", "oid": "42"}, "测试原稿")
    assert str(raised.value) == f"评论发布结果待核对（{failure}），不会自动重试"
    assert calls == ["POST"]


@pytest.mark.parametrize("nested", [False, True])
async def test_image_comment_upload_then_one_bound_pictures_form(adapter_factory, settings, nested):
    content = (settings.root / "assets/whale/cheerful.gif").read_bytes()
    events = []
    def handle(request):
        if request.url.path.endswith("/nav"):
            return nav()
        if request.url.path.endswith("/upload_bfs"):
            assert events == ["prepare"] and content in request.content
            return result({"image_url":"https://i0.hdslb.com/bfs/unit.gif","image_height":16,
                           "image_width":24,"img_size":len(content)/1024})
        assert request.url.path == "/x/v2/reply/add" and events == (["submit"] if nested else ["prepare","uploaded","submit"])
        fields = parse_qs(request.content.decode())
        assert fields["oid"] == ["42"] and fields["type"] == ["1"]
        assert fields["root"] == ["100" if nested else "0"] and fields["parent"] == ["101" if nested else "0"]
        assert fields["message"] == ["看看这张图。"]
        if nested:
            assert "pictures" not in fields
        else:
            assert json.loads(fields["pictures"][0]) == [{"img_src":"https://i0.hdslb.com/bfs/unit.gif",
                                                          "img_width":24,"img_height":16,"img_size":len(content)/1024}]
        events.append("accepted")
        return result({"rpid":555})
    adapter = await adapter_factory(handle)
    target = {"resource_type":"video","oid":"42","bvid":BV}
    if nested:
        target.update(root="100",parent="101")
    if nested:
        receipt = await adapter.publish_resource_reply(target, "看看这张图。", before_send=lambda: events.append("submit"))
    else:
        receipt = await adapter.publish_top_level(target,"看看这张图。",image={"mime_type":"image/gif","content":content},
                             prepare_authorized=lambda: events.append("prepare") or True,
                             before_send=lambda: events.append("submit"), on_uploaded=lambda picture: events.append("uploaded"))
    assert receipt["rpid"] == "555" and events[-1] == "accepted"


async def test_reply_add_sends_standard_browser_headers_and_video_referer(adapter_factory):
    captured = {}

    def handle(request):
        if request.url.path == "/x/web-interface/nav":
            return nav()
        if request.method == "POST" and request.url.path == "/x/v2/reply/add":
            captured["user_agent"] = request.headers.get("user-agent")
            captured["accept_language"] = request.headers.get("accept-language")
            captured["origin"] = request.headers.get("origin")
            captured["referer"] = request.headers.get("referer")
            return result({"rpid": 999})
        raise AssertionError(f"Unexpected: {request.method} {request.url}")

    adapter = await adapter_factory(handle)
    receipt = await adapter.publish_top_level({"resource_type": "video", "oid": "42", "bvid": BV}, "测试头")
    assert receipt["rpid"] == "999"
    assert captured["user_agent"] and captured["user_agent"] != "Mozilla/5.0"
    assert "Chrome/" in captured["user_agent"]
    assert captured["accept_language"] == "zh-CN,zh;q=0.9"
    assert captured["origin"] == "https://www.bilibili.com"
    assert captured["referer"] == f"https://www.bilibili.com/video/{BV}/"


async def test_pre_comment_engagement_sends_heartbeat_reads_missing_thread_and_respects_dwell(
    adapter_factory, monkeypatch
):
    seen = []
    sleeps = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr("tuber_studio.infra.platforms.bilibili.client.asyncio.sleep", fake_sleep)

    def handle(request):
        seen.append((request.method, request.url.path))
        if request.url.path == "/x/web-interface/nav":
            return nav()
        if request.url.path == "/x/web-interface/view":
            return result(metadata())
        if request.url.path == "/x/click-interface/web/heartbeat":
            form = parse_qs(request.content.decode())
            assert form["aid"] == ["123"]
            assert form["cid"] == ["456"]
            assert 15 <= int(form["played_time"][0]) <= 45
            return result({})
        if request.url.path == "/x/v2/reply":
            return result({"replies": [], "page": {"count": 0}})
        if request.url.path == "/x/v2/reply/reply":
            return result({"root": comment(100), "replies": [], "page": {"count": 1}})
        if request.method == "POST" and request.url.path == "/x/v2/reply/add":
            form = parse_qs(request.content.decode())
            assert "at_name_to_mid" not in form
            return result({"rpid": 777})
        raise AssertionError(f"Unexpected: {request.method} {request.url}")

    adapter = await adapter_factory(handle)
    # Under default MockTransport, pre-comment engagement & dwell are bypassed.
    receipt_mock = await adapter.publish_top_level({"resource_type": "video", "oid": "123", "bvid": BV}, "默认跳过")
    assert receipt_mock["rpid"] == "777"
    assert [p for _, p in seen] == ["/x/web-interface/nav", "/x/v2/reply/add"]
    assert [s for s in sleeps if s > 0] == []

    # When pre_comment_engagement is enabled, it fetches metadata, sends heartbeat, reads /x/v2/reply, and dwells.
    seen.clear()
    sleeps.clear()
    adapter._pre_comment_engagement = True
    adapter._pre_comment_dwell_range = (4.0, 12.0)
    receipt_real = await adapter.publish_top_level({"resource_type": "video", "oid": "123", "bvid": BV}, "真实观影后留言")
    assert receipt_real["rpid"] == "777"
    paths = [p for _, p in seen]
    assert "/x/web-interface/view" in paths
    assert "/x/click-interface/web/heartbeat" in paths
    assert "/x/v2/reply" in paths
    assert paths[-1] == "/x/v2/reply/add"
    dwells = [s for s in sleeps if s > 0]
    assert len(dwells) == 1 and 4.0 <= dwells[0] <= 12.0

    # If thread was just read via read_video_thread(), pre-comment engagement skips redundant /x/v2/reply/reply.
    seen.clear()
    sleeps.clear()
    await adapter.read_video_thread({"oid": "123", "bvid": BV, "type": 1, "root": "100", "parent": "100"})
    seen.clear()
    await adapter.publish_resource_reply(
        {"resource_type": "video", "oid": "123", "bvid": BV, "root": "100", "parent": "100"},
        "刚读过楼就直接回",
    )
    paths_reply = [p for _, p in seen]
    assert "/x/click-interface/web/heartbeat" in paths_reply
    assert "/x/v2/reply/reply" not in paths_reply
    assert paths_reply[-1] == "/x/v2/reply/add"
    dwells_reply = [s for s in sleeps if s > 0]
    assert len(dwells_reply) == 1 and 4.0 <= dwells_reply[0] <= 12.0


async def test_verify_publication_anon_zero_with_auth_records_marks_check_failed_not_self_only(adapter_factory):
    def handle(request):
        if request.url.path == "/x/web-interface/nav":
            return nav()
        if request.url.path == "/x/v2/reply/wbi/main":
            return result({"replies": []})
        assert request.url.path == "/x/v2/reply"
        if request.headers.get("cookie"):
            rows = [{"rpid": 555, "ctime": 2000}] + [{"rpid": 900 + i, "ctime": 1900 - i} for i in range(19)]
            return result({"replies": rows, "page": {"count": 20}})
        # Anonymous endpoint returns 0 records despite 20 authenticated records
        return result({"replies": [], "page": {"count": 0}})

    adapter = await adapter_factory(handle)
    report = await adapter.verify_publication({"resource_type": "video", "oid": "123"}, {"rpid": "555"})
    assert report["status"] == "check_failed"
    assert report["auth_visible"] is True
    assert report["anon_visible"] is None
    assert report["coverage"]["auth_records"] == 20
    assert report["coverage"]["anon_records"] == 0
    assert report["coverage"]["anon_covered"] is False
    assert "0 条记录" in report["reason"]


async def test_dynamic_account_and_floor_cursor_use_actual_comment_resource(adapter_factory):
    def handle(request):
        path, params = request.url.path, request.url.params
        assert request.method == "GET"
        if path == "/x/web-interface/nav":
            return nav()
        if path.endswith("/feed/space"):
            assert params["offset"] == "older"
            return result({"items": [{"type": "DYNAMIC_TYPE_DRAW", "id_str": "900",
                         "modules": {"module_author": {"mid": 9}},
                         "basic": {"comment_id_str": "123", "comment_type": 11}}],
                         "has_more": True, "offset": "next"})
        assert params["oid"] == "123" and params["type"] == "11" and params["pn"] == "2"
        if path == "/x/v2/reply":
            return result({"replies": [comment(author=7) | {"rcount": 88}], "page": {"size": 20, "count": 41}})
        assert path == "/x/v2/reply/reply" and params["root"] == "100"
        return result({"root": comment(author=7), "replies": [comment(102, 8, 100, "新问题")],
                       "page": {"size": 20, "count": 21}})

    adapter = await adapter_factory(handle)
    account_page = await adapter.own_dynamics_page("9", offset="older")
    assert account_page["next_offset"] == "next"
    target, = account_page["items"]
    parents = await adapter.dynamic_comments_page(target, page=2)
    assert parents["next_page"] == 3 and parents["items"][0]["reply_count"] == 88
    replies = await adapter.dynamic_comments_page(target, page=2, root="100")
    assert replies["next_page"] is None and replies["items"][0]["parent_comment_id"] == "100"
