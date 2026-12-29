"""生产级 Celery Worker & Beat 入口（可选依赖，仅 queue.backend=celery 时导入）。

启动命令示例：
- Worker（必须同时消费 celery 与 cleanup 两个队列）：
  `celery -A ci_eval.service.celery_app:celery_app worker -Q celery,cleanup -c 2 -l info`
- Beat（单实例，每 10 分钟回收失活任务）：
  `celery -A ci_eval.service.celery_app:celery_app beat -l info`
"""

from __future__ import annotations

import logging
import threading

from celery import Celery
from celery.exceptions import SoftTimeLimitExceeded

from ci_eval.config import load_config
from ci_eval.logging_utils import configure_logging
from ci_eval.service.app import ServiceContainer

logger = logging.getLogger(__name__)
_cfg = load_config()

celery_app = Celery("ci_eval", broker=_cfg.redis.url)
celery_app.conf.update(
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    timezone="UTC",
    enable_utc=True,
    worker_prefetch_multiplier=1,
    worker_max_tasks_per_child=20,
    task_acks_late=False,
    task_reject_on_worker_lost=False,
    broker_transport_options={
        "visibility_timeout": _cfg.queue.visibility_timeout_seconds,
    },
    task_soft_time_limit=_cfg.timeouts.task_soft_time_limit_seconds,
    task_time_limit=_cfg.timeouts.task_hard_time_limit_seconds,
    task_routes={
        "ci_eval.run_evaluation": {"queue": _cfg.queue.eval_queue},
        "ci_eval.cleanup_stale_tasks": {"queue": _cfg.queue.cleanup_queue},
    },
    beat_schedule={
        "reclaim-stale-evaluation-tasks": {
            "task": "ci_eval.cleanup_stale_tasks",
            "schedule": 600.0,
            "options": {"queue": _cfg.queue.cleanup_queue},
        }
    },
)

_CONTAINER_LOCK = threading.Lock()
_CACHED_CONTAINER: ServiceContainer | None = None


def _get_container() -> ServiceContainer:
    """进程级单例懒加载，避免每条任务重复解析配置和执行 DDL。"""
    global _CACHED_CONTAINER
    if _CACHED_CONTAINER is not None:
        return _CACHED_CONTAINER
    with _CONTAINER_LOCK:
        if _CACHED_CONTAINER is None:
            configure_logging()
            cfg = load_config()
            container = ServiceContainer.from_config(cfg)
            container.repo.init_schema()
            _CACHED_CONTAINER = container
        return _CACHED_CONTAINER


def has_active_workers(timeout: float = 1.5) -> bool:
    """供分布式 API /health 探测是否有活跃 Celery Worker 在线（无需给 API 挂载 docker.sock）。"""
    try:
        replies = celery_app.control.ping(timeout=timeout)
        return bool(replies)
    except Exception:
        return False


@celery_app.task(name="ci_eval.run_evaluation", autoretry_for=(), max_retries=0)
def run_evaluation_task(task_id: str) -> None:
    container = _get_container()
    try:
        container.worker.execute_task(task_id)
    except SoftTimeLimitExceeded:
        logger.error("Celery soft time limit exceeded for task_id=%s", task_id)
        task = container.repo.get_task(task_id)
        if task is not None and not task.keep_container:
            container.runtime.remove_container(task.container_name)
            container.runtime.remove_container(f"{task.container_name}-eval")
        container.repo.mark_failed(
            task_id=task_id,
            failed_step=task.current_step if task else None,
            error_type="WorkerTimeout",
            error_message="Exceeded Celery task_soft_time_limit",
            timed_out=True,
        )


@celery_app.task(name="ci_eval.cleanup_stale_tasks", autoretry_for=(), max_retries=0)
def cleanup_stale_tasks() -> dict[str, int]:
    container = _get_container()
    return container.worker.reclaim_stale_tasks()
