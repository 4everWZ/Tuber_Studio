"""Read-only confirmation of an already attempted platform publication.

Only a unique record with the original destination, author and payload returns
a receipt. A missing record in these bounded reads never authorizes resending.
"""

import json
import math
import re
import time

import httpx

from ....core.inbound import InboundKind
from .comment_materials import CDN_PATH
from .images import bfs_image_path
from .messages import dm_history_kind

# Published bilibili-api-python 17.4.2: user.get_dynamics_new / Dynamic.get_info.
# Signing stays in the adapter; these are ordinary client query parameters.
_DYNAMIC_CLIENT = {"x-bili-device-req-json": '{"platform":"web","device":"pc"}'}
_FEED_FEATURES = "itemOpusStyle,listOnlyfans,opusBigCover,onlyfansVote,forwardListHidden,decorationCard,commentsNewVersion,onlyfansAssetsV2,ugcDelete,onlyfansQaCard"
_DETAIL_FEATURES = (
    "itemOpusStyle,opusBigCover,onlyfansVote,endFooterHidden,decorationCard,onlyfansAssetsV2,ugcDelete"
)


def dynamic_detail_params(dynamic_id):
    return {
        **_DYNAMIC_CLIENT,
        "id": dynamic_id,
        "timezone_offset": -480,
        "platform": "web",
        "gaia_source": "main_web",
        "features": _DETAIL_FEATURES,
        "web_location": "333.1368",
        "x-bili-web-req-json": '{"spm_id":"333.1368"}',
    }


def dynamic_summary(module):
    opus = (module.get("major") or {}).get("opus") or {}
    return opus.get("summary") or module.get("desc") or {}


def _id(value, *, zero=False):
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise ValueError("核对记录缺少有效标识")
    value = str(value)
    if zero and value == "0":
        return value
    if not re.fullmatch(r"[1-9][0-9]{0,19}", value):
        raise ValueError("核对记录缺少有效标识")
    return value


def _raw_id(row, key, *, zero=False):
    value = row.get(key + "_str")
    if value in (None, ""):
        value = row.get(key)
    return _id(value, zero=zero)


def _timestamp(value):
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ValueError("核对记录缺少有效时间")
    value = float(value)
    if not math.isfinite(value) or value < 0:
        raise ValueError("核对记录缺少有效时间")
    return value


def _result(status, coverage, *, receipt=None, **details):
    value = {"status": status, "checked_at": time.time(), "coverage": coverage, **details}
    if receipt is not None:
        value["receipt"] = receipt
    return value


def _failure(error, coverage):
    details = {"error_type": type(error).__name__}
    if isinstance(error, ValueError):
        # The HTTP adapter already maps failures to credential-free descriptions.
        details["error"] = str(error)[:300]
    elif isinstance(error, httpx.HTTPStatusError):
        details["http_status"] = error.response.status_code
    return _result("check_failed", coverage, **details)


def _rows(data, key):
    if not isinstance(data, dict) or key not in data:
        raise ValueError("平台核对列表格式无效")
    rows = data[key]
    if rows is not None and not isinstance(rows, list):
        raise ValueError("平台核对列表格式无效")
    return rows or []


def _picture_identity(picture, *, original=False):
    """Compare original BFS assets, independent of CDN mirror and thumbnail presentation."""
    if not isinstance(picture, dict):
        return None
    path = bfs_image_path(picture.get("img_src"))
    width, height = picture.get("img_width"), picture.get("img_height")
    if not path or any(type(n) is not int or not 1 <= n <= 4096 for n in (width, height)):
        return None
    base, at, variant = path.partition("@")
    if at and (original or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,128}", variant)):
        return None
    if not CDN_PATH.fullmatch(base) or "." in base.split("/"):
        return None
    return base, width, height


async def _picture_comment_records(read, params, cutoff, coverage):
    """Cover the submission second, including ties on later pages. Fail closed on drift."""
    coverage.update(scope="newest_until_attempt", records=0, covered=False)
    records, seen = [], set()
    total, previous = None, math.inf
    for page in range(1, 9):
        data = await read("/x/v2/reply", params | {"sort": 0, "pn": page})
        rows = _rows(data, "replies")
        meta = data.get("page") or {}
        count, size = meta.get("count"), meta.get("size", params["ps"])
        coverage.update(page=page, records=len(records) + len(rows))
        if (meta.get("num", page) != page or type(size) is not int or not 0 < size <= params["ps"]
                or len(rows) > size or (page > 1 and total != count)
                or (count is not None and (type(count) is not int or count < len(records) + len(rows)))):
            break
        total = count
        for row in rows:
            identifier, created = _raw_id(row, "rpid"), _timestamp(row.get("ctime"))
            if identifier in seen or created > previous:
                return None
            previous = created
            seen.add(identifier)
        records.extend(rows)
        if previous < cutoff or total == len(records) or (total is None and len(rows) < size):
            coverage["covered"] = True
            return records
        if not rows:
            break
    return None


async def reconcile_comment(read, target, *, author_uid, text, started_at, receipt=None):
    """Use raw root/parent fields, never previews or a caption alone for an uploaded picture."""
    coverage = {"scope": "first_page_only", "page": 1, "page_size": 20}
    try:
        oid = _id(target.get("oid"))
        article = target.get("resource_type") == "article"
        kind = target.get("type", 12 if article else 17 if target.get("resource_type") == "dynamic" else 1)
        if type(kind) is not int or kind not in ((12,) if article else (1, 11, 17)):
            raise ValueError("核对评论类型无效")
        root, parent = (_id(target.get(key), zero=True) for key in ("root", "parent"))
        if (root == "0") != (parent == "0"):
            raise ValueError("核对评论楼层不一致")
        author, cutoff = _id(author_uid), math.floor(_timestamp(started_at))
        if not isinstance(text, str) or not text:
            raise ValueError("核对缺少实际发送正文")
        expected = _id(receipt["rpid"]) if receipt and receipt.get("rpid") is not None else None
        params = {"oid": oid, "type": kind, "pn": 1, "ps": 20}
        picture = None
        if "uploaded_picture" in target:
            picture = _picture_identity(target["uploaded_picture"], original=True)
            end = math.floor(_timestamp(target.get("submitted_until")))
            if not picture or root != "0" or kind != 1 or cutoff > end:
                return _result("unsupported", coverage, reason="invalid_picture_binding")
            records = await _picture_comment_records(read, params, cutoff, coverage)
            if records is None:
                return _result("check_failed", coverage, reason="incomplete_comment_window")
        elif root != "0":
            params["root"] = root
            data = await read("/x/v2/reply/reply", params)
            records = _rows(data, "replies")[:20]
        else:
            params["sort"] = 0
            data = await read("/x/v2/reply", params)
            records = _rows(data, "replies")[:20]
        coverage["records"] = len(records)
        matches, known_seen = {}, False
        expected_uids = {item["uid"] for item in target.get("mentions", [])}
        expected_names = {item["uid"]: item["name"] for item in target.get("mentions", [])} if target.get("verify_mention_names") else {}
        mismatch = None
        for row in records:
            try:
                identifier = _raw_id(row, "rpid")
                if expected and identifier != expected:
                    continue
                known_seen = known_seen or identifier == expected
                if (
                    _raw_id(row, "root", zero=True) != root
                    or _raw_id(row, "parent", zero=True) != parent
                    or _id(row["member"]["mid"]) != author
                    or row["content"]["message"] != text
                    or (not expected and _timestamp(row.get("ctime")) < cutoff)
                    or ("oid" in row and _id(row["oid"]) != oid)
                    or ("type" in row and (type(row["type"]) is not int or row["type"] != kind))
                ):
                    continue
                members = row["content"].get("members") or []
                if picture:
                    pictures = row["content"].get("pictures")
                    if (
                        _raw_id(row, "oid") != oid or row["type"] != kind
                        or ("mid" in row and _id(row["mid"]) != author)
                        or not cutoff <= _timestamp(row["ctime"]) <= end
                        or not isinstance(pictures, list) or len(pictures) != 1
                        or _picture_identity(pictures[0]) != picture
                        or not isinstance(members, list) or len(members) != len(expected_uids)
                        or any(expected_names.get(_id(p["mid"])) != p["uname"] for p in members)
                    ):
                        continue
                if expected_uids or target.get("verify_mention_names"):
                    observed = {_id(person.get("mid")) for person in members}
                    mismatched_name = expected_names and any(
                        person.get("uname") and expected_names.get(_id(person.get("mid"))) != person["uname"]
                        for person in members
                    )
                    if observed != expected_uids or mismatched_name:
                        if expected:
                            mismatch = sorted(observed)
                        continue
                matches[identifier] = row.get("invisible") in (True, 1, "1")
            except (ValueError, TypeError, KeyError, AttributeError):
                continue
        if len(matches) > 1:
            return _result("ambiguous", coverage, candidate_count=len(matches))
        if not matches:
            return _result("check_failed" if known_seen else "not_found", coverage,
                           **({"reason": "mentions_mismatch", "observed_mention_uids": mismatch} if mismatch is not None else {}))
        identifier, hidden = next(iter(matches.items()))
        if picture and hidden:
            return _result("check_failed", coverage, reason="comment_not_visible")
        return _result(
            "not_visible" if hidden else "visible",
            coverage,
            receipt={
                "platform": "bilibili",
                "rpid": identifier,
                "oid": oid,
                "type": kind,
                "root": root,
                "parent": parent,
                **({"attachment_verified": True} if picture else {}),
                **({"mention_uids": sorted(expected_uids), "mention_status": "verified"} if expected_uids else {}),
            },
        )
    except (ValueError, TypeError, KeyError, AttributeError, httpx.HTTPError) as error:
        return _failure(error, coverage)


async def reconcile_message(read, target, *, author_uid, text, started_at, receipt=None):
    """Verify the logged-in sender, then inspect the latest 30 messages read-only."""
    coverage = {"scope": "session_latest_only", "limit": 30}
    try:
        author = _id(author_uid)
        receiver = _id(target.get("recipient_uid", target.get("receiver_id")))
        cutoff = math.floor(_timestamp(started_at))
        kind = target.get("message_kind", "text")
        if kind not in ("text", "image"):
            raise ValueError("核对消息类型无效")
        expected = _id(receipt["msg_key"]) if receipt and receipt.get("msg_key") is not None else None
        if kind == "image" and not expected:
            return _result("unsupported", coverage, reason="image_receipt_required")
        if kind == "text" and (not isinstance(text, str) or not text):
            raise ValueError("核对缺少实际发送正文")
        nav = await read("/x/web-interface/nav", {})
        if not isinstance(nav, dict) or nav.get("isLogin") is not True or _id(nav.get("mid")) != author:
            return _result("check_failed", coverage, reason="account_changed")
        data = await read(
            "https://api.vc.bilibili.com/svr_sync/v1/svr_sync/fetch_session_msgs",
            {"talker_id": receiver, "session_type": 1, "size": 30, "begin_seqno": 0},
        )
        records = _rows(data, "messages")[:30]
        coverage["records"] = len(records)
        matches, known_seen = {}, False
        for row in records:
            try:
                identifier = _id(row.get("msg_key"))
                if expected and identifier != expected:
                    continue
                known_seen = known_seen or identifier == expected
                if (
                    _id(row.get("sender_uid")) != author
                    or _id(row.get("receiver_id")) != receiver
                    or type(row.get("receiver_type")) is not int
                    or row["receiver_type"] != 1
                    or type(row.get("msg_type")) is not int
                    or row["msg_type"] != (1 if kind == "text" else 2)
                    or dm_history_kind(row | {"msg_status": 0}, receiver, author) != InboundKind.SELF
                    or (not expected and _timestamp(row.get("timestamp")) < cutoff)
                ):
                    continue
                content = row.get("content")
                content = json.loads(content) if isinstance(content, str) else content
                if not isinstance(content, dict):
                    continue
                if kind == "text" and content.get("content") != text:
                    continue
                if kind == "image" and (not isinstance(content.get("url"), str) or not content["url"]):
                    continue
                matches[identifier] = row.get("msg_status") in (1, "1")
            except (ValueError, TypeError, KeyError, AttributeError):
                continue
        if len(matches) > 1:
            return _result("ambiguous", coverage, candidate_count=len(matches))
        if not matches:
            return _result("check_failed" if known_seen else "not_found", coverage)
        identifier, hidden = next(iter(matches.items()))
        return _result(
            "not_visible" if hidden else "visible",
            coverage,
            receipt={
                "platform": "bilibili",
                "msg_key": identifier,
                "sender_id": author,
                "receiver_id": receiver,
            },
        )
    except (ValueError, TypeError, KeyError, httpx.HTTPError) as error:
        return _failure(error, coverage)


async def reconcile_dynamic(read, target, *, author_uid, text, started_at, receipt=None):
    """Confirm a known ID or uniquely match the original author's recent feed."""
    known = bool(receipt and receipt.get("dynamic_id"))
    coverage = {"scope": "known_dynamic_detail" if known else "own_feed_first_page", "limit": 20}
    image = target.get("message_kind", "text") == "image"
    expected_images = target.get("images") or []
    if image and not expected_images:
        return _result("unsupported", coverage, reason="image_payload_verification_required")
    try:
        author, cutoff = _id(author_uid), math.floor(_timestamp(started_at))
        if not isinstance(text, str) or not text:
            raise ValueError("核对缺少实际发送正文")
        expected = _id(receipt["dynamic_id"]) if known else None
        if expected:
            data = await read(
                "/x/polymer/web-dynamic/v1/detail",
                dynamic_detail_params(expected),
            )
            records = [data["item"]]
        else:
            data = await read(
                "/x/polymer/web-dynamic/v1/feed/space",
                {
                    **_DYNAMIC_CLIENT,
                    "host_mid": author,
                    "offset": "",
                    "timezone_offset": -480,
                    "features": _FEED_FEATURES,
                    "x-bili-web-req-json": '{"spm_id":"333.1387"}',
                },
            )
            records = _rows(data, "items")[:20]
        coverage["records"] = len(records)
        from .mentions import dynamic_read_mentions

        matches = {}
        mentions = target.get("mentions", [])
        mismatch = None
        for item in records:
            try:
                identifier = _id(item.get("id_str"))
                modules = item["modules"]
                poster = modules["module_author"]
                dynamic = modules["module_dynamic"]
                summary = dynamic_summary(dynamic)
                if (
                    (expected and identifier != expected)
                    or _id(poster["mid"]) != author
                    or summary["text"] != text
                    or item.get("type") != ("DYNAMIC_TYPE_DRAW" if image else "DYNAMIC_TYPE_WORD")
                    or (not expected and _timestamp(poster.get("pub_ts")) < cutoff)
                ):
                    continue
                if mentions:
                    observed = [(item["start"], item["uid"]) for item in dynamic_read_mentions(summary)]
                    if observed != [(item["start"], item["uid"]) for item in mentions]:
                        if expected:
                            mismatch = [uid for _, uid in observed]
                        continue
                if image:
                    major = dynamic["major"]
                    images = (major.get("draw") or {}).get("items") or (major.get("opus") or {})["pics"]
                    actual = [
                        {"path": bfs_image_path(entry.get("src") or entry["url"]),
                         "width": entry["width"], "height": entry["height"]}
                        for entry in images
                    ]
                    if not all(entry["path"] for entry in actual) or actual != expected_images:
                        continue
                matches[identifier] = item.get("visible") is False
            except (ValueError, TypeError, KeyError, AttributeError):
                continue
        if len(matches) > 1:
            return _result("ambiguous", coverage, candidate_count=len(matches))
        if not matches:
            return _result("check_failed" if expected else "not_found", coverage,
                           **({"reason": "mentions_mismatch", "observed_mention_uids": mismatch} if mismatch is not None else {}))
        identifier, hidden = next(iter(matches.items()))
        return _result(
            "not_visible" if hidden else "visible",
            coverage,
            receipt={
                "platform": "bilibili",
                "code": 0,
                "dynamic_id": identifier,
                "url": f"https://t.bilibili.com/{identifier}",
                **({"mention_uids": sorted({item["uid"] for item in mentions}), "mention_status": "verified"}
                   if mentions else {}),
            },
        )
    except (ValueError, TypeError, KeyError, httpx.HTTPError) as error:
        return _failure(error, coverage)
