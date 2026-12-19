"""The resource protocol exposes placement, never gifts, donor data or permission changes."""

import asyncio
import time

from ...core.plugins import PluginMeta
from ...core.resource_plugins import (
    ResourceChange,
    ResourceField,
    ResourcePlan,
    ResourceRevision,
    ResourceSnapshot,
)
from ...infra.media.scene_capture import render_scene
from .control_specs import HOME_EDIT
from .ledger import HomeConflict, describe, item_for
from .models import ASSETS, SOCKETS, HomeAction, HomeItem


def change(old, item):
    return ResourceChange(path=item.id, label=ASSETS[item.asset].label, before=describe(old), after=describe(item))


class HomeResource:
    meta = PluginMeta(
        id="home_layout", domain="resource", name="家园布置", description="经确认固定物品位置，提供获准画面",
        capabilities=["design", "edit", "undo", "history", "temporary", "public_scene"],
    )
    keywords = ("家园", "房间布置")
    control_target = f"{HOME_EDIT.domain}.{HOME_EDIT.target}"

    def __init__(self, service):
        self.home = service

    def active_resource_id(self):
        return self.home.active()["id"]

    def control_spec(self):
        return HOME_EDIT.model_copy(deep=True)

    def asset(self, asset_id):
        return ASSETS[asset_id]

    async def capture(self, scene, lens):
        return await asyncio.to_thread(render_scene, scene.model_dump(), lens)

    def fields(self):
        with self.home.store.read_snapshot():
            room = self.home.ledger.load(self.active_resource_id(), time.time())
        return [
            ResourceField(
                path=item.id, label=ASSETS[item.asset].label + (f" · {item.id[:6]}" if item.donor else ""),
                max_length=32,
            ) for item in room.items if item.asset in ASSETS
        ]

    def snapshot(self, resource_id):
        self.home._active(resource_id)
        view = self.home.view()
        return ResourceSnapshot(
            resource_id=resource_id, title="家园布置 · 每次固定一件，填写可选位置名称",
            revision=str(view.revision),
            values={item.id: describe(item) + "，可选 " + "、".join(
                SOCKETS[s].label for s in ASSETS[item.asset].sockets
                if all(i.slot != s or i.id == item.id for i in view.items)
            ) for item in view.items if item.asset in ASSETS},
        )

    def history(self, resource_id):
        self.home._active(resource_id)
        view = self.home.view()
        revisions = []
        for row in self.home.ledger.history(resource_id, resource=True):
            item = HomeItem.model_validate_json(row["item"])
            old = HomeItem.model_validate_json(row["previous"])
            revisions.append(ResourceRevision(
                revision=str(row["revision"]), previous_revision=str(row["revision"] - 1),
                proposal_id=row["operation_id"], created_at=row["created_at"],
                changes=[change(old, item)], origin="resource", expires_at=item.locked_until or None,
                can_undo=view.undo_revision == row["revision"] == view.revision,
            ))
        return revisions

    def _action(self, resource_id, patch, undo_revision, duration_minutes, operation_id):
        self.home._active(resource_id)
        view = self.home.view()
        data = dict(operation_id=operation_id, character_id=resource_id, expected_revision=view.revision,
                    scope_token=view.scope_token)
        if undo_revision:
            if patch or duration_minutes or str(view.undo_revision) != undo_revision:
                raise ValueError("请重新核对需要撤销的布置")
            return view, HomeAction(**data, kind="undo", target=undo_revision)
        if len(patch) != 1:
            raise ValueError("每次请选择一件物品")
        target, label = next(iter(patch.items()))
        slot = next((s.id for s in SOCKETS.values() if label in (s.id, s.label)), "")
        if not slot:
            raise ValueError("请填写房间中可用的位置名称")
        item = item_for(view, target)
        return view, HomeAction(**data, kind="lock", target=target, slot=slot, turn=item.turn,
                                duration_minutes=duration_minutes)

    def preview(self, resource_id, patch, *, undo_revision="", duration_minutes=None):
        room, action = self._action(resource_id, patch, undo_revision, duration_minutes, "preview")
        previous, item, _ = self.home.ledger.transition(room, action, time.time())
        impacts = [] if undo_revision else [
            f"固定 {duration_minutes} 分钟后恢复自由布置。" if duration_minutes else "固定至号主解除。"
        ]
        return ResourcePlan(changes=[change(previous, item)], impacts=impacts)

    async def apply(self, resource_id, patch, *, expected_revision, proposal_id, verify,
                    undo_revision="", duration_minutes=None):
        view, action = self._action(resource_id, patch, undo_revision, duration_minutes, proposal_id)
        if str(view.revision) != expected_revision:
            raise HomeConflict("布置已变化")
        self.home.execute(action, origin="resource", verify=verify)
        return next(r for r in self.history(resource_id) if r.proposal_id == proposal_id)

    async def expire(self):
        # Expiry is evaluated on every read and write, including after restart.
        return None
