"""Isolated platform fixtures for work invitations, attachments and native turns."""

import json
from io import BytesIO

import httpx
from PIL import Image

from tests.support.operations_helpers import BV
from tuber_studio.infra.inference.responses_provider import ResponsesClient


def _resp_calls(resp_id: str, calls: list[tuple[str, str, dict]]) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "id": resp_id,
            "status": "completed",
            "output": [
                {
                    "type": "function_call",
                    "call_id": call_id,
                    "name": name,
                    "arguments": json.dumps(args, ensure_ascii=False),
                }
                for call_id, name, args in calls
            ],
            "usage": {"input_tokens": 30, "output_tokens": 18},
        },
    )


async def _attach_responses(runtime, settings, handler):
    client = ResponsesClient(settings.responses_config, "test-key")
    await client.client.aclose()

    def gateway(request):
        path = request.url.path
        if path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": client.config.model, "max_model_len": 131072}]})
        if path.endswith("/responses/prompt_tokens"):
            return httpx.Response(200, json={"count": max(30, len(request.content) // 4)})
        return handler(request)

    client.client = httpx.AsyncClient(base_url="http://offline.invalid/v1/", transport=httpx.MockTransport(gateway))
    runtime.operation_responses = client
    return client


async def _prepared_row(browsing):
    await browsing.preflight(for_automation=False)
    row, _ = browsing.repo.create_round("100", browsing.runtime.character, browsing.policy(), 0, True)
    return row


def _sample_material(count: int = 1, *, long_text: bool = False):
    segs = [
        {
            "id": f"11:{i}",
            "cid": "11",
            "start": float(i * 10),
            "end": float(i * 10 + 10),
            "text": (f"第{i}段盐水让鸡蛋浮起来。" + ("科普实验细节" * 160 if long_text else "")),
        }
        for i in range(count)
    ]
    return {
        "metadata": {
            "bvid": BV,
            "aid": 42,
            "title": "盐水实验",
            "owner_uid": "200",
            "owner": "盐水实验室",
            "description": "加盐后密度变大 https://example.org/salt",
            "parts": [{"cid": "11", "title": "第一P", "duration": count * 10}],
        },
        "coverage": "all_available_cc",
        "parts": [{"cid": "11", "segments": segs}],
    }


def gif_bytes():
    frames = [Image.new("RGB", (8, 8), color) for color in ("red", "green", "blue")]
    buffer = BytesIO()
    frames[0].save(buffer, format="GIF", save_all=True, append_images=frames[1:], duration=120, loop=0)
    return buffer.getvalue()


IMAGE = "https://i0.hdslb.com/bfs/new_dyn/test.gif"
