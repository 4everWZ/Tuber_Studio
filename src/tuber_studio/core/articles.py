"""Versioned, platform-neutral public article and channel receipt contracts."""

from typing import Literal, Protocol

from pydantic import Field, model_validator

from .models import StrictModel
from .plugins import PluginMeta


class Section(StrictModel):
    heading: str = Field(max_length=120)
    text: str = Field(min_length=1, max_length=20000)
    code: str = Field(default="", max_length=6000)
    diagram: list[str] = Field(default_factory=list, max_length=24)
    caption: str = Field(default="", max_length=160)
    image: str = Field(default="", max_length=100)

    @model_validator(mode="after")
    def validate_lines(self):
        if not self.text.strip() or any(not s.strip() or len(s) > 100 for s in self.diagram):
            raise ValueError("章节正文不能为空，图示的每个节点应简明可读")
        return self


class Article(StrictModel):
    title: str = Field(min_length=1, max_length=120)
    summary: str = Field(default="", max_length=1000)
    sections: list[Section] = Field(min_length=1, max_length=80)
    citations: list[str] = Field(default_factory=list, max_length=40)
    series: str = Field(default="", max_length=100)
    cover: str = Field(default="", max_length=100)
    category: int = Field(default=0, ge=0)
    collection: int = Field(default=0, ge=0)

    @model_validator(mode="after")
    def validate_document(self):
        if not self.title.strip() or any(len(s) > 1000 for s in self.citations):
            raise ValueError("请填写标题并检查引用长度")
        return self

    def texts(self):
        yield from (self.title, self.summary, self.series, *self.citations)
        for part in self.sections:
            yield from (part.heading, part.text, part.code, part.caption, *part.diagram)


class ArticleEvent(StrictModel):
    event_id: str = Field(min_length=1, max_length=120)
    resource: Literal["article"]
    article_id: str
    author_id: str
    kind: Literal["comment", "reply", "mention"]
    root_id: str = Field(min_length=1, max_length=120)
    parent_id: str = Field(default="", max_length=120)
    text: str = Field(max_length=4000)
    occurred_at: float = Field(ge=0)


class ArticleReceipt(StrictModel):
    state: Literal["submitted", "reviewing", "rejected", "visible", "unknown"]
    article_id: str = Field(default="", max_length=120)
    account_id: str
    reason: str = Field(default="", max_length=400)
    metrics: dict[str, int] = Field(default_factory=dict)
    events: list[ArticleEvent] = Field(default_factory=list)
    cursor: str = Field(default="", max_length=500)


class ArticlePublisher(Protocol):
    meta: PluginMeta

    def blocked(self, account: str, body: Article | None) -> str: ...
    async def submit(
        self, account: str, key: str, body: Article, images: dict[str, bytes], guard
    ) -> ArticleReceipt: ...
    async def reconcile(self, account: str, key: str, article_id: str, cursor: str) -> ArticleReceipt: ...
