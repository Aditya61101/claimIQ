CREATE TABLE evaluation_evidence_batches (
	evaluation_id CHAR(32) NOT NULL,
	batch_key VARCHAR(160) NOT NULL,
	schema_version INTEGER NOT NULL,
	input_sha256 CHAR(64) NOT NULL,
	payload_sha256 CHAR(64) NOT NULL,
	payload JSON NOT NULL,
	id CHAR(32) NOT NULL,
	created_at DATETIME NOT NULL,
	CONSTRAINT pk_evaluation_evidence_batches PRIMARY KEY (id),
	CONSTRAINT uq_evaluation_evidence_batches_evaluation_id_batch_key UNIQUE (evaluation_id, batch_key),
	CONSTRAINT ck_evaluation_evidence_batches_batch_key_length CHECK (length(batch_key) <= 160 AND instr(batch_key, char(0)) = 0 AND length(trim(batch_key, char(9,10,11,12,13,28,29,30,31,32,133,160,5760,8192,8193,8194,8195,8196,8197,8198,8199,8200,8201,8202,8232,8233,8239,8287,12288))) > 0),
	CONSTRAINT ck_evaluation_evidence_batches_schema_version_range CHECK ((typeof(schema_version) = 'integer' AND schema_version = 1)),
	CONSTRAINT ck_evaluation_evidence_batches_input_sha256_format CHECK (length(input_sha256) = 64 AND input_sha256 NOT GLOB '*[^0-9a-f]*' AND instr(input_sha256, char(0)) = 0),
	CONSTRAINT ck_evaluation_evidence_batches_payload_sha256_format CHECK (length(payload_sha256) = 64 AND payload_sha256 NOT GLOB '*[^0-9a-f]*' AND instr(payload_sha256, char(0)) = 0),
	CONSTRAINT ck_evaluation_evidence_batches_object_payload CHECK (json_type(payload) = 'object'),
	CONSTRAINT fk_evaluation_evidence_batches_evaluation_id_evaluation_runs FOREIGN KEY(evaluation_id) REFERENCES evaluation_runs (id) ON DELETE RESTRICT
);
