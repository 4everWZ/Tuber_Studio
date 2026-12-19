"""React to a completed operating period; this service cannot publish or schedule a post."""
import asyncio
import logging
from functools import partial

from ..persona.memory.day_review import Reflection
from .owner_model import generate_owner_command

_LOG = logging.getLogger(__name__)


class DayReviewWorker:
    def __init__(self, runtime, material):
        self.runtime = runtime
        self.reviews = runtime.world_state.reviews
        self.material = material
        self.worker = None
        self.generation = 0

    def wake(self):
        self.generation += 1
        if self.worker is None or self.worker.done():
            self.worker = asyncio.create_task(self._drain())

    async def close(self):
        if self.worker:
            self.worker.cancel()
            await asyncio.gather(self.worker, return_exceptions=True)

    async def _drain(self):
        while True:
            generation = self.generation
            for row in self.reviews.pending():
                try:
                    await self._complete(row)
                except PermissionError:
                    self.reviews.settle(row, "withdrawn")
                except Exception as error:
                    self.reviews.settle(row, "unavailable")
                    _LOG.warning("Private review incomplete (%s)", type(error).__name__)
            if self.generation == generation:
                return

    async def _complete(self, row):
        runtime = self.runtime
        scope = runtime.tasks.identity()
        character = runtime.character
        expected = (row["account_id"], row["character_id"], row["version"])

        def verify():
            if (tuple(scope[:3]) != expected or scope != runtime.tasks.identity()
                    or runtime.operations.policy()["emergency"]):
                raise PermissionError("运营日所属身份已变化")
            self.reviews.verify(row)

        verify()
        facts = self.material(row)
        prior = next((item for item in self.reviews.view(row["account_id"], character)
                      if item.day < row["day"] and item.reflection and item.reflection.next_idea), None)
        if prior:
            facts["earlier_intention"] = {"day": prior.day, "idea": prior.reflection.next_idea}
        # Only public activity and counts enter the private reflection. Keep both
        # private correspondence and the resulting recollection out of public inputs.
        model = partial(generate_owner_command, runtime, background=True)
        entry = None
        try:
            entry = await model(
                "这是留给自己的睡前回顾。挑一件今天惦记的事，记下自己的感受和还想做什么。"
                "没有新想法可以留空。区分看过的材料和已完成的事。",
                {"name": character["name"], "day": row["day"], "activity": facts},
                Reflection,
            )
        except Exception as error:
            _LOG.warning("Private reflection model unavailable (%s)", type(error).__name__)
        verify()
        if not self.reviews.settle(row, "ready" if entry else "unavailable", entry, facts["pending_replies"]):
            return
        if home := getattr(runtime, "home", None):
            await home.consider(character, model, verify=verify)
