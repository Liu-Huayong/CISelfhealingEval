"""流水线共享上下文、阶段返回结果、诊断记录器与状态回调协议。"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from ci_eval.config import AppConfig
from ci_eval.domain.models import DatasetSample, EvalTask, StepName, TaskMetrics
from ci_eval.logging_utils import TaskLogger
from ci_eval.runtime.container import ContainerRuntime


class PipelineObserver(Protocol):
    """流水线向外部（Worker）汇报进度的回调协议，彻底解耦流水线与数据库。"""

    def on_step_start(self, step: StepName, completed_steps: int) -> None: ...

    def on_step_complete(self, step: StepName, completed_steps: int) -> None: ...

    def on_heartbeat(self) -> None: ...

    def is_cancelled(self) -> bool: ...


class NullObserver:
    """默认空回调（用于离线单独调试流水线或单元测试）。"""

    def on_step_start(self, step: StepName, completed_steps: int) -> None:
        return None

    def on_step_complete(self, step: StepName, completed_steps: int) -> None:
        return None

    def on_heartbeat(self) -> None:
        return None

    def is_cancelled(self) -> bool:
        return False


@dataclass
class StepResult:
    ok: bool
    error_type: str | None = None
    error_message: str | None = None
    timed_out: bool = False
    details: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def success(cls, timed_out: bool = False, **details: Any) -> StepResult:
        return cls(ok=True, timed_out=timed_out, details=details)

    @classmethod
    def fail(
        cls,
        message: str,
        error_type: str = "StepFailedError",
        **details: Any,
    ) -> StepResult:
        return cls(ok=False, error_type=error_type, error_message=message, details=details)


class DiagnosticRecorder:
    """按阶段名记录耗时、状态与关键诊断字段，落盘为 diagnostic.json。"""

    def __init__(self, path: Path) -> None:
        self._path = path
        self.data: dict[str, dict[str, Any]] = {}
        if path.exists():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    self.data = loaded
            except Exception:
                self.data = {}

    def start_step(self, step: StepName) -> datetime:
        now = datetime.now(UTC)
        entry = self.data.setdefault(step.value, {})
        entry["started_at"] = now.isoformat()
        entry["status"] = "running"
        self.flush()
        return now

    def finish_step(
        self,
        step: StepName,
        started_at: datetime,
        result: StepResult,
    ) -> None:
        finished = datetime.now(UTC)
        duration_ms = int((finished - started_at).total_seconds() * 1000)
        entry = self.data.setdefault(step.value, {})
        entry["finished_at"] = finished.isoformat()
        entry["duration_ms"] = duration_ms
        entry["status"] = "success" if result.ok else "failed"
        if result.error_type:
            entry["error_type"] = result.error_type
        if result.error_message:
            entry["error_message"] = result.error_message
        if result.details:
            entry.update(result.details)
        self.flush()

    def set_field(self, step: StepName, key: str, value: Any) -> None:
        entry = self.data.setdefault(step.value, {})
        entry[key] = value
        self.flush()

    def get_field(self, step: StepName, key: str, default: Any = None) -> Any:
        return self.data.get(step.value, {}).get(key, default)

    def flush(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._path.write_text(
            json.dumps(self.data, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )


@dataclass
class PipelineContext:
    """单次任务评测的全部宿主机路径与运行态状态。"""

    config: AppConfig
    sample: DatasetSample
    task: EvalTask
    runtime: ContainerRuntime
    work_dir: Path
    diagnostic: DiagnosticRecorder = field(init=False)
    logger: TaskLogger = field(init=False)
    image_ref: str | None = None
    container_started: bool = False
    eval_container_name: str | None = None
    fail_commit: str | None = None
    repair_timed_out: bool = False
    reproduce_failed_before_fix: bool | None = None
    build_passed_after_fix: bool | None = None
    metrics: TaskMetrics | None = None
    metrics_yaml_path: Path | None = None

    def __post_init__(self) -> None:
        self.work_dir.mkdir(parents=True, exist_ok=True)
        self.diagnostic = DiagnosticRecorder(self.diagnostic_path)
        self.logger = TaskLogger(self.task.id, self.pipeline_log_path)

    @property
    def container_name(self) -> str:
        return self.task.container_name

    @property
    def project_dir(self) -> Path:
        return self.work_dir / "project"

    @property
    def golden_patch_path(self) -> Path:
        return self.work_dir / "golden.patch"

    @property
    def reproduce_sh_path(self) -> Path:
        return self.work_dir / "reproduce.sh"

    @property
    def fail_commit_path(self) -> Path:
        return self.work_dir / "fail_commit.txt"

    @property
    def task_json_path(self) -> Path:
        return self.work_dir / "task.json"

    @property
    def diagnostic_path(self) -> Path:
        return self.work_dir / "diagnostic.json"

    @property
    def pipeline_log_path(self) -> Path:
        return self.work_dir / "pipeline.log"

    @property
    def error_log_path(self) -> Path:
        return self.work_dir / "error.log"

    @property
    def debug_log_path(self) -> Path:
        return self.work_dir / "debug.log"

    @property
    def eval_debug_log_path(self) -> Path:
        return self.work_dir / "eval_debug.log"

    @property
    def ai_fix_patch_path(self) -> Path:
        return self.work_dir / "ai_fix.patch"

    @property
    def analysis_fix_md_path(self) -> Path:
        return self.work_dir / "analysis-fix.md"

    @property
    def eval_md_path(self) -> Path:
        return self.work_dir / "patch_consistency.md"

    @property
    def eval_json_path(self) -> Path:
        return self.work_dir / "patch_consistency.json"

    @property
    def result_dir(self) -> Path:
        return self.work_dir / "result"

    @property
    def analysis_report_dir(self) -> Path:
        return self.work_dir / "analysis_report"


@dataclass
class PipelineRunResult:
    ok: bool
    failed_step: StepName | None = None
    error_type: str | None = None
    error_message: str | None = None
    timed_out: bool = False
    metrics: TaskMetrics | None = None
    metrics_yaml_path: Path | None = None
    artifact_files: dict[str, Path | None] = field(default_factory=dict)
