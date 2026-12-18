"""Keep editorial choices, observations and votes separate from mutable render jobs."""


def initialize(store):
    with store._lock:
        store.db.executescript("""
        CREATE TABLE IF NOT EXISTS video_briefs(
            id TEXT PRIMARY KEY,account_id TEXT,character_id TEXT,character_version INTEGER,
            topic TEXT,evidence TEXT,created_at REAL,withdrawn_at REAL
        );
        CREATE TABLE IF NOT EXISTS video_topic_choices(
            account_id TEXT, character_id TEXT, character_version INTEGER, topic_id TEXT,
            job_id TEXT, decision TEXT, snapshot TEXT, created_at REAL,
            PRIMARY KEY(account_id,character_id,character_version,topic_id)
        );
        CREATE TABLE IF NOT EXISTS video_lineage(
            job_id TEXT PRIMARY KEY,topic_id TEXT,account_id TEXT,character_id TEXT,character_version INTEGER
        );
        CREATE TABLE IF NOT EXISTS video_feedback_samples(
            id TEXT PRIMARY KEY, job_id TEXT, version TEXT, platform_id TEXT,
            observed_at REAL, metrics TEXT, comments TEXT, provider TEXT
        );
        CREATE INDEX IF NOT EXISTS video_feedback_jobs ON video_feedback_samples(job_id,observed_at);
        CREATE TABLE IF NOT EXISTS video_experiments(
            id TEXT PRIMARY KEY,base_job_id TEXT,variant_job_id TEXT,provider TEXT,
            factor TEXT,label TEXT,original REAL,trial REAL,hypothesis TEXT,base_first INTEGER,
            base_version TEXT,variant_version TEXT,base_plan TEXT,variant_plan TEXT,
            choice TEXT,note TEXT,winner_job_id TEXT,created_at REAL,voted_at REAL
        );
        CREATE INDEX IF NOT EXISTS video_experiment_base ON video_experiments(base_job_id);
        CREATE UNIQUE INDEX IF NOT EXISTS video_experiment_variant ON video_experiments(variant_job_id);
        """)
