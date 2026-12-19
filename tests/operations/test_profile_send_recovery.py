"""Only a temporary identity read can be deferred before attempting a send."""

import asyncio
import time
from types import SimpleNamespace

import httpx
import pytest

from tests.support.operations_helpers import browsing as browsing
from tuber_studio.infra.platforms.bilibili.account import BilibiliAccount
from tuber_studio.infra.platforms.bilibili.client import PlatformReadError


@pytest.mark.parametrize("approved", [False, True])
async def test_temporary_profile_read_keeps_the_same_queue_item_until_reverified(browsing, monkeypatch, approved):
    await browsing.set_enabled(True)
    await browsing.sends.close()
    clock = [time.time()]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    calls, delivered = [], []
    observed = asyncio.Event()

    async def profile():
        calls.append(1)
        if len(calls) == 2:
            observed.set()
            raise PlatformReadError("network", "private diagnostic")
        return {"uid": "100", "name": "verified"}

    runtime = browsing.runtime
    account = BilibiliAccount(browsing.settings, browsing.store, SimpleNamespace(account_profile=profile))
    account.credentials = {"sessdata": "isolated", "uid": "100"}
    monkeypatch.setattr(runtime, "account", account, raising=False)
    assert (await account.refresh())["state"] == "logged_in"
    completed = asyncio.Event()

    async def dispatch(item):
        await runtime.refresh_identity(account_id=item["account_id"])
        delivered.append(item["source_id"])
        completed.set()
        return True

    def queued():
        return browsing.store.one("SELECT * FROM operation_send_items WHERE source_id='fixture'")

    browsing.operations.last_send_error = "earlier queue failure"
    browsing.sends.dispatch = dispatch
    approval = "reviewed" if approved else None
    browsing.sends.enqueue("browsing", "fixture", approval=approval)
    await asyncio.wait_for(observed.wait(), 2)
    async with asyncio.timeout(2):
        while queued() and not queued()["blocked"]:
            await asyncio.sleep(0)
    item = queued()
    assert item and item["blocked"] == "wait" and item["wake_at"] > clock[0]
    assert item["approval"] == approval and "private" not in item["error"]
    assert not delivered and account.status()["state"] == "error"
    assert account.status()["profile"]["uid"] == "100"  # display cache is not authorization
    clock[0] = item["wake_at"] + 1
    browsing.sends.changed.set()
    await asyncio.wait_for(completed.wait(), 2)
    assert delivered == ["fixture"] and len(calls) == 3
    assert not queued() and browsing.operations.last_send_error is None


@pytest.mark.parametrize("failure", [TimeoutError(), httpx.ReadTimeout("reset"),
                                     PlatformReadError("permission", "denied"), ValueError("invalid")])
async def test_profile_failure_classification_never_trusts_stale_data(runtime, failure):
    async def profile():
        raise failure

    account = BilibiliAccount(runtime.settings, runtime.store, SimpleNamespace(account_profile=profile))
    account.credentials = {"sessdata": "isolated"}
    runtime.account = account
    with pytest.raises(ValueError) as error:
        await runtime.refresh_identity(account_id="100")
    assert isinstance(error.value, PlatformReadError) == isinstance(failure, (TimeoutError, httpx.ReadTimeout))
    assert account.status()["state"] == "error"
