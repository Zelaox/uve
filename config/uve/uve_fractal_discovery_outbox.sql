CREATE TABLE IF NOT EXISTS discovery_outbox (
 event_id TEXT PRIMARY KEY, envelope_json TEXT NOT NULL CHECK(json_valid(envelope_json)),
 payload_sha256 TEXT NOT NULL, occurred_at TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS discovery_outbox_no_update BEFORE UPDATE ON discovery_outbox
BEGIN SELECT RAISE(ABORT,'Outbox source events are immutable'); END;
CREATE TRIGGER IF NOT EXISTS discovery_outbox_no_delete BEFORE DELETE ON discovery_outbox
BEGIN SELECT RAISE(ABORT,'Outbox history is protected until a registered retention contract permits pruning'); END;
