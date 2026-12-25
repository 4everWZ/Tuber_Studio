"""Actual owner API and gallery/domain bytes; fixture model validates the image transport."""
import base64
import hashlib
import json
import time
from io import BytesIO
from uuid import uuid4

import httpx
import pytest
from PIL import Image

from tests.support.agent_helpers import CHAT
from tests.support.agent_helpers import studio as studio
from tuber_studio.core.identity import runtime_identity


async def configure_draft(runtime, monkeypatch):
    """Create an isolated actual domain draft; block all remote write attempts."""
    account = "12345"
    dynamics = runtime.browsing.dynamics
    runtime.browsing.discovery.remember_account(account)
    credentials = {"sessdata": "isolated", "csrf": "isolated"}
    for attribute, value in (
        ("credentials", credentials), ("verified_credential", credentials), ("verified_account_id", account),
    ):
        monkeypatch.setattr(dynamics.account, attribute, value)
    monkeypatch.setattr(dynamics.account.adapter, "_sessdata", "isolated")
    monkeypatch.setattr(dynamics.account.adapter, "_csrf", "isolated")
    async def account_id():
        return account
    monkeypatch.setattr(dynamics.account, "account_id", account_id)
    writes = []
    async def no_remote(request):
        writes.append(request.url.path)
        return httpx.Response(400, json={"code": -400})
    await dynamics.account.adapter.client.aclose()
    monkeypatch.setattr(dynamics.account.adapter, "client", httpx.AsyncClient(transport=httpx.MockTransport(no_remote)))
    char = runtime.character
    decision = dynamics._save_decision(char, False, {
        "action": "post", "content": "角色已经写好的生活正文", "reason": "原创角色生活",
        "source_ids": [], "next_evaluation_seconds": 30,
    }, [], schedule=False, account_id=account, decide_image=False,
        generation_identity=runtime_identity(runtime, char, account))
    return [decision["post_id"]], writes


def make_image(color):
    output = BytesIO()
    Image.new("RGB", (24, 24), color).save(output, format="PNG")
    return output.getvalue()


async def upload(client, image, visibility):
    response = await client.post(CHAT + "/attachments", json={
        "name": "same-name.png", "content_base64": base64.b64encode(image).decode(), "visibility": visibility,
    })
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["sha256"] == hashlib.sha256(image).hexdigest()
    return {key: result[key] for key in ("asset_id", "sha256")}


@pytest.mark.asyncio
async def test_owner_image_actual_api_and_exact_draft_asset(studio, monkeypatch):
    runtime, client = studio
    ids, writes = await configure_draft(runtime, monkeypatch)
    observed = []
    original = runtime.browsing.dynamics._post(ids[0])
    async def vision(messages, schema, **kwargs):
        assert schema["title"] == "OwnerImageObservations"
        observations = []
        blocks = messages[-1]["content"]
        for index in range(1, len(blocks), 2):
            asset_id = blocks[index]["text"].split("=")[-1]
            binary = base64.b64decode(blocks[index + 1]["image_url"]["url"].split(",")[1])
            color = Image.open(BytesIO(binary)).getpixel((0, 0))
            description = {(255, 0, 0): "red image", (0, 0, 255): "blue image", (0, 128, 0): "green image"}[color]
            observed.append((asset_id, hashlib.sha256(binary).hexdigest(), description))
            observations.append({"asset_id": asset_id, "description": description})
        return {"observations": observations}

    async def chat_model(messages, schema, **kwargs):
        if schema["title"] == "TurnRoute":
            payload = json.loads(messages[-1]["content"])
            if payload["message"].startswith("将蓝色图片"):
                assert {image["text"] for image in payload["owner_images"]} == {"blue image", "green image"}
                return {"route": "direct_action", "action": "attach_image_to_draft",
                        "reference": str(ids[0]), "publication_channel": "dynamics",
                        "image_asset_id": next(image["asset_id"] for image in payload["owner_images"] if image["text"] == "blue image")}
            assert payload["owner_images"][0]["text"] == "red image"
            return {"route": "chat", "action": "chat"}
        if schema["title"] == "FrontDialogueReply":
            assert "red image" in str(messages)
            return {"reply_markdown": "红色图片"}
        raise AssertionError(schema["title"])

    monkeypatch.setattr(runtime.llm, "generate_json", vision)
    monkeypatch.setattr(runtime.llm, "generate_assistant_json", chat_model, raising=False)
    red, blue = await upload(client, make_image("red"), "conversation"), await upload(client, make_image("blue"), "gallery")
    green = await upload(client, make_image("green"), "gallery")
    response = await client.post(CHAT, json={"request_id": str(uuid4()), "message": "看一下图片", "image_attachments": [red]})
    assert response.status_code == 200, response.text
    assert response.json()["reply_text"] == "红色图片"
    assert response.json()["image_attachments"] == [red | {"visibility": "conversation", "name": "same-name.png"}]
    assert observed == [(red["asset_id"], red["sha256"], "red image")]

    def command(ref):
        return {"request_id": str(uuid4()), "message": f"将图片用于动态草稿 {ids[0]}",
                "image_attachments": [ref], "intent": {"action": "attach_image_to_draft",
                "publication_channel": "dynamics", "reference": str(ids[0]), "image_asset_id": ref["asset_id"]}}

    wrong = blue | {"sha256": "0" * 64}
    response = await client.post(CHAT, json=command(wrong))
    assert response.status_code == 409, response.text
    response = await client.post(CHAT, json=command(red))
    assert response.status_code == 409, response.text
    wrong_selection = command(blue)
    wrong_selection["intent"]["image_asset_id"] = green["asset_id"]
    response = await client.post(CHAT, json=wrong_selection)
    assert response.status_code == 409, response.text
    natural = command(blue)
    natural.pop("intent")
    natural["message"] = f"将蓝色图片用于动态草稿 {ids[0]}"
    natural["image_attachments"] = [green, blue]
    response = await client.post(CHAT, json=natural)
    assert response.status_code == 200, response.text
    assert response.json()["tool_receipt"]["asset_id"] == blue["asset_id"]
    assert response.json()["tool_receipt"]["draft_content_hash"] == original["content_hash"]
    assert response.json()["tool_receipt"]["draft_review_key"] == original["review_key"]
    row = runtime.browsing.dynamics._post(ids[0])
    assert row["content"] == original["content"] and row["content_hash"] == original["content_hash"]
    assert row["meme_id"] == blue["asset_id"]
    assert row["image_ref"]["asset_id"] == blue["asset_id"]
    assert row["image_ref"]["sha256"] == blue["sha256"]
    assert row["status"] == "pending_review" and not row.get("attempted_at") and not row.get("receipt")
    assert not writes
    assert observed[-2:] == [(green["asset_id"], green["sha256"], "green image"), (blue["asset_id"], blue["sha256"], "blue image")]
    # Actual separate task endpoint persists the same observed media as owner evidence.
    task_body = {"request_id": str(uuid4()), "goal": "描述这张已给的图",
                 "image_attachments": [blue], "run_at": time.time() + 3600}
    response = await client.post("/api/v1/agent/tasks", json=task_body)
    assert response.status_code == 200, response.text
    task = runtime.tasks.current(task_body["request_id"])
    receipt = task["steps"][0]["result"]
    assert receipt["asset_id"] == blue["asset_id"] and receipt["text"] == "blue image"
    assert receipt["source_kind"] == "owner_image_visual_observation"
    observations_before = len(observed)
    assert (await client.post("/api/v1/agent/tasks", json=task_body)).status_code == 200
    assert len(observed) == observations_before
    # Clearing the owner chat rotates its scope. Private images are not reusable there.
    assert (await client.delete(CHAT)).status_code == 200
    response = await client.post(CHAT, json={"request_id": str(uuid4()), "message": "看一下图片", "image_attachments": [red]})
    assert response.status_code == 409, response.text
    runtime.pets.catalog.update_availability(blue["asset_id"], enabled=False)
    from tuber_studio.agent.tasks.delegation import visible_steps
    assert all(step["tool"] != "owner_attachment" for step in visible_steps(runtime.tasks, task))
    response = await client.post(CHAT, json=command(blue))
    assert response.status_code == 409, response.text


@pytest.mark.asyncio
@pytest.mark.parametrize("uncertain", [False, True])
async def test_published_image_replacement_same_dynamic_with_native_chat(studio, monkeypatch, uncertain):
    from tuber_studio.infra.platforms.bilibili.client import PublishUncertain
    from tuber_studio.operations.channels.dynamics import drafter as drafter_module
    from tuber_studio.operations.channels.dynamics import publisher as publisher_module

    runtime, client = studio
    ids, platform_requests = await configure_draft(runtime, monkeypatch)
    dynamics = runtime.browsing.dynamics
    post_id = ids[0]
    identifier = "1280000000000000001"
    old, new = await upload(client, make_image("red"), "gallery"), await upload(client, make_image("blue"), "gallery")
    private = await upload(client, make_image("green"), "conversation")
    p = dynamics._post(post_id)
    dynamics.review(post_id, "edit", meme_id=old["asset_id"], review_key=p["review_key"])
    initial_receipt = {"platform": "bilibili", "code": 0, "dynamic_id": identifier}
    dynamics._status(post_id, "published", receipt=initial_receipt)
    original = dynamics._post(post_id)
    original_picture = {"img_src": "https://i0.hdslb.com/bfs/new_dyn/source.png", "img_width": 24, "img_height": 24}
    new_picture = {"img_src": "https://i0.hdslb.com/bfs/new_dyn/replacement.png", "img_width": 24, "img_height": 24}
    remote = {"text": original["content"], "pictures": [original_picture]}
    uploads, edits, observations = [], [], []

    async def read(adapter, target, account):
        assert target == identifier and account == "12345"
        return dict(remote)

    async def upload_only(adapter, image, *, authorized):
        assert authorized()
        assert hashlib.sha256(image["content"]).hexdigest() == new["sha256"]
        uploads.append(image["asset"]["asset_id"])
        return {"url": new_picture["img_src"], "width": 24, "height": 24, "imageType": "png", "original": 1}

    async def write(adapter, target, text, pictures, *, before_send):
        before_send()
        assert target == identifier and text == original["content"] and pictures == [new_picture]
        edits.append((target, text, pictures))
        if uncertain:
            raise PublishUncertain("platform outcome unknown")
        remote["pictures"] = [new_picture]

    async def vision(messages, schema, **kwargs):
        blocks = messages[-1]["content"]
        result = []
        for index in range(1, len(blocks), 2):
            aid = blocks[index]["text"].split("=")[-1]
            raw = base64.b64decode(blocks[index + 1]["image_url"]["url"].split(",")[1])
            color = Image.open(BytesIO(raw)).getpixel((0, 0))
            desc = "blue image" if color == (0, 0, 255) else "green image"
            observations.append((aid, hashlib.sha256(raw).hexdigest()))
            result.append({"asset_id": aid, "description": desc})
        return {"observations": result}

    async def model(messages, schema, **kwargs):
        assert schema["title"] == "TurnRoute"
        payload = json.loads(messages[-1]["content"])
        blue = next(item for item in payload["owner_images"] if item["text"] == "blue image")
        return {"route": "direct_action", "action": "edit_dynamic", "image_asset_id": blue["asset_id"]}

    monkeypatch.setattr(drafter_module, "read_dynamic_caption", read)
    monkeypatch.setattr(publisher_module, "read_dynamic_caption", read)
    monkeypatch.setattr(publisher_module, "upload_image", upload_only)
    monkeypatch.setattr(publisher_module, "edit_dynamic_caption", write)
    monkeypatch.setattr(runtime.llm, "generate_json", vision)
    monkeypatch.setattr(runtime.llm, "generate_assistant_json", model, raising=False)
    edit_path = f"/api/v1/operations/dynamics/posts/{post_id}/edit"
    # Invalid assets and text edits fail before any platform upload or edit.
    bad = await client.post(edit_path, json={"caption": original["content"], "replacement_image": private})
    assert bad.status_code in (400, 409), bad.text
    bad = await client.post(edit_path, json={"caption": original["content"] + "修改文字", "replacement_image": new})
    assert bad.status_code in (400, 409), bad.text
    bad = await client.post(edit_path, json={"caption": original["content"], "replacement_image": new | {"sha256": "0" * 64}})
    assert bad.status_code in (400, 409), bad.text
    # Real natural routing receives actual bytes, chooses the intended gallery asset, and prepares a single edit.
    req = str(uuid4())
    r = await client.post(CHAT, json={"request_id": req, "message": f"将原动态 https://t.bilibili.com/{identifier} 的配图替换为蓝色图片，保留正文",
                                    "image_attachments": [private, new]})
    assert r.status_code == 200, r.text
    result = r.json()
    assert result["tool_receipt"]["action"] == "edit_dynamic"
    assert result["tool_receipt"]["platform_id"] == identifier
    assert result["tool_receipt"]["asset_id"] == new["asset_id"]
    assert result["card"]["data"]["replacement_image"] == new
    assert result["card"]["data"]["status"] == "draft"
    assert observations[-2:] == [(private["asset_id"], private["sha256"]), (new["asset_id"], new["sha256"])]
    assert dynamics._post(post_id)["meme_id"] == old["asset_id"] and not uploads and not edits
    apply_path = f"/api/v1/operations/dynamics/edits/{req}/apply"
    r = await client.post(apply_path)
    assert r.status_code == 200, r.text
    assert uploads == [new["asset_id"]] and len(edits) == 1
    if uncertain:
        assert r.json()["status"] == "pending_verification"
        assert dynamics._post(post_id)["meme_id"] == old["asset_id"]
        r = await client.post(apply_path)
        assert r.json()["status"] == "pending_verification"
        assert len(uploads) == 1 and len(edits) == 1
        remote["pictures"] = [new_picture]  # independent platform readback proves the uncertain edit
        r = await client.post(apply_path)
    assert r.json()["status"] == "applied", r.text
    final = dynamics._post(post_id)
    assert final["content"] == original["content"] and final["content_hash"] == original["content_hash"]
    assert final["receipt"] == initial_receipt and final["published_at"] == original["published_at"]
    assert final["meme_id"] == new["asset_id"] and final["image_ref"] == new
    assert final["image_edit"]["image"] == new and final["image_edit"]["upload"]["url"] == new_picture["img_src"]
    assert (await client.post(apply_path)).json()["status"] == "applied"
    assert len(uploads) == 1 and len(edits) == 1 and not platform_requests
