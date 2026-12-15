"""Application-authenticated workstation image jobs with locally approved OC inputs."""
import asyncio
import base64
import io
import re
from collections.abc import Mapping, Sequence
from typing import Any, Literal

from PIL import Image
from pydantic import Field, field_validator

from ...core.models import StrictModel
from ...infra.inference.http_api import api_client

_MIN_IMAGE_EDGE = 256
_MAX_IMAGE_EDGE = 2048
_SIZE_RE = re.compile(r"^(\d{3,4})x(\d{3,4})$")

ASPECT_RATIO_CANDIDATE_SIZES: dict[str, tuple[str, ...]] = {
    "1:1": ("1024x1024",),
    "3:4": ("896x1152", "768x1344", "1024x1024"),
    "4:3": ("1152x896", "1344x768", "1024x1024"),
    "16:9": ("1344x768", "1152x896", "1024x1024"),
    "9:16": ("768x1344", "896x1152", "1024x1024"),
}


def parse_size(size_str: str) -> tuple[int, int]:
    """Parse `WxH` string and enforce `[256..2048]` edge bounds."""
    match = _SIZE_RE.fullmatch(str(size_str or "").strip())
    if not match:
        raise ValueError("图片尺寸格式须为 WxH")
    width, height = int(match.group(1)), int(match.group(2))
    if not (_MIN_IMAGE_EDGE <= width <= _MAX_IMAGE_EDGE and _MIN_IMAGE_EDGE <= height <= _MAX_IMAGE_EDGE):
        raise ValueError(f"图片尺寸须在 {_MIN_IMAGE_EDGE} 到 {_MAX_IMAGE_EDGE} 之间")
    return width, height


def size_for_aspect_ratio(
    aspect_ratio: str = "1:1",
    supported_sizes: Sequence[str] = (),
) -> tuple[int, int]:
    """Resolve `(width, height)` for an aspect ratio constrained by gateway supported sizes."""
    supported_set = {str(item).strip() for item in supported_sizes if isinstance(item, str) and item.strip()}
    candidates = ASPECT_RATIO_CANDIDATE_SIZES.get(aspect_ratio, ("1024x1024",))
    if not supported_set:
        return parse_size(candidates[0])
    for cand in candidates:
        if cand in supported_set:
            return parse_size(cand)
    if "1024x1024" in supported_set:
        return (1024, 1024)
    for raw in supported_sizes:
        try:
            return parse_size(raw)
        except ValueError:
            continue
    return (1024, 1024)


def _normalize_trigger_words(trigger_words: str | Sequence[str] | None) -> list[str]:
    if not trigger_words:
        return []
    raw_items: list[str] = []
    if isinstance(trigger_words, str):
        raw_items.extend(re.split(r"[,，\n]+", trigger_words))
    else:
        for item in trigger_words:
            if isinstance(item, str):
                raw_items.extend(re.split(r"[,，\n]+", item))
    cleaned: list[str] = []
    seen: set[str] = set()
    for item in raw_items:
        token = item.strip()
        if token and token.casefold() not in seen:
            seen.add(token.casefold())
            cleaned.append(token)
    return cleaned


class ImageBrief(StrictModel):
    variant: Literal["q", "mature"]
    kind: Literal["scene", "reaction"] = "scene"
    prompt: str = Field(min_length=1, max_length=3400)

    @field_validator("prompt")
    @classmethod
    def visual_description(cls, prompt):
        if not prompt.strip():
            raise ValueError("需要描述可见的画面或表情动作")
        return prompt.strip()


def gateway_base(settings):
    if not settings.provider_key("omni"):
        raise ValueError("工作站图片网关缺少普通应用凭据")
    return settings.data["omni"]["base_url"]


def gateway(settings):
    base = gateway_base(settings)
    return api_client({"base_url": base, "timeout_seconds": 45}, settings.provider_key("omni"))


def image_payload(
    brief,
    data: bytes | bytearray | None,
    *,
    character_id,
    outfit_guidance: str | None = None,
    adapters: Sequence[Mapping[str, Any] | Any] | None = None,
    width: int | None = None,
    height: int | None = None,
    trigger_words: str | Sequence[str] | None = None,
):
    if (width is None) != (height is None):
        raise ValueError("图片宽高须同时提供或同时省略")
    if width is not None and height is not None:
        if not (_MIN_IMAGE_EDGE <= int(width) <= _MAX_IMAGE_EDGE and _MIN_IMAGE_EDGE <= int(height) <= _MAX_IMAGE_EDGE):
            raise ValueError(f"图片尺寸须在 {_MIN_IMAGE_EDGE} 到 {_MAX_IMAGE_EDGE} 之间")

    cleaned_guidance = outfit_guidance.strip() if isinstance(outfit_guidance, str) else ""
    if cleaned_guidance:
        guidance = cleaned_guidance
    elif character_id == "whale" and brief.variant == "mature":
        guidance = (
            "Use the mature reference: each view depicts the same woman. Match her face, proportions, "
            "outfit and fin ears. When showing her lower body, draw two human legs, each ending in its "
            "own navy Mary Jane. A separate blue whale tail grows from the back of her pelvis behind "
            "the skirt and ends in two broad horizontal flukes. Stage the pose so each calf and the tail "
            "have a distinct contour with visible space between them. Keep the requested framing. "
            "Draw one scene without sheet panels, labels or duplicate views."
        )
    else:
        guidance = (
            "Use the reference for character design. Multiple views depict the same individual. "
            "Match the head-to-body ratio, facial features, hair and outfit details in the full-body views. "
            "When visible, draw the appendages with the attachment, orientation and silhouette shown "
            "in the detail views. Compose the requested action as one coherent scene without sheet "
            "panels, labels or duplicate views."
        )
    if brief.kind == "reaction":
        framing = (
            "Draw a single reaction sticker: center one clear expression and gesture with a bold silhouette, "
            "plain background, and no lettering. "
        )
    else:
        framing = "Draw one finished illustration of this character in the following scene: "
    triggers = _normalize_trigger_words(trigger_words)
    trigger_prefix = (", ".join(triggers) + ", ") if triggers else ""
    prompt = trigger_prefix + framing + brief.prompt + "\n" + guidance
    if len(prompt) > 4096:
        prompt = (trigger_prefix + framing + brief.prompt)[: 4096 - len(guidance) - 1] + "\n" + guidance
        prompt = prompt[:4096]

    payload: dict[str, Any] = {"prompt": prompt}
    if data is not None:
        payload["reference_image_base64"] = base64.b64encode(bytes(data)).decode("ascii")
    if width is not None and height is not None:
        payload["width"] = int(width)
        payload["height"] = int(height)
    if adapters:
        normalized_adapters: list[dict[str, Any]] = []
        for item in adapters:
            if isinstance(item, Mapping):
                aid = str(item.get("id") or "").strip()
                scale = float(item.get("scale", 0.85) if item.get("scale") is not None else 0.85)
            else:
                aid = str(getattr(item, "id", "") or "").strip()
                scale = float(getattr(item, "scale", 0.85))
            if not aid:
                raise ValueError("适配器 ID 不能为空")
            if not (0.0 < scale <= 1.5):
                raise ValueError("适配器权重须在 (0.0, 1.5] 范围内")
            normalized_adapters.append({"id": aid, "scale": scale})
        if normalized_adapters:
            payload["adapters"] = normalized_adapters
    return payload


async def submit(client, payload):
    # A 429 explicitly rejects admission. A transport failure after a POST
    # leaves delivery uncertain and must not be replayed.
    async with asyncio.timeout(1200):
        while True:
            response = await client.post("images/jobs", json=payload)
            if response.status_code != 429:
                response.raise_for_status()
                break
            delay = response.headers.get("Retry-After", "1")
            await asyncio.sleep(max(1, int(delay)) if delay.isdecimal() else 1)
    data = response.json()
    if response.status_code != 202 or not re.fullmatch("[0-9a-f]{32}", str(data.get("id", ""))):
        raise ValueError("工作站未返回有效图片任务回执")
    return data["id"]


async def result_png(
    client,
    remote_id,
    *,
    expected_width: int | None = None,
    expected_height: int | None = None,
):
    if (expected_width is None) != (expected_height is None):
        raise ValueError("预期图片宽高须同时提供或同时省略")
    async with client.stream("GET", f"images/jobs/{remote_id}/result") as response:
        response.raise_for_status()
        if response.headers.get("content-type", "").partition(";")[0] != "image/png":
            raise ValueError("工作站图片结果格式不符")
        data = bytearray()
        async for part in response.aiter_bytes():
            data.extend(part)
            if len(data) > 8 * 1024**2:
                raise ValueError("图片工件过大")
    with Image.open(io.BytesIO(data)) as image:
        frames = getattr(image, "n_frames", 1)
        valid_bounds = (
            _MIN_IMAGE_EDGE <= image.width <= _MAX_IMAGE_EDGE
            and _MIN_IMAGE_EDGE <= image.height <= _MAX_IMAGE_EDGE
        )
        size_matches = (
            expected_width is None
            or expected_height is None
            or image.size == (int(expected_width), int(expected_height))
        )
        if image.format != "PNG" or frames != 1 or not valid_bounds or not size_matches:
            raise ValueError("图片工件尺寸或格式不符")
        image.load()
    return bytes(data)
