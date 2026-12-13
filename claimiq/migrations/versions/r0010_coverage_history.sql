CREATE TABLE coverage_history_attestations (
	coverage_pool_id CHAR(32) NOT NULL,
	currency_code CHAR(3) NOT NULL,
	cutoff DATE NOT NULL,
	review_digest CHAR(64) NOT NULL,
	basis VARCHAR(1000) NOT NULL,
	id CHAR(32) NOT NULL,
	created_at DATETIME NOT NULL,
	CONSTRAINT pk_coverage_history_attestations PRIMARY KEY (id),
	CONSTRAINT uq_coverage_history_attestations_coverage_pool_id_id UNIQUE (coverage_pool_id, id),
	CONSTRAINT ck_coverage_history_attestations_review_digest_format CHECK (length(review_digest) = 64 AND review_digest NOT GLOB '*[^0-9a-f]*' AND instr(review_digest, char(0)) = 0),
	CONSTRAINT ck_coverage_history_attestations_basis_length CHECK (length(basis) <= 1000 AND instr(basis, char(0)) = 0 AND length(trim(basis, char(9,10,11,12,13,28,29,30,31,32,133,160,5760,8192,8193,8194,8195,8196,8197,8198,8199,8200,8201,8202,8232,8233,8239,8287,12288))) > 0),
	CONSTRAINT fk_coverage_history_attestations_coverage_pool_id_coverage_pools FOREIGN KEY(coverage_pool_id) REFERENCES coverage_pools (id) ON DELETE RESTRICT,
	CONSTRAINT fk_coverage_history_attestations_currency_code_currencies FOREIGN KEY(currency_code) REFERENCES currencies (code) ON DELETE RESTRICT
);
CREATE TABLE coverage_history_revisions (
	coverage_pool_id CHAR(32) NOT NULL,
	revision_id CHAR(32) NOT NULL,
	active_attestation_id CHAR(32),
	CONSTRAINT pk_coverage_history_revisions PRIMARY KEY (coverage_pool_id),
	CONSTRAINT fk_coverage_history_revisions_coverage_pool_id_active_attestation_id_coverage_history_attestations FOREIGN KEY(coverage_pool_id, active_attestation_id) REFERENCES coverage_history_attestations (coverage_pool_id, id) ON DELETE RESTRICT,
	CONSTRAINT fk_coverage_history_revisions_coverage_pool_id_coverage_pools FOREIGN KEY(coverage_pool_id) REFERENCES coverage_pools (id) ON DELETE RESTRICT
);
