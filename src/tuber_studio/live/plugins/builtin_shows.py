"""Built-in show plugins wrapping Draw & Guess, Turtle Soup, and Roast Radio."""

from __future__ import annotations

from typing import Any

from ...core.live_plugins import (
    GiftResolution,
    GiftSemanticRule,
    LiveSessionHost,
    PluginActionSpec,
    PluginEventOutcome,
    PluginManifest,
)


def _event_field(event: Any, key: str, default: Any = "") -> Any:
    if isinstance(event, dict):
        return event.get(key, default)
    return getattr(event, key, default)


def _stage_blocked_by_other(host: LiveSessionHost, self_id: str) -> bool:
    registry = getattr(host, "plugin_registry", None)
    if registry is None:
        return False
    for pid, plugin in registry._plugins.items():
        if pid == self_id:
            continue
        if "stage_activity" in plugin.manifest.exclusive_slots:
            try:
                if plugin.has_blocking_task(host):
                    return True
            except Exception:
                continue
    return False


class DrawAndGuessPlugin:
    """Plugin wrapper for DrawAndGuessService."""

    manifest = PluginManifest(
        id="draw_and_guess",
        name="你画我猜 2.0",
        category="show",
        description="矢量画板 + 渐进提示 + 弹幕抢答互动",
        exclusive_slots=["stage_activity"],
        can_rotate=True,
        graceful_boundary="round_end",
        default_enabled=True,
        default_layout="game",
        actions=[
            PluginActionSpec(
                action="start_round",
                label="开启一局你画我猜",
                description="生成谜题并在画板开始新一轮竞猜",
            ),
            PluginActionSpec(
                action="stop_round",
                label="结束当前画猜回合",
                description="提前结束正在进行的你画我猜",
            ),
        ],
        default_gift_effects=[
            GiftSemanticRule(
                id="builtin_dg_brush",
                gift_names=["画笔"],
                min_coin=10,
                meaning="送出画笔，发起一局你画我猜",
                effect_kind="plugin_action",
                target_plugin_id="draw_and_guess",
                action="start_round",
                priority=500,
            ),
        ],
    )

    def status(self, host: LiveSessionHost) -> dict[str, Any]:
        return host.draw_and_guess.get_overlay_state()

    def is_active(self, host: LiveSessionHost) -> bool:
        return bool(host.draw_and_guess.is_active())

    def has_blocking_task(self, host: LiveSessionHost) -> bool:
        return bool(host.draw_and_guess.is_active())

    async def on_activate(self, host: LiveSessionHost) -> dict[str, Any]:
        return {"plugin_id": self.manifest.id, "active": self.is_active(host)}

    async def on_deactivate(self, host: LiveSessionHost, *, graceful: bool = True) -> dict[str, Any]:
        if not graceful and host.draw_and_guess.is_active():
            return host.draw_and_guess.stop_round(reason="插件切换")
        if host.draw_and_guess.state != "idle" and not host.draw_and_guess.is_active():
            host.draw_and_guess.state = "idle"
        return {"plugin_id": self.manifest.id, "state": host.draw_and_guess.state}

    async def on_event(
        self,
        host: LiveSessionHost,
        event: Any,
        gift_resolution: GiftResolution | None = None,
    ) -> PluginEventOutcome | None:
        ev_type = _event_field(event, "type")
        display_name = str(_event_field(event, "display_name", "观众") or "观众")
        user_id = _event_field(event, "platform_user_id", None)
        text = str(_event_field(event, "text", "") or "")

        if ev_type == "chat" and host.draw_and_guess.is_active():
            char = host.runtime.character
            guess_res = await host.draw_and_guess.evaluate_guess_llm(
                host.runtime.llm,
                user_id=user_id,
                display_name=display_name,
                text=text,
                character_id=char["id"],
                character_version=char["version"],
            )
            if guess_res:
                if guess_res.get("won") or guess_res.get("status") == "won":
                    return PluginEventOutcome(
                        plugin_id=self.manifest.id,
                        kind="draw_guess_won",
                        needs_llm_reply=True,
                        summary=f"{display_name} 猜中了谜底「{guess_res.get('word', '')}」",
                        data={**dict(guess_res), "shared_experience": True},
                        fallback_text=guess_res.get("spoken_text"),
                        suppress_further_dispatch=True,
                    )
                if guess_res.get("near_miss"):
                    return PluginEventOutcome(
                        plugin_id=self.manifest.id,
                        kind="draw_guess_near_miss",
                        needs_llm_reply=True,
                        summary=f"{display_name} 的猜测接近或有槽点",
                        data=dict(guess_res),
                        fallback_text=guess_res.get("roast") or guess_res.get("spoken_text"),
                        suppress_further_dispatch=True,
                    )

        if host.state == "winding_down" or host.draw_and_guess.is_active():
            return None

        if (
            gift_resolution is not None
            and gift_resolution.executed
            and gift_resolution.target_plugin_id == self.manifest.id
        ):
            res = gift_resolution.effect_result
            if res.get("status") == "started":
                return PluginEventOutcome(
                    plugin_id=self.manifest.id,
                    kind="draw_guess_start",
                    needs_llm_reply=True,
                    summary=f"{display_name} 送出礼物开启了你画我猜",
                    data=dict(res),
                    fallback_text=res.get("spoken_text"),
                    suppress_further_dispatch=True,
                )
            return None

        if gift_resolution is not None and gift_resolution.executed:
            return None
        if _stage_blocked_by_other(host, self.manifest.id):
            return None

        if ev_type == "gift":
            sw_gid, _ = host.interactive_rules.match_game_switch(event)
            act_name, _ = host.interactive_rules.match_game_action(
                event, host.game_livestream.active_game_id
            )
            if sw_gid or act_name:
                return None

        should_start, theme = host.interactive_rules.match_draw_and_guess_start(event)
        if not should_start:
            return None

        gift_name = None
        if ev_type == "gift":
            gift_name, _, _ = host.interactive_rules.extract_gift_info(event)
        start_info = await host.draw_and_guess.start_round_llm(
            host.runtime.llm,
            trigger_user=display_name,
            gift_name=gift_name,
            theme=theme,
        )
        return PluginEventOutcome(
            plugin_id=self.manifest.id,
            kind="draw_guess_start",
            needs_llm_reply=True,
            summary=f"{display_name} 开启了一局你画我猜",
            data=dict(start_info),
            fallback_text=start_info.get("spoken_text"),
            suppress_further_dispatch=True,
        )

    async def on_tick(self, host: LiveSessionHost, *, now: float | None = None) -> dict[str, Any] | None:
        return None

    async def execute_action(
        self,
        host: LiveSessionHost,
        action: str,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload = dict(params or {})
        if action == "start_round":
            if host.state == "winding_down":
                raise ValueError("直播正在收尾下播，不能开启新回合")
            dg_fine = host.fine_settings()["draw_and_guess"]
            trigger_user = str(payload.get("trigger_user") or "主播")
            duration = int(payload.get("duration_sec", dg_fine["duration_sec"]))
            theme = payload.get("theme") or dg_fine.get("default_theme") or None
            mode = str(payload.get("mode") or dg_fine["mode"])
            use_llm = bool(payload.get("use_llm", dg_fine.get("use_llm", True)))
            gift_name = payload.get("gift_name")
            if use_llm:
                return await host.draw_and_guess.start_round_llm(
                    host.runtime.llm,
                    trigger_user=trigger_user,
                    gift_name=gift_name,
                    duration_sec=duration,
                    theme=theme,
                    mode=mode,
                )
            return host.draw_and_guess.start_round(
                trigger_user=trigger_user,
                gift_name=gift_name,
                duration_sec=duration,
                theme=theme,
                mode=mode,
            )
        if action == "stop_round":
            return host.draw_and_guess.stop_round(reason=str(payload.get("reason") or "手动结束"))
        raise ValueError(f"你画我猜插件不支持动作: {action}")

    def prompt_context(self, host: LiveSessionHost, event: Any = None) -> dict[str, Any] | None:
        if not host.draw_and_guess.is_active():
            return None
        word = host.draw_and_guess.current_word or {}
        return {"category": word.get("category"), "state": host.draw_and_guess.state}


class TurtleSoupPlugin:
    """Plugin wrapper for TurtleSoupService."""

    manifest = PluginManifest(
        id="turtle_soup",
        name="灵魂海龟汤",
        category="show",
        description="悬疑/日常/科幻海龟汤推理互动",
        exclusive_slots=["stage_activity"],
        can_rotate=True,
        graceful_boundary="round_end",
        default_enabled=True,
        default_layout="game",
        actions=[
            PluginActionSpec(action="start_round", label="开启海龟汤"),
            PluginActionSpec(action="give_hint", label="给一条线索提示"),
            PluginActionSpec(action="reveal", label="揭晓汤底并结束"),
        ],
    )

    def status(self, host: LiveSessionHost) -> dict[str, Any]:
        return host.turtle_soup.get_overlay_state()

    def is_active(self, host: LiveSessionHost) -> bool:
        return bool(host.turtle_soup.is_active())

    def has_blocking_task(self, host: LiveSessionHost) -> bool:
        return bool(host.turtle_soup.is_active())

    async def on_activate(self, host: LiveSessionHost) -> dict[str, Any]:
        return {"plugin_id": self.manifest.id, "active": self.is_active(host)}

    async def on_deactivate(self, host: LiveSessionHost, *, graceful: bool = True) -> dict[str, Any]:
        if not graceful and host.turtle_soup.is_active():
            return host.turtle_soup.reveal_and_stop()
        if host.turtle_soup.state != "idle" and not host.turtle_soup.is_active():
            host.turtle_soup.state = "idle"
        return {"plugin_id": self.manifest.id, "state": host.turtle_soup.state}

    async def on_event(
        self,
        host: LiveSessionHost,
        event: Any,
        gift_resolution: GiftResolution | None = None,
    ) -> PluginEventOutcome | None:
        ev_type = _event_field(event, "type")
        display_name = str(_event_field(event, "display_name", "观众") or "观众")
        user_id = _event_field(event, "platform_user_id", None)
        text = str(_event_field(event, "text", "") or "")

        if ev_type == "chat" and host.turtle_soup.is_active():
            if host.interactive_rules.match_turtle_soup_hint(event):
                ts_res = host.turtle_soup.give_hint()
                return PluginEventOutcome(
                    plugin_id=self.manifest.id,
                    kind="turtle_soup_qa",
                    needs_llm_reply=True,
                    summary="观众请求海龟汤提示",
                    data=dict(ts_res),
                    fallback_text=ts_res.get("spoken_text"),
                    suppress_further_dispatch=True,
                )
            ts_res = await host.turtle_soup.handle_danmaku(
                host.runtime.llm,
                user_id=user_id or display_name,
                display_name=display_name,
                text=text,
            )
            if ts_res:
                ts_fine = host.fine_settings()["turtle_soup"]
                q_count = len(host.turtle_soup.qa_history)
                auto_every = int(ts_fine.get("auto_hint_every_n_questions") or 0)
                max_q = int(ts_fine.get("max_questions") or 0)
                if ts_res.get("verdict") != "solved" and host.turtle_soup.is_active():
                    if max_q > 0 and q_count >= max_q:
                        rev = host.turtle_soup.reveal_and_stop()
                        ts_res = {
                            **ts_res,
                            "verdict": "solved",
                            "spoken_text": f"{ts_res['spoken_text']} 提问达到上限，{rev['spoken_text']}",
                        }
                    elif auto_every > 0 and q_count > 0 and q_count % auto_every == 0:
                        hint_res = host.turtle_soup.give_hint()
                        if hint_res.get("hint"):
                            ts_res = {
                                **ts_res,
                                "clues_found": list(host.turtle_soup.clues_found),
                                "spoken_text": f"{ts_res['spoken_text']} 顺便给个提示：{hint_res['hint']}",
                            }
                ts_key = "turtle_soup_solved" if ts_res.get("verdict") == "solved" else "turtle_soup_qa"
                ts_data = dict(ts_res)
                if ts_key == "turtle_soup_solved":
                    ts_data["shared_experience"] = True
                return PluginEventOutcome(
                    plugin_id=self.manifest.id,
                    kind=ts_key,
                    needs_llm_reply=True,
                    summary=f"海龟汤判定：{ts_res.get('verdict')}",
                    data=ts_data,
                    fallback_text=ts_res.get("spoken_text"),
                    suppress_further_dispatch=True,
                )

        if host.state == "winding_down" or host.turtle_soup.is_active():
            return None
        if gift_resolution is not None and gift_resolution.executed:
            return None
        if _stage_blocked_by_other(host, self.manifest.id):
            return None

        should_ts, genre = host.interactive_rules.match_turtle_soup_start(event)
        if not should_ts:
            return None
        ts_start = await host.turtle_soup.start_round_llm(
            host.runtime.llm,
            trigger_user=display_name,
            genre=genre,
        )
        return PluginEventOutcome(
            plugin_id=self.manifest.id,
            kind="turtle_soup_start",
            needs_llm_reply=True,
            summary=f"{display_name} 开启了海龟汤",
            data=dict(ts_start),
            fallback_text=ts_start.get("spoken_text"),
            suppress_further_dispatch=True,
        )

    async def on_tick(self, host: LiveSessionHost, *, now: float | None = None) -> dict[str, Any] | None:
        return None

    async def execute_action(
        self,
        host: LiveSessionHost,
        action: str,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload = dict(params or {})
        if action == "start_round":
            if host.state == "winding_down":
                raise ValueError("直播正在收尾下播，不能开启新回合")
            ts_fine = host.fine_settings()["turtle_soup"]
            trigger_user = str(payload.get("trigger_user") or "主播")
            genre = payload.get("genre") if "genre" in payload else (ts_fine.get("default_genre") or None)
            use_llm = bool(payload.get("use_llm", ts_fine.get("use_llm", True)))
            if use_llm:
                return await host.turtle_soup.start_round_llm(
                    host.runtime.llm, trigger_user=trigger_user, genre=genre
                )
            return host.turtle_soup.start_round(trigger_user=trigger_user, genre=genre)
        if action == "give_hint":
            return host.turtle_soup.give_hint()
        if action == "reveal":
            return host.turtle_soup.reveal_and_stop(winner=payload.get("winner"))
        raise ValueError(f"海龟汤插件不支持动作: {action}")

    def prompt_context(self, host: LiveSessionHost, event: Any = None) -> dict[str, Any] | None:
        if not host.turtle_soup.is_active():
            return None
        st = host.turtle_soup.get_overlay_state()
        return {"title": st.get("title"), "surface": st.get("surface"), "clues": st.get("clues_found")}


class RoastRadioPlugin:
    """Plugin wrapper for RoastRadioService."""

    manifest = PluginManifest(
        id="roast_radio",
        name="锐评辩论",
        category="show",
        description="公开见闻吐槽电台与正反方弹幕辩论",
        exclusive_slots=["stage_activity"],
        can_rotate=True,
        graceful_boundary="immediate",
        default_enabled=True,
        default_layout="chat",
        actions=[
            PluginActionSpec(action="start_debate", label="发起正反方辩论"),
            PluginActionSpec(action="generate_roast", label="生成一段锐评口播"),
            PluginActionSpec(action="stop", label="停止锐评辩论"),
        ],
    )

    def status(self, host: LiveSessionHost) -> dict[str, Any]:
        return host.roast_radio.get_overlay_state()

    def validate_source_proof(self, host: LiveSessionHost, digest: str) -> bool:
        return host.roast_radio.validate_source_proof(digest)

    def is_active(self, host: LiveSessionHost) -> bool:
        return bool(host.roast_radio.is_active())

    def has_blocking_task(self, host: LiveSessionHost) -> bool:
        return False

    async def on_activate(self, host: LiveSessionHost) -> dict[str, Any]:
        return {"plugin_id": self.manifest.id, "active": self.is_active(host)}

    async def on_deactivate(self, host: LiveSessionHost, *, graceful: bool = True) -> dict[str, Any]:
        if host.roast_radio.is_active():
            return host.roast_radio.stop()
        return {"plugin_id": self.manifest.id, "state": "idle"}

    async def on_event(
        self,
        host: LiveSessionHost,
        event: Any,
        gift_resolution: GiftResolution | None = None,
    ) -> PluginEventOutcome | None:
        ev_type = _event_field(event, "type")
        display_name = str(_event_field(event, "display_name", "观众") or "观众")
        user_id = _event_field(event, "platform_user_id", None)
        text = str(_event_field(event, "text", "") or "")

        if ev_type == "chat" and host.roast_radio.is_active():
            vote = host.roast_radio.record_vote(
                user_id=user_id or display_name,
                display_name=display_name,
                text=text,
            )
            if vote:
                stripped = text.strip()
                simple_vote = len(set(stripped)) < 2
                return PluginEventOutcome(
                    plugin_id=self.manifest.id,
                    kind="roast_radio_vote",
                    needs_llm_reply=not simple_vote,
                    summary=f"{display_name} 投票给「{vote.get('side_label')}」",
                    data={**vote, "recorded_only": simple_vote},
                    suppress_further_dispatch=True,
                )

        if host.state == "winding_down":
            return None
        if gift_resolution is not None and gift_resolution.executed:
            return None
        if _stage_blocked_by_other(host, self.manifest.id):
            return None

        should_debate, debate_args = host.interactive_rules.match_roast_radio_debate(event)
        if should_debate and debate_args:
            debate_info = host.roast_radio.start_debate(
                topic=debate_args["topic"],
                side_a=debate_args.get("side_a", "正方"),
                side_b=debate_args.get("side_b", "反方"),
                trigger_user=display_name,
            )
            return PluginEventOutcome(
                plugin_id=self.manifest.id,
                kind="roast_radio_debate",
                needs_llm_reply=True,
                summary=f"{display_name} 发起辩论「{debate_info.get('topic')}」",
                data=dict(debate_info),
                fallback_text=debate_info.get("spoken_text"),
                suppress_further_dispatch=True,
            )

        should_roast, roast_topic = host.interactive_rules.match_roast_radio_roast(event)
        if should_roast:
            roast_info = await host.roast_radio.generate_roast_segment(
                host.runtime.llm,
                topic=roast_topic,
            )
            return PluginEventOutcome(
                plugin_id=self.manifest.id,
                kind="roast_radio_roast",
                needs_llm_reply=True,
                summary=f"生成锐评话题「{roast_info.get('topic')}」",
                data=dict(roast_info),
                fallback_text=roast_info.get("spoken_text"),
                suppress_further_dispatch=True,
            )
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
        if action == "start_debate":
            if host.state == "winding_down":
                raise ValueError("直播正在收尾下播，不能开启新辩论")
            return host.roast_radio.start_debate(
                topic=str(payload.get("topic") or "今晚宵夜吃面条还是烤串"),
                side_a=str(payload.get("side_a") or "正方"),
                side_b=str(payload.get("side_b") or "反方"),
                trigger_user=str(payload.get("trigger_user") or "主播"),
            )
        if action == "generate_roast":
            if host.state == "winding_down":
                raise ValueError("直播正在收尾下播，不能开启新锐评")
            return await host.roast_radio.generate_roast_segment(
                host.runtime.llm, topic=payload.get("topic")
            )
        if action == "stop":
            return host.roast_radio.stop()
        raise ValueError(f"锐评辩论插件不支持动作: {action}")

    def prompt_context(self, host: LiveSessionHost, event: Any = None) -> dict[str, Any] | None:
        if not host.roast_radio.is_active():
            return None
        return host.roast_radio.get_overlay_state()
