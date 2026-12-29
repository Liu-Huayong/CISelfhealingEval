"""FastAPI 应用装配与生命周期管理。"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from ci_eval.config import AppConfig, load_config
from ci_eval.logging_utils import configure_logging
from ci_eval.runtime.container import ContainerRuntime, create_container_runtime
from ci_eval.runtime.queue import LocalThreadQueue, TaskQueue, create_task_queue
from ci_eval.service.routes import router
from ci_eval.service.worker import EvaluationWorker
from ci_eval.storage.artifacts import ArtifactStorage
from ci_eval.storage.repository import EvaluationRepository, create_repository

logger = logging.getLogger(__name__)


@dataclass
class ServiceContainer:
    """集中持有全部服务依赖，便于测试替换与人工梳理依赖关系。"""

    config: AppConfig
    repo: EvaluationRepository
    artifacts: ArtifactStorage
    runtime: ContainerRuntime
    worker: EvaluationWorker
    queue: TaskQueue

    @classmethod
    def from_config(
        cls,
        config: AppConfig,
        *,
        repo: EvaluationRepository | None = None,
        artifacts: ArtifactStorage | None = None,
        runtime: ContainerRuntime | None = None,
        queue: TaskQueue | None = None,
        auto_execute_local: bool = True,
    ) -> ServiceContainer:
        resolved_repo = repo or create_repository(config)
        resolved_artifacts = artifacts or ArtifactStorage(config)
        resolved_runtime = runtime or create_container_runtime(config)
        worker = EvaluationWorker(
            config=config,
            repo=resolved_repo,
            artifacts=resolved_artifacts,
            runtime=resolved_runtime,
        )
        if queue is not None:
            resolved_queue = queue
        elif config.queue.backend.lower() == "local":
            resolved_queue = LocalThreadQueue(
                handler=worker.execute_task,
                concurrency=config.queue.concurrency,
                auto_execute=auto_execute_local,
            )
        else:
            resolved_queue = create_task_queue(config, local_handler=worker.execute_task)

        return cls(
            config=config,
            repo=resolved_repo,
            artifacts=resolved_artifacts,
            runtime=resolved_runtime,
            worker=worker,
            queue=resolved_queue,
        )


def create_app(
    config: AppConfig | None = None,
    container: ServiceContainer | None = None,
    *,
    import_samples: bool = True,
) -> FastAPI:
    """FastAPI 工厂函数（支持 `uvicorn ci_eval.service.app:create_app --factory`）。"""
    resolved_config = config or load_config()
    svc = container or ServiceContainer.from_config(resolved_config)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        configure_logging()
        svc.repo.init_schema()
        if import_samples:
            imported = svc.repo.import_samples_from_jsonl(svc.config.tasks_jsonl_path)
            logger.info(
                "Initialized schema and imported %d dataset samples (%s)",
                imported,
                svc.config.redacted_summary(),
            )
        yield
        svc.queue.shutdown()

    app = FastAPI(
        title="CI Self-Healing Evaluation API",
        version="0.4.0",
        description="Offline evaluation framework for AI CI self-healing agents (v4.0)",
        lifespan=lifespan,
    )
    app.state.container = svc
    app.include_router(router)

    # 挂载内置 Web 评测与排障工作台（零前端构建依赖，访问 / 即可打开）
    web_dir = Path(__file__).resolve().parents[1] / "web"
    if web_dir.exists():
        app.mount("/static", StaticFiles(directory=str(web_dir)), name="static")

        @app.get("/", include_in_schema=False)
        def serve_dashboard() -> FileResponse:
            return FileResponse(web_dir / "index.html")

    return app
