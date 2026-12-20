"""Bounded platform evidence and account notification adapter.

Only fixed platform API paths and verified resource identifiers reach requests.
Endpoint/signing semantics were checked against the PyPI bilibili-api-python
17.4.2 source distribution. The workflow reference is dsh-bili-scroll 398e4724,
not its permissions, prompts, ASR fallback, or host. Reads never mark read.
"""

from __future__ import annotations

import asyncio
import html
import json
import math
import re
import time
from contextlib import asynccontextmanager
from urllib.parse import urlsplit

import httpx

from ....core.errors import platform_rejection
from .browsing_feeds import AccountFeeds
from .browsing_fields import _identifier, _integer, _text
from .browsing_threads import PublicThreads
from .client import (
    _BV,
    BilibiliAccountExpired,
    BilibiliAdapter,
    PlatformReadError,
    PublishUncertain,
    _video_params,
    bilibili_web_headers,
)
from .comment_materials import MAX_IMAGE_BYTES, article_excerpt, comment_image_url
from .subtitles import deduplicate_subtitles

MAX_SUBTITLE_BYTES = 2 * 1024 * 1024
MAX_API_BYTES = 4 * 1024 * 1024
SUBTITLE_HOSTS = {"aisubtitle.hdslb.com", "i0.hdslb.com", "i1.hdslb.com", "i2.hdslb.com"}
CREDIT = re.compile(r"^(?:字幕(?:制作|提供|来源|组|by)|(?:翻译|听译|校对|时间轴|轴师|字幕员)[:：\s])", re.I)


def http_read_detail(error):
    """Retain transport diagnostics without echoing request or response data."""
    if isinstance(error, httpx.HTTPStatusError):
        return f"HTTP {error.response.status_code}"
    if isinstance(error, httpx.TimeoutException):
        return f"超时（{type(error).__name__}）"
    if isinstance(error, httpx.ConnectError):
        return "连接失败（ConnectError）"
    return f"请求失败（{type(error).__name__}）"


def _duration(value):
    if isinstance(value, str) and re.fullmatch(r"\d{1,4}(?::\d{1,2}){1,2}", value):
        value = sum(int(n) * 60**i for i, n in enumerate(reversed(value.split(":"))))
    if type(value) not in {int, float} or not math.isfinite(value) or value < 0:
        raise PlatformReadError("invalid", "平台返回的视频时长无效")
    return float(value)


class BrowsingAdapter(AccountFeeds, PublicThreads, BilibiliAdapter):
    """No browser emulation, generated fingerprints, or platform-write retries."""

    read_video_tags = True

    def __init__(
        self,
        credential=None,
        *,
        comment_transport: str | None = None,
        browser_profile_dir=None,
        browser_publisher=None,
        **kwargs,
    ):
        super().__init__(
            credential,
            comment_transport=comment_transport,
            browser_profile_dir=browser_profile_dir,
            browser_publisher=browser_publisher,
            **kwargs,
        )
        self.request_gate = None
        self._read_spacing = 0.1
        self._read_clock = 0.0
        self._read_gate = asyncio.Lock()
        self._frame_sampler = None
        self._stream_sampler = None

    async def video_frames(self, metadata, count=3, *, cid=None, timestamps=None, windows=None, sparse_range=None, known_times=()):
        from .frames import FrameSampler

        if self._frame_sampler is None:
            self._frame_sampler = FrameSampler(self)
        return await self._frame_sampler.frames(metadata, count, cid=cid, timestamps=timestamps, windows=windows,
                                               sparse_range=sparse_range, known_times=known_times)

    def _stream_reader(self):
        from .frames import FrameSampler
        from .stream_frame import StreamFrameSampler

        if self._frame_sampler is None:
            self._frame_sampler = FrameSampler(self)
        if self._stream_sampler is None:
            self._stream_sampler = StreamFrameSampler(self, self._frame_sampler.decoder)
        return self._stream_sampler

    async def video_stream_frame(self, metadata, *, cid, timestamp):
        return await self._stream_reader().frame(metadata, cid, timestamp)

    async def video_stream_clip(self, metadata, *, cid, start, end):
        return await self._stream_reader().clip(metadata, cid, start, end)

    async def video_stream_audio(self, metadata, *, cid, max_duration=600):
        return await self._stream_reader().audio(metadata, cid, max_duration=max_duration)

    async def close(self):
        if self._frame_sampler is not None:
            await self._frame_sampler.close()
        await super().close()

    async def _pace(self):
        if self.request_gate is not None:
            await self.request_gate()
        async with self._read_gate:
            await asyncio.sleep(max(0, self._read_clock + self._read_spacing - time.monotonic()))
            self._read_clock = time.monotonic()

    @asynccontextmanager
    async def _stream_get(self, path, params, *, anonymous: bool = False):
        if not anonymous:
            async with self.client.stream("GET", path, params=params, follow_redirects=False) as response:
                yield response
            return
        if self.anon_client is self._default_anon_client and isinstance(self.client._transport, httpx.MockTransport):
            request = httpx.Request(
                "GET",
                self.client.base_url.join(path),
                params=params,
                headers=bilibili_web_headers(),
            )
            response = await self.client.send(request, stream=True, follow_redirects=False)
            try:
                yield response
            finally:
                await response.aclose()
            return
        async with self.anon_client.stream("GET", path, params=params, follow_redirects=False) as response:
            yield response

    async def _video(self, video: str) -> dict:
        info = await super()._video(video)
        return info

    async def _get_payload(self, path, params, *, anonymous: bool = False):
        await self._pace()
        try:
            async with self._stream_get(path, params, anonymous=anonymous) as response:
                if response.status_code in {401, 403}:
                    raise PlatformReadError(
                        "permission",
                        f"平台拒绝读取（HTTP {response.status_code}），请检查登录与权限",
                        http_status=response.status_code,
                    )
                if response.status_code in {412, 429}:
                    raise PlatformReadError.restricted(response.status_code)
                response.raise_for_status()
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    body.extend(chunk)
                    if len(body) > MAX_API_BYTES:
                        raise PlatformReadError("too_large", "平台读取超过单响应字节上限")
                payload = json.loads(body)
        except httpx.HTTPError as error:
            raise PlatformReadError("network", "平台读取失败：" + http_read_detail(error)) from None
        except (ValueError, TypeError) as error:
            if isinstance(error, PlatformReadError):
                raise
            raise PlatformReadError("invalid", "平台返回无效JSON") from None
        if not isinstance(payload, dict) or type(payload.get("code")) is not int:
            raise PlatformReadError("invalid", "平台返回无效响应")
        # The inherited WBI signer calls this lower-level method directly.
        # Preserve its explicit anonymous-nav case, but classify expired real
        # logins and risk denials before that signer can erase their category.
        code = payload["code"]
        anonymous_nav = code == -101 and path == "/x/web-interface/nav" and (anonymous or not self._sessdata)
        if code == -101 and path == "/x/web-interface/nav" and not anonymous_nav:
            raise BilibiliAccountExpired("B站登录已失效")
        if code in {-101, -102, -111, -403} and not anonymous_nav:
            raise PlatformReadError("permission", "平台账号未登录、失效或无读取权限", code=code)
        if code in {-352, -412, -509}:
            raise PlatformReadError("restricted", f"平台风控或频率限制（code {code}）", code=code)
        if code in {-404, 12006, 12022, 62002, 62004, 62012}:
            messages = {
                62002: "视频已删除或设为不可见（code 62002）",
                62004: "视频正在审核中暂不可访问（code 62004）",
                62012: "视频仅作者自己可见（code 62012）",
                12022: "原评论已删除（code 12022）",
            }
            raise PlatformReadError("not_found", messages.get(code, "平台来源不存在或已删除"), code=code)
        if code in {12002, 12061}:
            raise PlatformReadError("closed", f"评论区已关闭或仅精选可见（code {code}）", code=code)
        if code != 0 and not anonymous_nav:
            raise PlatformReadError("platform", f"平台拒绝读取（code {code}）", code=code)
        return payload

    async def _read(self, path, params, *, anonymous: bool = False):
        payload = (
            await self._get_payload(path, params, anonymous=True)
            if anonymous
            else await self._get_payload(path, params)
        )
        # Only anonymous WBI nav is allowed through _get_payload with a
        # nonzero code. It supplies signing keys, not authenticated content.
        if payload["code"] != 0:
            raise PlatformReadError("permission", "平台账号未登录、失效或无读取权限", code=payload["code"])
        if not isinstance(payload.get("data"), (dict, list)):
            raise PlatformReadError("invalid", "平台返回无效数据")
        return payload["data"]

    async def _get(self, path, params, *, anonymous: bool = False):
        data = await self._read(path, params, anonymous=True) if anonymous else await self._read(path, params)
        if not isinstance(data, dict):
            raise PlatformReadError("invalid", "平台返回对象类型错误")
        return data

    async def read_comment_article(self, identity):
        identity = _identifier(identity)
        article = await self._get("/x/article/view", {"id": identity})
        return article_excerpt(article, identity)

    async def read_comment_image(self, url):
        url = comment_image_url(url)
        if url is None:
            raise PlatformReadError("invalid", "评论图片来源不属于支持的 B 站 CDN")
        request = httpx.Request("GET", url, headers={"Referer": "https://www.bilibili.com/"})
        await self._pace()
        try:
            response = await self.client.send(request, stream=True, auth=None, follow_redirects=False)
            try:
                response.raise_for_status()
                content_type = response.headers.get("content-type", "").partition(";")[0].strip().lower()
                if content_type not in {"image/jpeg", "image/png", "image/gif", "image/webp", "application/octet-stream"}:
                    raise PlatformReadError("invalid", "评论图片响应类型不受支持")
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(body) + len(chunk) > MAX_IMAGE_BYTES:
                        raise PlatformReadError("too_large", "评论图片下载超出字节上限")
                    body.extend(chunk)
                return bytes(body)
            finally:
                await response.aclose()
        except httpx.HTTPStatusError as error:
            code = error.response.status_code
            kind = "invalid" if error.response.is_redirect else (
                "restricted" if code in {412, 429} else "permission" if code in {401, 403} else "network"
            )
            raise PlatformReadError(kind, "评论图片下载失败：" + http_read_detail(error)) from None
        except httpx.HTTPError as error:
            raise PlatformReadError("network", "评论图片下载失败：" + http_read_detail(error)) from None

    async def self_uid(self):
        if not self._sessdata:
            raise PlatformReadError("permission", "需要配置当前账号SESSDATA")
        return _identifier((await self._get("/x/web-interface/nav", {})).get("mid"))

    def capabilities(self):
        return {
            name: True
            for name in (
                "recommend",
                "search",
                "popular",
                "following",
                "specified",
                "subtitles",
                "mentions",
                "replies",
                "likes",
                "system_notices",
                "unread_counts",
                "account_stats",
                "video_coin",
                "follow_user",
                "top_level",
                "dynamic_comments",
                "publication_visibility",
                "social_graph",
            )
        }

    @staticmethod
    def _parse_relation_items(raw, *, default_following=False, default_follower=False, default_special=False):
        if raw is None:
            raw = []
        if not isinstance(raw, list) or len(raw) > 200:
            raise PlatformReadError("invalid", "平台关系列表格式无效")
        items = []
        for row in raw:
            if not isinstance(row, dict):
                raise PlatformReadError("invalid", "平台关系条目格式无效")
            uid = _identifier(row.get("mid") if row.get("mid") is not None else row.get("uid"))
            name = _text(row.get("uname") if row.get("uname") is not None else row.get("name", ""), 100)
            attr = row.get("attribute")
            if attr is not None and type(attr) is not int:
                raise PlatformReadError("invalid", "平台关系属性格式无效")
            mutual = (attr == 6) if type(attr) is int else bool(row.get("mutual"))
            special = default_special or row.get("special") == 1 or bool(row.get("is_special"))
            following = default_following or mutual or special or (type(attr) is int and attr in {2, 6})
            follower = default_follower or mutual
            items.append(
                {
                    "uid": uid,
                    "name": name,
                    "following": bool(following),
                    "follower": bool(follower),
                    "mutual": bool(mutual),
                    "special": bool(special),
                    **({"attribute": attr} if type(attr) is int else {}),
                }
            )
        return items

    async def followings(self, account, page=1, limit=50):
        account = _identifier(account)
        _integer(page, minimum=1, maximum=100)
        _integer(limit, minimum=1, maximum=50)
        data = await self._get("/x/relation/followings", {"vmid": account, "pn": page, "ps": limit})
        items = self._parse_relation_items(data.get("list"), default_following=True)
        raw_total = data.get("total")
        total = _integer(raw_total, minimum=0) if raw_total is not None else None
        has_more = bool(items) and (page * limit < total if total is not None else len(items) >= limit)
        return {"items": items, "total": total, "page": page, "has_more": has_more}

    async def special_followings(self, page=1, limit=50):
        _integer(page, minimum=1, maximum=100)
        _integer(limit, minimum=1, maximum=50)
        data = await self._read("/x/relation/tag", {"tagid": -10, "pn": page, "ps": limit})
        if isinstance(data, dict):
            raw = data.get("list")
            raw_total = data.get("total")
            total = _integer(raw_total, minimum=0) if raw_total is not None else None
        else:
            raw = data
            total = None
        items = self._parse_relation_items(raw, default_following=True, default_special=True)
        has_more = bool(items) and (page * limit < total if total is not None else len(items) >= limit)
        return {"items": items, "total": total, "page": page, "has_more": has_more}

    async def followers(self, account, page=1, limit=50):
        account = _identifier(account)
        _integer(page, minimum=1, maximum=100)
        _integer(limit, minimum=1, maximum=50)
        data = await self._get("/x/relation/followers", {"vmid": account, "pn": page, "ps": limit})
        items = self._parse_relation_items(data.get("list"), default_follower=True)
        raw_total = data.get("total")
        total = _integer(raw_total, minimum=0) if raw_total is not None else None
        has_more = bool(items) and (page * limit < total if total is not None else len(items) >= limit)
        return {"items": items, "total": total, "page": page, "has_more": has_more}

    async def own_uploads(self, account, limit=3):
        account = _identifier(account)
        signed = await self.wbi_params({"mid": account, "pn": 1, "ps": limit, "order": "pubdate"})
        data = await self._get("/x/space/wbi/arc/search", signed)
        rows = (data.get("list") or {}).get("vlist")
        if not isinstance(rows, list):
            raise PlatformReadError("invalid", "个人投稿列表结构无效")
        return [
            {"bvid": _video_params(row["bvid"])["bvid"], "aid": _identifier(row["aid"])}
            for row in rows[:limit]
            if isinstance(row, dict) and row.get("bvid") and row.get("aid")
        ]

    async def own_dynamics(self, account, limit=3):
        return (await self.own_dynamics_page(account))["items"][:limit]

    async def own_dynamics_page(self, account, *, offset=""):
        if str(account) != await self.self_uid():
            raise PlatformReadError("permission", "只能扫描当前账号的动态")
        params = {"host_mid": str(account), "timezone_offset": -480}
        if offset:
            params["offset"] = _text(offset, 200)
        signed = await self.wbi_params(params)
        data = await self._get("/x/polymer/web-dynamic/v1/feed/space", signed)
        items = data.get("items") or []
        if not isinstance(items, list):
            raise PlatformReadError("invalid", "个人动态列表结构无效")
        targets = []
        for item in items:
            target = self._dynamic_comment_target(item)
            if not target or str(target["author_uid"]) != str(account):
                continue
            targets.append(target)
        more = data.get("has_more")
        next_offset = _text(str(data.get("offset") or ""), 200) if more else ""
        if more and (not next_offset or next_offset == offset):
            raise PlatformReadError("invalid", "个人动态列表游标未推进")
        return {"items": targets, "next_offset": next_offset}

    @staticmethod
    def _dynamic_comment_target(item):
        if not isinstance(item, dict) or item.get("type") not in {"DYNAMIC_TYPE_WORD", "DYNAMIC_TYPE_DRAW"}:
            return None
        basic = item.get("basic") or {}
        kind = basic.get("comment_type")
        if str(kind) not in {"11", "17"}:
            return None
        modules = item.get("modules") or {}
        try:
            oid = _identifier(basic.get("comment_id_str"))
            dynamic_id = _identifier(item.get("id_str"))
            author = _identifier((modules.get("module_author") or {}).get("mid"))
        except ValueError:
            return None
        return {"resource_type": "dynamic", "type": int(kind), "oid": oid, "dynamic_id": dynamic_id,
                "author_uid": author}

    async def _dynamic_detail(self, dynamic_id):
        from .reconciliation import dynamic_detail_params

        signed = await self.wbi_params(dynamic_detail_params(dynamic_id))
        item = (await self._get("/x/polymer/web-dynamic/v1/detail", signed)).get("item")
        if not isinstance(item, dict) or str(item.get("id_str")) != dynamic_id:
            raise PlatformReadError("not_found", "原始动态不可读或对象不一致")
        return item

    async def own_dynamic_target(self, account, dynamic_id):
        target = self._dynamic_comment_target(await self._dynamic_detail(_identifier(dynamic_id)))
        if not target or str(target["author_uid"]) != str(account):
            raise PlatformReadError("permission", "无法核验当前账号的动态评论区")
        return target

    @staticmethod
    def _dynamic_reaction_source(item):
        from .reconciliation import dynamic_summary

        modules = item.get("modules") or {}
        state = ((modules.get("module_stat") or {}).get("like") or {}).get("status")
        text = _text(dynamic_summary(modules.get("module_dynamic") or {}).get("text"))
        author = (modules.get("module_author") or {}).get("mid")
        if type(state) is not bool or not author or not text:
            return None
        return {"dynamic_id": _identifier(item["id_str"]), "author_uid": _identifier(author), "text": text, "liked": state}

    async def read_dynamic_like(self, dynamic_id):
        return self._dynamic_reaction_source(await self._dynamic_detail(_identifier(dynamic_id)))

    async def like_dynamic(self, target, *, before_send):
        if not self._sessdata or not self._csrf:
            raise ValueError("动态点赞需要当前账号的登录凭证")
        identifier = _identifier(target["dynamic_id"])
        before_send()
        try:
            response = await self.client.post("/x/dynamic/feed/dyn/thumb", params={"csrf": self._csrf},
                                              json={"dyn_id_str": identifier, "up": 1})
            response.raise_for_status()
            payload = response.json()
        except (httpx.HTTPError, ValueError):
            raise PublishUncertain("动态点赞结果待核对") from None
        if not isinstance(payload, dict) or type(payload.get("code")) is not int:
            raise PublishUncertain("B 站返回的动态点赞回执格式无效")
        if payload["code"] != 0:
            raise platform_rejection(
                payload,
                fallback="平台明确拒绝了本次动态点赞",
                secret_values=(self._sessdata, self._csrf),
            )
        return {"platform": "bilibili", "code": 0, "action": "dynamic_like", "dynamic_id": identifier}

    async def fetch_dynamic_comments(self, target):
        return (await self.dynamic_comments_page(target))["items"]

    async def dynamic_comments_page(self, target, *, page=1, root=""):
        target = self._target(target, top_level=True)
        if target["resource_type"] != "dynamic":
            raise ValueError("未核验动态评论区")
        params = {"oid": target["oid"], "type": target["type"], "pn": _integer(page, minimum=1), "ps": 20}
        if root:
            params["root"] = _identifier(root)
            data = await self._get("/x/v2/reply/reply", params)
        else:
            data = await self._get("/x/v2/reply", params | {"sort": 0})
        replies, meta = data.get("replies") or [], data.get("page") or {}
        if not isinstance(replies, list) or not isinstance(meta, dict):
            raise PlatformReadError("invalid", "动态评论分页结构无效")
        items = []
        try:
            if root:
                if data.get("root") and self._comment(data["root"])["comment_id"] != root:
                    raise ValueError()
                items = [self._comment(item, thread_id=root) for item in replies]
            else:
                for reply in replies:
                    head = self._comment(reply)
                    if head["thread_id"] != head["comment_id"] or head["parent_comment_id"]:
                        raise ValueError()
                    items.append(head)
                    items.extend(self._comment(item, thread_id=head["thread_id"], parent_comment_id=head["comment_id"])
                                 for item in reply.get("replies") or [])
        except (ValueError, KeyError, AttributeError, TypeError):
            raise PlatformReadError("invalid", "动态评论楼层关系无效") from None
        size = _integer(meta.get("size", 20), minimum=1)
        count = meta.get("count")
        more = bool(replies) and (page * size < count if type(count) is int else len(replies) >= size)
        self._record_comment_read(target["oid"], target["type"], root or "0")
        return {"items": items, "next_page": page + 1 if more else None}

    async def discover(self, source, keyword="", page=1, limit=20):
        _integer(page, minimum=1, maximum=10)
        _integer(limit, minimum=1, maximum=20)
        keyword = _text(keyword, 100).strip()
        account = None
        if source == "recommend":
            if keyword:
                raise ValueError("首页推荐不接受搜索词")
            account = await self.self_uid()
            signed = await self.wbi_params({"ps": limit, "fresh_idx": page})
            data = await self._get("/x/web-interface/wbi/index/top/feed/rcmd", signed)
            raw = data.get("item")
        elif source == "search":
            if not keyword:
                raise ValueError("搜索必须有真实非空关键词，不能回退热门")
            signed = await self.wbi_params(
                {
                    "search_type": "video",
                    "keyword": keyword,
                    "page": page,
                    "page_size": limit,
                    "order": "totalrank",
                }
            )
            data = await self._get("/x/web-interface/wbi/search/type", signed)
            raw = data.get("result")
        elif source == "popular":
            if keyword:
                raise ValueError("热门来源不接受搜索词")
            data = await self._get("/x/web-interface/popular", {"pn": page, "ps": limit})
            raw = data.get("list")
        elif source == "following":
            if keyword:
                raise ValueError("关注动态来源不接受搜索词")
            feed = await self.follow_feed(type_filter="video", limit=limit)
            video_items = []
            for entry in feed["items"]:
                if not entry.get("bvid"):
                    continue
                video_items.append(
                    {
                        "bvid": entry["bvid"],
                        "aid": entry.get("aid") or 0,
                        "title": entry.get("title") or "",
                        "owner_uid": entry.get("author_uid") or "",
                        "owner": entry.get("author_name") or "",
                        "duration": entry.get("duration") or 0,
                        "published_at": entry.get("timestamp"),
                        "category_id": entry.get("category_id"),
                        "source": source,
                        "keyword": keyword,
                        "page": page,
                    }
                )
            return {
                "items": video_items[:limit],
                "source": source,
                "keyword": keyword,
                "page": page,
                "account_id": feed["account_id"],
                "offset": feed["offset"],
                "has_more": feed["has_more"],
            }
        elif source == "specified":
            info = await self.video_metadata(keyword)
            return {"items": [info], "source": source, "keyword": keyword, "page": 1, "has_more": False}
        else:
            raise ValueError("不支持的发现来源")
        if not isinstance(raw, list) or len(raw) > 100:
            raise PlatformReadError("invalid", "视频发现列表格式无效")
        result = []
        for row in raw[:limit]:
            if not isinstance(row, dict):
                raise PlatformReadError("invalid", "视频候选格式无效")
            # Recommendation feeds may include ads or live rooms. They are not videos.
            if source == "recommend" and row.get("goto", "av") != "av":
                continue
            # Video search also returns course cards (type="ketang") without a BV.
            if source == "search" and row.get("type", "video") != "video":
                continue
            bvid = row.get("bvid")
            if not isinstance(bvid, str) or not _BV.fullmatch(bvid):
                raise PlatformReadError("invalid", "发现结果的视频标识无效")
            owner = row.get("owner") or {}
            result.append(
                {
                    "bvid": bvid,
                    "aid": int(_identifier(row.get("aid") or row.get("id"))),
                    "title": html.unescape(re.sub(r"</?em[^>]*>", "", _text(row.get("title"), 1000))),
                    "owner_uid": _identifier(owner.get("mid") or row.get("mid")),
                    "owner": _text(owner.get("name") or row.get("author") or "", 100),
                    "duration": _duration(row.get("duration", 0)),
                    "published_at": row.get("pubdate"),
                    "category_id": row.get("tid"),
                    "source": source,
                    "keyword": keyword,
                    "page": page,
                }
            )
        return {
            "items": result,
            "source": source,
            "keyword": keyword,
            "page": page,
            "account_id": account,
            "has_more": bool(raw) and not data.get("no_more", False),
        }

    async def video_metadata(self, video):
        data = await self._get("/x/web-interface/view", _video_params(video))
        bvid = data.get("bvid")
        if not isinstance(bvid, str) or not _BV.fullmatch(bvid):
            raise PlatformReadError("invalid", "视频BV标识无效")
        aid = int(_identifier(data.get("aid")))
        raw_parts = data.get("pages")
        if not isinstance(raw_parts, list) or not 1 <= len(raw_parts) <= 1000:
            raise PlatformReadError("invalid", "视频分P信息缺失或过大")
        parts = []
        for ordinal, part in enumerate(raw_parts, 1):
            if not isinstance(part, dict):
                raise PlatformReadError("invalid", "视频分P信息无效")
            parts.append(
                {
                    "cid": _identifier(part.get("cid")),
                    "page": ordinal,
                    "title": _text(part.get("part") or "", 1000),
                    "duration": _duration(part.get("duration", 0)),
                }
            )
        tags = await self._read(
            "/x/web-interface/view/detail/tag", {"bvid": bvid, "aid": aid, "cid": int(parts[0]["cid"])}
        ) if self.read_video_tags else []
        if not isinstance(tags, list):
            raise PlatformReadError("invalid", "平台标签格式无效")
        result = {
            "bvid": bvid,
            "aid": aid,
            "title": _text(data.get("title"), 1000),
            "description": _text(data.get("desc", "")),
            "tags": [_text(tag.get("tag_name"), 100) for tag in tags if isinstance(tag, dict)],
            "tags_missing": not tags,
            "owner_uid": _identifier((data.get("owner") or {}).get("mid")),
            "owner": _text((data.get("owner") or {}).get("name", ""), 100),
            "duration": _duration(data.get("duration")),
            "parts": parts,
            "published_at": data.get("pubdate"),
            "category_id": data.get("tid"),
            "fetched_at": time.time(),
            "description_complete": True,
        }
        self._record_video_read(result)
        return result

    @staticmethod
    def _subtitle_url(value):
        value = _text(value, 4096)
        value = "https:" + value if value.startswith("//") else value
        try:
            parsed = urlsplit(value)
            if (
                parsed.scheme != "https"
                or parsed.hostname not in SUBTITLE_HOSTS
                or parsed.port not in {None, 443}
                or parsed.username is not None
                or parsed.password is not None
            ):
                raise ValueError
        except ValueError:
            raise PlatformReadError("invalid", "字幕地址不在允许的HTTPS字幕来源中") from None
        return value

    async def list_subtitles(self, bvid, cid):
        params = _video_params(bvid)
        if "bvid" not in params:
            raise ValueError("字幕需要规范BV标识")
        cid = _identifier(cid)
        # Confirm membership; a remote caller cannot splice another video's CID.
        video = await self._get("/x/web-interface/view", params)
        if video.get("bvid") != bvid or not any(
            str(part.get("cid")) == cid for part in video.get("pages", []) if isinstance(part, dict)
        ):
            raise PlatformReadError("invalid", "字幕CID与当前视频分P不一致")
        signed = await self.wbi_params({"bvid": bvid, "cid": int(cid)})
        data = await self._get("/x/player/wbi/v2", signed)
        if data.get("cid") is not None and str(data["cid"]) != cid:
            raise PlatformReadError("invalid", "平台字幕CID与请求不一致")
        if data.get("need_login_subtitle"):
            raise PlatformReadError("permission", "平台要求登录后才能读取字幕")
        subtitle = data.get("subtitle")
        if subtitle is not None and not isinstance(subtitle, dict):
            raise PlatformReadError("invalid", "字幕轨道对象无效")
        if subtitle and subtitle.get("need_login_subtitle"):
            raise PlatformReadError("permission", "平台要求登录后才能读取字幕")
        raw = (subtitle or {}).get("subtitles")
        if raw is None:
            raise PlatformReadError("no_subtitles", "当前分P没有可读取CC字幕")
        if not isinstance(raw, list) or len(raw) > 100:
            raise PlatformReadError("invalid", "字幕轨道列表无效")
        tracks = []
        for row in raw:
            if not isinstance(row, dict):
                raise PlatformReadError("invalid", "字幕轨道无效")
            language = _text(row.get("lan"), 40)
            tracks.append(
                {
                    "bvid": bvid,
                    "cid": cid,
                    "track_id": _identifier(row.get("id_str") or row.get("id")),
                    "language": language,
                    "is_ai": row.get("type") == 1 or language.startswith("ai-"),
                    "url": self._subtitle_url(row.get("subtitle_url")),
                }
            )
        if not tracks:
            raise PlatformReadError("no_subtitles", "当前分P没有可读取CC字幕")
        return tracks

    async def fetch_subtitle(self, track):
        url = self._subtitle_url(track["url"])
        request = self.client.build_request("GET", url)
        # Cookies in the API client are domainless; never send them to CDN hosts.
        request.headers.pop("cookie", None)
        request.headers.pop("authorization", None)
        await self._pace()
        try:
            response = await self.client.send(request, stream=True, follow_redirects=False)
            try:
                if response.status_code in {401, 403}:
                    raise PlatformReadError("permission", f"字幕下载权限不足（HTTP {response.status_code}）")
                if response.status_code in {412, 429}:
                    raise PlatformReadError.restricted(response.status_code)
                response.raise_for_status()
                buffer = bytearray()
                async for chunk in response.aiter_bytes():
                    buffer.extend(chunk)
                    if len(buffer) > MAX_SUBTITLE_BYTES:
                        raise PlatformReadError("too_large", "字幕下载超出字节上限")
                payload = json.loads(buffer)
            finally:
                await response.aclose()
        except httpx.HTTPStatusError as error:
            kind = "invalid" if error.response.is_redirect else "network"
            raise PlatformReadError(
                kind, "字幕下载失败：" + http_read_detail(error) + "；不跟随重定向"
            ) from None
        except httpx.HTTPError as error:
            raise PlatformReadError("network", "字幕下载失败：" + http_read_detail(error)) from None
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise PlatformReadError("invalid", "字幕正文不是有效JSON") from None
        body = payload.get("body") if isinstance(payload, dict) else None
        if not isinstance(body, list) or len(body) > 20000:
            raise PlatformReadError("invalid", "字幕正文结构无效或过大")
        segments = []
        for index, row in enumerate(body):
            if not isinstance(row, dict):
                raise PlatformReadError("invalid", "字幕片段格式无效")
            start, end = _duration(row.get("from")), _duration(row.get("to"))
            text = _text(row.get("content"), 10000).strip()
            if end <= start or (segments and start < segments[-1]["start"]):
                raise PlatformReadError("invalid", "字幕时间范围无效")
            if text:
                segments.append(
                    {
                        "id": f"{track['cid']}:{track['track_id']}:{index}",
                        "start": start,
                        "end": end,
                        "text": text,
                    }
                )
        if not segments or all(CREDIT.match(row["text"]) for row in segments):
            raise PlatformReadError("empty", "字幕没有有效正文（空白或仅署名）")
        segments = deduplicate_subtitles(segments)
        for clean_idx, seg in enumerate(segments):
            seg["id"] = f"{track['cid']}:{track['track_id']}:{clean_idx}"
        if not segments or all(CREDIT.match(row["text"]) for row in segments):
            raise PlatformReadError("empty", "字幕没有有效正文（空白或仅署名）")
        return {
            **{key: track[key] for key in ("bvid", "cid", "track_id", "language", "is_ai")},
            "segments": segments,
            "coverage": {
                "complete": True,
                "segment_count": len(segments),
                "start": segments[0]["start"],
                "end": max(row["end"] for row in segments),
            },
            "fetched_at": time.time(),
        }

    async def subtitles(self, bvid, cid, languages=("zh-CN", "zh-Hans", "zh")):
        if not isinstance(languages, (tuple, list)) or not 1 <= len(languages) <= 10:
            raise ValueError("字幕语言优先级需要1到10项")
        tracks = await self.list_subtitles(bvid, cid)

        def rank(track):
            language = track["language"].removeprefix("ai-")
            return (
                next((i for i, v in enumerate(languages) if language == v), len(languages)),
                track["is_ai"],
            )

        return await self.fetch_subtitle(min(tracks, key=rank))
