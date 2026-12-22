"""Bilibili browsing adapter AccountFeeds methods."""

from __future__ import annotations

import time
from urllib.parse import urlsplit

from .browsing_fields import _identifier, _integer, _text
from .client import (
    _BV,
    PlatformReadError,
    _video_params,
)


class AccountFeeds:
    @staticmethod
    def _parse_feed_duration(value) -> int:
        if type(value) is int and value >= 0:
            return value
        if isinstance(value, str):
            text = value.strip()
            if text.isdigit():
                return int(text)
            parts = text.split(":")
            if 2 <= len(parts) <= 3 and all(p.isdigit() for p in parts):
                total = 0
                for p in parts:
                    total = total * 60 + int(p)
                return total
        return 0

    async def unread_counts(self) -> dict:
        account = await self.self_uid()
        data = await self._get("/x/msgfeed/unread", {})
        if not isinstance(data, dict):
            raise PlatformReadError("invalid", "未读消息计数响应无效")
        return {
            "account_id": account,
            "reply": _integer(data.get("reply") or 0, minimum=0),
            "at": _integer(data.get("at") or 0, minimum=0),
            "like": _integer(data.get("like") or 0, minimum=0),
            "sys_msg": _integer(data.get("sys_msg") or 0, minimum=0),
            "up": _integer(data.get("up") or 0, minimum=0),
        }

    async def follow_feed(self, offset: str = "", type_filter: str = "all", limit: int = 20) -> dict:
        if type_filter not in {"all", "video", "article"}:
            raise ValueError("关注动态筛选仅支持 all、video 或 article")
        _integer(limit, minimum=1, maximum=50)
        account = await self.self_uid()
        params = {"type": type_filter, "timezone_offset": -480}
        if offset:
            params["offset"] = _text(str(offset), 200)
        signed = await self.wbi_params(params)
        data = await self._get("/x/polymer/web-dynamic/v1/feed/all", signed)
        raw_items = data.get("items") or []
        if not isinstance(raw_items, list) or len(raw_items) > 100:
            raise PlatformReadError("invalid", "关注动态列表结构无效")
        items = []
        for row in raw_items[:limit]:
            if not isinstance(row, dict):
                raise PlatformReadError("invalid", "关注动态条目无效")
            modules = row.get("modules") or {}
            author_mod = modules.get("module_author") or {}
            dyn_mod = modules.get("module_dynamic") or {}
            major = dyn_mod.get("major") or {}
            archive = major.get("archive") if isinstance(major, dict) else None
            archive = archive if isinstance(archive, dict) else {}
            desc_mod = dyn_mod.get("desc") or {}
            dyn_id = str(row.get("id_str") or row.get("id") or "")
            raw_bvid = archive.get("bvid")
            bvid = raw_bvid if isinstance(raw_bvid, str) and _BV.fullmatch(raw_bvid) else None
            raw_aid = archive.get("aid")
            try:
                aid = int(_identifier(raw_aid)) if raw_aid else 0
            except ValueError:
                aid = 0
            raw_uid = author_mod.get("mid")
            try:
                author_uid = _identifier(raw_uid) if raw_uid else ""
            except ValueError:
                author_uid = ""
            title = _text(archive.get("title") or (major.get("opus") or {}).get("title") or "", 500)
            summary = _text(desc_mod.get("text") or archive.get("desc") or "", 4000)
            uri = _text(
                archive.get("jump_url")
                or (f"https://www.bilibili.com/video/{bvid}" if bvid else "")
                or (f"https://t.bilibili.com/{dyn_id}" if dyn_id else ""),
                1000,
            )
            if uri.startswith("//"):
                uri = "https:" + uri
            pub_ts = author_mod.get("pub_ts")
            timestamp = _integer(pub_ts, minimum=0) if type(pub_ts) is int and pub_ts >= 0 else 0
            items.append(
                {
                    "dynamic_id": dyn_id,
                    "kind": "video" if bvid else str(row.get("type") or "dynamic"),
                    "author_uid": author_uid,
                    "author_name": _text(author_mod.get("name") or "", 100),
                    "bvid": bvid,
                    "aid": aid,
                    "title": title,
                    "text": summary,
                    "uri": uri,
                    "duration": self._parse_feed_duration(archive.get("duration_text") or archive.get("duration")),
                    "timestamp": timestamp,
                    "category_id": archive.get("type"),
                }
            )
        return {
            "account_id": account,
            "items": items,
            "offset": str(data.get("offset") or ""),
            "has_more": bool(data.get("has_more")),
        }

    async def account_stats(self, account: str | int | None = None) -> dict:
        uid = _identifier(account) if account else await self.self_uid()
        partial = False
        partial_reasons: list[str] = []

        rel_data = await self._get("/x/relation/stat", {"vmid": uid})
        if not isinstance(rel_data, dict):
            raise PlatformReadError("invalid", "账号关系统计结构无效")
        follower = _integer(rel_data.get("follower") or 0, minimum=0)
        following = _integer(rel_data.get("following") or 0, minimum=0)

        archive_views: int | None = None
        total_likes: int | None = None
        article_views: int | None = None
        try:
            upstat = await self._get("/x/space/upstat", {"mid": uid})
            if isinstance(upstat, dict):
                archive_obj = upstat.get("archive") or {}
                article_obj = upstat.get("article") or {}
                if isinstance(archive_obj, dict) and archive_obj.get("view") is not None:
                    archive_views = _integer(archive_obj.get("view"), minimum=0)
                if upstat.get("likes") is not None:
                    total_likes = _integer(upstat.get("likes"), minimum=0)
                if isinstance(article_obj, dict) and article_obj.get("view") is not None:
                    article_views = _integer(article_obj.get("view"), minimum=0)
        except PlatformReadError as error:
            partial = True
            partial_reasons.append(f"upstat:{error.kind}")

        unread: dict = {}
        try:
            unread = await self.unread_counts()
        except PlatformReadError as error:
            partial = True
            partial_reasons.append(f"unread:{error.kind}")

        recent_uploads: list[dict] = []
        try:
            signed = await self.wbi_params({"mid": uid, "pn": 1, "ps": 5, "order": "pubdate"})
            arc_data = await self._get("/x/space/wbi/arc/search", signed)
            vlist = ((arc_data.get("list") or {}).get("vlist")) if isinstance(arc_data, dict) else []
            if isinstance(vlist, list):
                for row in vlist[:5]:
                    if not isinstance(row, dict) or not row.get("bvid"):
                        continue
                    bvid = _video_params(row["bvid"])["bvid"]
                    entry = {
                        "bvid": bvid,
                        "aid": int(_identifier(row["aid"])) if row.get("aid") else 0,
                        "title": _text(row.get("title") or "", 500),
                        "published_at": row.get("created"),
                        "view": int(row.get("play") or 0) if type(row.get("play")) is int else 0,
                        "like": 0,
                        "coin": 0,
                        "favorite": int(row.get("favorites") or 0) if type(row.get("favorites")) is int else 0,
                        "share": 0,
                        "reply": int(row.get("comment") or 0) if type(row.get("comment")) is int else 0,
                    }
                    try:
                        view_data = await self._get("/x/web-interface/view", {"bvid": bvid})
                        stat = view_data.get("stat") if isinstance(view_data, dict) else None
                        if isinstance(stat, dict):
                            for key in ("view", "like", "coin", "favorite", "share", "reply"):
                                if type(stat.get(key)) is int and stat[key] >= 0:
                                    entry[key] = stat[key]
                            if not entry["title"] and view_data.get("title"):
                                entry["title"] = _text(view_data.get("title"), 500)
                    except PlatformReadError:
                        partial = True
                        partial_reasons.append(f"view:{bvid}")
                    recent_uploads.append(entry)
        except PlatformReadError as error:
            partial = True
            partial_reasons.append(f"uploads:{error.kind}")

        return {
            "account_id": uid,
            "follower": follower,
            "following": following,
            "archive_views": archive_views,
            "total_likes": total_likes,
            "article_views": article_views,
            "unread": unread,
            "recent_uploads": recent_uploads,
            "partial": partial,
            "partial_reasons": partial_reasons,
            "captured_at": time.time(),
        }

    @staticmethod
    def _normalize_msgfeed_cursor(cursor) -> dict:
        if not isinstance(cursor, dict) or type(cursor.get("is_end")) not in {bool, int}:
            raise PlatformReadError("invalid", "账号通知分页游标无效，不能越过未保存消息")
        normalized = {"is_end": bool(cursor["is_end"])}
        if cursor.get("id") not in (None, 0, "0"):
            normalized["id"] = _identifier(cursor["id"])
        if cursor.get("time") is not None:
            normalized["time"] = _integer(cursor["time"], minimum=0)
        return normalized

    @staticmethod
    def _like_users(raw_users) -> list[dict]:
        users = []
        for u in raw_users or []:
            if not isinstance(u, dict):
                continue
            raw_uid = u.get("mid") if u.get("mid") is not None else u.get("uid")
            if raw_uid in (None, 0, "0", ""):
                continue
            users.append(
                {
                    "uid": _identifier(raw_uid),
                    "name": _text(u.get("nickname") or u.get("uname") or u.get("name") or "", 100),
                }
            )
        return users

    async def like_detail(self, item_id: str | int, cursor=None) -> dict:
        account = await self.self_uid()
        params: dict = {"card_id": str(item_id)}
        if cursor is not None:
            if not isinstance(cursor, dict):
                raise ValueError("点赞详情游标格式无效")
            if cursor.get("id") is not None:
                params["id"] = _identifier(cursor["id"])
            if cursor.get("time") is not None:
                params["like_time"] = _integer(cursor["time"], minimum=0)
            if cursor.get("page") is not None:
                params["pn"] = _integer(cursor["page"], minimum=1)
        data = await self._get("/x/msgfeed/like_detail", params)
        if not isinstance(data, dict):
            raise PlatformReadError("invalid", "点赞详情响应结构无效")
        raw_users = data.get("items") if isinstance(data.get("items"), list) else (data.get("users") or [])
        users = []
        for row in raw_users:
            if not isinstance(row, dict):
                continue
            user_obj = row.get("user") if isinstance(row.get("user"), dict) else row
            parsed = self._like_users([user_obj])
            if parsed:
                item_user = dict(parsed[0])
                if type(row.get("like_time")) is int:
                    item_user["like_time"] = row["like_time"]
                users.append(item_user)
        raw_cursor = data.get("cursor")
        if isinstance(raw_cursor, dict) and type(raw_cursor.get("is_end")) in {bool, int}:
            next_cursor = self._normalize_msgfeed_cursor(raw_cursor)
        else:
            next_cursor = {"is_end": True}
        return {
            "account_id": account,
            "item_id": str(item_id),
            "users": users,
            "cursor": next_cursor,
            "has_more": not next_cursor["is_end"],
        }

    async def notifications(self, kind, cursor=None):
        if kind not in {"mention", "reply", "like", "system"}:
            raise ValueError("不支持的通知类型")
        account = await self.self_uid()
        if kind == "like":
            params = {}
            if cursor is not None:
                if not isinstance(cursor, dict) or not set(cursor) <= {"id", "time", "is_end"}:
                    raise ValueError("通知游标格式无效")
                if cursor.get("id") is not None:
                    params["id"] = _identifier(cursor["id"])
                if cursor.get("time") is not None:
                    params["like_time"] = _integer(cursor["time"], minimum=0)
            data = await self._get("/x/msgfeed/like", params)
            if not isinstance(data, dict):
                raise PlatformReadError("invalid", "点赞通知响应无效")
            if isinstance(data.get("items"), list):
                raw_rows = data["items"]
                raw_cursor = data.get("cursor")
            else:
                latest = data.get("latest") if isinstance(data.get("latest"), dict) else {}
                total = data.get("total") if isinstance(data.get("total"), dict) else {}
                seen_ids = set()
                raw_rows = []
                for row in list(latest.get("items") or []) + list(total.get("items") or []):
                    row_id = str(row.get("id")) if isinstance(row, dict) else ""
                    if row_id and row_id in seen_ids:
                        continue
                    if row_id:
                        seen_ids.add(row_id)
                    raw_rows.append(row)
                raw_cursor = total.get("cursor") or latest.get("cursor") or {"is_end": True}
            if not isinstance(raw_rows, list) or len(raw_rows) > 200:
                raise PlatformReadError("invalid", "点赞通知列表无效")
            events = []
            for row in raw_rows:
                if not isinstance(row, dict):
                    raise PlatformReadError("invalid", "点赞通知条目格式无效")
                item = row.get("item") or {}
                if not isinstance(item, dict):
                    raise PlatformReadError("invalid", "点赞通知原始对象无效")
                business = item.get("business_id")
                resource = {1: "video", 11: "dynamic", 17: "dynamic"}.get(business)
                if not resource:
                    resource = str(item.get("type") or "unsupported")
                users = self._like_users(row.get("users"))
                events.append(
                    {
                        "event_id": _identifier(row.get("id")),
                        "kind": "like",
                        "account_id": account,
                        "timestamp": _integer(row.get("like_time") or row.get("timestamp") or 0, minimum=0),
                        "counts": _integer(row.get("counts") if row.get("counts") is not None else len(users), minimum=0),
                        "users": users,
                        "business_id": business,
                        "resource_type": resource,
                        "title": _text(item.get("title") or item.get("desc") or "", 500),
                        "uri": _text(item.get("uri") or "", 1000),
                        "item_id": str(item.get("item_id") or row.get("item_id") or row.get("id") or ""),
                        "source_text": _text(
                            item.get("desc") or item.get("source_content") or item.get("title") or "", 10000
                        ),
                    }
                )
            normalized_cursor = (
                self._normalize_msgfeed_cursor(raw_cursor)
                if isinstance(raw_cursor, dict) and type(raw_cursor.get("is_end")) in {bool, int}
                else {"is_end": True}
            )
            return {
                "account_id": account,
                "items": events,
                "cursor": normalized_cursor,
                "has_more": not normalized_cursor["is_end"],
            }

        if kind == "system":
            # Strictly read-only: only fetches notices, never marks read.
            params = {}
            if isinstance(cursor, dict) and cursor.get("id") is not None:
                params["id"] = str(cursor["id"])
            data = await self._read("/x/msg/notify", params)
            if isinstance(data, list):
                raw_rows = data
            elif isinstance(data, dict):
                raw_rows = (
                    data.get("items")
                    if isinstance(data.get("items"), list)
                    else data.get("list")
                    if isinstance(data.get("list"), list)
                    else data.get("notices")
                    if isinstance(data.get("notices"), list)
                    else []
                )
            else:
                raise PlatformReadError("invalid", "系统通知响应格式无效")
            events = []
            for idx, row in enumerate(raw_rows[:100]):
                if not isinstance(row, dict):
                    continue
                raw_id = row.get("id") or row.get("msg_id") or row.get("notice_id")
                title = _text(row.get("title") or "", 500)
                content = _text(row.get("content") or row.get("summary") or row.get("desc") or title, 10000)
                ts = row.get("ctime") or row.get("time_at") or row.get("timestamp") or 0
                events.append(
                    {
                        "event_id": str(raw_id) if raw_id is not None else f"sys:{ts}:{idx}",
                        "kind": "system",
                        "account_id": account,
                        "timestamp": _integer(ts, minimum=0) if type(ts) is int and ts >= 0 else 0,
                        "title": title,
                        "source_text": content,
                        "uri": _text(row.get("jump_uri") or row.get("uri") or row.get("url") or "", 1000),
                        "notify_type": row.get("type") if row.get("type") is not None else row.get("msg_type"),
                        "urgent": bool(row.get("urgent")),
                    }
                )
            next_cursor = {"is_end": True}
            if isinstance(data, dict) and isinstance(data.get("cursor"), dict):
                if type(data["cursor"].get("is_end")) in {bool, int}:
                    next_cursor = self._normalize_msgfeed_cursor(data["cursor"])
            return {
                "account_id": account,
                "items": events,
                "cursor": next_cursor,
                "has_more": not next_cursor["is_end"],
            }

        params = {}
        time_field = "at_time" if kind == "mention" else "reply_time"
        if cursor is not None:
            if not isinstance(cursor, dict) or not set(cursor) <= {"id", "time", "is_end"}:
                raise ValueError("通知游标格式无效")
            if cursor.get("id") is not None:
                params["id"] = _identifier(cursor["id"])
            if cursor.get("time") is not None:
                params[time_field] = _integer(cursor["time"])
        data = await self._get("/x/msgfeed/at" if kind == "mention" else "/x/msgfeed/reply", params)
        raw = data.get("items")
        if not isinstance(raw, list) or len(raw) > 100:
            raise PlatformReadError("invalid", "账号通知列表无效")
        events = []
        for row in raw:
            if not isinstance(row, dict):
                raise PlatformReadError("invalid", "账号通知格式无效")
            item, user = row.get("item"), row.get("user")
            if not isinstance(item, dict) or not isinstance(user, dict):
                raise PlatformReadError("invalid", "账号通知缺少原始对象或用户")
            business = item.get("business_id")
            resource = {1: "video", 11: "dynamic", 12: "article", 17: "dynamic"}.get(business)
            root = item.get("root_id") or item.get("source_id") or item.get("target_id")
            comment = item.get("source_id") or item.get("target_id")
            raw_subject = item.get("subject_id")
            if resource is not None or raw_subject not in (None, 0, "0", ""):
                oid = _identifier(raw_subject)
            else:
                oid = None
            # Unknown resource types remain observable in Messages Center even when non-replyable.
            event = {
                "event_id": _identifier(row.get("id")),
                "kind": kind,
                "account_id": account,
                "sender_uid": _identifier(user.get("mid")),
                "sender_name": _text(user.get("nickname") or user.get("uname") or "", 100),
                "resource_type": resource or "unsupported",
                "business_id": business,
                "title": _text(item.get("title") or "", 500),
                "uri": _text(item.get("uri") or "", 1000),
                "reply_supported": resource in {"video", "dynamic", "article"},
                "oid": oid,
                "root": _identifier(root) if root else None,
                "parent": _identifier(comment) if comment else None,
                "comment_id": _identifier(comment) if comment else None,
                "timestamp": _integer(row.get(time_field)),
                "source_text": _text(item.get("source_content") or "", 10000),
                "target_id": _identifier(item["target_id"]) if item.get("target_id") else None,
                "bvid": None,
            }
            if resource == "article":
                event["type"] = business
            if resource == "dynamic":
                event["type"] = business
                uri = urlsplit(str(item.get("uri") or ""))
                path = uri.path.strip("/").split("/")
                if uri.hostname == "t.bilibili.com" and len(path) == 1 and path[0].isdigit():
                    event["dynamic_id"] = _identifier(path[0])
                elif uri.hostname == "www.bilibili.com" and len(path) == 2 and path[0] in {"opus", "dynamic"} and path[1].isdigit():
                    event["dynamic_id"] = _identifier(path[1])
            events.append(event)
        normalized_cursor = self._normalize_msgfeed_cursor(data.get("cursor"))
        return {
            "account_id": account,
            "items": events,
            "cursor": normalized_cursor,
            "has_more": not normalized_cursor["is_end"],
        }
