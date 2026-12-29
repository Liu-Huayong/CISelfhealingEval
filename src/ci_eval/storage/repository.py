"""数据库仓储层（统一抽象 + SQLite 本机实现 + PostgreSQL 生产实现）。

所有数据库读写均集中于本模块，流水线阶段（pipeline/）绝不直接操作数据库。
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
from abc import ABC, abstractmethod
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ci_eval.config import AppConfig
from ci_eval.domain.models import (
    DatasetSample,
    EvalBatch,
    EvalTask,
    TaskMetrics,
    TaskStatus,
    utc_now,
)

logger = logging.getLogger(__name__)


def _dt_to_iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).isoformat()


def _parse_dt(val: str | datetime | None) -> datetime | None:
    if val is None:
        return None
    if isinstance(val, datetime):
        return val if val.tzinfo is not None else val.replace(tzinfo=UTC)
    dt = datetime.fromisoformat(val.replace("Z", "+00:00"))
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def _json_loads(val: Any, default: Any = None) -> Any:
    if val is None:
        return default
    if isinstance(val, (dict, list)):
        return val
    return json.loads(val)


def parse_tasks_jsonl(jsonl_path: Path) -> list[DatasetSample]:
    """解析 tasks.jsonl（忽略空行、缺少 task_id 的行，按 task_id 去重）。"""
    if not jsonl_path.exists():
        logger.warning("tasks.jsonl not found at %s; skipping sample import", jsonl_path)
        return []

    samples_by_id: dict[str, DatasetSample] = {}
    for line_no, raw_line in enumerate(
        jsonl_path.read_text(encoding="utf-8").splitlines(), start=1
    ):
        line = raw_line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError as exc:
            logger.warning("Skipping invalid JSON at %s:%d (%s)", jsonl_path, line_no, exc)
            continue

        sample_id = record.get("task_id")
        if not sample_id or not isinstance(sample_id, str):
            logger.warning("Skipping record without valid task_id at %s:%d", jsonl_path, line_no)
            continue

        commit_time = _parse_dt(record.get("commit_created_time")) or utc_now()
        error_build_url = record.get("error_build_url") or record.get("error_screenshot_url")

        samples_by_id[sample_id] = DatasetSample(
            id=sample_id,
            category=str(record.get("category", "")),
            subcategory=str(record.get("subcategory", "")),
            task_language=str(record.get("task_language", "")),
            build_framework=record.get("build_framework"),
            repo_count=int(record.get("repo_count") or 1),
            repo_url=str(record.get("repo_url", "")),
            commit_hash=str(record.get("commit_hash", "")),
            commit_created_time=commit_time,
            error_build_url=error_build_url,
            mr_url=record.get("mr_url"),
            reproduce_build=record.get("reproduce_build") or {},
        )
    return list(samples_by_id.values())


class EvaluationRepository(ABC):
    """数据库访问抽象接口。"""

    @abstractmethod
    def init_schema(self) -> None: ...

    @abstractmethod
    def ping(self) -> bool: ...

    @abstractmethod
    def upsert_samples(
        self, samples: list[DatasetSample], update_existing: bool = False
    ) -> int: ...

    def import_samples_from_jsonl(self, jsonl_path: Path, update_existing: bool = False) -> int:
        samples = parse_tasks_jsonl(jsonl_path)
        if not samples:
            return 0
        return self.upsert_samples(samples, update_existing=update_existing)

    @abstractmethod
    def get_sample(self, sample_id: str) -> DatasetSample | None: ...

    @abstractmethod
    def get_samples_map(self, sample_ids: list[str]) -> dict[str, DatasetSample]: ...

    @abstractmethod
    def list_samples(
        self,
        category: str | None = None,
        task_language: str | None = None,
    ) -> list[DatasetSample]: ...

    @abstractmethod
    def create_batch(self, batch: EvalBatch) -> EvalBatch: ...

    @abstractmethod
    def ensure_batch_with_sample(
        self,
        batch_id: str,
        sample_id: str,
        name: str | None = None,
        trigger_source: str = "api",
    ) -> EvalBatch: ...

    @abstractmethod
    def get_batch(self, batch_id: str) -> EvalBatch | None: ...

    @abstractmethod
    def list_batches(self, limit: int = 50, offset: int = 0) -> list[EvalBatch]: ...

    @abstractmethod
    def create_task(self, task: EvalTask) -> EvalTask: ...

    @abstractmethod
    def get_task(self, task_id: str) -> EvalTask | None: ...

    @abstractmethod
    def list_tasks(
        self,
        batch_id: str | None = None,
        status: TaskStatus | None = None,
        sample_id: str | None = None,
        limit: int = 200,
        offset: int = 0,
        order_desc: bool = False,
    ) -> list[EvalTask]: ...

    @abstractmethod
    def get_queue_position(self, task_id: str) -> int | None: ...

    @abstractmethod
    def mark_running(self, task_id: str, current_step: str | None = None) -> bool: ...

    @abstractmethod
    def update_progress(self, task_id: str, current_step: str, completed_steps: int) -> None: ...

    @abstractmethod
    def touch_heartbeat(self, task_id: str) -> None: ...

    @abstractmethod
    def mark_success(
        self,
        task_id: str,
        artifacts: dict[str, Any] | None = None,
        timed_out: bool = False,
    ) -> bool: ...

    @abstractmethod
    def mark_failed(
        self,
        task_id: str,
        failed_step: str | None,
        error_type: str,
        error_message: str,
        artifacts: dict[str, Any] | None = None,
        timed_out: bool = False,
    ) -> bool: ...

    @abstractmethod
    def mark_cancelled(self, task_id: str, reason: str = "Cancelled by user") -> bool: ...

    @abstractmethod
    def save_metrics(self, metrics: TaskMetrics) -> None: ...

    @abstractmethod
    def get_metrics(self, task_id: str) -> TaskMetrics | None: ...

    @abstractmethod
    def get_metrics_map(self, task_ids: list[str]) -> dict[str, TaskMetrics]: ...

    @abstractmethod
    def find_stale_running_tasks(
        self,
        stale_before: datetime,
        hard_started_before: datetime | None = None,
    ) -> list[EvalTask]: ...

    @abstractmethod
    def find_stale_queued_tasks(self, stale_before: datetime) -> list[EvalTask]: ...


_SQLITE_SCHEMA = """
CREATE TABLE IF NOT EXISTS dataset_sample (
    id                  TEXT PRIMARY KEY,
    category            TEXT NOT NULL,
    subcategory         TEXT NOT NULL,
    task_language       TEXT NOT NULL,
    build_framework     TEXT,
    repo_count          INTEGER NOT NULL DEFAULT 1,
    repo_url            TEXT NOT NULL,
    commit_hash         TEXT NOT NULL,
    commit_created_time TEXT NOT NULL,
    error_build_url     TEXT,
    mr_url              TEXT,
    reproduce_build     TEXT NOT NULL,
    updated_at          TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS eval_batch (
    id                  TEXT PRIMARY KEY,
    name                TEXT NOT NULL,
    description         TEXT,
    trigger_source      TEXT NOT NULL DEFAULT 'api',
    sample_ids          TEXT NOT NULL DEFAULT '[]',
    total_tasks         INTEGER NOT NULL DEFAULT 0,
    metadata            TEXT NOT NULL DEFAULT '{}',
    created_at          TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS task (
    id                  TEXT PRIMARY KEY,
    dataset_sample_id   TEXT NOT NULL,
    batch_id            TEXT,
    run_index           INTEGER NOT NULL DEFAULT 1,
    status              TEXT NOT NULL,
    current_step        TEXT,
    completed_steps     INTEGER NOT NULL DEFAULT 0,
    failed_step         TEXT,
    error_type          TEXT,
    error_message       TEXT,
    skip_env_setup      INTEGER NOT NULL DEFAULT 0,
    keep_container      INTEGER NOT NULL DEFAULT 0,
    timed_out           INTEGER NOT NULL DEFAULT 0,
    model_name          TEXT,
    artifacts           TEXT,
    created_at          TEXT NOT NULL,
    started_at          TEXT,
    heartbeat_at        TEXT,
    completed_at        TEXT
);

CREATE TABLE IF NOT EXISTS metrics (
    task_id                     TEXT PRIMARY KEY,
    verdict                     TEXT,
    score                       REAL,
    acceptance_result           TEXT,
    acceptance_item_results     TEXT,
    patch_added_lines           INTEGER,
    patch_deleted_lines         INTEGER,
    patch_changed_lines         INTEGER,
    total_tokens                INTEGER,
    input_tokens                INTEGER,
    output_tokens               INTEGER,
    cache_read_tokens           INTEGER,
    cache_write_tokens          INTEGER,
    avg_input_tokens_per_round  INTEGER,
    interaction_round_count     INTEGER,
    tool_call_count             INTEGER,
    validation_count            INTEGER,
    end_to_end_duration_ms      INTEGER,
    reproduce_failed_before_fix INTEGER,
    build_passed_after_fix      INTEGER,
    created_at                  TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_task_status_created ON task (status, created_at);
CREATE INDEX IF NOT EXISTS idx_task_status_heartbeat ON task (status, heartbeat_at);
CREATE INDEX IF NOT EXISTS idx_task_batch_id ON task (batch_id);
CREATE INDEX IF NOT EXISTS idx_task_sample_id ON task (dataset_sample_id);
CREATE INDEX IF NOT EXISTS idx_eval_batch_created ON eval_batch (created_at DESC);
"""


def _row_to_sample(row: dict[str, Any]) -> DatasetSample:
    return DatasetSample(
        id=row["id"],
        category=row["category"],
        subcategory=row["subcategory"],
        task_language=row["task_language"],
        build_framework=row["build_framework"],
        repo_count=int(row["repo_count"]),
        repo_url=row["repo_url"],
        commit_hash=row["commit_hash"],
        commit_created_time=_parse_dt(row["commit_created_time"]) or utc_now(),
        error_build_url=row["error_build_url"],
        mr_url=row["mr_url"],
        reproduce_build=_json_loads(row["reproduce_build"], default={}),
        updated_at=_parse_dt(row["updated_at"]) or utc_now(),
    )


def _row_to_batch(row: dict[str, Any]) -> EvalBatch:
    return EvalBatch(
        id=str(row["id"]),
        name=row["name"],
        description=row["description"],
        trigger_source=row["trigger_source"],
        sample_ids=_json_loads(row["sample_ids"], default=[]),
        total_tasks=int(row["total_tasks"]),
        metadata=_json_loads(row["metadata"], default={}),
        created_at=_parse_dt(row["created_at"]) or utc_now(),
    )


def _row_to_task(row: dict[str, Any]) -> EvalTask:
    return EvalTask(
        id=str(row["id"]),
        dataset_sample_id=row["dataset_sample_id"],
        batch_id=str(row["batch_id"]) if row["batch_id"] is not None else None,
        run_index=int(row["run_index"]),
        status=TaskStatus(row["status"]),
        current_step=row["current_step"],
        completed_steps=int(row["completed_steps"]),
        failed_step=row["failed_step"],
        error_type=row["error_type"],
        error_message=row["error_message"],
        skip_env_setup=bool(row["skip_env_setup"]),
        keep_container=bool(row["keep_container"]),
        timed_out=bool(row["timed_out"]),
        model_name=row["model_name"],
        artifacts=_json_loads(row["artifacts"], default=None),
        created_at=_parse_dt(row["created_at"]) or utc_now(),
        started_at=_parse_dt(row["started_at"]),
        heartbeat_at=_parse_dt(row["heartbeat_at"]),
        completed_at=_parse_dt(row["completed_at"]),
    )


def _row_to_metrics(row: dict[str, Any]) -> TaskMetrics:
    repro_before = row.get("reproduce_failed_before_fix")
    build_after = row.get("build_passed_after_fix")
    return TaskMetrics(
        task_id=str(row["task_id"]),
        verdict=row["verdict"],
        score=float(row["score"]) if row["score"] is not None else None,
        acceptance_result=row["acceptance_result"],
        acceptance_item_results=_json_loads(row["acceptance_item_results"], default=None),
        patch_added_lines=row["patch_added_lines"],
        patch_deleted_lines=row["patch_deleted_lines"],
        patch_changed_lines=row["patch_changed_lines"],
        total_tokens=row["total_tokens"],
        input_tokens=row["input_tokens"],
        output_tokens=row["output_tokens"],
        cache_read_tokens=row["cache_read_tokens"],
        cache_write_tokens=row["cache_write_tokens"],
        avg_input_tokens_per_round=row["avg_input_tokens_per_round"],
        interaction_round_count=row["interaction_round_count"],
        tool_call_count=row["tool_call_count"],
        validation_count=row["validation_count"],
        end_to_end_duration_ms=row["end_to_end_duration_ms"],
        reproduce_failed_before_fix=bool(repro_before) if repro_before is not None else None,
        build_passed_after_fix=bool(build_after) if build_after is not None else None,
    )


class SQLiteRepository(EvaluationRepository):
    """线程安全的 SQLite 实现，适合零外部依赖的本机开发、演练与自动化测试。"""

    def __init__(self, db_path: str | Path) -> None:
        self._db_path = str(db_path)
        if self._db_path != ":memory:":
            Path(self._db_path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self._db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        if self._db_path != ":memory:":
            self._conn.execute("PRAGMA journal_mode=WAL;")

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(_SQLITE_SCHEMA)
            self._conn.commit()

    def ping(self) -> bool:
        try:
            with self._lock:
                self._conn.execute("SELECT 1").fetchone()
            return True
        except Exception:
            return False

    def upsert_samples(self, samples: list[DatasetSample], update_existing: bool = False) -> int:
        inserted_or_updated = 0
        with self._lock:
            for s in samples:
                sql = (
                    """
                    INSERT INTO dataset_sample (
                        id, category, subcategory, task_language, build_framework,
                        repo_count, repo_url, commit_hash, commit_created_time,
                        error_build_url, mr_url, reproduce_build, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        category=excluded.category,
                        subcategory=excluded.subcategory,
                        task_language=excluded.task_language,
                        build_framework=excluded.build_framework,
                        repo_count=excluded.repo_count,
                        repo_url=excluded.repo_url,
                        commit_hash=excluded.commit_hash,
                        commit_created_time=excluded.commit_created_time,
                        error_build_url=excluded.error_build_url,
                        mr_url=excluded.mr_url,
                        reproduce_build=excluded.reproduce_build,
                        updated_at=excluded.updated_at
                    """
                    if update_existing
                    else """
                    INSERT OR IGNORE INTO dataset_sample (
                        id, category, subcategory, task_language, build_framework,
                        repo_count, repo_url, commit_hash, commit_created_time,
                        error_build_url, mr_url, reproduce_build, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """
                )
                cur = self._conn.execute(
                    sql,
                    (
                        s.id,
                        s.category,
                        s.subcategory,
                        s.task_language,
                        s.build_framework,
                        s.repo_count,
                        s.repo_url,
                        s.commit_hash,
                        _dt_to_iso(s.commit_created_time),
                        s.error_build_url,
                        s.mr_url,
                        json.dumps(s.reproduce_build, ensure_ascii=False),
                        _dt_to_iso(utc_now()),
                    ),
                )
                inserted_or_updated += cur.rowcount
            self._conn.commit()
        return inserted_or_updated

    def get_sample(self, sample_id: str) -> DatasetSample | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM dataset_sample WHERE id = ?", (sample_id,)
            ).fetchone()
        return _row_to_sample(dict(row)) if row else None

    def get_samples_map(self, sample_ids: list[str]) -> dict[str, DatasetSample]:
        unique_ids = list(dict.fromkeys(sample_ids))
        if not unique_ids:
            return {}
        placeholders = ",".join("?" for _ in unique_ids)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM dataset_sample WHERE id IN ({placeholders})", unique_ids
            ).fetchall()
        return {str(r["id"]): _row_to_sample(dict(r)) for r in rows}

    def list_samples(
        self,
        category: str | None = None,
        task_language: str | None = None,
    ) -> list[DatasetSample]:
        clauses: list[str] = []
        params: list[Any] = []
        if category:
            clauses.append("category = ?")
            params.append(category)
        if task_language:
            clauses.append("task_language = ?")
            params.append(task_language)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM dataset_sample {where} ORDER BY id ASC", params
            ).fetchall()
        return [_row_to_sample(dict(r)) for r in rows]

    def create_batch(self, batch: EvalBatch) -> EvalBatch:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO eval_batch (
                    id, name, description, trigger_source, sample_ids,
                    total_tasks, metadata, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    batch.id,
                    batch.name,
                    batch.description,
                    batch.trigger_source,
                    json.dumps(batch.sample_ids, ensure_ascii=False),
                    batch.total_tasks,
                    json.dumps(batch.metadata, ensure_ascii=False),
                    _dt_to_iso(batch.created_at),
                ),
            )
            self._conn.commit()
        return batch

    def ensure_batch_with_sample(
        self,
        batch_id: str,
        sample_id: str,
        name: str | None = None,
        trigger_source: str = "api",
    ) -> EvalBatch:
        with self._lock:
            existing = self.get_batch(batch_id)
            if existing is None:
                batch = EvalBatch(
                    id=batch_id,
                    name=name or f"batch-{batch_id[:8]}",
                    sample_ids=[sample_id],
                    total_tasks=1,
                    trigger_source=trigger_source,
                )
                return self.create_batch(batch)

            sample_ids = list(existing.sample_ids)
            if sample_id not in sample_ids:
                sample_ids.append(sample_id)
            total_tasks = existing.total_tasks + 1
            self._conn.execute(
                "UPDATE eval_batch SET sample_ids = ?, total_tasks = ? WHERE id = ?",
                (json.dumps(sample_ids, ensure_ascii=False), total_tasks, batch_id),
            )
            self._conn.commit()
            existing.sample_ids = sample_ids
            existing.total_tasks = total_tasks
            return existing

    def get_batch(self, batch_id: str) -> EvalBatch | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM eval_batch WHERE id = ?", (batch_id,)
            ).fetchone()
        return _row_to_batch(dict(row)) if row else None

    def list_batches(self, limit: int = 50, offset: int = 0) -> list[EvalBatch]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM eval_batch ORDER BY created_at DESC LIMIT ? OFFSET ?",
                (limit, offset),
            ).fetchall()
        return [_row_to_batch(dict(r)) for r in rows]

    def create_task(self, task: EvalTask) -> EvalTask:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO task (
                    id, dataset_sample_id, batch_id, run_index, status,
                    current_step, completed_steps, failed_step, error_type, error_message,
                    skip_env_setup, keep_container, timed_out, model_name, artifacts,
                    created_at, started_at, heartbeat_at, completed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    task.id,
                    task.dataset_sample_id,
                    task.batch_id,
                    task.run_index,
                    task.status.value,
                    task.current_step,
                    task.completed_steps,
                    task.failed_step,
                    task.error_type,
                    task.error_message,
                    int(task.skip_env_setup),
                    int(task.keep_container),
                    int(task.timed_out),
                    task.model_name,
                    json.dumps(task.artifacts, ensure_ascii=False)
                    if task.artifacts is not None
                    else None,
                    _dt_to_iso(task.created_at),
                    _dt_to_iso(task.started_at),
                    _dt_to_iso(task.heartbeat_at),
                    _dt_to_iso(task.completed_at),
                ),
            )
            self._conn.commit()
        return task

    def get_task(self, task_id: str) -> EvalTask | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM task WHERE id = ?", (task_id,)).fetchone()
        return _row_to_task(dict(row)) if row else None

    def list_tasks(
        self,
        batch_id: str | None = None,
        status: TaskStatus | None = None,
        sample_id: str | None = None,
        limit: int = 200,
        offset: int = 0,
        order_desc: bool = False,
    ) -> list[EvalTask]:
        clauses: list[str] = []
        params: list[Any] = []
        if batch_id is not None:
            clauses.append("batch_id = ?")
            params.append(batch_id)
        if status is not None:
            clauses.append("status = ?")
            params.append(status.value)
        if sample_id is not None:
            clauses.append("dataset_sample_id = ?")
            params.append(sample_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        direction = "DESC" if order_desc else "ASC"
        params.extend([limit, offset])
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM task {where} ORDER BY created_at {direction} LIMIT ? OFFSET ?",
                params,
            ).fetchall()
        return [_row_to_task(dict(r)) for r in rows]

    def get_queue_position(self, task_id: str) -> int | None:
        with self._lock:
            target = self._conn.execute(
                "SELECT status, created_at FROM task WHERE id = ?", (task_id,)
            ).fetchone()
            if not target or target["status"] != TaskStatus.QUEUED.value:
                return None
            row = self._conn.execute(
                """
                SELECT COUNT(*) AS cnt FROM task
                WHERE status = 'queued'
                  AND (created_at < ? OR (created_at = ? AND id < ?))
                """,
                (target["created_at"], target["created_at"], task_id),
            ).fetchone()
        return int(row["cnt"]) if row else 0

    def mark_running(self, task_id: str, current_step: str | None = None) -> bool:
        now = _dt_to_iso(utc_now())
        with self._lock:
            cur = self._conn.execute(
                """
                UPDATE task
                SET status = 'running',
                    current_step = COALESCE(?, current_step),
                    started_at = COALESCE(started_at, ?),
                    heartbeat_at = ?
                WHERE id = ? AND status = 'queued'
                """,
                (current_step, now, now, task_id),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def update_progress(self, task_id: str, current_step: str, completed_steps: int) -> None:
        now = _dt_to_iso(utc_now())
        with self._lock:
            self._conn.execute(
                """
                UPDATE task
                SET current_step = ?,
                    completed_steps = ?,
                    heartbeat_at = ?
                WHERE id = ? AND status = 'running'
                """,
                (current_step, max(0, min(5, completed_steps)), now, task_id),
            )
            self._conn.commit()

    def touch_heartbeat(self, task_id: str) -> None:
        now = _dt_to_iso(utc_now())
        with self._lock:
            self._conn.execute(
                "UPDATE task SET heartbeat_at = ? WHERE id = ? AND status = 'running'",
                (now, task_id),
            )
            self._conn.commit()

    def mark_success(
        self,
        task_id: str,
        artifacts: dict[str, Any] | None = None,
        timed_out: bool = False,
    ) -> bool:
        now = _dt_to_iso(utc_now())
        clean_artifacts = {k: v for k, v in (artifacts or {}).items() if v} or None
        with self._lock:
            cur = self._conn.execute(
                """
                UPDATE task
                SET status = 'success',
                    current_step = NULL,
                    completed_steps = 5,
                    failed_step = NULL,
                    error_type = NULL,
                    error_message = NULL,
                    timed_out = ?,
                    artifacts = ?,
                    completed_at = COALESCE(completed_at, ?)
                WHERE id = ? AND status IN ('queued', 'running')
                """,
                (
                    int(timed_out),
                    json.dumps(clean_artifacts, ensure_ascii=False)
                    if clean_artifacts is not None
                    else None,
                    now,
                    task_id,
                ),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def mark_failed(
        self,
        task_id: str,
        failed_step: str | None,
        error_type: str,
        error_message: str,
        artifacts: dict[str, Any] | None = None,
        timed_out: bool = False,
    ) -> bool:
        now = _dt_to_iso(utc_now())
        clean_artifacts = {k: v for k, v in (artifacts or {}).items() if v} or None
        with self._lock:
            cur = self._conn.execute(
                """
                UPDATE task
                SET status = 'failed',
                    failed_step = COALESCE(?, current_step),
                    error_type = ?,
                    error_message = ?,
                    timed_out = ?,
                    artifacts = COALESCE(?, artifacts),
                    completed_at = COALESCE(completed_at, ?)
                WHERE id = ? AND status IN ('queued', 'running')
                """,
                (
                    failed_step,
                    error_type,
                    error_message,
                    int(timed_out),
                    json.dumps(clean_artifacts, ensure_ascii=False)
                    if clean_artifacts is not None
                    else None,
                    now,
                    task_id,
                ),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def mark_cancelled(self, task_id: str, reason: str = "Cancelled by user") -> bool:
        now = _dt_to_iso(utc_now())
        with self._lock:
            cur = self._conn.execute(
                """
                UPDATE task
                SET status = 'cancelled',
                    error_type = 'TaskCancelled',
                    error_message = ?,
                    completed_at = COALESCE(completed_at, ?)
                WHERE id = ? AND status IN ('queued', 'running')
                """,
                (reason, now, task_id),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def save_metrics(self, metrics: TaskMetrics) -> None:
        now = _dt_to_iso(utc_now())
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO metrics (
                    task_id, verdict, score, acceptance_result, acceptance_item_results,
                    patch_added_lines, patch_deleted_lines, patch_changed_lines,
                    total_tokens, input_tokens, output_tokens,
                    cache_read_tokens, cache_write_tokens, avg_input_tokens_per_round,
                    interaction_round_count, tool_call_count, validation_count,
                    end_to_end_duration_ms, reproduce_failed_before_fix,
                    build_passed_after_fix, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(task_id) DO UPDATE SET
                    verdict=excluded.verdict,
                    score=excluded.score,
                    acceptance_result=excluded.acceptance_result,
                    acceptance_item_results=excluded.acceptance_item_results,
                    patch_added_lines=excluded.patch_added_lines,
                    patch_deleted_lines=excluded.patch_deleted_lines,
                    patch_changed_lines=excluded.patch_changed_lines,
                    total_tokens=excluded.total_tokens,
                    input_tokens=excluded.input_tokens,
                    output_tokens=excluded.output_tokens,
                    cache_read_tokens=excluded.cache_read_tokens,
                    cache_write_tokens=excluded.cache_write_tokens,
                    avg_input_tokens_per_round=excluded.avg_input_tokens_per_round,
                    interaction_round_count=excluded.interaction_round_count,
                    tool_call_count=excluded.tool_call_count,
                    validation_count=excluded.validation_count,
                    end_to_end_duration_ms=excluded.end_to_end_duration_ms,
                    reproduce_failed_before_fix=excluded.reproduce_failed_before_fix,
                    build_passed_after_fix=excluded.build_passed_after_fix
                """,
                (
                    metrics.task_id,
                    metrics.verdict,
                    metrics.score,
                    metrics.acceptance_result,
                    json.dumps(metrics.acceptance_item_results, ensure_ascii=False)
                    if metrics.acceptance_item_results is not None
                    else None,
                    metrics.patch_added_lines,
                    metrics.patch_deleted_lines,
                    metrics.patch_changed_lines,
                    metrics.total_tokens,
                    metrics.input_tokens,
                    metrics.output_tokens,
                    metrics.cache_read_tokens,
                    metrics.cache_write_tokens,
                    metrics.avg_input_tokens_per_round,
                    metrics.interaction_round_count,
                    metrics.tool_call_count,
                    metrics.validation_count,
                    metrics.end_to_end_duration_ms,
                    int(metrics.reproduce_failed_before_fix)
                    if metrics.reproduce_failed_before_fix is not None
                    else None,
                    int(metrics.build_passed_after_fix)
                    if metrics.build_passed_after_fix is not None
                    else None,
                    now,
                ),
            )
            self._conn.commit()

    def get_metrics(self, task_id: str) -> TaskMetrics | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM metrics WHERE task_id = ?", (task_id,)
            ).fetchone()
        return _row_to_metrics(dict(row)) if row else None

    def get_metrics_map(self, task_ids: list[str]) -> dict[str, TaskMetrics]:
        if not task_ids:
            return {}
        placeholders = ",".join("?" for _ in task_ids)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM metrics WHERE task_id IN ({placeholders})", task_ids
            ).fetchall()
        return {str(r["task_id"]): _row_to_metrics(dict(r)) for r in rows}

    def find_stale_running_tasks(
        self,
        stale_before: datetime,
        hard_started_before: datetime | None = None,
    ) -> list[EvalTask]:
        cutoff = _dt_to_iso(stale_before)
        with self._lock:
            if hard_started_before is not None:
                hard_cutoff = _dt_to_iso(hard_started_before)
                rows = self._conn.execute(
                    """
                    SELECT * FROM task
                    WHERE status = 'running'
                      AND (
                          COALESCE(heartbeat_at, started_at, created_at) < ?
                          OR (started_at IS NOT NULL AND started_at < ?)
                      )
                    ORDER BY created_at ASC
                    """,
                    (cutoff, hard_cutoff),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT * FROM task
                    WHERE status = 'running'
                      AND COALESCE(heartbeat_at, started_at, created_at) < ?
                    ORDER BY created_at ASC
                    """,
                    (cutoff,),
                ).fetchall()
        return [_row_to_task(dict(r)) for r in rows]

    def find_stale_queued_tasks(self, stale_before: datetime) -> list[EvalTask]:
        cutoff = _dt_to_iso(stale_before)
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM task
                WHERE status = 'queued' AND created_at < ?
                ORDER BY created_at ASC
                """,
                (cutoff,),
            ).fetchall()
        return [_row_to_task(dict(r)) for r in rows]


class PostgresRepository(EvaluationRepository):
    """PostgreSQL 生产实现（使用 psycopg 3，按需懒加载依赖）。"""

    def __init__(self, dsn: str, init_sql_path: Path | None = None) -> None:
        self._dsn = dsn
        self._init_sql_path = init_sql_path

    def _connect(self) -> Any:
        try:
            import psycopg
            from psycopg.rows import dict_row
        except ImportError as exc:
            raise RuntimeError(
                "PostgreSQL backend requires `psycopg[binary]`. "
                "Install with: pip install -e '.[prod]'"
            ) from exc
        return psycopg.connect(self._dsn, row_factory=dict_row)

    def init_schema(self) -> None:
        if not self._init_sql_path or not self._init_sql_path.exists():
            raise FileNotFoundError(f"PostgreSQL init SQL not found: {self._init_sql_path}")
        ddl = self._init_sql_path.read_text(encoding="utf-8")
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(ddl)
            conn.commit()

    def ping(self) -> bool:
        try:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT 1")
            return True
        except Exception:
            return False

    def upsert_samples(self, samples: list[DatasetSample], update_existing: bool = False) -> int:
        count = 0
        sql = (
            """
            INSERT INTO dataset_sample (
                id, category, subcategory, task_language, build_framework,
                repo_count, repo_url, commit_hash, commit_created_time,
                error_build_url, mr_url, reproduce_build, updated_at
            ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,NOW())
            ON CONFLICT(id) DO UPDATE SET
                category=EXCLUDED.category,
                subcategory=EXCLUDED.subcategory,
                task_language=EXCLUDED.task_language,
                build_framework=EXCLUDED.build_framework,
                repo_count=EXCLUDED.repo_count,
                repo_url=EXCLUDED.repo_url,
                commit_hash=EXCLUDED.commit_hash,
                commit_created_time=EXCLUDED.commit_created_time,
                error_build_url=EXCLUDED.error_build_url,
                mr_url=EXCLUDED.mr_url,
                reproduce_build=EXCLUDED.reproduce_build,
                updated_at=NOW()
            """
            if update_existing
            else """
            INSERT INTO dataset_sample (
                id, category, subcategory, task_language, build_framework,
                repo_count, repo_url, commit_hash, commit_created_time,
                error_build_url, mr_url, reproduce_build, updated_at
            ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,NOW())
            ON CONFLICT(id) DO NOTHING
            """
        )
        with self._connect() as conn:
            with conn.cursor() as cur:
                for s in samples:
                    cur.execute(
                        sql,
                        (
                            s.id,
                            s.category,
                            s.subcategory,
                            s.task_language,
                            s.build_framework,
                            s.repo_count,
                            s.repo_url,
                            s.commit_hash,
                            s.commit_created_time,
                            s.error_build_url,
                            s.mr_url,
                            json.dumps(s.reproduce_build, ensure_ascii=False),
                        ),
                    )
                    count += cur.rowcount
            conn.commit()
        return count

    def get_sample(self, sample_id: str) -> DatasetSample | None:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM dataset_sample WHERE id = %s", (sample_id,))
                row = cur.fetchone()
        return _row_to_sample(row) if row else None

    def get_samples_map(self, sample_ids: list[str]) -> dict[str, DatasetSample]:
        unique_ids = list(dict.fromkeys(sample_ids))
        if not unique_ids:
            return {}
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM dataset_sample WHERE id = ANY(%s)", (unique_ids,))
                rows = cur.fetchall()
        return {str(r["id"]): _row_to_sample(r) for r in rows}

    def list_samples(
        self,
        category: str | None = None,
        task_language: str | None = None,
    ) -> list[DatasetSample]:
        clauses: list[str] = []
        params: list[Any] = []
        if category:
            clauses.append("category = %s")
            params.append(category)
        if task_language:
            clauses.append("task_language = %s")
            params.append(task_language)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(f"SELECT * FROM dataset_sample {where} ORDER BY id ASC", params)
                rows = cur.fetchall()
        return [_row_to_sample(r) for r in rows]

    def create_batch(self, batch: EvalBatch) -> EvalBatch:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO eval_batch (
                        id, name, description, trigger_source, sample_ids,
                        total_tasks, metadata, created_at
                    ) VALUES (%s,%s,%s,%s,%s::jsonb,%s,%s::jsonb,%s)
                    """,
                    (
                        batch.id,
                        batch.name,
                        batch.description,
                        batch.trigger_source,
                        json.dumps(batch.sample_ids, ensure_ascii=False),
                        batch.total_tasks,
                        json.dumps(batch.metadata, ensure_ascii=False),
                        batch.created_at,
                    ),
                )
            conn.commit()
        return batch

    def ensure_batch_with_sample(
        self,
        batch_id: str,
        sample_id: str,
        name: str | None = None,
        trigger_source: str = "api",
    ) -> EvalBatch:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM eval_batch WHERE id = %s FOR UPDATE", (batch_id,))
                row = cur.fetchone()
                if row is None:
                    batch = EvalBatch(
                        id=batch_id,
                        name=name or f"batch-{batch_id[:8]}",
                        sample_ids=[sample_id],
                        total_tasks=1,
                        trigger_source=trigger_source,
                    )
                    cur.execute(
                        """
                        INSERT INTO eval_batch (
                            id, name, description, trigger_source, sample_ids,
                            total_tasks, metadata, created_at
                        ) VALUES (%s,%s,%s,%s,%s::jsonb,%s,%s::jsonb,%s)
                        """,
                        (
                            batch.id,
                            batch.name,
                            batch.description,
                            batch.trigger_source,
                            json.dumps(batch.sample_ids, ensure_ascii=False),
                            batch.total_tasks,
                            json.dumps(batch.metadata, ensure_ascii=False),
                            batch.created_at,
                        ),
                    )
                    conn.commit()
                    return batch

                existing = _row_to_batch(row)
                sample_ids = list(existing.sample_ids)
                if sample_id not in sample_ids:
                    sample_ids.append(sample_id)
                total_tasks = existing.total_tasks + 1
                cur.execute(
                    "UPDATE eval_batch SET sample_ids = %s::jsonb, total_tasks = %s WHERE id = %s",
                    (json.dumps(sample_ids, ensure_ascii=False), total_tasks, batch_id),
                )
                conn.commit()
                existing.sample_ids = sample_ids
                existing.total_tasks = total_tasks
                return existing

    def get_batch(self, batch_id: str) -> EvalBatch | None:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM eval_batch WHERE id = %s", (batch_id,))
                row = cur.fetchone()
        return _row_to_batch(row) if row else None

    def list_batches(self, limit: int = 50, offset: int = 0) -> list[EvalBatch]:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT * FROM eval_batch ORDER BY created_at DESC LIMIT %s OFFSET %s",
                    (limit, offset),
                )
                rows = cur.fetchall()
        return [_row_to_batch(r) for r in rows]

    def create_task(self, task: EvalTask) -> EvalTask:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO task (
                        id, dataset_sample_id, batch_id, run_index, status,
                        current_step, completed_steps, failed_step, error_type, error_message,
                        skip_env_setup, keep_container, timed_out, model_name, artifacts,
                        created_at, started_at, heartbeat_at, completed_at
                    ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s,%s,%s,%s)
                    """,
                    (
                        task.id,
                        task.dataset_sample_id,
                        task.batch_id,
                        task.run_index,
                        task.status.value,
                        task.current_step,
                        task.completed_steps,
                        task.failed_step,
                        task.error_type,
                        task.error_message,
                        task.skip_env_setup,
                        task.keep_container,
                        task.timed_out,
                        task.model_name,
                        json.dumps(task.artifacts, ensure_ascii=False)
                        if task.artifacts is not None
                        else None,
                        task.created_at,
                        task.started_at,
                        task.heartbeat_at,
                        task.completed_at,
                    ),
                )
            conn.commit()
        return task

    def get_task(self, task_id: str) -> EvalTask | None:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM task WHERE id = %s", (task_id,))
                row = cur.fetchone()
        return _row_to_task(row) if row else None

    def list_tasks(
        self,
        batch_id: str | None = None,
        status: TaskStatus | None = None,
        sample_id: str | None = None,
        limit: int = 200,
        offset: int = 0,
        order_desc: bool = False,
    ) -> list[EvalTask]:
        clauses: list[str] = []
        params: list[Any] = []
        if batch_id is not None:
            clauses.append("batch_id = %s")
            params.append(batch_id)
        if status is not None:
            clauses.append("status = %s")
            params.append(status.value)
        if sample_id is not None:
            clauses.append("dataset_sample_id = %s")
            params.append(sample_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        direction = "DESC" if order_desc else "ASC"
        params.extend([limit, offset])
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT * FROM task {where} "
                    f"ORDER BY created_at {direction} LIMIT %s OFFSET %s",
                    params,
                )
                rows = cur.fetchall()
        return [_row_to_task(r) for r in rows]

    def get_queue_position(self, task_id: str) -> int | None:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT status, created_at FROM task WHERE id = %s", (task_id,))
                target = cur.fetchone()
                if not target or target["status"] != TaskStatus.QUEUED.value:
                    return None
                cur.execute(
                    """
                    SELECT COUNT(*) AS cnt FROM task
                    WHERE status = 'queued'
                      AND (created_at < %s OR (created_at = %s AND id::text < %s))
                    """,
                    (target["created_at"], target["created_at"], task_id),
                )
                row = cur.fetchone()
        return int(row["cnt"]) if row else 0

    def mark_running(self, task_id: str, current_step: str | None = None) -> bool:
        now = utc_now()
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE task
                    SET status = 'running',
                        current_step = COALESCE(%s, current_step),
                        started_at = COALESCE(started_at, %s),
                        heartbeat_at = %s
                    WHERE id = %s AND status = 'queued'
                    """,
                    (current_step, now, now, task_id),
                )
                updated = cur.rowcount > 0
            conn.commit()
        return updated

    def update_progress(self, task_id: str, current_step: str, completed_steps: int) -> None:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE task
                    SET current_step = %s, completed_steps = %s, heartbeat_at = %s
                    WHERE id = %s AND status = 'running'
                    """,
                    (current_step, max(0, min(5, completed_steps)), utc_now(), task_id),
                )
            conn.commit()

    def touch_heartbeat(self, task_id: str) -> None:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE task SET heartbeat_at = %s WHERE id = %s AND status = 'running'",
                    (utc_now(), task_id),
                )
            conn.commit()

    def mark_success(
        self,
        task_id: str,
        artifacts: dict[str, Any] | None = None,
        timed_out: bool = False,
    ) -> bool:
        clean_artifacts = {k: v for k, v in (artifacts or {}).items() if v} or None
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE task
                    SET status = 'success',
                        current_step = NULL,
                        completed_steps = 5,
                        failed_step = NULL,
                        error_type = NULL,
                        error_message = NULL,
                        timed_out = %s,
                        artifacts = %s::jsonb,
                        completed_at = COALESCE(completed_at, %s)
                    WHERE id = %s AND status IN ('queued', 'running')
                    """,
                    (
                        timed_out,
                        json.dumps(clean_artifacts, ensure_ascii=False)
                        if clean_artifacts is not None
                        else None,
                        utc_now(),
                        task_id,
                    ),
                )
                updated = cur.rowcount > 0
            conn.commit()
        return updated

    def mark_failed(
        self,
        task_id: str,
        failed_step: str | None,
        error_type: str,
        error_message: str,
        artifacts: dict[str, Any] | None = None,
        timed_out: bool = False,
    ) -> bool:
        clean_artifacts = {k: v for k, v in (artifacts or {}).items() if v} or None
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE task
                    SET status = 'failed',
                        failed_step = COALESCE(%s, current_step),
                        error_type = %s,
                        error_message = %s,
                        timed_out = %s,
                        artifacts = COALESCE(%s::jsonb, artifacts),
                        completed_at = COALESCE(completed_at, %s)
                    WHERE id = %s AND status IN ('queued', 'running')
                    """,
                    (
                        failed_step,
                        error_type,
                        error_message,
                        timed_out,
                        json.dumps(clean_artifacts, ensure_ascii=False)
                        if clean_artifacts is not None
                        else None,
                        utc_now(),
                        task_id,
                    ),
                )
                updated = cur.rowcount > 0
            conn.commit()
        return updated

    def mark_cancelled(self, task_id: str, reason: str = "Cancelled by user") -> bool:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE task
                    SET status = 'cancelled',
                        error_type = 'TaskCancelled',
                        error_message = %s,
                        completed_at = COALESCE(completed_at, %s)
                    WHERE id = %s AND status IN ('queued', 'running')
                    """,
                    (reason, utc_now(), task_id),
                )
                updated = cur.rowcount > 0
            conn.commit()
        return updated

    def save_metrics(self, metrics: TaskMetrics) -> None:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO metrics (
                        task_id, verdict, score, acceptance_result, acceptance_item_results,
                        patch_added_lines, patch_deleted_lines, patch_changed_lines,
                        total_tokens, input_tokens, output_tokens,
                        cache_read_tokens, cache_write_tokens, avg_input_tokens_per_round,
                        interaction_round_count, tool_call_count, validation_count,
                        end_to_end_duration_ms, reproduce_failed_before_fix,
                        build_passed_after_fix
                    ) VALUES (
                        %s,%s,%s,%s,%s::jsonb,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s
                    )
                    ON CONFLICT(task_id) DO UPDATE SET
                        verdict=EXCLUDED.verdict,
                        score=EXCLUDED.score,
                        acceptance_result=EXCLUDED.acceptance_result,
                        acceptance_item_results=EXCLUDED.acceptance_item_results,
                        patch_added_lines=EXCLUDED.patch_added_lines,
                        patch_deleted_lines=EXCLUDED.patch_deleted_lines,
                        patch_changed_lines=EXCLUDED.patch_changed_lines,
                        total_tokens=EXCLUDED.total_tokens,
                        input_tokens=EXCLUDED.input_tokens,
                        output_tokens=EXCLUDED.output_tokens,
                        cache_read_tokens=EXCLUDED.cache_read_tokens,
                        cache_write_tokens=EXCLUDED.cache_write_tokens,
                        avg_input_tokens_per_round=EXCLUDED.avg_input_tokens_per_round,
                        interaction_round_count=EXCLUDED.interaction_round_count,
                        tool_call_count=EXCLUDED.tool_call_count,
                        validation_count=EXCLUDED.validation_count,
                        end_to_end_duration_ms=EXCLUDED.end_to_end_duration_ms,
                        reproduce_failed_before_fix=EXCLUDED.reproduce_failed_before_fix,
                        build_passed_after_fix=EXCLUDED.build_passed_after_fix
                    """,
                    (
                        metrics.task_id,
                        metrics.verdict,
                        metrics.score,
                        metrics.acceptance_result,
                        json.dumps(metrics.acceptance_item_results, ensure_ascii=False)
                        if metrics.acceptance_item_results is not None
                        else None,
                        metrics.patch_added_lines,
                        metrics.patch_deleted_lines,
                        metrics.patch_changed_lines,
                        metrics.total_tokens,
                        metrics.input_tokens,
                        metrics.output_tokens,
                        metrics.cache_read_tokens,
                        metrics.cache_write_tokens,
                        metrics.avg_input_tokens_per_round,
                        metrics.interaction_round_count,
                        metrics.tool_call_count,
                        metrics.validation_count,
                        metrics.end_to_end_duration_ms,
                        metrics.reproduce_failed_before_fix,
                        metrics.build_passed_after_fix,
                    ),
                )
            conn.commit()

    def get_metrics(self, task_id: str) -> TaskMetrics | None:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM metrics WHERE task_id = %s", (task_id,))
                row = cur.fetchone()
        return _row_to_metrics(row) if row else None

    def get_metrics_map(self, task_ids: list[str]) -> dict[str, TaskMetrics]:
        if not task_ids:
            return {}
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM metrics WHERE task_id = ANY(%s::uuid[])", (task_ids,))
                rows = cur.fetchall()
        return {str(r["task_id"]): _row_to_metrics(r) for r in rows}

    def find_stale_running_tasks(
        self,
        stale_before: datetime,
        hard_started_before: datetime | None = None,
    ) -> list[EvalTask]:
        with self._connect() as conn:
            with conn.cursor() as cur:
                if hard_started_before is not None:
                    cur.execute(
                        """
                        SELECT * FROM task
                        WHERE status = 'running'
                          AND (
                              COALESCE(heartbeat_at, started_at, created_at) < %s
                              OR (started_at IS NOT NULL AND started_at < %s)
                          )
                        ORDER BY created_at ASC
                        """,
                        (stale_before, hard_started_before),
                    )
                else:
                    cur.execute(
                        """
                        SELECT * FROM task
                        WHERE status = 'running'
                          AND COALESCE(heartbeat_at, started_at, created_at) < %s
                        ORDER BY created_at ASC
                        """,
                        (stale_before,),
                    )
                rows = cur.fetchall()
        return [_row_to_task(r) for r in rows]

    def find_stale_queued_tasks(self, stale_before: datetime) -> list[EvalTask]:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT * FROM task WHERE status = 'queued' AND created_at < %s",
                    (stale_before,),
                )
                rows = cur.fetchall()
        return [_row_to_task(r) for r in rows]


def create_repository(config: AppConfig) -> EvaluationRepository:
    """根据配置创建数据库仓储实例。"""
    backend = config.database.backend.lower()
    if backend == "sqlite":
        return SQLiteRepository(config.sqlite_db_path)
    if backend in {"postgres", "postgresql"}:
        return PostgresRepository(
            dsn=config.database.postgres_dsn,
            init_sql_path=config.resolve_path("sql/init.sql"),
        )
    raise ValueError(f"Unsupported database backend: {config.database.backend}")
