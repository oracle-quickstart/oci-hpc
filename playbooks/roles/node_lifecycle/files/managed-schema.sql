-- Apply explicitly to the customer's selected managed MySQL database.
CREATE TABLE IF NOT EXISTS node_lifecycle (
 source_id VARCHAR(128) NOT NULL,
 deployment_id VARCHAR(128) NOT NULL,
 cluster_name VARCHAR(128) NOT NULL,
 serial VARCHAR(128) NOT NULL,
 record_source VARCHAR(32) NOT NULL,
 state VARCHAR(32) NOT NULL,
 started_at BIGINT NULL,
 terminated_at BIGINT NULL,
 start_basis VARCHAR(64) NOT NULL,
 termination_basis VARCHAR(64) NOT NULL,
 up_days DECIMAL(14,2) NULL,
 down_days DECIMAL(14,2) NULL,
 observed_at BIGINT NOT NULL,
 query_hash CHAR(64) NOT NULL,
 PRIMARY KEY (source_id, deployment_id)
) ENGINE=InnoDB;
CREATE TABLE IF NOT EXISTS node_lifecycle_exports (
 source_id VARCHAR(128) PRIMARY KEY,
 observed_at BIGINT NOT NULL,
 uploaded_at BIGINT NOT NULL,
 row_count BIGINT NOT NULL,
 query_hash CHAR(64) NOT NULL
) ENGINE=InnoDB;
