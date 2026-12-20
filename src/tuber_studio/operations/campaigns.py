"""Account-unique platform activity decisions and receipt settlement."""

from __future__ import annotations

import time

from pydantic import Field, StrictBool

from ..core.campaigns import CampaignChannel, CampaignOffer, CampaignReceipt
from ..core.errors import SendLimitReached
from ..core.models import StrictModel, content_hash
from ..core.store import dump
from ..persona.memory.observations import observation_policy
from .channels.dynamics.campaign_draft import save_reflection


class CampaignDecision(StrictModel):
    participate: StrictBool
    reason: str = Field(min_length=1, max_length=200)
    reflection: str = Field(default="", max_length=400)


def restriction(offer):
    if offer.expires_at is not None and offer.expires_at <= time.time():
        return "活动已过期"
    if offer.access != "free":
        return {
            "paid": "涉及付费，须先询问号主",
            "disclosure": "涉及隐私披露，须先询问号主",
            "new_grant": "需要新增授权，须先询问号主",
            "unverified": "尚未核实活动条款和入口",
        }[offer.access]
    if not offer.expires_at:
        return "活动有效期未经核验"
    if not offer.authorized:
        return "未取得当前账号参与许可"
    if offer.transport == "unavailable":
        return "渠道尚无可核验的参与方式"
    return ""


class CampaignService:
    def __init__(self, runtime, channels, observations):
        self.runtime, self.store = runtime, runtime.store
        self.channels, self.observations = channels, observations
        self._active = set()
        self.store.execute("""
            CREATE TABLE IF NOT EXISTS platform_campaigns(
                id TEXT PRIMARY KEY, account_id TEXT NOT NULL, character_id TEXT NOT NULL,
                channel TEXT NOT NULL, campaign_key TEXT NOT NULL, offer TEXT NOT NULL,
                status TEXT NOT NULL, reason TEXT, token TEXT, draft_id INTEGER,
                created_at REAL NOT NULL, updated_at REAL NOT NULL,
                UNIQUE(account_id,channel,campaign_key))
        """)

    def scope(self):
        browsing = getattr(self.runtime, "browsing", None)
        account = getattr(browsing, "account", None)
        if not account and callable(history := getattr(getattr(browsing, "discovery", None), "history_scope", None)):
            account = history()[0]
        return self.runtime.character["id"], str(account or "")

    def rows(self):
        character, account = self.scope()
        return self.store.all(
            "SELECT id,channel,status,reason,draft_id,created_at,updated_at,"
            "json_extract(offer,'$.title') AS title,json_extract(offer,'$.expires_at') AS expires_at,"
            "json_extract(offer,'$.transport') AS transport FROM platform_campaigns "
            "WHERE character_id=? AND account_id=? ORDER BY updated_at DESC LIMIT 100", (character, account),
        ) if account else []

    async def _offers(self, channel, account):
        async def collect():
            plugin = self.channels.get(channel)
            if not isinstance(plugin, CampaignChannel):
                raise ValueError("缺少活动渠道协议")
            values = await plugin.campaign_offers(account)
            offers = [CampaignOffer.model_validate(value) for value in values]
            if any(offer.account_id != account for offer in offers):
                raise ValueError("活动账号不匹配")
            return offers
        result = await self.channels.arun_isolated(channel, collect, timeout_seconds=4)
        return result.result if result.ok else []

    async def discover(self, character, account):
        if not account or not character or (character, account) != self.scope():
            return []
        found = []
        for meta in self.channels.list_meta():
            if "platform_campaigns" not in meta.capabilities or not self.channels.is_enabled(meta.id):
                continue
            for offer in await self._offers(meta.id, account):
                if (character, account) != self.scope() or not self.channels.is_enabled(meta.id):
                    return []
                identity = content_hash([account, meta.id, offer.key])
                now = time.time()
                block = restriction(offer)
                self.store.execute(
                    "INSERT INTO platform_campaigns(id,account_id,character_id,channel,campaign_key,offer,"
                    "status,reason,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(id) DO UPDATE SET offer=excluded.offer,status=excluded.status,"
                    "reason=excluded.reason,updated_at=excluded.updated_at "
                    "WHERE platform_campaigns.status IN ('blocked','available') "
                    "AND platform_campaigns.character_id=excluded.character_id "
                    "AND (platform_campaigns.offer<>excluded.offer OR platform_campaigns.status<>excluded.status)",
                    (identity, account, character, meta.id, offer.key, offer.model_dump_json(),
                     "blocked" if block else "available", block, now, now),
                )
                if item := self.store.one(
                    "SELECT id,created_at FROM platform_campaigns WHERE id=? AND character_id=?", (identity, character)
                ):
                    found.append(item | {"title": offer.title})
        return found

    async def consume(self, event):
        identity = event.payload["campaign_id"]
        item = self._get(identity)
        if item["status"] != "available" or event.event_id != self._event_id(item):
            return
        await self.process(identity)
        item = self._get(identity)
        if item["status"] == "available" and event.event_id == self._event_id(item):
            raise ValueError("活动暂缓，保留当前决策事件")

    def _event_id(self, item):
        return content_hash([item["id"], item["updated_at"], self.runtime.browsing.operations.policy()["epoch"]])

    def _get(self, identity):
        character, account = self.scope()
        item = self.store.one(
            "SELECT * FROM platform_campaigns WHERE id=? AND character_id=? AND account_id=?",
            (identity, character, account),
        )
        if not item or not account:
            raise ValueError("找不到当前账号和角色的活动")
        return item

    def _save(self, item, status, reason, *, draft_id=None):
        self.store.execute(
            "UPDATE platform_campaigns SET status=?,reason=?,draft_id=COALESCE(?,draft_id),updated_at=? "
            "WHERE id=? AND (? IS NULL OR (status='available' AND offer=? AND token IS NULL))",
            (status, reason, draft_id, time.time(), item["id"],
             item["offer"] if status in {"blocked", "declined", "failed"} else None, item["offer"]),
        )

    def _enabled(self, channel):
        return (observation_policy(self.store).enabled and self.observations.is_enabled("platform_campaigns")
                and self.channels.is_enabled(channel))

    def pending(self):
        character, account = self.scope()
        if not account or not self.runtime.browsing.operations.accepting_work:
            return None
        try:
            self.runtime.browsing.operations.assert_allowed(
                automatic=True, channel="campaign", account_id=account, character=self.runtime.character,
            )
        except ValueError:
            return None
        rows = self.store.all(
            "SELECT * FROM platform_campaigns WHERE account_id=? AND character_id=? AND status='available' "
            "ORDER BY updated_at,id", (account, character),
        )
        for row in rows:
            if self._enabled(row["channel"]):
                return row | {"event_id": self._event_id(row)}

    async def _decide(self, offer):
        character = self.runtime.character
        messages = [
            {"role": "system", "content": "根据自己的兴趣决定是否参加已核实的免费活动。想公开分享时写简短感想，只用公开信息。"},
            {"role": "user", "content": dump({"角色": character.get("name"), "活动": offer.title,
                                              "可写待审感想": offer.public_reflection})},
        ]
        async with self.runtime.offline_generation("background"):
            data = await self.runtime.operation_llm.generate_json(
                messages, CampaignDecision.model_json_schema(), max_tokens=640,
            )
        return CampaignDecision.model_validate(data)

    async def process(self, identity):
        item = self._get(identity)
        if item["status"] != "available" or identity in self._active:
            return
        self._active.add(identity)
        try:
            await self._participate(item)
        finally:
            self._active.discard(identity)

    async def _participate(self, item):
        runtime = self.runtime
        ops = runtime.browsing.operations
        channel, account = item["channel"], item["account_id"]
        offer = CampaignOffer.model_validate_json(item["offer"])
        epoch, char = ops.policy()["epoch"], runtime.character
        plugin = self.channels.get(channel)
        generation = self.channels.generation(channel)
        token = None
        limited = False

        def permitted():
            if (not self._enabled(channel) or self.channels.generation(channel) != generation
                    or self.channels.get(channel) is not plugin or restriction(offer)
                    or self.scope() != (item["character_id"], account)):
                return False
            try:
                ops.assert_allowed(automatic=True, channel="campaign", account_id=account, character=char, epoch=epoch)
            except ValueError:
                return False
            return True

        if not permitted():
            if reason := restriction(offer):
                self._save(item, "blocked", reason)
            return
        choice = await self._decide(offer)
        if not permitted():
            return
        if not choice.participate:
            self._save(item, "declined", choice.reason)
            return
        if offer not in await self._offers(channel, account):
            self._save(item, "blocked", "活动条件已变化或无法复核")
            return

        def claim(attempt):
            if not self.store.db.execute(
                "UPDATE platform_campaigns SET status='uncertain',token=?,reason=?,updated_at=? "
                "WHERE id=? AND status='available' AND offer=?",
                (attempt, "已预约提交，仅核对原结果", time.time(), item["id"], item["offer"]),
            ).rowcount:
                raise ValueError("活动已处理或发生变化")

        def before_send():
            nonlocal token, limited
            if token or not permitted():
                raise ValueError("未获准提交该活动")
            try:
                token = ops.reserve(
                    account, char, "campaign:" + item["id"], "campaign", automatic=True, epoch=epoch,
                    binding=offer.model_dump(), admission_hook=claim,
                )
            except SendLimitReached:
                limited = True
                raise

        async def send():
            result = await plugin.participate(offer, before_send=before_send)
            return CampaignReceipt.model_validate(result)

        result = None
        try:
            outcome = await self.channels.arun_isolated(channel, send, timeout_seconds=25)
            if outcome.ok:
                result = outcome.result
        finally:
            if token:
                confirmed = result and result.status == "confirmed" and result.receipt_id
                status = "published" if confirmed else "rejected" if result and result.status == "rejected" else "uncertain"
                ops.finish(token, status, receipt=result.model_dump() if result else None)
        if not token:
            self._save(item, "failed", "已达账号发送频率上限，未参与" if limited else "渠道未开始提交，请核验活动入口和授权")
            return
        if status != "published":
            self._save(item, status, "只核对原提交" if status == "uncertain" else "平台拒绝参与")
            return
        self._save(item, "confirmed", choice.reason)
        if offer.public_reflection and choice.reflection and permitted():
            draft = save_reflection(runtime.browsing.dynamics, char, account, item["id"], offer.title, choice.reflection)
            self._save(item, "confirmed", choice.reason, draft_id=draft)

    async def reconcile(self, identity):
        item = self._get(identity)
        channel = item["channel"]
        if item["status"] != "uncertain" or not self._enabled(channel):
            raise ValueError("当前活动不支持核对")
        offer = CampaignOffer.model_validate_json(item["offer"])
        ops = self.runtime.browsing.operations
        attempt = ops.get_attempt(item["token"])
        if attempt["status"] == "published" or attempt.get("resolved_status") == "published":
            self._save(item, "confirmed", "已核对原回执")
            return
        if attempt["status"] != "uncertain":
            raise ValueError("提交尚在处理或已结束")

        async def read():
            return CampaignReceipt.model_validate(await self.channels.get(channel).reconcile_campaign(offer))

        outcome = await self.channels.arun_isolated(channel, read, timeout_seconds=15)
        if (outcome.ok and outcome.result.status == "confirmed" and outcome.result.receipt_id
                and self._get(identity)["status"] == "uncertain" and self._enabled(channel)):
            ops.reconcile_attempt(item["token"], account_id=offer.account_id, binding=offer.model_dump(),
                                  receipt=outcome.result.model_dump())
            self._save(item, "confirmed", "已核对原回执")
