CREATE TABLE discovery_sessions (
 session_id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES runs, project_id TEXT NOT NULL REFERENCES projects,
 source_system_id TEXT NOT NULL, subject_hash TEXT NOT NULL, config_hash TEXT NOT NULL, policy_hash TEXT NOT NULL,
 environment TEXT NOT NULL, expected_producers_json TEXT NOT NULL CHECK(json_valid(expected_producers_json)),
 opened_at TEXT NOT NULL, event_id TEXT NOT NULL UNIQUE REFERENCES events
);
CREATE TABLE candidate_identities (
 candidate_id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES projects, source_system_id TEXT NOT NULL,
 candidate_kind TEXT NOT NULL, identity_hash TEXT NOT NULL, identity_version TEXT NOT NULL,
 UNIQUE(project_id,source_system_id,candidate_kind,identity_hash,identity_version)
);
CREATE TABLE candidate_generations (
 generation_id TEXT PRIMARY KEY, candidate_id TEXT NOT NULL REFERENCES candidate_identities,
 session_id TEXT NOT NULL REFERENCES discovery_sessions, native_attempt_id TEXT NOT NULL,
 event_id TEXT NOT NULL UNIQUE REFERENCES events, occurred_at TEXT NOT NULL
);
CREATE TABLE discovery_nodes (
 node_id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES discovery_sessions,
 parent_node_id TEXT REFERENCES discovery_nodes, question TEXT NOT NULL CHECK(length(trim(question))>0),
 discriminator_ref TEXT NOT NULL, event_id TEXT NOT NULL UNIQUE REFERENCES events,
 occurred_at TEXT NOT NULL, CHECK(node_id IS NOT parent_node_id)
);
CREATE INDEX discovery_nodes_parent ON discovery_nodes(session_id,parent_node_id);
CREATE TRIGGER discovery_node_parent_scope BEFORE INSERT ON discovery_nodes
WHEN NEW.parent_node_id IS NOT NULL AND NOT EXISTS(
 SELECT 1 FROM discovery_nodes WHERE node_id=NEW.parent_node_id AND session_id=NEW.session_id
) BEGIN SELECT RAISE(ABORT,'Expansion parent must exist in the same session'); END;
CREATE TABLE discovery_node_states (
 transition_id TEXT PRIMARY KEY REFERENCES events, node_id TEXT NOT NULL REFERENCES discovery_nodes,
 from_state TEXT, to_state TEXT NOT NULL, reason_ref TEXT NOT NULL, occurred_at TEXT NOT NULL,
 sequence INTEGER NOT NULL, UNIQUE(node_id,sequence)
);
CREATE TABLE discovery_edges (
 edge_id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES discovery_sessions,
 from_node_id TEXT NOT NULL REFERENCES discovery_nodes, to_node_id TEXT NOT NULL REFERENCES discovery_nodes,
 edge_kind TEXT NOT NULL, event_id TEXT NOT NULL REFERENCES events,
 CHECK(from_node_id != to_node_id), UNIQUE(from_node_id,to_node_id,edge_kind)
);
CREATE TRIGGER discovery_edge_scope BEFORE INSERT ON discovery_edges
WHEN NOT EXISTS(SELECT 1 FROM discovery_nodes a JOIN discovery_nodes b ON b.node_id=NEW.to_node_id
 WHERE a.node_id=NEW.from_node_id AND a.session_id=NEW.session_id AND b.session_id=NEW.session_id)
BEGIN SELECT RAISE(ABORT,'Edge scope mismatch'); END;
CREATE TABLE hypotheses (
 hypothesis_id TEXT PRIMARY KEY, node_id TEXT NOT NULL REFERENCES discovery_nodes, statement TEXT NOT NULL,
 criterion_ref TEXT NOT NULL, event_id TEXT NOT NULL UNIQUE REFERENCES events, occurred_at TEXT NOT NULL
);
CREATE TABLE discovery_claim_proofs (
 proof_id TEXT PRIMARY KEY, contract_ref TEXT NOT NULL, claim_kind TEXT NOT NULL,
 gate_receipt_ref TEXT NOT NULL REFERENCES evidence_refs, probe_run_id TEXT NOT NULL REFERENCES probe_results,
 candidate_hash TEXT NOT NULL, proof_json TEXT NOT NULL CHECK(json_valid(proof_json)), checked_at TEXT NOT NULL,
 FOREIGN KEY(probe_run_id,gate_receipt_ref) REFERENCES gate_links(probe_run_id,gate_receipt_ref)
);
CREATE TABLE hypothesis_lifecycle (
 transition_id TEXT PRIMARY KEY REFERENCES events, hypothesis_id TEXT NOT NULL REFERENCES hypotheses,
 from_state TEXT, to_state TEXT NOT NULL, reason_ref TEXT NOT NULL, occurred_at TEXT NOT NULL,
 sequence INTEGER NOT NULL, proof_id TEXT REFERENCES discovery_claim_proofs, UNIQUE(hypothesis_id,sequence),
 CHECK(to_state!='confirmed' OR proof_id IS NOT NULL)
);
CREATE TABLE branch_pruning_events (
 event_id TEXT PRIMARY KEY REFERENCES events, node_id TEXT NOT NULL REFERENCES discovery_nodes,
 reason_code TEXT NOT NULL, policy_ref TEXT NOT NULL, uncertainty_ref TEXT NOT NULL, occurred_at TEXT NOT NULL
);
CREATE TABLE candidate_lineage (
 event_id TEXT PRIMARY KEY REFERENCES events, parent_generation_id TEXT NOT NULL REFERENCES candidate_generations,
 child_generation_id TEXT NOT NULL REFERENCES candidate_generations, relation_kind TEXT NOT NULL,
 CHECK(parent_generation_id!=child_generation_id), UNIQUE(parent_generation_id,child_generation_id,relation_kind)
);
CREATE TABLE discovery_resolution_links (
 event_id TEXT PRIMARY KEY REFERENCES events, proof_id TEXT NOT NULL REFERENCES discovery_claim_proofs,
 finding_fingerprint TEXT NOT NULL, gate_receipt_ref TEXT NOT NULL,
 candidate_id TEXT NOT NULL REFERENCES candidate_identities,
 FOREIGN KEY(finding_fingerprint,gate_receipt_ref) REFERENCES resolution_links(finding_fingerprint,gate_receipt_ref)
);
CREATE TABLE cross_project_discoveries (
 discovery_id TEXT PRIMARY KEY, node_id TEXT NOT NULL REFERENCES discovery_nodes,
 claim_ref TEXT NOT NULL, event_id TEXT NOT NULL UNIQUE REFERENCES events, occurred_at TEXT NOT NULL
);
CREATE TABLE cross_project_discovery_members (
 discovery_id TEXT NOT NULL REFERENCES cross_project_discoveries, project_id TEXT NOT NULL REFERENCES projects,
 evidence_id TEXT NOT NULL REFERENCES evidence_refs, PRIMARY KEY(discovery_id,project_id)
);
CREATE TABLE emergence_assessments (
 assessment_id TEXT PRIMARY KEY, discovery_id TEXT NOT NULL REFERENCES cross_project_discoveries,
 criterion_ref TEXT NOT NULL, assessment_json TEXT NOT NULL, event_id TEXT NOT NULL UNIQUE REFERENCES events
);
CREATE TABLE discovery_coverage (
 session_id TEXT NOT NULL REFERENCES discovery_sessions, producer_ref TEXT NOT NULL,
 expected_events INTEGER NOT NULL CHECK(expected_events>=0), watermark TEXT NOT NULL,
 capabilities_json TEXT NOT NULL CHECK(json_valid(capabilities_json)),
 event_id TEXT NOT NULL UNIQUE REFERENCES events, occurred_at TEXT NOT NULL,
 PRIMARY KEY(session_id,producer_ref,watermark)
);
CREATE TABLE discovery_event_sources (
 event_id TEXT NOT NULL REFERENCES events, evidence_id TEXT NOT NULL REFERENCES evidence_refs,
 PRIMARY KEY(event_id,evidence_id)
);
CREATE TABLE discovery_ingest_rejects (
 rejection_id TEXT PRIMARY KEY, evidence_id TEXT NOT NULL REFERENCES evidence_refs,
 event_id TEXT, payload_sha256 TEXT NOT NULL, disposition TEXT NOT NULL,
 reason TEXT NOT NULL, observed_at TEXT NOT NULL
);
CREATE TABLE discovery_source_cursors (
 source_system_id TEXT NOT NULL, source_stream_id TEXT NOT NULL,
 watermark TEXT NOT NULL, evidence_id TEXT NOT NULL REFERENCES evidence_refs, updated_at TEXT NOT NULL,
 PRIMARY KEY(source_system_id,source_stream_id)
);
CREATE TRIGGER resolution_links_update_immutable BEFORE UPDATE ON resolution_links
BEGIN SELECT RAISE(ABORT,'Resolution proof is immutable; insert a new proof'); END;
CREATE TRIGGER discovery_sessions_update_immutable BEFORE UPDATE ON discovery_sessions
BEGIN SELECT RAISE(ABORT,'Discovery source projections are append only'); END;
CREATE TRIGGER discovery_sessions_delete_immutable BEFORE DELETE ON discovery_sessions
BEGIN SELECT RAISE(ABORT,'Discovery source projections are append only'); END;
CREATE TRIGGER candidate_identities_update_immutable BEFORE UPDATE ON candidate_identities
BEGIN SELECT RAISE(ABORT,'Discovery source projections are append only'); END;
CREATE TRIGGER candidate_identities_delete_immutable BEFORE DELETE ON candidate_identities
BEGIN SELECT RAISE(ABORT,'Discovery source projections are append only'); END;
CREATE TRIGGER candidate_generations_update_immutable BEFORE UPDATE ON candidate_generations
BEGIN SELECT RAISE(ABORT,'Discovery source projections are append only'); END;
CREATE TRIGGER candidate_generations_delete_immutable BEFORE DELETE ON candidate_generations
BEGIN SELECT RAISE(ABORT,'Discovery source projections are append only'); END;
CREATE TRIGGER discovery_nodes_update_immutable BEFORE UPDATE ON discovery_nodes
BEGIN SELECT RAISE(ABORT,'Discovery source projections are append only'); END;
CREATE TRIGGER discovery_nodes_delete_immutable BEFORE DELETE ON discovery_nodes
BEGIN SELECT RAISE(ABORT,'Discovery source projections are append only'); END;
CREATE TRIGGER discovery_node_states_update_immutable BEFORE UPDATE ON discovery_node_states
BEGIN SELECT RAISE(ABORT,'Discovery source projections are append only'); END;
CREATE TRIGGER discovery_node_states_delete_immutable BEFORE DELETE ON discovery_node_states
BEGIN SELECT RAISE(ABORT,'Discovery source projections are append only'); END;
CREATE TRIGGER discovery_edges_update_immutable BEFORE UPDATE ON discovery_edges
BEGIN SELECT RAISE(ABORT,'Discovery source projections are append only'); END;
CREATE TRIGGER discovery_edges_delete_immutable BEFORE DELETE ON discovery_edges
BEGIN SELECT RAISE(ABORT,'Discovery source projections are append only'); END;
CREATE TRIGGER hypotheses_update_immutable BEFORE UPDATE ON hypotheses
BEGIN SELECT RAISE(ABORT,'Discovery source projections are append only'); END;
CREATE TRIGGER hypotheses_delete_immutable BEFORE DELETE ON hypotheses
BEGIN SELECT RAISE(ABORT,'Discovery source projections are append only'); END;
CREATE TRIGGER hypothesis_lifecycle_update_immutable BEFORE UPDATE ON hypothesis_lifecycle
BEGIN SELECT RAISE(ABORT,'Discovery source projections are append only'); END;
CREATE TRIGGER hypothesis_lifecycle_delete_immutable BEFORE DELETE ON hypothesis_lifecycle
BEGIN SELECT RAISE(ABORT,'Discovery source projections are append only'); END;
CREATE TRIGGER discovery_claim_proofs_update_immutable BEFORE UPDATE ON discovery_claim_proofs
BEGIN SELECT RAISE(ABORT,'Discovery source projections are append only'); END;
CREATE TRIGGER discovery_claim_proofs_delete_immutable BEFORE DELETE ON discovery_claim_proofs
BEGIN SELECT RAISE(ABORT,'Discovery source projections are append only'); END;
CREATE TRIGGER branch_pruning_events_update_immutable BEFORE UPDATE ON branch_pruning_events
BEGIN SELECT RAISE(ABORT,'Discovery source projections are append only'); END;
CREATE TRIGGER branch_pruning_events_delete_immutable BEFORE DELETE ON branch_pruning_events
BEGIN SELECT RAISE(ABORT,'Discovery source projections are append only'); END;
CREATE TRIGGER candidate_lineage_update_immutable BEFORE UPDATE ON candidate_lineage
BEGIN SELECT RAISE(ABORT,'Discovery source projections are append only'); END;
CREATE TRIGGER candidate_lineage_delete_immutable BEFORE DELETE ON candidate_lineage
BEGIN SELECT RAISE(ABORT,'Discovery source projections are append only'); END;
CREATE TRIGGER discovery_resolution_links_update_immutable BEFORE UPDATE ON discovery_resolution_links
BEGIN SELECT RAISE(ABORT,'Discovery source projections are append only'); END;
CREATE TRIGGER discovery_resolution_links_delete_immutable BEFORE DELETE ON discovery_resolution_links
BEGIN SELECT RAISE(ABORT,'Discovery source projections are append only'); END;
CREATE TRIGGER cross_project_discoveries_update_immutable BEFORE UPDATE ON cross_project_discoveries
BEGIN SELECT RAISE(ABORT,'Discovery source projections are append only'); END;
CREATE TRIGGER cross_project_discoveries_delete_immutable BEFORE DELETE ON cross_project_discoveries
BEGIN SELECT RAISE(ABORT,'Discovery source projections are append only'); END;
CREATE TRIGGER cross_project_discovery_members_update_immutable BEFORE UPDATE ON cross_project_discovery_members
BEGIN SELECT RAISE(ABORT,'Discovery source projections are append only'); END;
CREATE TRIGGER cross_project_discovery_members_delete_immutable BEFORE DELETE ON cross_project_discovery_members
BEGIN SELECT RAISE(ABORT,'Discovery source projections are append only'); END;
CREATE TRIGGER emergence_assessments_update_immutable BEFORE UPDATE ON emergence_assessments
BEGIN SELECT RAISE(ABORT,'Discovery source projections are append only'); END;
CREATE TRIGGER emergence_assessments_delete_immutable BEFORE DELETE ON emergence_assessments
BEGIN SELECT RAISE(ABORT,'Discovery source projections are append only'); END;
CREATE TRIGGER discovery_coverage_update_immutable BEFORE UPDATE ON discovery_coverage
BEGIN SELECT RAISE(ABORT,'Discovery source projections are append only'); END;
CREATE TRIGGER discovery_coverage_delete_immutable BEFORE DELETE ON discovery_coverage
BEGIN SELECT RAISE(ABORT,'Discovery source projections are append only'); END;
CREATE TRIGGER discovery_event_sources_update_immutable BEFORE UPDATE ON discovery_event_sources
BEGIN SELECT RAISE(ABORT,'Discovery source projections are append only'); END;
CREATE TRIGGER discovery_event_sources_delete_immutable BEFORE DELETE ON discovery_event_sources
BEGIN SELECT RAISE(ABORT,'Discovery source projections are append only'); END;
CREATE TRIGGER discovery_ingest_rejects_update_immutable BEFORE UPDATE ON discovery_ingest_rejects
BEGIN SELECT RAISE(ABORT,'Discovery source projections are append only'); END;
CREATE TRIGGER discovery_ingest_rejects_delete_immutable BEFORE DELETE ON discovery_ingest_rejects
BEGIN SELECT RAISE(ABORT,'Discovery source projections are append only'); END;
