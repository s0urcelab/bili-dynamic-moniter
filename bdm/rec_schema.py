"""推荐分析表。由 db.init 的事务逐条执行，禁止 executescript 隐式提交。"""

from bdm.reject_schema import SCHEMA as REJECT_SCHEMA

SCHEMA = [
    """CREATE TABLE rec_instances (
        vid TEXT PRIMARY KEY REFERENCES videos(vid) ON DELETE CASCADE,
        instance_id TEXT NOT NULL UNIQUE DEFAULT (lower(hex(randomblob(16))))
    ) STRICT""",
    'INSERT INTO rec_instances(vid) SELECT vid FROM videos',
    """CREATE TRIGGER rec_new_instance AFTER INSERT ON videos BEGIN
        INSERT INTO rec_instances(vid) VALUES(new.vid);
    END""",
    """CREATE TABLE rec_snapshots (
        snapshot_id TEXT PRIMARY KEY, phase TEXT NOT NULL, purpose TEXT NOT NULL,
        seed INTEGER NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        counts_json TEXT NOT NULL CHECK(json_valid(counts_json)), stale INTEGER NOT NULL DEFAULT 0
    ) STRICT""",
    """CREATE TABLE rec_samples (
        snapshot_id TEXT NOT NULL REFERENCES rec_snapshots,
        instance_id TEXT NOT NULL REFERENCES rec_instances(instance_id) ON DELETE CASCADE,
        vid TEXT NOT NULL, role TEXT NOT NULL, group_key TEXT NOT NULL, author_key TEXT,
        stratum TEXT NOT NULL, cover_rev TEXT NOT NULL, cover_hash TEXT,
        PRIMARY KEY(snapshot_id, instance_id), UNIQUE(snapshot_id, vid)
    ) STRICT""",
    'CREATE INDEX rec_sample_order ON rec_samples(snapshot_id, role DESC, vid)',
    'CREATE INDEX rec_sample_instance ON rec_samples(instance_id)',
    """CREATE TABLE rec_runs (
        run_id TEXT PRIMARY KEY, snapshot_id TEXT NOT NULL REFERENCES rec_snapshots,
        client_id TEXT NOT NULL, request_id TEXT NOT NULL,
        params_json TEXT NOT NULL CHECK(json_valid(params_json)), status TEXT NOT NULL,
        base_revision INTEGER NOT NULL, queue_size INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, UNIQUE(client_id, request_id)
    ) STRICT""",
    """CREATE TABLE rec_batches (
        run_id TEXT NOT NULL REFERENCES rec_runs, batch_no INTEGER NOT NULL,
        digest TEXT NOT NULL, accepted INTEGER NOT NULL, failed INTEGER NOT NULL,
        PRIMARY KEY(run_id, batch_no)
    ) STRICT""",
    """CREATE TABLE rec_results (
        run_id TEXT NOT NULL, instance_id TEXT NOT NULL REFERENCES rec_instances(instance_id) ON DELETE CASCADE,
        batch_no INTEGER NOT NULL, status TEXT NOT NULL, visual REAL, author REAL, fused REAL,
        neighbors_json TEXT NOT NULL CHECK(json_valid(neighbors_json)), reason TEXT,
        PRIMARY KEY(run_id, instance_id), FOREIGN KEY(run_id,batch_no) REFERENCES rec_batches
    ) STRICT""",
    'CREATE INDEX rec_result_instance ON rec_results(instance_id)',
    """CREATE TABLE rec_items (
        item_id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES rec_runs,
        instance_id TEXT NOT NULL REFERENCES rec_instances(instance_id) ON DELETE CASCADE,
        seq INTEGER NOT NULL, ranks_json TEXT NOT NULL CHECK(json_valid(ranks_json)),
        UNIQUE(run_id, seq), UNIQUE(run_id, instance_id)
    ) STRICT""",
    'CREATE INDEX rec_item_instance ON rec_items(instance_id)',
    """CREATE TABLE rec_active (
        purpose TEXT PRIMARY KEY, run_id TEXT REFERENCES rec_runs, revision INTEGER NOT NULL DEFAULT 0
    ) STRICT""",
    "INSERT INTO rec_active(purpose) VALUES ('daily'), ('blind')",
    # 近邻使用随机代次而非 vid，删除后同名稿件不能重新关联。
    """CREATE TRIGGER rec_invalidate BEFORE DELETE ON rec_instances BEGIN
        UPDATE rec_snapshots SET stale=1 WHERE phase='frozen' AND snapshot_id IN
            (SELECT snapshot_id FROM rec_samples WHERE instance_id=old.instance_id);
        UPDATE rec_runs SET status='failed' WHERE status='collecting' AND snapshot_id IN
            (SELECT snapshot_id FROM rec_snapshots WHERE stale=1);
    END""",
]


REVIEW_SCHEMA = [
    "ALTER TABLE rec_items ADD COLUMN disposition TEXT NOT NULL DEFAULT 'pending'",
    'ALTER TABLE rec_items ADD COLUMN rating TEXT',
    'ALTER TABLE rec_runs ADD COLUMN report_json TEXT',
    """CREATE TABLE rec_state (
        instance_id TEXT PRIMARY KEY REFERENCES rec_instances(instance_id) ON DELETE CASCADE,
        watch TEXT NOT NULL DEFAULT 'unknown', position_ms INTEGER NOT NULL DEFAULT 0,
        rating TEXT, revision INTEGER NOT NULL DEFAULT 0, cooldown_until INTEGER,
        last_session TEXT, updated INTEGER NOT NULL DEFAULT 0
    ) STRICT""",
    """CREATE TABLE rec_sessions (
        session_id TEXT PRIMARY KEY, item_id TEXT NOT NULL REFERENCES rec_items ON DELETE CASCADE,
        elapsed_ms INTEGER NOT NULL DEFAULT 0, last_seq INTEGER NOT NULL DEFAULT 0
    ) STRICT""",
    'CREATE INDEX rec_session_item ON rec_sessions(item_id)',
    """CREATE TABLE rec_events (
        event_id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES rec_sessions ON DELETE CASCADE,
        type TEXT NOT NULL, digest TEXT NOT NULL, payload_json TEXT NOT NULL, response_json TEXT NOT NULL,
        received_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    ) STRICT""",
    'CREATE INDEX rec_event_session ON rec_events(session_id)',
    """CREATE TABLE rec_removed (run_id TEXT NOT NULL REFERENCES rec_runs, ranks_json TEXT NOT NULL,
        elapsed_ms INTEGER NOT NULL) STRICT""",
    """CREATE TRIGGER rec_removed_item BEFORE DELETE ON rec_items
       WHEN (SELECT status FROM rec_runs WHERE run_id=old.run_id)='ready' BEGIN
       INSERT INTO rec_removed SELECT old.run_id,old.ranks_json,coalesce(sum(elapsed_ms),0)
           FROM rec_sessions WHERE item_id=old.item_id;
       END""",
]


PREFERENCE_SCHEMA = [
    """CREATE TABLE rec_feedback (
        snapshot_id TEXT NOT NULL REFERENCES rec_snapshots, instance_id TEXT NOT NULL
        REFERENCES rec_instances(instance_id) ON DELETE CASCADE, group_key TEXT NOT NULL,
        author_key TEXT, cover_hash TEXT NOT NULL, label TEXT NOT NULL,
        PRIMARY KEY(snapshot_id,instance_id)
    ) STRICT""",
    'CREATE INDEX rec_feedback_by_instance ON rec_feedback(instance_id)',
    'ALTER TABLE rec_results ADD COLUMN preference REAL',
    'ALTER TABLE rec_results ADD COLUMN author_only REAL',
    'ALTER TABLE rec_runs ADD COLUMN preference_json TEXT',
    """CREATE TRIGGER rec_invalidate_feedback BEFORE DELETE ON rec_instances BEGIN
        UPDATE rec_snapshots SET stale=1 WHERE snapshot_id IN
            (SELECT snapshot_id FROM rec_feedback WHERE instance_id=old.instance_id);
        UPDATE rec_runs SET status='failed' WHERE status='collecting' AND snapshot_id IN
            (SELECT snapshot_id FROM rec_feedback WHERE instance_id=old.instance_id);
    END""",
]


def migrate(conn, version=0):
    statements = (SCHEMA if version < 2 else []) + (REVIEW_SCHEMA if version < 3 else [])
    for sql in statements + PREFERENCE_SCHEMA + REJECT_SCHEMA:
        conn.execute(sql)
    if conn.execute('PRAGMA foreign_key_check').fetchone():
        raise RuntimeError('推荐表迁移外键检查失败')
