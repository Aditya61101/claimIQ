CREATE UNIQUE INDEX uq_policy_document_version_document_revision ON policy_documents (policy_version_id, document_id, document_revision_id);

CREATE UNIQUE INDEX uq_policy_chunk_generation_revision_id ON policy_chunk_generations (document_revision_id, id);

CREATE TABLE policy_retrieval_manifests (
	policy_version_id CHAR(32) NOT NULL,
	contract_version INTEGER NOT NULL,
	digest CHAR(64) NOT NULL,
	id CHAR(32) NOT NULL,
	created_at DATETIME NOT NULL,
	CONSTRAINT pk_policy_retrieval_manifests PRIMARY KEY (id),
	CONSTRAINT uq_policy_retrieval_manifests_id_policy_version_id UNIQUE (id, policy_version_id),
	CONSTRAINT uq_policy_retrieval_manifests_policy_version_id_digest UNIQUE (policy_version_id, digest),
	CONSTRAINT ck_policy_retrieval_manifests_contract_version_range CHECK ((typeof(contract_version) = 'integer' AND contract_version = 1)),
	CONSTRAINT ck_policy_retrieval_manifests_digest_format CHECK (length(digest) = 64 AND digest NOT GLOB '*[^0-9a-f]*' AND instr(digest, char(0)) = 0),
	CONSTRAINT fk_policy_retrieval_manifests_policy_version_id_policy_versions FOREIGN KEY(policy_version_id) REFERENCES policy_versions (id) ON DELETE RESTRICT
);

CREATE TABLE policy_retrieval_manifest_entries (
	manifest_id CHAR(32) NOT NULL,
	document_id CHAR(32) NOT NULL,
	policy_version_id CHAR(32) NOT NULL,
	document_revision_id CHAR(32) NOT NULL,
	revision_sha256 CHAR(64) NOT NULL,
	generation_id CHAR(32),
	gap VARCHAR(21),
	CONSTRAINT pk_policy_retrieval_manifest_entries PRIMARY KEY (manifest_id, document_id),
	CONSTRAINT fk_policy_retrieval_manifest_entries_manifest_id_policy_version_id_policy_retrieval_manifests FOREIGN KEY(manifest_id, policy_version_id) REFERENCES policy_retrieval_manifests (id, policy_version_id) ON DELETE RESTRICT,
	CONSTRAINT fk_policy_retrieval_manifest_entries_policy_version_id_document_id_document_revision_id_policy_documents FOREIGN KEY(policy_version_id, document_id, document_revision_id) REFERENCES policy_documents (policy_version_id, document_id, document_revision_id) ON DELETE RESTRICT,
	CONSTRAINT fk_policy_retrieval_manifest_entries_document_revision_id_generation_id_policy_chunk_generations FOREIGN KEY(document_revision_id, generation_id) REFERENCES policy_chunk_generations (document_revision_id, id) ON DELETE RESTRICT,
	CONSTRAINT ck_policy_retrieval_manifest_entries_selection_or_gap CHECK ((generation_id IS NULL) <> (gap IS NULL)),
	CONSTRAINT ck_policy_retrieval_manifest_entries_revision_sha256_format CHECK (length(revision_sha256) = 64 AND revision_sha256 NOT GLOB '*[^0-9a-f]*' AND instr(revision_sha256, char(0)) = 0),
	CONSTRAINT ck_policy_retrieval_manifest_entries_gap CHECK (gap IN ('GENERATION_UNSELECTED', 'NO_READY_EXTRACTION', 'SOURCE_UNAVAILABLE'))
);

CREATE TABLE policy_index_catalog (
	id INTEGER NOT NULL,
	epoch INTEGER NOT NULL,
	projection_version INTEGER NOT NULL,
	healthy BOOLEAN NOT NULL,
	token_key BLOB NOT NULL,
	CONSTRAINT pk_policy_index_catalog PRIMARY KEY (id),
	CONSTRAINT ck_policy_index_catalog_id_range CHECK ((typeof(id) = 'integer' AND id = 1)),
	CONSTRAINT ck_policy_index_catalog_epoch_range CHECK ((typeof(epoch) = 'integer' AND epoch >= 0)),
	CONSTRAINT ck_policy_index_catalog_projection_version_range CHECK ((typeof(projection_version) = 'integer' AND projection_version > 0)),
	CONSTRAINT ck_policy_index_catalog_healthy_boolean CHECK (healthy IN (0, 1)),
	CONSTRAINT ck_policy_index_catalog_token_key_size CHECK (length(token_key) = 32)
);

CREATE TABLE policy_chunk_index_state (
	generation_id CHAR(32) NOT NULL,
	state VARCHAR(11) NOT NULL,
	projection_version INTEGER NOT NULL,
	generation_digest CHAR(64) NOT NULL,
	projection_digest CHAR(64),
	row_count INTEGER NOT NULL,
	epoch INTEGER NOT NULL,
	issue VARCHAR(20),
	CONSTRAINT pk_policy_chunk_index_state PRIMARY KEY (generation_id),
	CONSTRAINT ck_policy_chunk_index_state_projection_version_range CHECK ((typeof(projection_version) = 'integer' AND projection_version > 0)),
	CONSTRAINT ck_policy_chunk_index_state_epoch_range CHECK ((typeof(epoch) = 'integer' AND epoch > 0)),
	CONSTRAINT ck_policy_chunk_index_state_row_count_range CHECK ((typeof(row_count) = 'integer' AND row_count BETWEEN 0 AND 8192)),
	CONSTRAINT ck_policy_chunk_index_state_generation_digest_format CHECK (length(generation_digest) = 64 AND generation_digest NOT GLOB '*[^0-9a-f]*' AND instr(generation_digest, char(0)) = 0),
	CONSTRAINT ck_policy_chunk_index_state_projection_digest_format CHECK (length(projection_digest) = 64 AND projection_digest NOT GLOB '*[^0-9a-f]*' AND instr(projection_digest, char(0)) = 0),
	CONSTRAINT ck_policy_chunk_index_state_materialized_state CHECK (state IN ('READY', 'UNAVAILABLE')),
	CONSTRAINT ck_policy_chunk_index_state_ready_projection CHECK (state <> 'READY' OR (row_count > 0 AND projection_digest IS NOT NULL)),
	CONSTRAINT fk_policy_chunk_index_state_generation_id_policy_chunk_generations FOREIGN KEY(generation_id) REFERENCES policy_chunk_generations (id) ON DELETE RESTRICT,
	CONSTRAINT ck_policy_chunk_index_state_state CHECK (state IN ('UNINDEXED', 'READY', 'UNAVAILABLE')),
	CONSTRAINT ck_policy_chunk_index_state_issue CHECK (issue IN ('BUILD_FAILED', 'PROJECTION_MISMATCH', 'SHARED_INDEX_CORRUPT'))
);

CREATE VIRTUAL TABLE policy_fts USING fts5(body, source_labels, host_terms, tokenize='unicode61 remove_diacritics 2');
