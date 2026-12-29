"""异步任务队列抽象与实现。

支持两种后端：
1. LocalThreadQueue：单机线程池，零外部依赖，适合本机开发、Mock 演练与测试。
2. CeleryTaskQueue：生产级 Redis + Celery 分布式队列（支持 celery / cleanup 双队列）。
"""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor

from ci_eval.config import AppConfig

logger = logging.getLogger(__name__)


class TaskQueue(ABC):
    @abstractmethod
    def enqueue_evaluation(self, task_id: str) -> None: ...

    @abstractmethod
    def is_available(self) -> bool: ...

    def shutdown(self) -> None:
        return None


class LocalThreadQueue(TaskQueue):
    """基于 ThreadPoolExecutor 的本机异步队列。"""

    def __init__(
        self,
        handler: Callable[[str], None] | None = None,
        concurrency: int = 2,
        auto_execute: bool = True,
    ) -> None:
        self._handler = handler
        self._auto_execute = auto_execute
        self._executor = ThreadPoolExecutor(
            max_workers=max(1, concurrency), thread_name_prefix="eval"
        )
        self.enqueued_task_ids: list[str] = []
        self._futures: set[Future[None]] = set()

    def set_handler(self, handler: Callable[[str], None]) -> None:
        self._handler = handler

    def enqueue_evaluation(self, task_id: str) -> None:
        self.enqueued_task_ids.append(task_id)
        if not self._auto_execute or self._handler is None:
            return
        fut = self._executor.submit(self._run_safely, task_id)
        self._futures.add(fut)
        fut.add_done_callback(self._futures.discard)

    def _run_safely(self, task_id: str) -> None:
        assert self._handler is not None
        try:
            self._handler(task_id)
        except Exception:
            logger.exception("Unhandled error in local worker for task_id=%s", task_id)

    def wait_all(self, timeout: float | None = None) -> None:
        for fut in list(self._futures):
            fut.result(timeout=timeout)
        self._futures.clear()

    def is_available(self) -> bool:
        return True

    def shutdown(self) -> None:
        self._executor.shutdown(wait=False)


class CeleryTaskQueue(TaskQueue):
    """生产级 Celery 队列适配器（懒导入 celery / redis）。"""

    def __init__(self, config: AppConfig) -> None:
        self._config = config

    def enqueue_evaluation(self, task_id: str) -> None:
        from ci_eval.service.celery_app import run_evaluation_task

        run_evaluation_task.apply_async(
            args=[task_id],
            queue=self._config.queue.eval_queue,
        )

    def is_available(self) -> bool:
        try:
            import redis

            client = redis.Redis.from_url(self._config.redis.url, socket_connect_timeout=2)
            return bool(client.ping())
        except Exception:
            return False


def create_task_queue(
    config: AppConfig,
    local_handler: Callable[[str], None] | None = None,
) -> TaskQueue:
    backend = config.queue.backend.lower()
    if backend == "local":
        return LocalThreadQueue(handler=local_handler, concurrency=config.queue.concurrency)
    if backend == "celery":
        return CeleryTaskQueue(config)
    raise ValueError(f"Unsupported queue backend: {config.queue.backend}")
