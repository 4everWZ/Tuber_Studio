"""Dynamic material projections over durable, scoped operations records."""

import json
import re

from ....core.models import content_hash
from ....infra.platforms.bilibili.urls import comment_href, inline_video_ids, video_link_id
from ....persona.memory.fts_index import iter_verified_episodic_records
from ....persona.memory.recall import MaterialFilter, model_material

__all__ = [
    "MaterialFilter",
    "REFLECTIONS",
    "REFLECTION_INSTRUCTION",
    "default_link_source_ids",
    "dynamic_model_material",
    "ensure_reflections",
    "public_reads",
    "public_source_links",
    "published_reply_resource",
    "recorded_source_links",
    "reflections",
    "source_links",
    "auto_material_review",
]


# A watched item establishes a read, never a count of complete playbacks.
# Diagnose only explicit first-person past counts, outside attributed quotations.
_PLAYBACK_COUNT = re.compile(
    r"我[^我你他她它谁，。；！：？、\n,.!?:;「」『』“”\x22]{0,12}"
    r"(?:看|听|播放|重播)(?:了|过)\s*[零一二两三四五六七八九十百千\d]+\s*(?:遍|次)"
)
_QUOTED = re.compile(r'“[^”]*”|「[^」]*」|『[^』]*』|"[^"]*"')


def auto_material_review(draft, sources):
    """Check the cited material, without restricting standalone thoughts or editing the text."""
    selected = set(draft.get("source_ids") or ())
    content = draft["content"]
    items = [s for s in sources if s.get("id") in selected and not s.get("fictional")]
    if any(s.get("type") in {"watched_video", "video_watch"} or s.get("event_kind") == "watched_video"
           for s in items) and _PLAYBACK_COUNT.search(_QUOTED.sub("。", content)):
        return "已读素材无法核实正文自述的播放次数，保留原稿待审"

    # Different floors on the same work already share a subject. For separate
    # works, check that at least one sentence carries evidence from each.
    resources = {
        item["id"]: published_reply_resource(item) or (item.get("video") or {}).get("bvid") or item["id"]
        for item in items if item.get("type") in {
            "watched_video", "video_watch", "published_reply", "public_comment", "closeout_event",
        }
    }
    anchors = {key: set() for key in resources.values()}
    if len(anchors) < 2:
        return None
    sentences = list(re.finditer(r"[^。！？!?\n]+", content))
    for point in draft.get("points") or ():
        quote = point.get("text")
        if not quote or (start := content.find(quote)) < 0:
            continue
        for sid in point.get("source_ids") or ():
            if sid in resources:
                anchors[resources[sid]].update(
                    i for i, part in enumerate(sentences)
                    if part.start() < start + len(quote) and start < part.end()
                )
    if not set.intersection(*anchors.values()):
        return "多份素材分别有出处，但未标出共同观点所在的正文片段，保留原稿待审"
    return None


def public_reads(store, account, character, bound_ids, query=None):
    query = query or MaterialFilter()
    bound_videos = {value.removeprefix("video:") for value in bound_ids if value.startswith("video:")}
    videos = json.dumps(sorted(bound_videos))
    video_filter, video_args = query.sql("bvid||' '||COALESCE(watch_evidence,material)", "updated_at", "bvid")
    for row in store.all(
        "SELECT bvid,material,watch_evidence,updated_at FROM browsing_video_progress "
        "WHERE account_id=? AND character_id=? AND read_state IN ('complete','viewed') "
        "AND bvid NOT IN (SELECT value FROM json_each(?))" + video_filter + " ORDER BY updated_at DESC LIMIT 8",
        (account, character, videos, *video_args),
    ) + store.all(
        "SELECT bvid,material,watch_evidence,updated_at FROM browsing_video_progress "
        "WHERE account_id=? AND character_id=? AND read_state IN ('complete','viewed') "
        "AND bvid IN (SELECT value FROM json_each(?))",
        (account, character, videos),
    ):
        evidence = json.loads(row["watch_evidence"] or "{}")
        material = evidence.get("material") or json.loads(row["material"])
        metadata, bvid = material.get("metadata", {}), row["bvid"]
        if metadata.get("bvid") != bvid or not re.fullmatch(r"BV[0-9A-Za-z]{10}", bvid):
            continue
        excerpts, segments = [], []
        pages = {str(part["cid"]): part.get("page", index)
                 for index, part in enumerate(metadata.get("parts", []), 1)}
        for part in material.get("parts", []):
            for segment in part.get("segments", []):
                if segment.get("text"):
                    segments.append((part, segment))
        # An exact source is reproduced in its original order for publish checks.
        if query.terms and bvid not in bound_videos:
            segments.sort(key=lambda item: -sum(term in item[1]["text"].casefold() for term in query.terms))
        coordinates = []
        for part, segment in segments[:4]:
            visual = "画面 · " if part.get("visual") else ""
            excerpts.append(f"CID {part['cid']} · {segment['start']}s · {visual}{segment['text'][:240]}")
            if number := pages.get(str(part["cid"])):
                coordinates.append({"part": number, "start": segment["start"],
                                    "href": f"https://www.bilibili.com/video/{bvid}?p={number}&t={int(segment['start'])}"})
        if not excerpts:
            continue
        yield row["updated_at"], {
            "id": f"video:{bvid}", "type": "watched_video", "fictional": False,
            "text": metadata.get("title", "") + " · 已读片段\n" + "\n".join(excerpts),
            "video": {"bvid": bvid, "title": metadata.get("title"), "owner": metadata.get("owner"),
                      "owner_uid": metadata.get("owner_uid")},
            "source_url": f"https://www.bilibili.com/video/{bvid}",
            "coordinates": coordinates, "observed_at": row["updated_at"], "material_version": content_hash(material),
            "participants": [{"uid": str(metadata["owner_uid"]), "name": metadata.get("owner", "")}]
            if metadata.get("owner_uid") else [],
        }
    if not store.one("SELECT 1 FROM sqlite_master WHERE name='browsing_comment_observations'"):
        return
    comment_filter, comment_args = query.sql("t.text||' '||COALESCE(t.author_name,'')", "observed_at", "t.resource", "t.root_id")
    for row in store.all(
        "WITH observations AS (SELECT resource,root_id,comment_id,MAX(observed_at) AS observed_at "
        "FROM browsing_comment_observations WHERE account_id=? AND character_id=? GROUP BY resource,root_id,comment_id), "
        "candidates AS (SELECT t.*,o.observed_at FROM browsing_comment_timeline t "
        "JOIN observations o USING(resource,root_id,comment_id) WHERE t.account_id=? AND t.character_id=? "
        + comment_filter + " ORDER BY o.observed_at DESC LIMIT 16) "
        "SELECT * FROM candidates UNION SELECT t.*,COALESCE(o.observed_at,0) FROM browsing_comment_timeline t "
        "LEFT JOIN observations o USING(resource,root_id,comment_id) WHERE t.account_id=? AND t.character_id=? "
        "AND ('comment:'||t.resource||':'||t.root_id||':'||t.comment_id IN (SELECT value FROM json_each(?)) "
        "OR 'comment:'||t.resource||':'||t.comment_id IN (SELECT value FROM json_each(?)))",
        (account, character, account, character, *comment_args, account, character, json.dumps(bound_ids), json.dumps(bound_ids)),
    ):
        if not row["text"] or not (href := comment_href(row["resource"], row["comment_id"])):
            continue
        yield row["observed_at"], {
            "id": f"comment:{row['resource']}:{row['root_id']}:{row['comment_id']}", "type": "public_comment",
            "fictional": False, "text": row["text"], "source_url": href, "observed_at": row["observed_at"],
            "participants": [{"uid": row["author_uid"], "name": row["author_name"]}],
            "reference": {"resource": row["resource"], "thread_id": row["root_id"], "comment_id": row["comment_id"],
                          "author_name": row["author_name"], "author_uid": row["author_uid"], "created_at": row["created_at"]},
        }


def dynamic_model_material(source, *, comment_texts=()):
    return model_material(source, comment_texts=comment_texts) | {
        key: source[key]
        for key in ("video", "title", "original_author", "original_material_kind", "reply_account_uid", "observation_kind")
        if key in source
    }


_EPISODIC_DYNAMIC_KINDS = {
    "dynamic_post": "published_dynamic",
    "live_spoken_episode": "live_spoken_episode",
    "game_milestone": "game_milestone",
}


def recalled_source_ids(hit):
    origin = hit["origin"]
    if origin == "watched_video":
        return (f"video:{hit['resource']}",)
    if origin == "published_reply":
        return (f"reply:{hit['receipt_id']}",)
    if origin == "public_comment":
        return (f"comment:{hit['resource']}:{hit['root_id']}:{hit['comment_id']}",)
    if origin == "daily_highlight":
        local_id = hit["id"].removeprefix("highlight:")
        return (f"incident:{local_id}", f"experience:{local_id}")
    if origin in _EPISODIC_DYNAMIC_KINDS:
        return (f"episodic:{_EPISODIC_DYNAMIC_KINDS[origin]}:{hit['id']}",)
    return ()


def bound_episodes(store, character_id, account_id, ids, *, verify_dynamic):
    """Resolve explicit historical selections against authoritative public receipts."""
    wanted = {key for key in ids if key.startswith("episodic:")}
    kinds = {key.split(":", 2)[1] for key in wanted} & set(_EPISODIC_DYNAMIC_KINDS.values())
    if not kinds or not account_id:
        return []
    records = iter_verified_episodic_records(
        store, source_kinds=kinds, scope="public", character_id=character_id, account_id=account_id,
    )
    result = []
    for record in records:
        kind = record["source_kind"]
        identifier = f"episodic:{kind}:{record['entry_id']}"
        if identifier not in wanted or record["account_id"] not in {"", account_id}:
            continue
        href = None
        text = record["content"]
        if kind == "published_dynamic":
            if not verify_dynamic(record["source_key"]):
                continue
            href = comment_href(record["resource"])
            text = "这个话题曾在动态中分享过。"
        result.append({
            "id": identifier,
            "type": "public_episode",
            "text": text,
            "fictional": False,
            "source_url": href,
            "observed_at": record["occurred_at"],
            "reference": {
                "resource": record["resource"],
                "author_uid": record["author_uid"],
                "author_name": record["author_name"],
                "created_at": record["occurred_at"],
            },
        })
    return result


def published_reply_resource(source):
    if resource := (source.get("reference") or {}).get("resource"):
        return resource
    if video := re.search(r"/video/(BV[0-9A-Za-z]{10})", source.get("source_url") or ""):
        return video[1]
    return None


def _inline_urls(text):
    return [url.rstrip(".,!;:)]") for url in re.findall(r'https?://[^\s<>"“”‘’「」『』《》【】（），。！？；、]+', text)]


def recorded_source_links(outgoing, caption):
    """The caption is already displayed separately. Keep the stored footer in its original order."""
    return re.findall(r"https?://[^\s]+", outgoing.removeprefix(caption or ""))


def _representative_links(pairs, *, caption=""):
    """One displayed URL per video, preferring the first specific comment."""
    inline = inline_video_ids(caption)
    inline_urls = set(_inline_urls(caption))
    selected = {}
    for source_id, url in pairs:
        video = video_link_id(url)
        if video in inline or (not video and url in inline_urls):
            continue
        key = video or url
        previous = selected.get(key)
        if previous is None or (video and "#reply" in url and "#reply" not in previous[1]):
            selected[key] = (source_id, url)
    return list(selected.values())


def default_link_source_ids(sources, source_ids=None):
    """Keep the two default link slots for distinct resources, not distinct rows."""
    if source_ids is not None:
        by_id = {s["id"]: s for s in sources}
        sources = (by_id[sid] for sid in source_ids if sid in by_id)
    selected = _representative_links((s["id"], url) for s in sources for url in source_links(s))
    return list(dict.fromkeys(sid for sid, _ in selected[:2]))


def public_source_links(urls, *, caption=""):
    return [url for _, url in _representative_links(((None, url) for url in urls), caption=caption)]


def source_links(source):
    if source.get("closeout_id"):
        return [item["source_url"] for item in source["references"]]
    if source.get("type") == "public_incident":
        links = [comment_href(ref.get("bvid"), ref.get("comment_id")) for ref in source.get("public_sources", [])]
        if any(links):
            return [link for link in dict.fromkeys(links) if link]
    if source.get("type") == "published_reply" and (resource := published_reply_resource(source)):
        if link := comment_href(resource, (source.get("original_comment") or {}).get("id")):
            return [link]
    if source.get("type") == "public_observation" or str(source.get("id") or "").startswith("obs:"):
        if source.get("source_url"):
            return [source["source_url"]]
        ref = source.get("reference") or {}
        if link := comment_href(ref.get("resource"), ref.get("comment_id")):
            return [link]
        return []
    return [source["source_url"]] if source.get("source_url") else []


# The private model returns only role-side emotional or creative direction.
# No arbitrary text, sender or incoming content crosses this interface.
REFLECTIONS = {
    "gratitude": "想记录今天心里暖暖的感觉",
    "touched": "今天有一点感动，想给大家留一句温柔的话",
    "amused": "心情很好，想跟大家分享一点快乐",
    "curious": "产生了新的好奇心，想聊聊自己愿意探索的事",
    "inspired": "想记下一点自己的创作灵感",
    "reflective": "想聊聊自己的一点心情或感触",
}

REFLECTION_INSTRUCTION = (
    "这次来信如果让你想在动态聊聊自己的感触，public_reflection 可选 gratitude、touched、amused、"
    "curious、inspired 或 reflective；没有想分享的就留空。这里记录的是自己的心情或创作方向。"
)


def ensure_reflections(store):
    store.db.execute(
        "CREATE TABLE IF NOT EXISTS dynamic_reflections(account_id TEXT NOT NULL,character_id TEXT NOT NULL,"
        "character_version INTEGER NOT NULL,impression_key TEXT NOT NULL,impression TEXT NOT NULL,created_at REAL NOT NULL,"
        "PRIMARY KEY(account_id,character_id,character_version,impression_key))"
    )


def reflections(store, account, character, version, bound_ids):
    rows = store.all(
        "SELECT impression_key,impression,created_at FROM dynamic_reflections "
        "WHERE account_id=? AND character_id=? AND character_version=? "
        "AND (impression_key IN (SELECT value FROM json_each(?)) OR impression_key IN "
        "(SELECT impression_key FROM dynamic_reflections WHERE account_id=? AND character_id=? "
        "AND character_version=? ORDER BY created_at DESC LIMIT 8))",
        (account, character, version, json.dumps(bound_ids), account, character, version),
    )
    for row in rows:
        if row["impression"] in REFLECTIONS:
            yield row["created_at"], {"id": row["impression_key"], "type": "own_reflection", "fictional": False,
                                      "observed_at": row["created_at"],
                                      "text": REFLECTIONS[row["impression"]]}
