"""HTTP 接口请求与响应 Pydantic 模型。

严格保持与 v3.0 契约（§3）向后兼容，同时扩展批次管理、任务列表与取消接口。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class EvaluationOptions(BaseModel):
    skip_env_setup: bool = False
    keep_container: bool = False


class CreateEvaluationRequest(BaseModel):
    task_id: str = Field(..., min_length=1, description="评测项 ID（dataset_sample.id）")
    options: EvaluationOptions = Field(default_factory=EvaluationOptions)
    # 可选扩展字段：当外部脚本并发调用单条触发时，传同一个 batch_id 即可自动归组
    batch_id: str | None = Field(default=None, description="可选：归属批次 UUID")
    batch_name: str | None = Field(default=None, description="可选：自动创建批次时的名称")
    run_index: int = Field(default=1, ge=1, description="同批次同样本运行序号（支持 pass@k）")
    model_name: str | None = Field(default=None, description="可选：记录本次评测使用的模型名")


class CreateEvaluationResponse(BaseModel):
    id: str
    task_id: str
    status: str
    created_at: datetime
    poll_url: str
    batch_id: str | None = None


class StepProgressSchema(BaseModel):
    name: str
    label: str
    status: str


class ProgressSchema(BaseModel):
    completed: int
    total: int
    step_name: str
    steps: list[StepProgressSchema]


class AcceptanceItemSchema(BaseModel):
    model_config = ConfigDict(extra="ignore")

    step: str | int | None = None
    dimension: str | None = None
    score: str | float | int | None = None
    status: str | None = None


class RepairResultMetricsSchema(BaseModel):
    verdict: str | None = None
    score: float | None = None
    acceptance_result: str | None = None
    acceptance_item_results: list[AcceptanceItemSchema] | None = None
    patch_added_lines: int | None = None
    patch_deleted_lines: int | None = None
    patch_changed_lines: int | None = None


class TokenUsageMetricsSchema(BaseModel):
    total_tokens: int | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    cache_read_tokens: int | None = None
    cache_write_tokens: int | None = None
    avg_input_tokens_per_round: int | None = None


class ExecutionProcessMetricsSchema(BaseModel):
    interaction_round_count: int | None = None
    tool_call_count: int | None = None
    validation_count: int | None = None
    end_to_end_duration_ms: int | None = None


class MetricsSchema(BaseModel):
    repair_result: RepairResultMetricsSchema
    token_usage: TokenUsageMetricsSchema
    execution_process: ExecutionProcessMetricsSchema


class ArtifactsSchema(BaseModel):
    """容忍旧库或扩展字段的多余键/缺键，避免 500。"""

    model_config = ConfigDict(extra="ignore")

    metrics_file: str | None = None
    ai_fix_patch: str | None = None
    golden_patch: str | None = None
    consistency_report: str | None = None
    pipeline_log: str | None = None
    debug_log: str | None = None
    error_log: str | None = None
    diagnostic: str | None = None


class ErrorDetailSchema(BaseModel):
    type: str
    message: str


class EvaluationDetailResponse(BaseModel):
    id: str
    task_id: str
    status: str
    category: str | None = None
    subcategory: str | None = None
    batch_id: str | None = None
    run_index: int = 1
    model_name: str | None = None
    timed_out: bool = False
    queue_position: int | None = None
    current_step: str | None = None
    progress: ProgressSchema | None = None
    metrics: MetricsSchema | None = None
    artifacts: ArtifactsSchema | None = None
    failed_step: str | None = None
    error: ErrorDetailSchema | None = None
    created_at: datetime
    started_at: datetime | None = None
    completed_at: datetime | None = None


class CreateBatchRequest(BaseModel):
    name: str = Field(..., min_length=1, description="批次名称，如 2026-12-29-model-a")
    description: str | None = None
    trigger_source: str = Field(default="api", description="触发来源，如 api / script / ci")
    # sample_ids 留空时，按过滤条件（category / task_language）或全量选择样本
    sample_ids: list[str] | None = Field(default=None, description="指定样本 ID 列表")
    category: str | None = Field(default=None, description="按分类过滤（sample_ids 为空时生效）")
    task_language: str | None = Field(
        default=None, description="按语言过滤（sample_ids 为空时生效）"
    )
    repeat_count: int = Field(default=1, ge=1, le=20, description="每个样本重复评测次数")
    model_name: str | None = Field(default=None, description="本次批次被测模型名称")
    metadata: dict[str, Any] = Field(default_factory=dict, description="实验元数据（skill版本等）")
    options: EvaluationOptions = Field(default_factory=EvaluationOptions)


class BatchTaskItemSchema(BaseModel):
    id: str
    task_id: str
    run_index: int
    status: str
    category: str | None = None
    subcategory: str | None = None
    current_step: str | None = None
    failed_step: str | None = None
    verdict: str | None = None
    score: float | None = None
    timed_out: bool = False
    created_at: datetime
    completed_at: datetime | None = None


class CreateBatchResponse(BaseModel):
    batch_id: str
    name: str
    total_samples: int
    total_tasks: int
    sample_ids: list[str]
    task_ids: list[str]
    poll_url: str
    created_at: datetime


class BatchSummaryStatsSchema(BaseModel):
    total_tasks: int
    queued: int
    running: int
    success: int
    failed: int
    cancelled: int
    completion_rate: float
    avg_score: float | None = None
    verdict_counts: dict[str, int] = Field(default_factory=dict)
    total_tokens: int = 0
    avg_duration_ms: int | None = None


class BatchDetailResponse(BaseModel):
    batch_id: str
    name: str
    description: str | None = None
    trigger_source: str
    sample_ids: list[str]
    metadata: dict[str, Any]
    summary: BatchSummaryStatsSchema
    tasks: list[BatchTaskItemSchema]
    created_at: datetime


class ReadinessSchema(BaseModel):
    runtime_mode: str
    image_ready: bool
    skills_ready: dict[str, bool]
    missing_assets: list[str]


class HealthResponse(BaseModel):
    status: str
    docker: bool
    redis: bool
    database: bool = True
    storage: bool = True
    readiness: ReadinessSchema | None = None
