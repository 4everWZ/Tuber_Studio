"""Bilibili browsing adapter PublicThreads methods."""

from __future__ import annotations

import math
import time

import httpx

from ....core.errors import platform_rejection
from ....core.text import validate_comment_body
from .browsing_fields import _identifier, _text
from .client import (
    _BV,
    PlatformReadError,
    PublishUncertain,
    comment_submission_error,
)
from .comment_materials import comment_attachments

DYNAMIC_COMMENT_TYPES = {11, 17}


class PublicThreads:
    @staticmethod
    def _target(target, *, top_level=False):
        if not isinstance(target, dict):
            raise ValueError("评论目标必须来自已核验的公开来源")
        resource = target.get("resource_type") or target.get("type")
        resource = {1: "video", 11: "dynamic", 12: "article", 17: "dynamic"}.get(resource, resource)
        if resource not in {"video", "dynamic", "article"} or (top_level and resource == "article"):
            raise PlatformReadError("unsupported", "暂不支持该通知资源的回复")
        kind = target.get("type", {"video": 1, "dynamic": 17, "article": 12}[resource])
        if type(kind) is not int or kind not in {"video": {1}, "dynamic": DYNAMIC_COMMENT_TYPES, "article": {12}}[resource]:
            raise PlatformReadError("invalid", "评论类型与资源不一致")
        oid = _identifier(target.get("oid") or target.get("aid"))
        root, parent = "0", "0"
        if not top_level:
            root = _identifier(target.get("root"))
            parent = _identifier(target.get("parent") or target.get("comment_id"))
        elif target.get("root") not in {None, 0, "0"} or target.get("parent") not in {None, 0, "0"}:
            raise ValueError("顶层留言不能携带回复楼或父评论")
        return {
            "resource_type": resource,
            "type": kind,
            "oid": oid,
            "root": root,
            "parent": parent,
            "bvid": target.get("bvid"),
        }

    def _scoped_comment(self, item, target):
        if ("oid" in item and _identifier(item["oid"]) != target["oid"]
                or "type" in item and (type(item["type"]) is not int or item["type"] != target["type"])):
            raise ValueError("评论所属资源不一致")
        return self._comment(item, thread_id=target["root"])

    async def _thread_items(self, target, *, resume=None, checkpoint=None):
        root_id = target["root"]
        items, head, page = {}, None, 1
        for _ in range(8):
            data = await self._get("/x/v2/reply/reply", {
                "oid": target["oid"], "type": target["type"], "root": root_id, "pn": page, "ps": 20,
            })
            replies = data.get("replies") or []
            root = data.get("root")
            if not isinstance(replies, list):
                raise PlatformReadError("invalid", "原始楼回复结构无效")
            try:
                normalized = ([self._scoped_comment(root, target)] if root else []) + [
                    self._scoped_comment(item, target) for item in replies
                ]
            except (ValueError, TypeError, KeyError, AttributeError):
                raise PlatformReadError("invalid", "原始楼关系无效") from None
            if root and (normalized[0]["comment_id"] != root_id or normalized[0]["parent_comment_id"]):
                raise PlatformReadError("invalid", "返回的根评论与请求楼层不一致")
            metadata = data.get("page") or {}
            count = metadata.get("count")
            size = metadata.get("size") or 20
            has_more = bool(replies) and (page * size < count if type(count) is int and type(size) is int
                                           else len(replies) >= 20)
            if page == 1:
                # A shifted head invalidates old offsets. Keep the current page
                # authoritative even when resuming older pages.
                head = [count, [item["comment_id"] for item in normalized]]
                if has_more and resume and resume.get("head") == head:
                    items = {item["comment_id"]: item for item in resume["items"]}
                    page = resume["next_page"] - 1
            items.update((item["comment_id"], item) for item in normalized)
            if not has_more:
                self._record_comment_read(target["oid"], target["type"], root_id)
                return list(items.values()), {"complete": type(count) is int, "page": page,
                                              "reason": "thread_pages"}
            page += 1
            if checkpoint:
                checkpoint({"head": head, "next_page": page, "items": list(items.values())})
        raise PlatformReadError("thread_pending", "讨论楼分页尚未读完，保存游标后继续核对")

    async def video_thread_page(self, target, *, page=1):
        """Read a single page for the ordinary/priority video comment cursor."""
        scoped = self._target(target)
        if scoped["resource_type"] != "video" or type(page) is not int or page < 1:
            raise ValueError("视频评论楼页码无效")
        root_id = scoped["root"]
        data = await self._get("/x/v2/reply/reply", {
            "oid": scoped["oid"], "type": 1, "root": root_id, "pn": page, "ps": 20,
        })
        replies, root = data.get("replies") or [], data.get("root")
        info = data.get("page") or {}
        if not isinstance(replies, list) or not isinstance(info, dict):
            raise PlatformReadError("invalid", "评论楼分页结构无效")
        try:
            items = ([self._scoped_comment(root, scoped)] if root else []) + [
                self._scoped_comment(reply, scoped) for reply in replies
            ]
        except (ValueError, TypeError, KeyError, AttributeError):
            raise PlatformReadError("invalid", "评论楼关系无效") from None
        count, size = info.get("count"), info.get("size") or 20
        has_more = bool(replies) and (page * size < count if type(count) is int and type(size) is int
                                       else len(replies) >= 20)
        self._record_comment_read(scoped["oid"], 1, root_id)
        return {"items": items, "next_page": page + 1 if has_more else None}

    async def read_public_thread(self, event, *, resume=None, checkpoint=None):
        account = await self.self_uid()
        own_comment = event.get("kind") == "own_comment"
        if event.get("account_id") != account or event.get("kind") not in {"mention", "reply", "own_comment"}:
            raise PlatformReadError("permission", "通知不属于当前账号或来源类型不受支持")
        target = self._target(event)
        dynamic = None
        if target["resource_type"] == "dynamic":
            dynamic_id = _identifier(event.get("dynamic_id") or target["oid"])
            dynamic = await self._dynamic_detail(dynamic_id)
            if dynamic.get("type") not in {"DYNAMIC_TYPE_WORD", "DYNAMIC_TYPE_DRAW"}:
                raise PlatformReadError("unsupported", "仅支持文字和图文动态评论")
            basic = dynamic.get("basic") or {}
            kind = basic.get("comment_type")
            oid = basic.get("comment_id_str")
            if (target["type"] == 11 or str(kind) == "11") and (kind is None or not oid):
                raise PlatformReadError("invalid", "动态详情缺少图文评论区和类型")
            if str(oid or dynamic_id) != target["oid"]:
                raise PlatformReadError("invalid", "动态评论区与来源不一致")
            if kind is not None:
                if str(kind) not in {"11", "17"} or ("type" in event and int(kind) != target["type"]):
                    raise PlatformReadError("invalid", "动态评论类型与来源不一致")
                target["type"] = int(kind)
            target["dynamic_id"] = dynamic_id
            account_dynamic = self._dynamic_comment_target(dynamic)
            if not account_dynamic or account_dynamic["author_uid"] != account:
                account_dynamic = None
            if own_comment and not account_dynamic:
                raise PlatformReadError("permission", "未核验当前账号的动态评论区")
        items, coverage = await self._thread_items(target, resume=resume, checkpoint=checkpoint)
        if not items:
            raise PlatformReadError("not_found", "原始楼不可读或已删除")
        source = next((row for row in items if row["comment_id"] == event["comment_id"]), None)
        if source is None or source["platform_user_id"] != event["sender_uid"]:
            raise PlatformReadError("not_found", "当前页未核验到通知原文与作者，不猜测回复对象")
        if source["thread_id"] != target["root"] or source["comment_id"] != target["parent"]:
            raise PlatformReadError("invalid", "通知与原始楼不一致")
        if event.get("source_text") and source["content"] != event["source_text"]:
            raise PlatformReadError("invalid", "通知原文已变化，需要重新核验")
        if source["platform_user_id"] == account:
            raise PlatformReadError("permission", "不处理当前账号自己的评论")
        if event["kind"] == "mention" and not any(item["uid"] == account for item in source["mentions"]):
            raise PlatformReadError("permission", "原评论未核实对当前账号的真实提及")
        if event["kind"] == "reply":
            original_id = source["parent_comment_id"]
            original = next((row for row in items if row["comment_id"] == original_id), None)
            if original_id:
                if (not source["parent_verified"] or not original or original["platform_user_id"] != account
                        or event.get("target_id") not in (None, original_id)):
                    raise PlatformReadError("permission", "收到回复未关联当前账号的真实评论")
            elif not (
                dynamic and source["comment_id"] == target["root"]
                and source.get("parent_verified")
                and event.get("target_id") in (None, target["oid"], target["dynamic_id"])
                and account_dynamic
            ):
                raise PlatformReadError("permission", "未核验当前账号的动态一级评论或父评")
        public_text = ""
        article = None
        pictures = []
        if target["resource_type"] == "article":
            if own_comment:
                raise PlatformReadError("unsupported", "未核验当前账号的专栏评论区")
            article = await self.read_comment_article(target["oid"])
            public_text = article["text"]
            resource_author_uid = article.get("author_uid")
        elif target["resource_type"] == "video":
            info = await self._video("av" + target["oid"])
            resource_author_uid = (info.get("owner") or {}).get("mid")
            if str(info["aid"]) != target["oid"]:
                raise PlatformReadError("invalid", "通知视频对象不一致")
            if own_comment:
                if str(resource_author_uid) != account:
                    raise PlatformReadError("permission", "该视频不属于当前账号")
                public_text = _text(info.get("title") or "", 1000)
            target["bvid"] = info["bvid"]
        else:
            modules = dynamic.get("modules") or {}
            resource_author_uid = (modules.get("module_author") or {}).get("mid")
            from .reconciliation import dynamic_summary

            module = modules.get("module_dynamic") or {}
            public_text = _text(dynamic_summary(module).get("text") or "")
            major = module.get("major") or {}
            images = (major.get("draw") or {}).get("items") or (major.get("opus") or {}).get("pics") or []
            if isinstance(images, list):
                pictures = comment_attachments({"pictures": [
                    {"img_src": entry.get("src") or entry.get("url")} for entry in images[:20] if isinstance(entry, dict)
                ]})
        return {
            "account_id": account,
            "resource_type": target["resource_type"],
            "resource_author_uid": resource_author_uid,
            "target": target,
            "source": {
                "comment_id": source["comment_id"],
                "author_uid": source["platform_user_id"],
                "text": source["content"],
                "display_name": source["display_name"],
            },
            "items": items,
            "public_text": public_text,
            **({"_work_images": pictures} if pictures else {}),
            **({"article_coverage": article["coverage"]} if article else {}),
            **({"dynamic_source": self._dynamic_reaction_source(dynamic)} if dynamic else {}),
            "coverage": coverage,
        }

    async def read_video_reply(self, target):
        """Read the actual video thread for replies selected during discovery."""
        thread = await self.read_video_thread(target)
        return {key: thread["source"][key] for key in ("author_uid", "text")}

    async def read_video_thread(self, target, *, resume=None, checkpoint=None):
        """Refresh one discussion without moving the video's browsing cursor."""
        if not target.get("oid"):
            video = await self._video(target["bvid"])
            if video["bvid"] != target["bvid"]:
                raise PlatformReadError("invalid", "原始视频与评论来源不一致")
            target = target | {"oid": video["aid"]}
        scoped = self._target(target | {"resource_type": "video"})
        items, coverage = await self._thread_items(scoped, resume=resume, checkpoint=checkpoint)
        parent = scoped["parent"]
        source = next((row for row in items if row["comment_id"] == parent), None)
        if source is None:
            raise PlatformReadError("not_found", "当前楼未找到原评论")
        return {
            "target": dict(target),
            "source": {
                "comment_id": source["comment_id"],
                "author_uid": source["platform_user_id"],
                "author_name": source["display_name"],
                "text": source["content"],
            },
            "items": items,
            "coverage": coverage,
        }

    async def _publish_target(self, target, text, before_send, *, image=None, prepare_authorized=None, on_uploaded=None):
        from .mentions import comment_mention_form

        if not self._sessdata or not self._csrf:
            raise ValueError("发布需要当前账号SESSDATA及CSRF")
        text = validate_comment_body(text)
        mention_form = comment_mention_form(text, target.get("mentions", []))

        # Keep image-attachment comments on HTTP API until browser image upload is implemented.
        if self.resolve_comment_transport(has_image=image is not None) == "browser_ui":
            browser_target = dict(target)
            if browser_target["resource_type"] == "video" and not browser_target.get("bvid"):
                cached = self._recent_video_info(oid=browser_target["oid"])
                if cached and cached.get("bvid"):
                    browser_target["bvid"] = cached["bvid"]
                else:
                    info = await self._video("av" + browser_target["oid"])
                    browser_target["bvid"] = info["bvid"]
            if (
                browser_target["resource_type"] != "dynamic"
                or browser_target.get("dynamic_id")
                or browser_target.get("type") == 17
            ):
                publisher = self._get_browser_comment_publisher()
                return await publisher.publish_comment(
                    browser_target,
                    text,
                    before_send=before_send,
                    mentions=browser_target.get("mentions", ()),
                )

        comment_client = await self._get_comment_http_client()
        await self.ensure_session_cookies(target_client=comment_client if comment_client is not self.client else None)
        params = await self.wbi_params()
        from .images import comment_pictures

        pictures = await comment_pictures(self, image, prepare_authorized, on_uploaded)
        await self._prepare_comment_engagement(
            oid=target["oid"],
            comment_type=target["type"],
            root=target["root"],
            bvid=target.get("bvid"),
            cid=target.get("cid"),
        )
        if before_send is not None:
            before_send()
        bvid_raw = str(target.get("bvid") or "").strip()
        referer = f"https://www.bilibili.com/video/{bvid_raw}/" if _BV.fullmatch(bvid_raw) else "https://www.bilibili.com/"
        try:
            response = await comment_client.post(
                "/x/v2/reply/add",
                params=params,
                headers={"Origin": "https://www.bilibili.com", "Referer": referer},
                data={
                    "oid": target["oid"],
                    "type": target["type"],
                    "root": target["root"],
                    "parent": target["parent"],
                    "message": text,
                    **mention_form,
                    **pictures,
                    "plat": 1,
                    "csrf": self._csrf,
                    "csrf_token": self._csrf,
                },
            )
            response.raise_for_status()
            payload = response.json()
        except (httpx.HTTPError, ValueError) as error:
            raise comment_submission_error(error) from None
        if not isinstance(payload, dict) or type(payload.get("code")) is not int:
            raise PublishUncertain("B 站返回的评论回执格式无效")
        if payload["code"] != 0:
            raise platform_rejection(
                payload,
                fallback="平台明确拒绝了本次评论",
                secret_values=(self._sessdata, self._csrf),
            )
        try:
            data = payload["data"]
            rpid = _identifier(data.get("rpid_str") or data.get("rpid"))
        except (KeyError, TypeError, AttributeError, ValueError):
            raise PublishUncertain("B 站回执缺少评论 ID") from None
        diagnostics = {}
        if type(data.get("success_action")) is int:
            diagnostics["success_action"] = data["success_action"]
        if type(data.get("need_captcha")) is bool:
            diagnostics["need_captcha"] = data["need_captcha"]
        reply_obj = data.get("reply")
        if isinstance(reply_obj, dict) and "invisible" in reply_obj:
            diagnostics["reply_invisible"] = reply_obj.get("invisible") in (True, 1, "1")
        toast = data.get("success_toast")
        if isinstance(toast, str) and toast.strip():
            clean_toast = toast.strip()[:200]
            if not any(secret and secret in clean_toast for secret in (self._sessdata, self._csrf)):
                diagnostics["success_toast"] = clean_toast
        return {
            "platform": "bilibili",
            "code": 0,
            "rpid": rpid,
            **{key: target[key] for key in ("oid", "type", "root", "parent")},
            **diagnostics,
        }

    async def publish_top_level(self, target, text, before_send=None, **images):
        cid = target.get("cid") if isinstance(target, dict) else None
        dynamic_id = target.get("dynamic_id") if isinstance(target, dict) else None
        target = self._target(target, top_level=True) | {"mentions": target.get("mentions", [])}
        if cid:
            target["cid"] = cid
        if dynamic_id:
            target["dynamic_id"] = dynamic_id
        if images.get("image") is not None and target["type"] != 1:
            raise ValueError("仅视频一级评论提供配图能力")
        return await self._publish_target(target, text, before_send, **images)

    async def publish_resource_reply(self, target, text, before_send=None):
        cid = target.get("cid") if isinstance(target, dict) else None
        dynamic_id = target.get("dynamic_id") if isinstance(target, dict) else None
        target = self._target(target) | {"mentions": target.get("mentions", [])}
        if cid:
            target["cid"] = cid
        if dynamic_id:
            target["dynamic_id"] = dynamic_id
        return await self._publish_target(target, text, before_send)

    async def like_comment(self, target, *, before_send=None):
        target = self._target(target)
        if not self._sessdata or not self._csrf:
            raise ValueError("评论点赞需要当前账号SESSDATA及CSRF")
        params = await self.wbi_params()
        if before_send is not None:
            before_send()
        try:
            response = await self.client.post("/x/v2/reply/action", params=params, data={
                "oid": target["oid"], "type": target["type"], "rpid": target["parent"],
                "action": 1, "csrf": self._csrf, "csrf_token": self._csrf,
            })
            response.raise_for_status()
            payload = response.json()
        except (httpx.HTTPError, ValueError):
            raise PublishUncertain("评论点赞结果待核对") from None
        if not isinstance(payload, dict) or type(payload.get("code")) is not int:
            raise PublishUncertain("B 站返回的点赞回执格式无效")
        if payload["code"] != 0:
            raise platform_rejection(
                payload,
                fallback="平台明确拒绝了本次评论点赞",
                secret_values=(self._sessdata, self._csrf),
            )
        return {"platform": "bilibili", "code": 0, "action": "comment_like", "oid": target["oid"],
                "type": target["type"], "rpid": target["parent"]}

    async def like_video(self, target, *, like: bool = True, before_send=None):
        video_id = target["bvid"] if isinstance(target, dict) else str(target)
        return await super().like_video(video_id, like=like, before_send=before_send)

    async def favorite_video(self, target, *, folder_id=None, before_send=None):
        video_id = target["bvid"] if isinstance(target, dict) else str(target)
        return await super().favorite_video(video_id, folder_id=folder_id, before_send=before_send)

    async def video_coin_status(self, target):
        video_id = target["bvid"] if isinstance(target, dict) else str(target)
        return await super().video_coin_status(video_id)

    async def coin_video(self, target, *, multiply=1, select_like=0, before_send=None):
        video_id = target["bvid"] if isinstance(target, dict) else str(target)
        return await super().coin_video(
            video_id, multiply=multiply, select_like=select_like, before_send=before_send
        )

    async def follow_user(self, uid, *, before_send=None):
        return await super().follow_user(uid, before_send=before_send)

    async def _anonymous_wbi_params(self, params: dict) -> dict:
        try:
            return await self.wbi_params(params, anonymous=True)
        except PlatformReadError as error:
            if error.kind in {"restricted", "network", "permission"}:
                raise
            return dict(params)
        except ValueError:
            return dict(params)

    @staticmethod
    def _find_reply_row(rows, rpid):
        if not isinstance(rows, list):
            raise PlatformReadError("invalid", "可见性响应无效")
        ctimes = []
        matched = None
        for row in rows:
            if not isinstance(row, dict):
                raise PlatformReadError("invalid", "可见性响应无效")
            ctime = row.get("ctime")
            if type(ctime) is int and ctime > 0:
                ctimes.append(ctime)
            if str(row.get("rpid_str") or row.get("rpid")) == rpid:
                matched = row
        oldest_ctime = min(ctimes) if ctimes else None
        if matched is None:
            return False, False, None, oldest_ctime
        hidden = matched.get("invisible") in (True, 1, "1")
        matched_ctime = matched.get("ctime") if type(matched.get("ctime")) is int else None
        return True, hidden, matched_ctime, oldest_ctime

    async def _seek_publication(self, target, rpid, *, anonymous: bool):
        base = {
            "oid": target["oid"], "type": target["type"], "mode": 3, "plat": 1,
            "pagination_str": '{"offset":""}', "seek_rpid": rpid, "web_location": "1315875",
        }
        sign = self._anonymous_wbi_params if anonymous else self.wbi_params
        data = await self._get("/x/v2/reply/wbi/main", await sign(base), anonymous=anonymous)
        roots = data.get("replies") or []
        rows = list(roots) + (data.get("top_replies") or [])
        for row in rows:
            rows.extend(row.get("replies") or [])
        matches = [row for row in rows if all(
            str(row.get(key + "_str") or row.get(key, target[key])) == target[key]
            for key in ("root", "parent")
        )]
        found, invisible, ctime, oldest_ctime = self._find_reply_row(matches, rpid)
        cursor = data.get("cursor") if isinstance(data.get("cursor"), dict) else {}
        return {
            "found": found, "invisible": invisible, "ctime": ctime,
            "covered": target["root"] == "0" and cursor.get("is_end") is True and cursor.get("all_count") == len(roots),
            "records": len(roots), "oldest_ctime": oldest_ctime, "checked_page": 1,
            "seek_attempted": True, "seek_found": found,
        }

    async def _inspect_publication_view(self, normalized, rpid, *, anonymous: bool):
        is_reply = normalized["root"] != "0"
        if not is_reply and normalized["resource_type"] == "dynamic":
            return await self._seek_publication(normalized, rpid, anonymous=anonymous)
        if not is_reply:
            base = {"oid": normalized["oid"], "type": normalized["type"], "pn": 1, "ps": 20, "sort": 0}
            params = await self._anonymous_wbi_params(base) if anonymous else base
            data = await self._get("/x/v2/reply", params, anonymous=anonymous)
            rows = data.get("replies") or []
            found, invisible, ctime, oldest_ctime = self._find_reply_row(rows, rpid)
            page_info = data.get("page") if isinstance(data.get("page"), dict) else {}
            count = page_info.get("count") if type(page_info.get("count")) is int else None
            return {
                "found": found,
                "invisible": invisible,
                "ctime": ctime,
                "covered": len(rows) < 20,
                "records": len(rows),
                "oldest_ctime": oldest_ctime,
                "page_count": count,
                "checked_page": 1,
            }
        base = {
            "oid": normalized["oid"],
            "type": normalized["type"],
            "root": normalized["root"],
            "pn": 1,
            "ps": 20,
        }
        params = await self._anonymous_wbi_params(base) if anonymous else base
        data = await self._get("/x/v2/reply/reply", params, anonymous=anonymous)
        page_replies = data.get("replies") or []
        roots = [data["root"]] if data.get("root") else []
        rows = roots + page_replies
        found, invisible, ctime, oldest_ctime = self._find_reply_row(rows, rpid)
        page_info = data.get("page") if isinstance(data.get("page"), dict) else {}
        count = page_info.get("count") if type(page_info.get("count")) is int else None
        size = page_info.get("size") if type(page_info.get("size")) is int and page_info.get("size") > 0 else 20
        checked_page = 1
        records = len(page_replies)
        covered = records < size or (count is not None and count <= size)
        if not found and count is not None and count > size:
            last_page = math.ceil(count / size)
            if last_page > 1:
                tail_base = {**base, "pn": last_page, "ps": size}
                tail_params = await self._anonymous_wbi_params(tail_base) if anonymous else tail_base
                tail_data = await self._get("/x/v2/reply/reply", tail_params, anonymous=anonymous)
                tail_replies = tail_data.get("replies") or []
                if tail_data.get("root"):
                    roots.append(tail_data["root"])
                    rows.append(tail_data["root"])
                rows.extend(tail_replies)
                found, invisible, ctime, tail_oldest = self._find_reply_row(tail_replies, rpid)
                oldest_ctime = tail_oldest if tail_oldest is not None else oldest_ctime
                checked_page = last_page
                records = len(tail_replies)
                covered = last_page == 2 and page_info.get("count") == (
                    tail_data.get("page") or {}
                ).get("count")
        root_found, root_hidden, _, _ = self._find_reply_row(roots, normalized["root"])
        parent_found, parent_hidden, _, _ = self._find_reply_row(rows, normalized["parent"])
        return {
            "found": found,
            "invisible": invisible,
            "ctime": ctime,
            "covered": covered,
            "records": records,
            "oldest_ctime": oldest_ctime,
            "page_count": count,
            "checked_page": checked_page,
            "root_visible": root_found and not root_hidden,
            "parent_visible": parent_found and not parent_hidden,
        }

    async def _read_publication_view(self, target, rpid, *, anonymous: bool):
        listed = await self._inspect_publication_view(target, rpid, anonymous=anonymous)
        if listed["found"] or listed.get("seek_attempted"):
            return listed
        exact = await self._seek_publication(target, rpid, anonymous=anonymous)
        if exact["found"]:
            return listed | {key: exact[key] for key in ("found", "invisible", "ctime", "seek_attempted", "seek_found")}
        return listed | {"covered": listed["covered"] or exact["covered"], "seek_attempted": True, "seek_found": False}

    async def verify_publication(self, target, receipt):
        checked_at = time.time()
        try:
            rpid = _identifier(receipt.get("rpid"))
            root = target.get("root")
            normalized = self._target(target, top_level=root in (None, 0, "0"))
        except (ValueError, TypeError, AttributeError):
            return {
                "status": "check_failed",
                "checked_at": checked_at,
                "reason": "平台可见性核验参数无效",
                "error": "平台可见性核验参数无效",
            }
        is_reply = normalized["root"] != "0"
        auth_view = None
        try:
            auth_view = await self._read_publication_view(normalized, rpid, anonymous=False)
            anon_view = await self._read_publication_view(normalized, rpid, anonymous=True)
        except PlatformReadError as error:
            return {
                "status": "check_failed",
                "checked_at": time.time(),
                "error_code": error.code if error.code is not None else error.http_status,
                "error_kind": error.kind,
                "reason": str(error),
                "error": str(error),
                "auth_visible": (
                    (auth_view["found"] and not auth_view["invisible"]) if auth_view is not None else None
                ),
                "anon_visible": None,
            }
        except (ValueError, TypeError, AttributeError):
            return {
                "status": "check_failed",
                "checked_at": time.time(),
                "reason": "平台可见性核验失败",
                "error": "平台可见性核验失败",
            }

        published_at = receipt.get("published_at")
        if not isinstance(published_at, (int, float)) or not math.isfinite(published_at):
            published_at = None
        ref_time = auth_view["ctime"] or published_at
        auth_covered = auth_view["covered"]
        anon_covered = anon_view["covered"]
        dynamic_top_level = not is_reply and normalized["resource_type"] == "dynamic"
        if not is_reply and not dynamic_top_level:
            if not auth_covered and published_at is not None and auth_view["oldest_ctime"] is not None:
                auth_covered = auth_view["oldest_ctime"] <= float(published_at) + 2
            if not anon_covered and ref_time is not None and anon_view["oldest_ctime"] is not None:
                anon_covered = anon_view["oldest_ctime"] <= float(ref_time) + 2

        auth_visible = auth_view["found"] and not auth_view["invisible"]
        anon_visible = anon_view["found"] and not anon_view["invisible"]
        anon_target_public = not is_reply or (anon_view["root_visible"] and anon_view["parent_visible"])
        anon_unverified = (
            auth_visible
            and not anon_view["found"]
            and anon_view["records"] == 0
            and auth_view["records"] >= 2
            and (not is_reply or not anon_view["root_visible"])
        )
        if anon_unverified:
            anon_covered = False
        if anon_visible:
            status = "public_visible"
        elif auth_view["found"] and auth_view["invisible"]:
            status = "shadow_deleted"
        elif anon_unverified:
            status = "check_failed"
        elif auth_visible and ((anon_view["found"] and anon_view["invisible"]) or (anon_covered and anon_target_public)):
            status = "self_only"
        else:
            status = "not_found"

        hints = {
            key: receipt[key]
            for key in ("success_action", "need_captcha", "reply_invisible", "success_toast")
            if key in receipt
        }
        return {
            "status": status,
            "checked_at": time.time(),
            "auth_visible": auth_visible,
            "anon_visible": None if anon_unverified else anon_visible,
            "auth_found": auth_view["found"],
            "anon_found": anon_view["found"],
            "auth_invisible": auth_view["invisible"],
            "anon_invisible": anon_view["invisible"],
            "coverage": {
                "scope": "thread_tail" if is_reply else "dynamic_seek" if dynamic_top_level else "first_page_newest",
                "auth_covered": auth_covered,
                "anon_covered": anon_covered,
                "auth_page": auth_view["checked_page"],
                "anon_page": anon_view["checked_page"],
                "auth_records": auth_view["records"],
                "anon_records": anon_view["records"],
                "anon_oldest_ctime": anon_view["oldest_ctime"],
                "auth_seek_found": auth_view.get("seek_found"),
                "anon_seek_found": anon_view.get("seek_found"),
                **({"anon_root_visible": anon_view["root_visible"],
                    "anon_parent_visible": anon_view["parent_visible"]} if is_reply else {}),
            },
            **({"receipt_hints": hints} if hints else {}),
            **(
                {"reason": f"匿名读回返回 0 条记录（登录态可见 {auth_view['records']} 条），无法确认公开可见性"}
                if anon_unverified
                else {"reason": "匿名读回未核实原评论楼和父评论均可见"}
                if status == "not_found" and anon_covered and not anon_target_public
                else {}
            ),
        }
