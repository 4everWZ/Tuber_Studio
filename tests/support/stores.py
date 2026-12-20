"""Isolated store creation and fixture paths for tests."""

from pathlib import Path

from tuber_studio.core.store import Store
from tuber_studio.operations.kernel.receipts import bind_operation_receipts
from tuber_studio.operations.kernel.watch_history import bind_watch_history
from tuber_studio.persona.assets.illustration_policy import migrate_illustration_policy
from tuber_studio.persona.characters.presets import upgrade_bundled_characters

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
STARTUP_MIGRATIONS = (migrate_illustration_policy, upgrade_bundled_characters, bind_watch_history, bind_operation_receipts)


def create_store(path, seeds, *, migrations=STARTUP_MIGRATIONS):
    return Store(path, seeds, migrations=migrations)
