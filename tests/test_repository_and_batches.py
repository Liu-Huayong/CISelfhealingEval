"""仓储层与批次管理测试：幂等导入、状态机不可逆、批次样本追踪与心跳失活查询。"""

from __future__ import annotations

import uuid
from datetime import timedelta
from pathlib import Path

from conftest import write_jsonl

from ci_eval.domain.models import EvalBatch, EvalTask, TaskMetrics, TaskStatus, utc_now
from ci_eval.storage.repository import SQLiteRepository


def test_idempotent_jsonl_import_and_dedup(tmp_path: Path) -> None:
    jsonl = write_jsonl(
        tmp_path / "tasks.jsonl",
        [
            {
                "task_id": "org/repo-1",
                "category": "源码编译错误",
                "subcategory": "缺依赖",
                "task_language": "python",
                "repo_url": "https://git.example.com/a.git",
                "commit_hash": "aaa",
                "commit_created_time": "2026-12-01T00:00:00Z",
                "error_screenshot_url": "https://ci.example.com/legacy",
                "reproduce_build": {"build_commands": ["pytest"]},
            },
            # 重复 ID 应按最后一条去重；缺 task_id 行应跳过
            {
                "task_id": "org/repo-1",
                "category": "源码编译错误",
                "subcategory": "符号缺失",
                "task_language": "python",
                "repo_url": "https://git.example.com/a.git",
                "commit_hash": "bbb",
                "commit_created_time": "2026-12-01T00:00:00Z",
                "reproduce_build": {"build_commands": ["pytest -q"]},
            },
            {"category": "无ID行"},
        ],
    )

    repo = SQLiteRepository(":memory:")
    repo.init_schema()
    first = repo.import_samples_from_jsonl(jsonl)
    second = repo.import_samples_from_jsonl(jsonl)

    assert first == 1
    assert second == 0
    samples = repo.list_samples()
    assert len(samples) == 1
    assert samples[0].subcategory == "符号缺失"
    assert samples[0].safe_id == "task_org_repo-1"


def test_task_terminal_state_is_immutable() -> None:
    repo = SQLiteRepository(":memory:")
    repo.init_schema()
    task = EvalTask(id=str(uuid.uuid4()), dataset_sample_id="demo/1")
    repo.create_task(task)

    assert repo.mark_running(task.id, "step_0_reproduce_material") is True
    assert repo.mark_success(task.id, artifacts={"metrics_file": "a/b.yaml"}) is True
    # 终态后再次失败/取消更新必须幂等忽略
    assert repo.mark_failed(task.id, "step_2", "Err", "should not overwrite") is False
    assert repo.mark_cancelled(task.id) is False

    loaded = repo.get_task(task.id)
    assert loaded is not None
    assert loaded.status == TaskStatus.SUCCESS
    assert loaded.completed_steps == 5
    assert loaded.completed_at is not None


def test_batch_tracks_planned_samples_and_linked_tasks() -> None:
    repo = SQLiteRepository(":memory:")
    repo.init_schema()
    batch_id = str(uuid.uuid4())
    batch = EvalBatch(
        id=batch_id,
        name="exp-batch-1",
        sample_ids=["s/1", "s/2"],
        total_tasks=2,
        metadata={"model_name": "model-x", "skill_version": "v1"},
    )
    repo.create_batch(batch)

    t1 = repo.create_task(
        EvalTask(id=str(uuid.uuid4()), dataset_sample_id="s/1", batch_id=batch_id)
    )
    t2 = repo.create_task(
        EvalTask(id=str(uuid.uuid4()), dataset_sample_id="s/2", batch_id=batch_id)
    )
    repo.save_metrics(
        TaskMetrics(task_id=t1.id, verdict="CONSISTENT", score=95.0, total_tokens=1000)
    )

    loaded_batch = repo.get_batch(batch_id)
    assert loaded_batch is not None
    assert loaded_batch.sample_ids == ["s/1", "s/2"]
    assert loaded_batch.metadata["model_name"] == "model-x"

    batch_tasks = repo.list_tasks(batch_id=batch_id)
    assert {t.id for t in batch_tasks} == {t1.id, t2.id}
    metrics_map = repo.get_metrics_map([t1.id, t2.id])
    assert metrics_map[t1.id].score == 95.0


def test_find_stale_running_tasks_uses_heartbeat() -> None:
    repo = SQLiteRepository(":memory:")
    repo.init_schema()
    t_alive = repo.create_task(EvalTask(id=str(uuid.uuid4()), dataset_sample_id="s/1"))
    t_dead = repo.create_task(EvalTask(id=str(uuid.uuid4()), dataset_sample_id="s/2"))
    repo.mark_running(t_alive.id, "step_2_reproduce_heal")
    repo.mark_running(t_dead.id, "step_2_reproduce_heal")

    # 人为把 t_dead 的心跳拨回 10 分钟前，而 t_alive 刷新最新心跳
    old_ts = (utc_now() - timedelta(minutes=10)).isoformat()
    repo._conn.execute("UPDATE task SET heartbeat_at = ? WHERE id = ?", (old_ts, t_dead.id))
    repo._conn.commit()
    repo.touch_heartbeat(t_alive.id)

    stale = repo.find_stale_running_tasks(utc_now() - timedelta(minutes=5))
    assert [t.id for t in stale] == [t_dead.id]

    # 即使心跳依然活跃，若 started_at 超过硬超时上限也必须被回收
    very_old_start = (utc_now() - timedelta(hours=3)).isoformat()
    repo._conn.execute("UPDATE task SET started_at = ? WHERE id = ?", (very_old_start, t_alive.id))
    repo._conn.commit()
    stale_with_hard = repo.find_stale_running_tasks(
        utc_now() - timedelta(minutes=5),
        hard_started_before=utc_now() - timedelta(hours=2),
    )
    assert {t.id for t in stale_with_hard} == {t_dead.id, t_alive.id}


def test_list_tasks_order_desc_returns_newest_first() -> None:
    repo = SQLiteRepository(":memory:")
    repo.init_schema()
    t1 = repo.create_task(
        EvalTask(
            id=str(uuid.uuid4()),
            dataset_sample_id="s/1",
            created_at=utc_now() - timedelta(seconds=10),
        )
    )
    t2 = repo.create_task(
        EvalTask(id=str(uuid.uuid4()), dataset_sample_id="s/2", created_at=utc_now())
    )

    newest = repo.list_tasks(limit=1, order_desc=True)
    assert [t.id for t in newest] == [t2.id]
    oldest = repo.list_tasks(limit=1, order_desc=False)
    assert [t.id for t in oldest] == [t1.id]
