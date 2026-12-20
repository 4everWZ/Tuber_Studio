"""OC content resource. Only approved creative fields cross the model boundary."""

from __future__ import annotations

import time
from collections.abc import Callable
from copy import deepcopy

from ...core.models import CHARACTER_STANCE_MAX_CHARS
from ...core.plugins import PluginMeta
from ...core.resource_plugins import (
    ResourceChange,
    ResourceField,
    ResourcePlan,
    ResourceRevision,
    ResourceSnapshot,
)
from ...core.store import CharacterConflict, editable_character
from ..memory.daily.models import contains_memory_credential
from .control_specs import CARD_EDIT
from .editing import character_editor

_FIELDS = (
    ResourceField(path="self_description", label="角色自述", aliases=["自我介绍", "自述", "自我描述"], max_length=120),
    ResourceField(path="speaking_style", label="说话风格", aliases=["语气", "说话方式", "口吻", "语调"], max_length=120),
    ResourceField(path="aliases", label="角色别名", aliases=["别名", "昵称", "外号"], kind="list", max_length=60),
    ResourceField(path="core.identity", label="角色身份", aliases=["人设", "身份设定", "身份"], max_length=4000),
    ResourceField(path="core.background", label="角色背景", aliases=["背景", "背景故事", "身世"], max_length=4000),
    ResourceField(path="core.traits", label="性格特征", aliases=["性格", "特质"], kind="list", max_length=1000),
    ResourceField(path="core.interaction", label="互动风格", aliases=["互动方式"], max_length=2000),
    ResourceField(path="core.stance", label="角色立场", aliases=["立场", "审美与底线"], max_length=CHARACTER_STANCE_MAX_CHARS),
    ResourceField(path="style.instructions", label="表达指导", aliases=["风格说明", "说话指导"], max_length=4000),
    ResourceField(path="style.catchphrases", label="口头禅", aliases=["口癖", "惯用语"], kind="list", max_length=300),
)
_BY_PATH = {field.path: field for field in _FIELDS}


def _location(card, path):
    group, sep, key = path.partition(".")
    return (card[group], key) if sep else (card, group)


def _creative_value(value):
    # Older cards also use strings for lists or lists for style instructions.
    items = value if isinstance(value, list) else [value]
    return all(isinstance(s, str) and not contains_memory_credential(s) for s in items)


def _values(card):
    values = {}
    for field in _FIELDS:
        parent, key = _location(card, field.path)
        value = parent.get(key)
        values[field.path] = value if _creative_value(value) else None
    return values


def _protected(card):
    other = deepcopy(editable_character(card))
    for field in _FIELDS:
        parent, key = _location(other, field.path)
        value = parent.get(key)
        if value is None or _creative_value(value):
            parent.pop(key, None)
    return other


def _changes(before, after):
    old, new = _values(before), _values(after)
    return [
        ResourceChange(path=f.path, label=f.label, before=old[f.path], after=new[f.path])
        for f in _FIELDS if old[f.path] != new[f.path]
    ]


def _patch(base, patch):
    if not patch or not patch.keys() <= _BY_PATH.keys():
        raise ValueError("请仅修改授权范围内的角色创作字段")
    result = deepcopy(editable_character(base))
    for path, value in patch.items():
        field = _BY_PATH[path]
        if field.kind == "list":
            if not isinstance(value, list) or len(value) > 32:
                raise ValueError(f"{field.label}须为文本列表")
            strings = value
        else:
            strings = [value]
        if any(not isinstance(s, str) or len(s) > field.max_length or "\x00" in s for s in strings):
            raise ValueError(f"{field.label}须为不超过 {field.max_length} 字的文本")
        parent, key = _location(result, path)
        parent[key] = value
    if _protected(base) != _protected(result):
        raise ValueError("此字段包含凭据或非标准资料，请在角色工作室核对后编辑")
    return result


class CharacterResource:
    meta = PluginMeta(
        id="character_card", domain="resource", name="角色卡", description="按号主确认的范围设计角色设定和表达",
        capabilities=["design", "edit", "history", "undo", "temporary"],
    )
    keywords = ("角色卡", "OC卡", "OC 卡", "OC 角色卡", "OC", "人设卡")
    control_target = f"{CARD_EDIT.domain}.{CARD_EDIT.target}"

    def __init__(self, runtime):
        self.runtime = runtime
        self.editor = character_editor(runtime)
        self.store = runtime.store

    def active_resource_id(self):
        return self.runtime.character["id"]

    def control_spec(self):
        return CARD_EDIT.model_copy(deep=True)

    def fields(self):
        return [field.model_copy(deep=True) for field in _FIELDS]

    def snapshot(self, resource_id: str) -> ResourceSnapshot:
        state = self.store.character_edit_state(resource_id)
        card = self.store.persona_defaults(state.card)
        return ResourceSnapshot(
            resource_id=resource_id, title=card["name"] if _creative_value(card["name"]) else self.meta.name,
            revision=state.revision,
            values=_values(card), expires_at=state.expires_at,
        )

    def _revision(self, row, current_revision):
        before, after = row["before_config"], row["after_config"]
        changes = _changes(self.store.persona_defaults(before), self.store.persona_defaults(after))
        safe = _protected(before) == _protected(after)
        if not safe:
            changes.append(ResourceChange(path="protected", label="其他角色资料", before=None, after="已修改"))
        undoable = safe and row["revision"] == current_revision and row["origin"] not in ("undo", "expired")
        if undoable:
            undoable = bool(_changes(
                self.store.persona_defaults(self._persistent_before(row)), self.store.persona_defaults(after),
            ))
        return ResourceRevision(
            revision=row["revision"], previous_revision=row["previous_revision"], created_at=row["created_at"],
            origin=row["origin"], changes=changes, proposal_id=row["proposal_id"], expires_at=row["expires_at"],
            can_undo=undoable,
        )

    def history(self, resource_id: str) -> list[ResourceRevision]:
        state = self.store.character_edit_state(resource_id)
        return [self._revision(row, state.revision) for row in self.store.character_edits(resource_id)]

    def _persistent_before(self, row):
        previous = self.store.character_edits(row["character_id"], revision=row["previous_revision"])
        # A permanent edit superseding an override restores the old base, never the expired overlay.
        if previous and previous[0]["expires_at"] is not None:
            row = previous[0]
        result = dict(row["before_config"])
        result.pop("display_name", None)
        return result

    def _undo(self, state, revision):
        rows = self.store.character_edits(state.card["id"], revision=revision)
        if not rows or not self._revision(rows[0], state.revision).can_undo:
            raise CharacterConflict("只能撤销当前可编辑的最新修订")
        return self._persistent_before(rows[0])

    def _prepare(self, state, patch, undo_revision, duration_minutes):
        if undo_revision:
            if patch or duration_minutes is not None:
                raise ValueError("撤销不能附带其他改动")
            card = self._undo(state, undo_revision)
        else:
            if duration_minutes is not None:
                if type(duration_minutes) is not int or not 1 <= duration_minutes <= 10080:
                    raise ValueError("请指定有效的临时覆盖时长")
                if state.expires_at is not None:
                    raise CharacterConflict("已有临时覆盖，请先撤销或等待到期")
            card = _patch(self.store.persona_defaults(state.base), patch)
        validated = self.editor.validate(card, state.base)
        if _protected(validated) != _protected(state.base):
            raise ValueError("本次修改涉及受保护资料，请在角色工作室核对")
        changes = _changes(self.store.persona_defaults(state.card), self.store.persona_defaults(validated))
        if not changes:
            raise ValueError("修改前后相同，无需保存")
        if not undo_revision and any(change.path not in patch for change in changes):
            raise CharacterConflict("此次修改会影响范围外的临时设定，请先撤销或等待到期")
        impacts = ["保存后当前角色的旧任务授权失效，需重新核验。"]
        if self.store.character_operations_bound(card["id"]):
            impacts.append("将停用已绑定该角色的自主运营，撤销或到期不会自动重启。")
        if getattr(getattr(self.runtime, "live", None), "state", "stopped") != "stopped":
            impacts.append("将清空当前直播待播队列并重建直播会话。")
        if duration_minutes is not None:
            impacts.append(f"{duration_minutes} 分钟后恢复原卡，再次撤销旧授权并停用届时绑定的运营。")
        elif state.expires_at is not None:
            impacts.append("本次保存将结束当前临时覆盖。")
        return validated, ResourcePlan(changes=changes, impacts=impacts)

    def preview(self, resource_id: str, patch: dict, *, undo_revision="", duration_minutes=None) -> ResourcePlan:
        state = self.store.character_edit_state(resource_id)
        return self._prepare(state, patch, undo_revision, duration_minutes)[1]

    async def apply(
        self, resource_id: str, patch: dict, *, expected_revision: str, undo_revision: str = "",
        duration_minutes: int | None = None, proposal_id: str, verify: Callable[[], None],
    ) -> ResourceRevision:
        if not proposal_id:
            raise ValueError("缺少修改提案")
        async with self.editor.lock:
            state = self.store.character_edit_state(resource_id)
            existing = self.store.character_edits(resource_id, proposal_id=proposal_id)
            if existing:
                return self._revision(existing[0], state.revision)
            if state.revision != expected_revision or resource_id != self.active_resource_id():
                raise CharacterConflict("当前角色或修订已变化，请重新预览")
            validated, _ = self._prepare(state, patch, undo_revision, duration_minutes)
            updated = await self.editor.commit(
                state, validated, verify=verify, proposal_id=proposal_id,
                origin="undo" if undo_revision else "resource", from_base=True,
                expires_at=time.time() + duration_minutes * 60 if duration_minutes is not None else None,
            )
            row, = self.store.character_edits(resource_id, proposal_id=proposal_id)
            return self._revision(row, updated.revision)

    async def expire(self):
        await self.editor.expire()
