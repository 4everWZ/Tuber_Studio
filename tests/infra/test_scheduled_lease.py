import json
from types import SimpleNamespace

import httpx
import pytest

from tuber_studio.infra.inference import lifecycle
from tuber_studio.infra.inference.http_api import inference_model_card


@pytest.mark.asyncio
@pytest.mark.parametrize("path,resource", [("/llm/v1/", "llm"), ("/v1/", "omni")])
async def test_passive_discovery_then_generation(path, resource):
    requests = []

    def serve(request):
        requests.append(request.method)
        if request.method == "POST":
            assert request.url.path == path + "lifecycle/leases"
            assert json.loads(request.content)["resources"] == [resource]
            return httpx.Response(200, json={"enabled": True})
        if "POST" not in requests:
            return httpx.Response(503, headers={"X-Omni-Lifecycle": "cold"})
        return httpx.Response(200, json={"data": [{"id": "foo", "max_model_len": 8192}]})

    async with httpx.AsyncClient(base_url="http://localhost" + path, transport=httpx.MockTransport(serve)) as client:
        with pytest.raises(httpx.HTTPStatusError):
            await inference_model_card(client, "foo")
        assert requests == ["GET"]
        card = await inference_model_card(client, "foo", for_generation=True)
        assert card["max_model_len"] == 8192
        assert requests == ["GET", "GET", "POST", "GET"]


@pytest.mark.asyncio
async def test_window_lease_reuses_client_and_releases_on_pause(monkeypatch):
    requests = []

    def serve(request):
        requests.append(request)
        return httpx.Response(200, json={"enabled": True})

    def client(config, key):
        return httpx.AsyncClient(base_url=config["base_url"], transport=httpx.MockTransport(serve))

    monkeypatch.setattr(lifecycle, "api_client", client)
    ops = SimpleNamespace(accepting_work=False, autonomous_window_open=lambda: True)
    settings = SimpleNamespace(provider_key=lambda _: "test", data={"omni": {"base_url": "http://localhost/v1"}})
    lease = lifecycle.ScheduledTextLease(SimpleNamespace(settings=settings, operations=ops))
    await lease.reconcile()
    assert not requests
    ops.accepting_work = True
    await lease.reconcile()
    await lease.reconcile()
    assert lease.state == "ready" and len(requests) == 1
    lease._next = 0
    await lease.reconcile()
    assert json.loads(requests[0].content) == json.loads(requests[1].content)
    ops.autonomous_window_open = lambda: False
    await lease.reconcile()
    assert lease.state == "idle" and len(requests) == 3
    assert requests[-1].method == "DELETE"
    assert requests[-1].url.path.endswith("/" + json.loads(requests[0].content)["client_id"])
