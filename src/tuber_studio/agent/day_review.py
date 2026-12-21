"""React to a completed operating period; this service cannot publish or schedule a post."""
import asyncio
import logging

from ..persona.memory.day_review import Reflection
from .owner_model import generate_owner_command

_LOG = logging.getLogger(__name__)


class ReviewDeferred(RuntimeError):
    """The next autonomous model call must wait for an allowed operating window."""


class DayReviewWorker:
    def __init__(self, runtime, material):
        self.runtime = runtime
        self.reviews = runtime.world_state.reviews
        self.material = material
        self.worker = None
        self.generation = 0

    def wake(self):
        if not self._permitted():
            return
        self.generation += 1
        if self.worker is None or self.worker.done():
            if self.reviews.pending() or self.reviews.pending_home():
                self.worker = asyncio.create_task(self._drain())

    async def close(self):
        if self.worker:
            self.worker.cancel()
            await asyncio.gather(self.worker, return_exceptions=True)

    async def _drain(self):
        while self._permitted():
            generation = self.generation
            try:
                await self._process_pending()
            except ReviewDeferred:
                if self.generation == generation or not self._permitted():
                    return
                continue
            if self.generation == generation:
                return

    async def _process_pending(self):
        for row in self.reviews.pending():
            try:
                await self._complete(row)
            except ReviewDeferred:
                raise
            except PermissionError:
                self.reviews.settle(row, "withdrawn")
            except Exception as error:
                self.reviews.settle(row, "unavailable")
                _LOG.warning("Private review incomplete (%s)", type(error).__name__)
        for row in self.reviews.pending_home():
            try:
                await self._consider_home(row)
            except ReviewDeferred:
                raise
            except Exception as error:
                self.reviews.settle_home(row)
                _LOG.warning("Private home proposal incomplete (%s)", type(error).__name__)

    def _permitted(self):
        operations = self.runtime.operations
        window_open = getattr(operations, "autonomous_window_open", None)
        return operations.accepting_work and not operations.policy()["emergency"] and (
            window_open is None or window_open()
        )

    def _bound(self, row):
        runtime = self.runtime
        scope = tuple(runtime.tasks.identity())
        character = runtime.character
        expected = (row["account_id"], row["character_id"], row["version"])

        def verify():
            if (tuple(scope[:3]) != expected or scope != tuple(runtime.tasks.identity())
                    or runtime.operations.policy()["emergency"]):
                raise PermissionError("运营日所属身份已变化")
            self.reviews.verify(row)

        def verify_model():
            verify()
            if not self._permitted():
                raise ReviewDeferred("每日自主运营窗口未开放")

        async def model(instruction, content, schema_model, **options):
            verify_model()
            return await generate_owner_command(
                runtime, instruction, content, schema_model, background=True, verify=verify_model, **options,
            )

        verify_model()
        return character, verify, model

    async def _complete(self, row):
        runtime = self.runtime
        character, verify, model = self._bound(row)
        facts = self.material(row)
        prior = next((item for item in self.reviews.view(row["account_id"], character)
                      if item.day < row["day"] and item.reflection and item.reflection.next_idea), None)
        if prior:
            facts["earlier_intention"] = {"day": prior.day, "idea": prior.reflection.next_idea}
        # Only public activity and counts enter the private reflection. Keep both
        # private correspondence and the resulting recollection out of public inputs.
        entry = None
        try:
            entry = await model(
                "这是留给自己的睡前回顾。挑一件今天惦记的事，记下自己的感受和还想做什么。"
                "没有新想法可以留空。区分看过的材料和已完成的事。",
                {"name": character["name"], "day": row["day"], "activity": facts},
                Reflection,
            )
        except (ReviewDeferred, PermissionError):
            raise
        except Exception as error:
            _LOG.warning("Private reflection model unavailable (%s)", type(error).__name__)
        verify()
        self.reviews.settle(row, "ready" if entry else "unavailable", entry, facts["pending_replies"],
                            home_pending=bool(getattr(runtime, "home", None)))

    async def _consider_home(self, row):
        character, verify, model = self._bound(row)
        if home := getattr(self.runtime, "home", None):
            await home.consider(character, model, verify=verify)
        self.reviews.settle_home(row)
