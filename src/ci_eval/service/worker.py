"""Worker 执行器与定时过期任务回收器。

职责边界：
- 本模块负责桥接 PipelineRunner（纯流水线）与 Repository（数据库）、ArtifactStorage（存储）。
- 彻底修复原规格“1 小时超时 vs 110 分钟预算”冲突：
  使用 `heartbeat_at` 租约失活检测（默认 5 分钟无心跳判定 Worker 崩溃）+ 硬上限兜底。
"""

from __future__ import annotations

import logging
from datetime import timedelta
from pathlib import Path

from ci_eval.config import AppConfig
from ci_eval.domain.models import StepName, TaskStatus, utc_now
from ci_eval.pipeline.context import PipelineObserver
from ci_eval.pipeline.runner import PipelineRunner
from ci_eval.runtime.container import ContainerRuntime
from ci_eval.storage.artifacts import ArtifactStorage
from ci_eval.storage.repository import EvaluationRepository

logger = logging.getLogger(__name__)


class _RepositoryObserver(PipelineObserver):
    """将流水线回调事件安全同步到数据库。"""

    def __init__(self, repo: EvaluationRepository, task_id: str) -> None:
        self._repo = repo
        self._task_id = task_id

    def on_step_start(self, step: StepName, completed_steps: int) -> None:
        self._repo.update_progress(self._task_id, step.value, completed_steps)

    def on_step_complete(self, step: StepName, completed_steps: int) -> None:
        self._repo.update_progress(self._task_id, step.value, completed_steps)

    def on_heartbeat(self) -> None:
        self._repo.touch_heartbeat(self._task_id)

    def is_cancelled(self) -> bool:
        task = self._repo.get_task(self._task_id)
        return task is not None and task.status == TaskStatus.CANCELLED


class EvaluationWorker:
    """负责单任务执行与过期任务回收。"""

    def __init__(
        self,
        config: AppConfig,
        repo: EvaluationRepository,
        artifacts: ArtifactStorage,
        runtime: ContainerRuntime,
    ) -> None:
        self._config = config
        self._repo = repo
        self._artifacts = artifacts
        self._runtime = runtime
        self._runner = PipelineRunner(config=config, runtime=runtime)

    def execute_task(self, task_id: str) -> None:
        task = self._repo.get_task(task_id)
        if task is None:
            logger.error("Task not found in repository: task_id=%s", task_id)
            return

        if task.status.is_terminal:
            logger.info("Skipping terminal task_id=%s (status=%s)", task_id, task.status.value)
            return

        sample = self._repo.get_sample(task.dataset_sample_id)
        if sample is None:
            self._repo.mark_failed(
                task_id=task_id,
                failed_step=StepName.STEP_0.value,
                error_type="TaskNotFound",
                error_message=f"Dataset sample not found: {task.dataset_sample_id}",
            )
            return

        # 原子状态转换：queued -> running（避免并发重复执行）
        if not self._repo.mark_running(task_id, current_step=StepName.STEP_0.value):
            logger.info("Task %s could not transition to running; skipping", task_id)
            return

        observer = _RepositoryObserver(self._repo, task_id)
        result = self._runner.run(sample=sample, task=task, observer=observer)

        # 若执行期间被人工取消，保持 cancelled 终态
        latest = self._repo.get_task(task_id)
        if latest is not None and latest.status == TaskStatus.CANCELLED:
            logger.info("Task %s was cancelled during execution", task_id)
            return

        if result.ok:
            uploaded = self._artifacts.upload_task_artifacts(
                task_id=task_id,
                file_map=result.artifact_files,
                failed=False,
            )
            if result.metrics is not None:
                self._repo.save_metrics(result.metrics)
            self._repo.mark_success(
                task_id=task_id,
                artifacts=uploaded,
                timed_out=result.timed_out,
            )
            logger.info(
                "Task %s succeeded (verdict=%s, score=%s)",
                task_id,
                result.metrics.verdict if result.metrics else None,
                result.metrics.score if result.metrics else None,
            )
            return

        uploaded_failed = self._artifacts.upload_task_artifacts(
            task_id=task_id,
            file_map=result.artifact_files,
            failed=True,
        )
        self._repo.mark_failed(
            task_id=task_id,
            failed_step=result.failed_step.value if result.failed_step else None,
            error_type=result.error_type or "StepFailedError",
            error_message=result.error_message or "Evaluation pipeline failed",
            artifacts=uploaded_failed or None,
            timed_out=result.timed_out,
        )
        logger.warning(
            "Task %s failed at %s (%s: %s)",
            task_id,
            result.failed_step.value if result.failed_step else "unknown",
            result.error_type,
            result.error_message,
        )

    def reclaim_stale_tasks(self) -> dict[str, int]:
        """定时清理失活的 running 任务与孤儿 queued 任务。

        判定规则：
        1. `running` 任务超过 `heartbeat_stale_seconds` 未上报心跳 -> Worker 崩溃失活；
           或 `started_at` 超过 `task_hard_time_limit_seconds` -> 超过硬超时上限。
        2. 清理前尝试从对应容器抢救诊断日志，随后强制删除容器并标记 `WorkerTimeout`。
        """
        now = utc_now()
        heartbeat_cutoff = now - timedelta(seconds=self._config.timeouts.heartbeat_stale_seconds)
        hard_cutoff = now - timedelta(seconds=self._config.timeouts.task_hard_time_limit_seconds)
        queued_cutoff = now - timedelta(seconds=self._config.timeouts.queued_stale_seconds)

        stale_running = self._repo.find_stale_running_tasks(
            heartbeat_cutoff, hard_started_before=hard_cutoff
        )
        reclaimed_running = 0

        for task in stale_running:
            sample = self._repo.get_sample(task.dataset_sample_id)
            rescued_files: dict[str, Path | None] = {}
            if sample is not None:
                work_dir = self._config.evaluations_dir_path / sample.safe_id / task.id
                for container_src, local_name in (
                    ("/workspace/error.log", "error.log"),
                    ("/workspace/fix_output/debug.log", "debug.log"),
                    ("/workspace/fix_output/ai_fix.patch", "ai_fix.patch"),
                ):
                    dst = work_dir / local_name
                    if not dst.exists() or dst.stat().st_size == 0:
                        self._runtime.copy_from(task.container_name, container_src, dst)
                rescued_files = {
                    "debug_log": work_dir / "debug.log",
                    "error_log": work_dir / "error.log",
                    "diagnostic": work_dir / "diagnostic.json",
                    "ai_fix_patch": work_dir / "ai_fix.patch",
                }

            if not task.keep_container:
                self._runtime.remove_container(task.container_name)
            self._runtime.remove_container(f"{task.container_name}-eval")

            uploaded = self._artifacts.upload_task_artifacts(
                task_id=task.id,
                file_map=rescued_files,
                failed=True,
            )
            reason = (
                "Exceeded hard time limit"
                if (task.started_at and task.started_at < hard_cutoff)
                else f"Worker heartbeat stale > {self._config.timeouts.heartbeat_stale_seconds}s"
            )
            if self._repo.mark_failed(
                task_id=task.id,
                failed_step=task.current_step,
                error_type="WorkerTimeout",
                error_message=reason,
                artifacts=uploaded or None,
                timed_out=True,
            ):
                reclaimed_running += 1

        stale_queued = self._repo.find_stale_queued_tasks(queued_cutoff)
        reclaimed_queued = 0
        for task in stale_queued:
            if self._repo.mark_failed(
                task_id=task.id,
                failed_step=None,
                error_type="QueueOrphanTimeout",
                error_message="Task remained queued past stale threshold without worker pickup",
            ):
                reclaimed_queued += 1

        # 顺带清理残留容器（例如分布式模式下 API 取消了任务但无法直接访问 Worker 的 docker.sock）
        cleaned_orphan_containers = 0
        if self._runtime.is_available():
            for cname in self._runtime.list_eval_containers(prefix="ci-eval-"):
                raw_id = cname.removeprefix("ci-eval-").removesuffix("-eval")
                orphan_task = self._repo.get_task(raw_id)
                is_eval_sidecar = cname.endswith("-eval")
                if orphan_task is None or (
                    orphan_task.status != TaskStatus.RUNNING
                    and (is_eval_sidecar or not orphan_task.keep_container)
                ):
                    self._runtime.remove_container(cname)
                    cleaned_orphan_containers += 1

        return {
            "reclaimed_running": reclaimed_running,
            "reclaimed_queued": reclaimed_queued,
            "cleaned_orphan_containers": cleaned_orphan_containers,
        }
