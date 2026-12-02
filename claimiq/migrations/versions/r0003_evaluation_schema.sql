CREATE TABLE evaluation_runs (
    claim_id CHAR(32),
    mode VARCHAR(7) NOT NULL,
    status VARCHAR(19) NOT NULL,
    workflow_type VARCHAR(100) NOT NULL,
    workflow_version INTEGER NOT NULL,
    engine_version VARCHAR(50) NOT NULL,
    result_payload JSON,
    result_schema_version INTEGER,
    error_code VARCHAR(100),
    started_at DATETIME,
    finished_at DATETIME,
    id CHAR(32) NOT NULL,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    CONSTRAINT pk_evaluation_runs PRIMARY KEY (id),
    CONSTRAINT ck_evaluation_runs_workflow_type_length CHECK (length(workflow_type) <= 100 AND instr(workflow_type, char(0)) = 0 AND length(trim(workflow_type, char(9,10,11,12,13,28,29,30,31,32,133,160,5760,8192,8193,8194,8195,8196,8197,8198,8199,8200,8201,8202,8232,8233,8239,8287,12288))) > 0),
    CONSTRAINT ck_evaluation_runs_engine_version_length CHECK (length(engine_version) <= 50 AND instr(engine_version, char(0)) = 0 AND length(trim(engine_version, char(9,10,11,12,13,28,29,30,31,32,133,160,5760,8192,8193,8194,8195,8196,8197,8198,8199,8200,8201,8202,8232,8233,8239,8287,12288))) > 0),
    CONSTRAINT ck_evaluation_runs_error_code_length CHECK (length(error_code) <= 100 AND instr(error_code, char(0)) = 0 AND length(trim(error_code, char(9,10,11,12,13,28,29,30,31,32,133,160,5760,8192,8193,8194,8195,8196,8197,8198,8199,8200,8201,8202,8232,8233,8239,8287,12288))) > 0),
    CONSTRAINT ck_evaluation_runs_workflow_version_range CHECK ((typeof(workflow_version) = 'integer' AND workflow_version > 0)),
    CONSTRAINT ck_evaluation_runs_result_schema_version_range CHECK (result_schema_version IS NULL OR (typeof(result_schema_version) = 'integer' AND result_schema_version > 0)),
    CONSTRAINT ck_evaluation_runs_mode_claim CHECK ((mode = 'QUICK') = (claim_id IS NULL)),
    CONSTRAINT ck_evaluation_runs_result_pair CHECK ((result_payload IS NULL) = (result_schema_version IS NULL) AND (status = 'COMPLETED') = (result_payload IS NOT NULL) AND (result_payload IS NULL OR json_type(result_payload) = 'object')),
    CONSTRAINT ck_evaluation_runs_lifecycle_times CHECK ((status IN ('COMPLETED', 'FAILED', 'CANCELLED')) = (finished_at IS NOT NULL) AND (status NOT IN ('RUNNING', 'AWAITING_REASONING', 'AWAITING_USER_INPUT', 'COMPLETED') OR started_at IS NOT NULL) AND (status <> 'CREATED' OR started_at IS NULL) AND (started_at IS NULL OR started_at >= created_at) AND (finished_at IS NULL OR finished_at >= coalesce(started_at, created_at)) AND updated_at >= coalesce(finished_at, started_at, created_at)),
    CONSTRAINT ck_evaluation_runs_error_status CHECK ((status IN ('FAILED', 'RECOVERY_REQUIRED')) = (error_code IS NOT NULL)),
    CONSTRAINT fk_evaluation_runs_claim_id_claims FOREIGN KEY(claim_id) REFERENCES claims (id) ON DELETE RESTRICT,
    CONSTRAINT ck_evaluation_runs_mode CHECK (mode IN ('QUICK', 'MANAGED')),
    CONSTRAINT ck_evaluation_runs_status CHECK (status IN ('CREATED', 'RUNNING', 'AWAITING_REASONING', 'AWAITING_USER_INPUT', 'COMPLETED', 'FAILED', 'CANCELLED', 'RECOVERY_REQUIRED'))
);

CREATE INDEX ix_evaluation_runs_claim_created ON evaluation_runs (claim_id, created_at);

CREATE INDEX ix_evaluation_runs_created_id ON evaluation_runs (created_at, id);

CREATE INDEX ix_evaluation_runs_status_updated ON evaluation_runs (status, updated_at);

CREATE TABLE evaluation_snapshots (
    evaluation_id CHAR(32) NOT NULL,
    schema_version INTEGER NOT NULL,
    payload JSON NOT NULL,
    payload_sha256 CHAR(64) NOT NULL,
    created_at DATETIME NOT NULL,
    CONSTRAINT pk_evaluation_snapshots PRIMARY KEY (evaluation_id),
    CONSTRAINT ck_evaluation_snapshots_schema_version_range CHECK ((typeof(schema_version) = 'integer' AND schema_version > 0)),
    CONSTRAINT ck_evaluation_snapshots_payload_sha256_format CHECK (length(payload_sha256) = 64 AND payload_sha256 NOT GLOB '*[^0-9a-f]*' AND instr(payload_sha256, char(0)) = 0),
    CONSTRAINT ck_evaluation_snapshots_object_payload CHECK (json_type(payload) = 'object'),
    CONSTRAINT fk_evaluation_snapshots_evaluation_id_evaluation_runs FOREIGN KEY(evaluation_id) REFERENCES evaluation_runs (id) ON DELETE RESTRICT
);

CREATE TABLE reasoning_tasks (
    evaluation_id CHAR(32) NOT NULL,
    sequence_number INTEGER NOT NULL,
    task_type VARCHAR(100) NOT NULL,
    task_version INTEGER NOT NULL,
    task_kind VARCHAR(10) NOT NULL,
    status VARCHAR(17) NOT NULL,
    interrupt_id TEXT NOT NULL,
    request_payload JSON NOT NULL,
    response_payload JSON,
    response_sha256 CHAR(64),
    accepted_at DATETIME,
    applied_at DATETIME,
    id CHAR(32) NOT NULL,
    created_at DATETIME NOT NULL,
    CONSTRAINT pk_reasoning_tasks PRIMARY KEY (id),
    CONSTRAINT uq_reasoning_tasks_evaluation_id_sequence_number UNIQUE (evaluation_id, sequence_number),
    CONSTRAINT uq_reasoning_tasks_evaluation_id_interrupt_id UNIQUE (evaluation_id, interrupt_id),
    CONSTRAINT ck_reasoning_tasks_sequence_number_range CHECK ((typeof(sequence_number) = 'integer' AND sequence_number > 0)),
    CONSTRAINT ck_reasoning_tasks_task_version_range CHECK ((typeof(task_version) = 'integer' AND task_version > 0)),
    CONSTRAINT ck_reasoning_tasks_task_type_length CHECK (length(task_type) <= 100 AND instr(task_type, char(0)) = 0 AND length(trim(task_type, char(9,10,11,12,13,28,29,30,31,32,133,160,5760,8192,8193,8194,8195,8196,8197,8198,8199,8200,8201,8202,8232,8233,8239,8287,12288))) > 0),
    CONSTRAINT ck_reasoning_tasks_interrupt_id_length CHECK (length(interrupt_id) <= 200 AND instr(interrupt_id, char(0)) = 0 AND length(trim(interrupt_id, char(9,10,11,12,13,28,29,30,31,32,133,160,5760,8192,8193,8194,8195,8196,8197,8198,8199,8200,8201,8202,8232,8233,8239,8287,12288))) > 0),
    CONSTRAINT ck_reasoning_tasks_response_sha256_format CHECK (length(response_sha256) = 64 AND response_sha256 NOT GLOB '*[^0-9a-f]*' AND instr(response_sha256, char(0)) = 0),
    CONSTRAINT ck_reasoning_tasks_object_request CHECK (json_type(request_payload) = 'object'),
    CONSTRAINT ck_reasoning_tasks_response_lifecycle CHECK ((response_payload IS NULL) = (response_sha256 IS NULL) AND (response_payload IS NULL) = (accepted_at IS NULL) AND (response_payload IS NULL OR json_type(response_payload) = 'object') AND (status <> 'PENDING' OR accepted_at IS NULL) AND (status NOT IN ('RESPONSE_ACCEPTED', 'APPLIED') OR accepted_at IS NOT NULL) AND (status = 'APPLIED') = (applied_at IS NOT NULL) AND (accepted_at IS NULL OR accepted_at >= created_at) AND (applied_at IS NULL OR applied_at >= accepted_at)),
    CONSTRAINT fk_reasoning_tasks_evaluation_id_evaluation_runs FOREIGN KEY(evaluation_id) REFERENCES evaluation_runs (id) ON DELETE RESTRICT,
    CONSTRAINT ck_reasoning_tasks_task_kind CHECK (task_kind IN ('REASONING', 'USER_INPUT')),
    CONSTRAINT ck_reasoning_tasks_status CHECK (status IN ('PENDING', 'RESPONSE_ACCEPTED', 'APPLIED', 'CANCELLED'))
);

CREATE UNIQUE INDEX uq_reasoning_tasks_unresolved ON reasoning_tasks (evaluation_id) WHERE status IN ('PENDING', 'RESPONSE_ACCEPTED');
