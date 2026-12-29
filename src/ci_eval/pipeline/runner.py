"""5 阶段评测流水线编排器。

职责：
- 严格按 Step 0 -> Step 4 顺序执行，任一步失败或被取消立即终止。
- 后台线程周期发送心跳（heartbeat），彻底避免长任务被 Beat 误判失活。
- 结束时无论成功/失败/异常，先抢救容器内诊断产物，再统一删除容器（keep_container=True 除外）。
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from pathlib import Path

from ci_eval.config import AppConfig
from ci_eval.domain.models import DatasetSample, EvalTask, StepName
from ci_eval.pipeline.context import (
    NullObserver,
    PipelineContext,
    PipelineObserver,
    PipelineRunResult,
    StepResult,
)
from ci_eval.pipeline.step0_material import run_step0_material
from ci_eval.pipeline.step1_env_setup import run_step1_env_setup
from ci_eval.pipeline.step2_reproduce_heal import run_step2_reproduce_heal
from ci_eval.pipeline.step3_patch_eval import run_step3_patch_eval
from ci_eval.pipeline.step4_collect_metrics import run_step4_collect_metrics
from ci_eval.runtime.container import ContainerRuntime

logger = logging.getLogger(__name__)

StepFn = Callable[[PipelineContext], StepResult]

PIPELINE_STAGES: tuple[tuple[StepName, StepFn], ...] = (
    (StepName.STEP_0, run_step0_material),
    (StepName.STEP_1, run_step1_env_setup),
    (StepName.STEP_2, run_step2_reproduce_heal),
    (StepName.STEP_3, run_step3_patch_eval),
    (StepName.STEP_4, run_step4_collect_metrics),
)


class _HeartbeatThread:
    """在长耗时阶段运行期间定期回调 observer.on_heartbeat()，维持租约活性。"""

    def __init__(self, observer: PipelineObserver, interval_seconds: int) -> None:
        self._observer = observer
        self._interval = max(1, interval_seconds)
        self._stop_event = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True, name="eval-heartbeat")

    def _loop(self) -> None:
        while not self._stop_event.wait(self._interval):
            try:
                self._observer.on_heartbeat()
            except Exception:
                logger.debug("Heartbeat callback failed", exc_info=True)

    def __enter__(self) -> _HeartbeatThread:
        self._thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        self._stop_event.set()
        self._thread.join(timeout=2)


def _rescue_container_artifacts(ctx: PipelineContext) -> None:
    """删除容器前抢救尚未拷回宿主机的诊断文件（仅当宿主机文件不存在或为空）。"""
    if not ctx.container_started:
        return
    rescue_pairs = (
        ("/workspace/error.log", ctx.error_log_path),
        ("/workspace/fix_output/debug.log", ctx.debug_log_path),
        ("/workspace/fix_output/ai_fix.patch", ctx.ai_fix_patch_path),
        ("/workspace/eval_output/eval_debug.log", ctx.eval_debug_log_path),
    )
    for container_src, host_dst in rescue_pairs:
        if host_dst.exists() and host_dst.stat().st_size > 0:
            continue
        try:
            ctx.runtime.copy_from(ctx.container_name, container_src, host_dst)
        except Exception:
            logger.debug("Could not rescue %s from %s", container_src, ctx.container_name)


def _cleanup_containers(ctx: PipelineContext) -> None:
    """清理评测容器：评估专用容器总是删除；主容器除非 keep_container=True 否则必删。"""
    if ctx.eval_container_name:
        try:
            ctx.runtime.remove_container(ctx.eval_container_name)
        except Exception:
            logger.warning("Failed to remove eval container %s", ctx.eval_container_name)

    if ctx.container_started and not ctx.task.keep_container:
        try:
            ctx.runtime.remove_container(ctx.container_name)
        except Exception:
            logger.warning("Failed to remove container %s", ctx.container_name)


def _collect_success_artifacts(ctx: PipelineContext) -> dict[str, Path | None]:
    report_dir = ctx.analysis_report_dir
    return {
        "metrics_file": ctx.metrics_yaml_path,
        "ai_fix_patch": report_dir / "ai_fix.patch"
        if (report_dir / "ai_fix.patch").exists()
        else ctx.ai_fix_patch_path,
        "golden_patch": ctx.golden_patch_path
        if ctx.golden_patch_path.exists()
        else report_dir / "golden.patch",
        "consistency_report": report_dir / "patch_consistency.md"
        if (report_dir / "patch_consistency.md").exists()
        else ctx.eval_md_path,
        "pipeline_log": ctx.pipeline_log_path if ctx.pipeline_log_path.exists() else None,
        "diagnostic": ctx.diagnostic_path if ctx.diagnostic_path.exists() else None,
    }


def _collect_failed_artifacts(ctx: PipelineContext) -> dict[str, Path | None]:
    return {
        "pipeline_log": ctx.pipeline_log_path if ctx.pipeline_log_path.exists() else None,
        "debug_log": ctx.debug_log_path if ctx.debug_log_path.exists() else None,
        "error_log": ctx.error_log_path if ctx.error_log_path.exists() else None,
        "diagnostic": ctx.diagnostic_path if ctx.diagnostic_path.exists() else None,
        "ai_fix_patch": ctx.ai_fix_patch_path if ctx.ai_fix_patch_path.exists() else None,
    }


class PipelineRunner:
    """评测流水线执行入口。"""

    def __init__(self, config: AppConfig, runtime: ContainerRuntime) -> None:
        self._config = config
        self._runtime = runtime

    def run(
        self,
        sample: DatasetSample,
        task: EvalTask,
        observer: PipelineObserver | None = None,
    ) -> PipelineRunResult:
        obs = observer or NullObserver()
        work_dir = self._config.evaluations_dir_path / sample.safe_id / task.id
        ctx = PipelineContext(
            config=self._config,
            sample=sample,
            task=task,
            runtime=self._runtime,
            work_dir=work_dir,
        )

        failed_step: StepName | None = None
        error_type: str | None = None
        error_message: str | None = None

        try:
            ctx.logger.info(
                f"Pipeline started for sample={sample.id} mode={self._config.runtime.mode}"
            )
            with _HeartbeatThread(obs, self._config.timeouts.heartbeat_interval_seconds):
                for completed_count, (step_name, step_fn) in enumerate(PIPELINE_STAGES):
                    if obs.is_cancelled():
                        failed_step = step_name
                        error_type = "TaskCancelled"
                        error_message = f"Task cancelled before {step_name.value}"
                        ctx.logger.warning(error_message, step=step_name.value)
                        break

                    obs.on_step_start(step_name, completed_count)
                    started_at = ctx.diagnostic.start_step(step_name)
                    ctx.logger.info("Step started", step=step_name.value)
                    try:
                        res = step_fn(ctx)
                    except Exception as exc:
                        res = StepResult.fail(
                            f"Unhandled exception in {step_name.value}: {exc}",
                            error_type=type(exc).__name__,
                        )

                    ctx.diagnostic.finish_step(step_name, started_at, res)

                    if not res.ok:
                        failed_step = step_name
                        error_type = res.error_type or "StepFailedError"
                        error_message = res.error_message or f"{step_name.value} failed"
                        ctx.logger.error(
                            f"Step failed ({error_type}): {error_message}",
                            step=step_name.value,
                        )
                        break

                    ctx.logger.info(
                        f"Step completed (details={res.details})",
                        step=step_name.value,
                    )
                    obs.on_step_complete(step_name, completed_count + 1)

            if failed_step is not None:
                ctx.logger.warning("Rescuing remaining container artifacts before cleanup")
                _rescue_container_artifacts(ctx)
                return PipelineRunResult(
                    ok=False,
                    failed_step=failed_step,
                    error_type=error_type,
                    error_message=error_message,
                    timed_out=ctx.repair_timed_out,
                    artifact_files=_collect_failed_artifacts(ctx),
                )

            ctx.logger.info("Pipeline finished successfully")
            return PipelineRunResult(
                ok=True,
                timed_out=ctx.repair_timed_out,
                metrics=ctx.metrics,
                metrics_yaml_path=ctx.metrics_yaml_path,
                artifact_files=_collect_success_artifacts(ctx),
            )
        finally:
            ctx.logger.info(f"Cleaning up containers (keep_container={ctx.task.keep_container})")
            _cleanup_containers(ctx)
