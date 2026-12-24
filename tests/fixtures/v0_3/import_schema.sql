CREATE TABLE IF NOT EXISTS import_batches (
    id TEXT PRIMARY KEY,
    remaining INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS import_items (
    batch_id TEXT NOT NULL REFERENCES import_batches(id),
    work_id TEXT NOT NULL,
    position INTEGER NOT NULL,
    original_row TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending',
    source_name TEXT,
    digest TEXT,
    failure_no INTEGER,
    failure_reason TEXT,
    synced INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (batch_id, work_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS one_active_import_per_work
    ON import_items(work_id) WHERE state IN ('pending', 'writing', 'imported');
CREATE TABLE IF NOT EXISTS import_pauses (
    batch_id TEXT PRIMARY KEY REFERENCES import_batches(id),
    reason TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS import_undo_runs (
    batch_id TEXT PRIMARY KEY REFERENCES import_batches(id),
    confirmation TEXT NOT NULL,
    trash_name TEXT NOT NULL,
    completed INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS import_source_feedback (
    batch_id TEXT NOT NULL,
    work_id TEXT NOT NULL,
    no_content INTEGER NOT NULL,
    review_reason TEXT NOT NULL,
    topic TEXT NOT NULL,
    candidate_topic TEXT NOT NULL,
    PRIMARY KEY (batch_id, work_id),
    FOREIGN KEY (batch_id, work_id) REFERENCES import_items(batch_id, work_id)
);
CREATE TABLE IF NOT EXISTS import_source_removed (
    batch_id TEXT NOT NULL,
    work_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    text TEXT NOT NULL,
    PRIMARY KEY (batch_id, work_id, seq),
    FOREIGN KEY (batch_id, work_id) REFERENCES import_items(batch_id, work_id)
);
CREATE TABLE IF NOT EXISTS import_attachments (
    batch_id TEXT NOT NULL,
    work_id TEXT NOT NULL,
    name TEXT NOT NULL,
    digest TEXT NOT NULL,
    PRIMARY KEY (batch_id, work_id, name),
    FOREIGN KEY (batch_id, work_id) REFERENCES import_items(batch_id, work_id)
);
CREATE TABLE IF NOT EXISTS import_failures (
    work_id TEXT PRIMARY KEY,
    count INTEGER NOT NULL
);
