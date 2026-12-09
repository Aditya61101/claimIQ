CREATE TABLE policy_printed_clause_keys (
	chunk_key INTEGER NOT NULL,
	label VARCHAR(160) COLLATE "NOCASE" NOT NULL,
	CONSTRAINT pk_policy_printed_clause_keys PRIMARY KEY (chunk_key),
	CONSTRAINT ck_policy_printed_clause_keys_label_length CHECK (length(label) <= 160 AND instr(label, char(0)) = 0 AND length(trim(label, char(9,10,11,12,13,28,29,30,31,32,133,160,5760,8192,8193,8194,8195,8196,8197,8198,8199,8200,8201,8202,8232,8233,8239,8287,12288))) > 0),
	CONSTRAINT fk_policy_printed_clause_keys_chunk_key_policy_chunks FOREIGN KEY(chunk_key) REFERENCES policy_chunks (row_key) ON DELETE RESTRICT
);

CREATE TABLE policy_refinement_windows (
	generation_id CHAR(32) NOT NULL,
	batch_key VARCHAR(64) NOT NULL,
	first_ordinal INTEGER NOT NULL,
	last_ordinal INTEGER NOT NULL,
	proposals JSON NOT NULL,
	CONSTRAINT pk_policy_refinement_windows PRIMARY KEY (generation_id, batch_key),
	CONSTRAINT fk_policy_refinement_windows_generation_id_batch_key_policy_chunk_receipts FOREIGN KEY(generation_id, batch_key) REFERENCES policy_chunk_receipts (generation_id, batch_key) ON DELETE RESTRICT,
	CONSTRAINT ck_policy_refinement_windows_first_ordinal_range CHECK ((typeof(first_ordinal) = 'integer' AND first_ordinal BETWEEN 1 AND 8192)),
	CONSTRAINT ck_policy_refinement_windows_last_ordinal_range CHECK ((typeof(last_ordinal) = 'integer' AND last_ordinal BETWEEN first_ordinal AND first_ordinal + 31 AND last_ordinal <= 8192)),
	CONSTRAINT ck_policy_refinement_windows_proposals_array CHECK (json_type(proposals) = 'array')
);

CREATE INDEX ix_policy_printed_clause_key ON policy_printed_clause_keys (label, chunk_key);
