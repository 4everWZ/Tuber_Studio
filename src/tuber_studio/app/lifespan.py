"""Lifespan orchestration for L4 FastAPI startup and shutdown ordering."""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager

logger = logging.getLogger(__name__)
SERVICE_CLOSE_BUDGET_SECONDS = 45


async def _close_services(runtime, comments, account, dynamics, messages, browsing):
    try:
        try:
            await runtime.meme_harvester.close()
        finally:
            try:
                await runtime.tasks.close()
            finally:
                await runtime.memory_organizer.close()
                await browsing.close()
    finally:
        try:
            await messages.close()
        finally:
            try:
                await dynamics.close()
            finally:
                try:
                    try:
                        await account.close()
                    finally:
                        await comments.close()
                finally:
                    await runtime.close()


def build_lifespan(runtime, comments, account, dynamics, messages, browsing, store, release_writer):
    """Create the FastAPI lifespan context manager closing services in reverse startup order."""

    @asynccontextmanager
    async def lifespan(_app):
        try:
            await runtime.open()
            await runtime.resources.open()
            await comments.open()
            await account.open()
            await dynamics.open()
            await messages.open()
            await browsing.open()
            runtime.tasks.start()
            runtime.meme_harvester.start()
            runtime.social.start()
            runtime.fault_mail.start()
            await runtime.articles.restore_events()
            runtime.day_review.wake()
            runtime.history_storage.start()
            runtime.backup_rotation.start()
            yield
        finally:
            try:
                try:
                    async with asyncio.timeout(SERVICE_CLOSE_BUDGET_SECONDS):
                        await runtime.backup_rotation.close()
                        await runtime.history_storage.close()
                        await runtime.resources.close()
                        browsing.schedules.review_ready = None
                        await runtime.day_review.close()
                        await runtime.fault_mail.close()
                        await runtime.social.close()
                        await _close_services(runtime, comments, account, dynamics, messages, browsing)
                except TimeoutError:
                    logger.warning(
                        "Service shutdown exceeded %.1fs budget; closing store and releasing writer lock",
                        SERVICE_CLOSE_BUDGET_SECONDS,
                    )
            finally:
                try:
                    store.close()
                finally:
                    release_writer()

    return lifespan
