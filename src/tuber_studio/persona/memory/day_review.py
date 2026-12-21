"""Private operating-day recollections. Nothing here grants a public source."""
from datetime import datetime
from zoneinfo import ZoneInfo

from pydantic import Field

from ...core.models import StrictModel


class Reflection(StrictModel):
    thought: str = Field(min_length=1, max_length=480)
    feeling: str = Field(max_length=80)
    next_idea: str = Field(max_length=200)


class ReviewView(StrictModel):
    day: str
    ended_at: float
    status: str
    reflection: Reflection | None = None
    pending_replies: int = 0


class DayReviews:
    def __init__(self, store, memory):
        self.store, self.memory = store, memory
        store.db.executescript("""
            CREATE TABLE IF NOT EXISTS persona_day_reviews(
                account_id TEXT NOT NULL,character_id TEXT NOT NULL,day TEXT NOT NULL,
                version INTEGER NOT NULL,zone TEXT NOT NULL,started_at REAL NOT NULL,ended_at REAL NOT NULL,
                owner_id TEXT NOT NULL,grant_revision INTEGER NOT NULL,status TEXT NOT NULL,
                entry TEXT,pending_replies INTEGER NOT NULL DEFAULT 0,home_pending INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY(account_id,character_id,day));
            CREATE INDEX IF NOT EXISTS persona_day_reviews_pending ON persona_day_reviews(ended_at)
                WHERE status='pending';
        """)
        if "home_pending" not in {row[1] for row in store.db.execute("PRAGMA table_info(persona_day_reviews)")}:
            store.execute("ALTER TABLE persona_day_reviews ADD COLUMN home_pending INTEGER NOT NULL DEFAULT 0")

    def register(self, period):
        """Called in the same transaction that closes a real schedule window."""
        account, character = period["account_id"], period["character_id"]
        if not account or not character or not self.memory.private_owner:
            return
        pref = self.memory.preference((account, character, period["character_version"]))
        if not pref["enabled"]:
            return
        end = float(period["end_at"])
        day = datetime.fromtimestamp(end - 0.001, ZoneInfo(period["timezone"])).date().isoformat()
        self.store.db.execute(
            "INSERT INTO persona_day_reviews(account_id,character_id,day,version,zone,started_at,ended_at,"
            "owner_id,grant_revision,status) VALUES(?,?,?,?,?,?,?,?,?,'pending') "
            "ON CONFLICT(account_id,character_id,day) DO UPDATE SET "
            "ended_at=excluded.ended_at,started_at=min(started_at,excluded.started_at),"
            "version=excluded.version,status='pending',entry=NULL,grant_revision=excluded.grant_revision "
            "WHERE status='pending' AND excluded.ended_at>ended_at AND excluded.owner_id=owner_id "
            "AND excluded.grant_revision=grant_revision",
            (account, character, day, period["character_version"], period["timezone"],
             period["start_at"], end, self.memory.private_owner, pref["revision"]),
        )

    def pending(self):
        return self.store.all("SELECT * FROM persona_day_reviews WHERE status='pending' ORDER BY ended_at")

    def pending_home(self):
        return self.store.all("SELECT * FROM persona_day_reviews WHERE home_pending=1 ORDER BY ended_at")

    def verify(self, row):
        pref = self.memory.preference((row["account_id"], row["character_id"], row["version"]))
        if (not pref["enabled"] or row["grant_revision"] != pref["revision"]
                or row["owner_id"] != self.memory.private_owner):
            raise PermissionError("私人回顾授权已变更")

    def settle(self, row, status, entry=None, pending=0, *, home_pending=False):
        return self.store.execute(
            "UPDATE persona_day_reviews SET status=?,entry=?,pending_replies=?,home_pending=? "
            "WHERE account_id=? AND character_id=? AND day=? AND ended_at=? AND status='pending'",
            (status, entry.model_dump_json() if entry else None, pending, int(home_pending), row["account_id"],
             row["character_id"], row["day"], row["ended_at"]),
        ).rowcount

    def settle_home(self, row):
        return self.store.execute(
            "UPDATE persona_day_reviews SET home_pending=0 WHERE account_id=? AND character_id=? AND day=? "
            "AND ended_at=? AND home_pending=1",
            (row["account_id"], row["character_id"], row["day"], row["ended_at"]),
        ).rowcount

    def view(self, account, character):
        if not self.memory.private_owner:
            return []
        pref = self.memory.preference((account, character["id"], character["version"]))
        if not pref["enabled"]:
            return []
        rows = self.store.all(
            "SELECT day,ended_at,status,entry,pending_replies FROM persona_day_reviews "
            "WHERE account_id=? AND character_id=? AND owner_id=? AND grant_revision=? "
            "AND status!='withdrawn' ORDER BY day DESC LIMIT 7",
            (account, character["id"], self.memory.private_owner, pref["revision"]),
        )
        return [ReviewView(day=row["day"], ended_at=row["ended_at"], status=row["status"],
                           reflection=Reflection.model_validate_json(row["entry"]) if row["entry"] else None,
                           pending_replies=row["pending_replies"]) for row in rows]
