"""Durable scoped illustration decisions and PNGs for operations drafts."""
import asyncio
import hashlib
import json
import time
from typing import Any, Literal
from uuid import uuid4

import httpx
from pydantic import Field

from ....core.models import StrictModel
from ....core.store import dump
from ....infra.inference.http_api import InferenceBudgetExceeded
from ....infra.inference.responses_provider import ResponsesClient
from ....infra.platforms.bilibili.account import account_comment_capabilities
from ....persona.assets.gallery_search import model_fields, shortlist
from ....persona.assets.workstation_images import (
    ImageBrief,
    gateway,
    gateway_base,
    image_payload,
    result_png,
    submit,
)
from ....persona.characters.embodiment import EmbodimentService
from ....persona.characters.references import resolve_reference
from ...kernel.overrides import effective_illustration_policy
from .capabilities import comment_attachment_allowed, is_animated_image, video_top_level_images

_DEFAULT_RESOLVE_REFERENCE = resolve_reference

MAX_IMAGE_MATERIAL_BYTES = 256 * 1024


def _trim_utf8(text: str, max_bytes: int) -> str:
    if len(text.encode("utf-8")) <= max_bytes:
        return text
    if max_bytes <= 24:
        return text.encode("utf-8")[: max(0, max_bytes)].decode("utf-8", errors="ignore")
    marker = "\n…(已压缩)…\n"
    usable = max(16, max_bytes - len(marker.encode("utf-8")))
    head_bytes = usable * 2 // 3
    tail_bytes = usable - head_bytes
    raw = text.encode("utf-8")
    head = raw[:head_bytes].decode("utf-8", errors="ignore")
    tail = raw[-tail_bytes:].decode("utf-8", errors="ignore") if tail_bytes > 0 else ""
    return head + marker + tail


def _compact_list_entries(items: list, max_items: int, max_text_bytes: int) -> list:
    if not items:
        return []
    if len(items) > max_items and max_items >= 2:
        head_n = max(1, max_items // 2)
        tail_n = max(1, max_items - head_n)
        sampled = list(items[:head_n]) + list(items[-tail_n:])
    else:
        sampled = list(items[:max_items])
    out = []
    for item in sampled:
        if isinstance(item, str):
            out.append(_trim_utf8(item, max_text_bytes))
        elif isinstance(item, dict):
            shrunk = {}
            for k, v in item.items():
                if isinstance(v, str):
                    shrunk[k] = _trim_utf8(v, max_text_bytes)
                elif isinstance(v, list) and len(dump(v).encode()) > max_text_bytes:
                    shrunk[k] = _compact_list_entries(v, max(2, max_items // 2), max(120, max_text_bytes // 2))
                else:
                    shrunk[k] = v
            out.append(shrunk)
        else:
            out.append(item)
    return out


def _compact_context_value(context, budget_bytes: int):
    if len(dump(context).encode()) <= budget_bytes:
        return context
    if isinstance(context, str):
        return _trim_utf8(context, max(128, budget_bytes - 32))
    if isinstance(context, list):
        max_items = min(len(context), 40)
        text_cap = 1024
        for _ in range(8):
            compacted = _compact_list_entries(context, max_items, text_cap)
            if len(dump(compacted).encode()) <= budget_bytes:
                return compacted
            max_items = max(2, max_items // 2)
            text_cap = max(80, text_cap // 2)
        return _compact_list_entries(context, 2, 80)
    if isinstance(context, dict):
        result = dict(context)
        max_items = 40
        text_cap = 2048
        for _ in range(10):
            candidate = {}
            for key, value in result.items():
                if isinstance(value, str) and len(value.encode("utf-8")) > text_cap:
                    candidate[key] = _trim_utf8(value, text_cap)
                elif isinstance(value, list) and len(dump(value).encode()) > text_cap * 2:
                    candidate[key] = _compact_list_entries(value, max_items, text_cap)
                elif isinstance(value, dict) and len(dump(value).encode()) > text_cap * 2:
                    candidate[key] = _compact_context_value(value, text_cap * 2)
                else:
                    candidate[key] = value
            if len(dump(candidate).encode()) <= budget_bytes:
                return candidate
            max_items = max(2, max_items // 2)
            text_cap = max(80, text_cap // 2)
        # Final bounded summary preserving top scalar keys
        summary = {}
        for key, value in result.items():
            if isinstance(value, (str, int, float, bool)) or value is None:
                summary[key] = _trim_utf8(value, 200) if isinstance(value, str) else value
            elif isinstance(value, list):
                summary[key] = _compact_list_entries(value, 2, 120)
            if len(dump(summary).encode()) > budget_bytes:
                break
        return summary
    return context


class ImageScope(StrictModel):
    account_id: str = Field(min_length=1, max_length=200)
    character_id: str = Field(min_length=1, max_length=100)
    channel: Literal["comment", "direct_message", "dynamic"]
    source_id: str = Field(min_length=1, max_length=512)

    def permits_decision(self):
        if self.channel != "comment":
            return True
        try:
            source = json.loads(self.source_id)
        except ValueError:
            return False
        return (
            isinstance(source, list) and len(source) == 7 and source[1] == "video"
            and video_top_level_images(source[1], source[4], source[5])
        )


def scope_key(scope):
    return ImageScope.model_validate(scope).model_dump_json()


def image_permissions(store):
    policy = effective_illustration_policy(store)
    return policy.use_memes, policy.generate_images


class GalleryImage(StrictModel):
    asset_id: str
    sha256: str


class CommentCardImage(StrictModel):
    comment_card_sha256: str


async def choose(settings, material):
    # Only the background service receives this channel's material.
    options = json.loads(material)
    gallery = {item["asset_id"]: item for item in options.get("gallery", [])}
    card = options.get("comment_card")
    variants = options.get("variants", [])
    generated = {variant: ("scene", variant) for variant in variants}
    generated.update({f"reaction:{variant}": ("reaction", variant) for variant in variants})
    choices = ["text_only", *(["comment_card"] if card else []), *generated, *gallery]
    options["gallery"] = [model_fields(entry) for entry in gallery.values()]
    tool = {"type": "function", "name": "choose_illustration", "strict": True,
            "description": "根据交流决定纯文字、原评论图、已有图库图片、新情境插画或新反应图。",
            "parameters": {"type": "object", "additionalProperties": False,
                           "properties": {"choice": {"type": "string", "enum": choices},
                                          "prompt": {"type": "string", "description": "新的画面、动作或表情；使用已有素材或纯文字时留空。"}},
                           "required": ["choice", "prompt"]}}
    async with ResponsesClient.from_settings(settings) as client:
        turn = await client.create([{"role": "user", "content": dump(options)}], tools=[tool], tool_choice="required", store=False,
                                   instructions="你为当前渠道的这条草稿决定配图。先看 context 和 draft："
                                   "按这次交流的内容和你的表达意图决定，图片可以展示事物、动作、情绪或你的想象。"
                                   "当草稿围绕评论区原话、他人发言或回复互动展开且提供 comment_card 时，优先选 comment_card 让读者看到原评论上下文；"
                                   "只发正文选 text_only，使用这条动态关联的原评论图选 comment_card。"
                                   "本次已有合适的表情时选图库 asset_id。"
                                   "想让读者看见事情发生的场景时，选 q 或 mature，描述主体、动作和环境。"
                                   "想接住对方的情绪、表现角色的意外反应或抛出一个表情梗，且图库没有贴合的图时，"
                                   "选 reaction:q 或 reaction:mature，只描述一个可读的表情和动作。"
                                   "q 与 mature 指参考图的角色版本。生成图不写私聊原文、收件人身份或联系方式。"
                                   "沿用已有素材或选纯文字时，prompt 留空。")
    if len(turn.calls) != 1:
        raise ValueError("后台未给出唯一配图决定")
    action, = turn.calls
    if action.name != "choose_illustration" or set(action.arguments) != {"choice", "prompt"}:
        raise ValueError("后台配图决定无效")
    choice = action.arguments["choice"]
    if choice not in choices:
        raise ValueError("所选图片不在本轮可用选项中")
    if choice == "text_only":
        return None
    if choice == "comment_card":
        return CommentCardImage(comment_card_sha256=card)
    if choice in gallery:
        return GalleryImage(asset_id=choice, sha256=gallery[choice]["sha256"])
    kind, variant = generated[choice]
    return ImageBrief(kind=kind, variant=variant, prompt=action.arguments["prompt"])


class OperationImages:
    def __init__(self, settings, store):
        self.settings, self.store = settings, store
        self.catalog = None
        self.wake = asyncio.Event()
        self.worker = None
        store.db.executescript("""
            CREATE TABLE IF NOT EXISTS operation_image_jobs(
                job_id TEXT PRIMARY KEY, scope TEXT NOT NULL, request_key TEXT NOT NULL,
                material TEXT NOT NULL, status TEXT NOT NULL, brief TEXT, endpoint TEXT,
                remote_id TEXT, artifact_id TEXT, error TEXT, created REAL NOT NULL,
                UNIQUE(scope,request_key));
            CREATE INDEX IF NOT EXISTS operation_image_pending ON operation_image_jobs(status,created);
            CREATE TABLE IF NOT EXISTS operation_image_artifacts(
                artifact_id TEXT PRIMARY KEY, scope TEXT NOT NULL, job_id TEXT NOT NULL UNIQUE,
                sha256 TEXT NOT NULL, content BLOB NOT NULL, model TEXT NOT NULL,
                revision TEXT NOT NULL, variant TEXT NOT NULL, reference_sha256 TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS operation_image_references(
                job_id TEXT NOT NULL REFERENCES operation_image_jobs(job_id), variant TEXT NOT NULL,
                character_version INTEGER NOT NULL, source TEXT NOT NULL, revision TEXT NOT NULL,
                sha256 TEXT NOT NULL, PRIMARY KEY(job_id,variant));
            CREATE TABLE IF NOT EXISTS operation_image_gateway_receipts(
                job_id TEXT PRIMARY KEY REFERENCES operation_image_jobs(job_id),
                state TEXT NOT NULL, seed INTEGER, timing TEXT);
        """)

    def _embodiment(self) -> EmbodimentService | None:
        if (
            self.settings is None
            or self.store is None
            or getattr(self.store, "db", None) is None
            or not callable(getattr(self.store, "character", None))
        ):
            return None
        return EmbodimentService(self.settings, self.store)

    def decide(self, scope, *, request_key, context, draft, character_version=None, comment_card=None):
        scope = ImageScope.model_validate(scope)
        if not scope.permits_decision():
            raise ValueError("仅视频一级评论提供配图能力")
        if not isinstance(request_key, str) or not 0 < len(request_key) <= 512 or not isinstance(draft, str):
            raise ValueError("业务来源键或草稿无效")
        if not isinstance(context, (str, dict, list)):
            raise ValueError("配图上下文须为渠道材料")
        bound = scope_key(scope)
        context_sha256 = hashlib.sha256(dump(context).encode()).hexdigest()
        row = self.store.one("SELECT job_id,material FROM operation_image_jobs WHERE scope=? AND request_key=?",
                             (bound, request_key))
        if row:
            old = json.loads(row["material"])
            same_context = (
                old.get("context_sha256") == context_sha256
                if old.get("context_compacted")
                else old["context"] == context
            )
            if (not same_context or old["draft"] != draft or old.get("comment_card") != comment_card
                    or character_version is not None and old["character"].get("version") != character_version):
                raise ValueError("已绑定的请求键不能替换渠道材料或草稿")
            return self.status(scope, row["job_id"])
        card = self.store.character(scope.character_id, character_version)
        _, generate = image_permissions(self.store)
        embodiment = self._embodiment()
        embodiment_state: dict[str, Any] | None = None
        if embodiment is not None:
            try:
                embodiment_state = embodiment.get_state(scope.character_id)
            except (KeyError, LookupError, ValueError):
                embodiment_state = None
        active_form = embodiment_state["active_form"] if embodiment_state else None
        active_outfit_id = embodiment_state["active_outfit_id"] if embodiment_state else None
        active_outfit = (embodiment_state.get("active_outfit") or {}) if embodiment_state else {}
        custom_ref_fn = resolve_reference is not _DEFAULT_RESOLVE_REFERENCE
        identity = uuid4().hex
        bindings = []
        for variant in (("q", "mature") if generate else ()):
            ref = None
            is_active_variant = bool(embodiment is not None and active_outfit_id and variant == active_form)
            if is_active_variant and (not custom_ref_fn or active_outfit.get("reference_source") == "wardrobe"):
                try:
                    ref = embodiment.resolve_outfit_reference(
                        scope.character_id,
                        outfit_id=active_outfit_id,
                        form=variant,
                    )
                except (FileNotFoundError, LookupError, ValueError):
                    ref = None
            if ref is None:
                try:
                    ref = resolve_reference(self.settings, scope.character_id, variant)
                except (FileNotFoundError, LookupError, ValueError):
                    continue
            bindings.append((identity, variant, card["version"], ref.source,
                             str(getattr(ref, "revision", ref.sha256)), ref.sha256))
        packet = {"character": {k: card.get(k) for k in ("name", "core", "style", "version")},
                  "channel": scope.channel, "context": context, "draft": draft,
                  "variants": [binding[1] for binding in bindings], "gallery": []}
        if embodiment_state is not None:
            packet["embodiment"] = {
                "active_form": active_form,
                "active_outfit_id": active_outfit_id,
                "active_outfit_name": str(active_outfit.get("name") or ""),
                "active_outfit_description": str(active_outfit.get("description") or ""),
                "visual_guidance": str(active_outfit.get("visual_guidance") or ""),
                "form_variant": str(active_outfit.get("form_variant") or active_form or ""),
            }
        if comment_card:
            packet["comment_card"] = comment_card
        material = dump(packet)
        if len(material.encode()) > MAX_IMAGE_MATERIAL_BYTES:
            overhead = len(
                dump(packet | {"context": "", "context_compacted": True, "context_sha256": context_sha256}).encode()
            )
            context_budget = max(1024, min(192 * 1024, MAX_IMAGE_MATERIAL_BYTES - overhead - 512))
            packet["context"] = _compact_context_value(context, context_budget)
            packet["context_compacted"] = True
            packet["context_sha256"] = context_sha256
            material = dump(packet)
        if len(material.encode()) > MAX_IMAGE_MATERIAL_BYTES:
            raise ValueError("渠道材料过大")
        with self.store.db as db:
            db.execute("INSERT INTO operation_image_jobs(job_id,scope,request_key,material,status,created) "
                       "VALUES(?,?,?,?,?,?)", (identity, bound, request_key, material, "queued", time.time()))
            db.executemany("INSERT INTO operation_image_references VALUES(?,?,?,?,?,?)", bindings)
        self.wake.set()
        return self.status(scope, identity)

    def reselect(self, scope, job_id):
        status = self.status(scope, job_id)
        if status["status"] in {"queued", "deciding"}:
            return status
        if status["status"] in {"submitting", "running"}:
            raise ValueError("图片正在生成，请等本次结果")
        if "未确认" in (status["error"] or ""):
            raise ValueError("上次图片提交还待核对，可以手动换图或使用纯文字")
        if status["status"] == "failed" and status["remote_state"] in {"failed", "cancelled", "canceled"}:
            original = self.material(scope, job_id)
            return self.decide(
                scope, request_key=f"retry:{job_id}", context=original["context"], draft=original["draft"],
                character_version=original["character"]["version"], comment_card=original.get("comment_card"),
            )
        if status["status"] == "failed" and self.store.execute(
            "UPDATE operation_image_jobs SET status='running',error=NULL WHERE job_id=? AND remote_id IS NOT NULL",
            (job_id,),
        ).rowcount:
            self.wake.set()
            return self.status(scope, job_id)
        changed = self.store.execute("UPDATE operation_image_jobs SET status='queued',error=NULL,brief=NULL "
                                     "WHERE job_id=? AND remote_id IS NULL", (job_id,))
        if not changed.rowcount:
            raise ValueError("已生成的图片保留原回执，可以手动换图或使用纯文字")
        self.wake.set()
        return self.status(scope, job_id)

    def material(self, scope, job_id):
        row = self.store.one("SELECT material FROM operation_image_jobs WHERE scope=? AND job_id=?",
                             (scope_key(scope), job_id))
        if not row:
            raise LookupError("配图任务不存在")
        return json.loads(row["material"])

    def _wait_for_choice(self, job_id, reason):
        self.store.execute("UPDATE operation_image_jobs SET status='awaiting_choice',error=?,brief=NULL WHERE job_id=?",
                           (reason, job_id))

    def _choice_material(self, scope, job, excluded_assets=()):
        material = json.loads(job["material"])
        gallery, generate = image_permissions(self.store)
        caps = (
            account_comment_capabilities(self.store, scope.account_id)
            if scope.channel == "comment"
            else {"comment_allowed": True, "comment_image_allowed": True, "comment_gif_allowed": True}
        )
        material["gallery"] = []
        if not caps["comment_allowed"] or not caps["comment_image_allowed"]:
            material["variants"] = []
            return material
        if gallery and self.catalog:
            remaining = MAX_IMAGE_MATERIAL_BYTES - len(dump(material).encode())
            items = (
                self.catalog.list(scope.character_id, usage_scope="all_channels")
                if scope.channel == "dynamic"
                else self.catalog.list(scope.character_id)
            )
            if scope.channel == "comment" and not caps["comment_gif_allowed"]:
                items = [item for item in items if not is_animated_image(item)]
            for item in shortlist(items, material["draft"], material["context"]):
                if item["asset_id"] in excluded_assets:
                    continue
                candidate = model_fields(item) | {"sha256": item["sha256"]}
                size = len(dump(candidate).encode()) + 2
                if size <= remaining:
                    material["gallery"].append(candidate)
                    remaining -= size
        material["variants"] = material.get("variants", []) if generate else []
        return material

    def status(self, scope, job_id):
        row = self.store.one("SELECT j.job_id,j.status,j.artifact_id,j.error,g.state AS remote_state,g.seed,"
                             "json_extract(j.brief,'$.asset_id') AS asset_id,json_extract(j.brief,'$.sha256') AS asset_sha256,"
                             "json_extract(j.brief,'$.comment_card_sha256') AS comment_card_sha256,"
                             "CASE WHEN r.variant IS NOT NULL THEN COALESCE(json_extract(j.brief,'$.kind'),'scene') END AS kind,"
                             "r.character_version,r.variant,r.source AS reference_source,r.sha256 AS reference_sha256,"
                             "r.revision AS reference_revision "
                             "FROM operation_image_jobs j LEFT JOIN operation_image_gateway_receipts g "
                             "ON g.job_id=j.job_id LEFT JOIN operation_image_references r "
                             "ON r.job_id=j.job_id AND r.variant=json_extract(j.brief,'$.variant') "
                             "WHERE j.scope=? AND j.job_id=?",
                             (scope_key(scope), job_id))
        if row is None:
            raise LookupError("配图任务不存在")
        return row

    def read(self, scope, artifact_id):
        row = self.store.one("SELECT a.*,COALESCE(json_extract(j.brief,'$.kind'),'scene') AS kind,"
                             "r.source AS reference_source,r.revision AS reference_revision,"
                             "r.character_version FROM operation_image_artifacts a JOIN operation_image_references r "
                             "ON r.job_id=a.job_id AND r.variant=a.variant LEFT JOIN operation_image_jobs j ON j.job_id=a.job_id "
                             "WHERE a.scope=? AND a.artifact_id=?",
                             (scope_key(scope), artifact_id))
        if row is None:
            raise LookupError("配图工件不存在")
        row.pop("scope")
        return row | {"mime_type": "image/png", "width": 1024, "height": 1024}

    def start(self):
        if self.worker and not self.worker.done():
            return
        self.store.execute("UPDATE operation_image_jobs SET status='queued' WHERE status='deciding'")
        self.store.execute("UPDATE operation_image_jobs SET status='failed',error='远端提交结果未确认，未重投' "
                           "WHERE status='submitting'")
        self.worker = asyncio.create_task(self._run())

    async def close(self):
        if self.worker:
            self.worker.cancel()
            await asyncio.gather(self.worker, return_exceptions=True)
            self.worker = None

    async def _run(self):
        while True:
            self.wake.clear()
            job = self.store.one("SELECT * FROM operation_image_jobs WHERE status IN ('queued','running') "
                                 "ORDER BY created LIMIT 1")
            if not job:
                await self.wake.wait()
                continue
            try:
                await self._process(job)
            except Exception as error:
                message = type(error).__name__
                if isinstance(error, httpx.HTTPStatusError):
                    message = f"工作站返回 HTTP {error.response.status_code}"
                elif isinstance(error, InferenceBudgetExceeded):
                    message = "配图决定超过后台 Responses 预算"
                elif isinstance(error, httpx.TransportError):
                    stage = self.store.one("SELECT status FROM operation_image_jobs WHERE job_id=?", (job["job_id"],))
                    message = ("图片请求的提交结果未确认，未重投" if stage["status"] == "submitting"
                               else "读取后台响应失败")
                elif isinstance(error, ValueError) and type(error) is ValueError:
                    message = str(error)[:240]
                elif isinstance(error, TimeoutError):
                    message = "工作站配图等待超时"
                self.store.execute("UPDATE operation_image_jobs SET status='failed',error=? WHERE job_id=?",
                                   (message, job["job_id"]))

    async def _process(self, job):
        identity = job["job_id"]
        scope = ImageScope.model_validate_json(job["scope"])
        if job["status"] == "queued":
            if not scope.permits_decision():
                raise ValueError("此评论目标使用文字回复")
            self.store.execute("UPDATE operation_image_jobs SET status='deciding' WHERE job_id=?", (identity,))
            excluded_assets = set()
            for attempt in range(2):
                material = self._choice_material(scope, job, excluded_assets)
                if not (material["variants"] or material["gallery"] or material.get("comment_card")):
                    self._wait_for_choice(identity, "当前没有可用配图，可以重新选图或使用纯文字。")
                    return
                brief = None
                try:
                    brief = await choose(self.settings, dump(material))
                    gallery, generate = image_permissions(self.store)
                    if isinstance(brief, GalleryImage):
                        if not gallery or not self.catalog:
                            raise ValueError("所选图库图片或授权已变化")
                        resolved = self.catalog.resolve(brief.asset_id, scope.character_id)
                        if (
                            resolved["sha256"] != brief.sha256
                            or (scope.channel == "dynamic" and resolved.get("usage_scope", "all_channels") != "all_channels")
                        ):
                            raise ValueError("所选图库图片或授权已变化")
                        if scope.channel == "comment":
                            allowed, reason = comment_attachment_allowed(self.store, scope.account_id, resolved)
                            if not allowed:
                                raise ValueError(reason or "当前账号不支持该评论配图")
                    elif isinstance(brief, ImageBrief) and not generate:
                        raise ValueError("生成图片的权限已变化")
                    break
                except (LookupError, ValueError, OSError):
                    if isinstance(brief, GalleryImage):
                        excluded_assets.add(brief.asset_id)
                    if attempt:
                        self._wait_for_choice(identity, "配图决定暂不可用，可以重新选图或使用纯文字。")
                        return
            if brief is None:
                self.store.execute("UPDATE operation_image_jobs SET status='text_only',error=NULL WHERE job_id=?", (identity,))
                return
            if isinstance(brief, (GalleryImage, CommentCardImage)):
                state = "gallery" if isinstance(brief, GalleryImage) else "comment_card"
                self.store.execute("UPDATE operation_image_jobs SET status=?,brief=?,error=NULL WHERE job_id=?",
                                   (state, brief.model_dump_json(), identity))
                return
            job["brief"] = brief.model_dump_json()
            job["endpoint"] = gateway_base(self.settings)
            self.store.execute("UPDATE operation_image_jobs SET brief=?,endpoint=? WHERE job_id=?",
                               (job["brief"], job["endpoint"], identity))
        else:
            brief = ImageBrief.model_validate_json(job["brief"])
        if gateway_base(self.settings) != job["endpoint"]:
            raise ValueError("任务绑定的图片网关已变更")
        binding = self.store.one("SELECT sha256, source FROM operation_image_references WHERE job_id=? AND variant=?",
                                 (identity, brief.variant))
        if not binding:
            raise ValueError("入队时此角色版本没有可用的所选参考")
        async with gateway(self.settings) as client:
            if not job["remote_id"]:
                if not image_permissions(self.store)[1]:
                    self._wait_for_choice(identity, "生成图片的权限已关闭，可以重新选图。")
                    return
                if scope.channel == "comment":
                    caps = account_comment_capabilities(self.store, scope.account_id)
                    if not caps["comment_allowed"] or not caps["comment_image_allowed"]:
                        self._wait_for_choice(identity, "当前账号的评论配图权限已变化，可以使用纯文字。")
                        return
                material_data = json.loads(job["material"])
                embodiment_meta = (
                    material_data.get("embodiment")
                    if isinstance(material_data.get("embodiment"), dict)
                    else {}
                )
                pinned_form = embodiment_meta.get("active_form")
                pinned_outfit_id = embodiment_meta.get("active_outfit_id")
                is_pinned_active = bool(pinned_outfit_id and brief.variant == pinned_form)
                embodiment = self._embodiment()
                ref = None
                if embodiment is not None and is_pinned_active and (
                    binding["source"] == "wardrobe" or resolve_reference is _DEFAULT_RESOLVE_REFERENCE
                ):
                    try:
                        ref = embodiment.resolve_outfit_reference(
                            scope.character_id,
                            outfit_id=pinned_outfit_id,
                            form=brief.variant,
                            sha256=binding["sha256"],
                        )
                    except (FileNotFoundError, LookupError):
                        ref = None
                if ref is None:
                    ref = resolve_reference(
                        self.settings, scope.character_id, brief.variant, sha256=binding["sha256"]
                    )
                if hashlib.sha256(ref.data).hexdigest() != binding["sha256"]:
                    raise ValueError("图片参考与入队时绑定的内容不一致")
                outfit_guidance = (
                    str(embodiment_meta.get("visual_guidance") or "").strip() or None
                    if is_pinned_active
                    else None
                )
                payload = image_payload(
                    brief,
                    ref.data,
                    character_id=scope.character_id,
                    outfit_guidance=outfit_guidance,
                )
                self.store.execute("UPDATE operation_image_jobs SET status='submitting' WHERE job_id=?", (identity,))
                job["remote_id"] = await submit(client, payload)
                self.store.execute("UPDATE operation_image_jobs SET status='running',remote_id=? WHERE job_id=?",
                                   (job["remote_id"], identity))
            remote_id = job["remote_id"]
            previous_state = None
            async with asyncio.timeout(3600):
                while True:
                    try:
                        response = await client.get(f"images/jobs/{remote_id}")
                    except httpx.TransportError:
                        await asyncio.sleep(3)
                        continue
                    response.raise_for_status()
                    remote = response.json()
                    if remote["state"] != previous_state:
                        self.store.execute("INSERT OR REPLACE INTO operation_image_gateway_receipts VALUES(?,?,?,?)",
                                           (identity, remote["state"], remote.get("seed"), dump(remote.get("timing"))))
                        previous_state = remote["state"]
                    if remote["state"] == "completed":
                        break
                    if remote["state"] not in ("queued", "running", "cancelling"):
                        raise ValueError("工作站图片任务终止：" + str(remote.get("error") or remote["state"])[:120])
                    await asyncio.sleep(2)
                png = await result_png(client, remote_id)
        artifact_id = uuid4().hex
        with self.store.db as db:
            db.execute("INSERT INTO operation_image_artifacts VALUES(?,?,?,?,?,?,?,?,?)",
                       (artifact_id, job["scope"], identity, hashlib.sha256(png).hexdigest(), png,
                        remote.get("model") or "", remote.get("revision") or "",
                        brief.variant, binding["sha256"]))
            db.execute("UPDATE operation_image_jobs SET status='ready',artifact_id=? WHERE job_id=?",
                       (artifact_id, identity))
