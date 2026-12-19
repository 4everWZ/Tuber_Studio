"""Append-only item changes with periodic, recoverable checkpoints."""

from uuid import uuid4

from ...core.models import content_hash
from .models import ASSETS, SOCKETS, HomeAction, HomeItem, HomeReceipt, HomeRoom


class HomeConflict(ValueError):
    pass


def initial_room(character_id):
    return HomeRoom(character_id=character_id, revision=0, items=[
        HomeItem(id=asset, asset=asset, slot=slot, turn=0, lit=asset == "lamp")
        for asset, slot in (("lamp", "window"), ("plant", "desk"), ("radio", "shelf"))
    ])


def item_for(room, item_id):
    item = next((i for i in room.items if i.id == item_id), None)
    if item is None:
        raise ValueError("找不到房间物品")
    return item


def validate_slot(room, asset_id, slot, item_id=""):
    if not slot:
        return
    if asset_id not in ASSETS or slot not in ASSETS[asset_id].sockets:
        raise ValueError("物品与位置不兼容")
    if any(i.id != item_id and i.slot == slot for i in room.items):
        raise HomeConflict("位置已被占用，请先移走原物品")


def position(item):
    return SOCKETS[item.slot].label if item.slot else "收纳箱"


def describe(item):
    return f"{position(item)} · {item.turn}°" + (" · 固定" if item.locked_until is not None else "")


def normalize(room, now):
    for item in room.items:
        if item.locked_until and item.locked_until <= now:
            item.locked_until = None
    return room


class HomeLedger:
    def __init__(self, store):
        self.store = store
        store.db.executescript("""
            CREATE TABLE IF NOT EXISTS home_changes(
                character_id TEXT NOT NULL, revision INTEGER NOT NULL, operation_id TEXT NOT NULL,
                fingerprint TEXT NOT NULL, origin TEXT NOT NULL, kind TEXT NOT NULL,
                previous TEXT, item TEXT NOT NULL, receipt TEXT NOT NULL, created_at REAL NOT NULL,
                PRIMARY KEY(character_id,revision), UNIQUE(character_id,operation_id));
            CREATE TABLE IF NOT EXISTS home_snapshots(
                character_id TEXT NOT NULL, revision INTEGER NOT NULL, room TEXT NOT NULL,
                PRIMARY KEY(character_id,revision));
            CREATE TABLE IF NOT EXISTS home_frame_cache(
                character_id TEXT NOT NULL, scope TEXT PRIMARY KEY, artifact_id TEXT NOT NULL,
                version TEXT NOT NULL, png BLOB NOT NULL);
        """)

    def load(self, cid, now):
        snap = self.store.one("SELECT room FROM home_snapshots WHERE character_id=? ORDER BY revision DESC LIMIT 1",
                              (cid,))
        room = HomeRoom.model_validate_json(snap["room"]) if snap else initial_room(cid)
        items = {i.id: i for i in room.items}
        for row in self.store.all(
            "SELECT revision,item FROM home_changes WHERE character_id=? AND revision>? ORDER BY revision",
            (cid, room.revision),
        ):
            item = HomeItem.model_validate_json(row["item"])
            items[item.id] = item
            room.revision = row["revision"]
        room.items = list(items.values())
        return normalize(room, now)

    def history(self, cid, *, resource=False):
        suffix = "AND origin='resource' ORDER BY revision DESC" if resource else "ORDER BY revision DESC LIMIT 6"
        return self.store.all("SELECT * FROM home_changes WHERE character_id=? " + suffix, (cid,))

    def undo_entry(self, room):
        row = self.store.one(
            """SELECT * FROM home_changes WHERE character_id=?
               AND kind IN ('place','lock','light','undo','unlock','consider') ORDER BY revision DESC LIMIT 1""",
            (room.character_id,),
        )
        if not row or row["kind"] in ("undo", "unlock"):
            return None
        return row

    def replay(self, action, origin):
        prior = self.store.one("SELECT fingerprint,receipt FROM home_changes WHERE character_id=? AND operation_id=?",
                               (action.character_id, action.operation_id))
        if prior:
            if prior["fingerprint"] != content_hash([origin, action.model_dump()]):
                raise HomeConflict("该操作编号已用于其他请求")
            return HomeReceipt.model_validate_json(prior["receipt"])
        return None

    def record(self, action: HomeAction, origin, now, room, old, item, summary):
        revision = room.revision + 1
        self.store.db.execute("DELETE FROM home_frame_cache WHERE character_id=?", (room.character_id,))
        receipt = HomeReceipt(operation_id=action.operation_id, revision=revision, item_id=item.id, summary=summary)
        self.store.db.execute("INSERT INTO home_changes VALUES(?,?,?,?,?,?,?,?,?,?)", (
            room.character_id, revision, action.operation_id, content_hash([origin, action.model_dump()]),
            origin, action.kind, old.model_dump_json() if old else None, item.model_dump_json(),
            receipt.model_dump_json(), now,
        ))
        if revision % 16 == 0:
            room.revision = revision
            self.store.db.execute("INSERT INTO home_snapshots VALUES(?,?,?)",
                                  (room.character_id, revision, room.model_dump_json()))
        return receipt

    def transition(self, room, action, now, decision=None):
        kind = action.kind
        if kind == "gift":
            asset = ASSETS.get(action.target)
            if not asset:
                raise ValueError("请选择可赠送的内置物品")
            validate_slot(room, asset.id, action.slot)
            item = HomeItem(id=uuid4().hex, asset=asset.id, slot="", turn=0, lit=asset.light,
                            donor="号主", story=action.story.strip(), suggestion=action.slot)
            room.items.append(item)
            return None, item, f"收到{asset.label}，等待布置"
        if kind == "undo":
            row = self.undo_entry(room)
            if not row or str(row["revision"]) != action.target:
                raise HomeConflict("当前没有可撤销的这次布置")
            previous = HomeItem.model_validate_json(row["previous"])
            item = item_for(room, previous.id)
        else:
            item = item_for(room, action.target)
        old = item.model_copy(deep=True)
        asset = ASSETS.get(item.asset)
        label = asset.label if asset else "缺失素材"
        if kind == "grant":
            item.grants = action.grants
            detail = "更新用途许可"
        elif kind == "unlock":
            if item.locked_until is None:
                raise HomeConflict("物品未固定或固定已到期")
            item.locked_until = None
            detail = "解除固定"
        elif kind == "light":
            if not asset or not asset.light:
                raise ValueError("这件物品没有灯光")
            item.lit = not item.lit
            detail = "开灯" if item.lit else "关灯"
        elif kind == "undo":
            # Rewind only the layout. Permission changes made since then stay effective.
            if row["kind"] == "light":
                item.lit = previous.lit
            else:
                validate_slot(room, item.asset, previous.slot, item.id)
                item.slot, item.turn = previous.slot, previous.turn
                if row["kind"] == "lock":
                    item.locked_until = previous.locked_until
                    normalize(room, now)
            detail = "撤销布置"
        else:
            if item.locked_until is not None and kind != "lock":
                raise HomeConflict("位置已固定，需由号主先解除固定")
            slot = decision.slot if decision else action.slot
            validate_slot(room, item.asset, slot, item.id)
            if kind == "suggest":
                item.suggestion = slot
                detail = "已提出布置建议"
            else:
                if kind == "lock":
                    if not slot:
                        raise ValueError("请选择要固定的位置")
                    item.locked_until = now + action.duration_minutes * 60 if action.duration_minutes else 0
                item.slot, item.turn = slot, decision.turn if decision else action.turn
                item.suggestion = None
                detail = describe(item)
        if old == item and kind != "consider":
            raise ValueError("物品没有变化")
        return old, item, f"{label} · {detail}"
