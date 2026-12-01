CREATE TABLE currencies (
    code CHAR(3) NOT NULL,
    name VARCHAR(100) NOT NULL,
    minor_unit SMALLINT NOT NULL,
    is_active BOOLEAN DEFAULT 1 NOT NULL,
    CONSTRAINT pk_currencies PRIMARY KEY (code),
    CONSTRAINT ck_currencies_code_format CHECK (code GLOB '[A-Z][A-Z][A-Z]' AND length(code) = 3 AND instr(code, char(0)) = 0),
    CONSTRAINT ck_currencies_name_length CHECK (length(name) <= 100 AND instr(name, char(0)) = 0 AND length(trim(name, char(9,10,11,12,13,28,29,30,31,32,133,160,5760,8192,8193,8194,8195,8196,8197,8198,8199,8200,8201,8202,8232,8233,8239,8287,12288))) > 0),
    CONSTRAINT ck_currencies_minor_unit_range CHECK ((typeof(minor_unit) = 'integer' AND minor_unit BETWEEN 0 AND 4)),
    CONSTRAINT ck_currencies_is_active CHECK (is_active IN (0, 1))
);

CREATE TABLE documents (
    document_category VARCHAR(6) NOT NULL,
    document_type VARCHAR(17) NOT NULL,
    display_name VARCHAR(255) NOT NULL,
    archived_at DATETIME,
    id CHAR(32) NOT NULL,
    updated_at DATETIME NOT NULL,
    created_at DATETIME NOT NULL,
    CONSTRAINT pk_documents PRIMARY KEY (id),
    CONSTRAINT uq_documents_id_document_category UNIQUE (id, document_category),
    CONSTRAINT ck_documents_display_name_length CHECK (length(display_name) <= 255 AND instr(display_name, char(0)) = 0 AND length(trim(display_name, char(9,10,11,12,13,28,29,30,31,32,133,160,5760,8192,8193,8194,8195,8196,8197,8198,8199,8200,8201,8202,8232,8233,8239,8287,12288))) > 0),
    CONSTRAINT ck_documents_category_matches_type CHECK ((document_category = 'policy' AND document_type IN ('POLICY_SCHEDULE', 'POLICY_WORDING', 'ENDORSEMENT', 'OTHER')) OR (document_category = 'claim' AND document_type IN ('HOSPITAL_BILL', 'PRESCRIPTION', 'DISCHARGE_SUMMARY', 'MEDICAL_REPORT', 'PAYMENT_RECEIPT', 'SETTLEMENT_LETTER', 'OTHER'))),
    CONSTRAINT ck_documents_document_category CHECK (document_category IN ('policy', 'claim')),
    CONSTRAINT ck_documents_document_type CHECK (document_type IN ('POLICY_SCHEDULE', 'POLICY_WORDING', 'ENDORSEMENT', 'HOSPITAL_BILL', 'PRESCRIPTION', 'DISCHARGE_SUMMARY', 'MEDICAL_REPORT', 'PAYMENT_RECEIPT', 'SETTLEMENT_LETTER', 'OTHER'))
);

CREATE TABLE persons (
    full_name VARCHAR(255) NOT NULL,
    date_of_birth DATE,
    id CHAR(32) NOT NULL,
    updated_at DATETIME NOT NULL,
    created_at DATETIME NOT NULL,
    CONSTRAINT pk_persons PRIMARY KEY (id),
    CONSTRAINT ck_persons_full_name_length CHECK (length(full_name) <= 255 AND instr(full_name, char(0)) = 0 AND length(trim(full_name, char(9,10,11,12,13,28,29,30,31,32,133,160,5760,8192,8193,8194,8195,8196,8197,8198,8199,8200,8201,8202,8232,8233,8239,8287,12288))) > 0)
);

CREATE TABLE document_revisions (
    document_id CHAR(32) NOT NULL,
    document_category VARCHAR(6) NOT NULL,
    revision_number INTEGER NOT NULL,
    storage_id VARCHAR(45) NOT NULL,
    relative_path TEXT NOT NULL,
    original_filename VARCHAR(255) NOT NULL,
    file_size_bytes BIGINT NOT NULL,
    sha256 CHAR(64) NOT NULL,
    media_type VARCHAR(100),
    supersedes_revision_id CHAR(32),
    id CHAR(32) NOT NULL,
    created_at DATETIME NOT NULL,
    CONSTRAINT pk_document_revisions PRIMARY KEY (id),
    CONSTRAINT uq_document_revisions_document_id_revision_number UNIQUE (document_id, revision_number),
    CONSTRAINT uq_document_revisions_document_id_id UNIQUE (document_id, id),
    CONSTRAINT uq_document_revisions_document_category_storage_id UNIQUE (document_category, storage_id),
    CONSTRAINT fk_document_revisions_document_id_document_category_documents FOREIGN KEY(document_id, document_category) REFERENCES documents (id, document_category) ON DELETE RESTRICT,
    CONSTRAINT fk_document_revisions_document_id_supersedes_revision_id_document_revisions FOREIGN KEY(document_id, supersedes_revision_id) REFERENCES document_revisions (document_id, id) ON DELETE RESTRICT,
    CONSTRAINT ck_document_revisions_revision_number_range CHECK ((typeof(revision_number) = 'integer' AND revision_number > 0)),
    CONSTRAINT ck_document_revisions_file_size_bytes_range CHECK ((typeof(file_size_bytes) = 'integer' AND file_size_bytes >= 0)),
    CONSTRAINT ck_document_revisions_original_filename_length CHECK (length(original_filename) <= 255 AND instr(original_filename, char(0)) = 0 AND length(trim(original_filename, char(9,10,11,12,13,28,29,30,31,32,133,160,5760,8192,8193,8194,8195,8196,8197,8198,8199,8200,8201,8202,8232,8233,8239,8287,12288))) > 0),
    CONSTRAINT ck_document_revisions_media_type_length CHECK (length(media_type) <= 100 AND instr(media_type, char(0)) = 0),
    CONSTRAINT ck_document_revisions_sha256_format CHECK (length(sha256) = 64 AND sha256 NOT GLOB '*[^0-9a-fA-F]*' AND instr(sha256, char(0)) = 0),
    CONSTRAINT ck_document_revisions_storage_id_format CHECK (instr(storage_id, char(0)) = 0 AND length(storage_id) BETWEEN 32 AND 45 AND substr(storage_id, 1, 32) NOT GLOB '*[^0-9a-f]*' AND (length(storage_id) = 32 OR (length(storage_id) >= 34 AND substr(storage_id, 33, 1) = '.' AND substr(storage_id, 34) NOT GLOB '*[^0-9a-z]*'))),
    CONSTRAINT ck_document_revisions_canonical_relative_path CHECK (relative_path = CASE document_category WHEN 'policy' THEN 'documents/policies/' WHEN 'claim' THEN 'documents/claims/' END || storage_id),
    CONSTRAINT ck_document_revisions_no_self_supersession CHECK (id <> supersedes_revision_id),
    CONSTRAINT ck_document_revisions_document_category CHECK (document_category IN ('policy', 'claim'))
);

CREATE INDEX ix_document_revisions_sha256 ON document_revisions (sha256);

CREATE TABLE policies (
    policyholder_id CHAR(32),
    insurer_name VARCHAR(255) NOT NULL,
    policy_number VARCHAR(150),
    product_name VARCHAR(255),
    display_name VARCHAR(255) NOT NULL,
    archived_at DATETIME,
    id CHAR(32) NOT NULL,
    updated_at DATETIME NOT NULL,
    created_at DATETIME NOT NULL,
    CONSTRAINT pk_policies PRIMARY KEY (id),
    CONSTRAINT ck_policies_insurer_name_length CHECK (length(insurer_name) <= 255 AND instr(insurer_name, char(0)) = 0 AND length(trim(insurer_name, char(9,10,11,12,13,28,29,30,31,32,133,160,5760,8192,8193,8194,8195,8196,8197,8198,8199,8200,8201,8202,8232,8233,8239,8287,12288))) > 0),
    CONSTRAINT ck_policies_policy_number_length CHECK (length(policy_number) <= 150 AND instr(policy_number, char(0)) = 0),
    CONSTRAINT ck_policies_product_name_length CHECK (length(product_name) <= 255 AND instr(product_name, char(0)) = 0),
    CONSTRAINT ck_policies_display_name_length CHECK (length(display_name) <= 255 AND instr(display_name, char(0)) = 0 AND length(trim(display_name, char(9,10,11,12,13,28,29,30,31,32,133,160,5760,8192,8193,8194,8195,8196,8197,8198,8199,8200,8201,8202,8232,8233,8239,8287,12288))) > 0),
    CONSTRAINT fk_policies_policyholder_id_persons FOREIGN KEY(policyholder_id) REFERENCES persons (id) ON DELETE RESTRICT
);

CREATE INDEX ix_policies_insurer_number ON policies (insurer_name, policy_number);

CREATE INDEX ix_policies_policyholder_id ON policies (policyholder_id);

CREATE TABLE policy_periods (
    policy_id CHAR(32) NOT NULL,
    period_number INTEGER NOT NULL,
    policy_number VARCHAR(150),
    start_date DATE NOT NULL,
    end_date_exclusive DATE NOT NULL,
    currency_code CHAR(3) NOT NULL,
    jurisdiction_country_code CHAR(2),
    jurisdiction_subdivision VARCHAR(20),
    id CHAR(32) NOT NULL,
    created_at DATETIME NOT NULL,
    CONSTRAINT pk_policy_periods PRIMARY KEY (id),
    CONSTRAINT uq_policy_periods_policy_id_period_number UNIQUE (policy_id, period_number),
    CONSTRAINT ck_policy_periods_period_number_range CHECK ((typeof(period_number) = 'integer' AND period_number > 0)),
    CONSTRAINT ck_policy_periods_valid_dates CHECK (start_date < end_date_exclusive),
    CONSTRAINT ck_policy_periods_policy_number_length CHECK (length(policy_number) <= 150 AND instr(policy_number, char(0)) = 0),
    CONSTRAINT ck_policy_periods_jurisdiction_country_format CHECK (length(jurisdiction_country_code) = 2 AND jurisdiction_country_code GLOB '[A-Z][A-Z]' AND instr(jurisdiction_country_code, char(0)) = 0),
    CONSTRAINT ck_policy_periods_subdivision_requires_country CHECK (jurisdiction_subdivision IS NULL OR jurisdiction_country_code IS NOT NULL),
    CONSTRAINT ck_policy_periods_jurisdiction_subdivision_length CHECK (length(jurisdiction_subdivision) <= 20 AND instr(jurisdiction_subdivision, char(0)) = 0 AND length(trim(jurisdiction_subdivision, char(9,10,11,12,13,28,29,30,31,32,133,160,5760,8192,8193,8194,8195,8196,8197,8198,8199,8200,8201,8202,8232,8233,8239,8287,12288))) > 0),
    CONSTRAINT fk_policy_periods_policy_id_policies FOREIGN KEY(policy_id) REFERENCES policies (id) ON DELETE RESTRICT,
    CONSTRAINT fk_policy_periods_currency_code_currencies FOREIGN KEY(currency_code) REFERENCES currencies (code) ON DELETE RESTRICT
);

CREATE INDEX ix_policy_periods_policy_start ON policy_periods (policy_id, start_date);

CREATE TABLE claims (
    claim_reference VARCHAR(40) NOT NULL,
    person_id CHAR(32) NOT NULL,
    policy_period_id CHAR(32),
    claim_type VARCHAR(15) NOT NULL,
    status VARCHAR(9) DEFAULT 'DRAFT' NOT NULL,
    hospital_name VARCHAR(255),
    diagnosis TEXT,
    admission_date DATE,
    discharge_date DATE,
    claimed_amount_minor BIGINT,
    claimed_currency_code CHAR(3),
    insurer_claim_reference VARCHAR(150),
    id CHAR(32) NOT NULL,
    updated_at DATETIME NOT NULL,
    created_at DATETIME NOT NULL,
    CONSTRAINT pk_claims PRIMARY KEY (id),
    CONSTRAINT uq_claims_claim_reference UNIQUE (claim_reference),
    CONSTRAINT ck_claims_claim_reference_length CHECK (length(claim_reference) <= 40 AND instr(claim_reference, char(0)) = 0 AND length(trim(claim_reference, char(9,10,11,12,13,28,29,30,31,32,133,160,5760,8192,8193,8194,8195,8196,8197,8198,8199,8200,8201,8202,8232,8233,8239,8287,12288))) > 0),
    CONSTRAINT ck_claims_hospital_name_length CHECK (length(hospital_name) <= 255 AND instr(hospital_name, char(0)) = 0),
    CONSTRAINT ck_claims_insurer_claim_reference_length CHECK (length(insurer_claim_reference) <= 150 AND instr(insurer_claim_reference, char(0)) = 0),
    CONSTRAINT ck_claims_claimed_amount_minor_range CHECK (claimed_amount_minor IS NULL OR (typeof(claimed_amount_minor) = 'integer' AND claimed_amount_minor >= 0)),
    CONSTRAINT ck_claims_claimed_money_pair CHECK ((claimed_amount_minor IS NULL) = (claimed_currency_code IS NULL)),
    CONSTRAINT ck_claims_hospitalization_dates CHECK (discharge_date >= admission_date),
    CONSTRAINT fk_claims_person_id_persons FOREIGN KEY(person_id) REFERENCES persons (id) ON DELETE RESTRICT,
    CONSTRAINT fk_claims_policy_period_id_policy_periods FOREIGN KEY(policy_period_id) REFERENCES policy_periods (id) ON DELETE RESTRICT,
    CONSTRAINT ck_claims_claim_type CHECK (claim_type IN ('HOSPITALIZATION')),
    CONSTRAINT ck_claims_status CHECK (status IN ('DRAFT', 'ACTIVE', 'ARCHIVED', 'CANCELLED')),
    CONSTRAINT fk_claims_claimed_currency_code_currencies FOREIGN KEY(claimed_currency_code) REFERENCES currencies (code) ON DELETE RESTRICT
);

CREATE INDEX ix_claims_person_created ON claims (person_id, created_at);

CREATE INDEX ix_claims_policy_period_id ON claims (policy_period_id);

CREATE TABLE coverage_pools (
    policy_period_id CHAR(32) NOT NULL,
    pool_type VARCHAR(10) NOT NULL,
    person_id CHAR(32),
    display_name VARCHAR(150) NOT NULL,
    history_status VARCHAR(8) DEFAULT 'UNKNOWN' NOT NULL,
    history_as_of_date DATE,
    id CHAR(32) NOT NULL,
    created_at DATETIME NOT NULL,
    CONSTRAINT pk_coverage_pools PRIMARY KEY (id),
    CONSTRAINT uq_coverage_pools_policy_period_id_id UNIQUE (policy_period_id, id),
    CONSTRAINT ck_coverage_pools_display_name_length CHECK (length(display_name) <= 150 AND instr(display_name, char(0)) = 0 AND length(trim(display_name, char(9,10,11,12,13,28,29,30,31,32,133,160,5760,8192,8193,8194,8195,8196,8197,8198,8199,8200,8201,8202,8232,8233,8239,8287,12288))) > 0),
    CONSTRAINT ck_coverage_pools_owner_matches_type CHECK ((pool_type = 'SHARED' AND person_id IS NULL) OR (pool_type = 'INDIVIDUAL' AND person_id IS NOT NULL)),
    CONSTRAINT ck_coverage_pools_complete_history_as_of CHECK (history_status <> 'COMPLETE' OR history_as_of_date IS NOT NULL),
    CONSTRAINT fk_coverage_pools_policy_period_id_policy_periods FOREIGN KEY(policy_period_id) REFERENCES policy_periods (id) ON DELETE RESTRICT,
    CONSTRAINT ck_coverage_pools_pool_type CHECK (pool_type IN ('SHARED', 'INDIVIDUAL')),
    CONSTRAINT fk_coverage_pools_person_id_persons FOREIGN KEY(person_id) REFERENCES persons (id) ON DELETE RESTRICT,
    CONSTRAINT ck_coverage_pools_history_status CHECK (history_status IN ('UNKNOWN', 'PARTIAL', 'COMPLETE'))
);

CREATE UNIQUE INDEX uq_coverage_pools_individual ON coverage_pools (policy_period_id, person_id) WHERE pool_type = 'INDIVIDUAL';

CREATE UNIQUE INDEX uq_coverage_pools_shared ON coverage_pools (policy_period_id) WHERE pool_type = 'SHARED';

CREATE TABLE policy_versions (
    policy_period_id CHAR(32) NOT NULL,
    version_number INTEGER NOT NULL,
    effective_from DATE NOT NULL,
    version_type VARCHAR(11) NOT NULL,
    status VARCHAR(9) NOT NULL,
    endorsement_reference VARCHAR(150),
    supersedes_version_id CHAR(32),
    published_at DATETIME,
    id CHAR(32) NOT NULL,
    created_at DATETIME NOT NULL,
    CONSTRAINT pk_policy_versions PRIMARY KEY (id),
    CONSTRAINT uq_policy_versions_policy_period_id_version_number UNIQUE (policy_period_id, version_number),
    CONSTRAINT uq_policy_versions_policy_period_id_id UNIQUE (policy_period_id, id),
    CONSTRAINT fk_policy_versions_policy_period_id_supersedes_version_id_policy_versions FOREIGN KEY(policy_period_id, supersedes_version_id) REFERENCES policy_versions (policy_period_id, id) ON DELETE RESTRICT,
    CONSTRAINT ck_policy_versions_version_number_range CHECK ((typeof(version_number) = 'integer' AND version_number > 0)),
    CONSTRAINT ck_policy_versions_no_self_supersession CHECK (id <> supersedes_version_id),
    CONSTRAINT ck_policy_versions_publication_status CHECK ((status = 'PUBLISHED' AND published_at IS NOT NULL) OR (status = 'DRAFT' AND published_at IS NULL)),
    CONSTRAINT ck_policy_versions_endorsement_reference_length CHECK (length(endorsement_reference) <= 150 AND instr(endorsement_reference, char(0)) = 0),
    CONSTRAINT fk_policy_versions_policy_period_id_policy_periods FOREIGN KEY(policy_period_id) REFERENCES policy_periods (id) ON DELETE RESTRICT,
    CONSTRAINT ck_policy_versions_version_type CHECK (version_type IN ('INITIAL', 'ENDORSEMENT', 'CORRECTION')),
    CONSTRAINT ck_policy_versions_status CHECK (status IN ('DRAFT', 'PUBLISHED'))
);

CREATE INDEX ix_policy_versions_applicable ON policy_versions (policy_period_id, status, effective_from, version_number);

CREATE TABLE claim_documents (
    claim_id CHAR(32) NOT NULL,
    document_id CHAR(32) NOT NULL,
    id CHAR(32) NOT NULL,
    created_at DATETIME NOT NULL,
    CONSTRAINT pk_claim_documents PRIMARY KEY (id),
    CONSTRAINT uq_claim_documents_document_id UNIQUE (document_id),
    CONSTRAINT fk_claim_documents_claim_id_claims FOREIGN KEY(claim_id) REFERENCES claims (id) ON DELETE RESTRICT,
    CONSTRAINT fk_claim_documents_document_id_documents FOREIGN KEY(document_id) REFERENCES documents (id) ON DELETE RESTRICT
);

CREATE INDEX ix_claim_documents_claim_id ON claim_documents (claim_id);

CREATE TABLE claim_settlements (
    claim_id CHAR(32) NOT NULL,
    settlement_reference VARCHAR(150),
    outcome VARCHAR(18) NOT NULL,
    settled_amount_minor BIGINT,
    settlement_currency_code CHAR(3),
    settlement_date DATE,
    source_type VARCHAR(16) NOT NULL,
    source_revision_id CHAR(32),
    supersedes_settlement_id CHAR(32),
    notes TEXT,
    id CHAR(32) NOT NULL,
    created_at DATETIME NOT NULL,
    CONSTRAINT pk_claim_settlements PRIMARY KEY (id),
    CONSTRAINT uq_claim_settlements_claim_id_id UNIQUE (claim_id, id),
    CONSTRAINT fk_claim_settlements_claim_id_supersedes_settlement_id_claim_settlements FOREIGN KEY(claim_id, supersedes_settlement_id) REFERENCES claim_settlements (claim_id, id) ON DELETE RESTRICT,
    CONSTRAINT ck_claim_settlements_settlement_reference_length CHECK (length(settlement_reference) <= 150 AND instr(settlement_reference, char(0)) = 0),
    CONSTRAINT ck_claim_settlements_settled_amount_minor_range CHECK (settled_amount_minor IS NULL OR (typeof(settled_amount_minor) = 'integer' AND settled_amount_minor >= 0)),
    CONSTRAINT ck_claim_settlements_settlement_money_pair CHECK ((settled_amount_minor IS NULL) = (settlement_currency_code IS NULL)),
    CONSTRAINT ck_claim_settlements_no_self_supersession CHECK (id <> supersedes_settlement_id),
    CONSTRAINT ck_claim_settlements_insurer_document_evidence CHECK (source_type <> 'INSURER_DOCUMENT' OR source_revision_id IS NOT NULL),
    CONSTRAINT fk_claim_settlements_claim_id_claims FOREIGN KEY(claim_id) REFERENCES claims (id) ON DELETE RESTRICT,
    CONSTRAINT ck_claim_settlements_outcome CHECK (outcome IN ('APPROVED', 'PARTIALLY_APPROVED', 'REJECTED', 'UNKNOWN')),
    CONSTRAINT fk_claim_settlements_settlement_currency_code_currencies FOREIGN KEY(settlement_currency_code) REFERENCES currencies (code) ON DELETE RESTRICT,
    CONSTRAINT ck_claim_settlements_source_type CHECK (source_type IN ('USER_REPORTED', 'INSURER_DOCUMENT')),
    CONSTRAINT fk_claim_settlements_source_revision_id_document_revisions FOREIGN KEY(source_revision_id) REFERENCES document_revisions (id) ON DELETE RESTRICT
);

CREATE TABLE coverage_pool_versions (
    policy_period_id CHAR(32) NOT NULL,
    coverage_pool_id CHAR(32) NOT NULL,
    policy_version_id CHAR(32) NOT NULL,
    base_sum_insured_minor BIGINT,
    id CHAR(32) NOT NULL,
    created_at DATETIME NOT NULL,
    CONSTRAINT pk_coverage_pool_versions PRIMARY KEY (id),
    CONSTRAINT uq_coverage_pool_versions_coverage_pool_id_policy_version_id UNIQUE (coverage_pool_id, policy_version_id),
    CONSTRAINT uq_coverage_pool_versions_policy_version_id_id UNIQUE (policy_version_id, id),
    CONSTRAINT fk_coverage_pool_versions_policy_period_id_coverage_pool_id_coverage_pools FOREIGN KEY(policy_period_id, coverage_pool_id) REFERENCES coverage_pools (policy_period_id, id) ON DELETE RESTRICT,
    CONSTRAINT fk_coverage_pool_versions_policy_period_id_policy_version_id_policy_versions FOREIGN KEY(policy_period_id, policy_version_id) REFERENCES policy_versions (policy_period_id, id) ON DELETE RESTRICT,
    CONSTRAINT ck_coverage_pool_versions_base_sum_insured_minor_range CHECK (base_sum_insured_minor IS NULL OR (typeof(base_sum_insured_minor) = 'integer' AND base_sum_insured_minor >= 0))
);

CREATE TABLE policy_documents (
    policy_version_id CHAR(32) NOT NULL,
    document_id CHAR(32) NOT NULL,
    document_revision_id CHAR(32) NOT NULL,
    id CHAR(32) NOT NULL,
    created_at DATETIME NOT NULL,
    CONSTRAINT pk_policy_documents PRIMARY KEY (id),
    CONSTRAINT uq_policy_documents_policy_version_id_document_id UNIQUE (policy_version_id, document_id),
    CONSTRAINT fk_policy_documents_document_id_document_revision_id_document_revisions FOREIGN KEY(document_id, document_revision_id) REFERENCES document_revisions (document_id, id) ON DELETE RESTRICT,
    CONSTRAINT fk_policy_documents_policy_version_id_policy_versions FOREIGN KEY(policy_version_id) REFERENCES policy_versions (id) ON DELETE RESTRICT,
    CONSTRAINT fk_policy_documents_document_id_documents FOREIGN KEY(document_id) REFERENCES documents (id) ON DELETE RESTRICT
);

CREATE INDEX ix_policy_documents_document_revision_id ON policy_documents (document_revision_id);

CREATE TABLE coverage_transactions (
    coverage_pool_id CHAR(32) NOT NULL,
    claim_settlement_id CHAR(32),
    transaction_type VARCHAR(11) NOT NULL,
    amount_minor BIGINT NOT NULL,
    effective_date DATE NOT NULL,
    source_type VARCHAR(16) NOT NULL,
    source_revision_id CHAR(32),
    reverses_transaction_id CHAR(32),
    external_reference VARCHAR(150),
    notes TEXT,
    id CHAR(32) NOT NULL,
    created_at DATETIME NOT NULL,
    CONSTRAINT pk_coverage_transactions PRIMARY KEY (id),
    CONSTRAINT uq_coverage_transactions_coverage_pool_id_id UNIQUE (coverage_pool_id, id),
    CONSTRAINT uq_coverage_transactions_reverses_transaction_id UNIQUE (reverses_transaction_id),
    CONSTRAINT fk_coverage_transactions_coverage_pool_id_reverses_transaction_id_coverage_transactions FOREIGN KEY(coverage_pool_id, reverses_transaction_id) REFERENCES coverage_transactions (coverage_pool_id, id) ON DELETE RESTRICT,
    CONSTRAINT ck_coverage_transactions_amount_minor_range CHECK ((typeof(amount_minor) = 'integer' AND amount_minor <> 0)),
    CONSTRAINT ck_coverage_transactions_utilization_negative CHECK (transaction_type <> 'UTILIZATION' OR amount_minor < 0),
    CONSTRAINT ck_coverage_transactions_restoration_positive CHECK (transaction_type <> 'RESTORATION' OR amount_minor > 0),
    CONSTRAINT ck_coverage_transactions_reversal_reference CHECK ((transaction_type = 'REVERSAL') = (reverses_transaction_id IS NOT NULL)),
    CONSTRAINT ck_coverage_transactions_no_self_reversal CHECK (id <> reverses_transaction_id),
    CONSTRAINT ck_coverage_transactions_insurer_document_evidence CHECK (source_type <> 'INSURER_DOCUMENT' OR source_revision_id IS NOT NULL),
    CONSTRAINT ck_coverage_transactions_external_reference_length CHECK (length(external_reference) <= 150 AND instr(external_reference, char(0)) = 0),
    CONSTRAINT fk_coverage_transactions_coverage_pool_id_coverage_pools FOREIGN KEY(coverage_pool_id) REFERENCES coverage_pools (id) ON DELETE RESTRICT,
    CONSTRAINT fk_coverage_transactions_claim_settlement_id_claim_settlements FOREIGN KEY(claim_settlement_id) REFERENCES claim_settlements (id) ON DELETE RESTRICT,
    CONSTRAINT ck_coverage_transactions_transaction_type CHECK (transaction_type IN ('UTILIZATION', 'RESTORATION', 'ADJUSTMENT', 'REVERSAL')),
    CONSTRAINT ck_coverage_transactions_source_type CHECK (source_type IN ('USER_REPORTED', 'INSURER_DOCUMENT')),
    CONSTRAINT fk_coverage_transactions_source_revision_id_document_revisions FOREIGN KEY(source_revision_id) REFERENCES document_revisions (id) ON DELETE RESTRICT
);

CREATE INDEX ix_coverage_transactions_claim_settlement_id ON coverage_transactions (claim_settlement_id);

CREATE INDEX ix_coverage_transactions_pool_effective ON coverage_transactions (coverage_pool_id, effective_date);

CREATE TABLE policy_members (
    policy_version_id CHAR(32) NOT NULL,
    person_id CHAR(32) NOT NULL,
    coverage_pool_version_id CHAR(32),
    membership_number VARCHAR(150),
    relationship_to_holder VARCHAR(7),
    coverage_start_date DATE,
    id CHAR(32) NOT NULL,
    created_at DATETIME NOT NULL,
    CONSTRAINT pk_policy_members PRIMARY KEY (id),
    CONSTRAINT uq_policy_members_policy_version_id_person_id UNIQUE (policy_version_id, person_id),
    CONSTRAINT fk_policy_members_policy_version_id_coverage_pool_version_id_coverage_pool_versions FOREIGN KEY(policy_version_id, coverage_pool_version_id) REFERENCES coverage_pool_versions (policy_version_id, id) ON DELETE RESTRICT,
    CONSTRAINT ck_policy_members_membership_number_length CHECK (length(membership_number) <= 150 AND instr(membership_number, char(0)) = 0),
    CONSTRAINT fk_policy_members_policy_version_id_policy_versions FOREIGN KEY(policy_version_id) REFERENCES policy_versions (id) ON DELETE RESTRICT,
    CONSTRAINT fk_policy_members_person_id_persons FOREIGN KEY(person_id) REFERENCES persons (id) ON DELETE RESTRICT,
    CONSTRAINT ck_policy_members_relationship_to_holder CHECK (relationship_to_holder IN ('SELF', 'SPOUSE', 'CHILD', 'PARENT', 'PARTNER', 'OTHER', 'UNKNOWN'))
);

CREATE INDEX ix_policy_members_person_id ON policy_members (person_id);
