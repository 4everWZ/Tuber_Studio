"""Offline evidence from the real attachment pipeline, shared by HTTP and browser checks."""

import asyncio
import hashlib
import io

import httpx
from PIL import Image

from tuber_studio.infra.media.image_backends import OmniGatewayImageBackend
from tuber_studio.operations.channels.attachments import images as ops
from tuber_studio.persona.characters.references import Reference


def trial_png(color):
    out = io.BytesIO()
    Image.new("RGB", (1024, 1024), color).save(out, "PNG")
    return out.getvalue()


def install_trials(runtime, monkeypatch):
    runtime.store.set("illustration_policy", {"use_memes": False, "generate_images": True})
    trials = {"prompt": "private-prompt", "revision": "private-v1", "png": trial_png("red"), "seq": 0}
    reference = trial_png("white")
    ref = Reference(reference, hashlib.sha256(reference).hexdigest(), "upload")

    async def choose(*args):
        return ops.ImageBrief(variant="q", kind="scene", prompt=trials["prompt"])

    def gateway(request):
        if request.url.path.endswith("/capabilities"):
            return httpx.Response(404)
        if request.method == "POST":
            trials["seq"] += 1
            return httpx.Response(202, json={"id": f"{trials['seq']:032x}"})
        if request.url.path.endswith("/result"):
            return httpx.Response(200, content=trials["png"], headers={"content-type": "image/png"})
        return httpx.Response(200, json={
            "state": trials.get("state", "completed"), "model": "private-model",
            "revision": trials["revision"], "error": "private-error",
        })

    monkeypatch.setattr(ops, "choose", choose)
    monkeypatch.setattr(ops, "resolve_reference", lambda *args, **kwargs: ref)
    kwargs = {"base_url": "http://gateway.example/v1/", "transport": httpx.MockTransport(gateway)}
    backend = OmniGatewayImageBackend(
        client_factory=lambda: httpx.AsyncClient(**kwargs), sync_client_factory=lambda: httpx.Client(**kwargs),
    )
    runtime.plugins.get_registry("image_backend").register(backend, replace=True)
    return trials


async def render_trial(runtime, key, *, channel="dynamic", fail=False):
    images = runtime.operation_images
    scope = ops.ImageScope(
        character_id=runtime.character["id"], account_id=runtime.account.display_account_id(), channel=channel, source_id=key,
    )
    job = images.decide(scope, request_key=key, context={}, draft="private-draft")
    if fail:
        images.start()
        try:
            async with asyncio.timeout(3):
                while images.status(scope, job["job_id"])["status"] != "failed":
                    await asyncio.sleep(0.01)
        finally:
            await images.close()
        return job["job_id"]
    await images._process(runtime.store.one("SELECT * FROM operation_image_jobs WHERE job_id=?", (job["job_id"],)))
    return images.status(scope, job["job_id"])["artifact_id"]
