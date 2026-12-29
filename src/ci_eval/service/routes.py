"""HTTP API 路由定义。

接口分为两组：
1. 原 v3.0 核心契约接口（100% 向后兼容）：
   - POST /api/v1/evaluations
   - GET  /api/v1/evaluations/{id}
   - GET  /api/v1/health
2. 重构增强接口（批次管理、样本查看、任务列表与取消）：
   - POST /api/v1/batches
   - GET  /api/v1/batches
   - GET  /api/v1/batches/{batch_id}
   - GET  /api/v1/evaluations
   - POST /api/v1/evaluations/{id}/cancel
   - GET  /api/v1/samples
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request, status

from ci_eval.domain.models import EvalBatch, EvalTask, TaskStatus, build_progress
from ci_eval.domain.schemas import (
    ArtifactsSchema,
    BatchDetailResponse,
    BatchSummaryStatsSchema,
    BatchTaskItemSchema,
    CreateBatchRequest,
    CreateBatchResponse,
    CreateEvaluationRequest,
    CreateEvaluationResponse,
    ErrorDetailSchema,
    EvaluationDetailResponse,
    HealthResponse,
    MetricsSchema,
    ProgressSchema,
    ReadinessSchema,
)
from ci_eval.runtime.container import check_assets_readiness

router = APIRouter(prefix="/api/v1")


def _validate_uuid(raw_id: str, error_type: str = "InvalidId") -> str:
    try:
        return str(uuid.UUID(raw_id))
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"type": error_type, "message": f"Invalid UUID: {raw_id}"},
        ) from exc


def _build_evaluation_detail(
    container: Any,
    task: EvalTask,
    *,
    sample: Any = None,
    metrics: Any = None,
    use_prefetched: bool = False,
) -> EvaluationDetailResponse:
    resolved_sample = (
        sample if use_prefetched else container.repo.get_sample(task.dataset_sample_id)
    )
    category = resolved_sample.category if resolved_sample else None
    subcategory = resolved_sample.subcategory if resolved_sample else None

    queue_position = (
        container.repo.get_queue_position(task.id) if task.status == TaskStatus.QUEUED else None
    )
    progress_raw = build_progress(task.status, task.current_step, task.completed_steps)
    progress = ProgressSchema.model_validate(progress_raw) if progress_raw else None

    metrics_obj: MetricsSchema | None = None
    if task.status == TaskStatus.SUCCESS:
        db_metrics = metrics if use_prefetched else container.repo.get_metrics(task.id)
        if db_metrics is not None:
            metrics_obj = MetricsSchema.model_validate(db_metrics.to_api_dict())

    artifacts_obj: ArtifactsSchema | None = None
    if task.artifacts and task.status in {TaskStatus.SUCCESS, TaskStatus.FAILED}:
        resolved = container.artifacts.resolve_artifact_urls(task.artifacts)
        if resolved:
            artifacts_obj = ArtifactsSchema.model_validate(resolved)

    error_obj: ErrorDetailSchema | None = None
    if task.status in {TaskStatus.FAILED, TaskStatus.CANCELLED} and task.error_type:
        error_obj = ErrorDetailSchema(
            type=task.error_type,
            message=task.error_message or "",
        )

    return EvaluationDetailResponse(
        id=task.id,
        task_id=task.dataset_sample_id,
        status=task.status.value,
        category=category,
        subcategory=subcategory,
        batch_id=task.batch_id,
        run_index=task.run_index,
        model_name=task.model_name,
        timed_out=task.timed_out,
        queue_position=queue_position,
        current_step=task.current_step if task.status == TaskStatus.RUNNING else None,
        progress=progress,
        metrics=metrics_obj,
        artifacts=artifacts_obj,
        failed_step=task.failed_step if task.status == TaskStatus.FAILED else None,
        error=error_obj,
        created_at=task.created_at,
        started_at=task.started_at,
        completed_at=task.completed_at,
    )


def _dispatch_or_fail(container: Any, task: EvalTask) -> None:
    """投递队列；若投递失败则立即标记任务 failed，避免永久僵尸 queued。"""
    try:
        container.queue.enqueue_evaluation(task.id)
    except Exception as exc:
        container.repo.mark_failed(
            task_id=task.id,
            failed_step=None,
            error_type="QueueDispatchError",
            error_message=f"Failed to enqueue task: {exc}",
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"type": "QueueUnavailable", "message": f"Failed to enqueue task: {exc}"},
        ) from exc


# ---------------------------------------------------------------------------
# 1. 核心单任务评测接口（严格兼容 v3.0 契约）
# ---------------------------------------------------------------------------


@router.post(
    "/evaluations",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=CreateEvaluationResponse,
    tags=["evaluations"],
)
def create_evaluation(
    payload: CreateEvaluationRequest, request: Request
) -> CreateEvaluationResponse:
    container = request.app.state.container
    sample = container.repo.get_sample(payload.task_id)
    if sample is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"type": "TaskNotFound", "message": f"Sample not found: {payload.task_id}"},
        )

    batch_id: str | None = None
    if payload.batch_id:
        batch_id = _validate_uuid(payload.batch_id, error_type="InvalidBatchId")
        container.repo.ensure_batch_with_sample(
            batch_id=batch_id,
            sample_id=sample.id,
            name=payload.batch_name,
            trigger_source="api:single",
        )

    task = EvalTask(
        id=str(uuid.uuid4()),
        dataset_sample_id=sample.id,
        batch_id=batch_id,
        run_index=payload.run_index,
        status=TaskStatus.QUEUED,
        skip_env_setup=payload.options.skip_env_setup,
        keep_container=payload.options.keep_container,
        model_name=payload.model_name,
    )
    container.repo.create_task(task)
    _dispatch_or_fail(container, task)

    return CreateEvaluationResponse(
        id=task.id,
        task_id=task.dataset_sample_id,
        status=task.status.value,
        created_at=task.created_at,
        poll_url=f"/api/v1/evaluations/{task.id}",
        batch_id=task.batch_id,
    )


@router.get(
    "/evaluations/{evaluation_id}",
    response_model=EvaluationDetailResponse,
    tags=["evaluations"],
)
def get_evaluation(evaluation_id: str, request: Request) -> EvaluationDetailResponse:
    container = request.app.state.container
    normalized_id = _validate_uuid(evaluation_id)
    task = container.repo.get_task(normalized_id)
    if task is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "type": "EvaluationNotFound",
                "message": f"Evaluation not found: {normalized_id}",
            },
        )
    return _build_evaluation_detail(container, task)


@router.get(
    "/evaluations",
    response_model=list[EvaluationDetailResponse],
    tags=["evaluations"],
)
def list_evaluations(
    request: Request,
    batch_id: str | None = Query(default=None),
    task_status: str | None = Query(default=None, alias="status"),
    sample_id: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
) -> list[EvaluationDetailResponse]:
    container = request.app.state.container
    parsed_batch = _validate_uuid(batch_id, "InvalidBatchId") if batch_id else None
    parsed_status: TaskStatus | None = None
    if task_status:
        try:
            parsed_status = TaskStatus(task_status)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail={"type": "InvalidStatus", "message": f"Unknown status: {task_status}"},
            ) from exc

    tasks = container.repo.list_tasks(
        batch_id=parsed_batch,
        status=parsed_status,
        sample_id=sample_id,
        limit=limit,
        offset=offset,
        order_desc=True,
    )
    # 批量预取样本与指标，彻底消除列表页 N+1 数据库查询
    samples_map = container.repo.get_samples_map([t.dataset_sample_id for t in tasks])
    success_ids = [t.id for t in tasks if t.status == TaskStatus.SUCCESS]
    metrics_map = container.repo.get_metrics_map(success_ids)
    return [
        _build_evaluation_detail(
            container,
            t,
            sample=samples_map.get(t.dataset_sample_id),
            metrics=metrics_map.get(t.id),
            use_prefetched=True,
        )
        for t in tasks
    ]


@router.post(
    "/evaluations/{evaluation_id}/cancel",
    response_model=EvaluationDetailResponse,
    tags=["evaluations"],
)
def cancel_evaluation(evaluation_id: str, request: Request) -> EvaluationDetailResponse:
    container = request.app.state.container
    normalized_id = _validate_uuid(evaluation_id)
    task = container.repo.get_task(normalized_id)
    if task is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "type": "EvaluationNotFound",
                "message": f"Evaluation not found: {normalized_id}",
            },
        )
    if task.status.is_terminal:
        return _build_evaluation_detail(container, task)

    container.repo.mark_cancelled(normalized_id)
    if not task.keep_container and container.runtime.is_available():
        container.runtime.remove_container(task.container_name)
        container.runtime.remove_container(f"{task.container_name}-eval")
    refreshed = container.repo.get_task(normalized_id)
    assert refreshed is not None
    return _build_evaluation_detail(container, refreshed)


# ---------------------------------------------------------------------------
# 1.5 在线排障接口（日志 / 诊断 / 补丁查看与一键重试）
# ---------------------------------------------------------------------------

_ALLOWED_INSPECT_FILES: dict[str, tuple[str, ...]] = {
    "pipeline.log": ("pipeline.log",),
    "diagnostic.json": ("diagnostic.json", "analysis_report/diagnostic.json"),
    "error.log": ("error.log", "analysis_report/error.log"),
    "debug.log": ("debug.log", "analysis_report/debug.log"),
    "eval_debug.log": ("eval_debug.log", "analysis_report/eval_debug.log"),
    "ai_fix.patch": ("analysis_report/ai_fix.patch", "ai_fix.patch"),
    "golden.patch": ("golden.patch", "analysis_report/golden.patch"),
    "patch_consistency.md": ("analysis_report/patch_consistency.md", "patch_consistency.md"),
    "patch_consistency.json": ("analysis_report/patch_consistency.json", "patch_consistency.json"),
    "analysis-fix.md": ("analysis_report/analysis-fix.md", "analysis-fix.md"),
    "reproduce.sh": ("reproduce.sh",),
}

# 本地文件不存在时，按 file_key 映射到 task.artifacts 中的 MinIO/S3 字段名
_FILE_KEY_TO_ARTIFACT_FIELD: dict[str, str] = {
    "pipeline.log": "pipeline_log",
    "diagnostic.json": "diagnostic",
    "error.log": "error_log",
    "debug.log": "debug_log",
    "ai_fix.patch": "ai_fix_patch",
    "golden.patch": "golden_patch",
    "patch_consistency.md": "consistency_report",
    "metrics.yaml": "metrics_file",
}


def _resolve_task_work_dir(container: Any, task: EvalTask) -> Path | None:
    sample = container.repo.get_sample(task.dataset_sample_id)
    if sample is None:
        return None
    return container.config.evaluations_dir_path / sample.safe_id / task.id


def _locate_inspect_file(work_dir: Path, file_key: str) -> Path | None:
    if file_key == "metrics.yaml":
        result_dir = work_dir / "result"
        if result_dir.exists():
            matches = sorted(result_dir.glob("metrics_*.yaml"))
            if matches:
                return matches[0]
        return None

    candidates = _ALLOWED_INSPECT_FILES.get(file_key)
    if not candidates:
        return None
    for rel in candidates:
        p = work_dir / rel
        if p.exists() and p.is_file():
            return p
    return None


@router.get("/evaluations/{evaluation_id}/diagnostic", tags=["troubleshooting"])
def get_evaluation_diagnostic(evaluation_id: str, request: Request) -> dict[str, Any]:
    """返回任务各阶段 diagnostic.json 与当前可供在线查看的文件清单。"""
    container = request.app.state.container
    normalized_id = _validate_uuid(evaluation_id)
    task = container.repo.get_task(normalized_id)
    if task is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "type": "EvaluationNotFound",
                "message": f"Evaluation not found: {normalized_id}",
            },
        )

    work_dir = _resolve_task_work_dir(container, task)
    diagnostic_data: dict[str, Any] = {}
    available_files: list[dict[str, Any]] = []
    seen_keys: set[str] = set()

    if work_dir is not None and work_dir.exists():
        diag_path = _locate_inspect_file(work_dir, "diagnostic.json")
        if diag_path is not None:
            try:
                diagnostic_data = json.loads(diag_path.read_text(encoding="utf-8"))
            except Exception:
                diagnostic_data = {}

        for key in (*_ALLOWED_INSPECT_FILES.keys(), "metrics.yaml"):
            found = _locate_inspect_file(work_dir, key)
            if found is not None:
                available_files.append({"key": key, "size_bytes": found.stat().st_size})
                seen_keys.add(key)

    # 补充 MinIO/S3 中已归档但本机未落盘的文件（跨节点排障）
    if task.artifacts:
        for file_key, art_field in _FILE_KEY_TO_ARTIFACT_FIELD.items():
            if file_key in seen_keys:
                continue
            ref = task.artifacts.get(art_field)
            if isinstance(ref, str) and ref.startswith("s3://"):
                available_files.append({"key": file_key, "size_bytes": 0, "source": "s3"})
                seen_keys.add(file_key)
                if file_key == "diagnostic.json" and not diagnostic_data:
                    s3_diag = container.artifacts.read_text(ref)
                    if s3_diag:
                        try:
                            diagnostic_data = json.loads(s3_diag[0])
                        except Exception:
                            diagnostic_data = {}

    return {
        "task_id": task.id,
        "sample_id": task.dataset_sample_id,
        "status": task.status.value,
        "diagnostic": diagnostic_data,
        "available_files": available_files,
    }


@router.get("/evaluations/{evaluation_id}/files/{file_key}", tags=["troubleshooting"])
def read_evaluation_file(
    evaluation_id: str,
    file_key: str,
    request: Request,
    tail_lines: int = Query(default=0, ge=0, le=5000),
) -> dict[str, Any]:
    """在线读取白名单内的日志、补丁或报告文本（防路径穿越，最大返回 512KB）。"""
    container = request.app.state.container
    normalized_id = _validate_uuid(evaluation_id)
    if file_key != "metrics.yaml" and file_key not in _ALLOWED_INSPECT_FILES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"type": "InvalidFileKey", "message": f"Unsupported file key: {file_key}"},
        )

    task = container.repo.get_task(normalized_id)
    if task is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "type": "EvaluationNotFound",
                "message": f"Evaluation not found: {normalized_id}",
            },
        )

    work_dir = _resolve_task_work_dir(container, task)
    target = _locate_inspect_file(work_dir, file_key) if work_dir else None
    max_bytes = 512 * 1024

    if target is not None:
        raw_bytes = target.read_bytes()
        size_bytes = len(raw_bytes)
        truncated = size_bytes > max_bytes
        text = raw_bytes[-max_bytes:].decode("utf-8", errors="replace")
    else:
        # 本地文件不存在时回退从 MinIO/S3 读取
        art_field = _FILE_KEY_TO_ARTIFACT_FIELD.get(file_key)
        ref = task.artifacts.get(art_field) if (task.artifacts and art_field) else None
        s3_result = (
            container.artifacts.read_text(ref, max_bytes=max_bytes)
            if isinstance(ref, str) and ref.startswith("s3://")
            else None
        )
        if s3_result is None:
            return {
                "task_id": task.id,
                "file_key": file_key,
                "exists": False,
                "size_bytes": 0,
                "truncated": False,
                "content": "",
            }
        text, size_bytes, truncated = s3_result

    if tail_lines > 0:
        lines = text.splitlines()
        if len(lines) > tail_lines:
            truncated = True
            text = "\n".join(lines[-tail_lines:])

    return {
        "task_id": task.id,
        "file_key": file_key,
        "exists": True,
        "size_bytes": size_bytes,
        "truncated": truncated,
        "content": text,
    }


@router.post(
    "/evaluations/{evaluation_id}/retry",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=CreateEvaluationResponse,
    tags=["evaluations"],
)
def retry_evaluation(evaluation_id: str, request: Request) -> CreateEvaluationResponse:
    """基于已有任务参数发起一次新重试（保留所属 batch_id 与模型名，run_index+1）。"""
    container = request.app.state.container
    normalized_id = _validate_uuid(evaluation_id)
    original = container.repo.get_task(normalized_id)
    if original is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={
                "type": "EvaluationNotFound",
                "message": f"Evaluation not found: {normalized_id}",
            },
        )

    if original.batch_id:
        container.repo.ensure_batch_with_sample(
            batch_id=original.batch_id,
            sample_id=original.dataset_sample_id,
            trigger_source="api:retry",
        )

    new_task = EvalTask(
        id=str(uuid.uuid4()),
        dataset_sample_id=original.dataset_sample_id,
        batch_id=original.batch_id,
        run_index=original.run_index + 1,
        status=TaskStatus.QUEUED,
        skip_env_setup=original.skip_env_setup,
        keep_container=original.keep_container,
        model_name=original.model_name,
    )
    container.repo.create_task(new_task)
    _dispatch_or_fail(container, new_task)

    return CreateEvaluationResponse(
        id=new_task.id,
        task_id=new_task.dataset_sample_id,
        status=new_task.status.value,
        created_at=new_task.created_at,
        poll_url=f"/api/v1/evaluations/{new_task.id}",
        batch_id=new_task.batch_id,
    )


# ---------------------------------------------------------------------------
# 2. 批次评测接口（核心重构新增：明确批次包含样本 + 聚合统计）
# ---------------------------------------------------------------------------


@router.post(
    "/batches",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=CreateBatchResponse,
    tags=["batches"],
)
def create_batch(payload: CreateBatchRequest, request: Request) -> CreateBatchResponse:
    container = request.app.state.container

    if payload.sample_ids is not None:
        # 保留输入顺序并去重，同时校验全部存在
        unique_ids = list(dict.fromkeys(payload.sample_ids))
        missing = [sid for sid in unique_ids if container.repo.get_sample(sid) is None]
        if missing:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={
                    "type": "TaskNotFound",
                    "message": f"Samples not found: {', '.join(missing[:10])}",
                },
            )
        selected_ids = unique_ids
    else:
        samples = container.repo.list_samples(
            category=payload.category,
            task_language=payload.task_language,
        )
        selected_ids = [s.id for s in samples]

    if not selected_ids:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"type": "EmptyBatch", "message": "No samples matched the batch selection"},
        )

    batch_id = str(uuid.uuid4())
    total_tasks = len(selected_ids) * payload.repeat_count
    metadata = dict(payload.metadata)
    if payload.model_name:
        metadata.setdefault("model_name", payload.model_name)
    metadata["repeat_count"] = payload.repeat_count

    batch = EvalBatch(
        id=batch_id,
        name=payload.name,
        description=payload.description,
        trigger_source=payload.trigger_source,
        sample_ids=selected_ids,
        total_tasks=total_tasks,
        metadata=metadata,
    )
    container.repo.create_batch(batch)

    created_task_ids: list[str] = []
    for sample_id in selected_ids:
        for run_idx in range(1, payload.repeat_count + 1):
            task = EvalTask(
                id=str(uuid.uuid4()),
                dataset_sample_id=sample_id,
                batch_id=batch_id,
                run_index=run_idx,
                status=TaskStatus.QUEUED,
                skip_env_setup=payload.options.skip_env_setup,
                keep_container=payload.options.keep_container,
                model_name=payload.model_name,
            )
            container.repo.create_task(task)
            _dispatch_or_fail(container, task)
            created_task_ids.append(task.id)

    return CreateBatchResponse(
        batch_id=batch.id,
        name=batch.name,
        total_samples=len(selected_ids),
        total_tasks=total_tasks,
        sample_ids=selected_ids,
        task_ids=created_task_ids,
        poll_url=f"/api/v1/batches/{batch.id}",
        created_at=batch.created_at,
    )


def _build_batch_detail(container: Any, batch: EvalBatch) -> BatchDetailResponse:
    tasks = container.repo.list_tasks(batch_id=batch.id, limit=10000, order_desc=False)
    metrics_map = container.repo.get_metrics_map([t.id for t in tasks])
    samples_map = container.repo.get_samples_map([t.dataset_sample_id for t in tasks])

    counts = {s: 0 for s in TaskStatus}
    scores: list[float] = []
    verdict_counts: dict[str, int] = {}
    total_tokens = 0
    durations: list[int] = []
    task_items: list[BatchTaskItemSchema] = []

    for t in tasks:
        counts[t.status] += 1
        sample = samples_map.get(t.dataset_sample_id)
        cat, subcat = (sample.category, sample.subcategory) if sample else (None, None)
        m = metrics_map.get(t.id)
        if m is not None:
            if m.score is not None:
                scores.append(m.score)
            if m.verdict:
                verdict_counts[m.verdict] = verdict_counts.get(m.verdict, 0) + 1
            if m.total_tokens is not None:
                total_tokens += m.total_tokens
            if m.end_to_end_duration_ms is not None:
                durations.append(m.end_to_end_duration_ms)

        task_items.append(
            BatchTaskItemSchema(
                id=t.id,
                task_id=t.dataset_sample_id,
                run_index=t.run_index,
                status=t.status.value,
                category=cat,
                subcategory=subcat,
                current_step=t.current_step,
                failed_step=t.failed_step,
                verdict=m.verdict if m else None,
                score=m.score if m else None,
                timed_out=t.timed_out,
                created_at=t.created_at,
                completed_at=t.completed_at,
            )
        )

    total = max(batch.total_tasks, len(tasks))
    finished = counts[TaskStatus.SUCCESS] + counts[TaskStatus.FAILED] + counts[TaskStatus.CANCELLED]
    completion_rate = round((finished / total) * 100.0, 2) if total > 0 else 0.0

    summary = BatchSummaryStatsSchema(
        total_tasks=total,
        queued=counts[TaskStatus.QUEUED],
        running=counts[TaskStatus.RUNNING],
        success=counts[TaskStatus.SUCCESS],
        failed=counts[TaskStatus.FAILED],
        cancelled=counts[TaskStatus.CANCELLED],
        completion_rate=completion_rate,
        avg_score=round(sum(scores) / len(scores), 2) if scores else None,
        verdict_counts=verdict_counts,
        total_tokens=total_tokens,
        avg_duration_ms=int(sum(durations) / len(durations)) if durations else None,
    )

    return BatchDetailResponse(
        batch_id=batch.id,
        name=batch.name,
        description=batch.description,
        trigger_source=batch.trigger_source,
        sample_ids=batch.sample_ids,
        metadata=batch.metadata,
        summary=summary,
        tasks=task_items,
        created_at=batch.created_at,
    )


@router.get("/batches/{batch_id}", response_model=BatchDetailResponse, tags=["batches"])
def get_batch(batch_id: str, request: Request) -> BatchDetailResponse:
    container = request.app.state.container
    normalized_id = _validate_uuid(batch_id, error_type="InvalidBatchId")
    batch = container.repo.get_batch(normalized_id)
    if batch is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"type": "BatchNotFound", "message": f"Batch not found: {normalized_id}"},
        )
    return _build_batch_detail(container, batch)


@router.get("/batches", response_model=list[BatchDetailResponse], tags=["batches"])
def list_batches(
    request: Request,
    limit: int = Query(default=20, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> list[BatchDetailResponse]:
    container = request.app.state.container
    batches = container.repo.list_batches(limit=limit, offset=offset)
    return [_build_batch_detail(container, b) for b in batches]


# ---------------------------------------------------------------------------
# 3. 样本查询与健康检查
# ---------------------------------------------------------------------------


@router.get("/samples", tags=["samples"])
def list_samples(
    request: Request,
    category: str | None = Query(default=None),
    task_language: str | None = Query(default=None),
) -> list[dict[str, Any]]:
    container = request.app.state.container
    samples = container.repo.list_samples(category=category, task_language=task_language)
    return [
        {
            "id": s.id,
            "category": s.category,
            "subcategory": s.subcategory,
            "task_language": s.task_language,
            "build_framework": s.build_framework,
            "commit_hash": s.commit_hash,
        }
        for s in samples
    ]


@router.get("/health", response_model=HealthResponse, tags=["system"])
def health_check(request: Request) -> HealthResponse:
    """健康检查：永不 500；探测异常一律转为 false。"""
    container = request.app.state.container

    try:
        docker_ok = bool(container.runtime.is_available())
        # 分布式 Celery 模式下 API 容器遵循最小权限不挂载 docker.sock，
        # 此时若本机无 docker.sock，改为探测是否有活跃 Worker 在线执行评测。
        if not docker_ok and container.config.queue.backend.lower() == "celery":
            from ci_eval.service.celery_app import has_active_workers

            docker_ok = has_active_workers(timeout=1.5)
    except Exception:
        docker_ok = False

    try:
        redis_ok = bool(container.queue.is_available())
    except Exception:
        redis_ok = False

    try:
        db_ok = bool(container.repo.ping())
    except Exception:
        db_ok = False

    try:
        storage_ok = bool(container.artifacts.ping())
    except Exception:
        storage_ok = False

    readiness_obj: ReadinessSchema | None = None
    try:
        readiness = check_assets_readiness(container.config)
        readiness_obj = ReadinessSchema(
            runtime_mode=readiness.runtime_mode,
            image_ready=readiness.image_ready,
            skills_ready=readiness.skills_ready,
            missing_assets=readiness.missing_assets,
        )
    except Exception:
        readiness_obj = None

    overall = "healthy" if (docker_ok and redis_ok and db_ok and storage_ok) else "degraded"
    return HealthResponse(
        status=overall,
        docker=docker_ok,
        redis=redis_ok,
        database=db_ok,
        storage=storage_ok,
        readiness=readiness_obj,
    )
