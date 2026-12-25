"""Barrage ingestion, interactive filters, polls and text reply generation."""

import asyncio
import json
import time
from datetime import UTC, datetime
from uuid import uuid4

from ...core.identity import resolve_actor_identity
from ...core.live_plugins import LIVE_SOURCE_PROOF_KEY
from ...core.models import LiveReply, LiveSkipDecision, Reply
from ...persona.memory.live_receipts import PRIVATE_LIVE_VOICE_PLATFORM
from ..activity_filter import ActivitySummary, LiveActivityFilter
from ..replay.events import observe
from .poll_director import POLL_CUE_PLATFORM
from .presence import is_entry_activity_event
from .state import HANDOFF_PLATFORM, LIVE_OUTCOMES


def _supports_lookup_json(provider) -> bool:
    """Return True for structured JSON providers without breaking minimal generate/generate_live stubs."""
    if callable(getattr(provider, "generate_live_json", None)):
        return True
    if not callable(getattr(provider, "generate_json", None)):
        return False
    if getattr(provider, "supports_operation_web_fetch", False):
        return True
    if "generate_json" in getattr(provider, "__dict__", {}):
        return True
    has_plain = callable(getattr(provider, "generate", None)) or callable(
        getattr(provider, "generate_live", None)
    )
    return not has_plain


class LiveSessionBarrageMixin:
    async def submit(self, event, *, online_snapshot=None, verified_account_id=None, internal=False):
        if event.platform == "live_reaction" and not internal:
            raise ValueError("角色音效反应仅由内部直播动作接入")
        if event.platform == HANDOFF_PLATFORM:
            raise ValueError("直播交接须从号主对话发起")
        if event.platform == PRIVATE_LIVE_VOICE_PLATFORM:
            raise ValueError("号主语音桥须通过认证导播通道接入")
        if event.platform == POLL_CUE_PLATFORM:
            raise ValueError("投票实况插话仅由直播调度器生成")
        key = (event.platform, event.room_id, event.event_id)
        while key in self.submissions:
            await asyncio.shield(self.submissions[key])
        if existing := self.store.duplicate_event(event):
            return {"id": existing, "status": "duplicate", "reason": "重复事件，不再入队"}
        finished = asyncio.get_running_loop().create_future()
        self.submissions[key] = finished
        try:
            return await self._submit(
                event, online_snapshot=online_snapshot, verified_account_id=verified_account_id, internal=internal
            )
        finally:
            self.submissions.pop(key, None)
            finished.set_result(None)

    async def _submit(self, event, *, online_snapshot=None, verified_account_id=None, internal=False, handoff_account=None):
        if event.platform == PRIVATE_LIVE_VOICE_PLATFORM:
            raise ValueError("号主语音桥须通过认证导播通道接入")
        session_id = self.session_id
        initial_role = (self.runtime.character["id"], self.runtime.character["version"])
        gift_event_id = None

        def same_scope():
            current = self.runtime.character
            return session_id == self.session_id and (current["id"], current["version"]) == initial_role

        now = datetime.now(UTC)
        age = (now - event.timestamp).total_seconds()
        status, reason = "queued", None
        if event.type == "idle" and not internal:
            raise ValueError("冷场任务只由直播调度器生成")
        if event.type == "farewell" and not internal:
            raise ValueError("下播告别任务只由直播调度器生成")
        if event.platform == POLL_CUE_PLATFORM and not internal:
            raise ValueError("投票实况插话仅由直播调度器生成")
        metadata = dict(event.metadata)
        metadata.pop("_live_account", None)
        metadata.pop("_live_input", None)
        metadata.pop("_handoff_account", None)
        metadata.pop("_actor_tier", None)
        metadata.pop("_is_owner", None)
        if not internal:
            metadata.pop("gift_context", None)
            metadata.pop("plugin_outcomes", None)
            metadata.pop(LIVE_SOURCE_PROOF_KEY, None)
            metadata.pop("farewell_reason", None)
            metadata.pop("_live_entry_welcome", None)
            metadata.pop("_first_viewer_chat", None)
            metadata.pop("reaction_source", None)
            metadata.pop("_trusted_entry", None)
            metadata.pop("_live_poll_cue", None)
            metadata.pop("_duplex_priority", None)
            metadata.pop("_proactive_game_delta", None)
            if event.type != "activity":
                metadata.pop("entry", None)
                metadata.pop("activity_kind", None)
                metadata.pop("trusted", None)
                metadata.pop("verified", None)
        for key in LIVE_OUTCOMES:
            metadata.pop(key, None)
        if event.platform == HANDOFF_PLATFORM and internal:
            metadata["_handoff_account"] = handoff_account
        original_type, original_text = event.type, event.text
        if verified_account_id:
            metadata["_live_account"] = str(verified_account_id)
        if event.platform != HANDOFF_PLATFORM:
            account_id = metadata.get("_live_account", "")
            social_graph = getattr(self, "social_graph", None) or getattr(self.runtime, "social_graph", None)
            social_rel = (
                social_graph.lookup(account_id, event.platform_user_id)
                if social_graph is not None and account_id and event.platform == "bilibili" and event.platform_user_id
                else None
            )
            browsing = getattr(self.runtime, "browsing", None)
            trusted_uids = (
                (browsing.effective().get("trusted_uids") if browsing is not None and hasattr(browsing, "effective") else ())
                or ()
            )
            rel_view = (
                self.runtime.relationships.live_view(
                    self.session_id,
                    self.runtime.character["id"],
                    event.platform,
                    event.platform_user_id,
                    account_id=account_id,
                )
                if self.session_id and event.platform_user_id
                else None
            )
            actor_identity = resolve_actor_identity(
                event.platform,
                event.platform_user_id,
                character=self.runtime.character,
                self_uid=account_id or None,
                social_relation=social_rel,
                relationship_view=rel_view,
                trusted_uids=trusted_uids,
            )
            metadata["_actor_tier"] = actor_identity["tier"]
            metadata["_is_owner"] = bool(actor_identity["is_owner"])
        event = event.model_copy(update={"metadata": metadata})
        if self.state != "stopped" and -30 <= age <= self.settings.data["event_ttl_seconds"]:
            self.expire_poll()
            if event.type == "activity" and event.metadata.get("summary") is not None:
                activity = ActivitySummary.model_validate(event.metadata["summary"]).model_dump()
                item = activity | {"platform": event.platform, "room_id": event.room_id}
                fields = ("platform", "room_id", "id", "phase")
                duplicate = any(all(old[k] == item[k] for k in fields) for old in self.recent_activities)
                if not duplicate:
                    self.recent_activities.append(item)
                return {"id": None, "status": "duplicate" if duplicate else "recorded", "reason": "活动摘要"}
            is_entry, entry_meta = is_entry_activity_event(event)
            if is_entry:
                rec = self.presence.record_entry(
                    event,
                    session_id=self.session_id,
                    verified_account_id=verified_account_id,
                )
                if rec["status"] != "recorded":
                    rejected = {"id": None, "status": rec["status"], "reason": rec["reason"]}
                    if rec.get("unavailable"):
                        rejected["unavailable"] = True
                    return rejected
                if not (entry_meta.get("allow_welcome") is True and self.state == "live" and not self.muted):
                    return {"id": None, "status": "recorded", "reason": rec["reason"], "entry": rec["entry"]}
                if not self.presence.claim_entry_welcome(rec["entry"]):
                    return {"id": None, "status": "recorded", "reason": "本场该身份已提供过入场问候机会", "entry": rec["entry"]}
                welcome_text = str(event.text or f"{event.display_name}进入了直播间").strip()[:200]
                event = event.model_copy(
                    update={
                        "type": "chat",
                        "text": welcome_text,
                        "metadata": {
                            **event.metadata,
                            "_live_entry_welcome": True,
                            "_trusted_entry": rec["entry"],
                        },
                    }
                )
            filtered = (
                None
                if event.platform in {HANDOFF_PLATFORM, "live_interrupt", "game_delta", POLL_CUE_PLATFORM}
                or event.metadata.get("_live_entry_welcome")
                else self.activity_filter.check_event(event)
            )
            if filtered:
                status, reason = filtered
                if reason == "已计票" and self.state == "live" and hasattr(self, "arbiter"):
                    self.arbiter.push_perception({"kind": "poll_update"})
                return {"id": None, "status": status, "reason": reason}
            if event.platform != HANDOFF_PLATFORM and (
                event.metadata.get("_is_owner") or event.metadata.get("_actor_tier") == "bound_owner"
            ):
                self.last_owner_seen_at = time.monotonic()
            if (
                event.type == "chat"
                and event.platform not in {HANDOFF_PLATFORM, "game_delta", POLL_CUE_PLATFORM}
                and not event.metadata.get("_live_entry_welcome")
                and (text := clean_barrage(event.text))
            ):
                observe(self.runtime, "barrage", event, text)
                if self.presence.record_chat(event) and self.presence.claim_first_chat_welcome(event):
                    event = event.model_copy(update={"metadata": event.metadata | {"_first_viewer_chat": True}})
                self.recent_barrage.append({
                    "platform": event.platform,
                    "room_id": event.room_id,
                    "event_id": event.event_id,
                    "uid": event.platform_user_id,
                    "display_name": event.display_name,
                    "text": text[:240],
                    "at": event.timestamp.timestamp(),
                })
            try:
                if (
                    event.type in {"chat", "gift"}
                    and event.platform not in {HANDOFF_PLATFORM, POLL_CUE_PLATFORM, "game_delta"}
                    and not event.metadata.get("_live_entry_welcome")
                ):
                    if event.type == "chat":
                        event, rundown_early = await self._handle_rundown_command(event)
                        if rundown_early is not None:
                            return rundown_early
                        rundown_handled = any(
                            k in event.metadata
                            for k in ("rundown_vote_opened", "rundown_vote_progress", "rundown_chat_extended")
                        )
                        if not rundown_handled:
                            outcomes = await self.plugin_registry.dispatch_event(
                                self, event, gift_resolution=None
                            )
                            if outcomes:
                                recorded_outcome = next(
                                    (o for o in outcomes if o.data.get("recorded_only")), None
                                )
                                if recorded_outcome is not None:
                                    return {
                                        "id": None,
                                        "status": "recorded",
                                        "reason": "辩论已计票",
                                        "vote": recorded_outcome.data,
                                    }
                                meta_update = dict(event.metadata)
                                meta_update["plugin_outcomes"] = [o.model_dump() for o in outcomes]
                                for o in outcomes:
                                    if o.kind in LIVE_OUTCOMES and o.data:
                                        meta_update[o.kind] = dict(o.data)
                                event = event.model_copy(update={"metadata": meta_update})
                            if not any(o.suppress_further_dispatch for o in outcomes):
                                interpreted = await self.online_songs.interpret(event)
                                if interpreted and isinstance(interpreted, tuple):
                                    _, online_snapshot = interpreted
                                elif interpreted and interpreted.get("status") == "needs_confirmation":
                                    if self.state == "winding_down":
                                        return {
                                            "id": None,
                                            "status": "filtered",
                                            "reason": "直播正在收尾下播，不再接收新点歌",
                                        }
                                    db_id, fresh = self.store.add_event(
                                        event, self.session_id, "needs_confirmation", interpreted["reason"]
                                    )
                                    return {**interpreted, "id": db_id} if fresh else {"id": db_id, "status": "duplicate"}
                                elif interpreted:
                                    online_snapshot = interpreted
                                if online_snapshot:
                                    if self.state == "winding_down":
                                        online_snapshot = None
                                        status, reason = "filtered", "直播正在收尾下播，不再接收新点歌"
                                    else:
                                        preserved_meta = {
                                            k: event.metadata[k]
                                            for k in ("_live_account", "_actor_tier", "_is_owner")
                                            if k in event.metadata
                                        }
                                        event = event.model_copy(
                                            update={
                                                "type": "song",
                                                "text": online_snapshot["song"]["title"],
                                                "metadata": preserved_meta,
                                            }
                                        )
                    elif event.type == "gift":
                        if not same_scope():
                            return {"id": None, "status": "filtered", "reason": "处理期间直播场次已切换"}
                        # Claim the canonical input in durable storage before effects. Speech cooldown
                        # must never replay or erase a distinct gift receipt, including after restart.
                        gift_event_id, fresh = self.store.add_event(event, session_id, "processing_gift")
                        if not fresh:
                            return {"id": gift_event_id, "status": "duplicate", "reason": "重复礼物事件"}

                        def effects_allowed():
                            return same_scope() and self.state == "live"

                        gift_resolution = await self.gift_catalog.resolve_and_execute(
                            self, event, registry=self.plugin_registry, request_id=f"gift:{gift_event_id}",
                            verify=effects_allowed,
                        )
                        meta_update = {**event.metadata, "gift_context": gift_resolution.model_dump()}
                        event = event.model_copy(update={"metadata": meta_update})
                        if same_scope() and self.presence.record_gift(
                            event,
                            gift_name=gift_resolution.gift_name,
                            coins=gift_resolution.coins,
                            count=gift_resolution.count,
                        ):
                            self.recent_gifts.append(
                                {"platform": event.platform, "room_id": event.room_id, "event_id": event.event_id,
                                 "display_name": event.display_name, "gift_name": gift_resolution.gift_name,
                                 "coins": gift_resolution.coins, "count": gift_resolution.count,
                                 "meaning": gift_resolution.meaning, "at": event.timestamp.timestamp()}
                            )
                        if effects_allowed() and not gift_resolution.blocked_reason:
                            outcomes = await self.plugin_registry.dispatch_event(self, event, gift_resolution=gift_resolution, verify=effects_allowed)
                            if same_scope() and outcomes:
                                meta_update["plugin_outcomes"] = [o.model_dump() for o in outcomes]
                                for o in outcomes:
                                    if o.kind in LIVE_OUTCOMES and o.data:
                                        meta_update[o.kind] = dict(o.data)
                                event = event.model_copy(update={"metadata": meta_update})
                elif event.type == "song" and "online_id" in event.metadata:
                    online_snapshot = await self.online_songs.selection(event.metadata["online_id"], event)
            except ValueError as error:
                status, reason = "filtered", str(error)
        age = (datetime.now(UTC) - event.timestamp).total_seconds()
        if not same_scope():
            reason = "处理期间直播场次或角色已切换"
            if gift_event_id is not None:
                self.store.execute("UPDATE events SET payload=?,status='filtered',reason=? WHERE id=? AND session_id=?",
                                   (event.model_dump_json(), reason, gift_event_id, session_id))
            return {"id": gift_event_id, "status": "filtered", "reason": reason}
        if self.state == "stopped":
            status, reason = "filtered", "Mock会话未启动"
        elif self.state == "winding_down" and event.type in {"song", "sfx"} and not internal:
            status, reason = "filtered", "直播正在收尾下播，不再接收新点歌或音效"
        elif age > self.settings.data["event_ttl_seconds"] or age < -30:
            status, reason = "expired", "事件过期或时间在未来"
        elif event.type == "song" and status == "queued":
            try:
                if online_snapshot:
                    self.online_songs.require_enabled()
                    if online_snapshot["online"]["epoch"] != self.online_songs.epoch:
                        raise ValueError("在线点歌设置已改变，请重新点歌")
                media = online_snapshot or self.media.request(event, self.runtime.character)
                queued_songs = [self.store.job(j) for j in self.queue if self.store.job(j).get("media")]
                if len(queued_songs) >= self.media.config()["queue_limit"]:
                    raise ValueError("点歌队列已满")
                active = ([self.current_id] if self.current_id else []) + self.queue
                if any(
                    self.store.job(j).get("media")
                    and json.loads(self.store.job(j)["media"])["song"]["id"] == media["song"]["id"]
                    for j in active
                ):
                    raise ValueError("这首歌正在播放或已排队")
            except ValueError as error:
                status, reason = "filtered", str(error)
        elif event.type == "disconnect":
            status, reason = "filtered", "模拟平台断线；需人工恢复"
        elif (
            event.type == "chat"
            and not clean_barrage(event.text)
            and not event.metadata.get("plugin_outcomes")
        ):
            status, reason = "filtered", "空消息或重复字符"
        # Bound both acceptance rate and the tracking map; anonymous viewers are not merged by nickname.
        user_key = (
            (event.platform, event.room_id, event.platform_user_id, "song" if event.type == "song" else "interaction")
            if event.platform_user_id
            else None
        )
        is_bound_owner = bool(event.metadata.get("_is_owner"))
        cooldown = self.media.config()["cooldown_seconds"] if event.type == "song" else (0 if is_bound_owner else 1)
        if (
            user_key
            and status == "queued"
            and cooldown > 0
            and time.monotonic() - self.accept_times.get(user_key, -10000) < cooldown
        ):
            status, reason = "filtered", "同用户短时限流"
        if original_type in {"chat", "gift"} and (event.type, event.text) != (original_type, original_text):
            event = event.model_copy(update={
                "metadata": {**event.metadata, "_live_input": {"type": original_type, "text": original_text}},
            })
        if gift_event_id is not None:
            db_id = gift_event_id
            self.store.execute("UPDATE events SET payload=?,status=?,reason=? WHERE id=? AND session_id=?",
                               (event.model_dump_json(), status, reason, db_id, session_id))
        else:
            db_id, fresh = self.store.add_event(event, self.session_id, status, reason)
            if not fresh:
                return {"id": db_id, "status": "duplicate", "reason": "重复事件，不再入队"}
        if event.type == "disconnect" and self.state != "stopped":
            self.state, self.runtime.error = "degraded", reason
            self.plugin_registry.cancel_scoped_actions()
            self.presence.on_disconnect()
            if hasattr(self, "arbiter"):
                self.arbiter.clear_pending()
            if self.idle_unplayed() or self.poll_cue_unplayed():
                await self.cancel_current("平台断线，取消未播任务")
            self.wake.set()
        if (
            event.type == "gift" and event.metadata.get("_live_account")
            and event.metadata.get("paid_support") is True
            and self.state != "stopped" and -30 <= age <= self.settings.data["event_ttl_seconds"]
        ):
            self.observe_relationship(self.runtime.character, event.model_dump(mode="json"), support=True)
        if status != "queued":
            return {"id": db_id, "status": status, "reason": reason}
        if event.type not in {"idle", "farewell"}:
            self.last_activity = time.monotonic()
        if user_key:
            self.accept_times[user_key] = time.monotonic()
            if len(self.accept_times) > 2000:
                horizon = max(60, self.media.config()["cooldown_seconds"])
                self.accept_times = {
                    k: t for k, t in self.accept_times.items() if time.monotonic() - t < horizon
                }
                while len(self.accept_times) > 2000:
                    self.accept_times.pop(next(iter(self.accept_times)))
        if len(self.queue) >= self.settings.data["queue_limit"]:
            self.store.execute("UPDATE events SET status='dropped',reason='队列已满' WHERE id=?", (db_id,))
            return {"id": db_id, "status": "dropped", "reason": "队列已满"}
        job_id, character = str(uuid4()), self.runtime.character
        self.store.execute(
            "INSERT INTO jobs(id,event_id,session_id,character_id,character_version,status,created_at,"
            "updated_at) VALUES(?,?,?,?,?,'queued',?,?)",
            (job_id, db_id, self.session_id, character["id"], character["version"], time.time(), time.time()),
        )
        if event.type == "song":
            self.store.update_job(job_id, media=media)
        self.queue.append(job_id)
        if original_type == "chat" and event.type == "chat" and event.platform_user_id:
            self.runtime.relationships.observe_live_topic(
                self.session_id, character["id"], event.platform, event.room_id,
                event.platform_user_id, event.event_id, original_text,
                account_id=event.metadata.get("_live_account", ""),
            )
        if hasattr(self, "arbiter"):
            prio = self.arbiter.register_job_priority(job_id, event)
            if event.type == "gift" and prio == 1:
                self.arbiter.push_perception(
                    {
                        "kind": "high_value_gift",
                        "event_id": event.event_id,
                        "speaker": event.display_name,
                        "text": f"{event.display_name} 送出高价值礼物：{event.text}",
                        "metadata": {"gift_context": event.metadata.get("gift_context")},
                    }
                )
        if event.type != "idle" and self.idle_unplayed():
            await self.cancel_current("观众互动优先")
        if online_snapshot:
            self.online_songs.choices.pop(online_snapshot["online"].get("choice_token"), None)
        self.online_songs.sync()
        self.wake.set()
        return {"id": db_id, "job_id": job_id, "status": "queued"}

    def room_context(self, event=None):
        event = event or {}
        room = (event.get("platform"), event.get("room_id"))
        event_id = event.get("event_id")
        cutoff = time.time() - self.settings.data["event_ttl_seconds"]
        result = {
            "弹幕": [
                {key: item[key] for key in ("event_id", "uid", "display_name", "text")}
                for item in self.recent_barrage
                if (item["platform"], item["room_id"]) == room
                and item["event_id"] != event_id and item["at"] >= cutoff
            ][-6:],
            "活动": [
                {k: v for k, v in item.items() if k not in {"platform", "room_id", "started_at", "duration"}}
                for item in self.recent_activities
                if (item["platform"], item["room_id"]) == room
            ][-2:],
        }
        gifts = [
            {
                key: item[key]
                for key in ("display_name", "gift_name", "coins", "count", "meaning")
            }
            for item in self.recent_gifts
            if (not event.get("platform") or (item["platform"], item["room_id"]) == room)
            and item["at"] >= cutoff
        ][-4:]
        if gifts:
            result["礼物"] = gifts
        return result

    def observe_relationship(self, character, event, *, support=False):
        source = "live:" + json.dumps(
            [self.session_id, event["platform"], event["room_id"], event["event_id"]],
            separators=(",", ":"),
        )
        account_id = event["metadata"].get("_live_account", "")
        private_owner = getattr(getattr(self.runtime, "daily_memory", None), "private_owner", None)
        return self.runtime.relationships.observe_live(
            self.session_id, character["id"], event["platform"], event["platform_user_id"],
            event["display_name"], source, event["text"],
            account_id=account_id, support=support,
            private_owner=private_owner,
            memory_enabled=self._memory_enabled(character, account_id),
        )

    async def generate_text_reply(
        self,
        generate,
        messages,
        character,
        event,
        *,
        allow_skip: bool = False,
        allow_plugin_intent: bool = False,
    ):
        options = self.options()
        if options.weather and self.settings.data.get("commercial_mode"):
            options = options.model_copy(update={"weather": None})
        provider_fn = getattr(self.runtime, "foreground_chat_llm", None)
        provider = provider_fn() if callable(provider_fn) else self.runtime.llm
        if _supports_lookup_json(provider):
            session_recall_reader = (
                (lambda query, limit=4: self.recall_session_history(query, limit=limit))
                if self._has_session_history()
                else None
            )
            plugin_actions = (
                [
                    item
                    for item in self.plugin_registry.available_plugin_actions(self)
                    if item.get("supports_live") is True and item.get("requires_confirmation") is False
                ]
                if allow_plugin_intent and self.state == "live"
                else None
            )
            return await self.lookup.generate(
                provider,
                messages,
                event["event_id"],
                options,
                status_reader=lambda section="all": self.room_status_snapshot(section),
                session_recall_reader=session_recall_reader,
                available_plugin_actions=plugin_actions,
                allow_skip=allow_skip,
                allow_plugin_intent=allow_plugin_intent and self.state == "live",
            )
        generate_live = getattr(provider, "generate_live", generate)
        raw = await generate_live(messages, character, event["event_id"], event["text"])
        if isinstance(raw, dict):
            if allow_skip and raw.get("skip") is True:
                return LiveSkipDecision.model_validate(raw)
            if allow_plugin_intent and "plugin_intent" in raw:
                return LiveReply.model_validate(raw)
            return Reply.model_validate(raw)
        return raw

    async def _handle_rundown_command(self, event):
        cmd = (event.text or "").strip()
        plan = self.rundown.plan()
        if cmd in {"#投票选游戏", "#换游戏"} or cmd.startswith("#投票选游戏 ") or cmd.startswith("#换游戏 "):
            if self.state == "winding_down":
                return event, {"id": None, "status": "filtered", "reason": "直播正在收尾下播，不再发起新投票"}
            if not plan.chat_entry.allow_chat_vote_trigger:
                return event, None
            if self.activity_filter.is_poll_active():
                return event, {"id": None, "status": "recorded", "reason": "游戏池投票正在进行中"}
            uid = event.platform_user_id or event.display_name
            self.rundown._vote_trigger_voters.add(uid)
            threshold = plan.chat_entry.vote_trigger_threshold
            if len(self.rundown._vote_trigger_voters) >= threshold:
                self.poll_director.require_no_unfulfilled_commitment()
                vote_res = await self.rundown.open_game_vote(proposer="chat")
                updated = event.model_copy(
                    update={
                        "metadata": {
                            **event.metadata,
                            "rundown_vote_opened": {
                                "spoken_text": f"收到！{event.display_name}发起选游戏投票，弹幕快扣数字或游戏名投票～",
                                "poll": vote_res["poll"],
                            },
                        }
                    }
                )
                return updated, None
            count = len(self.rundown._vote_trigger_voters)
            updated = event.model_copy(
                update={
                    "metadata": {
                        **event.metadata,
                        "rundown_vote_progress": {
                            "spoken_text": f"{event.display_name}想投票换游戏（{count}/{threshold}），再有观众响应就开投！",
                            "count": count,
                            "threshold": threshold,
                        },
                    }
                }
            )
            return updated, None
        if cmd == "#继续聊" or cmd.startswith("#继续聊 "):
            if not plan.chat_entry.allow_chat_extend or not self.rundown.active:
                return event, None
            ext_mins = plan.chat_entry.extend_chat_minutes
            if time.time() - self.rundown._last_chat_extend_at >= 60.0:
                ext = await self.rundown.extend_chat(minutes=ext_mins)
                if ext.get("scene_changed"):
                    await self.send_overlay({"type": "scene", "scene": self.media.scene()})
                spoken = f"好啦好啦，看在{event.display_name}这么想聊的份上，再继续闲聊 {ext_mins} 分钟！"
            else:
                spoken = "刚刚已经加过聊天时间啦，咱们先把当前这段聊完～"
            updated = event.model_copy(
                update={"metadata": {**event.metadata, "rundown_chat_extended": {"spoken_text": spoken}}}
            )
            return updated, None
        return event, None

    def start_poll(self, request):
        if self.state not in {"live", "paused"}:
            raise ValueError("请先启动直播会话")
        self.expire_poll()
        activity = self.activity_filter.start_poll(request)
        self.poll_director.register_poll(
            activity,
            preferred_option=request.preferred_option,
            preference_reason=request.preference_reason,
            commitment_text=request.commitment_text,
            require_commitment=request.require_commitment,
            proposer=request.proposer,
        )
        self.recent_activities.append(activity)
        self.poll_timer = asyncio.get_running_loop().call_later(request.duration_seconds, self.finish_poll)
        self.wake.set()
        return activity

    def finish_poll(self, *, fulfilled: bool = False, reason: str = ""):
        if self.poll_timer:
            self.poll_timer.cancel()
            self.poll_timer = None
        result = self.activity_filter.end_poll()
        if result:
            self.recent_activities.append(result)
            self.poll_director.on_poll_settled(result, fulfilled=fulfilled, reason=reason)
        return result

    def expire_poll(self):
        if self.activity_filter.active_poll and not self.activity_filter.is_poll_active():
            self.finish_poll()

    def reset_poll(self):
        if self.poll_timer:
            self.poll_timer.cancel()
            self.poll_timer = None
        self.activity_filter = LiveActivityFilter()


def clean_barrage(text):
    text = text.strip()
    return text if len(set(text)) >= 2 else ""
