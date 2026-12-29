"""核心领域模型（零外部框架依赖，读懂本文件即可理解系统全部数据结构）。"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any


def utc_now() -> datetime:
    return datetime.now(UTC)


class TaskStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCESS = "success"
    FAILED = "failed"
    CANCELLED = "cancelled"

    @property
    def is_terminal(self) -> bool:
        return self in {TaskStatus.SUCCESS, TaskStatus.FAILED, TaskStatus.CANCELLED}


class StepName(StrEnum):
    STEP_0 = "step_0_reproduce_material"
    STEP_1 = "step_1_env_setup"
    STEP_2 = "step_2_reproduce_heal"
    STEP_3 = "step_3_patch_eval"
    STEP_4 = "step_4_collect_organize"


ORDERED_STEPS: tuple[StepName, ...] = (
    StepName.STEP_0,
    StepName.STEP_1,
    StepName.STEP_2,
    StepName.STEP_3,
    StepName.STEP_4,
)

STEP_LABELS: dict[StepName, str] = {
    StepName.STEP_0: "获取复现材料",
    StepName.STEP_1: "环境准备",
    StepName.STEP_2: "复现失败 + AI修复",
    StepName.STEP_3: "补丁一致性评估",
    StepName.STEP_4: "指标采集 + 整理",
}


def sanitize_sample_id(sample_id: str) -> str:
    """将可能含 `/` 等特殊字符的评测项 ID 安全化为路径片段，防止目录穿越。"""
    safe = re.sub(r"[^A-Za-z0-9_-]+", "_", sample_id).strip("_")
    return f"task_{safe or 'unknown'}"


def parse_acceptance_result(text: str | None) -> tuple[str | None, float | None]:
    """从判定原文（如 `PARTIALLY_CONSISTENT (76.47/100)`）解析 verdict 与 score。"""
    if not text:
        return None, None
    verdict_match = re.search(r"\b(CONSISTENT|PARTIALLY_CONSISTENT|INCONSISTENT)\b", text.upper())
    score_match = re.search(r"(\d+(?:\.\d+)?)\s*/\s*100", text)
    verdict = verdict_match.group(1) if verdict_match else None
    score = float(score_match.group(1)) if score_match else None
    return verdict, score


def build_progress(
    status: TaskStatus,
    current_step: str | None,
    completed_steps: int,
) -> dict[str, Any] | None:
    """按规格 §3.2 推导 5 步进度对象（仅 running / success 返回）。"""
    if status not in {TaskStatus.RUNNING, TaskStatus.SUCCESS}:
        return None

    completed = 5 if status == TaskStatus.SUCCESS else max(0, min(5, completed_steps))
    steps_payload: list[dict[str, str]] = []
    active_label = "完成" if status == TaskStatus.SUCCESS else ""

    for idx, step in enumerate(ORDERED_STEPS):
        label = STEP_LABELS[step]
        if idx < completed:
            step_status = "done"
        elif status == TaskStatus.RUNNING and (
            current_step == step.value or (current_step is None and idx == completed)
        ):
            step_status = "running"
            active_label = label
        else:
            step_status = "pending"
        steps_payload.append({"name": step.value, "label": label, "status": step_status})

    if status == TaskStatus.RUNNING and not active_label:
        # 兜底：保证 running 状态下恰有 1 步处于 running
        target_idx = min(completed, len(ORDERED_STEPS) - 1)
        steps_payload[target_idx]["status"] = "running"
        active_label = steps_payload[target_idx]["label"]

    return {
        "completed": completed,
        "total": len(ORDERED_STEPS),
        "step_name": active_label,
        "steps": steps_payload,
    }


@dataclass
class DatasetSample:
    """静态评测项定义（对应 dataset_sample 表，来源于 tasks.jsonl）。"""

    id: str
    category: str
    subcategory: str
    task_language: str
    repo_url: str
    commit_hash: str
    commit_created_time: datetime
    reproduce_build: dict[str, Any]
    build_framework: str | None = None
    repo_count: int = 1
    error_build_url: str | None = None
    mr_url: str | None = None
    updated_at: datetime = field(default_factory=utc_now)

    @property
    def safe_id(self) -> str:
        return sanitize_sample_id(self.id)

    def to_task_json(self) -> dict[str, Any]:
        """导出为 Step 0 使用的 task.json（注意：不暴露无必要凭据）。"""
        return {
            "task_id": self.id,
            "category": self.category,
            "subcategory": self.subcategory,
            "task_language": self.task_language,
            "build_framework": self.build_framework,
            "repo_count": self.repo_count,
            "repo_url": self.repo_url,
            "commit_hash": self.commit_hash,
            "commit_created_time": self.commit_created_time.isoformat(),
            "error_build_url": self.error_build_url,
            "mr_url": self.mr_url,
            "reproduce_build": self.reproduce_build,
        }


@dataclass
class EvalBatch:
    """评测批次（对应 eval_batch 表）。

    明确回答“一次批次触发包含哪些样本、使用什么模型/技能版本、整体进度如何”。
    """

    id: str
    name: str
    sample_ids: list[str]
    total_tasks: int
    trigger_source: str = "api"
    description: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    created_at: datetime = field(default_factory=utc_now)


@dataclass
class EvalTask:
    """单次评测任务实例（对应 task 表）。"""

    id: str
    dataset_sample_id: str
    status: TaskStatus = TaskStatus.QUEUED
    batch_id: str | None = None
    run_index: int = 1
    current_step: str | None = None
    completed_steps: int = 0
    failed_step: str | None = None
    error_type: str | None = None
    error_message: str | None = None
    skip_env_setup: bool = False
    keep_container: bool = False
    timed_out: bool = False
    model_name: str | None = None
    artifacts: dict[str, Any] | None = None
    created_at: datetime = field(default_factory=utc_now)
    started_at: datetime | None = None
    heartbeat_at: datetime | None = None
    completed_at: datetime | None = None

    @property
    def container_name(self) -> str:
        return f"ci-eval-{self.id}"


@dataclass
class TaskMetrics:
    """17 项核心评测指标 + 2 项确定性门禁扩展字段（对应 metrics 表）。"""

    task_id: str
    # 修复结果（7 项）
    verdict: str | None = None
    score: float | None = None
    acceptance_result: str | None = None
    acceptance_item_results: list[dict[str, Any]] | None = None
    patch_added_lines: int | None = None
    patch_deleted_lines: int | None = None
    patch_changed_lines: int | None = None
    # Token（6 项）
    total_tokens: int | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    cache_read_tokens: int | None = None
    cache_write_tokens: int | None = None
    avg_input_tokens_per_round: int | None = None
    # 执行过程（4 项）
    interaction_round_count: int | None = None
    tool_call_count: int | None = None
    validation_count: int | None = None
    end_to_end_duration_ms: int | None = None
    # 扩展确定性门禁（向后兼容可空）
    reproduce_failed_before_fix: bool | None = None
    build_passed_after_fix: bool | None = None

    def to_api_dict(self) -> dict[str, Any]:
        """转换为 HTTP GET /api/v1/evaluations/{id} 的标准嵌套结构（§3.2）。"""
        return {
            "repair_result": {
                "verdict": self.verdict,
                "score": self.score,
                "acceptance_result": self.acceptance_result,
                "acceptance_item_results": self.acceptance_item_results,
                "patch_added_lines": self.patch_added_lines,
                "patch_deleted_lines": self.patch_deleted_lines,
                "patch_changed_lines": self.patch_changed_lines,
            },
            "token_usage": {
                "total_tokens": self.total_tokens,
                "input_tokens": self.input_tokens,
                "output_tokens": self.output_tokens,
                "cache_read_tokens": self.cache_read_tokens,
                "cache_write_tokens": self.cache_write_tokens,
                "avg_input_tokens_per_round": self.avg_input_tokens_per_round,
            },
            "execution_process": {
                "interaction_round_count": self.interaction_round_count,
                "tool_call_count": self.tool_call_count,
                "validation_count": self.validation_count,
                "end_to_end_duration_ms": self.end_to_end_duration_ms,
            },
        }

    def to_yaml_dict(self) -> dict[str, Any]:
        """转换为落盘 metrics_*.yaml 的标准嵌套结构（§2.4）。"""
        return {
            "repair_result": {
                "verdict": self.verdict,
                "score": self.score,
                "acceptance_result": self.acceptance_result,
                "acceptance_item_results": self.acceptance_item_results,
                "patch_added_lines": self.patch_added_lines,
                "patch_deleted_lines": self.patch_deleted_lines,
                "patch_changed_lines": self.patch_changed_lines,
                "reproduce_failed_before_fix": self.reproduce_failed_before_fix,
                "build_passed_after_fix": self.build_passed_after_fix,
            },
            "token_usage": {
                "total_tokens": self.total_tokens,
                "input_tokens": self.input_tokens,
                "output_tokens": self.output_tokens,
                "cache_tokens": {
                    "read_tokens": self.cache_read_tokens,
                    "write_tokens": self.cache_write_tokens,
                },
                "avg_input_tokens_per_round": self.avg_input_tokens_per_round,
            },
            "execution_process": {
                "interaction_round_count": self.interaction_round_count,
                "tool_call_count": self.tool_call_count,
                "validation_count": self.validation_count,
                "end_to_end_duration_ms": self.end_to_end_duration_ms,
            },
        }
