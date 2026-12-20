"""Official article adapter. Signing and account proofs belong to the authorized Open Platform client."""

from html import escape
from urllib.parse import urlsplit

from ....core.articles import ArticleReceipt
from ....core.plugins import PluginMeta


def render(body, urls):
    def paragraph(text):
        return "<p>" + escape(text).replace("\n", "<br>") + "</p>"

    pieces = []
    for section in body.sections:
        if section.heading:
            pieces.append("<h2>" + escape(section.heading) + "</h2>")
        pieces.append(paragraph(section.text))
        if section.code:
            pieces.append("<pre>" + escape(section.code) + "</pre>")
        if section.diagram:
            pieces.append(paragraph(" → ".join(section.diagram)))
        if section.image:
            pieces.append(
                '<figure class="img-box" contenteditable="false"><img src="'
                + escape(urls[section.image], quote=True)
                + '"><figcaption class="caption">'
                + escape(section.caption)
                + "</figcaption></figure>"
            )
        elif section.caption:
            pieces.append(paragraph(section.caption))
    return "".join(pieces + [paragraph(s) for s in body.citations])


class OfficialArticles:
    meta = PluginMeta(
        id="bilibili_article",
        domain="article_publisher",
        name="B 站开放平台专栏",
        capabilities=["article", "article_images", "collection", "review", "feedback"],
    )

    def __init__(self, client_provider):
        self.client_provider = client_provider

    def blocked(self, account, body):
        client = self.client_provider()
        if not account or not client or client.account_id != account or "ATC_BASE" not in client.scopes:
            return "需为当前账号接入开放平台并授予 ATC_BASE 专栏权限"
        if not getattr(client, "supports_ai_declaration", False):
            return "当前开放平台客户端尚未核实专栏 AI 创作声明能力"
        if body is not None:
            if len(body.title) > 40 or len(body.summary.strip()) < 200:
                return "标题最多 40 字，摘要至少 200 字"
            if body.category not in client.article_categories:
                return "请选择已核实的子分类"
            if body.collection and body.collection not in client.article_collections:
                return "文集不属于当前账号"
            count = sum(len(s.text.strip()) for s in body.sections)
            if count > 40000 or (count < 200 and sum(bool(s.image) for s in body.sections) < 3):
                return "正文需 200 至 40000 字，短稿至少配三幅图"
        return ""

    async def submit(self, account, key, body, images, guard):
        client = self.client_provider()

        def verify():
            guard()
            if self.client_provider() is not client or self.blocked(account, body):
                raise ValueError("专栏授权已变化")

        urls = {}
        for source, data in images.items():
            verify()
            url = await client.upload_article_image(data)
            if urlsplit(url).scheme != "https" or not urlsplit(url).hostname:
                raise ValueError("平台图片回执无效")
            urls[source] = url
        payload = {
            "title": body.title,
            "summary": body.summary,
            "category": body.category,
            "content": render(body, urls),
            "template_id": 4 if body.cover else 5,
        }
        if body.collection:
            payload["list_id"] = body.collection
        if body.cover:
            payload["image_urls"] = urls[body.cover]
        verify()
        # The client must attach the confirmed declaration and sign the final payload for this account.
        result = await client.add_article(payload, ai_generated=True, request_key=key, before_send=verify)
        if result.get("code") == 0 and str((result.get("data") or {}).get("id", "")).isdigit():
            return ArticleReceipt(state="submitted", account_id=account, article_id=str(result["data"]["id"]))
        return ArticleReceipt(state="unknown", account_id=account, reason="没有取得有效的专栏编号，须核对")

    async def reconcile(self, account, key, article_id, cursor):
        client = self.client_provider()
        if not client or client.account_id != account or "ATC_BASE" not in client.scopes:
            raise ValueError("无法核对原作者")
        raw = await client.read_article_status(request_key=key, article_id=article_id, cursor=cursor)
        return ArticleReceipt.model_validate(raw)
