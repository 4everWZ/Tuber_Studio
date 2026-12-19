"""Character-owned home state, shared by the workbench, life decisions and resources."""

import asyncio
import hashlib
import logging
import time
from uuid import uuid4

from ...core.models import content_hash
from ..memory.daily.models import contains_memory_credential
from .ledger import HomeConflict, HomeLedger, item_for, position
from .models import (
    ASSETS,
    SOCKETS,
    HomeAction,
    HomeDecision,
    HomeObject,
    HomeReceipt,
    HomeScene,
    HomeView,
    atmosphere,
)


class HomeService:
    def __init__(self, store, *, active, authority, timezone, registry, source_id, remember, notify):
        self.ledger = HomeLedger(store)
        self.store = store
        self.active = active
        self.authority = authority
        self.timezone = timezone
        self.registry = registry
        self.source_id = source_id
        self.remember = remember
        self.notify = notify
        self.deciding = asyncio.Lock()
        self.rendering = asyncio.Lock()

    def _active(self, character_id):
        if character_id != self.active()["id"]:
            raise HomeConflict("当前角色已切换，请重新打开家园")

    def token(self):
        return content_hash([self.authority(), self.registry.generation(self.source_id)])

    def enabled(self):
        return self.registry.is_enabled(self.source_id)

    def view(self):
        with self.store._lock:
            character = self.active()
            token = self.token()
            now = time.time()
            with self.store.read_snapshot():
                room = self.ledger.load(character["id"], now)
                undo = self.ledger.undo_entry(room)
                latest = self.ledger.history(room.character_id)
            return HomeView(
                **room.model_dump(), assets=list(ASSETS.values()), sockets=list(SOCKETS.values()),
                character_name=character.get("display_name") or character["name"],
                setting=atmosphere(now, self.timezone()), scope_token=token, enabled=self.enabled(),
                undo_revision=undo["revision"] if undo else None,
                recent=[HomeReceipt.model_validate_json(r["receipt"]).summary for r in latest],
            )

    def _verify(self, action):
        self._active(action.character_id)
        if self.token() != action.scope_token:
            raise HomeConflict("身份或插件授权已更改，请刷新家园")
        if not self.enabled() and not (action.kind == "grant" and not action.grants):
            raise HomeConflict("家园插件已停用")

    def execute(self, action, *, verify, origin="owner", decision=None):
        if action.kind == "consider" and (decision is None or origin != "character"):
            raise ValueError("缺少角色布置决定")
        if origin == "character" and action.kind != "consider":
            raise ValueError("角色仅可自由布置未固定的物品")
        if action.story and contains_memory_credential(action.story):
            raise ValueError("赠礼故事不能包含凭据")
        with self.store._lock:
            verify()
            self._verify(action)
            with self.store.db:
                self.store.db.execute("BEGIN IMMEDIATE")
                if prior := self.ledger.replay(action, origin):
                    return prior
                now = time.time()
                room = self.ledger.load(action.character_id, now)
                if room.revision != action.expected_revision:
                    raise HomeConflict(f"房间已更新至第 {room.revision} 版，请核对最近改动")
                old, item, summary = self.ledger.transition(room, action, now, decision)
                receipt = self.ledger.record(action, origin, now, room, old, item, summary)
        self.notify()
        return receipt

    async def consider(self, character, model, *, verify, action=None):
        """Daily life consumes pending gifts and suggestions. An owner may also invite a fresh choice."""
        async with self.deciding:
            verify()
            self._active(character["id"])
            if not self.enabled() and not action:
                return None
            if action:
                self._verify(action)
                if prior := self.ledger.replay(action, "character"):
                    return prior
            view = self.view()
            if action is None:
                pending = next((i for i in view.items if i.suggestion is not None and i.locked_until is None), None)
                if not pending:
                    return None
                action = HomeAction(
                    operation_id=uuid4().hex, character_id=view.character_id, scope_token=view.scope_token,
                    expected_revision=view.revision, kind="consider", target=pending.id,
                )
            if action.kind != "consider" or action.expected_revision != view.revision:
                raise HomeConflict("请刷新后再让角色布置")
            item = item_for(view, action.target)
            if item.locked_until is not None or item.asset not in ASSETS:
                raise HomeConflict("物品已固定或素材暂不可用")
            occupied = {i.slot for i in view.items if i.id != item.id}
            options = {s: SOCKETS[s].label for s in ASSETS[item.asset].sockets if s not in occupied}
            options[""] = "收纳箱"
            schema = HomeDecision.model_json_schema()
            schema["properties"]["slot"]["enum"] = list(options)
            result = await model(
                "你在布置自己的房间。根据自己的喜好从可用位置中选一个 slot，也可以保留现状或收纳。"
                "号主建议可不采纳。决定是否记下这次布置。",
                {"角色": view.character_name, "性格": (character.get("core") or {}).get("traits", []),
                 "物品": ASSETS[item.asset].label, "当前位置": position(item), "建议": options.get(item.suggestion),
                 "可用位置": options, "时段": view.setting.period},
                HomeDecision, schema=schema,
            )
            decision = HomeDecision.model_validate(result)
            if decision.slot not in options:
                raise ValueError("角色所选位置不可用")
            receipt = self.execute(action, verify=verify, origin="character", decision=decision)
            if decision.remember:
                try:
                    self.remember(character, receipt)
                except ValueError:
                    logging.getLogger(__name__).warning("家园布置已保存，私有记忆未写入")
            return receipt

    def public_scene(self, character_id, purpose):
        self._active(character_id)
        setting = atmosphere(time.time(), self.timezone())
        safe = HomeScene(purpose=purpose, version="", setting=setting, items=[], sockets=[], assets=[], available=False)
        if not self.enabled():
            return safe

        def project():
            plugin = self.registry.get(self.source_id)
            with self.store.read_snapshot():
                room = self.ledger.load(character_id, time.time())
                items = []
                assets = {}
                for item in room.items:
                    grant = next((g for g in item.grants if g.purpose == purpose), None)
                    if not grant or not item.slot or item.asset not in ASSETS:
                        continue
                    assets[item.asset] = plugin.asset(item.asset)
                    items.append(HomeObject(
                        id=content_hash([character_id, purpose, item.id])[:20], asset=item.asset, slot=item.slot,
                        turn=item.turn, lit=item.lit, donor=item.donor if grant.donor else "",
                        story=item.story if grant.story else "",
                    ))
                scene = HomeScene(
                    purpose=purpose, version="", setting=setting, items=items, sockets=list(SOCKETS.values()),
                    assets=list(assets.values()), available=True,
                )
                scene.version = content_hash([
                    self.registry.generation(self.source_id), character_id, room.revision, scene.model_dump(),
                ])
                return scene

        result = self.registry.run_isolated(self.source_id, project, timeout_seconds=None)
        return result.result if result.ok else safe

    def verify_scene(self, scene: HomeScene):
        current = self.public_scene(self.active()["id"], scene.purpose)
        if not current.available or current != scene:
            raise HomeConflict("取景已失效，请重新生成画面和配文")
        return current

    def require_version(self, character_id, purpose, version):
        current = self.public_scene(character_id, purpose)
        if not current.available or current.version != version:
            raise HomeConflict("家园取景已失效，请重新取景并核对文案")
        return current

    async def export(self, request, *, verify):
        async with self.rendering:
            verify()
            scene = self.require_version(self.active()["id"], request.purpose, request.version)
            plugin = self.registry.get(self.source_id)
            result = await self.registry.arun_isolated(self.source_id, plugin.capture, scene, request.lens)
            verify()
            if not result.ok or not isinstance(result.result, bytes) or not result.result.startswith(b"\x89PNG"):
                raise ValueError("家园取景失败，请检查浏览器和家园插件状态")
            self.verify_scene(scene)
            return result.result

    def cache_dynamic(self, scope, version, png):
        """Called inside the draft's write transaction. The service never accepts a client screenshot."""
        self.require_version(scope["character_id"], "dynamic", version)
        identity = uuid4().hex
        self.store.db.execute("INSERT OR REPLACE INTO home_frame_cache VALUES (?,?,?,?,?)",
                              (scope["character_id"], content_hash(scope), identity, version, png))
        return {"artifact_id": identity, "scene_version": version, "sha256": hashlib.sha256(png).hexdigest()}

    def read_dynamic(self, scope, ref):
        self.require_version(scope["character_id"], "dynamic", ref["scene_version"])
        frame = self.store.one(
            "SELECT png FROM home_frame_cache WHERE scope=? AND artifact_id=? AND version=?",
            (content_hash(scope), ref["artifact_id"], ref["scene_version"]),
        )
        if not frame or hashlib.sha256(frame["png"]).hexdigest() != ref["sha256"]:
            raise HomeConflict("家园图片已失效，请重新取景")
        return {"content": frame["png"], "mime_type": "image/png", "asset": ref | {"title": "家园取景"}}
