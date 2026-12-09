CREATE TABLE policy_printed_clause_anchors (
	chunk_key INTEGER NOT NULL,
	ordinal INTEGER NOT NULL,
	label VARCHAR(160) COLLATE "NOCASE" NOT NULL,
	CONSTRAINT pk_policy_printed_clause_anchors PRIMARY KEY (chunk_key, ordinal),
	CONSTRAINT ck_policy_printed_clause_anchors_ordinal_range CHECK ((typeof(ordinal) = 'integer' AND ordinal BETWEEN 1 AND 16)),
	CONSTRAINT ck_policy_printed_clause_anchors_label_length CHECK (length(label) <= 160 AND instr(label, char(0)) = 0 AND length(trim(label, char(9,10,11,12,13,28,29,30,31,32,133,160,5760,8192,8193,8194,8195,8196,8197,8198,8199,8200,8201,8202,8232,8233,8239,8287,12288))) > 0),
	CONSTRAINT fk_policy_printed_clause_anchors_chunk_key_policy_chunks FOREIGN KEY(chunk_key) REFERENCES policy_chunks (row_key) ON DELETE RESTRICT
);

CREATE INDEX ix_policy_printed_clause_anchor ON policy_printed_clause_anchors (label, chunk_key, ordinal);
