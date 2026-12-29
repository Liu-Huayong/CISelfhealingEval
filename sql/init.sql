-- CI 自愈评测系统 PostgreSQL 初始化脚本（v4.0，幂等可重复执行）
-- 4 张核心表：dataset_sample、eval_batch、task、metrics
-- 约定：时间字段统一使用 TIMESTAMPTZ（UTC）；表间使用逻辑外键，由应用层保证一致性并建立查询索引。

CREATE TABLE IF NOT EXISTS dataset_sample (
    id                  TEXT PRIMARY KEY,
    category            TEXT NOT NULL,
    subcategory         TEXT NOT NULL,
    task_language       TEXT NOT NULL,
    build_framework     TEXT,
    repo_count          INTEGER NOT NULL DEFAULT 1,
    repo_url            TEXT NOT NULL,
    commit_hash         TEXT NOT NULL,
    commit_created_time TIMESTAMPTZ NOT NULL,
    error_build_url     TEXT,
    mr_url              TEXT,
    reproduce_build     JSONB NOT NULL,
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 新增：评测批次表（明确记录一次批次触发包含的全部样本与实验元数据）
CREATE TABLE IF NOT EXISTS eval_batch (
    id                  UUID PRIMARY KEY,
    name                TEXT NOT NULL,
    description         TEXT,
    trigger_source      TEXT NOT NULL DEFAULT 'api',
    sample_ids          JSONB NOT NULL DEFAULT '[]'::jsonb,
    total_tasks         INTEGER NOT NULL DEFAULT 0,
    metadata            JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS task (
    id                  UUID PRIMARY KEY,
    dataset_sample_id   TEXT NOT NULL,
    batch_id            UUID,
    run_index           INTEGER NOT NULL DEFAULT 1,
    status              TEXT NOT NULL CHECK (status IN ('queued', 'running', 'success', 'failed', 'cancelled')),
    current_step        TEXT,
    completed_steps     INTEGER NOT NULL DEFAULT 0 CHECK (completed_steps BETWEEN 0 AND 5),
    failed_step         TEXT,
    error_type          TEXT,
    error_message       TEXT,
    skip_env_setup      BOOLEAN NOT NULL DEFAULT FALSE,
    keep_container      BOOLEAN NOT NULL DEFAULT FALSE,
    timed_out           BOOLEAN NOT NULL DEFAULT FALSE,
    model_name          TEXT,
    artifacts           JSONB,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    started_at          TIMESTAMPTZ,
    heartbeat_at        TIMESTAMPTZ,
    completed_at        TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS metrics (
    task_id                     UUID PRIMARY KEY,
    -- 修复结果（7 项）
    verdict                     TEXT,
    score                       DOUBLE PRECISION,
    acceptance_result           TEXT,
    acceptance_item_results     JSONB,
    patch_added_lines           INTEGER,
    patch_deleted_lines         INTEGER,
    patch_changed_lines         INTEGER,
    -- Token（6 项）
    total_tokens                INTEGER,
    input_tokens                INTEGER,
    output_tokens               INTEGER,
    cache_read_tokens           INTEGER,
    cache_write_tokens          INTEGER,
    avg_input_tokens_per_round  INTEGER,
    -- 执行过程（4 项）
    interaction_round_count     INTEGER,
    tool_call_count             INTEGER,
    validation_count            INTEGER,
    end_to_end_duration_ms      INTEGER,
    -- 扩展：确定性门禁校验（向后兼容可空列）
    reproduce_failed_before_fix BOOLEAN,
    build_passed_after_fix      BOOLEAN,
    created_at                  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 关键查询索引
CREATE INDEX IF NOT EXISTS idx_task_status_created ON task (status, created_at);
CREATE INDEX IF NOT EXISTS idx_task_status_heartbeat ON task (status, heartbeat_at);
CREATE INDEX IF NOT EXISTS idx_task_batch_id ON task (batch_id);
CREATE INDEX IF NOT EXISTS idx_task_sample_id ON task (dataset_sample_id);
CREATE INDEX IF NOT EXISTS idx_eval_batch_created ON eval_batch (created_at DESC);
