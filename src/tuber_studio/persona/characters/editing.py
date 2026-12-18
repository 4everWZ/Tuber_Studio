"""Shared character validation, commit and active-session refresh for all editors."""

import asyncio
import logging
from collections.abc import Awaitable, Callable

from ...core.store import CharacterConflict, character_card, validate_character_edit
from ...infra.platforms.bilibili.account import space_uid

logger = logging.getLogger(__name__)


class CharacterInputError(ValueError):
    def __init__(self, field, message):
        self.field = field
        super().__init__(message)


class CharacterEditor:
    def __init__(self, runtime):
        self.runtime = runtime
        self.store = runtime.store
        self.lock = asyncio.Lock()
        self.on_change: Callable[[str], Awaitable[None]] | None = None

    def read(self, character_id):
        state = self.store.character_edit_state(character_id)
        return character_card(self.store.web_character(self.store.persona_defaults(state.card))), state.web_revision

    async def _owner(self, owner, previous):
        account = owner.get("uid") if isinstance(owner, dict) else owner
        if not isinstance(account, str) or len(account) > 2048:
            raise ValueError("请输入 B 站 UID 或个人空间链接")
        uid = space_uid(account)
        if owner == previous:
            return previous
        if isinstance(previous, dict) and uid == previous.get("uid"):
            verified = dict(previous)
        else:
            verified = (await self.runtime.account.owner_profile(uid)).model_dump()
        alt_uids = owner.get("alt_uids") if isinstance(owner, dict) else None
        if alt_uids is not None:
            verified["alt_uids"] = alt_uids
        else:
            verified.pop("alt_uids", None)
        return verified

    def validate(self, card, current):
        result = validate_character_edit(card, current)
        try:
            self.runtime.settings.voice(result["voice_profile"])
        except ValueError as error:
            raise CharacterInputError("voice_profile", str(error)) from error
        if not self.runtime.settings.assets(result):
            raise CharacterInputError("avatar_manifest", "素材清单无效或为空")
        return result

    async def save_manual(self, character_id, data, expected_revision=None, *, verify=None):
        async with self.lock:
            state = self.store.character_edit_state(character_id)
            if expected_revision is not None and expected_revision != state.web_revision:
                raise CharacterConflict("角色卡已修改，请重新读取后再保存")
            card = character_card(data)
            card["id"] = character_id
            if "display_name" in card and card["display_name"] is None:
                card["display_name"] = ""
            if isinstance(card.get("name"), str):
                card["name"] = card["name"].strip()
            previous = state.card.get("bilibili_owner")
            owner = card.get("bilibili_owner", previous)
            if owner is not None:
                try:
                    card["bilibili_owner"] = await self._owner(owner, previous)
                except ValueError as error:
                    raise CharacterInputError("bilibili_owner", str(error)) from error
            await self.commit(state, self.validate(card, state.card), expected_web_revision=state.web_revision, verify=verify)
            return self.read(character_id)

    async def commit(self, state, validated, *, verify=None, **options):
        with self.store._lock:
            if verify is not None:
                verify()
            self.store.replace_character(validated, expected_revision=state.revision, **options)
            updated = self.store.character_edit_state(validated["id"])
        if state.card.get("_edit_identity") != updated.card.get("_edit_identity"):
            await self._refresh(updated.card)
        if not options.get("proposal_id") and state.web_revision != updated.web_revision:
            await self._notify(updated.card["id"])
        return updated

    async def _notify(self, character_id):
        if self.on_change:
            try:
                await self.on_change(character_id)
            except Exception:
                logger.exception("角色修订已保存，工作台同步通知失败")

    async def _refresh(self, card):
        active = self.runtime.character
        if (active["id"], active["version"]) == (card["id"], card["version"]):
            await self.runtime.activate(card["id"])

    async def expire(self):
        async with self.lock:
            expired = self.store.expire_character_edits()
            if expired:
                active = self.runtime.character
                if (active["id"], active["version"]) in expired:
                    await self._refresh(active)
                for character_id in {key[0] for key in expired}:
                    await self._notify(character_id)


def character_editor(runtime):
    if not hasattr(runtime, "character_editor"):
        runtime.character_editor = CharacterEditor(runtime)
    return runtime.character_editor
