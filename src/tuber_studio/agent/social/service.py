"""Composition root for a single runtime, independent receive and send lanes per channel."""

import asyncio
from collections import defaultdict
from functools import partial

from ..owner_model import generate_owner_command
from .accounts import Accounts
from .approvals import SocialApprovals
from .authorization import SocialAuthorization
from .decision import Decisions
from .identity import Identities
from .inbox import Inbox
from .media import Media
from .outbox import Outbox
from .overrides import SocialOverrides
from .sharing import ContactSharing
from .storage import Secrets, install
from .threads import Threads
from .voice import VoiceMessages


class SocialService(
    Accounts,
    SocialOverrides,
    SocialAuthorization,
    SocialApprovals,
    Identities,
    Threads,
    Inbox,
    Outbox,
    Decisions,
    ContactSharing,
    Media,
    VoiceMessages,
):
    def __init__(self, runtime):
        self.runtime = runtime
        self.store = runtime.store
        install(self.store)
        self.secrets = Secrets(runtime.settings)
        self.registry = runtime.plugins.get_registry("channel")
        self.registry.bind_social(self)
        self.login_locks = defaultdict(asyncio.Lock)
        self.receiving = defaultdict(asyncio.Lock)
        self.outgoing = defaultdict(asyncio.Lock)
        self.drafting = defaultdict(asyncio.Lock)
        self.worker = None
        self.wake = asyncio.Event()
        self.work = {}
        self.next_poll = {}
        self._dm_subscribers = []
        self.command_model = partial(generate_owner_command, runtime)
