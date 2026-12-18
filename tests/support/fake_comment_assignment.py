"""Local-only comment delivery fixtures shared by API and browser checks."""

from uuid import uuid4

from tests.support.fake_bilibili import BV, ControlledPlatform
from tuber_studio.agent.chat.models import ChatTurn
from tuber_studio.core.store import editable_character


class Channel(ControlledPlatform):
    transport = "http_api"
    confirmed = True
    reads = 0

    def resolve_comment_transport(self, *, has_image=False):
        return self.transport

    async def public_profile(self, uid):
        return {"uid": uid, "name": {"20": "号主", "21": "分身"}[uid]}

    async def read_video_thread(self, target):
        return {"source": {"comment_id": target["parent"], "author_uid": "33", "author_name": "阿鱼",
                           "text": "盐水可以让鸡蛋浮起来吗？"}, "items": []}

    async def reconcile_publication(self, target, *, author_uid, text, started_at, receipt=None):
        self.reads += 1
        if not self.confirmed:
            return {"status": "not_found"}
        uids = [item["uid"] for item in target["mentions"]]
        return {"status": "visible", "receipt": {
            "rpid": "900", "mention_uids": uids, "mention_status": "verified",
        }}


def bind_studio(state, adapter, monkeypatch):
    state.browsing.read_interval = 0
    state.store.replace_character(editable_character(state.runtime.character) | {
        "bilibili_owner": {"uid": "20", "name": "号主", "alt_uids": ["21"]},
    })
    state.bilibili_account.credentials = {"sessdata": "test", "csrf": "test"}
    monkeypatch.setattr(state.bilibili_account, "display_account_id", lambda: adapter.account)
    monkeypatch.setattr(state.bilibili_account, "account_id", adapter.self_uid)


def owner_message(message):
    turn = ChatTurn(request_id=uuid4(), message=message)
    turn._owner_authorized = lambda: True
    return turn


def order(suffix="，顺便 @我", resource=BV):
    return owner_message(f"替我去 {resource} 下面发条评论「鸡蛋浮上来了！」{suffix}")
