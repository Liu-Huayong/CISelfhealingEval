"""Pytest 公共 fixtures（全部测试零外部服务依赖）。"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from ci_eval.config import AppConfig
from ci_eval.runtime.container import MockContainerRuntime
from ci_eval.runtime.queue import LocalThreadQueue
from ci_eval.service.app import ServiceContainer, create_app
from ci_eval.storage.artifacts import ArtifactStorage
from ci_eval.storage.repository import SQLiteRepository

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def project_dir(tmp_path: Path) -> Path:
    """构造隔离的临时工程目录（复制 tasks.jsonl 与占位 skills）。"""
    shutil.copy2(REPO_ROOT / "tasks.jsonl", tmp_path / "tasks.jsonl")
    shutil.copytree(REPO_ROOT / "environment", tmp_path / "environment")
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    return tmp_path


@pytest.fixture
def mock_config(project_dir: Path) -> AppConfig:
    cfg = AppConfig(project_root=project_dir)
    cfg.database.backend = "sqlite"
    cfg.database.sqlite_path = str(project_dir / "data" / "test.sqlite3")
    cfg.queue.backend = "local"
    cfg.queue.concurrency = 2
    cfg.runtime.mode = "mock"
    cfg.runtime.clean_eval_container = True
    cfg.timeouts.heartbeat_interval_seconds = 1
    cfg.timeouts.heartbeat_stale_seconds = 10
    cfg.validate()
    return cfg


@pytest.fixture
def service_container(mock_config: AppConfig) -> ServiceContainer:
    repo = SQLiteRepository(mock_config.sqlite_db_path)
    repo.init_schema()
    repo.import_samples_from_jsonl(mock_config.tasks_jsonl_path)
    runtime = MockContainerRuntime(mock_config, base_dir=mock_config.project_root / "mock_docker")
    artifacts = ArtifactStorage(mock_config)
    queue = LocalThreadQueue(auto_execute=False)
    container = ServiceContainer.from_config(
        mock_config,
        repo=repo,
        artifacts=artifacts,
        runtime=runtime,
        queue=queue,
    )
    queue.set_handler(container.worker.execute_task)
    yield container
    queue.shutdown()
    repo.close()


@pytest.fixture
def api_app(service_container: ServiceContainer):
    return create_app(
        config=service_container.config,
        container=service_container,
        import_samples=False,
    )


def write_jsonl(path: Path, records: list[dict]) -> Path:
    path.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n",
        encoding="utf-8",
    )
    return path
