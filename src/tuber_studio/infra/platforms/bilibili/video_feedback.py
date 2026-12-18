"""Use the existing anonymous author-and-receipt verification before accepting any statistics."""

from ....core.plugins import PluginMeta
from ....core.video_creation import AudienceSample
from .video_upload import verify_bilibili_video_publication, video_receipt_ids


class PublicVideoFeedback:
    meta = PluginMeta(
        id="public_video_stats",
        domain="video_feedback",
        name="公开稿件数据",
        description="核对 B 站投稿编号与作者，读取实际返回的累计指标及已收录的公开评论。",
    )

    def __init__(self, store):
        self.store = store

    def supports(self, job):
        return bool(video_receipt_ids(job.get("receipt")))

    async def collect(self, job):
        receipt = job["receipt"]
        result = await verify_bilibili_video_publication(receipt, job["account_id"], include_stats=True)
        return self.readback(job, result)

    def readback(self, job, result):
        receipt = job["receipt"]
        if result["state"] != "public_visible":
            raise ValueError("公开稿件或作者未核实")
        ids = result["ids"]
        comments = []
        if bvid := ids.get("bvid"):
            rows = self.store.all(
                "SELECT content FROM comments WHERE video_id=? AND platform=? AND platform_user_id<>? "
                "AND content IS NOT NULL ORDER BY imported_at DESC,id DESC LIMIT 12",
                (bvid, "bilibili", job["account_id"]),
            )
            comments = list(dict.fromkeys(r["content"].strip()[:300] for r in rows if r["content"].strip()))
        supplied = video_receipt_ids(receipt)
        return AudienceSample(
            platform_id=str(supplied.get("bvid") or supplied["aid"]),
            metrics=result["metrics"],
            comments=comments,
        )
