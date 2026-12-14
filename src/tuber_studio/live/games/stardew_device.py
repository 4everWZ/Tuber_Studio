"""Local filesystem transport to the isolated SMAPI game process."""

import asyncio
import json
import os
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, Literal
from uuid import UUID

from pydantic import Field

from ...core.models import StrictModel


class DeviceCommand(StrictModel):
    session: UUID
    id: UUID
    epoch: int = Field(ge=0)
    action: Literal["takeover", "release", "turn_right", "next_slot", "till_front", "plant_front", "water_front"]
    target: str | None = Field(default=None, max_length=160)
    item: str | None = Field(default=None, max_length=160)


class StardewDevice:
    def __init__(self, directory):
        self.directory = Path(directory) if directory else None
        if self.directory and not self.directory.is_absolute():
            raise ValueError("实机通信目录需要使用绝对路径")
        self._last_observation: tuple[bool, str | None, int | None, str | None, bool | None] | None = None

    @staticmethod
    def _read(path):
        try:
            return json.loads(path.read_bytes())
        except FileNotFoundError:
            return None

    def status(self):
        snapshot = self._read(self.directory / "state.json") if self.directory else None
        online = bool(snapshot and -1000 <= time.time() * 1000 - snapshot["observed"] < 5000)
        return {"configured": bool(self.directory), "online": online, "state": snapshot}

    def observe_transition(self) -> dict[str, Any]:
        """Inspect device status and surface owner/epoch/session/connectivity transitions."""
        st = self.status()
        state = st.get("state") if isinstance(st.get("state"), dict) else None
        online = bool(st.get("online"))
        session_id = str(state.get("session")) if state and state.get("session") is not None else None
        epoch = int(state["epoch"]) if state and state.get("epoch") is not None else None
        owner = str(state.get("owner")) if state and state.get("owner") is not None else None
        can_act = bool(state.get("can_act")) if state and "can_act" in state else None

        current = (online, session_id, epoch, owner, can_act)
        previous = self._last_observation
        self._last_observation = current

        reasons: list[str] = []
        if st["configured"]:
            if not online:
                reasons.append("disconnect")
            if owner is not None and owner != "studio":
                reasons.append("takeover" if previous and previous[3] == "studio" else "control_owner_changed")
            if previous is not None:
                prev_online, prev_session, prev_epoch, prev_owner, _ = previous
                if prev_online and not online and "disconnect" not in reasons:
                    reasons.append("disconnect")
                if prev_session is not None and session_id != prev_session:
                    reasons.append("session_changed")
                if prev_epoch is not None and epoch != prev_epoch:
                    reasons.append("epoch_changed")
                if prev_owner is not None and owner != prev_owner and "control_owner_changed" not in reasons and "takeover" not in reasons:
                    reasons.append("control_owner_changed")

        invalidated = bool(st["configured"] and (
            not online
            or (owner is not None and owner != "studio")
            or any(r in {"epoch_changed", "session_changed", "takeover", "control_owner_changed", "disconnect"} for r in reasons)
        ))
        return {
            "status": st,
            "configured": st["configured"],
            "online": online,
            "session": session_id,
            "epoch": epoch,
            "owner": owner,
            "can_act": can_act,
            "changed": previous is not None and current != previous,
            "invalidated": invalidated,
            "reasons": reasons,
        }

    async def async_status(self) -> dict[str, Any]:
        """Non-blocking status read offloaded from the asyncio event loop."""
        return await asyncio.to_thread(self.status)

    async def async_observe_transition(self) -> dict[str, Any]:
        """Non-blocking epoch/owner/connectivity transition inspection."""
        return await asyncio.to_thread(self.observe_transition)

    async def async_receipt(self, session: UUID, identity: UUID) -> dict[str, Any] | None:
        """Non-blocking receipt lookup offloaded from the asyncio event loop."""
        return await asyncio.to_thread(self.receipt, session, identity)

    async def async_submit(self, command: DeviceCommand) -> dict[str, Any]:
        """Non-blocking idempotent command submission offloaded from the asyncio event loop."""
        return await asyncio.to_thread(self.submit, command)

    async def async_cancel(self, session: UUID | str, identity: UUID | str) -> dict[str, Any] | None:
        """Non-blocking unclaimed request cancellation offloaded from the asyncio event loop."""
        return await asyncio.to_thread(self.cancel, session, identity)

    async def watch_for_invalidation(
        self,
        on_invalidate: Callable[[dict[str, Any]], Awaitable[Any] | Any],
        *,
        poll_interval: float = 0.2,
        stop_event: asyncio.Event | None = None,
    ) -> None:
        """Watch for owner/epoch/disconnect transitions (<1s latency) without blocking the event loop."""
        interval = max(0.05, min(float(poll_interval), 0.5))
        first_poll = True
        while stop_event is None or not stop_event.is_set():
            transition = await self.async_observe_transition()
            if transition["invalidated"] and (transition["changed"] or first_poll):
                res = on_invalidate(transition)
                if asyncio.iscoroutine(res) or hasattr(res, "__await__"):
                    await res
            first_poll = False
            if stop_event is None:
                await asyncio.sleep(interval)
            else:
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=interval)
                    break
                except TimeoutError:
                    continue

    def receipt(self, session: UUID, identity: UUID):
        if not self.directory:
            return None
        folder = self.directory / str(session)
        binding = self._read(folder / f"{identity}.command")
        if not binding:
            return None
        result = self._read(folder / f"{identity}.result")
        if result:
            return result
        if (folder / f"{identity}.cancelled").exists():
            return binding | {"status": "cancelled"}
        return binding | {"status": "pending" if time.time() * 1000 <= binding["expires"] else "unknown"}

    def submit(self, command: DeviceCommand):
        if not self.directory:
            raise ValueError("尚未连接隔离游戏")
        data = command.model_dump(mode="json")
        previous = self.receipt(command.session, command.id)
        if previous:
            binding = self._read(self.directory / data["session"] / (data["id"] + ".command"))
            if any(binding[k] != v for k, v in data.items()):
                raise ValueError("动作编号已绑定其他请求")
            return previous
        status = self.status()
        state = status["state"]
        if (not status["online"] or state["session"] != data["session"] or
                command.action != "takeover" and state["epoch"] != data["epoch"]):
            raise ValueError("游戏已断开或控制权已变化")
        if command.action not in {"takeover", "release"} and (state["owner"] != "studio" or not state["can_act"]):
            raise ValueError("当前由号主控制或角色不可行动")
        if command.action.endswith("_front"):
            farm = state["farm"]
            equipped = farm["inventory"][farm["slot"]]
            if command.target != farm["front"]["key"] or not equipped or command.item != equipped["item"]:
                raise ValueError("面前地块或手持物品已变化")
        folder = self.directory / data["session"]
        binding = folder / (data["id"] + ".command")
        prefix = "takeover-" if command.action == "takeover" else ""
        with NamedTemporaryFile(dir=folder, delete=False) as tmp:
            tmp.write(json.dumps(data | {"expires": int(time.time() * 1000) + 4000}).encode())
        try:
            try:
                os.link(tmp.name, binding)
            except FileExistsError:
                return self.submit(command)
            # Only the creator publishes. A crash after binding is reconciled by ID.
            os.link(binding, folder / (prefix + data["id"] + ".request"))
        finally:
            Path(tmp.name).unlink(missing_ok=True)
        return self.receipt(command.session, command.id)

    def cancel(self, session, identity):
        if not self.directory:
            return None
        folder = self.directory / str(session)
        try:
            (folder / f"{identity}.request").rename(folder / f"{identity}.cancelled")
        except FileNotFoundError:
            original = self.receipt(session, identity)
            if original and original["status"] in {"pending", "unknown"}:
                return original | {"status": "unknown", "error": "动作可能已执行，请按原编号核对游戏回执"}
            return original
        return {"status": "cancelled", "session": str(session), "id": str(identity)}


def create_stardew_device() -> StardewDevice:
    """Construct the optional local SMAPI bridge transport from environment configuration."""
    return StardewDevice(os.environ.get("TUBER_STARDEW_BRIDGE"))
