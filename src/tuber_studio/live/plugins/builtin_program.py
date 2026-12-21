"""Built-in LiveProgramPlugin enabling character-initiated polls, challenges, topics, and rundown votes."""

from __future__ import annotations

from typing import Any

from ...core.live_plugins import (
    GiftResolution,
    LiveSessionHost,
    PluginActionSpec,
    PluginEventOutcome,
    PluginManifest,
)
from ..activity_filter import LivePoll


def _has_blocking_stage_show(host: LiveSessionHost) -> bool:
    registry = getattr(host, "plugin_registry", None)
    if registry is None:
        return False
    for plugin in registry._plugins.values():
        if "stage_activity" in plugin.manifest.exclusive_slots:
            try:
                if plugin.has_blocking_task(host):
                    return True
            except Exception:
                continue
    return False


class LiveProgramPlugin:
    """Coexisting capability plugin exposing bounded autonomous program actions for live turns."""

    emits_action_receipt: bool = False

    manifest = PluginManifest(
        id="live_program",
        name="自主节目策划",
        category="capability",
        description="在节目边界内发起直播间投票、轻量挑战、聊天话题与节目单选游投票",
        exclusive_slots=["none"],
        can_rotate=False,
        graceful_boundary="immediate",
        default_enabled=True,
        actions=[
            PluginActionSpec(
                action="propose_poll",
                label="发起直播间投票",
                description="在节目边界内发起 2-9 项投票，可附带角色偏好与承诺",
                params_schema={
                    "type": "object",
                    "properties": {
                        "topic": {"type": "string"},
                        "options": {"type": "array", "items": {"type": "string"}},
                        "duration_seconds": {"type": "number"},
                        "preferred_option": {"type": "string"},
                        "preference_reason": {"type": "string"},
                        "commitment_text": {"type": "string"},
                    },
                    "required": ["topic", "options"],
                },
                supports_live=True,
                requires_confirmation=False,
            ),
            PluginActionSpec(
                action="propose_challenge",
                label="发起互动挑战",
                description="发起本场轻量直播间互动挑战",
                params_schema={
                    "type": "object",
                    "properties": {
                        "title": {"type": "string"},
                        "goal": {"type": "string"},
                        "target_count": {"type": "integer"},
                        "duration_seconds": {"type": "number"},
                        "commitment_text": {"type": "string"},
                    },
                    "required": ["title", "goal"],
                },
                supports_live=True,
                requires_confirmation=False,
            ),
            PluginActionSpec(
                action="propose_topic",
                label="提出聊天话题",
                description="顺势提出或切换当前直播间聊天话题",
                params_schema={
                    "type": "object",
                    "properties": {
                        "topic": {"type": "string"},
                        "angle": {"type": "string"},
                    },
                    "required": ["topic"],
                },
                supports_live=True,
                requires_confirmation=False,
            ),
            PluginActionSpec(
                action="open_rundown_vote",
                label="发起节目单选游投票",
                description="在节目单边界内按可用游戏池发起下一环节投票",
                params_schema={
                    "type": "object",
                    "properties": {
                        "duration_seconds": {"type": "integer"},
                        "preferred_option": {"type": "string"},
                        "preference_reason": {"type": "string"},
                    },
                },
                supports_live=True,
                requires_confirmation=False,
            ),
            PluginActionSpec(
                action="fulfill_commitment",
                label="核验并确认承诺已履行",
                description="仅可凭已核验的节目/插件/播放回执或人工确认作用域结案，禁止模型自证",
                params_schema={
                    "type": "object",
                    "properties": {
                        "commitment_id": {"type": "string"},
                        "poll_id": {"type": "string"},
                        "evidence_kind": {"type": "string"},
                        "evidence_ref": {"type": "string"},
                        "plugin_id": {"type": "string"},
                        "operator_confirmed": {"type": "boolean"},
                        "operator_actor": {"type": "string"},
                        "note": {"type": "string"},
                    },
                    "required": ["evidence_kind"],
                },
                supports_live=False,
                requires_confirmation=True,
            ),
        ],
    )

    def status(self, host: LiveSessionHost) -> dict[str, Any]:
        director = getattr(host, "poll_director", None)
        if director is None:
            return {"active": False}
        return {"active": host.state == "live", **director.snapshot(host)}

    def is_active(self, host: LiveSessionHost) -> bool:
        if host.state not in {"live", "paused", "winding_down"}:
            return False
        director = getattr(host, "poll_director", None)
        if director is None:
            return False
        return bool(
            director.active_topic
            or (director.active_challenge and director.active_challenge.status == "active")
            or director.pending_commitments()
            or host.activity_filter.is_poll_active()
        )

    def has_blocking_task(self, host: LiveSessionHost) -> bool:
        return False

    async def on_activate(self, host: LiveSessionHost) -> dict[str, Any]:
        return {"plugin_id": self.manifest.id, "status": self.status(host)}

    async def on_deactivate(self, host: LiveSessionHost, *, graceful: bool = True) -> dict[str, Any]:
        return {"plugin_id": self.manifest.id, "graceful": graceful}

    async def on_event(
        self,
        host: LiveSessionHost,
        event: Any,
        gift_resolution: GiftResolution | None = None,
    ) -> PluginEventOutcome | None:
        return None

    async def on_tick(self, host: LiveSessionHost, *, now: float | None = None) -> dict[str, Any] | None:
        return None

    async def execute_action(
        self,
        host: LiveSessionHost,
        action: str,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload = dict(params or {})
        director = getattr(host, "poll_director", None)
        if director is None:
            raise ValueError("直播节目策划器未就绪")

        if action == "fulfill_commitment":
            evidence_kind = str(payload.get("evidence_kind") or "").strip()
            evidence_ref = str(payload.get("evidence_ref") or "").strip()
            if evidence_kind == "operator_manual":
                actor = str(payload.get("operator_actor") or "").strip()
                if payload.get("operator_confirmed") is not True or not actor:
                    raise ValueError("人工结案承诺必须提供 operator_confirmed=true 及核验操作人标识")
                evidence_ref = evidence_ref or f"operator:{actor}"
            elif evidence_kind == "playback_receipt":
                job = host.store.job(evidence_ref) if evidence_ref else None
                if (
                    not job
                    or job.get("status") != "completed"
                    or job.get("session_id") != host.session_id
                ):
                    raise ValueError("未找到本场已确认播完的播放回执，无法认定承诺已兑现")
            elif evidence_kind == "plugin_execution":
                pid = str(payload.get("plugin_id") or "").strip()
                reg = getattr(host, "plugin_registry", None)
                plugin = reg.get(pid) if reg is not None and pid else None
                has_receipt = bool(evidence_ref and director.has_verified_receipt(evidence_ref, kind="plugin_execution"))
                is_live_active = bool(
                    plugin is not None
                    and reg is not None
                    and pid in reg.config().enabled_plugins
                    and plugin.is_active(host)
                )
                if not has_receipt and not is_live_active:
                    raise ValueError("未核验到对应插件的真实执行回执或活跃状态，无法认定承诺已兑现")
                if not evidence_ref:
                    evidence_ref = f"plugin_active:{pid}:{host.session_id}"
            elif evidence_kind == "rundown_segment":
                rundown = getattr(host, "rundown", None)
                active_seg = getattr(rundown, "active_segment", None) if rundown is not None else None
                if not (rundown and rundown.active and active_seg and active_seg.get("id") == evidence_ref):
                    raise ValueError("未核验到对应的节目单已运行环节，无法认定承诺已兑现")
            elif evidence_kind == "challenge_completed":
                chg = director.active_challenge
                if not (chg and chg.id == evidence_ref and chg.status == "completed"):
                    raise ValueError("未核验到已完成的挑战记录，无法认定承诺已兑现")
            else:
                raise ValueError("不能仅凭模型说明自我认定承诺已兑现，需提供已核验的插件/节目/回执证据或人工确认作用域")

            updated = director.fulfill_commitment(
                commitment_id=payload.get("commitment_id"),
                poll_id=payload.get("poll_id"),
                evidence_kind=evidence_kind,
                evidence_ref=evidence_ref,
                note=str(payload.get("note") or ""),
            )
            if updated is None:
                return {"fulfilled": False, "reason": "当前无待履行投票承诺"}
            return {"fulfilled": True, "commitment": updated.model_dump()}

        if host.state != "live":
            raise ValueError("仅在直播运行中可在节目边界内发起新节目动作")

        if action == "propose_topic":
            topic = str(payload.get("topic") or "").strip()
            if not topic:
                raise ValueError("需要提供话题内容")
            angle = str(payload.get("angle") or "").strip()
            item = director.set_topic(topic, angle=angle, proposed_by="character")
            return {"action": "propose_topic", "topic": item.model_dump()}

        if action == "propose_challenge":
            title = str(payload.get("title") or "").strip()
            goal = str(payload.get("goal") or "").strip()
            if not title or not goal:
                raise ValueError("发起挑战需要提供标题和目标")
            target_count = int(payload.get("target_count") or 1)
            duration_raw = payload.get("duration_seconds")
            duration_sec = float(duration_raw) if duration_raw is not None else None
            commitment_text = str(payload.get("commitment_text") or "").strip()
            challenge = director.start_challenge(
                title,
                goal,
                target_count=target_count,
                duration_seconds=duration_sec,
                commitment_text=commitment_text,
            )
            return {"action": "propose_challenge", "challenge": challenge.model_dump()}

        if action == "propose_poll":
            if host.activity_filter.is_poll_active():
                raise ValueError("当前已有进行中的投票，请先等本轮结束")
            director.require_no_unfulfilled_commitment()
            raw_options = payload.get("options")
            if not isinstance(raw_options, list) or len(raw_options) < 2:
                raise ValueError("发起投票需要至少 2 个选项")
            duration = float(payload.get("duration_seconds") or 60.0)
            req = LivePoll(
                platform=str(payload.get("platform") or "*"),
                room_id=str(payload.get("room_id") or "*"),
                topic=str(payload.get("topic") or "").strip(),
                options=[str(opt).strip() for opt in raw_options],
                duration_seconds=max(10.0, min(600.0, duration)),
                aliases=dict(payload.get("aliases") or {}),
                fallback_label=payload.get("fallback_label"),
                preferred_option=payload.get("preferred_option"),
                preference_reason=payload.get("preference_reason"),
                commitment_text=payload.get("commitment_text"),
                require_commitment=bool(payload.get("require_commitment", True)),
                proposer="character",
            )
            poll = host.start_poll(req)
            return {"action": "propose_poll", "poll": poll}

        if action == "open_rundown_vote":
            if host.activity_filter.is_poll_active():
                raise ValueError("当前已有进行中的投票，请先等本轮结束")
            director.require_no_unfulfilled_commitment()
            if _has_blocking_stage_show(host):
                raise ValueError("当前舞台节目正在回合中，请等待本回合结束后再开选游投票")
            rundown = getattr(host, "rundown", None)
            if rundown is None:
                raise ValueError("节目单服务未就绪")
            duration_raw = payload.get("duration_seconds")
            res = await rundown.open_game_vote(
                duration_seconds=int(duration_raw) if duration_raw is not None else None,
                preferred_option=payload.get("preferred_option"),
                preference_reason=payload.get("preference_reason"),
                proposer="character",
            )
            return {"action": "open_rundown_vote", **res}

        raise ValueError(f"自主节目策划插件不支持动作: {action}")

    def prompt_context(self, host: LiveSessionHost, event: Any = None) -> dict[str, Any] | None:
        director = getattr(host, "poll_director", None)
        if director is None:
            return None
        snap = director.snapshot(host)
        has_program = any(
            snap.get(k)
            for k in ("active_topic", "active_challenge", "pending_commitments", "active_poll_preference")
        )
        if has_program:
            return snap
        if host.state == "live":
            return {
                "program_idle": True,
                "can_propose_first_program": True,
                "active_topic": None,
                "active_challenge": None,
                "pending_commitments": [],
                "active_poll_preference": None,
            }
        return None
