-- The latest status delta also buffers delivery before its base snapshot.
CREATE TABLE crm_message_status (
  workspace_id BIGINT UNSIGNED NOT NULL,
  message_id BIGINT UNSIGNED NOT NULL,
  revision BIGINT UNSIGNED NOT NULL,
  base_revision BIGINT UNSIGNED NOT NULL,
  status VARCHAR(64) NOT NULL,
  message_updated_at DATETIME(6) NOT NULL,
  PRIMARY KEY (workspace_id,message_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
