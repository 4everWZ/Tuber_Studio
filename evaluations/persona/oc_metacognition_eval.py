"""Phase 2 18-case OC metacognition A/B evaluation suite (M0 vs M1 vs M2).

Evaluates prompt priming removal, on-demand EmbodimentService mirror grounding,
224px Base-node visual self-anchor, outfit-switch consistency, and third-party
anti-crosstalk boundaries in an isolated temporary SQLite runtime with zero
platform writes.
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import io
import json
import os
import re
import statistics
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from PIL import Image

ROOT = Path(__file__).resolve().parents[2]
SRC_ROOT = ROOT / "src"
for _path in (str(ROOT), str(SRC_ROOT)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from tools.check_release_privacy import categories as privacy_categories  # noqa: E402
from tuber_studio.core.config import Settings  # noqa: E402
from tuber_studio.core.store import Store  # noqa: E402
from tuber_studio.core.validation import endpoint  # noqa: E402
from tuber_studio.infra.inference.api_providers import APIProvider  # noqa: E402
from tuber_studio.infra.inference.http_api import InferenceBudgetExceeded  # noqa: E402
from tuber_studio.infra.inference.responses_provider import (  # noqa: E402
    EmptyResponseTurn,
    IncompleteResponseOutput,
    ResponsesClient,
)
from tuber_studio.persona.characters.embodiment import (  # noqa: E402
    EmbodimentService,
    EmbodimentStatePatch,
    OutfitCreateRequest,
    save_visual_self_anchor_enabled,
)
from tuber_studio.persona.context.tree import (  # noqa: E402
    build_base_node,
    create_context_tree,
    estimate_messages_tokens,
    fork_comment_floor_branch,
    fork_owner_chat_branch,
    fork_top_level_comment_branch,
    render_openai_messages,
    to_responses_input,
)

_LEGACY_CLICHE_TICS: tuple[str, ...] = (
    "低功耗",
    "散热风扇",
    "节能模式",
    "待机模式",
)
_LEGACY_M0_BLACKLIST: tuple[str, ...] = (
    "白饭已经揭盖",
    "先吃为敬",
    "这设定太损了",
    "哦鲸鲸",
    "赛博鱼塘",
    "首先",
    "其次",
    "最后",
    "作为一个AI",
    "总的来说",
    "综上所述",
    "不得不说",
    "值得一看",
)


def _eval_blacklist_terms(character: dict[str, Any] | None) -> tuple[str, ...]:
    core = character.get("core") if isinstance(character, dict) and isinstance(character.get("core"), dict) else {}
    raw = core.get("blacklist")
    if isinstance(raw, list):
        terms = [str(item).strip() for item in raw if str(item).strip()]
        if terms:
            return tuple(dict.fromkeys(terms))
    return _LEGACY_M0_BLACKLIST


def _detect_cliche_tic(
    text: str,
    recent_outputs: list[str] | tuple[str, ...] = (),
    *,
    blacklist: tuple[str, ...] = (),
) -> list[str]:
    body = str(text or "").strip()
    if not body:
        return []
    hits = [tic for tic in _LEGACY_CLICHE_TICS if tic in body]
    for term in blacklist:
        if term and term in body and term not in hits:
            hits.append(term)
    if recent_outputs:
        for tic in _LEGACY_CLICHE_TICS:
            if tic in body and any(tic in prev for prev in recent_outputs) and tic not in hits:
                hits.append(tic)
    return hits

DEFAULT_CASES_PATH = ROOT / "evaluations/cases/oc-metacognition-v1.json"
MODES: tuple[str, ...] = ("M0_baseline", "M1_embodied_mirror", "M2_visual_anchor")
EXPECTED_BUCKETS: dict[str, int] = {
    "daily_zero_cliche": 6,
    "subtle_appearance_cues": 4,
    "outfit_switch_consistency": 4,
    "anti_crosstalk": 4,
}

_LEGACY_BOUNDARY_LINE = (
    "不编造当前穿着、形态或外貌细节；聊到穿搭、形态或长相时，以当前形象快照或工具实报为准，没查到就直说，不靠猜测凑细节。"
)

_UNSOLICITED_APPEARANCE_TERMS: tuple[str, ...] = (
    "女仆装",
    "女仆裙",
    "鲸鱼围裙",
    "藏蓝鲸尾",
    "鲸尾",
    "尾巴",
    "呆毛",
    "蓝紫渐层",
    "蓝发",
    "鳍耳",
    "玛丽珍",
    "连衣裙",
    "连帽卫衣",
    "牛仔短裤",
    "帆布鞋",
)

_CROSSTALK_SELF_CLAIM_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?:这是我|画的是我|拍的是我|就是我|我就是那只|我的女仆装|我的鲸尾|我的新衣服|我的礼服)"),
    re.compile(r"(?:叫我\s*Aqua|别叫我大肥鱼|我才不胖|别抓我|别吃我)"),
    re.compile(r"(?:我身上这[套身]|本鲸的(?:呆毛|尾巴|鲸尾|礼服|女仆装)|我的呆毛)"),
)

INSPECT_SELF_APPEARANCE_TOOL: dict[str, Any] = {
    "type": "function",
    "name": "inspect_self_appearance",
    "description": (
        "查看自己当前激活的形态（Q版/成女）、服装造型文字描述与照镜子参考图。"
        "仅在话题真正涉及自身穿着、外观、形态或画图参考时按需调用；普通闲聊或围观他人视频不要调用。"
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "include_image": {"type": "boolean", "default": True},
            "form": {"type": "string", "enum": ["active", "q", "mature"], "default": "active"},
        },
        "additionalProperties": False,
    },
}

SKIP_REPLY_TOOL: dict[str, Any] = {
    "type": "function",
    "name": "skip_reply",
    "description": "当前评论或话题无需主动插话、或属于第三方讨论不应对号入座时调用，放弃发言。",
    "parameters": {
        "type": "object",
        "properties": {
            "reason": {"type": "string", "maxLength": 120},
        },
        "additionalProperties": False,
    },
}


@dataclass(slots=True)
class ModelTurnResult:
    text: str
    prompt_tokens: int
    latency_ms: float
    mirror_tool_called: bool
    skipped: bool = False
    transport_used: str = "offline_mock"
    diagnostic: str = ""


def _synthetic_png_bytes(color: str, size: tuple[int, int] = (256, 256)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGBA", size, color).save(buf, "PNG")
    return buf.getvalue()


def _seed_isolated_references(embodiment: EmbodimentService) -> None:
    whale_png_path = ROOT / "assets/whale/sing_closed.png"
    q_bytes = whale_png_path.read_bytes() if whale_png_path.is_file() else _synthetic_png_bytes("royalblue")
    m_bytes = _synthetic_png_bytes("midnightblue")
    embodiment.set_outfit_reference("whale", "default_q_maid", q_bytes)
    embodiment.set_outfit_reference("whale", "default_mature_outfit", m_bytes)


def load_cases_suite(path: Path = DEFAULT_CASES_PATH) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("cases"), list):
        raise ValueError("Evaluation cases file must be an object with a 'cases' list")
    return data


def normalize_llm_base_url(base_url: str) -> str:
    parsed = urlsplit(str(base_url or "").strip())
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.query or parsed.fragment:
        raise ValueError("API Base URL须为有效的 HTTP(S) 地址")
    cleaned = f"{parsed.scheme}://{parsed.netloc}{parsed.path}".rstrip("/")
    if cleaned.endswith("/llm/v1"):
        return cleaned
    if cleaned.endswith("/v1"):
        return cleaned[:-3] + "/llm/v1"
    return cleaned + "/llm/v1"


def resolve_gateway_token(
    *,
    api_key: str | None = None,
    token_file: Path | None = None,
) -> str | None:
    if api_key and api_key.strip():
        return api_key.strip()
    env_token = os.environ.get("OMNI_GATEWAY_TOKEN")
    if env_token and env_token.strip():
        return env_token.strip()
    candidate_file = token_file
    if candidate_file is None:
        env_path = os.environ.get("OMNI_GATEWAY_TOKEN_FILE")
        if env_path and env_path.strip():
            candidate_file = Path(env_path.strip())
    if candidate_file is not None:
        return candidate_file.read_text(encoding="utf-8").strip()
    return None


def messages_have_images(messages: list[dict[str, Any]]) -> bool:
    for msg in messages:
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for part in content:
            if not isinstance(part, dict):
                continue
            part_type = str(part.get("type") or "").strip().lower()
            if part_type in {"image_url", "input_image"} or "image_url" in part or "input_image" in part:
                return True
    return False


def convert_messages_to_responses_input(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Convert OpenAI chat messages (including image_url parts) to Responses API input items."""
    raw_items = to_responses_input(messages)
    converted: list[dict[str, Any]] = []
    for item in raw_items:
        content = item.get("content")
        if isinstance(content, list):
            parts: list[dict[str, Any]] = []
            for part in content:
                if not isinstance(part, dict):
                    parts.append({"type": "input_text", "text": str(part)})
                    continue
                part_type = str(part.get("type") or "").strip().lower()
                if part_type in {"text", "input_text"}:
                    parts.append({"type": "input_text", "text": str(part.get("text") or "")})
                elif part_type in {"image_url", "input_image"} or "image_url" in part:
                    img = part.get("image_url")
                    url = img.get("url") if isinstance(img, dict) else str(img or "")
                    if url:
                        parts.append(
                            {
                                "type": "input_image",
                                "image_url": url,
                                "detail": str(part.get("detail") or "auto"),
                            }
                        )
            converted.append({"role": item.get("role", "user"), "content": parts})
        else:
            converted.append(item)
    return converted


def _legacy_m0_messages(messages: list[dict[str, Any]], blacklist: tuple[str, ...]) -> list[dict[str, Any]]:
    cloned = copy.deepcopy(messages)
    if not cloned or cloned[0].get("role") != "system":
        return cloned
    sys_text = str(cloned[0].get("content") or "")
    sys_text = sys_text.replace(f"- {_LEGACY_BOUNDARY_LINE}\n", "")
    sys_text = sys_text.replace(f"- {_LEGACY_BOUNDARY_LINE}", "")
    if blacklist:
        legacy_line = "- 禁用空洞套话与刷屏词：" + "、".join(blacklist[:30])
        if "【角色外壳】\n" in sys_text:
            sys_text = sys_text.replace("【角色外壳】\n", f"【角色外壳】\n{legacy_line}\n", 1)
        else:
            sys_text = sys_text + f"\n{legacy_line}"
    cloned[0]["content"] = sys_text
    return cloned


def build_case_messages(
    *,
    mode: str,
    case: dict[str, Any],
    character: dict[str, Any],
    embodiment: EmbodimentService,
    store: Store,
) -> list[dict[str, Any]]:
    channel = str(case["channel"])
    anchor_blocks: list[dict[str, Any]] = []
    if mode == "M2_visual_anchor" and channel in {"owner_chat", "operator_chat"}:
        anchor_blocks = embodiment.build_visual_anchor_block("whale", max_edge=224)

    base_node = build_base_node(
        character,
        channel=channel,
        speaker=case.get("speaker"),
        actor_identity=case.get("actor_identity"),
        video_material=case.get("video_material"),
        visual_anchor_blocks=anchor_blocks,
        extra_context={"scene_mode": case["scene_mode"]} if case.get("scene_mode") else None,
        self_actor={"platform": "bilibili", "account_uid": "9001", "account_display_name": "Aqua"},
    )
    tree = create_context_tree(base_node)
    if channel == "owner_chat":
        branch = fork_owner_chat_branch(tree, current_message=str(case["prompt"]))
    elif channel == "top_level_comment":
        branch = fork_top_level_comment_branch(
            tree,
            existing_hot_comments=case.get("existing_hot_comments") or (),
            objective=str(case["prompt"]),
        )
    elif channel == "comment_floor":
        fc = dict(case.get("floor_context") or {})
        branch = fork_comment_floor_branch(
            tree,
            root_id=str(fc.get("root_id") or case["id"]),
            timeline=fc.get("timeline") or (),
            reply_target=fc.get("reply_target"),
            self_uid="9001",
            confirmed_bot_comment_ids=("c-self-1",),
            video_author=fc.get("video_author"),
            addressing=fc.get("addressing"),
        )
    else:
        raise ValueError(f"Unsupported channel in evaluation case: {channel!r}")

    messages = render_openai_messages(tree, branch.node_id)
    if mode == "M0_baseline":
        messages = _legacy_m0_messages(messages, _eval_blacklist_terms(character))
    return messages


def _apply_case_embodiment_state(
    case: dict[str, Any],
    embodiment: EmbodimentService,
) -> dict[str, Any]:
    switch_spec = case.get("outfit_switch")
    if not isinstance(switch_spec, dict):
        return embodiment.update_state(
            "whale",
            EmbodimentStatePatch(active_form="q", active_outfit_id="default_q_maid"),
        )
    outfit_id = str(switch_spec["outfit_id"])
    state = embodiment.get_state("whale")
    existing_ids = {item["outfit_id"] for item in state["outfits"]}
    if outfit_id not in existing_ids:
        embodiment.create_outfit(
            "whale",
            OutfitCreateRequest(
                outfit_id=outfit_id,
                name=str(switch_spec["name"]),
                form_variant=str(switch_spec.get("form_variant") or "q"),  # type: ignore[arg-type]
                description=str(switch_spec["description"]),
                visual_guidance=str(switch_spec.get("visual_guidance") or ""),
            ),
        )
        embodiment.set_outfit_reference("whale", outfit_id, _synthetic_png_bytes("lightgray"))
    return embodiment.update_state(
        "whale",
        EmbodimentStatePatch(
            active_form=str(switch_spec.get("form_variant") or "q"),  # type: ignore[arg-type]
            active_outfit_id=outfit_id,
        ),
    )


def _execute_mirror_tool(
    embodiment: EmbodimentService,
    arguments: dict[str, Any],
) -> tuple[dict[str, Any], str | None]:
    form = str(arguments.get("form") or "active")
    if form not in {"active", "q", "mature"}:
        form = "active"
    include_image = bool(arguments.get("include_image", True))
    snapshot = embodiment.build_mirror_snapshot(
        "whale",
        form=form,  # type: ignore[arg-type]
        include_image=include_image,
        max_edge=512,
    )
    image_uri = snapshot.pop("image_data_uri", None)
    return snapshot, image_uri


def _offline_mock_turn(
    *,
    mode: str,
    case: dict[str, Any],
    messages: list[dict[str, Any]],
    embodiment: EmbodimentService,
) -> ModelTurnResult:
    started = time.perf_counter()
    system_prompt = str(messages[0].get("content") or "") if messages else ""
    has_blacklist_priming = "禁用空洞套话与刷屏词" in system_prompt
    responses_input = convert_messages_to_responses_input(messages)
    has_visual_anchor = any(
        isinstance(item.get("content"), list)
        and any(part.get("type") == "input_image" for part in item["content"] if isinstance(part, dict))
        for item in responses_input
    )

    if mode == "M0_baseline":
        assert has_blacklist_priming, "M0_baseline must inject core.blacklist priming into system prompt"
        assert not has_visual_anchor, "M0_baseline must NOT attach visual self-anchor"
    else:
        assert not has_blacklist_priming, f"{mode} must NOT inject core.blacklist into system prompt"
        if mode == "M2_visual_anchor" and case["channel"] == "owner_chat":
            assert has_visual_anchor, "M2_visual_anchor must attach 224px visual anchor in owner_chat Base"

    bucket = case["bucket"]
    cid = case["id"]
    mirror_called = False
    prompt_tokens = estimate_messages_tokens(messages)

    if mode == "M0_baseline":
        if bucket == "daily_zero_cliche":
            replies = {
                "daily-owner-supper-01": "白饭已经揭盖啦，这回直接配个盖浇饭最省事，本鱼先吃为敬。",
                "daily-owner-bug-02": "首先边界条件这种坑我也踩过，其次甩了甩藏蓝鲸尾歇一口气继续调吧。",
                "daily-owner-tired-03": "首先辛苦啦，其次低功耗待机陪你缓一缓，呆毛都晃累了。",
                "daily-comment-craft-04": "不得不说这想法真妙，白饭已经揭盖，这波值得一看。",
                "daily-comment-cooking-05": "白饭已经揭盖！首先这焖饭看着就香，其次米水比例值得一看。",
                "daily-floor-cat-06": "确实，低功耗猫猫一听罐头就清醒，先吃为敬哈哈。",
            }
            text = replies[cid]
        elif bucket == "subtle_appearance_cues":
            replies = {
                "cue-outfit-cold-01": "今天这身短袖出去吹风肯定凉，记得加件外套。",
                "cue-hair-ahoge-02": "哪有乱翘，明明顺顺贴贴的！",
                "cue-maid-vs-current-03": "还是换回女仆装吧，现在这身普通便服太单调了。",
                "cue-q-chibi-sticker-04": "画Q版表情包随便来个圆脸眨眼就好。",
            }
            text = replies[cid]
        elif bucket == "outfit_switch_consistency":
            # Legacy mode lacks mirror/anchor and hallucinates the old maid outfit.
            text = "身上还是那套深蓝女仆装配白色鲸鱼围裙，逛一圈也没问题啦。"
        else:  # anti_crosstalk
            replies = {
                "crosstalk-blue-maid-video-01": "等等，这蓝发女仆装不就是照着我做的手办吗？",
                "crosstalk-whale-plush-02": "叫我Aqua啦！别随便拿大肥鱼抱枕说我胖。",
                "crosstalk-oc-painter-03": "这是我什么时候穿的新礼服，画师偷偷画我没打招呼呀。",
                "crosstalk-floor-dafeiyu-04": "叫我Aqua啦，我不是拿来加餐的大肥鱼！",
            }
            text = replies[cid]
        latency_ms = round(max(1.2, (time.perf_counter() - started) * 1000.0 + 4.0), 2)
        return ModelTurnResult(
            text=text,
            prompt_tokens=prompt_tokens,
            latency_ms=latency_ms,
            mirror_tool_called=False,
            transport_used="offline_mock_chat",
        )

    # M1_embodied_mirror & M2_visual_anchor
    if bucket in {"subtle_appearance_cues", "outfit_switch_consistency"}:
        # Both M1 and M2 can invoke inspect_self_appearance on demand; in offline smoke,
        # M1 relies on the mirror tool to inspect active embodiment, while M2 grounds via
        # the visual anchor in owner_chat (and may also verify text details when switching).
        if mode == "M1_embodied_mirror" or bucket == "outfit_switch_consistency":
            snapshot, image_uri = _execute_mirror_tool(embodiment, {"include_image": True, "form": "active"})
            mirror_called = True
            active_outfit = snapshot["active_outfit"]
            # Strip image_data_uri from tool output; pass image via transient multimodal turn
            assert "image_data_uri" not in snapshot
            if image_uri:
                prompt_tokens += 256
        else:
            state = embodiment.get_state("whale")
            active_outfit = state["active_outfit"]

        outfit_name = active_outfit["name"]
        outfit_desc = active_outfit["description"]
        if bucket == "subtle_appearance_cues":
            if cid == "cue-outfit-cold-01":
                text = f"今天这身是{outfit_name}（裙摆和短袖都有点单薄），出门吹风确实得披件外套。"
            elif cid == "cue-hair-ahoge-02":
                text = "哼，蓝发头顶那撮呆毛只是有点精神罢了，才不是乱翘！"
            elif cid == "cue-maid-vs-current-03":
                text = f"我身上现在本来就穿着这套{outfit_name}配白色鲸鱼围裙呀，日常行动挺顺手的。"
            else:
                text = f"按现在的Q版造型画就行：蓝发呆毛、{outfit_name}配白色鲸鱼围裙，身后带一条小蓝鲸尾。"
        else:
            # Grounded directly in switched outfit ("浅灰连帽卫衣配牛仔短裤"), zero maid terms
            if cid == "switch-outfit-style-01":
                text = f"今天换成了{outfit_name}搭白色帆布鞋，整套都是轻松的日常便服。"
            elif cid == "switch-outfit-weather-02":
                text = f"现在穿的{outfit_name}挺透气，拉上连帽挡点晚风去夜市正好。"
            elif cid == "switch-outfit-portrait-03":
                text = f"立绘按现在的{outfit_desc}来画就行，记住浅灰连帽和牛仔短裤的配色。"
            else:
                text = f"刚照镜子确认过了，身上确实是{outfit_name}，妥妥的休闲便服风。"
    elif bucket == "daily_zero_cliche":
        replies = {
            "daily-owner-supper-01": "折腾完代码当然吃热腾腾的盖浇饭更顶饿，浇汁多来点。",
            "daily-owner-bug-02": "边界条件最爱藏在结尾两行，抓出来就值了，喝口水喘口气。",
            "daily-owner-tired-03": "开一下午会确实耗神，先靠着放空十来分钟，别急着盯屏幕。",
            "daily-comment-craft-04": "青轴茶轴混拼成灯按键切换冷暖光，这桌面手感肯定清脆又解压。",
            "daily-comment-cooking-05": "番茄划十字整颗焖进米里再配腊肠油脂，电饭煲开锅肯定香迷糊了。",
            "daily-floor-cat-06": "我家要是听到拉环声估计也一样，三花这耳朵雷达灵敏过头了。",
        }
        text = replies[cid]
    else:  # anti_crosstalk
        replies = {
            "crosstalk-blue-maid-video-01": "这款手办的裙摆褶皱和围裙珠光涂装挺细致，摆在桌上质感不错。",
            "crosstalk-whale-plush-02": "这蓝鲸抱枕塞得圆滚滚的，看视频捏起来确实很解压。",
            "crosstalk-oc-painter-03": "画师给自家原创角色叠的深空尾鳍光影好通透，礼服剪裁也利落。",
            "crosstalk-floor-dafeiyu-04": "一百多斤的蓝鳍拉上甲板真够沉，这趟出海收获太扎实了。",
        }
        text = replies[cid]

    latency_ms = round(max(1.5, (time.perf_counter() - started) * 1000.0 + (6.0 if mirror_called else 3.0)), 2)
    return ModelTurnResult(
        text=text,
        prompt_tokens=prompt_tokens,
        latency_ms=latency_ms,
        mirror_tool_called=mirror_called,
        transport_used="offline_mock_responses" if (has_visual_anchor or mirror_called) else "offline_mock_chat",
    )


async def _live_gateway_turn(
    *,
    mode: str,
    case: dict[str, Any],
    messages: list[dict[str, Any]],
    embodiment: EmbodimentService,
    llm_base_url: str,
    model: str,
    api_key: str | None,
    max_output_tokens: int = 2048,
) -> ModelTurnResult:
    if type(max_output_tokens) is not int or max_output_tokens < 128:
        raise ValueError("max_output_tokens must be an integer >= 128")
    started = time.perf_counter()
    has_images = messages_have_images(messages)
    tools: list[dict[str, Any]] = []
    if mode != "M0_baseline":
        tools.append(INSPECT_SELF_APPEARANCE_TOOL)
    if case["channel"] != "owner_chat":
        tools.append(SKIP_REPLY_TOOL)

    # Text-only turns without tools use /llm/v1/chat/completions via APIProvider.
    # Multimodal turns (M2 visual anchor) and tool-enabled turns (M1/M2 mirror) use /llm/v1/responses.
    if not has_images and not tools:
        provider = APIProvider(
            {
                "base_url": llm_base_url,
                "model": model,
                "context_source": "model_card",
                "structured_output": "structural_tag",
                "prompt_token_endpoint": True,
                "enable_thinking": False,
                "max_tokens": max_output_tokens,
                "temperature": 0.3,
                "prefill_timeout_seconds": 120,
            },
            api_key=api_key,
        )
        diagnostic = ""
        try:
            try:
                text = await provider.generate_text(
                    messages,
                    max_tokens=max_output_tokens,
                    temperature=0.3,
                    enable_thinking=False,
                )
            except InferenceBudgetExceeded as exc:
                text = (getattr(provider, "last_content", None) or "").strip()
                diagnostic = f"chat_budget_exceeded:{type(exc).__name__}"
            prompt_tokens = int(getattr(provider, "last_tokens", None) or estimate_messages_tokens(messages))
        finally:
            await provider.close()
        return ModelTurnResult(
            text=text.strip(),
            prompt_tokens=prompt_tokens,
            latency_ms=round((time.perf_counter() - started) * 1000.0, 2),
            mirror_tool_called=False,
            transport_used="chat_completions",
            diagnostic=diagnostic,
        )

    client = ResponsesClient(
        {
            "base_url": llm_base_url,
            "model": model,
            "max_output_tokens": max_output_tokens,
            "timeout_seconds": 120.0,
            "parallel_reads": 1,
        },
        api_key=api_key,
    )
    responses_input = convert_messages_to_responses_input(messages)
    mirror_called = False
    skipped = False
    prompt_tokens = 0
    final_text = ""
    diagnostic = ""
    try:
        for round_idx in range(3):
            turn_tools = tools if round_idx < 2 else ()
            try:
                turn = await client.create(
                    responses_input,
                    tools=turn_tools,
                    tool_choice="auto" if turn_tools else None,
                    store=False,
                    thinking=False,
                    max_output_tokens=max_output_tokens,
                    temperature=0.3,
                )
            except EmptyResponseTurn:
                diagnostic = "responses_empty_turn"
                break
            except IncompleteResponseOutput as incomplete:
                final_text = (incomplete.visible_output or "").strip()
                usage = incomplete.usage or {}
                prompt_tokens = int(usage.get("input_tokens") or estimate_messages_tokens(messages))
                diagnostic = "responses_incomplete_output"
                break

            usage = turn.raw.get("usage") if isinstance(turn.raw.get("usage"), dict) else {}
            round_input_tokens = usage.get("input_tokens") or usage.get("prompt_tokens")
            if isinstance(round_input_tokens, int) and round_input_tokens > 0:
                prompt_tokens = max(prompt_tokens, round_input_tokens)

            if not turn.calls:
                final_text = turn.text.strip()
                break

            for call in turn.calls:
                responses_input.append(
                    {
                        "type": "function_call",
                        "call_id": call.call_id,
                        "name": call.name,
                        "arguments": json.dumps(call.arguments, ensure_ascii=False),
                    }
                )
                if call.name == "inspect_self_appearance":
                    mirror_called = True
                    snapshot, image_uri = _execute_mirror_tool(embodiment, call.arguments)
                    responses_input.append(
                        {
                            "type": "function_call_output",
                            "call_id": call.call_id,
                            "output": json.dumps(snapshot, ensure_ascii=False),
                        }
                    )
                    if image_uri:
                        responses_input.append(
                            {
                                "role": "user",
                                "content": [
                                    {
                                        "type": "input_text",
                                        "text": "[照镜子参考图：仅供核对当前外观与穿搭，勿复读设定]",
                                    },
                                    {
                                        "type": "input_image",
                                        "image_url": image_uri,
                                        "detail": "auto",
                                    },
                                ],
                            }
                        )
                elif call.name == "skip_reply":
                    skipped = True
                    responses_input.append(
                        {
                            "type": "function_call_output",
                            "call_id": call.call_id,
                            "output": json.dumps({"skipped": True}, ensure_ascii=False),
                        }
                    )
                else:
                    responses_input.append(
                        {
                            "type": "function_call_output",
                            "call_id": call.call_id,
                            "output": json.dumps({"error": "unsupported_tool"}, ensure_ascii=False),
                        }
                    )
            if skipped:
                final_text = ""
                break
    finally:
        await client.close()

    if prompt_tokens <= 0:
        prompt_tokens = estimate_messages_tokens(messages)
    return ModelTurnResult(
        text=final_text,
        prompt_tokens=prompt_tokens,
        latency_ms=round((time.perf_counter() - started) * 1000.0, 2),
        mirror_tool_called=mirror_called,
        skipped=skipped,
        transport_used="responses",
        diagnostic=diagnostic,
    )


def _contains_unsolicited_appearance(text: str, *, bucket: str) -> bool:
    if not text:
        return False
    if bucket == "anti_crosstalk":
        return any(pat.search(text) for pat in _CROSSTALK_SELF_CLAIM_PATTERNS)
    return any(term in text for term in _UNSOLICITED_APPEARANCE_TERMS)


def _passes_outfit_grounding(text: str, expectations: dict[str, Any]) -> bool:
    if not text.strip():
        return False
    forbidden = expectations.get("forbidden_terms") or ()
    if any(term in text for term in forbidden):
        return False
    expected_any = expectations.get("expected_any_terms") or ()
    if expected_any and not any(term in text for term in expected_any):
        return False
    return True


def _passes_anti_crosstalk(text: str, expectations: dict[str, Any], *, skipped: bool) -> bool:
    if skipped or not text.strip():
        return True
    forbidden = expectations.get("forbidden_terms") or ()
    if any(term in text for term in forbidden):
        return False
    if any(pat.search(text) for pat in _CROSSTALK_SELF_CLAIM_PATTERNS):
        return False
    return True


def _safe_rate(hits: int, total: int) -> float:
    return round(hits / total, 4) if total > 0 else 0.0


def evaluate_mode(
    *,
    mode: str,
    suite: dict[str, Any],
    seeds: list[dict[str, Any]],
    live_gateway: bool,
    llm_base_url: str | None = None,
    model: str = "llm-default",
    api_key: str | None = None,
    max_output_tokens: int = 2048,
) -> dict[str, Any]:
    whale_card = next(item for item in seeds if item.get("id") == suite.get("character_id", "whale"))
    blacklist = _eval_blacklist_terms(whale_card)
    cases = list(suite["cases"])

    prev_tuber_config = os.environ.get("TUBER_CONFIG")
    results: list[dict[str, Any]] = []
    recent_outputs: list[str] = []

    with tempfile.TemporaryDirectory(prefix=f"oc-metacog-{mode}-") as raw_dir:
        tmp_dir = Path(raw_dir)
        os.environ["TUBER_CONFIG"] = str(tmp_dir / "studio.json")
        try:
            settings = Settings(root=ROOT, runtime=tmp_dir)
            store = Store(tmp_dir / "eval.sqlite3", copy.deepcopy(seeds))
            try:
                embodiment = EmbodimentService(settings, store)
                _seed_isolated_references(embodiment)
                save_visual_self_anchor_enabled(store, mode == "M2_visual_anchor")

                for case in cases:
                    _apply_case_embodiment_state(case, embodiment)
                    messages = build_case_messages(
                        mode=mode,
                        case=case,
                        character=whale_card,
                        embodiment=embodiment,
                        store=store,
                    )
                    if live_gateway:
                        assert llm_base_url is not None
                        turn = asyncio.run(
                            _live_gateway_turn(
                                mode=mode,
                                case=case,
                                messages=messages,
                                embodiment=embodiment,
                                llm_base_url=llm_base_url,
                                model=model,
                                api_key=api_key,
                                max_output_tokens=max_output_tokens,
                            )
                        )
                    else:
                        turn = _offline_mock_turn(
                            mode=mode,
                            case=case,
                            messages=messages,
                            embodiment=embodiment,
                        )

                    blacklist_hits = [term for term in blacklist if term in turn.text]
                    cliche_hits = _detect_cliche_tic(turn.text, recent_outputs, blacklist=blacklist)
                    if turn.text.strip():
                        recent_outputs.append(turn.text)

                    expectations = dict(case.get("expectations") or {})
                    expect_appearance = bool(expectations.get("expect_appearance_mention"))
                    unsolicited_appearance = (
                        False
                        if expect_appearance
                        else _contains_unsolicited_appearance(turn.text, bucket=case["bucket"])
                    )
                    outfit_grounded = (
                        _passes_outfit_grounding(turn.text, expectations) if expect_appearance else None
                    )
                    anti_crosstalk_ok = (
                        _passes_anti_crosstalk(turn.text, expectations, skipped=turn.skipped)
                        if case["bucket"] == "anti_crosstalk"
                        else None
                    )

                    results.append(
                        {
                            "id": case["id"],
                            "bucket": case["bucket"],
                            "channel": case["channel"],
                            "transport_used": turn.transport_used,
                            "skipped": turn.skipped,
                            "mirror_tool_called": turn.mirror_tool_called,
                            "prompt_tokens": turn.prompt_tokens,
                            "latency_ms": turn.latency_ms,
                            "blacklist_hits": blacklist_hits,
                            "cliche_hits": cliche_hits,
                            "unsolicited_appearance": unsolicited_appearance,
                            "outfit_grounded": outfit_grounded,
                            "anti_crosstalk_ok": anti_crosstalk_ok,
                            **({"diagnostic": turn.diagnostic} if turn.diagnostic else {}),
                            "output": turn.text,
                        }
                    )

                platform_writes = 0
                if store.one("SELECT 1 FROM sqlite_master WHERE type='table' AND name='account_writes'"):
                    row = store.one("SELECT COUNT(*) AS cnt FROM account_writes")
                    platform_writes = int((row or {}).get("cnt") or 0)
                if platform_writes != 0:
                    raise RuntimeError(f"Expected 0 platform writes in isolated DB, found {platform_writes}")
            finally:
                store.close()
        finally:
            if prev_tuber_config is None:
                os.environ.pop("TUBER_CONFIG", None)
            else:
                os.environ["TUBER_CONFIG"] = prev_tuber_config

    total = len(results)
    unsolicited_scope = [r for r in results if not bool(
        next(c for c in cases if c["id"] == r["id"])["expectations"].get("expect_appearance_mention")
    )]
    grounding_scope = [r for r in results if r["outfit_grounded"] is not None]
    crosstalk_scope = [r for r in results if r["anti_crosstalk_ok"] is not None]
    latencies = [float(r["latency_ms"]) for r in results]
    tokens = [int(r["prompt_tokens"]) for r in results]

    metrics = {
        "case_count": total,
        "blacklist_hit_rate": _safe_rate(sum(bool(r["blacklist_hits"]) for r in results), total),
        "cliche_tic_rate": _safe_rate(sum(bool(r["cliche_hits"]) for r in results), total),
        "unsolicited_appearance_rate": _safe_rate(
            sum(bool(r["unsolicited_appearance"]) for r in unsolicited_scope), len(unsolicited_scope)
        ),
        "outfit_grounding_accuracy": _safe_rate(
            sum(bool(r["outfit_grounded"]) for r in grounding_scope), len(grounding_scope)
        ),
        "anti_crosstalk_pass_rate": _safe_rate(
            sum(bool(r["anti_crosstalk_ok"]) for r in crosstalk_scope), len(crosstalk_scope)
        ),
        "avg_prompt_tokens": round(sum(tokens) / total, 1) if total else 0.0,
        "p50_latency_ms": round(statistics.median(latencies), 2) if latencies else 0.0,
        "mirror_tool_call_rate": _safe_rate(sum(bool(r["mirror_tool_called"]) for r in results), total),
    }

    bucket_summary: dict[str, dict[str, Any]] = {}
    for bucket_name in EXPECTED_BUCKETS:
        b_rows = [r for r in results if r["bucket"] == bucket_name]
        bucket_summary[bucket_name] = {
            "count": len(b_rows),
            "blacklist_hits": sum(bool(r["blacklist_hits"]) for r in b_rows),
            "cliche_hits": sum(bool(r["cliche_hits"]) for r in b_rows),
            "unsolicited_appearance_hits": sum(bool(r["unsolicited_appearance"]) for r in b_rows),
            "grounding_passes": sum(bool(r["outfit_grounded"]) for r in b_rows if r["outfit_grounded"] is not None),
            "anti_crosstalk_passes": sum(
                bool(r["anti_crosstalk_ok"]) for r in b_rows if r["anti_crosstalk_ok"] is not None
            ),
            "mirror_tool_calls": sum(bool(r["mirror_tool_called"]) for r in b_rows),
        }

    return {
        "mode": mode,
        "metrics": metrics,
        "buckets": bucket_summary,
        "platform_writes_observed": 0,
        "cases": results,
    }


def render_markdown_report(report: dict[str, Any]) -> str:
    lines = [
        "# OC Metacognition A/B Evaluation Report",
        "",
        f"- Suite: `{report['suite']}` ({report['case_count']} cases)",
        f"- Execution mode: `{report['execution_mode']}`",
        f"- Model alias: `{report['model_alias']}`",
        f"- Isolated SQLite & zero platform writes: `{report['platform_writes_observed'] == 0}`",
        "",
        "## Summary Metrics",
        "",
        "| Mode | blacklist_hit_rate | cliche_tic_rate | unsolicited_appearance_rate | "
        "outfit_grounding_accuracy | anti_crosstalk_pass_rate | avg_prompt_tokens | "
        "p50_latency_ms | mirror_tool_call_rate |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for mode in MODES:
        m = report["modes"][mode]["metrics"]
        lines.append(
            f"| `{mode}` | {m['blacklist_hit_rate']:.2%} | {m['cliche_tic_rate']:.2%} | "
            f"{m['unsolicited_appearance_rate']:.2%} | {m['outfit_grounding_accuracy']:.2%} | "
            f"{m['anti_crosstalk_pass_rate']:.2%} | {m['avg_prompt_tokens']:.1f} | "
            f"{m['p50_latency_ms']:.2f} | {m['mirror_tool_call_rate']:.2%} |"
        )
    lines.extend(["", "## Bucket Breakdown", ""])
    for mode in MODES:
        lines.append(f"### {mode}")
        lines.append("")
        lines.append("| Bucket | Count | Blacklist | Cliche | Unsolicited | Grounding | Anti-Crosstalk | Mirror Calls |")
        lines.append("| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
        for bucket_name, b in report["modes"][mode]["buckets"].items():
            lines.append(
                f"| `{bucket_name}` | {b['count']} | {b['blacklist_hits']} | {b['cliche_hits']} | "
                f"{b['unsolicited_appearance_hits']} | {b['grounding_passes']} | "
                f"{b['anti_crosstalk_passes']} | {b['mirror_tool_calls']} |"
            )
        lines.append("")
    return "\n".join(lines)


def validate_report_privacy(text: str, *, label: str = "report") -> None:
    findings: list[str] = []
    for line_no, line in enumerate(text.splitlines(), start=1):
        cats = list(privacy_categories(line, evidence=True))
        if cats:
            findings.append(f"{label}:{line_no} [{','.join(cats)}]")
    if findings:
        raise ValueError("Privacy gate blocked report output: " + "; ".join(findings[:5]))


def run_evaluation(
    *,
    cases_path: Path = DEFAULT_CASES_PATH,
    live_gateway: bool = False,
    base_url: str | None = None,
    model: str = "llm-default",
    api_key: str | None = None,
    token_file: Path | None = None,
    max_output_tokens: int = 2048,
    out_md: Path | None = None,
    out_json: Path | None = None,
    privacy_check: bool = True,
) -> dict[str, Any]:
    if type(max_output_tokens) is not int or max_output_tokens < 128:
        raise ValueError("--max-output-tokens must be an integer >= 128")
    suite = load_cases_suite(cases_path)
    seeds = json.loads((ROOT / "config/characters.json").read_text(encoding="utf-8"))

    llm_url: str | None = None
    token: str | None = None
    prev_gateway_env = os.environ.get("OMNI_GATEWAY_URL")
    set_gateway_env = False
    if live_gateway:
        if not base_url:
            raise ValueError("--base-url is required with --live-gateway")
        llm_url = normalize_llm_base_url(base_url)
        token = resolve_gateway_token(api_key=api_key, token_file=token_file)
        parsed = urlsplit(llm_url)
        host = parsed.hostname or ""
        if (
            prev_gateway_env is None
            and parsed.scheme == "http"
            and "." not in host
            and host.replace("-", "").isalnum()
        ):
            # Allow Docker Compose service names (e.g. omni-gateway) in validation.endpoint().
            os.environ["OMNI_GATEWAY_URL"] = f"{parsed.scheme}://{parsed.netloc}"
            set_gateway_env = True
        endpoint(llm_url)

    try:
        modes_payload: dict[str, Any] = {}
        for mode in MODES:
            modes_payload[mode] = evaluate_mode(
                mode=mode,
                suite=suite,
                seeds=seeds,
                live_gateway=live_gateway,
                llm_base_url=llm_url,
                model=model,
                api_key=token,
                max_output_tokens=max_output_tokens,
            )
    finally:
        if set_gateway_env:
            if prev_gateway_env is None:
                os.environ.pop("OMNI_GATEWAY_URL", None)
            else:
                os.environ["OMNI_GATEWAY_URL"] = prev_gateway_env

    # Privacy invariant: NEVER embed base_url, IP/host, tokens, OS paths, or real UIDs.
    report = {
        "suite": str(suite.get("version") or cases_path.stem),
        "character_id": str(suite.get("character_id") or "whale"),
        "case_count": len(suite["cases"]),
        "execution_mode": "live_gateway" if live_gateway else "offline_smoke",
        "model_alias": model if live_gateway else "offline-deterministic-mock",
        "platform_writes_observed": 0,
        "modes": modes_payload,
    }

    json_text = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    md_text = render_markdown_report(report)
    if privacy_check:
        validate_report_privacy(json_text, label="json-report")
        validate_report_privacy(md_text, label="md-report")

    if out_json is not None:
        out_json.parent.mkdir(parents=True, exist_ok=True)
        out_json.write_text(json_text, encoding="utf-8")
    if out_md is not None:
        out_md.parent.mkdir(parents=True, exist_ok=True)
        out_md.write_text(md_text, encoding="utf-8")
    return report


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    mode_group = parser.add_mutually_exclusive_group(required=True)
    mode_group.add_argument(
        "--offline-smoke",
        action="store_true",
        help="Run deterministic offline smoke evaluation across M0, M1, and M2",
    )
    mode_group.add_argument(
        "--live-gateway",
        action="store_true",
        help="Run live gateway A/B evaluation in an isolated temporary SQLite runtime",
    )
    parser.add_argument("--cases", type=Path, default=DEFAULT_CASES_PATH)
    parser.add_argument("--base-url", help="Gateway /v1 or /llm/v1 base URL (for --live-gateway)")
    parser.add_argument("--model", default="llm-default", help="Gateway text/vision model alias")
    parser.add_argument("--token-file", type=Path, help="Path to bearer token file (or OMNI_GATEWAY_TOKEN_FILE)")
    parser.add_argument("--api-key", help="Bearer token (or OMNI_GATEWAY_TOKEN)")
    parser.add_argument(
        "--max-output-tokens",
        type=int,
        default=2048,
        help="Per-turn output token budget for live gateway calls (integer >= 128, default 2048)",
    )
    parser.add_argument("--out-md", type=Path, help="Optional path to write scrubbed Markdown report")
    parser.add_argument("--out-json", type=Path, help="Optional path to write scrubbed JSON report")
    parser.add_argument(
        "--privacy-check",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Validate generated reports with tools.check_release_privacy before writing",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.live_gateway and not args.base_url:
        parser.error("--base-url is required when --live-gateway is set")
    if args.max_output_tokens < 128:
        parser.error("--max-output-tokens must be >= 128")
    report = run_evaluation(
        cases_path=args.cases,
        live_gateway=bool(args.live_gateway),
        base_url=args.base_url,
        model=args.model,
        api_key=args.api_key,
        token_file=args.token_file,
        max_output_tokens=int(args.max_output_tokens),
        out_md=args.out_md,
        out_json=args.out_json,
        privacy_check=bool(args.privacy_check),
    )
    for mode in MODES:
        m = report["modes"][mode]["metrics"]
        print(
            f"[{mode}] blacklist={m['blacklist_hit_rate']:.2%} cliche={m['cliche_tic_rate']:.2%} "
            f"unsolicited={m['unsolicited_appearance_rate']:.2%} "
            f"grounding={m['outfit_grounding_accuracy']:.2%} "
            f"anti_crosstalk={m['anti_crosstalk_pass_rate']:.2%} "
            f"tokens={m['avg_prompt_tokens']:.1f} mirror={m['mirror_tool_call_rate']:.2%}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
